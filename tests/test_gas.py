"""Tests for New Jersey natural gas usage."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch
from zoneinfo import ZoneInfo

import pytest
import requests

import tests.conftest  # noqa: F401
from custom_components.pseg import coordinator as coordinator_module
from custom_components.pseg.const import (
    CONF_GAS_RATE,
    DOMAIN,
    KWH_PER_THERM,
    PORTAL_URL_LI,
    PORTAL_URL_NJ,
)
from custom_components.pseg.coordinator import PsegDataUpdateCoordinator
from custom_components.pseg.gas import (
    attach_gas_costs,
    parse_gas_cost_data,
    parse_gas_data,
    parse_gas_dollar_usage_type,
    parse_gas_meters,
)
from custom_components.pseg.pseg_client import (
    PsegAuthError,
    PsegClient,
    PsegConnectionError,
)
from custom_components.pseg.sensor import (
    PsegGasConsumptionSensor,
    PsegGasCostSensor,
    PsegGasEnergySensor,
    async_setup_entry,
)
from custom_components.pseg.util import get_portal_url

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name):
    """Load an anonymized or synthetic chart response."""
    return json.loads((FIXTURES / name).read_text())


def portal_response(data=None, *, status=200):
    """Return a minimal portal response."""
    response = MagicMock()
    response.status_code = status
    response.url = "https://mysmartenergy.nj.pseg.com/Dashboard/ChartData"
    response.is_redirect = status == 302
    response.raise_for_status.return_value = None
    response.json.return_value = data
    return response


def test_parse_anonymized_zero_gas_billing_periods():
    records = parse_gas_data(fixture("chartdata_gas.json"))

    assert len(records) == 3
    assert records[0] == {
        "start": date(2026, 7, 14),
        "end": date(2026, 8, 11),
        "ccf": 0.0,
        "meter": "000000000007 (PGBRSGH)",
    }
    assert records[-1]["start"] == date(2026, 9, 11)


def test_parse_prefers_positive_meter_and_keeps_its_zero_periods():
    records = parse_gas_data(fixture("chartdata_gas_nonzero.json"))

    assert [record["meter"] for record in records] == [
        "000000000042 (PGBRSGH)",
        "000000000042 (PGBRSGH)",
    ]
    assert [record["ccf"] for record in records] == [120.5, 0.0]
    assert records[1]["end"] == date(2026, 9, 10)


def test_parse_uses_latest_meter_when_all_readings_are_zero():
    chart = fixture("chartdata_gas.json")
    chart["Data"]["series"][2]["data"] = [
        {
            "x": 1793481600000,
            "y": 0,
            "hs": {"start": "10/10/2026", "end": "11/8/2026"},
        }
    ]

    assert parse_gas_data(chart)[0]["meter"] == "000000000010 (PGBRSGH)"


def test_parse_gas_meters_returns_every_meter_sorted():
    chart = fixture("chartdata_gas_nonzero.json")
    for series in chart["Data"]["series"]:
        series["data"] = list(reversed(series.get("data") or []))

    meters = parse_gas_meters(chart)
    assert len({records[0]["meter"] for records in meters}) == len(meters) == 2
    for records in meters:
        assert records == sorted(records, key=lambda record: record["start"])
    assert parse_gas_data(chart) in meters


def test_parse_rejects_missing_series():
    with pytest.raises(TypeError, match="missing chart series"):
        parse_gas_data({})


def test_parse_identifies_gas_by_suffix_not_meter_rate_code():
    chart = fixture("chartdata_gas_nonzero.json")
    series = chart["Data"]["series"]
    series[3]["tooltip"]["valueSuffix"] = " kWh"
    series[3]["data"][0]["y"] = 200
    series[1]["name"] = "other gas meter"
    series[1]["data"][0]["y"] = 5
    series[2]["tooltip"] = {}

    records = parse_gas_data(chart)
    assert all(record["meter"] == "other gas meter" for record in records)
    assert records[0]["ccf"] == 5


def test_fetch_gas_data_selects_gas_and_restores_electric():
    client = PsegClient(cookie="MM_SID=abc")
    chart_data = fixture("chartdata_gas_nonzero.json")
    with (
        patch.object(client, "_get_verification_token", return_value="token"),
        patch.object(client.session, "get", side_effect=[
            portal_response(), portal_response(chart_data), portal_response()
        ]) as get,
        patch.object(client.session, "post", return_value=portal_response()) as post,
    ):
        records = client.fetch_gas_data()

    assert len(records) == 2
    assert get.call_args_list[0].kwargs["params"] == {"ServiceType": 4}
    assert set(get.call_args_list[1].kwargs["params"]) == {"_"}
    assert get.call_args_list[2].kwargs["params"] == {"ServiceType": 1}
    assert post.call_args.kwargs["data"]["UsageType"] == "1"
    assert post.call_args.kwargs["data"]["Start"] <= post.call_args.kwargs["data"]["End"]


def test_fetch_gas_data_restores_electric_after_chart_error():
    client = PsegClient(cookie="MM_SID=abc")
    with (
        patch.object(client, "_get_verification_token", return_value="token"),
        patch.object(client.session, "get", return_value=portal_response()) as get,
        patch.object(client.session, "post", side_effect=requests.ConnectionError("down")),
        pytest.raises(PsegConnectionError),
    ):
        client.fetch_gas_data()

    assert [call.kwargs["params"]["ServiceType"] for call in get.call_args_list] == [4, 1]


def test_fetch_gas_data_raises_auth_error_for_portal_redirect():
    client = PsegClient(cookie="MM_SID=abc")
    redirect = portal_response({"AjaxResults": [{"Action": "Redirect"}]})
    with (
        patch.object(client, "_get_verification_token", return_value="token"),
        patch.object(
            client.session, "get",
            side_effect=[portal_response(), redirect, portal_response()],
        ) as get,
        patch.object(client.session, "post", return_value=portal_response()),
        pytest.raises(PsegAuthError),
    ):
        client.fetch_gas_data()

    assert get.call_args_list[-1].kwargs["params"] == {"ServiceType": 1}


def make_coordinator(services):
    """Create a coordinator whose executor invokes portal functions inline."""
    hass = MagicMock()
    client = MagicMock()
    client.cookie = "MM_SID=abc"
    client.discover_services.return_value = services
    client.fetch_energy_data.return_value = {"hourly_records": []}

    async def execute(func, *args):
        assert coordinator._portal_lock.locked()
        return func(*args)

    hass.async_add_executor_job = execute
    coordinator = PsegDataUpdateCoordinator(hass, client, {})
    coordinator.async_add_listener = MagicMock(return_value=MagicMock())
    coordinator.async_record_gas_statistics = AsyncMock()
    coordinator._dismiss_auth_issues = MagicMock()
    coordinator._store_renewed_cookie = MagicMock()
    return coordinator


@pytest.mark.parametrize("discovery_error", [PsegAuthError("expired"), PsegConnectionError("offline")])
def test_coordinator_retries_failed_discovery_and_fetches_gas(discovery_error):
    async def run():
        coordinator = make_coordinator([])
        coordinator.client.discover_services.side_effect = [
            discovery_error,
            [{"type_id": 4, "label": "Natural Gas"}],
        ]
        gas = [{"start": date(2026, 8, 1), "end": date(2026, 8, 31), "ccf": 42.0, "meter": "fake"}]
        coordinator.client.fetch_gas_data.return_value = gas

        first = await coordinator._async_update_data()
        assert "gas" not in first

        second = await coordinator._async_update_data()
        assert second["gas"] == gas
        assert coordinator.client.discover_services.call_count == 2
        coordinator.client.fetch_gas_data.assert_called_once()

    asyncio.run(run())


def test_coordinator_retries_discovery_after_silent_reauth():
    """An expired session at startup must not hide gas until the next reload (#33)."""
    async def run():
        coordinator = make_coordinator([])
        coordinator.client.discover_services.side_effect = [
            PsegAuthError("Session expired: Redirected to login"),
            [{"type_id": 1, "label": "Electric"}, {"type_id": 4, "label": "Natural Gas"}],
        ]
        coordinator.client.fetch_energy_data.side_effect = [
            PsegAuthError("Session expired: Redirected to login"),
            {"hourly_records": []},
        ]
        coordinator.async_reauthenticate = AsyncMock(return_value=True)
        gas = [{"start": date(2026, 8, 1), "end": date(2026, 8, 31), "ccf": 42.0, "meter": "fake"}]
        coordinator.client.fetch_gas_data.return_value = gas

        data = await coordinator._async_update_data()

        coordinator.async_reauthenticate.assert_awaited_once()
        assert coordinator.client.discover_services.call_count == 2
        assert coordinator.has_gas_service
        assert data["gas"] == gas
        coordinator.client.fetch_gas_data.assert_called_once()

    asyncio.run(run())


def test_coordinator_does_not_repeat_successful_discovery():
    async def run():
        coordinator = make_coordinator([{"type_id": 1, "label": "Electric"}])

        await coordinator._async_update_data()
        await coordinator._async_update_data()

        assert coordinator.client.discover_services.call_count == 1

    asyncio.run(run())


def test_coordinator_fetches_gas_once_a_day_and_keeps_last_data_on_failure():
    async def run():
        coordinator = make_coordinator([
            {"type_id": 1, "label": "Electric"},
            {"type_id": 4, "label": "Natural Gas"},
        ])
        gas = [{"start": date(2026, 8, 1), "end": date(2026, 8, 31), "ccf": 42.0, "meter": "fake"}]
        coordinator.client.fetch_gas_data.return_value = gas
        first = await coordinator._async_update_data()
        assert first["gas"] == gas
        second = await coordinator._async_update_data()
        assert second["gas"] == gas
        assert coordinator.client.fetch_gas_data.call_count == 1
        coordinator.client.fetch_gas_data.side_effect = PsegConnectionError("offline")
        coordinator._last_gas_attempt -= timedelta(hours=25)
        third = await coordinator._async_update_data()
        assert third["gas"] == gas
        assert third["hourly_records"] == []
        assert coordinator.client.fetch_gas_data.call_count == 2
        fourth = await coordinator._async_update_data()
        assert fourth["gas"] == gas
        assert coordinator.client.fetch_gas_data.call_count == 2

    asyncio.run(run())


def test_coordinator_does_not_fetch_gas_without_discovery():
    async def run():
        coordinator = make_coordinator([{"type_id": 1, "label": "Electric"}])
        data = await coordinator._async_update_data()
        assert "gas" not in data
        coordinator.client.fetch_gas_data.assert_not_called()

    asyncio.run(run())


def test_coordinator_gas_failure_does_not_fail_electric_update(caplog):
    async def run():
        coordinator = make_coordinator([
            {"type_id": 4, "label": "Natural Gas"},
        ])
        coordinator.client.fetch_gas_data.side_effect = PsegConnectionError("bad chart")
        data = await coordinator._async_update_data()
        assert data["hourly_records"] == []
        assert "gas" not in data

    asyncio.run(run())
    assert "Could not fetch PSE&G gas usage" in caplog.text


def test_coordinator_gas_auth_failure_keeps_data_and_retries_without_reauth(caplog):
    async def run():
        coordinator = make_coordinator([{"type_id": 4, "label": "Gas"}])
        coordinator.client.fetch_energy_data.side_effect = lambda *_: {"hourly_records": []}
        coordinator.async_reauthenticate = AsyncMock()
        old_gas = [{"ccf": 42.0}]
        new_gas = [{"ccf": 43.0}]
        coordinator.client.fetch_gas_data.side_effect = [
            old_gas, PsegAuthError("gas auth failure"), new_gas
        ]
        assert (await coordinator._async_update_data())["gas"] == old_gas
        coordinator._last_gas_attempt -= timedelta(hours=25)
        previous_attempt = coordinator._last_gas_attempt

        data = await coordinator._async_update_data()
        assert data["hourly_records"] == []
        assert data["gas"] == old_gas
        assert coordinator._last_gas_attempt == previous_attempt
        assert not coordinator.auth_required
        coordinator.async_reauthenticate.assert_not_awaited()

        assert (await coordinator._async_update_data())["gas"] == new_gas
        assert coordinator.client.fetch_gas_data.call_count == 3
        coordinator.async_reauthenticate.assert_not_awaited()

    asyncio.run(run())
    assert "Could not fetch PSE&G gas usage: gas auth failure" in caplog.text


def import_gas_statistics(records, existing):
    """Run gas import with a controlled public recorder API result."""
    coordinator = PsegDataUpdateCoordinator(MagicMock(), MagicMock(), {})
    recorder = MagicMock()

    async def execute(func, *args):
        return func(*args)

    recorder.async_add_executor_job = execute
    rows = []
    metadata = {}
    # Own dt_util stub: after test_solar_return.py or test_backfill_statistics.py
    # patched the shared one, dt_util.as_utc is gone.
    dt_util = MagicMock()
    dt_util.UTC = UTC
    dt_util.as_utc.side_effect = lambda value: value.astimezone(UTC)
    with patch.object(coordinator_module, "dt_util", dt_util), patch.object(
        coordinator_module, "get_instance", return_value=recorder
    ), patch.object(
        coordinator_module, "get_last_statistics", return_value=existing
    ) as get_last, patch.object(
        coordinator_module, "StatisticData", side_effect=lambda **kwargs: kwargs
    ), patch.object(
        coordinator_module, "async_add_external_statistics",
        side_effect=lambda hass, meta, stats: (metadata.update(meta), rows.extend(stats)),
    ):
        asyncio.run(coordinator.async_record_gas_statistics(records))
        assert get_last.call_args_list[:2] == [
            call(coordinator.hass, 1000, "pseg:gas_consumption", True, {"sum"}),
            call(coordinator.hass, 1000, "pseg:gas_cost", True, {"state", "sum"}),
        ]
    return metadata, rows


def test_gas_statistics_book_tester_readings_in_months_they_end():
    # Starts are assumed to be the day after the previous end, except 12/30/2025.
    periods = [
        (date(2025, 12, 30), date(2026, 1, 28), 257.67),
        (date(2026, 1, 29), date(2026, 2, 27), 273.64),
        (date(2026, 2, 28), date(2026, 3, 31), 134.07),
        (date(2026, 4, 1), date(2026, 4, 29), 58.71),
        (date(2026, 4, 30), date(2026, 5, 29), 25.09),
        (date(2026, 5, 30), date(2026, 6, 29), 12.54),
        (date(2026, 6, 30), date(2026, 7, 29), 9.39),
        (date(2026, 7, 30), date(2026, 8, 27), 10.44),
        (date(2026, 8, 28), date(2026, 9, 28), 14.62),
        (date(2026, 9, 29), date(2026, 10, 28), 30.29),
    ]
    records = [
        {"start": start, "end": end, "ccf": ccf}
        for start, end, ccf in periods
    ]
    _, rows = import_gas_statistics(list(reversed(records)), {"pseg:gas_consumption": []})

    local_starts = [row["start"].astimezone(ZoneInfo("America/New_York")) for row in rows]
    assert len(rows) == 10
    assert [start.date() for start in local_starts] == [end for _, end, _ in periods]
    assert [start.month for start in local_starts] == list(range(1, 11))
    assert all(start.hour == start.minute == start.second == 0 for start in local_starts)
    assert rows[0]["start"] == datetime(2026, 1, 28, 5, tzinfo=UTC)
    assert rows[2]["start"] == datetime(2026, 3, 31, 4, tzinfo=UTC)
    assert [row["state"] for row in rows] == [ccf for _, _, ccf in periods]
    assert [rows[i]["state"] for i in (2, 3, 4)] == [134.07, 58.71, 25.09]


def test_gas_statistics_use_local_midnight_and_previous_sum_baseline():
    records = [
        {"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0},
        {"start": date(2026, 12, 2), "end": date(2027, 1, 1), "ccf": 20.0},
    ]
    existing = {
        "pseg:gas_consumption": [{
            "start": datetime(2026, 11, 1, 4, tzinfo=UTC),
            "sum": 500.0,
        }]
    }
    metadata, rows = import_gas_statistics(records, existing)

    assert metadata == {
        "has_mean": False,
        "has_sum": True,
        "mean_type": 0,
        "unit_class": "volume",
        "name": "PSE&G Gas Consumption",
        "source": "pseg",
        "statistic_id": "pseg:gas_consumption",
        "unit_of_measurement": "CCF",
    }
    assert [row["start"] for row in rows] == [
        datetime(2026, 12, 1, 5, tzinfo=UTC),
        datetime(2027, 1, 1, 5, tzinfo=UTC),
    ]
    assert [row["sum"] for row in rows] == [510.0, 530.0]
    assert [row["state"] for row in rows] == [10.0, 20.0]


def test_gas_statistics_store_summer_billing_period_at_edt_midnight():
    _, rows = import_gas_statistics(
        [{"start": date(2026, 7, 14), "end": datetime(2026, 8, 11, 15), "ccf": 10.0}],
        {"pseg:gas_consumption": []},
    )

    assert rows[0]["start"] == datetime(2026, 8, 11, 4, tzinfo=UTC)


def test_gas_statistics_reimport_and_correction_rechain_later_periods():
    records = [
        {"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0},
        {"start": date(2026, 12, 2), "end": date(2027, 1, 1), "ccf": 20.0},
    ]
    existing = {"pseg:gas_consumption": [
        {"start": datetime(2026, 11, 1, tzinfo=UTC), "sum": 400},
        {"start": datetime(2026, 11, 20, tzinfo=UTC).timestamp(), "sum": 500},
    ]}

    _, first = import_gas_statistics(records, existing)
    existing["pseg:gas_consumption"].extend(first)
    _, repeated = import_gas_statistics(records, existing)
    corrected = [dict(records[0], ccf=12.0), records[1]]
    _, corrected_rows = import_gas_statistics(corrected, existing)

    assert repeated == first
    assert [row["sum"] for row in corrected_rows] == [512.0, 532.0]


def test_gas_statistics_start_at_zero_without_previous_rows():
    _, rows = import_gas_statistics(
        [{"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0}],
        {"pseg:gas_consumption": []},
    )
    assert rows[0]["sum"] == 10.0


def test_gas_statistics_skip_records_without_usable_end():
    _, rows = import_gas_statistics(
        [
            {"start": date(2026, 1, 1), "ccf": 5.0},
            {"start": date(2026, 1, 1), "end": "2026-01-31", "ccf": 6.0},
            {"start": date(2026, 2, 1), "end": date(2026, 2, 28), "ccf": 7.0},
        ],
        {"pseg:gas_consumption": []},
    )
    assert len(rows) == 1
    assert rows[0]["start"] == datetime(2026, 2, 28, 5, tzinfo=UTC)
    assert rows[0]["sum"] == 7.0


def test_gas_statistics_do_not_access_recorder_without_usable_end():
    coordinator = PsegDataUpdateCoordinator(MagicMock(), MagicMock(), {})
    with patch.object(coordinator_module, "get_instance") as get_instance:
        asyncio.run(coordinator.async_record_gas_statistics([
            {"start": date(2026, 1, 1), "end": None, "ccf": 5.0},
        ]))
    get_instance.assert_not_called()


def test_gas_sensor_value_and_period_attributes():
    coordinator = MagicMock()
    coordinator.gas_rate = None
    coordinator.data = {
        "gas": [{
            "start": date(2026, 8, 1),
            "end": date(2026, 8, 31),
            "ccf": 42.5,
            "meter": "fake meter",
        }]
    }
    entry = MagicMock()
    entry.entry_id = "entry"
    sensor = PsegGasConsumptionSensor(coordinator, entry)

    assert sensor.native_value == 42.5
    assert sensor.extra_state_attributes == {
        "period_start": date(2026, 8, 1),
        "period_end": date(2026, 8, 31),
        "latest_date": "2026-08-31",
        "period_days": 31,
        "billing_interval": "monthly",
        "meter": "fake meter",
        "history": [{
            "date": "2026-08-31",
            "start": "2026-08-01",
            "end": "2026-08-31",
            "ccf": 42.5,
            "cost": None,
            "is_exact_cost": False,
        }],
    }
    assert sensor._attr_state_class is None


@pytest.mark.parametrize(
    ("services", "discovered"),
    [([{"type_id": 4, "label": "Gas"}], True), ([{"type_id": 4}], True),
     ([{"type_id": 1, "label": "Natural Gas"}], False), ([], False)],
)
def test_gas_sensor_is_added_only_when_gas_was_discovered(services, discovered):
    async def run():
        coordinator = make_coordinator([])
        coordinator.discovered_services = services
        hass = MagicMock()
        hass.data = {DOMAIN: {"entry": coordinator}}
        entry = MagicMock()
        entry.entry_id = "entry"
        entities = []
        await async_setup_entry(hass, entry, entities.extend)
        return entities

    entities = asyncio.run(run())
    assert any(isinstance(entity, PsegGasConsumptionSensor) for entity in entities) is discovered


def test_late_gas_sensor_is_added_once_by_coordinator_listener():
    coordinator = make_coordinator([])
    listener = None
    remove_listener = MagicMock()

    def add_listener(callback):
        nonlocal listener
        listener = callback
        return remove_listener

    coordinator.async_add_listener.side_effect = add_listener
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = MagicMock()
    entry.entry_id = "entry"
    entities = []

    asyncio.run(async_setup_entry(hass, entry, entities.extend))
    assert not any(isinstance(entity, PsegGasConsumptionSensor) for entity in entities)
    entry.async_on_unload.assert_called_once_with(remove_listener)

    coordinator.discovered_services = [{"type_id": 4, "label": "Gas"}]
    listener()
    listener()

    gas_entities = [entity for entity in entities if isinstance(entity, PsegGasConsumptionSensor)]
    assert len(gas_entities) == 1


def import_all_gas_statistics(
    records,
    existing,
    *,
    gas_rate=None,
    client=None,
    portal_url=None,
    read_calls=None,
    fail_reads=None,
    stored_energy_unit="thm",
    supports_therms=True,
    **kwargs,
):
    """Run gas import with a configured gas rate and collect all written series."""
    entry = MagicMock()
    entry.options = {CONF_GAS_RATE: gas_rate} if gas_rate is not None else {}
    if client is None:
        client = MagicMock()
        if portal_url is not None:
            client.base_url = portal_url
    coordinator = PsegDataUpdateCoordinator(MagicMock(), client, {}, config_entry=entry)
    recorder = MagicMock()

    async def execute(func, *args):
        return func(*args)

    recorder.async_add_executor_job = execute
    imported: dict[str, tuple[dict, list]] = {}
    dt_util = MagicMock()
    dt_util.UTC = UTC
    dt_util.as_utc.side_effect = lambda value: value.astimezone(UTC)

    def fake_last_stats(hass, num, stat_id, convert, types):
        if read_calls is not None:
            read_calls.append((stat_id, frozenset(types)))
        if fail_reads:
            err = fail_reads.get((stat_id, frozenset(types))) or fail_reads.get(stat_id)
            if err is not None:
                raise err
        rows = existing.get((stat_id, frozenset(types)), existing.get(stat_id, []))
        return {stat_id: list(rows)}

    def fake_metadata(hass, *, statistic_ids):
        return {
            stat_id: (1, {"unit_of_measurement": stored_energy_unit})
            for stat_id in statistic_ids
            if existing.get(stat_id)
        }

    def capture(hass, meta, stats):
        imported[meta["statistic_id"]] = (dict(meta), list(stats))

    units = {"KILO_WATT_HOUR": "kWh"}
    if supports_therms:
        units["THERM"] = "thm"

    with patch.object(coordinator_module, "dt_util", dt_util), patch.object(
        coordinator_module, "UnitOfEnergy", SimpleNamespace(**units)
    ), patch.object(
        coordinator_module, "get_metadata", side_effect=fake_metadata
    ), patch.object(
        coordinator_module, "get_instance", return_value=recorder
    ), patch.object(
        coordinator_module, "get_last_statistics", side_effect=fake_last_stats
    ), patch.object(
        coordinator_module, "StatisticData", side_effect=lambda **kwargs: kwargs
    ), patch.object(
        coordinator_module, "async_add_external_statistics", side_effect=capture
    ):
        asyncio.run(coordinator.async_record_gas_statistics(records, **kwargs))
    return coordinator, imported


@pytest.mark.parametrize("bad_rate", [None, 0, -1.5, "abc", float("nan"), float("inf"), True])
def test_gas_cost_statistics_not_written_without_valid_positive_rate(bad_rate):
    records = [{"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0}]
    coordinator, imported = import_all_gas_statistics(records, {}, gas_rate=bad_rate)

    assert coordinator.gas_rate is None
    assert list(imported) == ["pseg:gas_consumption"]


def test_gas_cost_statistics_use_usd_metadata_and_previous_sum_baseline():
    records = [
        {"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0},
        {"start": date(2026, 12, 2), "end": date(2027, 1, 1), "ccf": 20.0},
    ]
    existing = {
        "pseg:gas_consumption": [
            {"start": datetime(2026, 11, 1, 4, tzinfo=UTC), "sum": 500.0},
        ],
        "pseg:gas_cost": [
            {"start": datetime(2026, 11, 1, 4, tzinfo=UTC), "sum": 750.0},
        ],
    }
    coordinator, imported = import_all_gas_statistics(records, existing, gas_rate=1.5)

    assert coordinator.gas_rate == 1.5
    assert set(imported) == {"pseg:gas_consumption", "pseg:gas_cost"}
    cost_meta, cost_rows = imported["pseg:gas_cost"]
    assert cost_meta == {
        "has_mean": False,
        "has_sum": True,
        "mean_type": 0,
        "unit_class": None,
        "name": "PSE&G Gas Cost",
        "source": "pseg",
        "statistic_id": "pseg:gas_cost",
        "unit_of_measurement": "USD",
    }
    assert [row["start"] for row in cost_rows] == [
        datetime(2026, 12, 1, 5, tzinfo=UTC),
        datetime(2027, 1, 1, 5, tzinfo=UTC),
    ]
    assert [row["state"] for row in cost_rows] == [15.0, 30.0]
    assert [row["sum"] for row in cost_rows] == [765.0, 795.0]


def test_gas_cost_statistics_keep_stored_costs_when_rate_changes():
    records = [
        {"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0},
        {"start": date(2026, 12, 2), "end": date(2027, 1, 1), "ccf": 20.0},
        {"start": date(2027, 1, 2), "end": date(2027, 1, 31), "ccf": 30.0},
    ]
    existing = {
        "pseg:gas_cost": [
            {"start": datetime(2026, 11, 1, tzinfo=UTC), "state": 9.0, "sum": 100.0},
            {"start": datetime(2026, 12, 1, 5, tzinfo=UTC), "state": 15.0, "sum": 115.0},
            {"start": datetime(2027, 1, 1, 5, tzinfo=UTC).timestamp(), "state": 30.0, "sum": 145.0},
        ],
    }
    _, updated = import_all_gas_statistics(
        records, existing, gas_rate=2.0, is_backfill=True
    )

    cost_rows = updated["pseg:gas_cost"][1]
    assert [row["state"] for row in cost_rows] == [15.0, 30.0, 60.0]
    assert [row["sum"] for row in cost_rows] == [115.0, 145.0, 205.0]


GAS_RECORDS_3 = [
    {"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0},
    {"start": date(2026, 12, 2), "end": date(2027, 1, 1), "ccf": 20.0},
    {"start": date(2027, 1, 2), "end": date(2027, 1, 31), "ccf": 30.0},
]


def stored_gas_costs(*rows):
    return {"pseg:gas_cost": [
        {"start": start, "state": state, "sum": total} for start, state, total in rows
    ]}


def test_gas_cost_daily_update_writes_only_newer_periods():
    existing = stored_gas_costs(
        (datetime(2026, 12, 1, 5, tzinfo=UTC), 15.0, 115.0),
        (datetime(2027, 1, 1, 5, tzinfo=UTC), 30.0, 145.0),
    )
    _, imported = import_all_gas_statistics(GAS_RECORDS_3, existing, gas_rate=2.0)

    rows = imported["pseg:gas_cost"][1]
    assert [row["start"] for row in rows] == [datetime(2027, 1, 31, 5, tzinfo=UTC)]
    assert [(row["state"], row["sum"]) for row in rows] == [(60.0, 205.0)]


def test_gas_cost_daily_update_writes_nothing_when_no_newer_period():
    existing = stored_gas_costs(
        (datetime(2026, 12, 1, 5, tzinfo=UTC), 15.0, 115.0),
        (datetime(2027, 1, 1, 5, tzinfo=UTC), 30.0, 145.0),
        (datetime(2027, 1, 31, 5, tzinfo=UTC), 60.0, 205.0),
    )
    _, imported = import_all_gas_statistics(GAS_RECORDS_3, existing, gas_rate=2.0)

    assert "pseg:gas_cost" not in imported


def test_gas_cost_daily_update_upgrades_old_estimate_to_exact_amount():
    records = [dict(record) for record in GAS_RECORDS_3]
    records[0].update(cost=24.5, is_exact_cost=True)
    existing = stored_gas_costs(
        (datetime(2026, 12, 1, 5, tzinfo=UTC), 15.0, 115.0),
        (datetime(2027, 1, 1, 5, tzinfo=UTC), 30.0, 145.0),
    )
    _, imported = import_all_gas_statistics(records, existing, gas_rate=2.0)

    rows = imported["pseg:gas_cost"][1]
    assert [row["start"] for row in rows] == [
        datetime(2026, 12, 1, 5, tzinfo=UTC),
        datetime(2027, 1, 1, 5, tzinfo=UTC),
        datetime(2027, 1, 31, 5, tzinfo=UTC),
    ]
    # Later rows keep their state and shift by the 9.5 upgrade delta.
    assert [row["state"] for row in rows] == [24.5, 30.0, 60.0]
    assert [row["sum"] for row in rows] == [124.5, 154.5, 214.5]


def test_gas_cost_daily_update_keeps_manual_sum_adjustment_when_upgrading():
    records = [dict(record) for record in GAS_RECORDS_3[:2]]
    records[0].update(cost=24.5, is_exact_cost=True)
    existing = stored_gas_costs(
        (datetime(2026, 12, 1, 5, tzinfo=UTC), 15.0, 115.0),
        (datetime(2027, 1, 1, 5, tzinfo=UTC), 30.0, 245.0),
    )
    _, imported = import_all_gas_statistics(records, existing, gas_rate=2.0)

    assert [row["sum"] for row in imported["pseg:gas_cost"][1]] == [124.5, 254.5]


def test_gas_cost_daily_update_skips_exact_amount_that_already_matches():
    records = [dict(record) for record in GAS_RECORDS_3[:2]]
    records[0].update(cost=15.004, is_exact_cost=True)
    existing = stored_gas_costs(
        (datetime(2026, 12, 1, 5, tzinfo=UTC), 15.0, 115.0),
        (datetime(2027, 1, 1, 5, tzinfo=UTC), 30.0, 145.0),
    )
    _, imported = import_all_gas_statistics(records, existing, gas_rate=2.0)

    assert "pseg:gas_cost" not in imported


@pytest.mark.parametrize("bad_state", [None, "abc", float("nan"), float("inf")])
def test_gas_cost_daily_update_recomputes_unreadable_row_without_blocking(
    bad_state, caplog
):
    existing = stored_gas_costs(
        (datetime(2026, 12, 1, 5, tzinfo=UTC), bad_state, 115.0),
    )
    _, imported = import_all_gas_statistics(GAS_RECORDS_3, existing, gas_rate=2.0)

    assert "no readable value" in caplog.text
    rows = imported["pseg:gas_cost"][1]
    assert [row["state"] for row in rows] == [20.0, 40.0, 60.0]
    assert [row["sum"] for row in rows] == [20.0, 60.0, 120.0]


def test_gas_cost_backfill_keeps_stored_estimate_despite_unreadable_neighbor(caplog):
    existing = stored_gas_costs(
        (datetime(2026, 12, 1, 5, tzinfo=UTC), None, 115.0),
        (datetime(2027, 1, 1, 5, tzinfo=UTC), 30.0, 145.0),
    )
    _, imported = import_all_gas_statistics(
        GAS_RECORDS_3, existing, gas_rate=2.0, is_backfill=True
    )

    assert "no readable value" in caplog.text
    assert [row["state"] for row in imported["pseg:gas_cost"][1]] == [20.0, 30.0, 60.0]


def test_gas_cost_backfill_recompute_overwrites_stored_estimates():
    existing = stored_gas_costs(
        (datetime(2026, 12, 1, 5, tzinfo=UTC), 15.0, 115.0),
        (datetime(2027, 1, 1, 5, tzinfo=UTC), 30.0, 145.0),
    )
    _, imported = import_all_gas_statistics(
        GAS_RECORDS_3, existing, gas_rate=2.0, is_backfill=True, recompute_gas_cost=True
    )

    assert [row["state"] for row in imported["pseg:gas_cost"][1]] == [20.0, 40.0, 60.0]


def test_gas_cost_backfill_recompute_still_uses_exact_portal_cost():
    records = [dict(record) for record in GAS_RECORDS_3[:1]]
    records[0].update(cost=24.5, is_exact_cost=True)
    existing = stored_gas_costs((datetime(2026, 12, 1, 5, tzinfo=UTC), 15.0, 115.0))
    _, imported = import_all_gas_statistics(
        records, existing, gas_rate=2.0, is_backfill=True, recompute_gas_cost=True
    )

    assert [row["state"] for row in imported["pseg:gas_cost"][1]] == [24.5]


def test_gas_cost_statistics_replace_stored_estimate_with_portal_cost():
    record = {
        "start": date(2026, 11, 2),
        "end": date(2026, 12, 1),
        "ccf": 10.0,
        "cost": 24.5,
        "is_exact_cost": True,
    }
    existing = {
        "pseg:gas_cost": [
            {"start": datetime(2026, 12, 1, 5, tzinfo=UTC), "state": 15.0, "sum": 115.0},
        ],
    }
    _, imported = import_all_gas_statistics(
        [record], existing, gas_rate=2.0, is_backfill=True
    )

    assert [row["state"] for row in imported["pseg:gas_cost"][1]] == [24.5]


def test_gas_cost_sensor_value_and_attributes():
    coordinator = MagicMock()
    coordinator.gas_rate = 1.45
    coordinator.data = {
        "gas": [{
            "start": date(2026, 10, 29),
            "end": date(2026, 11, 30),
            "ccf": 89.73,
            "meter": "fake meter",
        }]
    }
    entry = MagicMock()
    entry.entry_id = "entry"
    sensor = PsegGasCostSensor(coordinator, entry)

    assert sensor.native_value == 130.11
    assert sensor.extra_state_attributes == {
        "period_start": date(2026, 10, 29),
        "period_end": date(2026, 11, 30),
        "period_days": 33,
        "billing_interval": "monthly",
        "meter": "fake meter",
        "rate_applied": 1.45,
        "rate_source": "user_configured",
        "is_exact_portal_cost": False,
        "estimated": True,
    }
    assert sensor._attr_state_class is None
    assert sensor._attr_native_unit_of_measurement == "USD"


def test_gas_cost_sensor_added_only_when_gas_discovered_and_rate_configured():
    async def run(services, gas_rate):
        coordinator = make_coordinator([])
        coordinator.discovered_services = services
        coordinator.gas_rate = gas_rate
        hass = MagicMock()
        hass.data = {DOMAIN: {"entry": coordinator}}
        entry = MagicMock()
        entry.entry_id = "entry"
        entities = []
        await async_setup_entry(hass, entry, entities.extend)
        return entities

    assert not any(
        isinstance(e, PsegGasCostSensor)
        for e in asyncio.run(run([{"type_id": 4, "label": "Gas"}], None))
    )
    assert not any(
        isinstance(e, PsegGasCostSensor)
        for e in asyncio.run(run([{"type_id": 1, "label": "Electric"}], 1.45))
    )
    assert any(
        isinstance(e, PsegGasCostSensor)
        for e in asyncio.run(run([{"type_id": 4, "label": "Gas"}], 1.45))
    )


def test_late_gas_cost_sensor_is_added_once_by_coordinator_listener():
    coordinator = make_coordinator([])
    coordinator.gas_rate = 1.45
    listener = None

    def add_listener(callback):
        nonlocal listener
        listener = callback
        return MagicMock()

    coordinator.async_add_listener.side_effect = add_listener
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = MagicMock()
    entry.entry_id = "entry"
    entities = []

    asyncio.run(async_setup_entry(hass, entry, entities.extend))
    assert not any(isinstance(e, PsegGasCostSensor) for e in entities)

    coordinator.discovered_services = [{"type_id": 4, "label": "Gas"}]
    listener()
    listener()

    cost_entities = [e for e in entities if isinstance(e, PsegGasCostSensor)]
    assert len(cost_entities) == 1


def test_parse_gas_dollar_usage_type_detects_select_and_ignores_hidden_input():
    primary_html = {
        "AjaxResults": [{
            "Action": "Replace",
            "Value": (
                '<form id="chartControlForm">'
                '<select id="UsageType" name="UsageType">'
                '<option value="1" selected>Consumption (CCF)</option>'
                '<option value="3">Dollar ($)</option>'
                "</select></form>"
            ),
        }]
    }
    invited_html = {
        "AjaxResults": [{
            "Action": "Replace",
            "Value": '<form id="chartControlForm"><input type="hidden" name="UsageType" value="1" /></form>',
        }]
    }

    assert parse_gas_dollar_usage_type(primary_html) == "3"
    assert parse_gas_dollar_usage_type(invited_html) is None
    assert parse_gas_dollar_usage_type(None) is None


def test_parse_gas_cost_data_and_attach_to_matching_periods():
    usage_records = parse_gas_data(fixture("chartdata_gas_nonzero.json"))
    costs = parse_gas_cost_data(
        fixture("chartdata_gas_dollar.json"),
        meter="000000000042 (PGBRSGH)",
    )
    enriched = attach_gas_costs(usage_records, costs)

    assert costs == {
        (date(2026, 7, 14), date(2026, 8, 11)): 145.25,
        (date(2026, 8, 12), date(2026, 9, 10)): 12.5,
    }
    assert enriched[0]["cost"] == 145.25
    assert enriched[0]["is_exact_cost"] is True
    assert enriched[1]["cost"] == 12.5
    assert enriched[1]["is_exact_cost"] is True


def test_fetch_gas_data_fetches_portal_dollars_when_option_present_and_resets_usage_type():
    client = PsegClient(cookie="MM_SID=abc")
    chart_html_with_dollar = {
        "AjaxResults": [{
            "Action": "Replace",
            "Value": (
                '<select id="UsageType" name="UsageType">'
                '<option value="1">Consumption (CCF)</option>'
                '<option value="3">Dollar ($)</option>'
                "</select>"
            ),
        }]
    }
    ccf_data = fixture("chartdata_gas_nonzero.json")
    dollar_data = fixture("chartdata_gas_dollar.json")
    with (
        patch.object(client, "_get_verification_token", return_value="token"),
        patch.object(
            client.session,
            "get",
            side_effect=[
                portal_response(),
                portal_response(ccf_data),
                portal_response(dollar_data),
                portal_response(),
            ],
        ) as get,
        patch.object(
            client.session,
            "post",
            side_effect=[
                portal_response(chart_html_with_dollar),
                portal_response(),
                portal_response(),
            ],
        ) as post,
    ):
        records = client.fetch_gas_data()

    assert [r["cost"] for r in records] == [145.25, 12.5]
    assert all(r["is_exact_cost"] for r in records)
    assert [call.kwargs["data"]["UsageType"] for call in post.call_args_list] == ["1", "3", "1"]
    assert get.call_args_list[0].kwargs["params"] == {"ServiceType": 4}
    assert get.call_args_list[-1].kwargs["params"] == {"ServiceType": 1}


def test_fetch_gas_data_keeps_ccf_when_dollar_fetch_fails():
    client = PsegClient(cookie="MM_SID=abc")
    chart_html_with_dollar = {
        "AjaxResults": [{
            "Action": "Replace",
            "Value": (
                '<select name="UsageType">'
                '<option value="1">Consumption (CCF)</option>'
                '<option value="3">Dollar ($)</option>'
                "</select>"
            ),
        }]
    }
    ccf_data = fixture("chartdata_gas_nonzero.json")
    with (
        patch.object(client, "_get_verification_token", return_value="token"),
        patch.object(
            client.session,
            "get",
            side_effect=[portal_response(), portal_response(ccf_data), portal_response()],
        ) as get,
        patch.object(
            client.session,
            "post",
            side_effect=[
                portal_response(chart_html_with_dollar),
                requests.ConnectionError("dollar chart timeout"),
                portal_response(),
            ],
        ) as post,
    ):
        records = client.fetch_gas_data()

    assert [r["ccf"] for r in records] == [120.5, 0.0]
    assert all("cost" not in r for r in records)
    assert post.call_args_list[-1].kwargs["data"]["UsageType"] == "1"
    assert get.call_args_list[-1].kwargs["params"] == {"ServiceType": 1}


def test_portal_cost_takes_precedence_over_custom_gas_rate():
    coordinator = MagicMock()
    coordinator.gas_rate = 1.056
    coordinator.gas_monthly_charge = 8.05
    coordinator.data = {
        "gas": [{
            "start": date(2026, 10, 29),
            "end": date(2026, 11, 30),
            "ccf": 89.73,
            "cost": 99.91,
            "is_exact_cost": True,
            "meter": "fake meter",
        }]
    }
    entry = MagicMock()
    entry.entry_id = "entry"
    sensor = PsegGasCostSensor(coordinator, entry)

    assert sensor.native_value == 99.91
    attrs = sensor.extra_state_attributes
    assert attrs["rate_source"] == "portal"
    assert attrs["is_exact_portal_cost"] is True
    assert attrs["estimated"] is False
    assert "monthly_base_charge" not in attrs


def test_gas_cost_statistics_use_portal_dollars_without_custom_rate():
    records = [
        {"start": date(2026, 9, 30), "end": date(2026, 10, 28), "ccf": 37.598, "cost": 46.84, "is_exact_cost": True},
        {"start": date(2026, 10, 29), "end": date(2026, 11, 30), "ccf": 89.73, "cost": 99.91, "is_exact_cost": True},
    ]
    _, imported = import_all_gas_statistics(records, {}, gas_rate=None)

    assert set(imported) == {"pseg:gas_consumption", "pseg:gas_cost"}
    _, cost_rows = imported["pseg:gas_cost"]
    assert [row["state"] for row in cost_rows] == [46.84, 99.91]
    assert [row["sum"] for row in cost_rows] == [46.84, 146.75]


def test_gas_cost_sensor_uses_exact_portal_cost_when_no_rate_override():
    coordinator = MagicMock()
    coordinator.gas_rate = None
    coordinator.data = {
        "gas": [{
            "start": date(2026, 10, 29),
            "end": date(2026, 11, 30),
            "ccf": 89.73,
            "cost": 99.91,
            "is_exact_cost": True,
            "meter": "fake meter",
        }]
    }
    entry = MagicMock()
    entry.entry_id = "entry"
    sensor = PsegGasCostSensor(coordinator, entry)

    assert sensor.native_value == 99.91
    assert sensor.extra_state_attributes == {
        "period_start": date(2026, 10, 29),
        "period_end": date(2026, 11, 30),
        "period_days": 33,
        "billing_interval": "monthly",
        "meter": "fake meter",
        "rate_applied": 1.1135,
        "rate_source": "portal",
        "is_exact_portal_cost": True,
        "estimated": False,
    }


def test_late_gas_cost_sensor_added_when_portal_cost_arrives_after_discovery():
    coordinator = make_coordinator([])
    coordinator.discovered_services = [{"type_id": 4, "label": "Gas"}]
    coordinator.gas_rate = None
    listener = None

    def add_listener(callback):
        nonlocal listener
        listener = callback
        return MagicMock()

    coordinator.async_add_listener.side_effect = add_listener
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = MagicMock()
    entry.entry_id = "entry"
    entities = []

    asyncio.run(async_setup_entry(hass, entry, entities.extend))
    assert any(isinstance(e, PsegGasConsumptionSensor) for e in entities)
    assert not any(isinstance(e, PsegGasCostSensor) for e in entities)

    coordinator._gas_data = [{"start": date(2026, 10, 29), "end": date(2026, 11, 30), "ccf": 89.73, "cost": 99.91}]
    listener()
    listener()

    assert len([e for e in entities if isinstance(e, PsegGasConsumptionSensor)]) == 1
    assert len([e for e in entities if isinstance(e, PsegGasCostSensor)]) == 1


def test_manual_force_refresh_clears_gas_cooldown():
    async def run():
        coordinator = make_coordinator([
            {"type_id": 1, "label": "Electric"},
            {"type_id": 4, "label": "Natural Gas"},
        ])
        gas_v1 = [{"start": date(2026, 9, 30), "end": date(2026, 10, 28), "ccf": 37.6, "meter": "fake"}]
        gas_v2 = gas_v1 + [{"start": date(2026, 10, 29), "end": date(2026, 11, 30), "ccf": 89.73, "meter": "fake"}]
        coordinator.client.fetch_gas_data.side_effect = [gas_v1, gas_v2]

        first = await coordinator._async_update_data()
        assert first["gas"] == gas_v1
        assert coordinator.client.fetch_gas_data.call_count == 1

        # Regular poll within 24h skips gas fetch
        second = await coordinator._async_update_data()
        assert second["gas"] == gas_v1
        assert coordinator.client.fetch_gas_data.call_count == 1

        # Manual refresh resets gas cooldown and fetches updated gas billing read
        coordinator.async_request_refresh = AsyncMock(side_effect=coordinator._async_update_data)
        await coordinator.async_force_refresh()
        assert coordinator.client.fetch_gas_data.call_count == 2
        assert coordinator._gas_data == gas_v2

    asyncio.run(run())


def test_gas_sensors_restore_state_when_coordinator_has_no_gas_yet():
    coordinator = MagicMock()
    coordinator.data = None
    coordinator._last_valid_data = None
    coordinator.gas_rate = 1.25
    entry = MagicMock()
    entry.entry_id = "entry"

    restored_usage = MagicMock()
    restored_usage.state = "89.73"
    restored_usage.attributes = {
        "period_start": "2026-10-29",
        "period_end": "2026-11-30",
        "billing_interval": "monthly",
        "friendly_name": "PSE&G Gas Consumption",
    }
    usage_sensor = PsegGasConsumptionSensor(coordinator, entry)
    usage_sensor._restored_state = restored_usage
    assert usage_sensor.native_value == 89.73
    assert usage_sensor.extra_state_attributes == {
        "period_start": "2026-10-29",
        "period_end": "2026-11-30",
        "billing_interval": "monthly",
    }

    restored_cost = MagicMock()
    restored_cost.state = "99.91"
    restored_cost.attributes = {"billing_interval": "monthly", "unit_of_measurement": "USD"}
    cost_sensor = PsegGasCostSensor(coordinator, entry)
    cost_sensor._restored_state = restored_cost
    assert cost_sensor.native_value == 99.91
    assert cost_sensor.extra_state_attributes == {"billing_interval": "monthly"}


def test_gas_consumption_sensor_history_includes_resolved_costs_and_caps_at_12():
    coordinator = MagicMock()
    coordinator.gas_rate = None
    coordinator.data = {
        "gas": [
            {
                "start": date(2025, m, 1),
                "end": date(2025, m, 28),
                "ccf": float(m * 10),
                "cost": float(m * 11),
                "is_exact_cost": True,
                "meter": "fake meter",
            }
            for m in range(1, 13)
        ] + [{
            "start": date(2026, 1, 1),
            "end": date(2026, 1, 31),
            "ccf": 210.0,
            "cost": 235.5,
            "is_exact_cost": True,
            "meter": "fake meter",
        }]
    }
    entry = MagicMock()
    entry.entry_id = "entry"
    sensor = PsegGasConsumptionSensor(coordinator, entry)
    attrs = sensor.extra_state_attributes

    assert len(attrs["history"]) == 12
    assert attrs["history"][0]["date"] == "2025-02-28"
    assert attrs["history"][-1] == {
        "date": "2026-01-31",
        "start": "2026-01-01",
        "end": "2026-01-31",
        "ccf": 210.0,
        "cost": 235.5,
        "is_exact_cost": True,
    }
    assert attrs["latest_cost"] == 235.5


def test_gas_monthly_base_charge_prorates_by_period_days():
    from custom_components.pseg.const import CONF_GAS_MONTHLY_CHARGE

    records = [
        {"start": date(2026, 7, 31), "end": date(2026, 8, 28), "ccf": 9.399},     # 29 days
        {"start": date(2026, 1, 31), "end": date(2026, 3, 30), "ccf": 297.659},   # 59 days (2-month cycle)
    ]
    entry = MagicMock()
    entry.options = {CONF_GAS_RATE: 1.056, CONF_GAS_MONTHLY_CHARGE: 8.05}
    coordinator = PsegDataUpdateCoordinator(MagicMock(), MagicMock(), {}, config_entry=entry)
    assert coordinator.gas_rate == 1.056
    assert coordinator.gas_monthly_charge == 8.05

    recorder = MagicMock()

    async def execute(func, *args):
        return func(*args)

    recorder.async_add_executor_job = execute
    imported = {}
    dt_util = MagicMock()
    dt_util.UTC = UTC
    dt_util.as_utc.side_effect = lambda value: value.astimezone(UTC)

    with patch.object(coordinator_module, "dt_util", dt_util), patch.object(
        coordinator_module, "get_instance", return_value=recorder
    ), patch.object(
        coordinator_module, "get_last_statistics", return_value={}
    ), patch.object(
        coordinator_module, "StatisticData", side_effect=lambda **kwargs: kwargs
    ), patch.object(
        coordinator_module,
        "async_add_external_statistics",
        side_effect=lambda hass, meta, stats: imported.update({meta["statistic_id"]: list(stats)}),
    ):
        asyncio.run(coordinator.async_record_gas_statistics(records))

    # Sorted by period end: Mar 30 (59d) first, then Aug 28 (29d)
    cost_rows = imported["pseg:gas_cost"]
    expected_mar = round(297.659 * 1.056 + 8.05 * (59 / 30.0), 4)
    expected_aug = round(9.399 * 1.056 + 8.05 * (29 / 30.0), 4)
    assert [row["state"] for row in cost_rows] == [expected_mar, expected_aug]
    assert cost_rows[-1]["sum"] == round(expected_mar + expected_aug, 4)


def test_gas_cost_lookup_failure_skips_cost_but_imports_consumption(caplog):
    records = [{
        "start": date(2026, 11, 2),
        "end": date(2026, 12, 1),
        "ccf": 10.0,
    }]
    entry = MagicMock()
    entry.options = {CONF_GAS_RATE: 1.5}
    coordinator = PsegDataUpdateCoordinator(
        MagicMock(), MagicMock(), {}, config_entry=entry
    )
    recorder = MagicMock()
    imported = []

    async def execute(func, *args):
        if args[2] == "pseg:gas_cost":
            raise RuntimeError("recorder unavailable")
        return func(*args)

    recorder.async_add_executor_job = execute
    dt_util = MagicMock()
    dt_util.UTC = UTC
    dt_util.as_utc.side_effect = lambda value: value.astimezone(UTC)

    with patch.object(coordinator_module, "dt_util", dt_util), patch.object(
        coordinator_module, "get_instance", return_value=recorder
    ), patch.object(
        coordinator_module, "get_last_statistics", return_value={}
    ), patch.object(
        coordinator_module, "StatisticData", side_effect=lambda **kwargs: kwargs
    ), patch.object(
        coordinator_module,
        "async_add_external_statistics",
        side_effect=lambda hass, meta, stats: imported.append(meta["statistic_id"]),
    ):
        asyncio.run(coordinator.async_record_gas_statistics(records))

    assert imported == ["pseg:gas_consumption"]
    assert "Could not read stored gas costs from LTS: recorder unavailable" in caplog.text


def test_backfill_history_also_backfills_gas_when_gas_service_discovered():
    async def run():
        coordinator = make_coordinator([
            {"type_id": 1, "label": "Electric"},
            {"type_id": 4, "label": "Natural Gas"},
        ])
        coordinator.discovered_services = [
            {"type_id": 1, "label": "Electric"},
            {"type_id": 4, "label": "Natural Gas"},
        ]
        coordinator.client.fetch_history_range.return_value = [
            {"date": "2026-12-01", "kwh": 20.0, "cost": 5.0},
        ]
        gas_records = [
            {"start": date(2025, 5, 31), "end": date(2025, 6, 27), "ccf": 12.6, "meter": "fake"},
            {"start": date(2026, 10, 29), "end": date(2026, 11, 30), "ccf": 89.73, "meter": "fake"},
        ]
        coordinator.client.fetch_gas_data.return_value = gas_records
        coordinator.async_record_statistics = AsyncMock(return_value=1)
        coordinator.async_record_gas_statistics = AsyncMock()
        coordinator.async_set_updated_data = MagicMock()
        coordinator._last_valid_data = {}

        inserted = await coordinator.async_backfill_history("2024-12-14", "2026-12-14")

        assert inserted == 1
        coordinator.client.fetch_gas_data.assert_called_once()
        months_arg = coordinator.client.fetch_gas_data.call_args.args[0]
        assert months_arg >= 24
        coordinator.async_record_gas_statistics.assert_awaited_once_with(
            gas_records, is_backfill=True, recompute_gas_cost=False
        )
        assert coordinator._gas_data == gas_records
        assert coordinator._last_valid_data["gas"] == gas_records

    asyncio.run(run())


def test_backfill_history_passes_recompute_gas_cost_to_gas_import():
    async def run():
        coordinator = make_coordinator([{"type_id": 4, "label": "Natural Gas"}])
        coordinator.discovered_services = [{"type_id": 4, "label": "Natural Gas"}]
        coordinator.client.fetch_history_range.return_value = [
            {"date": "2026-12-01", "kwh": 20.0, "cost": 5.0},
        ]
        gas_records = [
            {"start": date(2026, 10, 29), "end": date(2026, 11, 30), "ccf": 89.73},
        ]
        coordinator.client.fetch_gas_data.return_value = gas_records
        coordinator.async_record_statistics = AsyncMock(return_value=1)
        coordinator.async_record_gas_statistics = AsyncMock()
        coordinator.async_set_updated_data = MagicMock()
        coordinator._last_valid_data = {}

        await coordinator.async_backfill_history(
            "2026-10-01", "2026-12-14", recompute_gas_cost=True
        )

        coordinator.async_record_gas_statistics.assert_awaited_once_with(
            gas_records, is_backfill=True, recompute_gas_cost=True
        )

    asyncio.run(run())


def test_gas_energy_metadata_and_identical_consumption():
    records = [
        {"start": date(2026, 7, 14), "end": date(2026, 8, 11), "ccf": 2.087},
        {"start": date(2026, 8, 12), "end": date(2026, 9, 10), "ccf": 10.0},
    ]
    _, without_energy = import_all_gas_statistics(records, {})
    _, with_energy = import_all_gas_statistics(records, {}, portal_url=PORTAL_URL_NJ)

    assert "pseg:gas_energy" not in without_energy
    assert with_energy["pseg:gas_consumption"] == without_energy["pseg:gas_consumption"]

    energy_meta, energy_rows = with_energy["pseg:gas_energy"]
    assert energy_meta == {
        "has_mean": False,
        "has_sum": True,
        "mean_type": 0,
        "unit_class": "energy",
        "name": "PSE&G Gas Energy",
        "source": "pseg",
        "statistic_id": "pseg:gas_energy",
        "unit_of_measurement": "thm",
    }
    assert [row["start"] for row in energy_rows] == [
        datetime(2026, 8, 11, 4, tzinfo=UTC),
        datetime(2026, 9, 10, 4, tzinfo=UTC),
    ]
    assert [row["state"] for row in energy_rows] == [2.087, 10.0]
    assert [row["sum"] for row in energy_rows] == [2.087, 12.087]


def test_gas_energy_falls_back_to_kwh_without_therm_support():
    records = [
        {"start": date(2026, 7, 14), "end": date(2026, 8, 11), "ccf": 2.087},
        {"start": date(2026, 8, 12), "end": date(2026, 9, 10), "ccf": 10.0},
    ]
    _, imported = import_all_gas_statistics(
        records, {}, portal_url=PORTAL_URL_NJ, supports_therms=False
    )

    assert KWH_PER_THERM == pytest.approx(29.300111, abs=1e-6)
    energy_meta, energy_rows = imported["pseg:gas_energy"]
    assert energy_meta["unit_of_measurement"] == "kWh"
    assert energy_meta["unit_class"] == "energy"
    assert [row["state"] for row in energy_rows] == [61.1493, 293.0011]
    assert [row["sum"] for row in energy_rows] == [61.1493, 354.1504]


@pytest.mark.parametrize(
    ("stored_unit", "supports_therms", "expected_unit", "factor"),
    [("kWh", True, "thm", 1.0), ("thm", False, "kWh", KWH_PER_THERM)],
)
def test_gas_energy_reseeds_all_history_when_unit_changes(
    stored_unit, supports_therms, expected_unit, factor
):
    """The recorder relabels a changed unit without converting the stored rows."""
    records = [{"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0}]
    old_start = datetime(2026, 10, 1, 4, tzinfo=UTC)
    existing = {
        "pseg:gas_consumption": [{"start": old_start, "state": 5.0}],
        "pseg:gas_energy": [{"start": old_start, "sum": 146.5355}],
    }
    _, imported = import_all_gas_statistics(
        records,
        existing,
        portal_url=PORTAL_URL_NJ,
        stored_energy_unit=stored_unit,
        supports_therms=supports_therms,
    )

    energy_meta, energy_rows = imported["pseg:gas_energy"]
    assert energy_meta["unit_of_measurement"] == expected_unit
    assert [row["start"] for row in energy_rows] == [
        old_start,
        datetime(2026, 12, 1, 5, tzinfo=UTC),
    ]
    assert [row["state"] for row in energy_rows] == [
        round(5.0 * factor, 4),
        round(10.0 * factor, 4),
    ]
    assert energy_rows[-1]["sum"] == pytest.approx(15.0 * factor, abs=1e-3)


def test_gas_energy_first_run_seeds_history_and_prefers_fetched_values():
    records = [
        {"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0},
        {"start": date(2026, 12, 2), "end": date(2027, 1, 1), "ccf": 20.0},
    ]
    existing = {
        "pseg:gas_consumption": [
            # The recorder returns the newest row first.
            {"start": datetime(2026, 12, 1, 5, tzinfo=UTC), "state": 99.0},
            {"start": datetime(2026, 11, 1, 4, tzinfo=UTC).timestamp(), "state": 8.0},
            {"start": datetime(2026, 10, 1, 4, tzinfo=UTC), "state": 5.0},
        ],
    }
    read_calls = []
    _, imported = import_all_gas_statistics(
        records, existing, portal_url=PORTAL_URL_NJ, read_calls=read_calls
    )

    assert ("pseg:gas_energy", frozenset({"sum"})) in read_calls
    assert ("pseg:gas_consumption", frozenset({"state"})) in read_calls

    _, energy_rows = imported["pseg:gas_energy"]
    assert [row["start"] for row in energy_rows] == [
        datetime(2026, 10, 1, 4, tzinfo=UTC),
        datetime(2026, 11, 1, 4, tzinfo=UTC),
        datetime(2026, 12, 1, 5, tzinfo=UTC),
        datetime(2027, 1, 1, 5, tzinfo=UTC),
    ]
    expected_states = [5.0, 8.0, 10.0, 20.0]
    assert [row["state"] for row in energy_rows] == expected_states
    running = 0.0
    expected_sums = []
    for value in expected_states:
        running += value
        expected_sums.append(round(running, 4))
    assert [row["sum"] for row in energy_rows] == expected_sums


def test_gas_energy_later_run_imports_only_fetched_and_continues_sum():
    records = [
        {"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0},
        {"start": date(2026, 12, 2), "end": date(2027, 1, 1), "ccf": 20.0},
    ]
    existing = {
        "pseg:gas_consumption": [
            {"start": datetime(2026, 10, 1, 4, tzinfo=UTC), "state": 50.0},
        ],
        "pseg:gas_energy": [
            {"start": datetime(2026, 11, 1, 4, tzinfo=UTC), "sum": 50.0},
            {"start": datetime(2026, 12, 1, 5, tzinfo=UTC), "sum": 60.0},
        ],
    }
    read_calls = []
    _, imported = import_all_gas_statistics(
        records, existing, portal_url=PORTAL_URL_NJ, read_calls=read_calls
    )

    assert ("pseg:gas_consumption", frozenset({"state"})) not in read_calls
    _, energy_rows = imported["pseg:gas_energy"]
    starts = [row["start"] for row in energy_rows]
    assert starts == [
        datetime(2026, 12, 1, 5, tzinfo=UTC),
        datetime(2027, 1, 1, 5, tzinfo=UTC),
    ]
    assert len(starts) == len(set(starts))
    assert [row["state"] for row in energy_rows] == [10.0, 20.0]
    assert [row["sum"] for row in energy_rows] == [60.0, 80.0]


@pytest.mark.parametrize("portal_url", [PORTAL_URL_LI, "https://mysmartenergy.example.com"])
def test_gas_energy_skipped_for_non_allowlisted_portals(portal_url):
    records = [{"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0}]
    read_calls = []
    _, imported = import_all_gas_statistics(
        records, {}, portal_url=portal_url, read_calls=read_calls
    )

    assert "pseg:gas_energy" not in imported
    assert all(stat_id != "pseg:gas_energy" for stat_id, _ in read_calls)


def test_gas_energy_written_for_legacy_entry_without_stored_portal():
    records = [{"start": date(2026, 7, 14), "end": date(2026, 8, 11), "ccf": 2.087}]
    client = PsegClient(cookie="MM_SID=abc", portal_url=get_portal_url({}))
    _, imported = import_all_gas_statistics(records, {}, client=client)

    assert client.base_url == PORTAL_URL_NJ
    assert imported["pseg:gas_energy"][1][0]["state"] == 2.087


def test_gas_energy_written_without_gas_rate_and_when_cost_read_fails(caplog):
    records = [{"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0}]
    _, no_rate = import_all_gas_statistics(
        records, {}, gas_rate=None, portal_url=PORTAL_URL_NJ
    )
    assert set(no_rate) == {"pseg:gas_consumption", "pseg:gas_energy"}

    _, cost_failed = import_all_gas_statistics(
        records,
        {},
        gas_rate=1.5,
        portal_url=PORTAL_URL_NJ,
        fail_reads={"pseg:gas_cost": RuntimeError("cost read failed")},
    )
    assert set(cost_failed) == {"pseg:gas_consumption", "pseg:gas_energy"}
    assert "Could not read stored gas costs from LTS: cost read failed" in caplog.text


def test_gas_energy_read_failure_logs_warning_and_still_imports_cost(caplog):
    records = [{"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0}]
    _, imported = import_all_gas_statistics(
        records,
        {},
        gas_rate=1.5,
        portal_url=PORTAL_URL_NJ,
        fail_reads={"pseg:gas_energy": RuntimeError("energy read failed")},
    )

    assert set(imported) == {"pseg:gas_consumption", "pseg:gas_cost"}
    assert "Could not read stored gas energy from LTS: energy read failed" in caplog.text


def test_gas_energy_import_failure_logs_warning_and_still_imports_cost(caplog):
    records = [{"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0}]
    original = PsegDataUpdateCoordinator._async_import_gas_series

    async def fail_energy(self, statistic_id, metadata, points):
        if statistic_id == "pseg:gas_energy":
            raise RuntimeError("energy import failed")
        await original(self, statistic_id, metadata, points)

    with patch.object(PsegDataUpdateCoordinator, "_async_import_gas_series", fail_energy):
        _, imported = import_all_gas_statistics(
            records, {}, gas_rate=1.5, portal_url=PORTAL_URL_NJ
        )

    assert set(imported) == {"pseg:gas_consumption", "pseg:gas_cost"}
    assert "Could not import gas energy into LTS: energy import failed" in caplog.text


def test_gas_energy_seed_consumption_read_failure_logs_warning_and_still_imports_cost(
    caplog,
):
    records = [{"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0}]
    _, imported = import_all_gas_statistics(
        records,
        {},
        gas_rate=1.5,
        portal_url=PORTAL_URL_NJ,
        fail_reads={
            ("pseg:gas_consumption", frozenset({"state"})): RuntimeError(
                "consumption read failed"
            )
        },
    )

    assert set(imported) == {"pseg:gas_consumption", "pseg:gas_cost"}
    assert (
        "Could not read stored gas consumption from LTS: consumption read failed"
        in caplog.text
    )


def test_gas_energy_skips_unreadable_and_non_finite_stored_consumption_rows():
    records = [{"start": date(2026, 11, 2), "end": date(2026, 12, 1), "ccf": 10.0}]
    existing = {
        ("pseg:gas_consumption", frozenset({"state"})): [
            {"start": None, "state": 1.0},
            {"start": "2026-09-01", "state": 2.0},
            {"start": True, "state": 3.0},
            {"start": float("nan"), "state": 4.0},
            {"start": float("inf"), "state": 5.0},
            {"start": datetime(2026, 9, 1, 4, tzinfo=UTC), "state": None},
            {"start": datetime(2026, 9, 2, 4, tzinfo=UTC), "state": "bad"},
            {"start": datetime(2026, 9, 3, 4, tzinfo=UTC), "state": True},
            {"start": datetime(2026, 9, 4, 4, tzinfo=UTC), "state": float("nan")},
            {"start": datetime(2026, 9, 5, 4, tzinfo=UTC), "state": float("inf")},
            {"start": datetime(2026, 9, 6, 4, tzinfo=UTC), "state": -float("inf")},
            {"start": datetime(2026, 10, 1, 4, tzinfo=UTC), "state": 5.0},
        ],
    }
    _, imported = import_all_gas_statistics(
        records, existing, portal_url=PORTAL_URL_NJ
    )

    _, energy_rows = imported["pseg:gas_energy"]
    assert [row["start"] for row in energy_rows] == [
        datetime(2026, 10, 1, 4, tzinfo=UTC),
        datetime(2026, 12, 1, 5, tzinfo=UTC),
    ]
    assert [row["state"] for row in energy_rows] == [5.0, 10.0]
    assert [row["sum"] for row in energy_rows] == [5.0, 15.0]


def make_gas_energy_sensor(records, *, supports_therms=True, restored=None):
    """Create a gas energy sensor for a Home Assistant with or without therms."""
    coordinator = MagicMock()
    coordinator.gas_rate = None
    coordinator.data = {"gas": records} if records else None
    coordinator._last_valid_data = None
    entry = MagicMock()
    entry.entry_id = "entry"
    units = {"KILO_WATT_HOUR": "kWh"}
    if supports_therms:
        units["THERM"] = "thm"
    with patch.object(coordinator_module, "UnitOfEnergy", SimpleNamespace(**units)):
        sensor = PsegGasEnergySensor(coordinator, entry)
    sensor._restored_state = restored
    return sensor


@pytest.mark.parametrize(
    ("supports_therms", "unit", "value"), [(True, "thm", 10.0), (False, "kWh", 293.0011)]
)
def test_gas_energy_sensor_value_unit_and_attributes(supports_therms, unit, value):
    sensor = make_gas_energy_sensor(
        [{
            "start": date(2026, 8, 1), "end": date(2026, 8, 31), "ccf": 10.0,
            "cost": 12.5, "is_exact_cost": True, "meter": "fake meter",
        }],
        supports_therms=supports_therms,
    )

    assert sensor._attr_unique_id == "entry_gas_energy"
    assert sensor.entity_id == "sensor.pseg_gas_energy"
    assert sensor._attr_device_class == "energy"
    assert sensor._attr_state_class is None
    assert sensor._attr_native_unit_of_measurement == unit
    assert sensor.native_value == value
    attrs = sensor.extra_state_attributes
    assert attrs["energy_unit"] == unit
    assert attrs["latest_cost"] == 12.5
    assert attrs["history"] == [{
        "date": "2026-08-31", "start": "2026-08-01", "end": "2026-08-31",
        "energy": value, "cost": 12.5, "is_exact_cost": True,
    }]


def test_gas_energy_sensor_restores_native_value_despite_display_unit():
    attributes = {"energy_unit": "thm", "history": [{"date": "2026-08-31", "energy": 10.0}]}
    # The user chose to display MJ, so the restored state is in MJ
    restored = SimpleNamespace(
        state="1054.804", attributes={**attributes, "unit_of_measurement": "MJ"}
    )
    sensor = make_gas_energy_sensor(None, restored=restored)

    assert sensor.native_value == 10.0
    assert sensor.extra_state_attributes == attributes


def test_gas_energy_sensor_does_not_restore_kwh_as_therms():
    restored = SimpleNamespace(state="293.0011", attributes={
        "energy_unit": "kWh", "history": [{"date": "2026-08-31", "energy": 293.0011}],
    })
    sensor = make_gas_energy_sensor(None, restored=restored)

    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {}


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize(
    ("portal_url", "expected"), [(PORTAL_URL_NJ, 1), (PORTAL_URL_LI, 0)]
)
def test_gas_energy_sensor_added_once_only_on_therm_portals(portal_url, expected, late):
    gas = [{"type_id": 4, "label": "Gas"}]
    coordinator = make_coordinator([])
    coordinator.client.base_url = portal_url
    coordinator.discovered_services = [] if late else gas
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry": coordinator}}
    entry = MagicMock()
    entry.entry_id = "entry"
    entities = []

    asyncio.run(async_setup_entry(hass, entry, entities.extend))
    if late:
        assert not any(isinstance(e, PsegGasEnergySensor) for e in entities)
    coordinator.discovered_services = gas
    listener = coordinator.async_add_listener.call_args.args[0]
    listener()
    listener()

    assert sum(isinstance(e, PsegGasEnergySensor) for e in entities) == expected
    assert sum(isinstance(e, PsegGasConsumptionSensor) for e in entities) == 1
