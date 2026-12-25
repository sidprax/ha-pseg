"""Unit tests for electric meter config subentries (PR 2)."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntryChange,
    ConfigEntryState,
    ConfigSubentry,
)

import custom_components.pseg as pseg_init
import tests.conftest  # noqa: F401
from custom_components.pseg import coordinator as coordinator_module
from custom_components.pseg import sensor as sensor_module
from custom_components.pseg.const import (
    CONF_COOKIE,
    CONF_ELECTRIC_METER_NEXT_SLOT,
    CONF_ELECTRIC_METER_SLOTS,
    CONF_ELECTRIC_METERS,
    CONF_METER,
    DOMAIN,
    SERVICE_TYPE_ELECTRIC,
    SERVICE_TYPE_GAS,
    SUBENTRY_TYPE_ELECTRIC_METER,
)
from custom_components.pseg.coordinator import (
    PsegDataUpdateCoordinator,
    electric_meter_ambiguous_issue_id,
    electric_meter_replaced_issue_id,
)
from custom_components.pseg.diagnostics import async_get_config_entry_diagnostics
from custom_components.pseg.meters import (
    allocate_meter_slot,
    electric_statistic_ids,
    meter_title,
    move_meter_slot,
)
from custom_components.pseg.pseg_client import PsegClient, PsegConnectionError
from custom_components.pseg.sensor import (
    PsegConnectionStatusSensor,
    PsegElectricityConsumptionSensor,
    PsegElectricityCostSensor,
    PsegElectricityLatestDateSensor,
    PsegElectricityMeterSensor,
    PsegGasConsumptionSensor,
    PsegNextUpdateSensor,
    PsegTemperatureSensor,
)
from custom_components.pseg.sensor import (
    async_setup_entry as async_setup_sensors,
)

NY = ZoneInfo("America/New_York")
X0 = int(datetime(2026, 10, 20, 12, tzinfo=UTC).timestamp() * 1000)
HOUR_MS = 3_600_000
DAY_MS = 86_400_000


def _disc_meter(
    internal_id: str,
    number: str,
    *,
    active: bool = True,
    rate_code: str | None = "(RS)",
    start_date: str = "01/01/2025",
) -> dict:
    return {
        "internal_id": internal_id,
        "meter_number": number,
        "active": active,
        "rate_code": rate_code,
        "start_date": start_date,
        "end_date": None if active else "09/30/2026",
    }


def _electric_service(meters: list[dict]) -> list[dict]:
    return [
        {
            "type_id": SERVICE_TYPE_ELECTRIC,
            "label": "Electric",
            "selected": True,
            "meters": meters,
        }
    ]


class FakeEntry:
    """In-memory ConfigEntry supporting data and subentry mutations."""

    def __init__(
        self,
        entry_id: str = "entry1",
        title: str = "PSE&G Energy",
        data: dict | None = None,
        options: dict | None = None,
        subentries: dict[str, ConfigSubentry] | None = None,
        state: ConfigEntryState = ConfigEntryState.LOADED,
    ) -> None:
        self.entry_id = entry_id
        self.title = title
        self.unique_id = None
        self.version = 1
        self.data = MappingProxyType(dict(data or {}))
        self.options = MappingProxyType(dict(options or {}))
        self.subentries: dict[str, ConfigSubentry] = dict(subentries or {})
        self.state = state
        self._unload_callbacks: list = []
        self.add_update_listener = MagicMock()

    def async_on_unload(self, cb):
        self._unload_callbacks.append(cb)

    def run_unload_callbacks(self):
        for cb in list(self._unload_callbacks):
            cb()
        self._unload_callbacks.clear()


class FakeDispatcher:
    """Minimal HA dispatcher for SIGNAL_CONFIG_ENTRY_CHANGED tests."""

    def __init__(self) -> None:
        self.listeners: dict[str, list] = {}

    def connect(self, hass, signal, target):
        self.listeners.setdefault(signal, []).append(target)

        def _unsub():
            if target in self.listeners.get(signal, []):
                self.listeners[signal].remove(target)

        return _unsub

    def send(self, signal, *args):
        for target in list(self.listeners.get(signal, [])):
            target(*args)


class FakeIssueRegistry:
    """In-memory repair issue registry."""

    def __init__(self) -> None:
        self.issues: dict[tuple[str, str], dict] = {}

    def create(self, hass, domain, issue_id, **kwargs):
        self.issues[(domain, issue_id)] = dict(kwargs)

    def delete(self, hass, domain, issue_id):
        self.issues.pop((domain, issue_id), None)


class FakeRecorder:
    """In-memory external statistics recorder supporting arbitrary statistic IDs."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[datetime, dict]] = {}
        self.metadata: dict[str, dict] = {}
        self.writes: list[tuple[str, list[dict]]] = []

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def statistics_during_period(self, hass, start, end, statistic_ids, period, units, types):
        return {
            sid: [
                dict(row)
                for ts, row in sorted(self.rows.get(sid, {}).items())
                if start <= ts and (end is None or ts < end)
            ]
            for sid in sorted(statistic_ids)
        }

    def get_last_statistics(self, hass, number, statistic_id, include_start, types):
        rows = sorted(
            self.rows.get(statistic_id, {}).values(),
            key=lambda row: row["start"],
            reverse=True,
        )
        return {statistic_id: [dict(row) for row in rows[:number]]}

    def add_external_statistics(self, hass, metadata, rows):
        sid = metadata["statistic_id"]
        self.metadata[sid] = dict(metadata)
        self.writes.append((sid, [dict(row) for row in rows]))
        bucket = self.rows.setdefault(sid, {})
        for row in rows:
            bucket[row["start"]] = dict(row)


def _wire_hass(entry: FakeEntry, dispatcher: FakeDispatcher | None = None):
    hass = MagicMock()
    hass.config.time_zone = "America/New_York"
    hass.data = {DOMAIN: {}}
    hass.is_stopping = False

    async def _run_exec(func, *args):
        return func(*args)

    hass.async_add_executor_job = _run_exec

    def _update_entry(target, *, data=None, options=None, title=None):
        if data is not None:
            target.data = MappingProxyType(dict(data))
        if options is not None:
            target.options = MappingProxyType(dict(options))
        if title is not None:
            target.title = title
        if dispatcher is not None:
            dispatcher.send(SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.UPDATED, target)
        return True

    def _add_subentry(target, subentry: ConfigSubentry):
        target.subentries[subentry.subentry_id] = subentry
        if dispatcher is not None:
            dispatcher.send(SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.UPDATED, target)
        return True

    def _update_subentry(target, subentry: ConfigSubentry, *, data=None, title=None, unique_id=None):
        if unique_id is not None:
            object.__setattr__(subentry, "unique_id", unique_id)
        if title is not None:
            object.__setattr__(subentry, "title", title)
        if data is not None:
            object.__setattr__(subentry, "data", MappingProxyType(dict(data)))
        if dispatcher is not None:
            dispatcher.send(SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.UPDATED, target)
        return True

    def _remove_subentry(target, subentry_id: str):
        target.subentries.pop(subentry_id, None)
        if dispatcher is not None:
            dispatcher.send(SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryChange.UPDATED, target)
        return True

    hass.config_entries.async_update_entry = MagicMock(side_effect=_update_entry)
    hass.config_entries.async_add_subentry = MagicMock(side_effect=_add_subentry)
    hass.config_entries.async_update_subentry = MagicMock(side_effect=_update_subentry)
    hass.config_entries.async_remove_subentry = MagicMock(side_effect=_remove_subentry)
    hass.config_entries.async_schedule_reload = MagicMock()
    hass.config_entries.async_get_entry = MagicMock(return_value=entry)
    hass.config_entries.async_get_known_entry = MagicMock(return_value=entry)
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    return hass


def _patch_runtime(monkeypatch, recorder: FakeRecorder, issues: FakeIssueRegistry):
    monkeypatch.setattr(coordinator_module, "get_instance", lambda _hass: recorder)
    monkeypatch.setattr(
        coordinator_module,
        "async_add_external_statistics",
        recorder.add_external_statistics,
    )
    monkeypatch.setattr(
        coordinator_module,
        "statistics_during_period",
        recorder.statistics_during_period,
    )
    monkeypatch.setattr(
        coordinator_module,
        "get_last_statistics",
        recorder.get_last_statistics,
    )
    monkeypatch.setattr(coordinator_module, "StatisticData", lambda **row: row)
    monkeypatch.setattr(
        coordinator_module.dt_util, "get_time_zone", lambda _name: NY, raising=False
    )
    monkeypatch.setattr(
        coordinator_module.dt_util,
        "as_utc",
        lambda v: v.astimezone(UTC),
        raising=False,
    )
    monkeypatch.setattr(coordinator_module.dt_util, "UTC", UTC)
    monkeypatch.setattr(coordinator_module.ir, "async_create_issue", issues.create)
    monkeypatch.setattr(coordinator_module.ir, "async_delete_issue", issues.delete)


