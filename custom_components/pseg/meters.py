"""Match the portal's meter list to the meter series of a chart."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import Any, NamedTuple

from .const import (
    CONF_ELECTRIC_METER_NEXT_SLOT,
    CONF_ELECTRIC_METER_SLOTS,
    CONF_GAS_METER_HISTORY_END,
    DOMAIN,
    SERVICE_TYPE_ELECTRIC,
    SERVICE_TYPE_GAS,
)

# The parts of a meter's chart data that are recorded as statistics.
RECORDED_SERIES = ("hourly_records", "history_14d", "return_hourly_records")


class ElectricStatisticIds(NamedTuple):
    """Statistic IDs and metadata names for one electric meter slot."""

    consumption_id: str
    cost_id: str
    consumption_name: str
    cost_name: str
    return_id: str
    comp_id: str
    return_name: str
    comp_name: str


class GasStatisticIds(NamedTuple):
    """Statistic IDs and metadata names for one gas meter slot."""

    consumption_id: str
    energy_id: str
    cost_id: str
    consumption_name: str
    energy_name: str
    cost_name: str


def slot_suffix(slot: int) -> str:
    """Return the ID suffix for a slot (empty for slot 1, '_n' for slot n >= 2)."""
    return "" if slot == 1 else f"_{slot}"


def slot_name_suffix(slot: int) -> str:
    """Return the display name suffix for a slot (empty for slot 1, ' n' for slot n >= 2)."""
    return "" if slot == 1 else f" {slot}"


def electric_statistic_ids(slot: int) -> ElectricStatisticIds:
    """Return the external statistic IDs and names for an electric meter slot."""
    suffix = slot_suffix(slot)
    name_suffix = slot_name_suffix(slot)
    return ElectricStatisticIds(
        consumption_id=f"{DOMAIN}:electricity_consumption{suffix}",
        cost_id=f"{DOMAIN}:electricity_cost{suffix}",
        consumption_name=f"PSE&G Electricity Consumption{name_suffix}",
        cost_name=f"PSE&G Electricity Cost{name_suffix}",
        return_id=f"{DOMAIN}:electricity_return{suffix}",
        comp_id=f"{DOMAIN}:electricity_return_compensation{suffix}",
        return_name=f"PSE&G Electricity Returned{name_suffix}",
        comp_name=f"PSE&G Electricity Return Compensation{name_suffix}",
    )


def gas_statistic_ids(slot: int) -> GasStatisticIds:
    """Return the external statistic IDs and names for a gas meter slot."""
    suffix = slot_suffix(slot)
    name_suffix = slot_name_suffix(slot)
    return GasStatisticIds(
        consumption_id=f"{DOMAIN}:gas_consumption{suffix}",
        energy_id=f"{DOMAIN}:gas_energy{suffix}",
        cost_id=f"{DOMAIN}:gas_cost{suffix}",
        consumption_name=f"PSE&G Gas Consumption{name_suffix}",
        energy_name=f"PSE&G Gas Energy{name_suffix}",
        cost_name=f"PSE&G Gas Cost{name_suffix}",
    )


def _extract_service_meters(service: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return all meter dicts from one discovered service entry."""
    if not service:
        return []
    meters = service.get("meters")
    if not isinstance(meters, list):
        return []
    return [dict(m) for m in meters if isinstance(m, Mapping)]


