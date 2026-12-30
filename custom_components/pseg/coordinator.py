"""DataUpdateCoordinator for the PSE&G Energy integration."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from functools import partial
import logging
import math
import random
from types import MappingProxyType
from typing import Any, Dict, Optional

import aiohttp

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    AUTH_TYPE_COOKIE,
    AUTH_TYPE_MYMETER,
    AUTH_TYPE_OKTA,
    CONF_AUTH_SERVER_URL,
    CONF_AUTH_TYPE,
    CONF_COOKIE,
    CONF_ELECTRIC_METER_NEXT_SLOT,
    CONF_ELECTRIC_METER_SLOTS,
    CONF_ELECTRIC_RATE,
    CONF_GAS_METER_HISTORY_END,
    CONF_GAS_METER_NEXT_SLOT,
    CONF_GAS_METER_SLOTS,
    CONF_GAS_MONTHLY_CHARGE,
    CONF_GAS_RATE,
    CONF_KEEP_ALIVE,
    CONF_PASSWORD,
    CONF_USERNAME,
    DEFAULT_AUTH_SERVER_URL,
    DEFAULT_ELECTRIC_RATE,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DOMAIN,
    GAS_THERM_PORTALS,
    KEEPALIVE_MAX_SECONDS,
    KEEPALIVE_MIN_SECONDS,
    KWH_PER_THERM,
    SERVICE_TYPE_GAS,
    SUBENTRY_TYPE_ELECTRIC_METER,
    SUBENTRY_TYPE_GAS_METER,
)
from .gas import calculate_gas_cost
from .meters import (
    RECORDED_SERIES,
    append_gas_readings,
    append_readings,
    electric_statistic_ids,
    extract_electric_meters,
    extract_gas_meters,
    filter_electric_series_names,
    filter_gas_records_after_cutoff,
    gas_statistic_ids,
    is_ambiguous_meter_match,
    match_meter_series,
    meter_title,
    move_meter_slot,
    portal_date,
    ran_alongside,
    record_end_date,
    update_gas_meter_history_end,
)
from .pseg_client import PORTAL_TIMEZONE, PsegAuthError, PsegClient, PsegConnectionError
from .util import get_valid_auth_server_url, is_valid_auth_server_url, sanitize_url_for_logging

_LOGGER = logging.getLogger(__name__)

GAS_COST_EXACT_TOLERANCE = 0.005


def gas_energy_unit() -> tuple[str, float]:
    """Return the gas energy unit and its factor per therm.

    Home Assistant supports therms from 2026.10; older versions get kWh.
    """
    therm = getattr(UnitOfEnergy, "THERM", None)
    if therm is not None:
        return therm, 1.0
    return UnitOfEnergy.KILO_WATT_HOUR, KWH_PER_THERM


def electric_meter_ambiguous_issue_id(entry_id: str, subentry_id: str) -> str:
    """Return the repair issue ID for an ambiguous electric meter match."""
    return f"electric_meter_ambiguous_{entry_id}_{subentry_id}"


def electric_meter_replaced_issue_id(entry_id: str, subentry_id: str) -> str:
    """Return the repair issue ID for an inactive or replaced electric meter."""
    return f"electric_meter_replaced_{entry_id}_{subentry_id}"


def async_delete_electric_meter_issues(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> None:
    """Delete all electric meter repair issues for a subentry."""
    ir.async_delete_issue(hass, DOMAIN, electric_meter_ambiguous_issue_id(entry_id, subentry_id))
    ir.async_delete_issue(hass, DOMAIN, electric_meter_replaced_issue_id(entry_id, subentry_id))


def gas_meter_ambiguous_issue_id(entry_id: str, subentry_id: str) -> str:
    """Return the repair issue ID for an ambiguous gas meter match."""
    return f"gas_meter_ambiguous_{entry_id}_{subentry_id}"


def gas_meter_replaced_issue_id(entry_id: str, subentry_id: str) -> str:
    """Return the repair issue ID for an inactive or replaced gas meter."""
    return f"gas_meter_replaced_{entry_id}_{subentry_id}"


def async_delete_gas_meter_issues(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> None:
    """Delete all gas meter repair issues for a subentry."""
    ir.async_delete_issue(hass, DOMAIN, gas_meter_ambiguous_issue_id(entry_id, subentry_id))
    ir.async_delete_issue(hass, DOMAIN, gas_meter_replaced_issue_id(entry_id, subentry_id))


def _parse_stat_start_utc(start: Any) -> datetime | None:
    """Parse a recorder statistic start value into a UTC datetime."""
    if isinstance(start, (int, float)) and not isinstance(start, bool):
        if not math.isfinite(start):
            return None
        try:
            return datetime.fromtimestamp(start, tz=dt_util.UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(start, datetime):
        return dt_util.as_utc(start)
    return None


async def async_get_last_gas_period_end(
    hass: HomeAssistant, slot: int
) -> date | None:
    """Return the portal-local end date of the last stored gas_consumption row for a slot.

    Returns None if no rows are stored yet. Raises if the recorder cannot be read
    or returns an invalid result.
    """
    stat_id = gas_statistic_ids(slot).consumption_id
    last_stats = await get_instance(hass).async_add_executor_job(
        get_last_statistics,
        hass,
        1,
        stat_id,
        True,
        {"sum"},
    )
    if not isinstance(last_stats, Mapping):
        raise TypeError("Recorder returned an invalid statistics result")
    rows = last_stats.get(stat_id)
    if rows is None:
        return None
    if not isinstance(rows, list):
        raise TypeError(f"Recorder returned invalid rows for {stat_id}")
    if not rows:
        return None
    starts: list[datetime] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise TypeError(f"Recorder returned an invalid row for {stat_id}")
        parsed = _parse_stat_start_utc(row.get("start"))
        if parsed is None:
            raise TypeError(f"Recorder returned an invalid start for {stat_id}")
        starts.append(parsed)
    return max(starts).astimezone(PORTAL_TIMEZONE).date()


def _unpack_gas_fetch(
    fetched: Any,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Return (selected_records, meter_series_data) from fetch_gas_data output."""
    if isinstance(fetched, Mapping):
        selected = list(fetched.get("records") or [])
        raw_series = fetched.get("meter_series_data")
        series_map = (
            {
                name: list(records)
                for name, records in raw_series.items()
                if isinstance(name, str) and isinstance(records, list)
            }
            if isinstance(raw_series, Mapping)
            else {}
        )
        return selected, series_map
    if isinstance(fetched, list):
        selected = list(fetched)
        series_map: dict[str, list[dict[str, Any]]] = {}
        for record in selected:
            if (
                isinstance(record, Mapping)
                and isinstance(record.get("meter"), str)
                and record["meter"].strip()
            ):
                series_map.setdefault(record["meter"], []).append(dict(record))
        return selected, series_map
    return [], {}


class ReauthStatus:
    """Status object returned by async_reauthenticate for granular error handling."""

    def __init__(self, status: str):
        self.status = status

    def __bool__(self) -> bool:
        return self.status == "success"

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, str):
            return self.status == other
        if isinstance(other, ReauthStatus):
            return self.status == other.status
        return False

    def __repr__(self) -> str:
        return f"ReauthStatus({self.status!r})"


def keep_alive_enabled(data: Dict[str, Any], options: Dict[str, Any]) -> bool:
    """Return whether to keep the MyMeter session alive between scheduled updates.

    On by default for pasted cookies, which cannot be renewed without the user.
    Off by default for companion add-on sign-ins, which sign in again when a
    session has expired.
    """
    if CONF_KEEP_ALIVE in options:
        return bool(options[CONF_KEEP_ALIVE])
    return data.get(CONF_AUTH_TYPE) == AUTH_TYPE_COOKIE or not data.get(CONF_USERNAME)


def next_keep_alive_delay() -> float:
    """Return seconds until the next keep-alive, varied so requests don't come on a fixed beat."""
    return random.uniform(KEEPALIVE_MIN_SECONDS, KEEPALIVE_MAX_SECONDS)