def _two_meter_chart_payload(*, include_solar_on_second: bool = False) -> dict:
    series = [
        {"visible": False, "data": [[X0, 1.0]]},
        {
            "name": "Meter #11111 (RS)",
            "data": [
                {"x": X0, "y": 1.5, "hs": {"start": "10/20/2026"}},
                {"x": X0 + HOUR_MS, "y": 2.5, "hs": {"start": "10/20/2026"}},
            ],
        },
        {
            "name": "Meter #22222 (RS)",
            "data": [
                {"x": X0, "y": 3.0, "hs": {"start": "10/20/2026"}},
                {"x": X0 + HOUR_MS, "y": 0.0, "hs": {"start": "10/20/2026"}},
            ],
        },
    ]
    if include_solar_on_second:
        series.append(
            {
                "name": "Meter #22222 (RS)",
                "data": [
                    {"x": X0, "y": 0.0, "hs": {"start": "10/20/2026"}},
                    {"x": X0 + HOUR_MS, "y": -4.0, "hs": {"start": "10/20/2026"}},
                ],
            }
        )
    series.append({"name": "Temperature", "data": [{"x": X0, "y": 68.0, "tr": "60-72"}]})
    return {"AjaxResults": [], "Data": {"series": series}}


# ---------------------------------------------------------------------------
# 1. Legacy IDs byte-identical for slot 1 & data model slot rules
# ---------------------------------------------------------------------------


def test_slot_1_legacy_ids_byte_identical_with_upstream_main():
    """Slot 1 statistics, metadata names, unique IDs, and suggested entity IDs match upstream/main."""
    ids1 = electric_statistic_ids(1)
    assert ids1.consumption_id == "pseg:electricity_consumption"
    assert ids1.cost_id == "pseg:electricity_cost"
    assert ids1.consumption_name == "PSE&G Electricity Consumption"
    assert ids1.cost_name == "PSE&G Electricity Cost"
    assert ids1.return_id == "pseg:electricity_return"
    assert ids1.comp_id == "pseg:electricity_return_compensation"
    assert ids1.return_name == "PSE&G Electricity Returned"
    assert ids1.comp_name == "PSE&G Electricity Return Compensation"

    ids2 = electric_statistic_ids(2)
    assert ids2.consumption_id == "pseg:electricity_consumption_2"
    assert ids2.cost_id == "pseg:electricity_cost_2"
    assert ids2.consumption_name == "PSE&G Electricity Consumption 2"
    assert ids2.cost_name == "PSE&G Electricity Cost 2"
    assert ids2.return_id == "pseg:electricity_return_2"
    assert ids2.comp_id == "pseg:electricity_return_compensation_2"
    assert ids2.return_name == "PSE&G Electricity Returned 2"
    assert ids2.comp_name == "PSE&G Electricity Return Compensation 2"

    entry = FakeEntry(entry_id="abc123")
    coord = MagicMock()
    for cls, key in (
        (PsegElectricityConsumptionSensor, "electricity_consumption"),
        (PsegElectricityCostSensor, "electricity_cost"),
        (PsegElectricityMeterSensor, "meter_id"),
        (PsegElectricityLatestDateSensor, "latest_reading_date"),
    ):
        legacy = cls(coord, entry)
        slot1 = cls(coord, entry, internal_id="m1", meter_number="11111", slot=1)
        slot2 = cls(coord, entry, internal_id="m2", meter_number="22222", slot=2)
        assert slot1.unique_id == legacy.unique_id == f"abc123_{key}"
        assert slot1.entity_id == legacy.entity_id == f"sensor.pseg_{key}"
        assert slot2.unique_id == f"abc123_{key}_2"
        assert slot2.entity_id == f"sensor.pseg_{key}_2"


def test_slot_allocation_reuse_and_no_reuse_for_new_meter():
    """Re-adding a removed meter restores its slot; a different meter gets next_slot."""
    data = {
        CONF_ELECTRIC_METER_SLOTS: {"m1": 1, "m2": 2},
        CONF_ELECTRIC_METER_NEXT_SLOT: 3,
    }
    # Removing m1 leaves m1 -> 1 in the map; re-adding m1 reuses slot 1.
    slot, slots, next_slot = allocate_meter_slot(data, "m1")
    assert slot == 1
    assert slots == {"m1": 1, "m2": 2}
    assert next_slot == 3

    # A brand new meter m3 never gets slot 1 or 2; it gets 3 and next_slot grows to 4.
    slot, slots, next_slot = allocate_meter_slot(data, "m3")
    assert slot == 3
    assert slots == {"m1": 1, "m2": 2, "m3": 3}
    assert next_slot == 4


def test_move_meter_slot_rules():
    """Moving a slot removes old_id and never reuses a slot previously held by new_id."""
    data = {
        CONF_ELECTRIC_METER_SLOTS: {"old": 1, "new": 2},
        CONF_ELECTRIC_METER_NEXT_SLOT: 3,
    }
    slots, next_slot = move_meter_slot(data, "old", "new", 1)
    assert slots == {"new": 1}
    assert next_slot == 3

    # Re-adding old gets a new slot (3), NOT 1 and NOT 2.
    slot_old, slots_after, next_after = allocate_meter_slot(
        {CONF_ELECTRIC_METER_SLOTS: slots, CONF_ELECTRIC_METER_NEXT_SLOT: next_slot},
        "old",
    )
    assert slot_old == 3
    assert slots_after == {"new": 1, "old": 3}
    assert next_after == 4


def test_meter_title_includes_rate_only_on_duplicate_number():
    m1 = _disc_meter("id1", "123", rate_code="Off-Peak - (194)")
    m2 = _disc_meter("id2", "123", rate_code="On-Peak - (194)")
    m3 = _disc_meter("id3", "456", rate_code="(RS)")
    all_m = [m1, m2, m3]
    assert meter_title(m1, all_m) == "Meter 123 - Off-Peak - (194)"
    assert meter_title(m2, all_m) == "Meter 123 - On-Peak - (194)"
    assert meter_title(m3, all_m) == "Meter 456"


# ---------------------------------------------------------------------------
# 2. Client per-meter chart parsing & backfill
# ---------------------------------------------------------------------------


def test_client_parse_chart_data_two_meters_and_solar():
    """_parse_chart_data returns automatic pick at top level and per-meter fields keyed by series."""
    client = PsegClient(cookie="MM_SID=abc", user_configured_rate=0.2)
    parsed = client._parse_chart_data(_two_meter_chart_payload(include_solar_on_second=True))

    # Top-level keeps automatic pick (first meter with usage: Meter #11111)
    assert parsed["meter"] == "Meter #11111 (RS)"
    assert parsed["latest_kwh"] == 4.0
    assert parsed["return_hourly_records"] == []
    assert len(parsed["chart_meter_series"]) == 3

    per_meter = parsed["meter_series_data"]
    assert set(per_meter.keys()) == {"Meter #11111 (RS)", "Meter #22222 (RS)"}
    assert per_meter["Meter #11111 (RS)"]["latest_kwh"] == 4.0
    assert per_meter["Meter #11111 (RS)"]["latest_cost"] == 0.8
    assert per_meter["Meter #11111 (RS)"]["return_hourly_records"] == []

    m2 = per_meter["Meter #22222 (RS)"]
    assert m2["latest_kwh"] == 3.0
    assert m2["latest_cost"] == 0.6
    assert [r["kwh"] for r in m2["return_hourly_records"]] == [0.0, 4.0]
    assert m2["history_14d"][0]["return_kwh"] == 4.0
    assert m2["history_14d"][0]["return_cost"] == 0.8


def test_client_fetch_history_range_per_meter_single_request():
    """fetch_history_range(per_meter=True) extracts all meters without extra portal requests."""
    client = PsegClient(cookie="MM_SID=abc", user_configured_rate=0.2)
    client.session = MagicMock()
    post_resp = MagicMock(status_code=200, is_redirect=False)
    get_resp = MagicMock(status_code=200, is_redirect=False)
    get_resp.json.return_value = _two_meter_chart_payload(include_solar_on_second=True)
    client.session.post.return_value = post_resp
    client.session.get.return_value = get_resp

    with patch.object(client, "_get_verification_token", return_value="tok"):
        per_meter = client.fetch_history_range("2026-10-20", "2026-10-20", per_meter=True)
        # Only one POST + one GET (not one per meter; _select_service_type also calls get once)
        assert client.session.post.call_count == 1
        assert set(per_meter.keys()) == {"Meter #11111 (RS)", "Meter #22222 (RS)"}
        assert per_meter["Meter #11111 (RS)"][0]["kwh"] == 2.5
        assert per_meter["Meter #22222 (RS)"][0]["return_kwh"] == 4.0

        # Legacy per_meter=False still returns a list
        legacy = client.fetch_history_range("2026-10-20", "2026-10-20")
        assert isinstance(legacy, list)
        assert legacy[0]["date"] == "2026-10-20"


