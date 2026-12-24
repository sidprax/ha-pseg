"""Match the portal's meter list to the meter series of a chart."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any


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
    meters: Iterable[dict[str, Any]], series_names: Iterable[str]
) -> dict[str, str | None]:
    """Return the chart series name for each meter's internal_id, or None.

    Pass all meters from discovery, including inactive ones, because a meter
    number can only be trusted if no other meter shares it. The rate is compared
    only if a number has several meters or series. A meter without a unique match gets None instead of
    a guess. Net-metered accounts have two series with the same name, which count
    as one.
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
        if len(rates) == 1 and len(series) == 1:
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
