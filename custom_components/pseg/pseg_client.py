"""PSEG API Client for Home Assistant.

Uses session cookies to communicate directly with a PSEG MySmartEnergy portal (MyMeter platform).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import math
import re
import time
from typing import Any, Dict, NamedTuple, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

from .const import DEFAULT_ELECTRIC_RATE, DEFAULT_PORTAL_URL, PORTAL_SERVICE_TYPES, SERVICE_TYPE_GAS
from .discovery import parse_meters, parse_services
from .gas import (
    attach_gas_costs,
    parse_gas_cost_data,
    parse_gas_data,
    parse_gas_dollar_usage_type,
    parse_gas_meters,
)

_LOGGER = logging.getLogger(__name__)

# Requested by the keep-alive between scheduled updates: the dashboard's widget
# loader with an empty region, about 100 bytes, instead of the whole dashboard page
KEEPALIVE_PATH = "/Widget/LoadWidgets"
# Selects the service (electric or gas) whose usage the dashboard chart shows
SERVICE_TYPE_PATH = "/Dashboard/SetServiceType"
# The portals' local time zone (NJ and Long Island); MyMeter timestamps are wall-clock times in it.
PORTAL_TIMEZONE = ZoneInfo("America/New_York")


def portal_time_to_utc(x_ms: float, fold: int = 0) -> datetime:
    """Convert a MyMeter chart timestamp to an aware UTC datetime.

    MyMeter encodes the portal's local wall-clock time as if it were UTC: the
    point for midnight on October 24 in New Jersey has x = 2026-10-24T00:00Z.
    Reading it as a real UTC moment puts every point 4 hours (5 in winter) too
    early, so daily statistics land on the previous day.

    `fold=1` selects the second occurrence of a wall-clock time that repeats
    when the clocks go back (both 1 AM hours carry the same x).
    """
    wall_clock = datetime.fromtimestamp(x_ms / 1000, tz=timezone.utc).replace(
        tzinfo=PORTAL_TIMEZONE, fold=fold
    )
    return wall_clock.astimezone(timezone.utc)


def point_value(pt: Dict[str, Any]) -> Optional[float]:
    """Return a chart point's `y` as a float, or None when it has no reading.

    A missing, null, non-numeric or non-finite `y` means the portal has no
    value for that interval. It must not be read as 0, which would record zero
    usage for an hour or day the portal has not reported yet.
    """
    y = pt.get("y")
    if y is None or isinstance(y, bool):
        return None
    try:
        value = float(y)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    return value


def is_login_url(url: str) -> bool:
    """Return whether the portal sent a request to its sign-in page.

    MyMeter redirects requests of an expired session to the portal root, where
    the sign-in form lives, sometimes with the original query string appended.
    """
    url = url.lower()
    return urlparse(url).path in ("", "/") or "signin" in url or "login" in url


class PsegAuthError(Exception):
    """Exception raised for authentication or session failures."""


class PsegConnectionError(Exception):
    """Exception raised for network or communication failures with PSE&G."""


def _series_values(series: dict[str, Any]) -> list[float]:
    """Return all non-None numeric readings from a chart series."""
    readings = series.get("data") or []
    values: list[float] = []
    for point in readings:
        if isinstance(point, dict):
            val = point_value(point)
            if val is not None:
                values.append(val)
    return values


class MeterSeries(NamedTuple):
    """The chart series of one meter."""

    name: str
    delivered: dict[str, Any]
    received: dict[str, Any]
    values: list[float]


def group_meter_series(series_list: list[dict[str, Any]]) -> list[MeterSeries]:
    """Return every meter with readings, in the portal's order.

    Net-metered solar accounts expose two series with the same "Meter #..." name:
    one with non-negative delivered values and one with non-positive received (grid
    export) values. Non-solar accounts expose a single series per meter, so received
    is empty.
    """
    grouped: dict[str, list[tuple[dict[str, Any], list[float]]]] = {}
    for series in series_list:
        if not isinstance(series, dict):
            continue
        name = str(series.get("name") or "")
        if not name.startswith("Meter #"):
            continue
        vals = _series_values(series)
        if vals:
            grouped.setdefault(name, []).append((series, vals))

    meters = []
    for name, entries in grouped.items():
        delivered = next(
            (m for m, vals in entries if all(v >= 0 for v in vals) and any(v > 0 for v in vals)),
            next(
                (m for m, vals in entries if all(v >= 0 for v in vals)),
                entries[0][0],
            ),
        )
        received = next(
            (m for m, vals in entries if m is not delivered and all(v <= 0 for v in vals) and any(v < 0 for v in vals)),
            {},
        )
        values = [v for _, vals in entries for v in vals]
        meters.append(MeterSeries(name, delivered, received, values))
    return meters


def select_meter_series_pair(series_list: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Select the (delivered, received) meter series pair from chart data.

    Accounts with several meters use the first one with usage, then the first one
    with any non-zero reading (export only), then the first one with readings.
    """

    def _rank(meter: MeterSeries) -> int:
        if any(v > 0 for v in meter.values):
            return 0
        return 1 if any(v < 0 for v in meter.values) else 2

    if meters := group_meter_series(series_list):
        # min() keeps the portal's order for meters of the same rank.
        selected = min(meters, key=_rank)
        _LOGGER.info("Selected PSE&G meter: %s (has_return=%s)", selected.name, bool(selected.received))
        return selected.delivered, selected.received

    for series in series_list:
        if isinstance(series, dict) and "Meter" in str(series.get("name") or ""):
            return series, {}

    _LOGGER.warning("No PSE&G meter series contains valid usage readings")
    return {}, {}