# ---------------------------------------------------------------------------
# 3. Coordinator migration tests
# ---------------------------------------------------------------------------


def test_migration_identified_writes_statistics_once_and_creates_slot_1(monkeypatch):
    """Identified migration creates slot map + slot 1 subentry and writes stats once."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(data={CONF_COOKIE: "MM_SID=1"})
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_electric_service([_disc_meter("m1", "11111")])
    )
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    data = asyncio.run(coord._async_update_data())

    assert entry.data[CONF_ELECTRIC_METER_SLOTS] == {"m1": 1}
    assert entry.data[CONF_ELECTRIC_METER_NEXT_SLOT] == 2
    assert len(entry.subentries) == 1
    sub = next(iter(entry.subentries.values()))
    assert sub.subentry_type == SUBENTRY_TYPE_ELECTRIC_METER
    assert sub.unique_id == "m1"
    assert sub.title == "Meter 11111"
    assert dict(sub.data) == {
        "internal_id": "m1",
        "meter_number": "11111",
        "rate_code": "(RS)",
        "slot": 1,
    }
    # Statistics written ONCE for consumption and ONCE for cost (not twice, not lost)
    consumption_writes = [w for w in recorder.writes if w[0] == "pseg:electricity_consumption"]
    cost_writes = [w for w in recorder.writes if w[0] == "pseg:electricity_cost"]
    assert len(consumption_writes) == 1
    assert len(cost_writes) == 1
    assert "m1" in data["meters"]
    assert data["meters"]["m1"]["latest_kwh"] == 4.0


def test_migration_not_identified_keeps_legacy_behavior(monkeypatch):
    """When meter cannot be uniquely identified, entry stays unmigrated and stats write once."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(data={CONF_COOKIE: "MM_SID=1"})
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    # Two meters with same number and same rate -> ambiguous -> cannot identify
    client.discover_services = MagicMock(
        return_value=_electric_service(
            [
                _disc_meter("m1a", "11111", rate_code="(RS)"),
                _disc_meter("m1b", "11111", rate_code="(RS)"),
            ]
        )
    )
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    assert CONF_ELECTRIC_METER_SLOTS not in entry.data
    assert entry.subentries == {}
    consumption_writes = [w for w in recorder.writes if w[0] == "pseg:electricity_consumption"]
    assert len(consumption_writes) == 1


def test_migration_discovery_succeeds_later_with_24h_throttle(monkeypatch):
    """If discovery returns empty/unmatched first, migration retries discovery after 24h."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    now = [datetime(2026, 10, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now[0])

    entry = FakeEntry(data={CONF_COOKIE: "MM_SID=1"})
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(return_value=[])
    client.fetch_energy_data = MagicMock(
        side_effect=lambda _days: client._parse_chart_data(_two_meter_chart_payload())
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    # Poll 1: discovery returns empty -> stays unmigrated
    asyncio.run(coord._async_update_data())
    assert CONF_ELECTRIC_METER_SLOTS not in entry.data
    assert client.discover_services.call_count == 1

    # Poll 2 (4 hours later): within 24h throttle -> discovery NOT called again
    now[0] += timedelta(hours=4)
    asyncio.run(coord._async_update_data())
    assert client.discover_services.call_count == 1
    assert CONF_ELECTRIC_METER_SLOTS not in entry.data

    # Poll 3 (24+ hours later): discovery retries and now returns the meter -> migrates!
    now[0] += timedelta(hours=21)
    client.discover_services.return_value = _electric_service([_disc_meter("m1", "11111")])
    asyncio.run(coord._async_update_data())
    assert client.discover_services.call_count == 2
    assert entry.data[CONF_ELECTRIC_METER_SLOTS] == {"m1": 1}
    assert len(entry.subentries) == 1


def test_already_migrated_with_zero_subentries_does_not_recreate_or_fallback(monkeypatch):
    """Slot map with zero subentries stays migrated, imports no electric stats, keeps gas."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=[
            *_electric_service([_disc_meter("m1", "11111")]),
            {"type_id": SERVICE_TYPE_GAS, "label": "Natural Gas", "selected": False, "meters": []},
        ]
    )
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )
    client.fetch_gas_data = MagicMock(
        return_value=[
            {
                "start": datetime(2026, 9, 1, tzinfo=UTC).date(),
                "end": datetime(2026, 9, 30, tzinfo=UTC).date(),
                "ccf": 12.0,
                "meter": "0001 (PGBRSGH)",
            }
        ]
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    data = asyncio.run(coord._async_update_data())

    assert entry.subentries == {}
    assert data["meters"] == {}
    assert "pseg:electricity_consumption" not in recorder.rows
    assert "pseg:gas_consumption" in recorder.rows


# ---------------------------------------------------------------------------
# 4. Multi-meter recording, solar + normal, ambiguous, failure isolation
# ---------------------------------------------------------------------------


def test_two_meters_net_metered_plus_normal_records_separate_slots(monkeypatch):
    """Records normal meter under slot 1 and net-metered meter under slot 2 (with return stats)."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="m1",
        data={"internal_id": "m1", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    sub2 = ConfigSubentry(
        subentry_id="sub2",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 22222",
        unique_id="m2",
        data={"internal_id": "m2", "meter_number": "22222", "rate_code": "(RS)", "slot": 2},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1, "m2": 2},
            CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        },
        subentries={"sub1": sub1, "sub2": sub2},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_electric_service([_disc_meter("m1", "11111"), _disc_meter("m2", "22222")])
    )
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload(include_solar_on_second=True))
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    data = asyncio.run(coord._async_update_data())

    # Slot 1 normal meter
    assert "pseg:electricity_consumption" in recorder.rows
    assert "pseg:electricity_cost" in recorder.rows
    assert "pseg:electricity_return" not in recorder.rows
    assert recorder.metadata["pseg:electricity_consumption"]["name"] == "PSE&G Electricity Consumption"

    # Slot 2 net-metered solar meter
    assert "pseg:electricity_consumption_2" in recorder.rows
    assert "pseg:electricity_cost_2" in recorder.rows
    assert "pseg:electricity_return_2" in recorder.rows
    assert "pseg:electricity_return_compensation_2" in recorder.rows
    assert (
        recorder.metadata["pseg:electricity_consumption_2"]["name"]
        == "PSE&G Electricity Consumption 2"
    )
    assert (
        recorder.metadata["pseg:electricity_return_2"]["name"]
        == "PSE&G Electricity Returned 2"
    )
    assert data["meters"]["m1"]["latest_kwh"] == 4.0
    assert data["meters"]["m2"]["latest_kwh"] == 3.0


def test_ambiguous_meter_raises_repair_issue_and_skips_import(monkeypatch):
    """Ambiguous chart match skips import, raises repair issue, and clears it once resolved."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111 - Off-Peak - (194)",
        unique_id="m_off",
        data={
            "internal_id": "m_off",
            "meter_number": "11111",
            "rate_code": "Off-Peak - (194)",
            "slot": 1,
        },
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m_off": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={"sub1": sub1},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_electric_service(
            [
                _disc_meter("m_off", "11111", rate_code="Off-Peak - (194)"),
                _disc_meter("m_on", "11111", rate_code="On-Peak - (194)"),
            ]
        )
    )
    ambiguous_chart = {
        "AjaxResults": [],
        "Data": {
            "series": [
                {"visible": False, "data": []},
                {
                    "name": "Meter #11111 (194)",
                    "data": [{"x": X0, "y": 5.0, "hs": {"start": "10/20/2026"}}],
                },
            ]
        },
    }
    client.fetch_energy_data = MagicMock(return_value=client._parse_chart_data(ambiguous_chart))

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    # No import and repair issue raised
    assert recorder.rows == {}
    issue_key = (DOMAIN, electric_meter_ambiguous_issue_id("entry1", "sub1"))
    assert issue_key in issues.issues
    assert issues.issues[issue_key]["translation_key"] == "electric_meter_ambiguous"

    # Next poll has unambiguous series name -> imports and clears repair issue
    clear_chart = {
        "AjaxResults": [],
        "Data": {
            "series": [
                {"visible": False, "data": []},
                {
                    "name": "Meter #11111 (194) - Off-Peak",
                    "data": [{"x": X0, "y": 5.0, "hs": {"start": "10/20/2026"}}],
                },
            ]
        },
    }
    client.fetch_energy_data = MagicMock(return_value=client._parse_chart_data(clear_chart))
    asyncio.run(coord._async_update_data())

    assert "pseg:electricity_consumption" in recorder.rows
    assert issue_key not in issues.issues