class PsegDataUpdateCoordinator(DataUpdateCoordinator[Dict[str, Any]]):
    """Class to manage fetching PSE&G energy data from MyMeter."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: PsegClient,
        entry_data: Dict[str, Any],
        config_entry: Optional[ConfigEntry] = None,
    ) -> None:
        """Initialize the coordinator."""
        self.client = client
        self.entry_data = entry_data
        self.config_entry = config_entry
        self.next_update_time: Optional[datetime] = None
        self._last_valid_data: Optional[Dict[str, Any]] = None
        self.auth_required: bool = False
        self.status: str = "connected"
        self.last_successful_update: Optional[str] = None
        self._last_reauth_attempt: Optional[datetime] = None
        self._reauth_failure_count: int = 0
        self._reauth_lock = asyncio.Lock()
        # MyMeter keeps the chart range and interval in the session between the
        # POST /Dashboard/Chart setup and the GET /Dashboard/ChartData read, so only
        # one fetch (and its statistics import) may use the session at a time
        self._portal_lock = asyncio.Lock()
        self.discovered_services: list[dict[str, Any]] = []
        self._discovery_attempted = False
        self._last_discovery_attempt: datetime | None = None
        self.subentry_match_status: dict[str, bool] = {}
        self._tracked_subentry_issue_ids: set[str] = set()
        self.gas_subentry_match_status: dict[str, bool] = {}
        self._tracked_gas_subentry_issue_ids: set[str] = set()
        self._in_update: bool = False
        self._reload_after_update: bool = False
        self._gas_data: list[dict[str, Any]] | None = None
        self._gas_meters_data: dict[str, list[dict[str, Any]]] | None = None
        self._last_gas_attempt: datetime | None = None
        self._last_gas_subentries_key: tuple[tuple[str, str], ...] | None = None

        # Resolve optional user-configured rate override (None enables auto-derived 7-day average)
        user_rate = None
        if config_entry and config_entry.options.get(CONF_ELECTRIC_RATE) is not None:
            user_rate = config_entry.options.get(CONF_ELECTRIC_RATE)
        elif entry_data.get(CONF_ELECTRIC_RATE) is not None:
            user_rate = entry_data.get(CONF_ELECTRIC_RATE)

        try:
            self.user_configured_rate = float(user_rate) if user_rate is not None and float(user_rate) > 0 else None
        except (ValueError, TypeError):
            self.user_configured_rate = None

        self.client.user_configured_rate = self.user_configured_rate
        self.effective_rate = self.user_configured_rate or DEFAULT_ELECTRIC_RATE
        self.rate_source = "user_configured" if self.user_configured_rate else "default"
        self.rate_7d_avg: Optional[float] = None
        self.days_used_for_rate: int = 0

        # Optional user-configured gas rate ($/CCF) for pseg:gas_cost statistics
        raw_gas_rate = None
        if config_entry and config_entry.options.get(CONF_GAS_RATE) is not None:
            raw_gas_rate = config_entry.options.get(CONF_GAS_RATE)
        elif entry_data.get(CONF_GAS_RATE) is not None:
            raw_gas_rate = entry_data.get(CONF_GAS_RATE)

        self.gas_rate: float | None = None
        if raw_gas_rate is not None and not isinstance(raw_gas_rate, bool):
            try:
                parsed_gas_rate = float(raw_gas_rate)
                if math.isfinite(parsed_gas_rate) and parsed_gas_rate > 0:
                    self.gas_rate = parsed_gas_rate
            except (ValueError, TypeError):
                self.gas_rate = None

        raw_gas_monthly = None
        if config_entry and config_entry.options.get(CONF_GAS_MONTHLY_CHARGE) is not None:
            raw_gas_monthly = config_entry.options.get(CONF_GAS_MONTHLY_CHARGE)
        elif entry_data.get(CONF_GAS_MONTHLY_CHARGE) is not None:
            raw_gas_monthly = entry_data.get(CONF_GAS_MONTHLY_CHARGE)

        self.gas_monthly_charge: float | None = None
        if raw_gas_monthly is not None and not isinstance(raw_gas_monthly, bool):
            try:
                parsed_gas_monthly = float(raw_gas_monthly)
                if math.isfinite(parsed_gas_monthly) and parsed_gas_monthly > 0:
                    self.gas_monthly_charge = parsed_gas_monthly
            except (ValueError, TypeError):
                self.gas_monthly_charge = None

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(hours=DEFAULT_SCAN_INTERVAL_HOURS),
        )

    @property
    def electric_rate(self) -> float:
        """Return effective rate for backwards compatibility."""
        return self.effective_rate

    @property
    def in_update(self) -> bool:
        """Return whether an update cycle is currently running."""
        return getattr(self, "_in_update", False)

    def request_reload_after_update(self) -> None:
        """Schedule a config entry reload once the active update cycle completes."""
        self._reload_after_update = True

    @property
    def is_migrated(self) -> bool:
        """Return whether this entry has been migrated to electric meter subentries."""
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return False
        data = getattr(entry, "data", None)
        return isinstance(data, Mapping) and CONF_ELECTRIC_METER_SLOTS in data

    @property
    def electric_subentries(self) -> list[ConfigSubentry]:
        """Return electric_meter subentries sorted by slot."""
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return []
        raw = getattr(entry, "subentries", None)
        if not isinstance(raw, Mapping):
            return []
        subs = [
            sub
            for sub in raw.values()
            if getattr(sub, "subentry_type", None) == SUBENTRY_TYPE_ELECTRIC_METER
        ]
        return sorted(subs, key=lambda sub: int(sub.data.get("slot", 0)))

    @property
    def discovered_electric_meters(self) -> list[dict[str, Any]]:
        """Return all discovered electric meters (active and inactive)."""
        return extract_electric_meters(getattr(self, "discovered_services", None) or [])

    @property
    def is_gas_migrated(self) -> bool:
        """Return whether this entry has been migrated to gas meter subentries."""
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return False
        data = getattr(entry, "data", None)
        return isinstance(data, Mapping) and CONF_GAS_METER_SLOTS in data

    @property
    def gas_subentries(self) -> list[ConfigSubentry]:
        """Return gas_meter subentries sorted by slot."""
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return []
        raw = getattr(entry, "subentries", None)
        if not isinstance(raw, Mapping):
            return []
        subs = [
            sub
            for sub in raw.values()
            if getattr(sub, "subentry_type", None) == SUBENTRY_TYPE_GAS_METER
        ]
        return sorted(subs, key=lambda sub: int(sub.data.get("slot", 0)))

    @property
    def discovered_gas_meters(self) -> list[dict[str, Any]]:
        """Return all discovered gas meters (active and inactive)."""
        return extract_gas_meters(getattr(self, "discovered_services", None) or [])

    def async_clear_electric_meter_issues(self) -> None:
        """Delete all electric meter repair issues owned by this entry."""
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return
        subentry_ids = set(getattr(self, "_tracked_subentry_issue_ids", set()))
        for sub in self.electric_subentries:
            subentry_ids.add(sub.subentry_id)
        for subentry_id in subentry_ids:
            async_delete_electric_meter_issues(self.hass, entry.entry_id, subentry_id)
        if hasattr(self, "_tracked_subentry_issue_ids"):
            self._tracked_subentry_issue_ids.clear()

    def async_clear_gas_meter_issues(self) -> None:
        """Delete all gas meter repair issues owned by this entry."""
        entry = getattr(self, "config_entry", None)
        if entry is None:
            return
        subentry_ids = set(getattr(self, "_tracked_gas_subentry_issue_ids", set()))
        for sub in self.gas_subentries:
            subentry_ids.add(sub.subentry_id)
        for subentry_id in subentry_ids:
            async_delete_gas_meter_issues(self.hass, entry.entry_id, subentry_id)
        if hasattr(self, "_tracked_gas_subentry_issue_ids"):
            self._tracked_gas_subentry_issue_ids.clear()

    @property
    def has_gas_service(self) -> bool:
        """Return whether service discovery found gas."""
        return any(
            service.get("type_id") == SERVICE_TYPE_GAS
            for service in self.discovered_services
        )

    @property
    def has_gas_energy(self) -> bool:
        """Return whether gas was found on a portal whose "CCF" values are therms."""
        return self.has_gas_service and self.client.base_url in GAS_THERM_PORTALS

    @property
    def has_gas_cost(self) -> bool:
        """Return whether gas cost is available from a custom rate or portal dollar data."""
        if self.gas_rate is not None:
            return True
        records = self._gas_data
        if not records and isinstance(self.data, dict):
            records = self.data.get("gas")
        return bool(
            isinstance(records, list)
            and any(isinstance(r, dict) and r.get("cost") is not None for r in records)
        )

    def has_gas_cost_for_meter(self, internal_id: str) -> bool:
        """Return whether gas cost is available for one migrated gas meter."""
        if self.gas_rate is not None:
            return True
        gas_meters = getattr(self, "_gas_meters_data", None)
        if not isinstance(gas_meters, Mapping) and isinstance(self.data, Mapping):
            gas_meters = self.data.get("gas_meters")
        if not isinstance(gas_meters, Mapping):
            return False
        records = gas_meters.get(internal_id)
        return bool(
            isinstance(records, list)
            and any(isinstance(r, dict) and r.get("cost") is not None for r in records)
        )

    async def async_force_refresh(self) -> None:
        """Trigger an immediate refresh of both electric and gas data."""
        self._last_gas_attempt = None
        await self.async_request_refresh()

    def _dismiss_auth_issues(self) -> None:
        """Dismiss persistent notification and repairs issue once authenticated."""
        if not self.config_entry:
            return
        persistent_notification.async_dismiss(
            self.hass,
            notification_id=f"pseg_reauth_{self.config_entry.entry_id}",
        )
        # Remove the custom repair left by older versions.
        ir.async_delete_issue(
            self.hass,
            DOMAIN,
            f"reauth_required_{self.config_entry.entry_id}",
        )

    def _raise_auth_issues(self, err_msg: str, addon_offline: bool = False) -> None:
        """Raise a persistent notification when authentication is required."""
        entry_id = self.config_entry.entry_id if self.config_entry else "default"
        integration_page = "[Settings > Devices & Services > PSE&G](/config/integrations/integration/pseg)"
        is_cookie_mode = (
            self.entry_data.get(CONF_AUTH_TYPE) == AUTH_TYPE_COOKIE
            or not self.entry_data.get(CONF_USERNAME)
        )
        if is_cookie_mode:
            msg = (
                "Your PSE&G browser cookie has expired. "
                f"Go to {integration_page}, click **Reconfigure**, and update your cookie."
            )
        elif addon_offline:
            msg = (
                "Your PSE&G session has expired and the companion service is not reachable. "
                "Please verify the companion add-on or Docker container is running, or "
                f"go to {integration_page}, click **Reconfigure**, and use a Browser Session Cookie."
            )
        else:
            msg = "Your PSE&G session has expired."
            if self.entry_data.get(CONF_AUTH_TYPE) == AUTH_TYPE_OKTA:
                msg += " Sign-in may require two-factor verification."
            msg += (
                f" Go to {integration_page} and click **Reconfigure** to complete sign-in."
            )
        persistent_notification.async_create(
            self.hass,
            title="PSE&G Authentication Required",
            message=msg,
            notification_id=f"pseg_reauth_{entry_id}",
        )

    async def async_reauthenticate(self) -> ReauthStatus:
        """Attempt silent re-authentication with credentials via companion add-on."""
        username = self.entry_data.get(CONF_USERNAME)
        password = self.entry_data.get(CONF_PASSWORD)
        if not username or not password:
            return ReauthStatus("failed")

        async with self._reauth_lock:
            # If an in-flight re-auth completed while waiting for the lock, do not repeat
            if not self.auth_required:
                return ReauthStatus("success")

            # Guard against rapid retry hammering and utility account lockout
            now = dt_util.utcnow()
            if self._last_reauth_attempt and (now - self._last_reauth_attempt).total_seconds() < 60:
                _LOGGER.warning("PSE&G re-authentication cooldown active; skipping automated attempt")
                return ReauthStatus("skipped_cooldown")

            if self._reauth_failure_count >= 3:
                _LOGGER.warning("Maximum automated re-authentication attempts reached (3); manual reconfiguration required")
                return ReauthStatus("skipped_max_failures")

            # Reset _addon_connected inside the lock, after guards have passed
            self._addon_connected = False

            configured_url = get_valid_auth_server_url(
                self.config_entry.options if self.config_entry else None,
                self.entry_data,
                DEFAULT_AUTH_SERVER_URL,
            )

            # Only probe user-configured companion URL (and local loopback alias if local)
            candidate_urls = [configured_url]
            if "127.0.0.1" in configured_url and "http://localhost:8000" not in candidate_urls:
                candidate_urls.append("http://localhost:8000")
            elif "localhost" in configured_url and "http://127.0.0.1:8000" not in candidate_urls:
                candidate_urls.append("http://127.0.0.1:8000")

            session = async_get_clientsession(self.hass)
            auth_type = self.entry_data.get(CONF_AUTH_TYPE, AUTH_TYPE_MYMETER)

            try:
                for auth_url in candidate_urls:
                    if not is_valid_auth_server_url(auth_url):
                        continue
                    try:
                        async with session.post(
                            f"{auth_url}/login",
                            json={
                                "username": username,
                                "password": password,
                                "auth_type": auth_type,
                                "dispatch_mfa": False,
                            },
                            allow_redirects=False,
                            timeout=aiohttp.ClientTimeout(total=90),
                        ) as resp:
                            self._addon_connected = True
                            if resp.status == 200:
                                res_json = await resp.json()
                                if res_json.get("success") and res_json.get("cookies"):
                                    new_cookies = res_json["cookies"]
                                    self.client.update_cookie(new_cookies)
                                    self.entry_data[CONF_COOKIE] = new_cookies
                                    if self.config_entry:
                                        self.hass.config_entries.async_update_entry(
                                            self.config_entry,
                                            data={**self.config_entry.data, CONF_COOKIE: new_cookies},
                                        )
                                    _LOGGER.info(
                                        "Silent re-authentication successful via %s",
                                        sanitize_url_for_logging(auth_url),
                                    )
                                    self.auth_required = False
                                    self.status = "connected"
                                    self._reauth_failure_count = 0
                                    self._dismiss_auth_issues()
                                    return ReauthStatus("success")
                                elif res_json.get("mfa_required"):
                                    _LOGGER.warning("Silent refresh requires two-factor OTP verification")
                                    return ReauthStatus("failed")
                                else:
                                    _LOGGER.warning(
                                        "Companion returned login failure: %s",
                                        res_json.get("error", "authentication failed"),
                                    )
                                    self._reauth_failure_count += 1
                                    return ReauthStatus("failed")
                            elif 300 <= resp.status < 400:
                                _LOGGER.warning(
                                    "Companion URL %s returned redirect HTTP %s; redirects disallowed for security",
                                    sanitize_url_for_logging(auth_url),
                                    resp.status,
                                )
                                return ReauthStatus("failed")
                            elif resp.status in (401, 403):
                                try:
                                    err_json = await resp.json()
                                except Exception:
                                    err_json = {}
                                if isinstance(err_json, dict) and (
                                    err_json.get("recaptcha_blocked") is True
                                    or "recaptcha_blocked" in str(err_json.get("error", ""))
                                ):
                                    _LOGGER.warning(
                                        "Companion login temporarily blocked by Google reCAPTCHA; will retry on next poll"
                                    )
                                    return ReauthStatus("recaptcha_blocked")
                                _LOGGER.warning(
                                    "Companion returned portal auth rejection HTTP %s during login",
                                    resp.status,
                                )
                                self._reauth_failure_count += 1
                                return ReauthStatus("failed")
                            elif resp.status >= 500:
                                _LOGGER.warning(
                                    "Companion service error HTTP %s during login; will retry on next poll",
                                    resp.status,
                                )
                                return ReauthStatus("companion_error")
                            else:
                                _LOGGER.warning(
                                    "Companion returned unexpected HTTP %s during login",
                                    resp.status,
                                )
                                self._reauth_failure_count += 1
                                return ReauthStatus("failed")
                    except (aiohttp.ClientConnectorError, aiohttp.ClientError, asyncio.TimeoutError, OSError):
                        _LOGGER.debug(
                            "Could not reach auth server at %s",
                            sanitize_url_for_logging(auth_url),
                        )
                        continue
                    except Exception as refresh_err:
                        _LOGGER.warning(
                            "Silent refresh via %s failed: %s",
                            sanitize_url_for_logging(auth_url),
                            refresh_err,
                        )
                        continue

                return ReauthStatus("failed")
            finally:
                # Stamp the cooldown timestamp when the attempt finishes
                self._last_reauth_attempt = dt_util.utcnow()

    def _store_renewed_cookie(self) -> None:
        """Save a cookie MyMeter renewed, so a restart starts from the current session."""
        cookie = self.client.cookie
        if not cookie or cookie == self.entry_data.get(CONF_COOKIE):
            return
        self.entry_data[CONF_COOKIE] = cookie
        if self.config_entry:
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={**self.config_entry.data, CONF_COOKIE: cookie},
            )
        _LOGGER.debug("Stored renewed MyMeter cookie")

    async def async_keep_alive(self, timeout: float = 20) -> bool:
        """Make a request between scheduled updates so MyMeter keeps the session alive.

        Returns False only when the portal could not be reached, so the caller can retry soon.
        """
        # Re-authentication is already pending; pinging a dead session would only repeat it
        if self.auth_required or not self.client.cookie:
            return True
        # An update or backfill is talking to the portal, which keeps the session alive
        # on its own; waiting would only queue pings behind a long backfill
        if self._portal_lock.locked():
            _LOGGER.debug("Keep-alive: skipped, the PSE&G portal is already in use")
            return True
        expired: PsegAuthError | None = None
        async with self._portal_lock:
            try:
                await self.hass.async_add_executor_job(self.client.keep_alive, timeout)
            except PsegConnectionError as err:
                _LOGGER.debug("Keep-alive: PSE&G portal not reachable: %s", err)
                return False
            except PsegAuthError as err:
                if self.hass.is_stopping:
                    return True
                # No more pings until the session is renewed; the regular update path
                # re-authenticates via the add-on or asks the user to
                self.auth_required = True
                expired = err
            else:
                self._store_renewed_cookie()
                _LOGGER.debug("Keep-alive: MyMeter session still valid")
        if expired is not None:
            # Outside the lock: the refresh can run right away and takes the lock itself
            _LOGGER.info("Keep-alive: MyMeter session expired (%s), refreshing", expired)
            await self.async_request_refresh()
        return True

    async def _async_update_data(self) -> Dict[str, Any]:
        """Fetch data from PSE&G."""
        self._in_update = True
        self._reload_after_update = False
        try:
            async with self._portal_lock:
                await self._async_discover_if_needed()
                return await self._async_fetch_and_record()
        finally:
            self._in_update = False
            if self._reload_after_update and self.config_entry is not None:
                self._reload_after_update = False
                self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)

    @property
    def portal_busy(self) -> bool:
        """Return whether a fetch or backfill is using the portal session."""
        return self._portal_lock.locked()

    async def async_refresh_discovery(self) -> list[dict[str, Any]]:
        """Run service discovery under the portal lock and return discovered electric meters."""
        async with self._portal_lock:
            try:
                services = await self.hass.async_add_executor_job(
                    self.client.discover_services
                )
            except (PsegAuthError, PsegConnectionError) as err:
                _LOGGER.warning("Service discovery failed: %s", err)
                return self.discovered_electric_meters
            self._discovery_attempted = True
            self._last_discovery_attempt = dt_util.utcnow()
            if isinstance(services, list) and services:
                self.discovered_services = services
            self._store_renewed_cookie()
            return self.discovered_electric_meters

    async def _async_discover_if_needed(self) -> None:
        """Discover services at the first update and then once every 24 h.

        A replaced meter stays in the 14-day chart for up to two weeks, so only the
        portal's meter list shows the swap in time. The caller holds the portal lock.
        """
        now = dt_util.utcnow()
        if self._discovery_attempted:
            last_attempt = getattr(self, "_last_discovery_attempt", None)
            if last_attempt is not None and (now - last_attempt) < timedelta(hours=24):
                return

        previous_attempt = getattr(self, "_last_discovery_attempt", None)
        self._last_discovery_attempt = now
        try:
            services = await self.hass.async_add_executor_job(
                self.client.discover_services
            )
        except (PsegAuthError, PsegConnectionError) as err:
            if isinstance(err, PsegAuthError):
                self._last_discovery_attempt = previous_attempt
            _LOGGER.warning("Service discovery failed: %s", err)
            return

        self._discovery_attempted = True
        if services:
            self.discovered_services = services

    def _match_subentry_series(self, series_names: list[str]) -> dict[str, str | None]:
        """Match the configured meters to chart series, also if discovery failed."""
        if discovered := self.discovered_electric_meters:
            return match_meter_series(discovered, series_names)
        return match_meter_series(
            [sub.data for sub in self.electric_subentries], series_names, all_known=False
        )

    def _try_migrate_entry(self, data: dict[str, Any]) -> bool:
        """Migrate an existing entry to a slot-1 electric_meter subentry when uniquely identified."""
        if self.config_entry is None or self.is_migrated:
            return False
        discovered_electric = self.discovered_electric_meters
        if not discovered_electric:
            return False

        meter_series_data = data.get("meter_series_data")
        if not isinstance(meter_series_data, Mapping) or not meter_series_data:
            return False

        selected_name = data.get("meter")
        if not isinstance(selected_name, str) or selected_name not in meter_series_data:
            return False

        electric_series_names = filter_electric_series_names(meter_series_data.keys())
        if selected_name not in electric_series_names:
            return False

        matches = match_meter_series(discovered_electric, electric_series_names)
        matched_meters = [
            meter
            for meter in discovered_electric
            if matches.get(meter["internal_id"]) == selected_name
        ]
        if len(matched_meters) != 1:
            _LOGGER.debug(
                "Could not uniquely identify electric meter for automatic migration (matches=%d)",
                len(matched_meters),
            )
            return False

        meter = matched_meters[0]
        internal_id = meter["internal_id"]
        slots = {internal_id: 1}
        next_slot = 2
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={
                **self.config_entry.data,
                CONF_ELECTRIC_METER_SLOTS: slots,
                CONF_ELECTRIC_METER_NEXT_SLOT: next_slot,
            },
        )
        self.entry_data[CONF_ELECTRIC_METER_SLOTS] = slots
        self.entry_data[CONF_ELECTRIC_METER_NEXT_SLOT] = next_slot

        subentry = ConfigSubentry(
            data=MappingProxyType({
                "internal_id": internal_id,
                "meter_number": meter["meter_number"],
                "rate_code": meter.get("rate_code"),
                "slot": 1,
            }),
            subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
            title=meter_title(meter, discovered_electric),
            unique_id=internal_id,
        )
        self.hass.config_entries.async_add_subentry(self.config_entry, subentry)
        _LOGGER.info("Migrated PSE&G account to electric meter subentry (slot 1)")
        return True

    def _check_meter_replacements(
        self, data: Mapping[str, Any]
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """Handle inactive or missing electric meters using the latest discovery list.

        Return the old meter's readings by the new meter's internal_id after a switch.
        """
        if self.config_entry is None or not self.is_migrated:
            return {}
        discovered_electric = self.discovered_electric_meters
        if not discovered_electric:
            # An empty or failed discovery must never count as "gone".
            return {}

        subentries = self.electric_subentries
        if not subentries:
            return {}

        discovered_by_id = {m["internal_id"]: m for m in discovered_electric}
        affected: list[ConfigSubentry] = []
        for sub in subentries:
            mid = sub.data["internal_id"]
            disc = discovered_by_id.get(mid)
            if disc is None or not disc.get("active", True):
                affected.append(sub)
            else:
                ir.async_delete_issue(
                    self.hass,
                    DOMAIN,
                    electric_meter_replaced_issue_id(self.config_entry.entry_id, sub.subentry_id),
                )

        if not affected:
            return {}

        active_meters = [m for m in discovered_electric if m.get("active", True)]
        used_ids = {sub.data["internal_id"] for sub in subentries}

        if (
            len(affected) == 1
            and len(active_meters) == 1
            and active_meters[0]["internal_id"] not in used_ids
            # A meter that was in use next to the old one must not continue its history.
            and not ran_alongside(
                discovered_by_id.get(affected[0].data["internal_id"]), active_meters[0]
            )
        ):
            sub = affected[0]
            new_meter = active_meters[0]
            old_id = sub.data["internal_id"]
            new_id = new_meter["internal_id"]
            slot = int(sub.data["slot"])
            earlier = self._replaced_meter_readings(sub, discovered_by_id.get(old_id), data)
            slots, next_slot = move_meter_slot(
                self.config_entry.data, old_id, new_id, slot
            )
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={
                    **self.config_entry.data,
                    CONF_ELECTRIC_METER_SLOTS: slots,
                    CONF_ELECTRIC_METER_NEXT_SLOT: next_slot,
                },
            )
            self.entry_data[CONF_ELECTRIC_METER_SLOTS] = slots
            self.entry_data[CONF_ELECTRIC_METER_NEXT_SLOT] = next_slot
            self.hass.config_entries.async_update_subentry(
                self.config_entry,
                sub,
                data={
                    "internal_id": new_id,
                    "meter_number": new_meter["meter_number"],
                    "rate_code": new_meter.get("rate_code"),
                    "slot": slot,
                },
                title=meter_title(new_meter, discovered_electric),
                unique_id=new_id,
            )
            async_delete_electric_meter_issues(
                self.hass, self.config_entry.entry_id, sub.subentry_id
            )
            _LOGGER.info(
                "Automatically switched electric meter subentry (slot %s) to replacement meter",
                slot,
            )
            return {new_id: earlier}

        for sub in affected:
            self._tracked_subentry_issue_ids.add(sub.subentry_id)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                electric_meter_replaced_issue_id(self.config_entry.entry_id, sub.subentry_id),
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="electric_meter_replaced",
                translation_placeholders={
                    "meter_title": sub.title,
                    "entry_title": self.config_entry.title,
                },
            )
        return {}

    async def _async_record_meter(self, slot: int, meter_payload: Mapping[str, Any]) -> None:
        """Record one meter's fetched readings into the statistics of its slot."""
        stat_ids = electric_statistic_ids(slot)
        records = meter_payload.get("hourly_records") or meter_payload.get("history_14d")
        if records:
            try:
                await self.async_record_statistics(
                    records,
                    is_backfill=False,
                    consumption_id=stat_ids.consumption_id,
                    cost_id=stat_ids.cost_id,
                    consumption_name=stat_ids.consumption_name,
                    cost_name=stat_ids.cost_name,
                )
            except Exception as stat_err:  # noqa: BLE001
                _LOGGER.warning(
                    "Could not record statistics into LTS for slot %s: %s",
                    slot,
                    stat_err,
                )
        return_records = meter_payload.get("return_hourly_records")
        if return_records:
            try:
                await self.async_record_return_statistics(
                    return_records,
                    is_backfill=False,
                    return_id=stat_ids.return_id,
                    comp_id=stat_ids.comp_id,
                    return_name=stat_ids.return_name,
                    comp_name=stat_ids.comp_name,
                    consumption_id=stat_ids.consumption_id,
                    cost_id=stat_ids.cost_id,
                )
            except Exception as stat_err:  # noqa: BLE001
                _LOGGER.warning(
                    "Could not record return statistics into LTS for slot %s: %s",
                    slot,
                    stat_err,
                )

    def _replaced_meter_readings(
        self, sub: ConfigSubentry, old_meter: Mapping[str, Any] | None, data: Mapping[str, Any]
    ) -> dict[str, list[dict[str, Any]]]:
        """Return what the chart still has from a meter whose slot moves on.

        Readings after the old meter's last day are left out, because the new meter's
        readings belong there.
        """
        meter_series_data = data.get("meter_series_data") or {}
        meters: list[Mapping[str, Any]] = self.discovered_electric_meters
        if old_meter is None:
            old_meter = sub.data
            meters = [*meters, old_meter]
        series_name = match_meter_series(
            meters, filter_electric_series_names(meter_series_data)
        ).get(sub.data["internal_id"])
        if not series_name:
            return {}
        end = portal_date(old_meter.get("end_date"))
        return {
            key: [
                r
                for r in meter_series_data[series_name].get(key) or []
                if end is None or r["date"] <= end.isoformat()
            ]
            for key in RECORDED_SERIES
        }

    async def _async_record_migrated_meters(
        self,
        data: dict[str, Any],
        earlier: Mapping[str, Mapping[str, list[dict[str, Any]]]],
    ) -> None:
        """Match and record statistics for all electric_meter subentries without falling back.

        earlier has a replaced meter's readings by the new meter's internal_id. Both are
        written at once, because a second write could still read the old last sum.
        """
        subentries = self.electric_subentries
        meter_series_data = data.get("meter_series_data")
        if not isinstance(meter_series_data, Mapping):
            meter_series_data = {}

        electric_series_names = filter_electric_series_names(meter_series_data.keys())
        matches = self._match_subentry_series(electric_series_names)

        prev_meters = (
            self._last_valid_data.get("meters", {})
            if isinstance(self._last_valid_data, Mapping)
            and isinstance(self._last_valid_data.get("meters"), Mapping)
            else {}
        )
        meters_data: dict[str, dict[str, Any]] = {}
        self.subentry_match_status = {}
        entry_id = self.config_entry.entry_id if self.config_entry else ""
        entry_title = self.config_entry.title if self.config_entry else ""

        for sub in subentries:
            internal_id = sub.data["internal_id"]
            slot = int(sub.data["slot"])
            meter_number = sub.data["meter_number"]
            series_name = matches.get(internal_id)

            if series_name and series_name in meter_series_data:
                self.subentry_match_status[sub.subentry_id] = True
                if entry_id:
                    ir.async_delete_issue(
                        self.hass,
                        DOMAIN,
                        electric_meter_ambiguous_issue_id(entry_id, sub.subentry_id),
                    )
                meter_payload = dict(meter_series_data[series_name])
                meter_payload["last_updated"] = data.get("last_updated")
                meter_payload["temperature_range"] = data.get("temperature_range")
                meter_payload["next_update"] = data.get("next_update")
                meters_data[internal_id] = meter_payload

                await self._async_record_meter(
                    slot, append_readings(earlier.get(internal_id, {}), meter_payload)
                )
            else:
                self.subentry_match_status[sub.subentry_id] = False
                if internal_id in earlier:
                    await self._async_record_meter(slot, earlier[internal_id])
                if internal_id in prev_meters and isinstance(prev_meters[internal_id], Mapping):
                    kept = dict(prev_meters[internal_id])
                    if "next_update" in data:
                        kept["next_update"] = data["next_update"]
                    meters_data[internal_id] = kept

                # Without the portal's meter list a missing match says nothing.
                if self.discovered_electric_meters and is_ambiguous_meter_match(
                    meter_number, matches, electric_series_names
                ):
                    if entry_id:
                        self._tracked_subentry_issue_ids.add(sub.subentry_id)
                        ir.async_create_issue(
                            self.hass,
                            DOMAIN,
                            electric_meter_ambiguous_issue_id(entry_id, sub.subentry_id),
                            is_fixable=False,
                            is_persistent=False,
                            severity=ir.IssueSeverity.WARNING,
                            translation_key="electric_meter_ambiguous",
                            translation_placeholders={
                                "meter_title": sub.title,
                                "entry_title": entry_title,
                            },
                        )
                else:
                    _LOGGER.debug(
                        "No chart readings for electric meter subentry (slot %s)",
                        slot,
                    )

        data["meters"] = meters_data

    async def _async_process_fetched_data(self, data: dict[str, Any]) -> dict[str, Any]:
        """Process fetched electric data, run migration/replacement, record LTS, and fetch gas."""
        self.next_update_time = dt_util.utcnow() + self.update_interval
        data["next_update"] = self.next_update_time.isoformat()

        was_migrated = self.is_migrated
        if not was_migrated:
            self._try_migrate_entry(data)

        if self.is_migrated:
            earlier = self._check_meter_replacements(data) if was_migrated else {}
            await self._async_record_migrated_meters(data, earlier)
        else:
            records = data.get("hourly_records") or data.get("history_14d")
            if records:
                try:
                    await self.async_record_statistics(records, is_backfill=False)
                except Exception as stat_err:  # noqa: BLE001
                    _LOGGER.warning("Could not record statistics into LTS: %s", stat_err)
            return_records = data.get("return_hourly_records")
            if return_records:
                try:
                    await self.async_record_return_statistics(return_records, is_backfill=False)
                except Exception as stat_err:  # noqa: BLE001
                    _LOGGER.warning("Could not record return statistics into LTS: %s", stat_err)

        await self._async_fetch_gas_if_due(data)
        self._last_valid_data = data
        self.last_successful_update = dt_util.utcnow().isoformat()
        self.effective_rate = data.get("effective_rate", self.effective_rate)
        self.rate_source = data.get("rate_source", self.rate_source)
        self.rate_7d_avg = data.get("rate_7d_avg")
        self.days_used_for_rate = data.get("days_used_for_rate", 0)
        self.auth_required = False
        self.status = "connected"
        self._reauth_failure_count = 0
        self._dismiss_auth_issues()
        self._store_renewed_cookie()
        return data

    async def _async_fetch_and_record(self) -> dict[str, Any]:
        """Fetch the latest data and record statistics; the caller holds the portal lock."""
        try:
            data = await self.hass.async_add_executor_job(
                self.client.fetch_energy_data, 14
            )
            return await self._async_process_fetched_data(data)
        except PsegConnectionError as err:
            self.status = "error"
            _LOGGER.warning("Connection error communicating with PSE&G portal: %s", err)
            raise UpdateFailed(f"Connection error communicating with PSE&G portal: {err}") from err
        except PsegAuthError as err:
            self.auth_required = True
            self.status = "auth_required"
            _LOGGER.warning("Session error: %s. Attempting silent re-authentication...", err)
            reauth_result = await self.async_reauthenticate()
            if reauth_result:
                data = await self.hass.async_add_executor_job(
                    self.client.fetch_energy_data, 14
                )
                # Discovery before the fetch fails the same way when the session has
                # expired, so retry it now that re-authentication succeeded.
                await self._async_discover_if_needed()
                return await self._async_process_fetched_data(data)

            if reauth_result == "skipped_cooldown":
                _LOGGER.info("PSE&G re-authentication cooldown active; pausing automated retry")
                raise UpdateFailed("PSE&G re-authentication cooldown active; temporary pause before retry") from err

            if reauth_result == "recaptcha_blocked":
                self.status = "error"
                raise UpdateFailed(
                    "PSE&G companion login temporarily blocked by Google reCAPTCHA; will retry automatically"
                ) from err

            if reauth_result == "companion_error":
                self.status = "error"
                raise UpdateFailed(
                    "PSE&G companion service returned a temporary error; will retry automatically"
                ) from err

            # Silent re-authentication could not complete -> alert user and trigger Reconfigure
            username = self.entry_data.get(CONF_USERNAME)
            is_cookie_mode = (
                self.entry_data.get(CONF_AUTH_TYPE) == AUTH_TYPE_COOKIE
                or not username
            )
            addon_offline = not getattr(self, "_addon_connected", False) if not is_cookie_mode else False
            self._raise_auth_issues(str(err), addon_offline=addon_offline)
            if is_cookie_mode:
                raise ConfigEntryAuthFailed(
                    "PSE&G browser cookie has expired. Please update your cookie under Settings > Devices & Services > PSE&G > Reconfigure."
                ) from err
            if addon_offline:
                raise ConfigEntryAuthFailed(
                    "PSE&G companion service is unreachable. Please verify the companion add-on or Docker container is running, or re-authenticate under Settings > Devices & Services > PSE&G > Reconfigure."
                ) from err
            raise ConfigEntryAuthFailed(
                "Session expired or MFA required. Please re-authenticate under Settings > Devices & Services > PSE&G."
            ) from err
        except Exception as err:
            self.status = "error"
            raise UpdateFailed(f"Error communicating with PSE&G: {err}") from err

    def _normalize_stat_records(
        self,
        records: list[dict[str, Any]],
        tz: Any,
    ) -> list[dict[str, Any]]:
        """Normalize raw usage records to sorted UTC start datetimes and floats."""
        normalized_records = []
        for r in records:
            start_dt = None
            if "start" in r and r["start"]:
                if isinstance(r["start"], datetime):
                    start_dt = dt_util.as_utc(r["start"])
                elif isinstance(r["start"], (int, float)):
                    start_dt = datetime.fromtimestamp(r["start"], tz=dt_util.UTC)
            elif "date" in r and r["date"]:
                local_dt = datetime.strptime(r["date"], "%Y-%m-%d").replace(tzinfo=tz)
                start_dt = dt_util.as_utc(local_dt)

            if not start_dt:
                continue

            kwh = float(r.get("kwh") or 0.0)
            cost = float(r.get("cost") or 0.0)
            normalized_records.append({"start": start_dt, "kwh": kwh, "cost": cost})

        return sorted(normalized_records, key=lambda x: x["start"])

    async def _apply_historical_rates_to_return_records(
        self,
        sorted_records: list[dict[str, Any]],
        tz: Any,
        *,
        consumption_id: str = f"{DOMAIN}:electricity_consumption",
        cost_id: str = f"{DOMAIN}:electricity_cost",
    ) -> None:
        """Align backfilled return compensation with each day's existing consumption rate."""
        query_start = datetime.min.replace(tzinfo=dt_util.UTC)
        try:
            existing = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                query_start,
                None,
                {consumption_id, cost_id},
                "hour",
                None,
                {"state"},
            )
            if not isinstance(existing, dict):
                return
        except Exception as err:
            _LOGGER.debug("Could not query historical rates for return backfill: %s", err)
            return

        daily_kwh: dict[date, float] = {}
        daily_cost: dict[date, float] = {}
        for stat_id, target in ((consumption_id, daily_kwh), (cost_id, daily_cost)):
            for row in existing.get(stat_id, []) or []:
                start = row.get("start")
                if isinstance(start, (int, float)):
                    start_dt = datetime.fromtimestamp(start, tz=dt_util.UTC)
                elif isinstance(start, datetime):
                    start_dt = dt_util.as_utc(start)
                else:
                    continue
                day = start_dt.astimezone(tz).date()
                target[day] = target.get(day, 0.0) + float(row.get("state") or 0.0)

        for record in sorted_records:
            day = record["start"].astimezone(tz).date()
            day_kwh = daily_kwh.get(day, 0.0)
            day_cost = daily_cost.get(day, 0.0)
            if day_kwh > 0 and day_cost > 0:
                record["cost"] = round(record["kwh"] * (day_cost / day_kwh), 4)

    async def _query_last_stat(
        self,
        stat_id: str,
        tz: Any,
    ) -> tuple[Optional[datetime], float, Optional[date]]:
        """Return (last_start_dt, last_sum, skip_daily_date) for incremental poll appends.

        If the newest stored row is a daily backfill row (at local midnight with >=23h
        spacing from its predecessor), return its local date so subsequent hourly polls
        do not double-count that day.
        """
        def _parse_start(val: Any) -> Optional[datetime]:
            if isinstance(val, (int, float)):
                return datetime.fromtimestamp(val, tz=dt_util.UTC)
            if isinstance(val, datetime):
                return dt_util.as_utc(val)
            return None

        try:
            last_stats = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics,
                self.hass,
                2,
                stat_id,
                True,
                {"sum", "start"},
            )
            rows = last_stats.get(stat_id) or []
            if rows:
                newest_start = _parse_start(rows[0].get("start"))
                last_sum = float(rows[0].get("sum") or 0.0)
                skip_date: Optional[date] = None
                if newest_start is not None and len(rows) >= 2:
                    prev_start = _parse_start(rows[1].get("start"))
                    local_newest = newest_start.astimezone(tz)
                    if (
                        prev_start is not None
                        and local_newest.hour == 0
                        and local_newest.minute == 0
                        and (newest_start - prev_start) >= timedelta(hours=23)
                    ):
                        skip_date = local_newest.date()
                return newest_start, last_sum, skip_date
        except Exception as err:
            _LOGGER.debug("Could not query last statistic for %s: %s", stat_id, err)
        return None, 0.0, None

    async def async_record_return_statistics(
        self,
        records: list[dict[str, Any]],
        is_backfill: bool = False,
        *,
        return_id: str = f"{DOMAIN}:electricity_return",
        comp_id: str = f"{DOMAIN}:electricity_return_compensation",
        return_name: str = "PSE&G Electricity Returned",
        comp_name: str = "PSE&G Electricity Return Compensation",
        consumption_id: str = f"{DOMAIN}:electricity_consumption",
        cost_id: str = f"{DOMAIN}:electricity_cost",
    ) -> int:
        """Import grid-return (solar export) energy and compensation statistics into LTS."""
        if not records:
            return 0

        tz = dt_util.get_time_zone(self.hass.config.time_zone)
        sorted_records = self._normalize_stat_records(records, tz)
        if not sorted_records:
            return 0

        return_meta: StatisticMetaData = {
            "has_mean": False,
            "has_sum": True,
            "mean_type": 0,
            "unit_class": "energy",
            "name": return_name,
            "source": DOMAIN,
            "statistic_id": return_id,
            "unit_of_measurement": "kWh",
        }
        comp_meta: StatisticMetaData = {
            "has_mean": False,
            "has_sum": True,
            "mean_type": 0,
            "unit_class": None,
            "name": comp_name,
            "source": DOMAIN,
            "statistic_id": comp_id,
            "unit_of_measurement": "USD",
        }

        if is_backfill:
            await self._apply_historical_rates_to_return_records(
                sorted_records, tz, consumption_id=consumption_id, cost_id=cost_id
            )
            return await self._async_record_backfill_series(
                sorted_records,
                tz,
                [(return_id, "kwh", return_meta), (comp_id, "cost", comp_meta)],
            )

        def _build_series_stats(
            last_start_dt: Optional[datetime],
            last_sum: float,
            skip_daily_date: Optional[date],
            value_key: str,
        ) -> tuple[list[StatisticData], int]:
            stats: list[StatisticData] = []
            if last_start_dt is None:
                first_start = sorted_records[0]["start"]
                step = timedelta(hours=1)
                if len(sorted_records) > 1 and (sorted_records[1]["start"] - sorted_records[0]["start"]) >= timedelta(days=1):
                    step = timedelta(days=1)
                baseline_dt = first_start - step
                stats.append(StatisticData(start=baseline_dt, state=0.0, sum=0.0))
                running = 0.0
                to_process = sorted_records
            else:
                to_process = [
                    r
                    for r in sorted_records
                    if r["start"] > last_start_dt
                    and (skip_daily_date is None or r["start"].astimezone(tz).date() > skip_daily_date)
                ]
                running = last_sum

            if not to_process and len(stats) <= 1:
                return [], 0

            for r in to_process:
                running += r[value_key]
                stats.append(
                    StatisticData(start=r["start"], state=r[value_key], sum=round(running, 4))
                )
            return stats, len(to_process)

        return_last = await self._query_last_stat(return_id, tz)
        comp_last = await self._query_last_stat(comp_id, tz)
        if comp_last[0] is None:
            await self._apply_historical_rates_to_return_records(
                sorted_records, tz, consumption_id=consumption_id, cost_id=cost_id
            )

        inserted_max = 0
        for stat_id, value_key, meta, last_info in (
            (return_id, "kwh", return_meta, return_last),
            (comp_id, "cost", comp_meta, comp_last),
        ):
            last_start_dt, last_sum, skip_daily_date = last_info
            stats, count = _build_series_stats(last_start_dt, last_sum, skip_daily_date, value_key)
            if stats:
                async_add_external_statistics(self.hass, meta, stats)
                _LOGGER.info(
                    "Added %d return statistics into LTS for %s (%s to %s)",
                    len(stats),
                    stat_id,
                    stats[0]["start"].isoformat(),
                    stats[-1]["start"].isoformat(),
                )
                inserted_max = max(inserted_max, count)
        return inserted_max

    def _match_gas_subentry_series(self, series_names: list[str]) -> dict[str, str | None]:
        """Match configured gas meters to chart series, also if discovery failed."""
        if discovered := self.discovered_gas_meters:
            return match_meter_series(discovered, series_names)
        return match_meter_series(
            [sub.data for sub in self.gas_subentries], series_names, all_known=False
        )

    def _try_migrate_gas_entry(
        self,
        selected_records: list[dict[str, Any]],
        gas_series_data: Mapping[str, list[dict[str, Any]]],
    ) -> bool:
        """Migrate an existing entry to a slot-1 gas_meter subentry when uniquely identified."""
        if self.config_entry is None or self.is_gas_migrated:
            return False
        discovered_gas = self.discovered_gas_meters
        if not discovered_gas or not gas_series_data or not selected_records:
            return False

        selected_name = selected_records[-1].get("meter")
        if not isinstance(selected_name, str) or selected_name not in gas_series_data:
            return False

        matches = match_meter_series(discovered_gas, list(gas_series_data.keys()))
        matched_meters = [
            meter
            for meter in discovered_gas
            if matches.get(meter["internal_id"]) == selected_name
        ]
        if len(matched_meters) != 1:
            _LOGGER.debug(
                "Could not uniquely identify gas meter for automatic migration (matches=%d)",
                len(matched_meters),
            )
            return False

        meter = matched_meters[0]
        internal_id = meter["internal_id"]
        slots = {internal_id: 1}
        next_slot = 2
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={
                **self.config_entry.data,
                CONF_GAS_METER_SLOTS: slots,
                CONF_GAS_METER_NEXT_SLOT: next_slot,
            },
        )
        self.entry_data[CONF_GAS_METER_SLOTS] = slots
        self.entry_data[CONF_GAS_METER_NEXT_SLOT] = next_slot

        subentry = ConfigSubentry(
            data=MappingProxyType({
                "internal_id": internal_id,
                "meter_number": meter["meter_number"],
                "rate_code": meter.get("rate_code"),
                "slot": 1,
            }),
            subentry_type=SUBENTRY_TYPE_GAS_METER,
            title=meter_title(meter, discovered_gas),
            unique_id=internal_id,
        )
        self.hass.config_entries.async_add_subentry(self.config_entry, subentry)
        _LOGGER.info("Migrated PSE&G account to gas meter subentry (slot 1)")
        return True

    def _find_gas_replacement_state(
        self,
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, dict[str, Any]],
        list[ConfigSubentry],
        tuple[ConfigSubentry, dict[str, Any]] | None,
    ]:
        """Inspect discovered gas meters against configured gas subentries."""
        discovered_gas = self.discovered_gas_meters
        subentries = self.gas_subentries
        if not discovered_gas or not subentries:
            return discovered_gas, {}, [], None

        discovered_by_id = {m["internal_id"]: m for m in discovered_gas}
        affected: list[ConfigSubentry] = []
        for sub in subentries:
            mid = sub.data["internal_id"]
            disc = discovered_by_id.get(mid)
            if disc is None or not disc.get("active", True):
                affected.append(sub)

        if not affected:
            return discovered_gas, discovered_by_id, [], None

        active_meters = [m for m in discovered_gas if m.get("active", True)]
        used_ids = {sub.data["internal_id"] for sub in subentries}
        auto_target: tuple[ConfigSubentry, dict[str, Any]] | None = None
        if (
            len(affected) == 1
            and len(active_meters) == 1
            and active_meters[0]["internal_id"] not in used_ids
            and not ran_alongside(
                discovered_by_id.get(affected[0].data["internal_id"]), active_meters[0]
            )
        ):
            auto_target = (affected[0], active_meters[0])
        return discovered_gas, discovered_by_id, affected, auto_target

    def _has_auto_replaceable_gas_meter(self) -> bool:
        """Return whether a gas meter subentry is eligible for automatic replacement."""
        if self.config_entry is None or not self.is_gas_migrated:
            return False
        _, _, _, auto_target = self._find_gas_replacement_state()
        return auto_target is not None

    def _gas_meter_cutoff(self, internal_id: str) -> date | None:
        """Return the stored history cutoff date for a gas meter, or None."""
        data = (
            self.config_entry.data
            if self.config_entry is not None
            and isinstance(getattr(self.config_entry, "data", None), Mapping)
            else self.entry_data
        )
        raw = data.get(CONF_GAS_METER_HISTORY_END) if isinstance(data, Mapping) else None
        if not isinstance(raw, Mapping):
            return None
        value = raw.get(internal_id)
        if not isinstance(value, str):
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None

    def _replaced_gas_meter_readings(
        self,
        sub: ConfigSubentry,
        old_meter: Mapping[str, Any] | None,
        gas_series_data: Mapping[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        """Return billing periods still in the 13-month chart for a replaced gas meter."""
        meters: list[Mapping[str, Any]] = self.discovered_gas_meters
        if old_meter is None:
            old_meter = sub.data
            meters = [*meters, old_meter]
        old_id = sub.data["internal_id"]
        series_name = match_meter_series(meters, list(gas_series_data.keys())).get(
            old_id
        )
        if not series_name or series_name not in gas_series_data:
            return []
        end = portal_date(old_meter.get("end_date"))
        records = [
            r
            for r in gas_series_data[series_name]
            if end is None
            or ((rec_end := record_end_date(r)) is not None and rec_end <= end)
        ]
        return filter_gas_records_after_cutoff(records, self._gas_meter_cutoff(old_id))

    async def _async_check_gas_meter_replacements(
        self, gas_series_data: Mapping[str, list[dict[str, Any]]] | None
    ) -> dict[str, list[dict[str, Any]]]:
        """Handle inactive or missing gas meters using the latest discovery list.

        Return the old meter's billing periods by the new meter's internal_id after a switch.
        """
        if self.config_entry is None or not self.is_gas_migrated:
            return {}
        discovered_gas, discovered_by_id, affected, auto_target = (
            self._find_gas_replacement_state()
        )
        if not discovered_gas:
            # An empty or failed discovery must never count as "gone".
            return {}

        affected_ids = {sub.subentry_id for sub in affected}
        for sub in self.gas_subentries:
            if sub.subentry_id not in affected_ids:
                ir.async_delete_issue(
                    self.hass,
                    DOMAIN,
                    gas_meter_replaced_issue_id(self.config_entry.entry_id, sub.subentry_id),
                )

        if not affected:
            return {}

        if auto_target is not None and gas_series_data is not None:
            sub, new_meter = auto_target
            old_id = sub.data["internal_id"]
            new_id = new_meter["internal_id"]
            slot = int(sub.data["slot"])
            try:
                stored_end = await async_get_last_gas_period_end(self.hass, slot)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Could not read stored gas statistics for slot %s; "
                    "deferring automatic meter switch: %s",
                    slot,
                    err,
                )
                return {}

            earlier = self._replaced_gas_meter_readings(
                sub, discovered_by_id.get(old_id), gas_series_data
            )
            earlier = filter_gas_records_after_cutoff(earlier, stored_end)
            earlier_ends = [
                end for r in earlier if (end := record_end_date(r)) is not None
            ]
            earlier_end = max(earlier_ends) if earlier_ends else None
            cutoff_candidates = [d for d in (stored_end, earlier_end) if d is not None]
            cutoff = max(cutoff_candidates) if cutoff_candidates else None

            slots, next_slot = move_meter_slot(
                self.config_entry.data,
                old_id,
                new_id,
                slot,
                slots_key=CONF_GAS_METER_SLOTS,
                next_slot_key=CONF_GAS_METER_NEXT_SLOT,
            )
            history_end = update_gas_meter_history_end(
                self.config_entry.data, old_id, new_id, cutoff
            )
            new_entry_data = {
                **self.config_entry.data,
                CONF_GAS_METER_SLOTS: slots,
                CONF_GAS_METER_NEXT_SLOT: next_slot,
            }
            if history_end:
                new_entry_data[CONF_GAS_METER_HISTORY_END] = history_end
            else:
                new_entry_data.pop(CONF_GAS_METER_HISTORY_END, None)

            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data=new_entry_data,
            )
            self.entry_data[CONF_GAS_METER_SLOTS] = slots
            self.entry_data[CONF_GAS_METER_NEXT_SLOT] = next_slot
            if history_end:
                self.entry_data[CONF_GAS_METER_HISTORY_END] = history_end
            else:
                self.entry_data.pop(CONF_GAS_METER_HISTORY_END, None)
            self.hass.config_entries.async_update_subentry(
                self.config_entry,
                sub,
                data={
                    "internal_id": new_id,
                    "meter_number": new_meter["meter_number"],
                    "rate_code": new_meter.get("rate_code"),
                    "slot": slot,
                },
                title=meter_title(new_meter, discovered_gas),
                unique_id=new_id,
            )
            async_delete_gas_meter_issues(
                self.hass, self.config_entry.entry_id, sub.subentry_id
            )
            _LOGGER.info(
                "Automatically switched gas meter subentry (slot %s) to replacement meter",
                slot,
            )
            return {new_id: earlier}

        if auto_target is None:
            for sub in affected:
                self._tracked_gas_subentry_issue_ids.add(sub.subentry_id)
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    gas_meter_replaced_issue_id(self.config_entry.entry_id, sub.subentry_id),
                    is_fixable=False,
                    is_persistent=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="gas_meter_replaced",
                    translation_placeholders={
                        "meter_title": sub.title,
                        "entry_title": self.config_entry.title,
                    },
                )
        return {}

    async def _async_record_gas_meter(
        self,
        slot: int,
        records: list[dict[str, Any]],
        *,
        is_backfill: bool = False,
        recompute_gas_cost: bool = False,
    ) -> None:
        """Record one gas meter's billing periods into the statistics of its slot."""
        if not records:
            return
        stat_ids = gas_statistic_ids(slot)
        try:
            await self.async_record_gas_statistics(
                records,
                is_backfill=is_backfill,
                recompute_gas_cost=recompute_gas_cost,
                consumption_id=stat_ids.consumption_id,
                energy_id=stat_ids.energy_id,
                cost_id=stat_ids.cost_id,
                consumption_name=stat_ids.consumption_name,
                energy_name=stat_ids.energy_name,
                cost_name=stat_ids.cost_name,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Could not record gas statistics into LTS for slot %s: %s",
                slot,
                err,
            )

    async def _async_record_migrated_gas_meters(
        self,
        data: dict[str, Any],
        gas_series_data: Mapping[str, list[dict[str, Any]]],
        earlier: Mapping[str, list[dict[str, Any]]],
    ) -> None:
        """Match and record statistics for all gas_meter subentries without falling back.

        earlier has a replaced meter's billing periods by the new meter's internal_id.
        Both are written in the same write so sums continue cleanly without double counting.
        """
        subentries = self.gas_subentries
        gas_series_names = list(gas_series_data.keys())
        matches = self._match_gas_subentry_series(gas_series_names)

        prev_gas_meters = (
            self._gas_meters_data
            if isinstance(getattr(self, "_gas_meters_data", None), Mapping)
            else (
                self._last_valid_data.get("gas_meters", {})
                if isinstance(self._last_valid_data, Mapping)
                and isinstance(self._last_valid_data.get("gas_meters"), Mapping)
                else {}
            )
        )
        gas_meters_data: dict[str, list[dict[str, Any]]] = {}
        self.gas_subentry_match_status = {}
        entry_id = self.config_entry.entry_id if self.config_entry else ""
        entry_title = self.config_entry.title if self.config_entry else ""

        for sub in subentries:
            internal_id = sub.data["internal_id"]
            slot = int(sub.data["slot"])
            meter_number = sub.data["meter_number"]
            series_name = matches.get(internal_id)

            if series_name and series_name in gas_series_data:
                self.gas_subentry_match_status[sub.subentry_id] = True
                if entry_id:
                    ir.async_delete_issue(
                        self.hass,
                        DOMAIN,
                        gas_meter_ambiguous_issue_id(entry_id, sub.subentry_id),
                    )
                meter_records = list(gas_series_data[series_name])
                gas_meters_data[internal_id] = meter_records
                filtered_records = filter_gas_records_after_cutoff(
                    meter_records, self._gas_meter_cutoff(internal_id)
                )
                combined = append_gas_readings(
                    list(earlier.get(internal_id, [])), filtered_records
                )
                await self._async_record_gas_meter(slot, combined)
            else:
                self.gas_subentry_match_status[sub.subentry_id] = False
                if earlier.get(internal_id):
                    await self._async_record_gas_meter(slot, list(earlier[internal_id]))
                if internal_id in prev_gas_meters and isinstance(
                    prev_gas_meters[internal_id], list
                ):
                    gas_meters_data[internal_id] = list(prev_gas_meters[internal_id])

                if self.discovered_gas_meters and is_ambiguous_meter_match(
                    meter_number, matches, gas_series_names
                ):
                    if entry_id:
                        self._tracked_gas_subentry_issue_ids.add(sub.subentry_id)
                        ir.async_create_issue(
                            self.hass,
                            DOMAIN,
                            gas_meter_ambiguous_issue_id(entry_id, sub.subentry_id),
                            is_fixable=False,
                            is_persistent=False,
                            severity=ir.IssueSeverity.WARNING,
                            translation_key="gas_meter_ambiguous",
                            translation_placeholders={
                                "meter_title": sub.title,
                                "entry_title": entry_title,
                            },
                        )
                else:
                    _LOGGER.debug(
                        "No chart readings for gas meter subentry (slot %s)",
                        slot,
                    )

        self._gas_meters_data = gas_meters_data
        data["gas_meters"] = gas_meters_data

    async def _async_fetch_gas_if_due(self, data: dict[str, Any]) -> None:
        """Refresh gas daily, retrying authentication failures on the next poll."""
        gas_migrated = self.is_gas_migrated
        if gas_migrated:
            if not self.gas_subentries:
                self.gas_subentry_match_status = {}
                self._gas_meters_data = {}
                self._last_gas_subentries_key = ()
                data["gas_meters"] = {}
                return
        elif not self.has_gas_service:
            return

        now = dt_util.utcnow()
        subentries_key = (
            tuple((sub.subentry_id, sub.data["internal_id"]) for sub in self.gas_subentries)
            if gas_migrated
            else None
        )
        subentries_changed = (
            gas_migrated
            and self._last_gas_subentries_key is not None
            and not set(subentries_key).issubset(set(self._last_gas_subentries_key))
        )
        need_replacement_fetch = gas_migrated and self._has_auto_replaceable_gas_meter()
        if (
            self._last_gas_attempt
            and now - self._last_gas_attempt < timedelta(hours=24)
            and not subentries_changed
            and not need_replacement_fetch
        ):
            if gas_migrated:
                await self._async_check_gas_meter_replacements(None)
                if self._gas_meters_data is not None:
                    data["gas_meters"] = dict(self._gas_meters_data)
            elif self._gas_data is not None:
                data["gas"] = self._gas_data
            return

        previous_attempt = self._last_gas_attempt
        self._last_gas_attempt = now
        try:
            fetched = await self.hass.async_add_executor_job(
                self.client.fetch_gas_data, 13, True
            )
        except (PsegAuthError, PsegConnectionError) as err:
            if isinstance(err, PsegAuthError):
                self._last_gas_attempt = previous_attempt
            _LOGGER.warning("Could not fetch PSE&G gas usage: %s", err)
            if gas_migrated:
                if self._gas_meters_data is not None:
                    data["gas_meters"] = dict(self._gas_meters_data)
            elif self._gas_data is not None:
                data["gas"] = self._gas_data
            return

        selected_records, gas_series_data = _unpack_gas_fetch(fetched)

        was_gas_migrated = self.is_gas_migrated
        if not was_gas_migrated:
            self._try_migrate_gas_entry(selected_records, gas_series_data)

        if self.is_gas_migrated:
            earlier = (
                await self._async_check_gas_meter_replacements(gas_series_data)
                if was_gas_migrated
                else {}
            )
            await self._async_record_migrated_gas_meters(data, gas_series_data, earlier)
            self._last_gas_subentries_key = tuple(
                (sub.subentry_id, sub.data["internal_id"]) for sub in self.gas_subentries
            )
        else:
            self._gas_data = selected_records
            data["gas"] = selected_records
            try:
                await self.async_record_gas_statistics(selected_records)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Could not record gas statistics into LTS: %s", err)

    async def _async_import_gas_series(
        self,
        statistic_id: str,
        metadata: StatisticMetaData,
        points: list[tuple[datetime, float]],
    ) -> None:
        """Import a sorted gas statistic series, continuing from the prior stored sum."""
        baseline_sum = 0.0
        first_start = points[0][0]
        last_stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics,
            self.hass,
            1000,
            statistic_id,
            True,
            {"sum"},
        )
        previous = []
        for statistic in last_stats.get(statistic_id, []):
            start = statistic.get("start")
            if isinstance(start, (int, float)):
                start = datetime.fromtimestamp(start, tz=dt_util.UTC)
            elif isinstance(start, datetime):
                start = dt_util.as_utc(start)
            else:
                continue
            if start < first_start:
                previous.append((start, float(statistic.get("sum") or 0.0)))
        if previous:
            baseline_sum = max(previous, key=lambda item: item[0])[1]

        statistics: list[StatisticData] = []
        running_sum = baseline_sum
        for start_utc, value in points:
            running_sum += value
            statistics.append(
                StatisticData(
                    start=start_utc,
                    state=value,
                    sum=round(running_sum, 4),
                )
            )

        async_add_external_statistics(self.hass, metadata, statistics)
        _LOGGER.info(
            "Added %d gas billing periods to LTS for %s (%s to %s)",
            len(statistics),
            statistic_id,
            statistics[0]["start"].isoformat(),
            statistics[-1]["start"].isoformat(),
        )

    async def _async_import_gas_energy(
        self,
        points: list[tuple[datetime, float]],
        *,
        energy_id: str = f"{DOMAIN}:gas_energy",
        consumption_id: str = f"{DOMAIN}:gas_consumption",
        energy_name: str = "PSE&G Gas Energy",
    ) -> None:
        """Import gas energy for portals whose reported CCF values are therms.

        Stored in therms where Home Assistant supports them, otherwise in kWh.
        The history is seeded from the slot's gas_consumption statistic on the
        first run, and again when the unit changes: The recorder only relabels
        the statistic then, it does not convert the rows that are already stored.
        """
        if self.client.base_url not in GAS_THERM_PORTALS or not points:
            return

        unit, factor = gas_energy_unit()
        try:
            stored_energy_stats = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics,
                self.hass,
                1000,
                energy_id,
                True,
                {"sum"},
            )
            stored_metadata = await get_instance(self.hass).async_add_executor_job(
                partial(get_metadata, self.hass, statistic_ids={energy_id})
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not read stored gas energy from LTS: %s", err)
            return

        unit_changed = (
            energy_id in stored_metadata
            and stored_metadata[energy_id][1]["unit_of_measurement"] != unit
        )
        if unit_changed or not stored_energy_stats.get(energy_id):
            try:
                stored_consumption_stats = await get_instance(
                    self.hass
                ).async_add_executor_job(
                    get_last_statistics,
                    self.hass,
                    1000,
                    consumption_id,
                    True,
                    {"state"},
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Could not read stored gas consumption from LTS: %s", err
                )
                return

            by_start: dict[datetime, float] = {}
            for statistic in stored_consumption_stats.get(consumption_id, []):
                start = statistic.get("start")
                if isinstance(start, (int, float)) and not isinstance(start, bool):
                    if not math.isfinite(start):
                        continue
                    try:
                        start = datetime.fromtimestamp(start, tz=dt_util.UTC)
                    except (OverflowError, OSError, ValueError):
                        continue
                elif isinstance(start, datetime):
                    start = dt_util.as_utc(start)
                else:
                    continue

                raw_state = statistic.get("state")
                if isinstance(raw_state, bool):
                    continue
                try:
                    state = float(raw_state)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(state):
                    continue
                by_start[start] = state

            for start, ccf in points:
                by_start[start] = ccf
            source_points = sorted(by_start.items(), key=lambda item: item[0])
        else:
            source_points = sorted(points, key=lambda item: item[0])

        energy_points = [
            (start, round(ccf * factor, 4))
            for start, ccf in source_points
        ]
        energy_meta: StatisticMetaData = {
            "has_mean": False,
            "has_sum": True,
            "mean_type": 0,
            "unit_class": "energy",
            "name": energy_name,
            "source": DOMAIN,
            "statistic_id": energy_id,
            "unit_of_measurement": unit,
        }
        try:
            await self._async_import_gas_series(energy_id, energy_meta, energy_points)
        except Exception as err:  # noqa: BLE001
            # The gas cost import that follows must not depend on this one.
            _LOGGER.warning("Could not import gas energy into LTS: %s", err)

    async def async_record_gas_statistics(
        self,
        records: list[dict[str, Any]],
        is_backfill: bool = False,
        recompute_gas_cost: bool = False,
        *,
        consumption_id: str = f"{DOMAIN}:gas_consumption",
        energy_id: str = f"{DOMAIN}:gas_energy",
        cost_id: str = f"{DOMAIN}:gas_cost",
        consumption_name: str = "PSE&G Gas Consumption",
        energy_name: str = "PSE&G Gas Energy",
        cost_name: str = "PSE&G Gas Cost",
    ) -> None:
        """Import gas billing periods into Home Assistant external statistics.

        Daily updates append gas costs only for periods newer than the last
        stored row (exact portal amounts may still upgrade older rows).
        Backfill keeps stored estimates unless ``recompute_gas_cost`` is set.
        """
        if not records:
            return

        normalized = []
        for record in records:
            period_end = record.get("end")
            if isinstance(period_end, datetime):
                local_date = period_end.date()
            elif isinstance(period_end, date):
                local_date = period_end
            else:
                continue
            try:
                ccf = float(record["ccf"])
            except (KeyError, TypeError, ValueError):
                continue
            start_utc = datetime.combine(
                local_date, time.min, tzinfo=PORTAL_TIMEZONE
            ).astimezone(dt_util.UTC)
            normalized.append({"start": start_utc, "ccf": ccf, "record": record})

        if not normalized:
            return

        normalized.sort(key=lambda item: item["start"])
        consumption_meta: StatisticMetaData = {
            "has_mean": False,
            "has_sum": True,
            "mean_type": 0,
            "unit_class": "volume",
            "name": consumption_name,
            "source": DOMAIN,
            "statistic_id": consumption_id,
            "unit_of_measurement": "CCF",
        }
        consumption_points = [(item["start"], item["ccf"]) for item in normalized]
        await self._async_import_gas_series(
            consumption_id,
            consumption_meta,
            consumption_points,
        )
        await self._async_import_gas_energy(
            consumption_points,
            energy_id=energy_id,
            consumption_id=consumption_id,
            energy_name=energy_name,
        )

        try:
            stored_cost_stats = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics,
                self.hass,
                1000,
                cost_id,
                True,
                {"state", "sum"},
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Could not read stored gas costs from LTS: %s", err)
            return

        fetched_starts = {item["start"] for item in normalized}
        # start -> (raw state, readable state or None, sum)
        stored_rows: dict[datetime, tuple[Any, float | None, float]] = {}
        for statistic in stored_cost_stats.get(cost_id, []):
            start = statistic.get("start")
            if isinstance(start, (int, float)) and not isinstance(start, bool):
                start = datetime.fromtimestamp(start, tz=dt_util.UTC)
            elif isinstance(start, datetime):
                start = dt_util.as_utc(start)
            else:
                continue
            raw_state = statistic.get("state")
            try:
                state: float | None = float(raw_state)
                if not math.isfinite(state):
                    raise ValueError("non-finite state")
            except (TypeError, ValueError):
                state = None
                if start in fetched_starts:
                    _LOGGER.warning(
                        "Stored gas cost at %s has no readable value; "
                        "recomputing that period",
                        start.isoformat(),
                    )
            try:
                stored_sum = float(statistic.get("sum") or 0.0)
            except (TypeError, ValueError):
                stored_sum = 0.0
            if not math.isfinite(stored_sum):
                stored_sum = 0.0
            stored_rows[start] = (raw_state, state, stored_sum)

        calculated: list[tuple[datetime, float, bool]] = []
        for item in normalized:
            calculated_cost, is_exact_cost = calculate_gas_cost(
                item["record"],
                self.gas_rate,
                self.gas_monthly_charge,
                decimals=4,
            )
            if calculated_cost is not None:
                calculated.append((item["start"], calculated_cost, is_exact_cost))

        if not calculated:
            return

        cost_meta: StatisticMetaData = {
            "has_mean": False,
            "has_sum": True,
            "mean_type": 0,
            "unit_class": None,
            "name": cost_name,
            "source": DOMAIN,
            "statistic_id": cost_id,
            "unit_of_measurement": "USD",
        }

        if is_backfill:
            cost_points: list[tuple[datetime, float]] = []
            for start, cost, is_exact_cost in calculated:
                stored = stored_rows.get(start)
                if (
                    not is_exact_cost
                    and not recompute_gas_cost
                    and stored is not None
                    and stored[1] is not None
                ):
                    cost = stored[1]
                cost_points.append((start, cost))
            await self._async_import_gas_series(cost_id, cost_meta, cost_points)
            return

        # Daily update: append only periods newer than the last stored row, like
        # async_record_statistics, so manual "Adjust a statistic" edits (which
        # change sum) survive. Older periods are rewritten only to upgrade a
        # row to an exact portal amount or to repair an unreadable row.
        last_stored_start = max(stored_rows) if stored_rows else None
        to_write: dict[datetime, float] = {}
        for start, cost, is_exact_cost in calculated:
            if last_stored_start is None or start > last_stored_start:
                to_write[start] = cost
                continue
            stored = stored_rows.get(start)
            unreadable = stored is not None and stored[1] is None
            upgrade = is_exact_cost and (
                stored is None
                or (stored[1] is not None and abs(stored[1] - cost) > GAS_COST_EXACT_TOLERANCE)
            )
            if unreadable or upgrade:
                to_write[start] = cost

        if not to_write:
            _LOGGER.debug("No new gas cost statistics to record for %s", cost_id)
            return

        # A rewritten row changes the running sum, so later stored rows are
        # shifted by the same delta (state untouched) to keep the series
        # continuous and any manual sum adjustment intact.
        statistics: list[StatisticData] = []
        prev_sum = 0.0
        offset = 0.0
        for start in sorted(set(stored_rows) | set(to_write)):
            stored = stored_rows.get(start)
            value = to_write.get(start)
            if value is None:
                row_sum = stored[2] + offset
                if abs(offset) >= 0.00005:
                    statistics.append(
                        StatisticData(start=start, state=stored[1], sum=round(row_sum, 4))
                    )
                prev_sum = row_sum
                continue
            if stored is None:
                row_sum = prev_sum + value
                offset += value
            elif stored[1] is not None:
                delta = value - stored[1]
                row_sum = stored[2] + offset + delta
                offset += delta
            else:
                row_sum = prev_sum + value
                offset = row_sum - stored[2]
            prev_sum = row_sum
            statistics.append(
                StatisticData(start=start, state=value, sum=round(row_sum, 4))
            )

        async_add_external_statistics(self.hass, cost_meta, statistics)
        _LOGGER.info(
            "Added %d gas cost rows to LTS for %s (%s to %s)",
            len(statistics),
            cost_id,
            statistics[0]["start"].isoformat(),
            statistics[-1]["start"].isoformat(),
        )

    async def async_record_statistics(
        self,
        records: list[dict[str, Any]],
        is_backfill: bool = False,
        *,
        consumption_id: str = f"{DOMAIN}:electricity_consumption",
        cost_id: str = f"{DOMAIN}:electricity_cost",
        consumption_name: str = "PSE&G Electricity Consumption",
        cost_name: str = "PSE&G Electricity Cost",
    ) -> int:
        """Import energy statistics and return the number of records inserted."""
        if not records:
            return 0

        tz = dt_util.get_time_zone(self.hass.config.time_zone)

        # Normalize records to UTC start datetime and float values
        normalized_records = []
        for r in records:
            start_dt = None
            if "start" in r and r["start"]:
                if isinstance(r["start"], datetime):
                    start_dt = dt_util.as_utc(r["start"])
                elif isinstance(r["start"], (int, float)):
                    start_dt = datetime.fromtimestamp(r["start"], tz=dt_util.UTC)
            elif "date" in r and r["date"]:
                local_dt = datetime.strptime(r["date"], "%Y-%m-%d").replace(tzinfo=tz)
                start_dt = dt_util.as_utc(local_dt)

            if not start_dt:
                continue

            kwh = float(r.get("kwh") or 0.0)
            cost = float(r.get("cost") or 0.0)
            normalized_records.append({"start": start_dt, "kwh": kwh, "cost": cost})

        if not normalized_records:
            return 0

        sorted_records = sorted(normalized_records, key=lambda x: x["start"])

        consumption_meta: StatisticMetaData = {
            "has_mean": False,
            "has_sum": True,
            "mean_type": 0,
            "unit_class": "energy",
            "name": consumption_name,
            "source": DOMAIN,
            "statistic_id": consumption_id,
            "unit_of_measurement": "kWh",
        }

        cost_meta: StatisticMetaData = {
            "has_mean": False,
            "has_sum": True,
            "mean_type": 0,
            "unit_class": None,
            "name": cost_name,
            "source": DOMAIN,
            "statistic_id": cost_id,
            "unit_of_measurement": "USD",
        }

        if is_backfill:
            return await self._async_record_backfill_statistics(
                sorted_records,
                tz,
                consumption_id,
                cost_id,
                consumption_meta,
                cost_meta,
            )

        # Check existing external statistics in Home Assistant
        last_stat_start_dt, last_consumption_sum, skip_daily_date = await self._query_last_stat(consumption_id, tz)
        _, last_cost_sum, _ = await self._query_last_stat(cost_id, tz)

        consumption_stats: list[StatisticData] = []
        cost_stats: list[StatisticData] = []

        if is_backfill or last_stat_start_dt is None:
            # Full backfill or fresh initialization
            first_start = sorted_records[0]["start"]
            step = timedelta(hours=1)
            if len(sorted_records) > 1:
                diff = sorted_records[1]["start"] - sorted_records[0]["start"]
                if diff >= timedelta(days=1):
                    step = timedelta(days=1)

            baseline_dt = first_start - step
            consumption_stats.append(
                StatisticData(
                    start=baseline_dt,
                    state=0.0,
                    sum=0.0,
                )
            )
            cost_stats.append(
                StatisticData(
                    start=baseline_dt,
                    state=0.0,
                    sum=0.0,
                )
            )
            running_consumption = 0.0
            running_cost = 0.0
            records_to_process = sorted_records
        else:
            # Incremental append: strictly process records newer than the latest recorded statistic
            records_to_process = [
                r
                for r in sorted_records
                if r["start"] > last_stat_start_dt
                and (skip_daily_date is None or r["start"].astimezone(tz).date() > skip_daily_date)
            ]
            running_consumption = last_consumption_sum
            running_cost = last_cost_sum

        if not records_to_process and len(consumption_stats) <= 1:
            _LOGGER.debug("No new statistics to record (all records <= %s)", last_stat_start_dt)
            return 0

        for r in records_to_process:
            start_utc = r["start"]
            kwh = r["kwh"]
            cost = r["cost"]

            running_consumption += kwh
            running_cost += cost

            consumption_stats.append(
                StatisticData(
                    start=start_utc,
                    state=kwh,
                    sum=round(running_consumption, 4),
                )
            )
            cost_stats.append(
                StatisticData(
                    start=start_utc,
                    state=cost,
                    sum=round(running_cost, 4),
                )
            )

        async_add_external_statistics(self.hass, consumption_meta, consumption_stats)
        async_add_external_statistics(self.hass, cost_meta, cost_stats)
        _LOGGER.info(
            "Added %d external statistics into LTS for %s and %s (%s to %s)",
            len(consumption_stats),
            consumption_id,
            cost_id,
            consumption_stats[0]["start"].isoformat(),
            consumption_stats[-1]["start"].isoformat(),
        )
        return len(records_to_process)

    async def _async_record_backfill_statistics(
        self,
        records: list[dict[str, Any]],
        tz: Any,
        consumption_id: str,
        cost_id: str,
        consumption_meta: StatisticMetaData,
        cost_meta: StatisticMetaData,
    ) -> int:
        """Insert missing daily rows, rechain sums, and return the inserted count."""
        return await self._async_record_backfill_series(
            records,
            tz,
            [
                (consumption_id, "kwh", consumption_meta),
                (cost_id, "cost", cost_meta),
            ],
        )

    async def _async_record_backfill_series(
        self,
        records: list[dict[str, Any]],
        tz: Any,
        series_specs: list[tuple[str, str, StatisticMetaData]],
    ) -> int:
        """Insert missing daily rows, rechain sums for one or more statistics, and return inserted count."""
        query_start = datetime.min.replace(tzinfo=dt_util.UTC)
        stat_ids = {stat_id for stat_id, _, _ in series_specs}

        try:
            existing = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                query_start,
                None,
                stat_ids,
                "hour",
                None,
                {"state", "sum"},
            )
            if not isinstance(existing, dict):
                raise TypeError("Recorder returned an invalid statistics result")

            existing_by_id: dict[str, list[dict[str, Any]]] = {}
            existing_days_by_id: dict[str, set[date]] = {}
            for statistic_id in stat_ids:
                rows = existing.get(statistic_id, [])
                if not isinstance(rows, list):
                    raise TypeError(f"Recorder returned invalid rows for {statistic_id}")
                normalized_rows = []
                stat_days: set[date] = set()
                for row in rows:
                    start = row["start"]
                    if isinstance(start, (int, float)):
                        start = datetime.fromtimestamp(start, tz=dt_util.UTC)
                    elif isinstance(start, datetime):
                        start = dt_util.as_utc(start)
                    else:
                        raise TypeError(f"Recorder returned an invalid start for {statistic_id}")
                    normalized_rows.append(
                        {
                            "start": start,
                            "state": float(row["state"]),
                            "sum": float(row["sum"]),
                        }
                    )
                    if float(row["state"]) != 0:
                        stat_days.add(start.astimezone(tz).date())
                existing_by_id[statistic_id] = normalized_rows
                existing_days_by_id[statistic_id] = stat_days
        except Exception as err:
            _LOGGER.error(
                "Could not read existing PSE&G statistics; backfill was not recorded: %s",
                err,
            )
            raise HomeAssistantError(
                "Could not read existing PSE&G statistics; backfill was not recorded."
            ) from err

        def rechain_for_stat(
            statistic_id: str,
            key: str,
            records_to_insert: list[dict[str, Any]],
        ) -> list[StatisticData]:
            """Keep existing interval amounts and rebuild sums after the insert point."""
            first_insert = records_to_insert[0]["start"]
            first_insert_day = first_insert.astimezone(tz).date()
            anchor_start = dt_util.as_utc(
                datetime.combine(
                    first_insert_day - timedelta(days=1),
                    time.min,
                    tzinfo=tz,
                )
            )
            rows = existing_by_id[statistic_id]
            prior_rows = [row for row in rows if row["start"] < first_insert]
            running = (
                max(prior_rows, key=lambda row: row["start"])["sum"]
                if prior_rows
                else 0.0
            )
            merged = {
                row["start"]: {"start": row["start"], "state": row["state"]}
                for row in rows
                if row["start"] >= first_insert
            }
            for record in records_to_insert:
                merged[record["start"]] = {
                    "start": record["start"],
                    "state": record[key],
                }

            output: list[StatisticData] = []
            if not prior_rows:
                merged[anchor_start] = {
                    "start": anchor_start,
                    "state": 0.0,
                }
            for start in sorted(merged):
                row = merged[start]
                running += row["state"]
                output.append(
                    StatisticData(
                        start=start,
                        state=row["state"],
                        sum=round(running, 4),
                    )
                )
            return output

        inserted_max = 0
        for stat_id, key, meta in series_specs:
            stat_existing_days = existing_days_by_id[stat_id]
            records_to_insert = [
                record
                for record in records
                if record["start"].astimezone(tz).date() not in stat_existing_days
            ]
            if not records_to_insert:
                _LOGGER.debug("Backfill contains no days without existing statistics for %s", stat_id)
                continue
            stats = rechain_for_stat(stat_id, key, records_to_insert)
            async_add_external_statistics(self.hass, meta, stats)
            inserted_max = max(inserted_max, len(records_to_insert))
        return inserted_max

    async def async_backfill_history(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        recompute_gas_cost: bool = False,
    ) -> int:
        """Fetch and import historical data into Long-Term Statistics."""
        async with self._portal_lock:
            return await self._async_backfill_history(
                start_date, end_date, recompute_gas_cost
            )

    async def _async_backfill_history(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        recompute_gas_cost: bool = False,
    ) -> int:
        """Run the backfill; the caller holds the portal lock."""
        now = dt_util.now()
        if not end_date:
            end_date_str = now.strftime("%Y-%m-%d")
        elif hasattr(end_date, "strftime"):
            end_date_str = end_date.strftime("%Y-%m-%d")
        else:
            end_date_str = str(end_date).strip()

        if not start_date:
            start_dt = now - timedelta(days=730)
            start_date_str = start_dt.strftime("%Y-%m-%d")
        elif hasattr(start_date, "strftime"):
            start_date_str = start_date.strftime("%Y-%m-%d")
        else:
            start_date_str = str(start_date).strip()

        _LOGGER.info(
            "Starting PSE&G historical backfill from %s to %s...",
            start_date_str,
            end_date_str,
        )

        migrated = self.is_migrated
        subentries = self.electric_subentries if migrated else []

        async def _fetch_history(per_meter: bool) -> Any:
            if per_meter:
                return await self.hass.async_add_executor_job(
                    self.client.fetch_history_range,
                    start_date_str,
                    end_date_str,
                    90,
                    True,
                )
            return await self.hass.async_add_executor_job(
                self.client.fetch_history_range,
                start_date_str,
                end_date_str,
                90,
            )

        fetched_history: Any = None
        if not migrated or subentries:
            try:
                fetched_history = await _fetch_history(migrated)
            except PsegAuthError as auth_err:
                self.auth_required = True
                self.status = "auth_required"
                _LOGGER.warning(
                    "Session expired during history backfill (%s). Attempting silent re-authentication...",
                    auth_err,
                )
                reauth_res = await self.async_reauthenticate()
                if reauth_res:
                    fetched_history = await _fetch_history(migrated)
                elif reauth_res == "skipped_cooldown":
                    raise HomeAssistantError("PSE&G re-authentication cooldown active; please retry backfill in a moment") from auth_err
                elif reauth_res == "recaptcha_blocked":
                    raise HomeAssistantError(
                        "PSE&G companion login temporarily blocked by Google reCAPTCHA; please retry backfill later"
                    ) from auth_err
                elif reauth_res == "companion_error":
                    raise HomeAssistantError(
                        "PSE&G companion service returned a temporary error; please retry backfill in a moment"
                    ) from auth_err
                else:
                    self.auth_required = True
                    self.status = "auth_required"
                    is_cookie_mode = (
                        self.entry_data.get(CONF_AUTH_TYPE) == AUTH_TYPE_COOKIE
                        or not self.entry_data.get(CONF_USERNAME)
                    )
                    addon_offline = not getattr(self, "_addon_connected", False) if not is_cookie_mode else False
                    self._raise_auth_issues(str(auth_err), addon_offline=addon_offline)
                    if self.config_entry:
                        self.config_entry.async_start_reauth(self.hass)
                    if is_cookie_mode:
                        raise HomeAssistantError(
                            "PSE&G session cookie has expired. Please re-authenticate under Settings > Devices & Services > PSE&G > Reconfigure."
                        ) from auth_err
                    if addon_offline:
                        raise HomeAssistantError(
                            "PSE&G companion service is unreachable. Please verify the companion add-on or Docker container is running, "
                            "or re-authenticate under Settings > Devices & Services > PSE&G > Reconfigure."
                        ) from auth_err
                    raise HomeAssistantError(
                        "Session expired or authentication failed. Please re-authenticate under Settings > Devices & Services > PSE&G."
                    ) from auth_err

        inserted_count = 0
        if migrated:
            records_by_series = fetched_history if isinstance(fetched_history, Mapping) else {}
            if subentries and not records_by_series:
                _LOGGER.warning(
                    "No historical records returned from PSE&G for %s to %s",
                    start_date_str,
                    end_date_str,
                )
            elif subentries:
                electric_series_names = filter_electric_series_names(records_by_series.keys())
                matches = self._match_subentry_series(electric_series_names)
                for sub in subentries:
                    internal_id = sub.data["internal_id"]
                    slot = int(sub.data["slot"])
                    series_name = matches.get(internal_id)
                    meter_records = records_by_series.get(series_name) if series_name else None
                    if not meter_records:
                        if not series_name and is_ambiguous_meter_match(
                            sub.data["meter_number"], matches, electric_series_names
                        ):
                            _LOGGER.warning(
                                "Skipping backfill for ambiguous electric meter (slot %s)",
                                slot,
                            )
                        else:
                            _LOGGER.debug(
                                "No backfill records for electric meter (slot %s)",
                                slot,
                            )
                        continue
                    stat_ids = electric_statistic_ids(slot)
                    try:
                        inserted_count += await self.async_record_statistics(
                            meter_records,
                            is_backfill=True,
                            consumption_id=stat_ids.consumption_id,
                            cost_id=stat_ids.cost_id,
                            consumption_name=stat_ids.consumption_name,
                            cost_name=stat_ids.cost_name,
                        )
                        return_records = [
                            {
                                "date": r["date"],
                                "start": r.get("start"),
                                "kwh": r["return_kwh"],
                                "cost": r.get("return_cost", 0.0),
                            }
                            for r in meter_records
                            if "return_kwh" in r
                        ]
                        if return_records:
                            await self.async_record_return_statistics(
                                return_records,
                                is_backfill=True,
                                return_id=stat_ids.return_id,
                                comp_id=stat_ids.comp_id,
                                return_name=stat_ids.return_name,
                                comp_name=stat_ids.comp_name,
                                consumption_id=stat_ids.consumption_id,
                                cost_id=stat_ids.cost_id,
                            )
                    except HomeAssistantError:
                        raise
                    except Exception as stat_err:  # noqa: BLE001
                        _LOGGER.warning(
                            "Could not backfill electric statistics for slot %s: %s",
                            slot,
                            stat_err,
                        )
                        continue

                    if self._last_valid_data is not None:
                        meters_cache = self._last_valid_data.setdefault("meters", {})
                        meter_state = meters_cache.setdefault(
                            internal_id, {"meter": series_name}
                        )
                        latest_record = meter_records[-1]
                        meter_state["history_14d"] = meter_records[-14:]
                        meter_state["latest_date"] = latest_record["date"]
                        meter_state["latest_kwh"] = latest_record["kwh"]
                        meter_state["latest_cost"] = latest_record["cost"]
                        if len(meter_records) > 1:
                            prev_record = meter_records[-2]
                            meter_state["previous_date"] = prev_record["date"]
                            meter_state["previous_kwh"] = prev_record["kwh"]
                            meter_state["previous_cost"] = prev_record["cost"]
        else:
            records = fetched_history
            if not records:
                _LOGGER.warning("No historical records returned from PSE&G for %s to %s", start_date_str, end_date_str)
                return 0

            inserted_count = await self.async_record_statistics(records, is_backfill=True)

            return_records = [
                {
                    "date": r["date"],
                    "start": r.get("start"),
                    "kwh": r["return_kwh"],
                    "cost": r.get("return_cost", 0.0),
                }
                for r in records
                if "return_kwh" in r
            ]
            if return_records:
                await self.async_record_return_statistics(return_records, is_backfill=True)

            # Update coordinator state if backfill includes latest readings
            latest_record = records[-1]
            if self._last_valid_data is not None:
                self._last_valid_data["history_14d"] = records[-14:]
                self._last_valid_data["latest_date"] = latest_record["date"]
                self._last_valid_data["latest_kwh"] = latest_record["kwh"]
                self._last_valid_data["latest_cost"] = latest_record["cost"]
                if len(records) > 1:
                    prev_record = records[-2]
                    self._last_valid_data["previous_date"] = prev_record["date"]
                    self._last_valid_data["previous_kwh"] = prev_record["kwh"]
                    self._last_valid_data["previous_cost"] = prev_record["cost"]

        # Also backfill Natural Gas billing periods across the requested window
        gas_migrated = self.is_gas_migrated
        gas_subentries = self.gas_subentries if gas_migrated else []
        if (gas_migrated and gas_subentries) or (not gas_migrated and self.has_gas_service):
            try:
                parsed_start = datetime.strptime(start_date_str, "%Y-%m-%d").date()
                span_days = max(0, (now.date() - parsed_start).days)
                months_back = max(13, min(36, (span_days // 30) + 2))
            except ValueError:
                months_back = 25
            try:
                if gas_migrated:
                    fetched_gas = await self.hass.async_add_executor_job(
                        self.client.fetch_gas_data, months_back, True
                    )
                    _, gas_series_data = _unpack_gas_fetch(fetched_gas)
                    if gas_series_data:
                        self._last_gas_attempt = dt_util.utcnow()
                        gas_series_names = list(gas_series_data.keys())
                        matches = self._match_gas_subentry_series(gas_series_names)
                        gas_meters_cache = (
                            dict(self._gas_meters_data)
                            if isinstance(getattr(self, "_gas_meters_data", None), Mapping)
                            else {}
                        )
                        for sub in gas_subentries:
                            internal_id = sub.data["internal_id"]
                            slot = int(sub.data["slot"])
                            series_name = matches.get(internal_id)
                            meter_records = (
                                gas_series_data.get(series_name) if series_name else None
                            )
                            if not meter_records:
                                if not series_name and is_ambiguous_meter_match(
                                    sub.data["meter_number"], matches, gas_series_names
                                ):
                                    _LOGGER.warning(
                                        "Skipping backfill for ambiguous gas meter (slot %s)",
                                        slot,
                                    )
                                else:
                                    _LOGGER.debug(
                                        "No backfill records for gas meter (slot %s)",
                                        slot,
                                    )
                                continue
                            filtered_records = filter_gas_records_after_cutoff(
                                meter_records, self._gas_meter_cutoff(internal_id)
                            )
                            await self._async_record_gas_meter(
                                slot,
                                filtered_records,
                                is_backfill=True,
                                recompute_gas_cost=recompute_gas_cost,
                            )
                            gas_meters_cache[internal_id] = list(meter_records)
                        self._gas_meters_data = gas_meters_cache
                        if self._last_valid_data is not None:
                            self._last_valid_data["gas_meters"] = dict(gas_meters_cache)
                        _LOGGER.info(
                            "Completed PSE&G gas backfill across %d subentries (months_back=%d)",
                            len(gas_subentries),
                            months_back,
                        )
                else:
                    gas_records = await self.hass.async_add_executor_job(
                        self.client.fetch_gas_data, months_back
                    )
                    if gas_records:
                        self._gas_data = gas_records
                        self._last_gas_attempt = dt_util.utcnow()
                        await self.async_record_gas_statistics(
                            gas_records,
                            is_backfill=True,
                            recompute_gas_cost=recompute_gas_cost,
                        )
                        if self._last_valid_data is not None:
                            self._last_valid_data["gas"] = gas_records
                        _LOGGER.info(
                            "Completed PSE&G gas backfill: %d billing periods imported (months_back=%d)",
                            len(gas_records),
                            months_back,
                        )
            except Exception as gas_err:  # noqa: BLE001
                _LOGGER.warning("Could not backfill PSE&G gas history: %s", gas_err)

        if self._last_valid_data is not None:
            self.async_set_updated_data(self._last_valid_data)

        _LOGGER.info("Completed PSE&G backfill: daily statistics imported: %d", inserted_count)
        return inserted_count