def select_meter_series(series_list: list[dict[str, Any]]) -> dict[str, Any]:
    """Select the meter series containing valid usage readings."""
    delivered, _ = select_meter_series_pair(series_list)
    return delivered


class PsegClient:
    """Client for PSE&G MySmartEnergy."""

    def __init__(
        self,
        cookie: str,
        user_configured_rate: Optional[float] = None,
        portal_url: str = DEFAULT_PORTAL_URL,
    ) -> None:
        self.base_url = portal_url.rstrip("/")
        self.service_type = PORTAL_SERVICE_TYPES.get(self.base_url)
        self.cookie = cookie
        try:
            self.user_configured_rate = float(user_configured_rate) if user_configured_rate and float(user_configured_rate) > 0 else None
        except (ValueError, TypeError):
            self.user_configured_rate = None

        self.effective_rate = self.user_configured_rate or DEFAULT_ELECTRIC_RATE
        self.rate_source = "user_configured" if self.user_configured_rate else "default"
        self.rate_7d_avg: Optional[float] = None
        self.days_used_for_rate: int = 0

        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": f"{self.base_url}/Dashboard",
        })
        self.update_cookie(cookie)

    def update_cookie(self, new_cookie: str) -> None:
        """Update active session cookies.

        The cookies go into the session's cookie jar rather than a fixed Cookie
        header: MyMeter extends a session by sending a new MM_SID with
        Set-Cookie (its expiry is part of the value), and only the jar picks
        that up. A fixed header would keep sending the original until it runs out.
        """
        self.cookie = new_cookie
        self.session.cookies.clear()
        host = urlparse(self.base_url).hostname
        for part in new_cookie.split(";"):
            name, separator, value = part.strip().partition("=")
            if separator and name:
                self.session.cookies.set(name, value, domain=host, path="/")

    def _remember_renewed_cookies(self) -> None:
        """Take over cookies MyMeter renewed; call only after a response showed a valid session.

        A renewal sent with a Domain attribute is stored next to the host-only cookie
        from update_cookie(), so the jar can hold two copies of a name. The copy whose
        value differs from the stored one is the renewal; the other is dropped.
        """
        stored = dict(
            part.strip().partition("=")[::2] for part in self.cookie.split(";") if "=" in part
        )
        copies: Dict[str, list] = {}
        for c in self.session.cookies:
            copies.setdefault(c.name, []).append(c)
        for name, same_name in copies.items():
            if len(same_name) < 2:
                continue
            renewed = [c for c in same_name if c.value != stored.get(name)] or same_name
            for c in same_name:
                if c is not renewed[-1]:
                    self.session.cookies.clear(c.domain, c.path, c.name)
        cookie = "; ".join(f"{c.name}={c.value}" for c in self.session.cookies)
        if cookie and cookie != self.cookie:
            _LOGGER.debug("MyMeter renewed the session cookie")
            self.cookie = cookie

    def test_connection(self, timeout: float = 20) -> bool:
        """Validate whether current session cookie is authorized."""
        try:
            resp = self.session.get(f"{self.base_url}/Dashboard", allow_redirects=True, timeout=timeout)
            if resp.status_code in (401, 403):
                raise PsegAuthError(f"HTTP status {resp.status_code} received from portal")
            if resp.status_code != 200:
                raise PsegConnectionError(f"HTTP status {resp.status_code} received from portal")
            if is_login_url(resp.url):
                raise PsegAuthError("Session cookie expired or rejected by portal")
            self._remember_renewed_cookies()
            return True
        except requests.RequestException as err:
            raise PsegConnectionError(f"Failed to connect to PSE&G: {err}") from err

    def keep_alive(self, timeout: float = 20) -> None:
        """Make one request so MyMeter does not end the session for being idle.

        Sent like the dashboard's own widget requests, but with an empty region, so no
        widgets are returned. MyMeter still counts it as activity, and answers it for an
        expired session with a JSON redirect to the sign-in page
        (or an HTTP redirect, which is not followed, so the sign-in page isn't downloaded).
        """
        try:
            resp = self.session.get(
                f"{self.base_url}{KEEPALIVE_PATH}",
                params={"Region": "", "_": int(time.time() * 1000)},
                headers={"X-Requested-With": "XMLHttpRequest"},
                allow_redirects=False,
                timeout=timeout,
            )
        except requests.RequestException as err:
            raise PsegConnectionError(f"Failed to connect to PSE&G: {err}") from err
        if resp.status_code in (401, 403):
            raise PsegAuthError(f"HTTP status {resp.status_code} received from portal")
        if resp.is_redirect and is_login_url(resp.headers.get("Location", "")):
            raise PsegAuthError("Session expired: Redirected to login")
        if resp.status_code != 200:
            raise PsegConnectionError(f"HTTP status {resp.status_code} received from portal")
        try:
            data = resp.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and any(
            isinstance(ar, dict) and ar.get("Action") == "Redirect"
            for ar in data.get("AjaxResults") or []
        ):
            raise PsegAuthError("Session expired: Redirected to login")
        self._remember_renewed_cookies()

    def _select_service_type(self, service_type: int | None = None, *, strict: bool = False) -> None:
        """Make the dashboard chart show the electric service on portals that also have gas.

        MyMeter answers with a redirect back to the dashboard, which is not followed.
        The session itself is checked by the dashboard request that follows.
        """
        if service_type is None:
            service_type = self.service_type
        if service_type is None:
            return
        try:
            resp = self.session.get(
                f"{self.base_url}{SERVICE_TYPE_PATH}",
                params={"ServiceType": service_type},
                allow_redirects=False,
                timeout=25,
            )
        except requests.RequestException as err:
            raise PsegConnectionError(f"Network error selecting the service: {err}") from err
        if strict and resp.status_code in (401, 403):
            raise PsegAuthError(f"HTTP status {resp.status_code} received from portal")
        if resp.status_code >= 400:
            if strict:
                raise PsegConnectionError(
                    f"MyMeter did not accept service type {service_type} (HTTP {resp.status_code})"
                )
            # The chart then shows whichever service was selected before; the fetch goes on.
            _LOGGER.warning(
                "MyMeter did not accept service type %s (HTTP %s)", service_type, resp.status_code
            )
            return
        if strict and resp.is_redirect and is_login_url(resp.headers.get("Location", "")):
            raise PsegAuthError("Session expired: Redirected to login")
        _LOGGER.debug("Selected MyMeter service type %s (HTTP %s)", service_type, resp.status_code)

    def discover_services(self) -> list[dict[str, Any]]:
        """Discover usage services and their meters, restoring electric afterwards.

        The coordinator must hold its portal lock for the whole sequence.
        """
        try:
            token = self._get_verification_token()
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": self.base_url,
            }
            end = datetime.now()
            data = {
                "__RequestVerificationToken": token,
                "UsageInterval": "5",
                "UsageType": "1",
                "jsTargetName": "StorageType",
                "EnableHoverChart": "true",
                "Start": (end - timedelta(days=14)).strftime("%Y-%m-%d"),
                "End": end.strftime("%Y-%m-%d"),
                "IsRangeOpen": "False",
                "MaintainMaxDate": "true",
                "SelectedViaDateRange": "False",
                "ChartComparison": "1",
                "ChartComparison2": "0",
                "ChartComparison3": "0",
                "ChartComparison4": "0",
            }

            def chart() -> Any:
                try:
                    response = self.session.post(
                        f"{self.base_url}/Dashboard/Chart", data=data, headers=headers, timeout=25
                    )
                    response.raise_for_status()
                    result = response.json()
                except requests.RequestException as err:
                    raise PsegConnectionError(f"Failed to discover services: {err}") from err
                except ValueError as err:
                    raise PsegConnectionError("Invalid JSON returned during service discovery") from err
                if isinstance(result, dict) and isinstance(result.get("AjaxResults"), list):
                    if any(
                        isinstance(item, dict) and item.get("Action") == "Redirect"
                        for item in result["AjaxResults"]
                    ):
                        raise PsegAuthError("Session expired during service discovery")
                return result

            initial = chart()
            services = parse_services(initial)
            electric = next(
                (service for service in services if service["label"].casefold() == "electric"), None
            )
            if electric:
                self.service_type = electric["type_id"]
            usage = [
                service for service in services
                if service["label"].casefold() in ("electric", "natural gas")
            ]
            if self.service_type is None and usage:
                _LOGGER.warning("Cannot switch services without an electric service to restore")
                usage = [service for service in usage if service["selected"]]
            for service in usage:
                if service["selected"]:
                    response = initial
                else:
                    self._select_service_type(service["type_id"], strict=True)
                    response = chart()
                    if not any(
                        entry["selected"] and entry["type_id"] == service["type_id"]
                        for entry in parse_services(response)
                    ):
                        raise PsegConnectionError("MyMeter did not switch to the requested service")
                service["meters"] = parse_meters(response)
            return usage
        finally:
            try:
                self._select_service_type()
            except Exception as err:
                _LOGGER.warning("Could not restore the electric service after discovery: %s", err)

    def _get_verification_token(self) -> str:
        """Extract __RequestVerificationToken from the /Dashboard page."""
        try:
            resp = self.session.get(f"{self.base_url}/Dashboard", timeout=25)
            if resp.status_code in (401, 403):
                raise PsegAuthError(f"HTTP status {resp.status_code} received from portal")
            if resp.status_code != 200:
                raise PsegConnectionError(f"HTTP status {resp.status_code} received from portal")
            if is_login_url(resp.url):
                raise PsegAuthError("Session expired: Redirected to login")
            self._remember_renewed_cookies()
            dash_html = resp.text
        except requests.RequestException as err:
            raise PsegConnectionError(f"Network error on Dashboard: {err}") from err

        token_match = re.search(
            r'name=[\"\']__RequestVerificationToken[\"\'][^>]*value=[\"\']([^\"\']+)[\"\']',
            dash_html,
        )
        if not token_match:
            raise PsegAuthError("Session invalid: __RequestVerificationToken not found on /Dashboard")
        return token_match.group(1)

    def _accumulate_history_series(
        self,
        records_map: dict[str, dict[str, Any]],
        meter_series: dict[str, Any],
        received_series: dict[str, Any],
    ) -> None:
        """Merge delivered and received daily history points for one meter into records_map."""
        for pt in meter_series.get("data", []):
            if isinstance(pt, dict):
                value = point_value(pt)
                if value is None:
                    continue
                kwh = round(value, 4)
                hs = pt.get("hs", {})
                p_start = hs.get("start", "")
                try:
                    dt = datetime.strptime(p_start, "%m/%d/%Y")
                    date_iso = dt.strftime("%Y-%m-%d")
                except (ValueError, TypeError):
                    date_iso = p_start

                x = pt.get("x", 0)
                start_utc = portal_time_to_utc(x) if x else None
                cost_val = round(kwh * self.effective_rate, 4)

                existing = records_map.get(date_iso)
                record: dict[str, Any] = {
                    "date": date_iso,
                    "start": start_utc,
                    "kwh": kwh,
                    "cost": cost_val,
                }
                if existing and "return_kwh" in existing:
                    record["return_kwh"] = existing["return_kwh"]
                    record["return_cost"] = existing["return_cost"]
                records_map[date_iso] = record

        for pt in received_series.get("data", []):
            if isinstance(pt, dict):
                value = point_value(pt)
                if value is None:
                    continue
                return_kwh = abs(round(value, 4))
                return_cost = round(return_kwh * self.effective_rate, 4)
                hs = pt.get("hs", {})
                p_start = hs.get("start", "")
                try:
                    dt = datetime.strptime(p_start, "%m/%d/%Y")
                    date_iso = dt.strftime("%Y-%m-%d")
                except (ValueError, TypeError):
                    date_iso = p_start

                x = pt.get("x", 0)
                start_utc = portal_time_to_utc(x) if x else None
                if date_iso in records_map:
                    records_map[date_iso]["return_kwh"] = return_kwh
                    records_map[date_iso]["return_cost"] = return_cost
                else:
                    records_map[date_iso] = {
                        "date": date_iso,
                        "start": start_utc,
                        "kwh": 0.0,
                        "cost": 0.0,
                        "return_kwh": return_kwh,
                        "return_cost": return_cost,
                    }

    def fetch_history_range(
        self,
        start_date_str: str,
        end_date_str: str,
        chunk_days: int = 90,
        per_meter: bool = False,
    ) -> list[dict[str, Any]] | dict[str, list[dict[str, Any]]]:
        """Fetch historical usage and cost data across a date range in polite chunks.

        When per_meter is False (default), returns sorted records for the automatically
        selected meter. When per_meter is True, returns {series_name: sorted_records}
        for every meter in group_meter_series() from the same portal requests.
        """
        self._select_service_type()
        token = self._get_verification_token()

        try:
            start_dt = datetime.strptime(start_date_str, "%Y-%m-%d")
            end_dt = datetime.strptime(end_date_str, "%Y-%m-%d")
        except ValueError as err:
            raise ValueError(f"Invalid date format (expected YYYY-MM-DD): {err}") from err

        if start_dt > end_dt:
            start_dt, end_dt = end_dt, start_dt

        headers2 = {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": self.base_url,
        }

        records_map: dict[str, dict[str, Any]] = {}
        per_meter_maps: dict[str, dict[str, dict[str, Any]]] = {}
        curr_start = start_dt

        while curr_start <= end_dt:
            curr_end = min(curr_start + timedelta(days=chunk_days), end_dt)
            chunk_start_str = curr_start.strftime("%Y-%m-%d")
            chunk_end_str = curr_end.strftime("%Y-%m-%d")
            _LOGGER.info("Fetching PSE&G history chunk from %s to %s...", chunk_start_str, chunk_end_str)

            chart_setup_data_kwh = {
                "__RequestVerificationToken": token,
                "UsageInterval": "6",  # 6 = Daily
                "UsageType": "1",  # 1 = Consumption (kWh)
                "jsTargetName": "StorageType",
                "EnableHoverChart": "true",
                "Start": chunk_start_str,
                "End": chunk_end_str,
                "IsRangeOpen": "False",
                "MaintainMaxDate": "true",
                "SelectedViaDateRange": "False",
                "ChartComparison": "1",
                "ChartComparison2": "0",
                "ChartComparison3": "0",
                "ChartComparison4": "0",
            }

            try:
                resp2 = self.session.post(
                    f"{self.base_url}/Dashboard/Chart",
                    data=chart_setup_data_kwh,
                    headers=headers2,
                    timeout=25,
                )
                resp2.raise_for_status()

                ts = int(time.time() * 1000)
                resp3 = self.session.get(
                    f"{self.base_url}/Dashboard/ChartData",
                    params={"_": ts},
                    headers=headers2,
                    timeout=25,
                )
                resp3.raise_for_status()
                data = resp3.json()
            except requests.RequestException as err:
                raise PsegConnectionError(f"Failed to retrieve chart chunk ({chunk_start_str} to {chunk_end_str}): {err}") from err
            except json.JSONDecodeError as err:
                raise PsegConnectionError(f"Invalid JSON returned from chart chunk ({chunk_start_str} to {chunk_end_str}): {err}") from err

            chart_data = data.get("Data")
            if not chart_data or not isinstance(chart_data, dict):
                ajax_results = data.get("AjaxResults") or []
                for ar in ajax_results:
                    if isinstance(ar, dict) and ar.get("Action") == "Redirect":
                        raise PsegAuthError("Session expired during history backfill: Redirected to login")
                _LOGGER.warning("No chart data returned for range %s to %s", chunk_start_str, chunk_end_str)
            else:
                series_list = chart_data.get("series", [])
                if per_meter:
                    for meter in group_meter_series(series_list):
                        meter_records_map = per_meter_maps.setdefault(meter.name, {})
                        self._accumulate_history_series(
                            meter_records_map, meter.delivered, meter.received
                        )
                else:
                    meter_series, received_series = select_meter_series_pair(series_list)
                    self._accumulate_history_series(records_map, meter_series, received_series)

            curr_start = curr_end + timedelta(days=1)
            if curr_start <= end_dt:
                time.sleep(0.75)

        if per_meter:
            sorted_per_meter = {
                name: [meter_map[d] for d in sorted(meter_map.keys())]
                for name, meter_map in per_meter_maps.items()
            }
            _LOGGER.info(
                "Fetched historical records for %d meters across range %s to %s",
                len(sorted_per_meter),
                start_date_str,
                end_date_str,
            )
            return sorted_per_meter

        sorted_records = [records_map[d] for d in sorted(records_map.keys())]
        _LOGGER.info(
            "Fetched %d historical records across range %s to %s",
            len(sorted_records),
            start_date_str,
            end_date_str,
        )
        return sorted_records

    def fetch_energy_data(self, days_back: int = 14) -> Dict[str, Any]:
        """Fetch usage and temperature data using the 3-step MyMeter chart sequence."""
        self._select_service_type()
        token = self._get_verification_token()

        end_dt = datetime.now()
        start_dt = end_dt - timedelta(days=days_back)
        start_str = start_dt.strftime("%Y-%m-%d")
        end_str = end_dt.strftime("%Y-%m-%d")

        chart_setup_data_kwh = {
            "__RequestVerificationToken": token,
            "UsageInterval": "5",  # 5 = Hourly
            "UsageType": "1",  # 1 = Consumption (kWh)
            "jsTargetName": "StorageType",
            "EnableHoverChart": "true",
            "Start": start_str,
            "End": end_str,
            "IsRangeOpen": "False",
            "MaintainMaxDate": "true",
            "SelectedViaDateRange": "False",
            "ChartComparison": "1",
            "ChartComparison2": "0",
            "ChartComparison3": "0",
            "ChartComparison4": "0",
        }

        headers2 = {
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": self.base_url,
        }

        # Step 2: Query kWh consumption data
        try:
            resp2 = self.session.post(f"{self.base_url}/Dashboard/Chart", data=chart_setup_data_kwh, headers=headers2, timeout=25)
            resp2.raise_for_status()
        except requests.RequestException as err:
            raise PsegConnectionError(f"Failed to set chart context: {err}") from err

        ts = int(time.time() * 1000)
        try:
            resp3 = self.session.get(f"{self.base_url}/Dashboard/ChartData", params={"_": ts}, headers=headers2, timeout=25)
            resp3.raise_for_status()
            kwh_data = resp3.json()
        except requests.RequestException as err:
            raise PsegConnectionError(f"Failed to retrieve chart data: {err}") from err
        except json.JSONDecodeError as err:
            raise PsegConnectionError(f"Invalid JSON returned from chart data: {err}") from err

        return self._parse_chart_data(kwh_data)

    def fetch_gas_data(
        self, months_back: int = 13, per_meter: bool = False
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Fetch gas billing-period readings and restore the electric service.

        When per_meter is False (default), returns the automatically selected gas
        meter's records (with legacy Dollar fallback). When per_meter is True,
        returns {"records": selected_records, "meter_series_data": {name: records}}
        where each per-meter series only attaches Dollar costs from the same meter.
        """
        try:
            self._select_service_type(SERVICE_TYPE_GAS, strict=True)
            token = self._get_verification_token()
            end_dt = datetime.now()
            start_dt = end_dt - timedelta(days=months_back * 31)
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": self.base_url,
            }
            chart_data = {
                "__RequestVerificationToken": token,
                "UsageInterval": "6",
                "UsageType": "1",
                "jsTargetName": "StorageType",
                "EnableHoverChart": "true",
                "Start": start_dt.strftime("%Y-%m-%d"),
                "End": end_dt.strftime("%Y-%m-%d"),
                "IsRangeOpen": "False",
                "MaintainMaxDate": "true",
                "SelectedViaDateRange": "False",
                "ChartComparison": "1",
                "ChartComparison2": "0",
                "ChartComparison3": "0",
                "ChartComparison4": "0",
            }
            switched_usage_type = False
            try:
                chart_resp = self.session.post(
                    f"{self.base_url}/Dashboard/Chart",
                    data=chart_data,
                    headers=headers,
                    timeout=25,
                )
                if chart_resp.status_code in (401, 403) or is_login_url(chart_resp.url):
                    raise PsegAuthError("Session expired while requesting gas chart data")
                chart_resp.raise_for_status()
                try:
                    chart_json = chart_resp.json()
                except ValueError:
                    chart_json = None
                response = self.session.get(
                    f"{self.base_url}/Dashboard/ChartData",
                    params={"_": int(time.time() * 1000)},
                    headers=headers,
                    timeout=25,
                )
                if response.status_code in (401, 403) or is_login_url(response.url):
                    raise PsegAuthError("Session expired while reading gas chart data")
                response.raise_for_status()
                response_data = response.json()
            except PsegAuthError:
                raise
            except requests.RequestException as err:
                raise PsegConnectionError(f"Failed to retrieve gas chart data: {err}") from err
            except ValueError as err:
                raise PsegConnectionError("Invalid JSON returned from gas chart data") from err

            if isinstance(response_data, dict) and any(
                isinstance(item, dict) and item.get("Action") == "Redirect"
                for item in response_data.get("AjaxResults") or []
            ):
                raise PsegAuthError("Session expired while reading gas chart data")
            try:
                all_meter_series = parse_gas_meters(response_data) if per_meter else []
                records = parse_gas_data(response_data)
            except (TypeError, ValueError) as err:
                raise PsegConnectionError(f"Could not parse gas chart data: {err}") from err
            if not records:
                raise PsegConnectionError("No gas billing-period readings returned from MyMeter")

            meter_series_data: dict[str, list[dict[str, Any]]] = {}
            if per_meter:
                for series_records in all_meter_series:
                    series_name = series_records[-1].get("meter")
                    if isinstance(series_name, str) and series_name not in meter_series_data:
                        meter_series_data[series_name] = series_records

            dollar_usage_type = parse_gas_dollar_usage_type(chart_json)
            if dollar_usage_type:
                try:
                    dollar_chart_data = {**chart_data, "UsageType": dollar_usage_type}
                    switched_usage_type = True
                    dollar_post = self.session.post(
                        f"{self.base_url}/Dashboard/Chart",
                        data=dollar_chart_data,
                        headers=headers,
                        timeout=25,
                    )
                    if dollar_post.status_code < 400 and not is_login_url(dollar_post.url):
                        dollar_resp = self.session.get(
                            f"{self.base_url}/Dashboard/ChartData",
                            params={"_": int(time.time() * 1000)},
                            headers=headers,
                            timeout=25,
                        )
                        if dollar_resp.status_code < 400 and not is_login_url(dollar_resp.url):
                            dollar_json = dollar_resp.json()
                            cost_by_period = parse_gas_cost_data(
                                dollar_json,
                                meter=records[-1].get("meter"),
                            )
                            records = attach_gas_costs(records, cost_by_period)
                            if per_meter:
                                for series_name, series_records in list(meter_series_data.items()):
                                    meter_costs = parse_gas_cost_data(
                                        dollar_json,
                                        meter=series_name,
                                        allow_fallback=False,
                                    )
                                    meter_series_data[series_name] = attach_gas_costs(
                                        series_records, meter_costs
                                    )
                except (requests.RequestException, ValueError, TypeError) as err:
                    _LOGGER.warning("Could not fetch PSE&G gas dollar chart data: %s", err)
                finally:
                    if switched_usage_type:
                        try:
                            self.session.post(
                                f"{self.base_url}/Dashboard/Chart",
                                data=chart_data,
                                headers=headers,
                                timeout=25,
                            )
                        except requests.RequestException as err:
                            _LOGGER.warning("Could not restore gas UsageType to CCF: %s", err)

            if per_meter:
                return {"records": records, "meter_series_data": meter_series_data}
            return records
        finally:
            try:
                self._select_service_type()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Could not restore the electric service after gas fetch: %s", err)

    @staticmethod
    def _parse_hourly_pts(
        pts: list[Any], *, abs_value: bool = False
    ) -> tuple[list[dict[str, Any]], dict[str, float]]:
        """Parse hourly chart points into records and daily totals."""
        daily_map: dict[str, float] = {}
        parsed: list[dict[str, Any]] = []
        prev_x = None
        for pt in pts:
            if isinstance(pt, dict):
                x = pt.get("x", 0)
                start_utc = portal_time_to_utc(x, fold=1 if x == prev_x else 0)
                prev_x = x
                value = point_value(pt)
                if value is None:
                    continue
                kwh = abs(round(value, 4)) if abs_value else round(value, 4)

                hs = pt.get("hs", {})
                start_str = hs.get("start", "")
                try:
                    date_iso = datetime.strptime(start_str, "%m/%d/%Y").strftime("%Y-%m-%d")
                except (ValueError, TypeError):
                    date_iso = start_utc.astimezone(PORTAL_TIMEZONE).strftime("%Y-%m-%d")

                daily_map[date_iso] = round(daily_map.get(date_iso, 0.0) + kwh, 4)
                parsed.append({
                    "start": start_utc,
                    "date": date_iso,
                    "kwh": kwh,
                    "x": x,
                })
        return parsed, daily_map

    def _parse_meter_series_data(
        self,
        meter_name: str,
        delivered_series: dict[str, Any],
        received_series: dict[str, Any],
        effective_rate: float,
    ) -> dict[str, Any]:
        """Parse one meter's delivered and received series into sensor and LTS fields."""
        parsed_pts, daily_kwh_map = self._parse_hourly_pts(delivered_series.get("data", []))
        parsed_return_pts, return_daily_map = self._parse_hourly_pts(
            received_series.get("data", []), abs_value=True
        )

        all_dates = (
            sorted(set(daily_kwh_map.keys()) | set(return_daily_map.keys()))
            if return_daily_map
            else sorted(daily_kwh_map.keys())
        )

        hourly_records = [
            {
                "start": p["start"],
                "date": p["date"],
                "kwh": p["kwh"],
                "cost": round(p["kwh"] * effective_rate, 4),
                "is_exact_cost": False,
            }
            for p in parsed_pts
        ]

        history_14d = []
        for d in all_dates:
            day_kwh = round(daily_kwh_map.get(d, 0.0), 2)
            day_cost = round(day_kwh * effective_rate, 2)
            entry: dict[str, Any] = {
                "date": d,
                "kwh": day_kwh,
                "cost": day_cost,
                "is_exact_cost": False,
            }
            if return_daily_map:
                day_ret = round(return_daily_map.get(d, 0.0), 2)
                entry["return_kwh"] = day_ret
                entry["return_cost"] = round(day_ret * effective_rate, 2)
            history_14d.append(entry)

        latest_record = (
            history_14d[-1]
            if history_14d
            else {"date": "None", "kwh": 0.0, "cost": 0.0, "is_exact_cost": False}
        )
        prev_record = (
            history_14d[-2]
            if len(history_14d) > 1
            else {"date": "None", "kwh": 0.0, "cost": 0.0, "is_exact_cost": False}
        )

        return_hourly_records = [
            {
                "start": p["start"],
                "date": p["date"],
                "kwh": p["kwh"],
                "cost": round(p["kwh"] * effective_rate, 4),
            }
            for p in parsed_return_pts
        ]

        return {
            "meter": meter_name,
            "latest_date": latest_record["date"],
            "latest_kwh": latest_record["kwh"],
            "latest_cost": latest_record["cost"],
            "is_exact_latest_cost": latest_record.get("is_exact_cost", False),
            "previous_date": prev_record["date"],
            "previous_kwh": prev_record["kwh"],
            "previous_cost": prev_record["cost"],
            "history_14d": history_14d,
            "hourly_records": hourly_records,
            "return_hourly_records": return_hourly_records,
        }

    def _parse_chart_data(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Parse series into clean sensor model and calculate costs using effective rate."""
        chart_data = data.get("Data")
        if not chart_data or not isinstance(chart_data, dict):
            ajax_results = data.get("AjaxResults") or []
            for ar in ajax_results:
                if isinstance(ar, dict) and ar.get("Action") == "Redirect":
                    raise PsegAuthError("Session expired: Redirected to login portal")
            raise PsegConnectionError("No chart data returned from MyMeter. Unexpected portal response.")

        series_list = chart_data.get("series", [])
        if not series_list:
            raise PsegConnectionError("No series data returned from MyMeter. Unexpected portal response.")

        nav_series = series_list[0].get("data", [])
        meter_series, received_series = select_meter_series_pair(series_list)
        chart_meter_series: list[dict[str, Any]] = []
        meter_index_by_name: dict[str, int] = {}
        for s in series_list:
            if not isinstance(s, dict):
                continue
            name = str(s.get("name") or "")
            if "Meter" not in name:
                continue
            if name not in meter_index_by_name:
                meter_index_by_name[name] = len(meter_index_by_name) + 1
            vals = _series_values(s)
            chart_meter_series.append({
                "meter": name,
                "meter_index": meter_index_by_name[name],
                "point_count": len(s.get("data") or []),
                "non_null_count": len(vals),
                "has_positive": any(v > 0 for v in vals),
                "has_negative": any(v < 0 for v in vals),
                "selected": s is meter_series or s is received_series,
            })
        temp_series = {}

        for s in series_list:
            if "Temperature" in str(s.get("name") or ""):
                temp_series = s

        # Hierarchy: 1) User configured override, 2) Default rate
        if self.user_configured_rate is not None and self.user_configured_rate > 0:
            effective_rate = self.user_configured_rate
            rate_source = "user_configured"
        else:
            effective_rate = DEFAULT_ELECTRIC_RATE
            rate_source = "default"

        self.effective_rate = effective_rate
        self.rate_source = rate_source
        self.rate_7d_avg = None
        self.days_used_for_rate = 0

        _LOGGER.debug(
            "PSE&G Rate Resolved: %s $/kWh (source=%s)",
            effective_rate,
            rate_source,
        )

        meter_name = meter_series.get("name") or "PSE&G Electric Meter"
        selected_parsed = self._parse_meter_series_data(
            meter_name, meter_series, received_series, effective_rate
        )
        meter_series_data = {
            ms.name: self._parse_meter_series_data(
                ms.name, ms.delivered, ms.received, effective_rate
            )
            for ms in group_meter_series(series_list)
        }

        temp_pts = temp_series.get("data", [])
        latest_temp = temp_pts[-1] if temp_pts else {}
        temp_range = latest_temp.get("tr", "")
        temp_value = point_value(latest_temp)

        return {
            **selected_parsed,
            "meter_series_data": meter_series_data,
            "chart_meter_series": chart_meter_series,
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "temperature_range": temp_range,
            "temperature_avg": round(temp_value, 1) if temp_value is not None else None,
            "total_records": len(nav_series),
            "effective_rate": effective_rate,
            "rate_source": rate_source,
            "rate_7d_avg": None,
            "days_used_for_rate": 0,
        }