def test_missing_meter_in_poll_keeps_last_data_no_issue_and_no_fallback(monkeypatch):
    """A meter without readings in one poll keeps its previous data and raises no repair issue."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="m1",
        data={"internal_id": "m1", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    sub2 = ConfigSubentry(
        subentry_id="sub2",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 22222",
        unique_id="m2",
        data={"internal_id": "m2", "meter_number": "22222", "rate_code": "(RS)", "slot": 2},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1, "m2": 2},
            CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        },
        subentries={"sub1": sub1, "sub2": sub2},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_electric_service([_disc_meter("m1", "11111"), _disc_meter("m2", "22222")])
    )
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    data1 = asyncio.run(coord._async_update_data())
    assert data1["meters"]["m2"]["latest_kwh"] == 3.0

    # Second poll has only Meter #11111
    only_m1_chart = {
        "AjaxResults": [],
        "Data": {
            "series": [
                {"visible": False, "data": []},
                {
                    "name": "Meter #11111 (RS)",
                    "data": [{"x": X0 + DAY_MS, "y": 9.0, "hs": {"start": "10/21/2026"}}],
                },
            ]
        },
    }
    client.fetch_energy_data = MagicMock(return_value=client._parse_chart_data(only_m1_chart))
    data2 = asyncio.run(coord._async_update_data())

    # m2 keeps its last data (3.0), did not fall back to m1 (9.0), and no repair issue
    assert data2["meters"]["m1"]["latest_kwh"] == 9.0
    assert data2["meters"]["m2"]["latest_kwh"] == 3.0
    assert issues.issues == {}


def test_one_meter_stat_failure_does_not_stop_other_meter_or_gas(monkeypatch):
    """An exception recording slot 1 statistics does not prevent slot 2 or gas."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="m1",
        data={"internal_id": "m1", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    sub2 = ConfigSubentry(
        subentry_id="sub2",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 22222",
        unique_id="m2",
        data={"internal_id": "m2", "meter_number": "22222", "rate_code": "(RS)", "slot": 2},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1, "m2": 2},
            CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        },
        subentries={"sub1": sub1, "sub2": sub2},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=[
            *_electric_service([_disc_meter("m1", "11111"), _disc_meter("m2", "22222")]),
            {"type_id": SERVICE_TYPE_GAS, "label": "Natural Gas", "selected": False, "meters": []},
        ]
    )
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )
    client.fetch_gas_data = MagicMock(
        return_value=[
            {
                "start": datetime(2026, 9, 1, tzinfo=UTC).date(),
                "end": datetime(2026, 9, 30, tzinfo=UTC).date(),
                "ccf": 10.0,
                "meter": "0001 (PGBRSGH)",
            }
        ]
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    real_record = coord.async_record_statistics

    async def _flaky_record(*args, **kwargs):
        if kwargs.get("consumption_id") == "pseg:electricity_consumption":
            raise RuntimeError("boom on slot 1")
        return await real_record(*args, **kwargs)

    coord.async_record_statistics = _flaky_record
    asyncio.run(coord._async_update_data())

    assert "pseg:electricity_consumption" not in recorder.rows
    assert "pseg:electricity_consumption_2" in recorder.rows
    assert "pseg:gas_consumption" in recorder.rows


# ---------------------------------------------------------------------------
# 5. Meter replacement tests (automatic, two active, empty discovery)
# ---------------------------------------------------------------------------


def test_replacement_automatic_switches_subentry_and_moves_slot(monkeypatch):
    """Single affected subentry + single unused active meter switches automatically."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="old_id",
        data={"internal_id": "old_id", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    # Pretend new_id previously held slot 2 before being removed
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"old_id": 1, "new_id": 2},
            CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        },
        subentries={"sub1": sub1},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_electric_service(
            [
                _disc_meter("old_id", "11111", active=False),
                _disc_meter("new_id", "22222", start_date="10/01/2026"),
            ]
        )
    )
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    # Subentry switched to new_id while keeping slot 1
    assert sub1.unique_id == "new_id"
    assert sub1.title == "Meter 22222"
    assert dict(sub1.data) == {
        "internal_id": "new_id",
        "meter_number": "22222",
        "rate_code": "(RS)",
        "slot": 1,
    }
    # Slot moved: new_id -> 1, old_id removed, slot 2 NOT reused (next_slot stays 3)
    assert entry.data[CONF_ELECTRIC_METER_SLOTS] == {"new_id": 1}
    assert entry.data[CONF_ELECTRIC_METER_NEXT_SLOT] == 3
    # Recorded new meter's data into slot 1's legacy statistics
    assert "pseg:electricity_consumption" in recorder.rows
    assert issues.issues == {}


@pytest.mark.parametrize(
    "started, switches",
    [("08/23/2023", True), ("08/16/2023", True), ("03/19/2009", False), (None, True)],
)
def test_replacement_only_switches_if_meters_did_not_run_side_by_side(
    monkeypatch, started, switches
):
    """A second meter that ran next to the retired one must not continue its history."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)
    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="old_id",
        data={"internal_id": "old_id", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"old_id": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={"sub1": sub1},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    old_meter = {**_disc_meter("old_id", "99999", active=False), "end_date": "08/21/2023"}
    new_meter = {**_disc_meter("new_id", "22222", active=True), "start_date": started}
    client.discover_services = MagicMock(return_value=_electric_service([old_meter, new_meter]))
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    assert sub1.data["internal_id"] == ("new_id" if switches else "old_id")
    issue_key = (DOMAIN, electric_meter_replaced_issue_id("entry1", "sub1"))
    assert (issue_key in issues.issues) is not switches
    assert ("pseg:electricity_consumption" in recorder.rows) is switches


@pytest.mark.parametrize("in_meter_list", [True, False])
def test_replacement_records_old_meter_first_in_one_write(monkeypatch, in_meter_list):
    """The old meter's missing readings are kept, and the new meter continues after them."""
    recorder = FakeRecorder()
    _patch_runtime(monkeypatch, recorder, FakeIssueRegistry())
    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="old_id",
        data={"internal_id": "old_id", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"old_id": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={"sub1": sub1},
    )
    payload = _two_meter_chart_payload()
    old_series, new_series = payload["Data"]["series"][1:3]
    # Zeros after the old meter's last day must not take the new meter's place.
    old_series["data"].append({"x": X0 + 24 * HOUR_MS, "y": 0.0, "hs": {"start": "10/21/2026"}})
    if not in_meter_list:
        old_series["data"].pop()
    new_series["data"].append({"x": X0 + 24 * HOUR_MS, "y": 7.0, "hs": {"start": "10/21/2026"}})
    old_meter = {**_disc_meter("old_id", "11111", active=False), "end_date": "10/20/2026"}
    new_meter = _disc_meter("new_id", "22222", start_date="10/20/2026")
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_electric_service([old_meter, new_meter] if in_meter_list else [new_meter])
    )
    client.fetch_energy_data = MagicMock(return_value=client._parse_chart_data(payload))
    coord = PsegDataUpdateCoordinator(
        _wire_hass(entry), client, dict(entry.data), config_entry=entry
    )
    asyncio.run(coord._async_update_data())

    assert sub1.data["internal_id"] == "new_id"
    writes = [rows for sid, rows in recorder.writes if sid == "pseg:electricity_consumption"]
    assert len(writes) == 1
    assert [(row["state"], row["sum"]) for row in writes[0]] == [
        (0.0, 0.0),
        (1.5, 1.5),
        (2.5, 4.0),
        (7.0, 11.0),
    ]


@pytest.mark.parametrize("rate, imported", [("(RS)", True), ("(194)", False), (None, False)])
def test_failed_discovery_compares_the_rate(monkeypatch, rate, imported):
    """Without the meter list another meter may share the number, so the rate must fit."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)
    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="m1",
        data={"internal_id": "m1", "meter_number": "11111", "rate_code": rate, "slot": 1},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={"sub1": sub1},
    )
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(side_effect=PsegConnectionError("offline"))
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )
    coord = PsegDataUpdateCoordinator(
        _wire_hass(entry), client, dict(entry.data), config_entry=entry
    )
    asyncio.run(coord._async_update_data())
    assert ("pseg:electricity_consumption" in recorder.rows) is imported
    assert issues.issues == {}


def test_replacement_two_active_meters_raises_repair_issue(monkeypatch):
    """When two active meters exist, replacement is not automatic and raises a repair issue."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="old_id",
        data={"internal_id": "old_id", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"old_id": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={"sub1": sub1},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_electric_service(
            [
                _disc_meter("old_id", "11111", active=False),
                _disc_meter("new_a", "22222", active=True),
                _disc_meter("new_b", "33333", active=True),
            ]
        )
    )
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    # Subentry untouched
    assert sub1.data["internal_id"] == "old_id"
    issue_key = (DOMAIN, electric_meter_replaced_issue_id("entry1", "sub1"))
    assert issue_key in issues.issues
    assert issues.issues[issue_key]["translation_key"] == "electric_meter_replaced"


def test_replacement_empty_discovery_never_counts_as_gone(monkeypatch):
    """Empty or failed discovery must never trigger replacement or repair issues."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="m1",
        data={"internal_id": "m1", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={"sub1": sub1},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(return_value=[])
    client.fetch_energy_data = MagicMock(
        return_value=client._parse_chart_data(_two_meter_chart_payload())
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    assert sub1.data["internal_id"] == "m1"
    assert issues.issues == {}
    # Fallback matching via subentry stored number/rate still matched Meter #11111
    assert "pseg:electricity_consumption" in recorder.rows


# ---------------------------------------------------------------------------
# 6. Backfill for two meters
# ---------------------------------------------------------------------------


def test_backfill_for_two_meters_records_both_slots_and_updates_latest(monkeypatch):
    """Backfill imports both electric subentries from one per_meter fetch and updates sensor data."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="m1",
        data={"internal_id": "m1", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    sub2 = ConfigSubentry(
        subentry_id="sub2",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 22222",
        unique_id="m2",
        data={"internal_id": "m2", "meter_number": "22222", "rate_code": "(RS)", "slot": 2},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1, "m2": 2},
            CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        },
        subentries={"sub1": sub1, "sub2": sub2},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.fetch_history_range = MagicMock(
        return_value={
            "Meter #11111 (RS)": [
                {"date": "2026-10-19", "kwh": 5.0, "cost": 1.0},
                {"date": "2026-10-20", "kwh": 6.0, "cost": 1.2},
            ],
            "Meter #22222 (RS)": [
                {"date": "2026-10-19", "kwh": 3.0, "cost": 0.6, "return_kwh": 2.0, "return_cost": 0.4},
                {"date": "2026-10-20", "kwh": 4.0, "cost": 0.8, "return_kwh": 1.0, "return_cost": 0.2},
            ],
        }
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.discovered_services = _electric_service(
        [_disc_meter("m1", "11111"), _disc_meter("m2", "22222")]
    )
    coord._last_valid_data = {"meters": {}}
    coord.async_set_updated_data = MagicMock()

    inserted = asyncio.run(coord.async_backfill_history("2026-10-19", "2026-10-20"))
    assert inserted == 4
    client.fetch_history_range.assert_called_once_with("2026-10-19", "2026-10-20", 90, True)
    assert "pseg:electricity_consumption" in recorder.rows
    assert "pseg:electricity_consumption_2" in recorder.rows
    assert "pseg:electricity_return_2" in recorder.rows
    assert coord._last_valid_data["meters"]["m1"]["latest_kwh"] == 6.0
    assert coord._last_valid_data["meters"]["m1"]["previous_kwh"] == 5.0
    assert coord._last_valid_data["meters"]["m2"]["latest_kwh"] == 4.0
    assert coord._last_valid_data["meters"]["m2"]["previous_kwh"] == 3.0
    coord.async_set_updated_data.assert_called_once()


# ---------------------------------------------------------------------------
# 7. Reload behavior, cookie renewal, no reload loop, deferred migration reload
# ---------------------------------------------------------------------------


def test_cookie_renewal_does_not_reload_and_preserves_slot_map(monkeypatch):
    """Renewing cookies preserves slot map keys and never triggers a reload."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    dispatcher = FakeDispatcher()
    monkeypatch.setattr(pseg_init, "async_dispatcher_connect", dispatcher.connect)
    monkeypatch.setattr(pseg_init, "_async_start_keep_alive", lambda *a, **kw: None)

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="m1",
        data={"internal_id": "m1", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=old",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={"sub1": sub1},
    )
    hass = _wire_hass(entry, dispatcher)

    with patch.object(
        PsegDataUpdateCoordinator, "async_config_entry_first_refresh", AsyncMock(), create=True
    ):
        asyncio.run(pseg_init.async_setup_entry(hass, entry))

    # No update listener was added (compatible with OptionsFlowWithReload)
    entry.add_update_listener.assert_not_called()

    coord: PsegDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    coord.client.cookie = "MM_SID=renewed"
    coord._store_renewed_cookie()

    assert entry.data[CONF_COOKIE] == "MM_SID=renewed"
    assert entry.data[CONF_ELECTRIC_METER_SLOTS] == {"m1": 1}
    assert entry.data[CONF_ELECTRIC_METER_NEXT_SLOT] == 2
    hass.config_entries.async_schedule_reload.assert_not_called()

    # Removing a subentry deletes its issues and schedules reload once
    issues.create(hass, DOMAIN, electric_meter_ambiguous_issue_id("entry1", "sub1"))
    hass.config_entries.async_remove_subentry(entry, "sub1")
    assert (DOMAIN, electric_meter_ambiguous_issue_id("entry1", "sub1")) not in issues.issues
    hass.config_entries.async_schedule_reload.assert_called_once_with("entry1")

    # Unloading unsubscribes listener and clears remaining issues
    asyncio.run(pseg_init.async_unload_entry(hass, entry))
    entry.run_unload_callbacks()
    assert dispatcher.listeners.get(SIGNAL_CONFIG_ENTRY_CHANGED, []) == []


def test_migration_during_update_defers_reload_and_no_reload_loop(monkeypatch):
    """Migration during a scheduled poll schedules reload only after update finishes, with no loop."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    dispatcher = FakeDispatcher()
    monkeypatch.setattr(pseg_init, "async_dispatcher_connect", dispatcher.connect)
    monkeypatch.setattr(pseg_init, "_async_start_keep_alive", lambda *a, **kw: None)

    entry = FakeEntry(data={CONF_COOKIE: "MM_SID=1"})
    hass = _wire_hass(entry, dispatcher)

    # First setup runs without migration (e.g. discovery not ready yet)
    with patch.object(
        PsegDataUpdateCoordinator, "async_config_entry_first_refresh", AsyncMock(), create=True
    ):
        asyncio.run(pseg_init.async_setup_entry(hass, entry))

    coord: PsegDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    coord.client.discover_services = MagicMock(
        return_value=_electric_service([_disc_meter("m1", "11111")])
    )
    reload_called_while_in_update = []

    def _track_reload(eid):
        reload_called_while_in_update.append(coord.in_update)

    hass.config_entries.async_schedule_reload.side_effect = _track_reload

    orig_fetch = coord.client._parse_chart_data
    coord.client.fetch_energy_data = MagicMock(
        side_effect=lambda _d: orig_fetch(_two_meter_chart_payload())
    )

    asyncio.run(coord._async_update_data())

    # Reload was scheduled ONCE, and ONLY AFTER coord.in_update became False
    assert reload_called_while_in_update == [False]

    # Simulate reload: unload old listener, set up again with migrated subentry
    asyncio.run(pseg_init.async_unload_entry(hass, entry))
    entry.run_unload_callbacks()
    hass.config_entries.async_schedule_reload.reset_mock()

    with patch.object(
        PsegDataUpdateCoordinator, "async_config_entry_first_refresh", AsyncMock(), create=True
    ):
        asyncio.run(pseg_init.async_setup_entry(hass, entry))

    # Subsequent poll on the reloaded entry does NOT trigger another reload (no loop!)
    coord2: PsegDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    coord2.client.discover_services = MagicMock(
        return_value=_electric_service([_disc_meter("m1", "11111")])
    )
    coord2.client.fetch_energy_data = MagicMock(
        side_effect=lambda _d: coord2.client._parse_chart_data(_two_meter_chart_payload())
    )
    asyncio.run(coord2._async_update_data())
    hass.config_entries.async_schedule_reload.assert_not_called()


def test_migration_during_first_refresh_does_not_reload(monkeypatch):
    """When migration happens on first_refresh during setup, platforms get the subentry directly."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    dispatcher = FakeDispatcher()
    monkeypatch.setattr(pseg_init, "async_dispatcher_connect", dispatcher.connect)
    monkeypatch.setattr(pseg_init, "_async_start_keep_alive", lambda *a, **kw: None)

    entry = FakeEntry(data={CONF_COOKIE: "MM_SID=1"})
    hass = _wire_hass(entry, dispatcher)

    async def _first_refresh(self):
        self.client.discover_services = MagicMock(
            return_value=_electric_service([_disc_meter("m1", "11111")])
        )
        self.client.fetch_energy_data = MagicMock(
            return_value=self.client._parse_chart_data(_two_meter_chart_payload())
        )
        self.data = await self._async_update_data()

    with patch.object(
        PsegDataUpdateCoordinator,
        "async_config_entry_first_refresh",
        _first_refresh,
        create=True,
    ):
        asyncio.run(pseg_init.async_setup_entry(hass, entry))

    assert entry.data[CONF_ELECTRIC_METER_SLOTS] == {"m1": 1}
    assert len(entry.subentries) == 1
    hass.config_entries.async_schedule_reload.assert_not_called()


def test_unmatched_subentry_retries_discovery_after_24h(monkeypatch):
    """A migrated entry with an unmatched subentry retries discovery at most once per 24h."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    now = [datetime(2026, 10, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now[0])

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 99999",
        unique_id="m_old",
        data={"internal_id": "m_old", "meter_number": "99999", "rate_code": "(RS)", "slot": 1},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m_old": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={"sub1": sub1},
    )
    hass = _wire_hass(entry)
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_electric_service([_disc_meter("m_old", "99999", active=True)])
    )
    client.fetch_energy_data = MagicMock(
        side_effect=lambda _d: client._parse_chart_data(_two_meter_chart_payload())
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    # Poll 1: sub1 has no match in chart
    asyncio.run(coord._async_update_data())
    assert client.discover_services.call_count == 1
    assert coord.subentry_match_status == {"sub1": False}

    # Poll 2 (6 hours later): within 24h -> no re-discovery
    now[0] += timedelta(hours=6)
    asyncio.run(coord._async_update_data())
    assert client.discover_services.call_count == 1

    # Poll 3 (24+ hours later): re-discovery runs and finds the replacement meter!
    now[0] += timedelta(hours=19)
    client.discover_services.return_value = _electric_service(
        [_disc_meter("m_old", "99999", active=False),
         _disc_meter("m1", "11111", start_date="10/01/2026")]
    )
    asyncio.run(coord._async_update_data())
    assert client.discover_services.call_count == 2
    assert sub1.unique_id == "m1"
    assert coord.subentry_match_status == {"sub1": True}


def test_replacement_is_found_within_a_day_while_old_meter_is_still_in_chart(monkeypatch):
    """The daily discovery finds a swap although the old meter still matches the chart."""
    recorder = FakeRecorder()
    _patch_runtime(monkeypatch, recorder, FakeIssueRegistry())
    now = [datetime(2026, 10, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(coordinator_module.dt_util, "utcnow", lambda: now[0])

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="old_id",
        data={"internal_id": "old_id", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"old_id": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
        },
        subentries={"sub1": sub1},
    )
    client = PsegClient(cookie="MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_electric_service([_disc_meter("old_id", "11111")])
    )
    client.fetch_energy_data = MagicMock(
        side_effect=lambda _d: client._parse_chart_data(_two_meter_chart_payload())
    )
    coord = PsegDataUpdateCoordinator(
        _wire_hass(entry), client, dict(entry.data), config_entry=entry
    )
    asyncio.run(coord._async_update_data())
    assert coord.subentry_match_status == {"sub1": True}

    client.discover_services.return_value = _electric_service(
        [
            {**_disc_meter("old_id", "11111", active=False), "end_date": "10/20/2026"},
            _disc_meter("new_id", "22222", start_date="10/20/2026"),
        ]
    )
    now[0] += timedelta(hours=23)
    asyncio.run(coord._async_update_data())
    assert client.discover_services.call_count == 1
    assert sub1.data["internal_id"] == "old_id"

    now[0] += timedelta(hours=1)
    asyncio.run(coord._async_update_data())
    assert client.discover_services.call_count == 2
    assert sub1.data["internal_id"] == "new_id"
    assert entry.data[CONF_ELECTRIC_METER_SLOTS] == {"new_id": 1}


# ---------------------------------------------------------------------------
# 8. Entities and devices
# ---------------------------------------------------------------------------


def test_sensors_and_devices_migrated_and_unmigrated():
    """Migrated entry creates meter devices via account device; unmigrated stays unchanged."""
    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="m1",
        data={"internal_id": "m1", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    sub2 = ConfigSubentry(
        subentry_id="sub2",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 22222",
        unique_id="m2",
        data={"internal_id": "m2", "meter_number": "22222", "rate_code": "(RS)", "slot": 2},
    )
    entry = FakeEntry(
        entry_id="e1",
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1, "m2": 2},
            CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        },
        subentries={"sub1": sub1, "sub2": sub2},
    )
    hass = _wire_hass(entry)
    coord = PsegDataUpdateCoordinator(hass, PsegClient("MM_SID=1"), dict(entry.data), config_entry=entry)
    coord.data = {
        "meter": "Meter #11111 (RS)",
        "latest_kwh": 99.0,
        "temperature_avg": 70.0,
        "meters": {
            "m1": {
                "meter": "Meter #11111 (RS)",
                "latest_kwh": 10.0,
                "latest_cost": 2.0,
                "latest_date": "2026-10-20",
            },
            "m2": {
                "meter": "Meter #22222 (RS)",
                "latest_kwh": 20.0,
                "latest_cost": 4.0,
                "latest_date": "2026-10-20",
            },
        },
    }
    coord.async_add_listener = MagicMock(return_value=lambda: None)
    hass.data[DOMAIN][entry.entry_id] = coord

    added: list[tuple[list, str | None]] = []

    def _add_entities(entities, *, config_subentry_id=None):
        added.append((list(entities), config_subentry_id))

    asyncio.run(async_setup_sensors(hass, entry, _add_entities))

    # Call 1: account entities (no config_subentry_id)
    account_entities, account_sub = added[0]
    assert account_sub is None
    assert [type(e) for e in account_entities] == [
        PsegTemperatureSensor,
        PsegNextUpdateSensor,
        PsegConnectionStatusSensor,
    ]
    for e in account_entities:
        assert e._attr_device_info.values["identifiers"] == {(DOMAIN, "e1")}

    # Call 2: meter 1 (slot 1, config_subentry_id="sub1")
    m1_entities, m1_sub = added[1]
    assert m1_sub == "sub1"
    assert len(m1_entities) == 4
    assert m1_entities[0].unique_id == "e1_electricity_consumption"
    assert m1_entities[0].entity_id == "sensor.pseg_electricity_consumption"
    assert m1_entities[0].native_value == 10.0
    assert m1_entities[0]._attr_device_info.values["identifiers"] == {(DOMAIN, "e1_meter_1")}
    assert "via_device" not in m1_entities[0]._attr_device_info.values
    assert m1_entities[0]._attr_device_info.values["name"] == "MyMeter"
    assert m1_entities[0]._attr_device_info.values["serial_number"] == "11111"

    # Call 3: meter 2 (slot 2, config_subentry_id="sub2")
    m2_entities, m2_sub = added[2]
    assert m2_sub == "sub2"
    assert len(m2_entities) == 4
    assert m2_entities[0].unique_id == "e1_electricity_consumption_2"
    assert m2_entities[0].entity_id == "sensor.pseg_electricity_consumption_2"
    assert m2_entities[0].native_value == 20.0
    assert m2_entities[0]._attr_device_info.values["identifiers"] == {(DOMAIN, "e1_meter_2")}
    assert "via_device" not in m2_entities[0]._attr_device_info.values
    assert m2_entities[0]._attr_device_info.values["name"] == "MyMeter 2"
    assert m2_entities[0]._attr_device_info.values["serial_number"] == "22222"

    # Migrated sensor never falls back to top-level automatic pick when meter missing
    coord.data["meters"].pop("m2")
    assert m2_entities[0].native_value is None

    # Unmigrated entry creates legacy entities on account device
    unmigrated_entry = FakeEntry(entry_id="e2", data={CONF_COOKIE: "MM_SID=1"})
    unmigrated_coord = PsegDataUpdateCoordinator(
        hass, PsegClient("MM_SID=1"), dict(unmigrated_entry.data), config_entry=unmigrated_entry
    )
    unmigrated_coord.async_add_listener = MagicMock(return_value=lambda: None)
    hass.data[DOMAIN]["e2"] = unmigrated_coord
    unmigrated_added: list[tuple[list, str | None]] = []
    asyncio.run(
        async_setup_sensors(
            hass,
            unmigrated_entry,
            lambda ents, *, config_subentry_id=None: unmigrated_added.append(
                (list(ents), config_subentry_id)
            ),
        )
    )
    assert len(unmigrated_added) == 1
    assert unmigrated_added[0][1] is None
    assert len(unmigrated_added[0][0]) == 7
    assert not any(isinstance(e, PsegGasConsumptionSensor) for e in unmigrated_added[0][0])


# ---------------------------------------------------------------------------
# 9. Config flow setup selection & subentry add/reconfigure
# ---------------------------------------------------------------------------


class _Marker:
    def __init__(self, key, default=None):
        self.key = key
        self._default = default

    def default(self):
        return self._default


class _FakeVol:
    class Schema:
        def __init__(self, schema):
            self.schema = schema

    Required = _Marker
    Optional = _Marker

    @staticmethod
    def In(values):
        return values

    @staticmethod
    def Coerce(typ):
        return typ


class _FakeConfigFlow:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()


class _FakeSubentryFlow:
    def __init__(self) -> None:
        self.hass = None
        self.handler = None
        self.context = {}

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_abort(self, *, reason):
        return {"type": "abort", "reason": reason}

    def async_create_entry(self, *, title, data, unique_id=None):
        return {"type": "create_entry", "title": title, "data": data, "unique_id": unique_id}

    def async_update_and_abort(self, entry, subentry, *, data=None, title=None, unique_id=None):
        self.hass.config_entries.async_update_subentry(
            entry, subentry, data=data, title=title, unique_id=unique_id
        )
        return {"type": "abort", "reason": "reconfigure_successful"}

    def _get_entry(self):
        return self.hass.config_entries.async_get_known_entry(self.handler[0])

    def _get_reconfigure_subentry(self):
        entry = self._get_entry()
        return entry.subentries[self.context["subentry_id"]]


@pytest.fixture
def flow_module(monkeypatch):
    """Import config_flow with real base classes for ConfigFlow and ConfigSubentryFlow."""
    ce = sys.modules["homeassistant.config_entries"]
    monkeypatch.setattr(ce, "ConfigFlow", _FakeConfigFlow)
    monkeypatch.setattr(ce, "ConfigSubentryFlow", _FakeSubentryFlow)
    monkeypatch.setitem(sys.modules, "voluptuous", _FakeVol)
    monkeypatch.setitem(sys.modules, "homeassistant.data_entry_flow", MagicMock())
    sys.modules.pop("custom_components.pseg.config_flow", None)
    mod = importlib.import_module("custom_components.pseg.config_flow")
    yield mod
    sys.modules.pop("custom_components.pseg.config_flow", None)


def test_config_flow_setup_selection_two_active_meters(flow_module, monkeypatch):
    """With 2+ active electric meters, setup prompts multi-select and assigns slot 1 to auto pick."""
    flow = flow_module.PsegConfigFlow()
    entry = FakeEntry()
    flow.hass = _wire_hass(entry)
    flow.async_show_form = MagicMock(side_effect=lambda **kw: {"type": "form", **kw})
    flow.async_create_entry = MagicMock(side_effect=lambda **kw: {"type": "create_entry", **kw})

    meters = [_disc_meter("m1", "11111"), _disc_meter("m2", "22222")]
    # Make Meter #22222 the automatic pick (only one with positive usage)
    chart_payload = {
        "AjaxResults": [],
        "Data": {
            "series": [
                {"visible": False, "data": []},
                {"name": "Meter #11111 (RS)", "data": [{"x": X0, "y": 0.0, "hs": {"start": "10/20/2026"}}]},
                {"name": "Meter #22222 (RS)", "data": [{"x": X0, "y": 5.0, "hs": {"start": "10/20/2026"}}]},
            ]
        },
    }
    parsed_chart = PsegClient("MM_SID=1")._parse_chart_data(chart_payload)

    with (
        patch.object(flow_module.PsegClient, "discover_services", return_value=_electric_service(meters)),
        patch.object(flow_module.PsegClient, "fetch_energy_data", return_value=parsed_chart),
    ):
        res = asyncio.run(
            flow._async_finish_or_select_meters(
                title="PSE&G Energy", data={CONF_COOKIE: "MM_SID=1"}
            )
        )

    assert res["type"] == "form"
    assert res["step_id"] == "select_meters"
    key = next(iter(res["data_schema"].schema))
    assert key.default() == ["m2"]  # automatic pick preselected

    # Empty selection returns error
    empty_res = asyncio.run(flow.async_step_select_meters({CONF_ELECTRIC_METERS: []}))
    assert empty_res["type"] == "form"
    assert empty_res["errors"]["base"] == "no_meter_selected"

    # Selecting both [m1, m2]: auto pick (m2) still gets slot 1!
    created = asyncio.run(flow.async_step_select_meters({CONF_ELECTRIC_METERS: ["m1", "m2"]}))
    assert created["type"] == "create_entry"
    assert created["data"][CONF_ELECTRIC_METER_SLOTS] == {"m2": 1, "m1": 2}
    assert created["data"][CONF_ELECTRIC_METER_NEXT_SLOT] == 3
    assert [(s["unique_id"], s["data"]["slot"]) for s in created["subentries"]] == [
        ("m2", 1),
        ("m1", 2),
    ]

    # Selecting only [m1] (excluding auto pick): first selected (m1) gets slot 1!
    created_m1 = asyncio.run(flow.async_step_select_meters({CONF_ELECTRIC_METERS: ["m1"]}))
    assert created_m1["data"][CONF_ELECTRIC_METER_SLOTS] == {"m1": 1}
    assert created_m1["data"][CONF_ELECTRIC_METER_NEXT_SLOT] == 2


def test_config_flow_setup_selection_falls_back_to_first_active_if_fetch_fails(flow_module):
    """If fetch_energy_data fails during setup selection, the first active meter is preselected."""
    flow = flow_module.PsegConfigFlow()
    flow.hass = _wire_hass(FakeEntry())
    flow.async_show_form = MagicMock(side_effect=lambda **kw: {"type": "form", **kw})

    meters = [_disc_meter("m1", "11111"), _disc_meter("m2", "22222")]
    with (
        patch.object(flow_module.PsegClient, "discover_services", return_value=_electric_service(meters)),
        patch.object(flow_module.PsegClient, "fetch_energy_data", side_effect=RuntimeError("chart error")),
    ):
        res = asyncio.run(
            flow._async_finish_or_select_meters(
                title="PSE&G Energy", data={CONF_COOKIE: "MM_SID=1"}
            )
        )
    assert res["type"] == "form"
    assert res["step_id"] == "select_meters"
    key = next(iter(res["data_schema"].schema))
    assert key.default() == ["m1"]


def test_cookie_reconfigure_preserves_slot_map(flow_module):
    """Re-authenticating/reconfiguring parent cookie keeps electric_meter_slots intact."""
    existing = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=old",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1, "m2": 2},
            CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        }
    )
    flow = flow_module.PsegConfigFlow()
    flow.hass = _wire_hass(existing)
    flow._reauth_entry = existing
    flow.async_update_reload_and_abort = MagicMock(side_effect=lambda entry, data: data)

    with patch.object(flow_module.PsegClient, "test_connection", return_value=True):
        updated = asyncio.run(
            flow._async_validate_and_create_cookie_entry("MM_SID=new", step_id="cookie")
        )
    assert updated[CONF_COOKIE] == "MM_SID=new"
    assert updated[CONF_ELECTRIC_METER_SLOTS] == {"m1": 1, "m2": 2}
    assert updated[CONF_ELECTRIC_METER_NEXT_SLOT] == 3


