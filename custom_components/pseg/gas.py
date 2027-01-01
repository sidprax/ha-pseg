"""Parse billing-period gas usage and cost from MyMeter chart data."""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any

from bs4 import BeautifulSoup


def _numeric_value(point: Any) -> float | None:
    """Return a finite numeric chart value."""
    if not isinstance(point, dict):
        return None
    value = point.get("y")
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _billing_date(value: Any) -> date | None:
    """Parse a portal-local billing date."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%m/%d/%Y").date()
    except ValueError:
        return None


def parse_gas_dollar_usage_type(chart_response: Any) -> str | None:
    """Return the UsageType option value for Dollar ($) if the gas chart exposes it.

    Primary PSE&G accounts expose a <select name="UsageType"> containing both
    Consumption (CCF) (value="1") and Dollar ($) (value="3"). Invited secondary
    MyMeter accounts without billing access receive <input type="hidden"
    name="UsageType" value="1" />, in which case None is returned.
    """
    if not isinstance(chart_response, dict):
        return None
    ajax_results = chart_response.get("AjaxResults")
    if not isinstance(ajax_results, list):
        return None

    for result in ajax_results:
        if (
            not isinstance(result, dict)
            or result.get("Action") != "Replace"
            or not isinstance(result.get("Value"), str)
        ):
            continue
        soup = BeautifulSoup(result["Value"], "html.parser")
        select = soup.find("select", attrs={"name": "UsageType"})
        if select is None:
            continue
        for option in select.find_all("option"):
            value = option.get("value")
            label = option.get_text(" ", strip=True)
            if (
                isinstance(value, str)
                and value.strip()
                and ("$" in label or "dollar" in label.casefold())
            ):
                return value.strip()
    return None


def parse_gas_meters(data: Any) -> list[list[dict[str, Any]]]:
    """Return the valid billing periods of every gas meter series, sorted by start date."""
    chart_data = data.get("Data") if isinstance(data, dict) else None
    series_list = chart_data.get("series") if isinstance(chart_data, dict) else None
    if not isinstance(series_list, list):
        raise TypeError("Gas chart response is missing chart series")

    candidates = []
    for series in series_list:
        if not isinstance(series, dict):
            continue
        meter = series.get("name")
        if not isinstance(meter, str) or not meter.strip():
            continue
        tooltip = series.get("tooltip")
        suffix = tooltip.get("valueSuffix", "") if isinstance(tooltip, dict) else ""
        if "ccf" not in str(suffix).casefold():
            continue

        records = []
        for point in series.get("data") or []:
            ccf = _numeric_value(point)
            hs = point.get("hs") if isinstance(point, dict) else None
            start = _billing_date(hs.get("start")) if isinstance(hs, dict) else None
            end = _billing_date(hs.get("end")) if isinstance(hs, dict) else None
            if ccf is None or start is None or end is None:
                continue
            records.append({
                "start": start,
                "end": end,
                "ccf": ccf,
                "meter": meter,
            })
        if records:
            candidates.append(sorted(records, key=lambda record: record["start"]))
    return candidates


def parse_gas_data(data: Any) -> list[dict[str, Any]]:
    """Choose the best gas meter series and return its valid billing periods."""
    candidates = parse_gas_meters(data)
    if not candidates:
        return []

    positive = [
        records for records in candidates
        if any(record["ccf"] > 0 for record in records)
    ]
    return max(positive or candidates, key=lambda records: records[-1]["start"])


def parse_gas_cost_data(
    data: Any, *, meter: str | None = None, allow_fallback: bool = True
) -> dict[tuple[date, date], float]:
    """Extract billing-period dollar costs keyed by (start, end) from Dollar ($) ChartData.

    When allow_fallback is False, only a Dollar series whose name matches ``meter``
    is returned (never another meter's series).
    """
    chart_data = data.get("Data") if isinstance(data, dict) else None
    series_list = chart_data.get("series") if isinstance(chart_data, dict) else None
    if not isinstance(series_list, list):
        return {}

    candidates: list[tuple[str, dict[tuple[date, date], float]]] = []
    for series in series_list:
        if not isinstance(series, dict):
            continue
        name = series.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        tooltip = series.get("tooltip")
        prefix = tooltip.get("valuePrefix", "") if isinstance(tooltip, dict) else ""
        if "$" not in str(prefix):
            continue

        costs: dict[tuple[date, date], float] = {}
        for point in series.get("data") or []:
            amount = _numeric_value(point)
            hs = point.get("hs") if isinstance(point, dict) else None
            start = _billing_date(hs.get("start")) if isinstance(hs, dict) else None
            end = _billing_date(hs.get("end")) if isinstance(hs, dict) else None
            if amount is None or start is None or end is None:
                continue
            costs[(start, end)] = round(amount, 4)
        if costs:
            candidates.append((name, costs))

    if not candidates:
        return {}

    if not allow_fallback:
        if meter is None:
            return {}
        matched = [costs for name, costs in candidates if name == meter]
        return matched[0] if matched else {}

    if meter is not None:
        matched = [costs for name, costs in candidates if name == meter]
        if matched:
            return matched[0]

    positive = [
        costs for _, costs in candidates
        if any(amount > 0 for amount in costs.values())
    ]
    pool = positive or [costs for _, costs in candidates]
    return max(pool, key=lambda costs: max(start for start, _ in costs))


def billing_period_days(start: Any, end: Any) -> int | None:
    """Return inclusive day count between billing period start and end dates."""
    if start is None or end is None:
        return None
    start_d = start.date() if isinstance(start, datetime) else start
    end_d = end.date() if isinstance(end, datetime) else end
    if hasattr(end_d, "__sub__") and hasattr(start_d, "year") and hasattr(end_d, "year"):
        days = (end_d - start_d).days + 1
        return days if days > 0 else None
    return None


def calculate_gas_cost(
    record: dict[str, Any],
    gas_rate: float | None,
    gas_monthly_charge: float | None = None,
    *,
    decimals: int = 4,
) -> tuple[float | None, bool]:
    """Return (cost_usd, is_exact_portal_cost) for a gas billing period.

    Uses exact portal dollar amounts when present on the record. Falls back to
    ``ccf * gas_rate`` plus any optional ``gas_monthly_charge`` prorated by
    ``billing_period_days / 30.0`` when portal dollar data is unavailable
    (for example on invited secondary accounts without billing access).
    """
    portal_cost = record.get("cost")
    if portal_cost is not None and not isinstance(portal_cost, bool):
        try:
            parsed = float(portal_cost)
        except (TypeError, ValueError):
            parsed = math.nan
        if math.isfinite(parsed):
            return round(parsed, decimals), bool(record.get("is_exact_cost"))

    if gas_rate is not None:
        ccf = record.get("ccf")
        if ccf is None or isinstance(ccf, bool):
            return None, False
        try:
            ccf_val = float(ccf)
        except (TypeError, ValueError):
            return None, False
        if not math.isfinite(ccf_val):
            return None, False
        total = ccf_val * gas_rate
        if (
            isinstance(gas_monthly_charge, (int, float))
            and not isinstance(gas_monthly_charge, bool)
            and math.isfinite(gas_monthly_charge)
            and gas_monthly_charge > 0
        ):
            days = billing_period_days(record.get("start"), record.get("end")) or 30
            total += gas_monthly_charge * (days / 30.0)
        return round(total, decimals), False

    return None, False


def attach_gas_costs(
    records: list[dict[str, Any]],
    cost_by_period: dict[tuple[date, date], float],
) -> list[dict[str, Any]]:
    """Return gas records enriched with portal dollar costs where period dates match."""
    if not cost_by_period:
        return records
    enriched: list[dict[str, Any]] = []
    for record in records:
        key = (record.get("start"), record.get("end"))
        if key in cost_by_period:
            enriched.append({**record, "cost": cost_by_period[key], "is_exact_cost": True})
        else:
            enriched.append(record)
    return enriched
