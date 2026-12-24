"""Tests for matching the meter list to chart series."""

import json
from pathlib import Path

import pytest

import tests.conftest  # noqa: F401
from custom_components.pseg.discovery import parse_meters
from custom_components.pseg.meters import match_meter_series, split_series_name

FIXTURES = Path(__file__).parent / "fixtures"


def meter(internal_id, number, rate=None):
    """Make a discovered meter."""
    return {"internal_id": internal_id, "meter_number": number, "rate_code": rate}


@pytest.mark.parametrize(("name", "expected"), [
    ("Meter #123", ("123", "")),
    ("Meter #123g (194)", ("123g", "(194)")),
    ("Meter #123 (Residential Service (RS))", ("123", "(Residential Service (RS))")),
    ("123 (PGBRSGH)", ("123", "(PGBRSGH)")),
    ("", None),
    ("Meter #", None),
    ("Meter #   ", None),
])
def test_split_series_name(name, expected):
    assert split_series_name(name) == expected


def test_unique_number_matches_whatever_the_rate():
    meters = [meter("a", "1", "(PEBRS - Residential Service (RS))"), meter("b", "2")]
    names = ["Temperature", "Meter #1 (Other)", "Meter #2 (194)"]
    assert match_meter_series(meters, names) == {
        "a": "Meter #1 (Other)", "b": "Meter #2 (194)",
    }


def test_number_must_match_completely():
    meters = [meter("a", "123"), meter("g", "123g")]
    assert match_meter_series(meters, ["Meter #123g (194)"]) == {
        "a": None, "g": "Meter #123g (194)",
    }


def test_net_metered_series_count_as_one():
    name = "Meter #1 (Residential Service (RS))"
    assert match_meter_series([meter("a", "1")], [name, name]) == {"a": name}


def test_long_island_rate_wording():
    meters = [
        meter("g", "123g", "(194-g - 194)"),
        meter("off", "123", "Off-Peak - (194 - 194)"),
        meter("old", "123", "(180 - 180)"),
    ]
    off_peak = "Meter #123 (194) - Off-Peak"
    assert match_meter_series(meters, [off_peak]) == {
        "g": None, "off": off_peak, "old": None,
    }
    names = ["Meter #123 (180)", "Meter #123g (194)", off_peak]
    assert match_meter_series(meters, names) == {
        "g": "Meter #123g (194)", "off": off_peak, "old": "Meter #123 (180)",
    }


def test_shorter_series_rate_matches_shared_number():
    meters = [
        meter("rs", "1", "(PEBRS - Residential Service (RS))"),
        meter("rhs", "1", "(PEBRHS - Residential Heating Service (RHS))"),
    ]
    names = ["Meter #1 (Residential Heating Service (RHS))", "Meter #1 (Residential Service (RS))"]
    assert match_meter_series(meters, names) == {"rs": names[1], "rhs": names[0]}


def test_equal_rate_is_preferred_over_partial_rate():
    meters = [meter("off", "1", "Off-Peak - (194 - 194)"), meter("plain", "1", "(194 - 194)")]
    assert match_meter_series(meters, ["Meter #1 (194)"]) == {
        "off": None, "plain": "Meter #1 (194)",
    }


@pytest.mark.parametrize(("rates", "names"), [
    # Both meters fit the only series.
    (["Off-Peak - (194)", "On-Peak - (194)"], ["Meter #1 (194)"]),
    # Both meters have the same rate.
    (["(194)", "(194)"], ["Meter #1 (194)"]),
    # Shared number without any rate.
    ([None, None], ["Meter #1", "Meter #1 (194)"]),
    # Two series, one without a rate and one with another rate.
    (["(194)"], ["Meter #1", "Meter #1 (180)"]),
    # Shared number where one meter's rate is missing (could match the same series).
    (["(194)", None], ["Meter #1 (194)"]),
    (["(194)", "(180)", ""], ["Meter #1 (194)", "Meter #1 (180)"]),
    # One meter, but two series that both fit.
    (["Off-Peak - (194)"], ["Meter #1 (194)", "Meter #1 (Off-Peak)"]),
])
def test_ambiguous_meters_are_not_guessed(rates, names):
    meters = [meter(str(index), "1", rate) for index, rate in enumerate(rates)]
    assert set(match_meter_series(meters, names).values()) == {None}


def test_leftover_series_is_not_given_to_the_remaining_meter():
    meters = [meter("off", "1", "Off-Peak - (194)"), meter("on", "1", "On-Peak - (194)")]
    names = ["Meter #1 (194) - Off-Peak", "Meter #1 (194)"]
    assert match_meter_series(meters, names) == {"off": names[0], "on": None}


def test_case_is_ignored():
    meters = [meter("off", "12G", "OFF-PEAK - (194)"), meter("on", "12G", "On-Peak - (194)")]
    names = ["Meter #12g (194) - Off-Peak", "Meter #12g (194) - ON-PEAK"]
    assert match_meter_series(meters, names) == {"off": names[0], "on": names[1]}


def test_gas_fixture_meters_match_their_series():
    meters = parse_meters(json.loads((FIXTURES / "chart_gas.json").read_text()))
    series = json.loads((FIXTURES / "chartdata_gas.json").read_text())["Data"]["series"]
    names = [item["name"] for item in series if item.get("name")]
    result = match_meter_series(meters, names)
    assert result == {"1000008": series[1]["name"], "1000011": series[2]["name"]}