def test_config_flow_setup_single_meter_or_failed_discovery_creates_immediately(flow_module):
    """With 0/1 active meters or failed discovery, setup creates entry directly without blocking."""
    flow = flow_module.PsegConfigFlow()
    flow.hass = _wire_hass(FakeEntry())
    flow.async_create_entry = MagicMock(side_effect=lambda **kw: {"type": "create_entry", **kw})

    with patch.object(
        flow_module.PsegClient, "discover_services", side_effect=RuntimeError("portal down")
    ):
        res = asyncio.run(
            flow._async_finish_or_select_meters(
                title="PSE&G Energy", data={CONF_COOKIE: "MM_SID=1"}
            )
        )
    assert res["type"] == "create_entry"
    assert CONF_ELECTRIC_METER_SLOTS not in res["data"]
    assert "subentries" not in res

    with patch.object(
        flow_module.PsegClient,
        "discover_services",
        return_value=_electric_service([_disc_meter("m1", "11111"), _disc_meter("old", "99999", active=False)]),
    ):
        res_one = asyncio.run(
            flow._async_finish_or_select_meters(
                title="PSE&G Energy", data={CONF_COOKIE: "MM_SID=1"}
            )
        )
    assert res_one["type"] == "create_entry"
    assert CONF_ELECTRIC_METER_SLOTS not in res_one["data"]