def extract_electric_meters(services: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return all discovered electric meters (active and inactive) from services."""
    service_list = [s for s in services if isinstance(s, Mapping)]
    electric = next(
        (
            service
            for service in service_list
            if str(service.get("label") or "").casefold() == "electric"
        ),
        None,
    )
    if electric is None:
        electric = next(
            (
                service
                for service in service_list
                if service.get("type_id") == SERVICE_TYPE_ELECTRIC
            ),
            None,
        )
    return _extract_service_meters(electric)


def extract_gas_meters(services: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return all discovered gas meters (active and inactive) from services."""
    service_list = [s for s in services if isinstance(s, Mapping)]
    gas = next(
        (
            service
            for service in service_list
            if service.get("type_id") == SERVICE_TYPE_GAS
        ),
        None,
    )
    if gas is None:
        gas = next(
            (
                service
                for service in service_list
                if service.get("type_id") != SERVICE_TYPE_ELECTRIC
                and str(service.get("label") or "").casefold() in ("natural gas", "gas")
            ),
            None,
        )
    return _extract_service_meters(gas)


def filter_electric_series_names(series_names: Iterable[str]) -> list[str]:
    """Return only electric meter chart series names ('Meter #...')."""
    return [
        name
        for name in series_names
        if isinstance(name, str) and name.startswith("Meter #")
    ]


def meter_title(
    meter: Mapping[str, Any],
    all_meters: Iterable[Mapping[str, Any]],
) -> str:
    """Return 'Meter <number>', plus the rate code if another meter shares the number."""
    number = str(meter["meter_number"]).strip()
    target_id = str(meter.get("internal_id") or "")
    number_folded = number.casefold()
    duplicate = False
    for other in all_meters:
        if not isinstance(other, Mapping):
            continue
        other_number = str(other.get("meter_number") or "").strip().casefold()
        other_id = str(other.get("internal_id") or "")
        if other_number == number_folded and other_id != target_id:
            duplicate = True
            break
    rate_code = (meter.get("rate_code") or "").strip()
    if duplicate and rate_code:
        return f"Meter {number} - {rate_code}"
    return f"Meter {number}"


def allocate_meter_slot(
    entry_data: Mapping[str, Any],
    internal_id: str,
    *,
    slots_key: str = CONF_ELECTRIC_METER_SLOTS,
    next_slot_key: str = CONF_ELECTRIC_METER_NEXT_SLOT,
) -> tuple[int, dict[str, int], int]:
    """Return (slot, updated_slots, updated_next_slot) for adding a meter.

    Reuses the meter's previous slot if it was ever configured on this account;
    otherwise assigns next_slot and increments next_slot.
    """
    raw_slots = entry_data.get(slots_key) or {}
    slots: dict[str, int] = {str(k): int(v) for k, v in raw_slots.items()}
    raw_next = entry_data.get(next_slot_key)
    next_slot = max(int(raw_next) if raw_next is not None else 1, max(slots.values(), default=0) + 1)
    if internal_id in slots:
        slot = slots[internal_id]
        next_slot = max(next_slot, slot + 1)
    else:
        slot = next_slot
        slots[internal_id] = slot
        next_slot = slot + 1
    return slot, slots, next_slot


def move_meter_slot(
    entry_data: Mapping[str, Any],
    old_internal_id: str,
    new_internal_id: str,
    slot: int,
    *,
    slots_key: str = CONF_ELECTRIC_METER_SLOTS,
    next_slot_key: str = CONF_ELECTRIC_METER_NEXT_SLOT,
) -> tuple[dict[str, int], int]:
    """Move an existing slot from old_internal_id to new_internal_id.

    Removes old_internal_id from the slot map so re-adding it later gets a new slot.
    If new_internal_id previously held another slot, that slot number is dropped and
    next_slot is never lowered, so that old slot number is never reused.
    """
    raw_slots = entry_data.get(slots_key) or {}
    slots: dict[str, int] = {str(k): int(v) for k, v in raw_slots.items()}
    raw_next = entry_data.get(next_slot_key)
    next_slot = max(
        int(raw_next) if raw_next is not None else 1,
        max(slots.values(), default=0) + 1,
        slot + 1,
    )
    slots.pop(old_internal_id, None)
    slots[new_internal_id] = int(slot)
    return slots, next_slot


def portal_date(value: Any) -> date | None:
    """Parse a date from the portal's meter list."""
    try:
        return datetime.strptime(str(value), "%m/%d/%Y").date()
    except ValueError:
        return None


def ran_alongside(old_meter: Mapping[str, Any] | None, new_meter: Mapping[str, Any]) -> bool:
    """Return True if the new meter was already in use well before the old one ended.

    Such a meter is a second meter, not the replacement of the old one. Without
    both dates there is no evidence for that, so the result is False.
    """
    ended = portal_date((old_meter or {}).get("end_date"))
    started = portal_date(new_meter.get("start_date"))
    return bool(ended and started and started < ended - timedelta(days=7))


def append_readings(
    earlier: Mapping[str, list[dict[str, Any]]], payload: Mapping[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """Return the readings to record: The earlier meter's, then the newer ones of payload."""
    result = {}
    for key in RECORDED_SERIES:
        old, new = earlier.get(key) or [], payload.get(key) or []
        if old:
            field = "start" if old[-1].get("start") else "date"
            last = max(r[field] for r in old if r.get(field))
            new = [r for r in new if r.get(field) and r[field] > last]
        result[key] = [*old, *new]
    return result


def record_end_date(record: Mapping[str, Any]) -> date | None:
    """Return a gas billing record's end date as a date, or None."""
    end = record.get("end")
    if isinstance(end, datetime):
        return end.date()
    if isinstance(end, date):
        return end
    return None


def filter_gas_records_after_cutoff(
    records: Iterable[dict[str, Any]], cutoff: date | None
) -> list[dict[str, Any]]:
    """Return gas billing periods whose end date is strictly after cutoff."""
    if cutoff is None:
        return list(records)
    return [
        r
        for r in records
        if (end := record_end_date(r)) is not None and end > cutoff
    ]


def update_gas_meter_history_end(
    entry_data: Mapping[str, Any],
    old_internal_id: str,
    new_internal_id: str,
    cutoff: date | None,
) -> dict[str, str]:
    """Return updated gas_meter_history_end map when a slot moves to new_internal_id.

    Drops old_internal_id (which no longer owns the slot) and sets new_internal_id's
    cutoff (or clears it when cutoff is None), leaving all other meters untouched.
    """
    raw = entry_data.get(CONF_GAS_METER_HISTORY_END)
    history_end: dict[str, str] = (
        {str(k): str(v) for k, v in raw.items()}
        if isinstance(raw, Mapping)
        else {}
    )
    history_end.pop(old_internal_id, None)
    if cutoff is not None:
        history_end[new_internal_id] = cutoff.isoformat()
    else:
        history_end.pop(new_internal_id, None)
    return history_end


def append_gas_readings(
    earlier: list[dict[str, Any]], new_records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return gas billing periods to record: earlier meter's, then newer ones of new_records."""
    if not earlier:
        return list(new_records)
    old_ends = [end for r in earlier if (end := record_end_date(r)) is not None]
    if not old_ends:
        return list(new_records)
    last_end = max(old_ends)
    newer = [
        r
        for r in new_records
        if (end := record_end_date(r)) is not None and end > last_end
    ]
    return [*earlier, *newer]


def is_ambiguous_meter_match(
    meter_number: str,
    matches: Mapping[str, str | None],
    series_names: Iterable[str],
) -> bool:
    """Return True if an unmatched series in the chart has this meter number."""
    matched_names = {name for name in matches.values() if name is not None}
    target = str(meter_number).strip().casefold()
    for name in series_names:
        if name in matched_names:
            continue
        parts = split_series_name(name)
        if parts and parts[0].casefold() == target:
            return True
    return False


def split_series_name(name: str) -> tuple[str, str] | None:
    """Return the meter number and rate text of a chart series name.

    Electric series are named like "Meter #123 (194)", gas series like "123 (PGBRSGH)".
    """
    text = name.strip()
    if text.startswith("Meter #"):
        text = text.removeprefix("Meter #").strip()
    parts = text.split(None, 1)
    if not parts:
        return None
    return (parts[0], parts[1] if len(parts) > 1 else "")


def rate_tokens(rate: str | None) -> frozenset[str]:
    """Return the words and codes of a rate text, ignoring order, case and punctuation.

    The meter list and the chart word the same rate differently, for example
    "Off-Peak - (194 - 194)" and "(194) - Off-Peak".
    """
    return frozenset(re.findall(r"[a-z0-9]+", (rate or "").casefold()))


def match_meter_series(
    meters: Iterable[Mapping[str, Any]],
    series_names: Iterable[str],
    *,
    all_known: bool = True,
) -> dict[str, str | None]:
    """Return the chart series name for each meter's internal_id, or None.

    Pass all meters from discovery, including inactive ones, because a meter
    number can only be trusted if no other meter shares it. The rate is compared
    only if a number has several meters or series, or if all_known is False: Then
    the list may lack a meter that shares the number. A meter without a unique
    match gets None instead of a guess. Net-metered accounts have two series with
    the same name, which count as one.
    """
    meters_by_number: dict[str, dict[str, frozenset[str]]] = {}
    for meter in meters:
        number = str(meter["meter_number"]).casefold()
        meters_by_number.setdefault(number, {})[meter["internal_id"]] = rate_tokens(
            meter.get("rate_code")
        )

    series_by_number: dict[str, dict[str, frozenset[str]]] = {}
    for name in series_names:
        if parts := split_series_name(name):
            number, rate = parts
            series_by_number.setdefault(number.casefold(), {})[name] = rate_tokens(rate)

    result: dict[str, str | None] = {}
    for number, rates in meters_by_number.items():
        series = series_by_number.get(number, {})
        if all_known and len(rates) == 1 and len(series) == 1:
            result[next(iter(rates))] = next(iter(series))
        else:
            result.update(_match_by_rate(rates, series))
    return result


def _match_by_rate(
    rates: dict[str, frozenset[str]], series: dict[str, frozenset[str]]
) -> dict[str, str | None]:
    """Match meters that share a number by their rate."""
    result: dict[str, str | None] = dict.fromkeys(rates)
    # A meter without a rate could be any of them.
    if any(not rate for rate in rates.values()):
        return result
    # Equal rates first. After that the series may leave out part of the meter
    # list's text, for example the "PEBRS" of "PEBRS - Residential Service (RS)".
    for is_match in (frozenset.__eq__, frozenset.issubset):
        used = set(result.values())
        pairs = [
            (internal_id, name)
            for internal_id, rate in rates.items()
            for name, series_rate in series.items()
            if name not in used and series_rate and is_match(series_rate, rate)
        ]
        ids = [internal_id for internal_id, _ in pairs]
        names = [name for _, name in pairs]
        for internal_id, name in pairs:
            # Meters that already have a series still count here: a leftover series
            # that fits them too is ambiguous.
            if result[internal_id] is None and ids.count(internal_id) == names.count(name) == 1:
                result[internal_id] = name
    return result