def test_subentry_flow_user_and_reconfigure(flow_module, monkeypatch):
    """Test subentry abort reasons, add (new + slot reuse), and reconfigure (keeps slot)."""
    issues = FakeIssueRegistry()
    monkeypatch.setattr(coordinator_module.ir, "async_delete_issue", issues.delete)

    assert flow_module.PsegConfigFlow.async_get_supported_subentry_types(MagicMock()) == {
        SUBENTRY_TYPE_ELECTRIC_METER: flow_module.ElectricMeterSubentryFlow
    }

    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 11111",
        unique_id="m1",
        data={"internal_id": "m1", "meter_number": "11111", "rate_code": "(RS)", "slot": 1},
    )
    entry = FakeEntry(
        entry_id="entry1",
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"m1": 1, "m2": 2},
            CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        },
        subentries={"sub1": sub1},
        state=ConfigEntryState.NOT_LOADED,
    )
    hass = _wire_hass(entry)

    # 1. Abort when entry not loaded
    sf = flow_module.ElectricMeterSubentryFlow()
    sf.hass = hass
    sf.handler = ("entry1", SUBENTRY_TYPE_ELECTRIC_METER)
    assert asyncio.run(sf.async_step_user()) == {"type": "abort", "reason": "entry_not_loaded"}

    # 2. Abort when not migrated
    entry.state = ConfigEntryState.LOADED
    coord = MagicMock()
    coord.discovered_electric_meters = [
        _disc_meter("m1", "11111"),
        _disc_meter("m2", "22222"),
        _disc_meter("m3", "33333"),
    ]
    # The portal lists meters that the coordinator did not see at the last start.
    current = coord.discovered_electric_meters
    coord.discovered_electric_meters = coord.discovered_electric_meters[:1]

    async def _refresh():
        coord.discovered_electric_meters = current
        return current

    coord.async_refresh_discovery = AsyncMock(side_effect=_refresh)
    coord.portal_busy = False
    hass.data[DOMAIN]["entry1"] = coord
    saved_data = entry.data
    entry.data = MappingProxyType({CONF_COOKIE: "MM_SID=1"})
    assert asyncio.run(sf.async_step_user()) == {"type": "abort", "reason": "not_migrated"}
    entry.data = saved_data

    # 3. User step: re-adding removed meter m2 reuses slot 2
    form = asyncio.run(sf.async_step_user())
    assert form["type"] == "form"
    assert form["step_id"] == "user"
    res_add = asyncio.run(sf.async_step_user({CONF_METER: "m2"}))
    assert res_add["type"] == "create_entry"
    assert res_add["unique_id"] == "m2"
    assert res_add["data"]["slot"] == 2
    assert entry.data[CONF_ELECTRIC_METER_NEXT_SLOT] == 3

    # 4. User step: adding brand new meter m3 gets slot 3 and next_slot becomes 4
    res_add3 = asyncio.run(sf.async_step_user({CONF_METER: "m3"}))
    assert res_add3["data"]["slot"] == 3
    assert entry.data[CONF_ELECTRIC_METER_SLOTS] == {"m1": 1, "m2": 2, "m3": 3}
    assert entry.data[CONF_ELECTRIC_METER_NEXT_SLOT] == 4

    # 5. Reconfigure step: point sub1 (m1, slot 1) to m2 (which held slot 2) -> keeps slot 1,
    #    removes m1 from map, never reuses slot 2 (next_slot stays 4), deletes repair issue!
    issues.create(hass, DOMAIN, electric_meter_replaced_issue_id("entry1", "sub1"))
    sf.context = {"subentry_id": "sub1"}
    reconf_form = asyncio.run(sf.async_step_reconfigure())
    assert reconf_form["type"] == "form"
    assert reconf_form["step_id"] == "reconfigure"
    assert reconf_form["description_placeholders"] == {"current_meter": "Meter 11111"}

    reconf_res = asyncio.run(sf.async_step_reconfigure({CONF_METER: "m2"}))
    assert reconf_res == {"type": "abort", "reason": "reconfigure_successful"}
    assert sub1.unique_id == "m2"
    assert sub1.title == "Meter 22222"
    assert dict(sub1.data)["slot"] == 1
    assert entry.data[CONF_ELECTRIC_METER_SLOTS] == {"m2": 1, "m3": 3}
    assert entry.data[CONF_ELECTRIC_METER_NEXT_SLOT] == 4
    assert (DOMAIN, electric_meter_replaced_issue_id("entry1", "sub1")) not in issues.issues

    # 6. Abort when no active unused meter is left
    current[:] = [_disc_meter("m2", "22222")]
    assert asyncio.run(sf.async_step_user()) == {"type": "abort", "reason": "no_available_meters"}

    # 7. A running backfill does not block the dialog; an unreadable list is no "no meters"
    coord.async_refresh_discovery.reset_mock()
    coord.portal_busy = True
    asyncio.run(sf.async_step_user())
    coord.async_refresh_discovery.assert_not_awaited()
    current.clear()
    assert asyncio.run(sf.async_step_user()) == {"type": "abort", "reason": "cannot_connect"}


# ---------------------------------------------------------------------------
# 10. Diagnostics & translation files
# ---------------------------------------------------------------------------


def test_diagnostics_reports_electric_subentries_without_leaking_ids():
    """Diagnostics exposes count, slots, and match status with zero meter numbers or internal IDs."""
    sub1 = ConfigSubentry(
        subentry_id="sub1",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 98765432",
        unique_id="secret_internal_1",
        data={
            "internal_id": "secret_internal_1",
            "meter_number": "98765432",
            "rate_code": "(RS)",
            "slot": 1,
        },
    )
    sub2 = ConfigSubentry(
        subentry_id="sub2",
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title="Meter 87654321",
        unique_id="secret_internal_2",
        data={
            "internal_id": "secret_internal_2",
            "meter_number": "87654321",
            "rate_code": "(RS)",
            "slot": 2,
        },
    )
    entry = FakeEntry(
        entry_id="entry1",
        data={
            CONF_COOKIE: "MM_SID=secret_cookie",
            CONF_ELECTRIC_METER_SLOTS: {"secret_internal_1": 1, "secret_internal_2": 2},
            CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        },
        subentries={"sub1": sub1, "sub2": sub2},
    )
    hass = _wire_hass(entry)
    coord = PsegDataUpdateCoordinator(hass, PsegClient("MM_SID=secret_cookie"), dict(entry.data), config_entry=entry)
    coord.subentry_match_status = {"sub1": True, "sub2": False}
    coord.data = {
        "meter": "Meter #98765432 (RS)",
        "meter_series_data": {"Meter #98765432 (RS)": {"meter": "Meter #98765432 (RS)"}},
        "meters": {"secret_internal_1": {"meter": "Meter #98765432 (RS)"}},
        "hourly_records": [],
    }
    hass.data[DOMAIN]["entry1"] = coord

    diag = asyncio.run(async_get_config_entry_diagnostics(hass, entry))
    dumped = json.dumps(diag, default=str)

    for secret in ("98765432", "87654321", "secret_internal_1", "secret_internal_2", "secret_cookie"):
        assert secret not in dumped

    assert diag["electric_meters"] == {
        "count": 2,
        "migrated": True,
        "next_slot": 3,
        "subentries": [
            {"slot": 1, "matched": True},
            {"slot": 2, "matched": False},
        ],
    }


def test_strings_and_en_translations_are_valid_and_identical():
    """strings.json and translations/en.json must be valid JSON and identical."""
    base = Path(__file__).resolve().parent.parent / "custom_components" / "pseg"
    strings_text = (base / "strings.json").read_text(encoding="utf-8")
    en_text = (base / "translations" / "en.json").read_text(encoding="utf-8")
    assert strings_text == en_text
    parsed = json.loads(strings_text)
    assert "select_meters" in parsed["config"]["step"]
    assert "electric_meter" in parsed["config_subentries"]
    assert "electric_meter_ambiguous" in parsed["issues"]
    assert "electric_meter_replaced" in parsed["issues"]


def test_meter_devices_link_to_account_and_keep_its_area(monkeypatch):
    """The first meter takes over the account device's area once; later meters do not."""
    devices: dict[tuple[str, str], SimpleNamespace] = {}
    updates: list[tuple[str, dict]] = []

    class _Registry:
        def async_get_or_create(self, *, identifiers, **kwargs):
            assert "via_device" not in kwargs
            key = next(iter(identifiers))
            return devices.setdefault(
                key,
                SimpleNamespace(
                    id=key[1], identifiers=identifiers, area_id=None, via_device_id=None
                ),
            )

        def async_update_device(self, device_id, **changes):
            updates.append((device_id, changes))
            vars(devices[(DOMAIN, device_id)]).update(changes)

    monkeypatch.setattr(sensor_module.dr, "async_get", lambda hass: _Registry())
    monkeypatch.setattr(
        sensor_module.dr,
        "async_entries_for_config_entry",
        lambda registry, entry_id: list(devices.values()),
    )
    devices[(DOMAIN, "e1")] = SimpleNamespace(
        id="e1", identifiers={(DOMAIN, "e1")}, area_id="cellar", via_device_id=None
    )
    subentries = [
        ConfigSubentry(
            subentry_id=f"sub{slot}",
            subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
            title=f"Meter {slot}",
            unique_id=f"m{slot}",
            data={"internal_id": f"m{slot}", "meter_number": str(slot), "slot": slot},
        )
        for slot in (1, 2)
    ]
    entry = FakeEntry(entry_id="e1", data={}, subentries={})

    sensor_module._async_register_meter_devices(MagicMock(), entry, subentries)
    assert updates == [
        ("e1_meter_1", {"via_device_id": "e1", "area_id": "cellar"}),
        ("e1_meter_2", {"via_device_id": "e1"}),
    ]

    # An area the user clears later stays cleared.
    devices[(DOMAIN, "e1_meter_1")].area_id = None
    updates.clear()
    sensor_module._async_register_meter_devices(MagicMock(), entry, subentries)
    assert updates == []
