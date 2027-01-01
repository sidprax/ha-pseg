"""Unit tests for gas meter config subentries (step 3 of issue #45)."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from datetime import UTC, date, datetime, timedelta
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
    CONF_GAS_METER_HISTORY_END,
    CONF_GAS_METER_NEXT_SLOT,
    CONF_GAS_METER_SLOTS,
    CONF_GAS_METERS,
    CONF_GAS_RATE,
    CONF_METER,
    CONF_PORTAL_URL,
    DOMAIN,
    PORTAL_URL_LI,
    PORTAL_URL_NJ,
    SERVICE_TYPE_ELECTRIC,
    SERVICE_TYPE_GAS,
    SUBENTRY_TYPE_ELECTRIC_METER,
    SUBENTRY_TYPE_GAS_METER,
)
from custom_components.pseg.coordinator import (
    PsegDataUpdateCoordinator,
    electric_meter_replaced_issue_id,
    gas_meter_ambiguous_issue_id,
    gas_meter_replaced_issue_id,
)
from custom_components.pseg.diagnostics import async_get_config_entry_diagnostics
from custom_components.pseg.gas import parse_gas_cost_data
from custom_components.pseg.meters import (
    allocate_meter_slot,
    gas_statistic_ids,
    move_meter_slot,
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
)
from custom_components.pseg.sensor import (
    async_setup_entry as async_setup_sensors,
)

NY = ZoneInfo("America/New_York")
X0 = int(datetime(2026, 10, 20, 12, tzinfo=UTC).timestamp() * 1000)


def _disc_gas(
    internal_id: str,
    number: str,
    *,
    active: bool = True,
    rate_code: str | None = "(PGBRSGH - PGBRSGH)",
    start_date: str = "01/01/2025",
    end_date: str | None = None,
) -> dict:
    return {
        "internal_id": internal_id,
        "meter_number": number,
        "active": active,
        "rate_code": rate_code,
        "start_date": start_date,
        "end_date": None if active else (end_date or "09/15/2026"),
    }


def _disc_elec(
    internal_id: str,
    number: str,
    *,
    active: bool = True,
    rate_code: str | None = "(RS)",
    start_date: str = "01/01/2025",
    end_date: str | None = None,
) -> dict:
    return {
        "internal_id": internal_id,
        "meter_number": number,
        "active": active,
        "rate_code": rate_code,
        "start_date": start_date,
        "end_date": None if active else (end_date or "09/15/2026"),
    }


def _services(
    *,
    electric: list[dict] | None = None,
    gas: list[dict] | None = None,
) -> list[dict]:
    result = []
    if electric is not None:
        result.append(
            {
                "type_id": SERVICE_TYPE_ELECTRIC,
                "label": "Electric",
                "selected": True,
                "meters": electric,
            }
        )
    if gas is not None:
        result.append(
            {
                "type_id": SERVICE_TYPE_GAS,
                "label": "Natural Gas",
                "selected": False,
                "meters": gas,
            }
        )
    return result


def _gas_record(
    start: date,
    end: date,
    ccf: float,
    meter: str,
    *,
    cost: float | None = None,
    is_exact_cost: bool = True,
) -> dict:
    rec: dict = {"start": start, "end": end, "ccf": ccf, "meter": meter}
    if cost is not None:
        rec["cost"] = cost
        rec["is_exact_cost"] = is_exact_cost
    return rec


def _electric_payload(meter_num: str = "11111") -> dict:
    return PsegClient("MM_SID=1", user_configured_rate=0.2)._parse_chart_data(
        {
            "AjaxResults": [],
            "Data": {
                "series": [
                    {"visible": False, "data": [[X0, 1.0]]},
                    {
                        "name": f"Meter #{meter_num} (RS)",
                        "data": [{"x": X0, "y": 2.0, "hs": {"start": "10/20/2026"}}],
                    },
                ]
            },
        }
    )


def _portal_response(data=None, *, status: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.url = "https://mysmartenergy.nj.pseg.com/Dashboard/ChartData"
    resp.is_redirect = status == 302
    resp.raise_for_status.return_value = None
    resp.json.return_value = data
    return resp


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
    """In-memory external statistics recorder tracking all reads and writes."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[datetime, dict]] = {}
        self.metadata: dict[str, dict] = {}
        self.writes: list[tuple[str, list[dict]]] = []
        self.reads: list[tuple[str, str]] = []

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def get_last_statistics(self, hass, number, statistic_id, include_start, types):
        self.reads.append(("get_last", statistic_id))
        rows = sorted(
            self.rows.get(statistic_id, {}).values(),
            key=lambda row: row["start"],
            reverse=True,
        )
        return {statistic_id: [dict(row) for row in rows[:number]]}

    def get_metadata(self, hass, *, statistic_ids):
        for sid in statistic_ids:
            self.reads.append(("get_metadata", sid))
        return {
            sid: (1, dict(self.metadata[sid]))
            for sid in statistic_ids
            if sid in self.metadata
        }

    def statistics_during_period(self, hass, start, end, statistic_ids, period, units, types):
        for sid in statistic_ids:
            self.reads.append(("during_period", sid))
        return {
            sid: [
                dict(row)
                for ts, row in sorted(self.rows.get(sid, {}).items())
                if start <= ts and (end is None or ts < end)
            ]
            for sid in sorted(statistic_ids)
        }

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


def _patch_runtime(
    monkeypatch,
    recorder: FakeRecorder,
    issues: FakeIssueRegistry,
    *,
    supports_therms: bool = True,
):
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
    monkeypatch.setattr(
        coordinator_module,
        "get_metadata",
        recorder.get_metadata,
    )
    monkeypatch.setattr(coordinator_module, "StatisticData", lambda **row: row)
    units = {"KILO_WATT_HOUR": "kWh"}
    if supports_therms:
        units["THERM"] = "thm"
    monkeypatch.setattr(coordinator_module, "UnitOfEnergy", SimpleNamespace(**units))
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


def _gas_sub(
    sub_id: str,
    internal_id: str,
    number: str,
    slot: int,
    *,
    rate_code: str | None = "(PGBRSGH - PGBRSGH)",
    title: str | None = None,
) -> ConfigSubentry:
    return ConfigSubentry(
        subentry_id=sub_id,
        subentry_type=SUBENTRY_TYPE_GAS_METER,
        title=title or f"Meter {number}",
        unique_id=internal_id,
        data={
            "internal_id": internal_id,
            "meter_number": number,
            "rate_code": rate_code,
            "slot": slot,
        },
    )


def _elec_sub(
    sub_id: str,
    internal_id: str,
    number: str,
    slot: int,
    *,
    rate_code: str | None = "(RS)",
) -> ConfigSubentry:
    return ConfigSubentry(
        subentry_id=sub_id,
        subentry_type=SUBENTRY_TYPE_ELECTRIC_METER,
        title=f"Meter {number}",
        unique_id=internal_id,
        data={
            "internal_id": internal_id,
            "meter_number": number,
            "rate_code": rate_code,
            "slot": slot,
        },
    )


# ---------------------------------------------------------------------------
# 1. IDs, slot independence, and strict slot isolation
# ---------------------------------------------------------------------------


def test_gas_slot_1_ids_byte_identical_and_slot_n_suffixes():
    """Slot 1 keeps legacy gas statistic/sensor IDs; slot 2+ gets _n / ' n'."""
    ids1 = gas_statistic_ids(1)
    assert ids1.consumption_id == "pseg:gas_consumption"
    assert ids1.energy_id == "pseg:gas_energy"
    assert ids1.cost_id == "pseg:gas_cost"
    assert ids1.consumption_name == "PSE&G Gas Consumption"
    assert ids1.energy_name == "PSE&G Gas Energy"
    assert ids1.cost_name == "PSE&G Gas Cost"

    ids2 = gas_statistic_ids(2)
    assert ids2.consumption_id == "pseg:gas_consumption_2"
    assert ids2.energy_id == "pseg:gas_energy_2"
    assert ids2.cost_id == "pseg:gas_cost_2"
    assert ids2.consumption_name == "PSE&G Gas Consumption 2"
    assert ids2.energy_name == "PSE&G Gas Energy 2"
    assert ids2.cost_name == "PSE&G Gas Cost 2"

    entry = FakeEntry(entry_id="abc123")
    coord = MagicMock()
    for cls, key, legacy_name, sub_name in (
        (PsegGasConsumptionSensor, "gas_consumption", "Gas Consumption", "Consumption"),
        (PsegGasEnergySensor, "gas_energy", "Gas Energy", "Energy"),
        (PsegGasCostSensor, "gas_cost", "Gas Cost", "Cost"),
    ):
        legacy = cls(coord, entry)
        slot1 = cls(coord, entry, internal_id="g1", meter_number="33333", slot=1)
        slot2 = cls(coord, entry, internal_id="g2", meter_number="44444", slot=2)
        assert legacy._attr_name == legacy_name
        assert slot1._attr_name == sub_name
        assert slot2._attr_name == sub_name
        assert slot1.unique_id == legacy.unique_id == f"abc123_{key}"
        assert slot1.entity_id == legacy.entity_id == f"sensor.pseg_{key}"
        assert slot1._attr_device_info.values["identifiers"] == {(DOMAIN, "abc123_gas_meter_1")}
        assert slot1._attr_device_info.values["name"] == "MyMeter Gas"
        assert slot1._attr_device_info.values["serial_number"] == "33333"
        assert slot2.unique_id == f"abc123_{key}_2"
        assert slot2.entity_id == f"sensor.pseg_{key}_2"
        assert slot2._attr_device_info.values["identifiers"] == {(DOMAIN, "abc123_gas_meter_2")}
        assert slot2._attr_device_info.values["name"] == "MyMeter Gas 2"
        assert slot2._attr_device_info.values["serial_number"] == "44444"


def test_gas_slot_allocation_and_move_independent_of_electric():
    """gas_meter_slots/next_slot evolve independently of electric slots and never reuse freed slots."""
    data = {
        CONF_ELECTRIC_METER_SLOTS: {"e1": 1, "e2": 2},
        CONF_ELECTRIC_METER_NEXT_SLOT: 3,
        CONF_GAS_METER_SLOTS: {"g1": 1, "g2": 2},
        CONF_GAS_METER_NEXT_SLOT: 3,
    }
    slot, slots, next_slot = allocate_meter_slot(
        data,
        "g1",
        slots_key=CONF_GAS_METER_SLOTS,
        next_slot_key=CONF_GAS_METER_NEXT_SLOT,
    )
    assert slot == 1
    assert slots == {"g1": 1, "g2": 2}
    assert next_slot == 3

    slot3, slots3, next3 = allocate_meter_slot(
        data,
        "g3",
        slots_key=CONF_GAS_METER_SLOTS,
        next_slot_key=CONF_GAS_METER_NEXT_SLOT,
    )
    assert slot3 == 3
    assert slots3 == {"g1": 1, "g2": 2, "g3": 3}
    assert next3 == 4

    moved_slots, moved_next = move_meter_slot(
        {CONF_GAS_METER_SLOTS: slots3, CONF_GAS_METER_NEXT_SLOT: next3},
        "g1",
        "g2",
        1,
        slots_key=CONF_GAS_METER_SLOTS,
        next_slot_key=CONF_GAS_METER_NEXT_SLOT,
    )
    assert moved_slots == {"g2": 1, "g3": 3}
    assert moved_next == 4
    # Re-adding g1 gets 4, never 1 or 2
    readded_slot, _, _ = allocate_meter_slot(
        {CONF_GAS_METER_SLOTS: moved_slots, CONF_GAS_METER_NEXT_SLOT: moved_next},
        "g1",
        slots_key=CONF_GAS_METER_SLOTS,
        next_slot_key=CONF_GAS_METER_NEXT_SLOT,
    )
    assert readded_slot == 4


def test_slot_2_never_reads_or_writes_slot_1_gas_statistics(monkeypatch):
    """Recording slot 2 (including energy seeding and cost lookup) never touches slot 1 IDs."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    # Seed slot 1 with decoy rows AND slot 2 consumption with an older period for energy seeding
    old_ts = datetime(2026, 8, 15, 4, tzinfo=UTC)
    recorder.rows["pseg:gas_consumption"] = {
        old_ts: {"start": old_ts, "state": 999.0, "sum": 999.0}
    }
    recorder.rows["pseg:gas_energy"] = {
        old_ts: {"start": old_ts, "state": 999.0, "sum": 999.0}
    }
    recorder.rows["pseg:gas_cost"] = {
        old_ts: {"start": old_ts, "state": 888.0, "sum": 888.0}
    }
    recorder.rows["pseg:gas_consumption_2"] = {
        old_ts: {"start": old_ts, "state": 7.0, "sum": 7.0}
    }

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g2": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
        },
        options={CONF_GAS_RATE: 1.5},
        subentries={"sub2": _gas_sub("sub2", "g2", "44444", 2)},
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    records = [_gas_record(date(2026, 9, 1), date(2026, 9, 30), 10.0, "44444 (PGBRSGH)")]
    asyncio.run(coord._async_record_gas_meter(2, records))

    slot1_ids = {"pseg:gas_consumption", "pseg:gas_energy", "pseg:gas_cost"}
    for _, sid in recorder.reads:
        assert sid not in slot1_ids, f"Slot 2 code touched slot 1 statistic {sid}"
    for sid, _ in recorder.writes:
        assert sid not in slot1_ids, f"Slot 2 code wrote slot 1 statistic {sid}"

    # Energy seeded from pseg:gas_consumption_2 (7.0 + 10.0 = 17.0), NOT from slot 1 (999.0)
    energy_rows = sorted(recorder.rows["pseg:gas_energy_2"].values(), key=lambda r: r["start"])
    assert [r["state"] for r in energy_rows] == [7.0, 10.0]
    assert [r["sum"] for r in energy_rows] == [7.0, 17.0]
    assert recorder.metadata["pseg:gas_energy_2"]["name"] == "PSE&G Gas Energy 2"
    assert recorder.metadata["pseg:gas_consumption_2"]["name"] == "PSE&G Gas Consumption 2"
    assert recorder.metadata["pseg:gas_cost_2"]["name"] == "PSE&G Gas Cost 2"
    # Cost uses slot 2 only (10 * 1.5 = 15.0, NOT 888 + 15)
    cost_rows = sorted(recorder.rows["pseg:gas_cost_2"].values(), key=lambda r: r["start"])
    assert [(r["state"], r["sum"]) for r in cost_rows] == [(15.0, 15.0)]


# ---------------------------------------------------------------------------
# 2. Two gas meters: client fetch, Dollar strictness, isolation, sensors
# ---------------------------------------------------------------------------


def test_two_gas_meters_never_mix_usage_energy_cost_or_stored_sums(monkeypatch):
    """One portal gas fetch + one Dollar fetch imports two gas meters cleanly into slots 1 and 2."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    chart_html = {
        "AjaxResults": [
            {
                "Action": "Replace",
                "Value": (
                    '<select name="UsageType">'
                    '<option value="1">Consumption (CCF)</option>'
                    '<option value="3">Dollar ($)</option>'
                    "</select>"
                ),
            }
        ]
    }
    ccf_json = {
        "Data": {
            "series": [
                {
                    "name": "33333 (PGBRSGH)",
                    "tooltip": {"valueSuffix": " CCF"},
                    "data": [
                        {"y": 10.0, "hs": {"start": "08/01/2026", "end": "08/31/2026"}},
                        {"y": 20.0, "hs": {"start": "09/01/2026", "end": "09/30/2026"}},
                    ],
                },
                {
                    "name": "44444 (PGBRSGH)",
                    "tooltip": {"valueSuffix": " CCF"},
                    "data": [
                        {"y": 5.0, "hs": {"start": "08/01/2026", "end": "08/31/2026"}},
                        {"y": 8.0, "hs": {"start": "09/01/2026", "end": "09/30/2026"}},
                    ],
                },
            ]
        }
    }
    dollar_json = {
        "Data": {
            "series": [
                {
                    "name": "33333 (PGBRSGH)",
                    "tooltip": {"valuePrefix": "$"},
                    "data": [
                        {"y": 15.0, "hs": {"start": "08/01/2026", "end": "08/31/2026"}},
                        {"y": 30.0, "hs": {"start": "09/01/2026", "end": "09/30/2026"}},
                    ],
                },
                {
                    "name": "44444 (PGBRSGH)",
                    "tooltip": {"valuePrefix": "$"},
                    "data": [
                        {"y": 9.0, "hs": {"start": "08/01/2026", "end": "08/31/2026"}},
                        {"y": 14.0, "hs": {"start": "09/01/2026", "end": "09/30/2026"}},
                    ],
                },
            ]
        }
    }

    client = PsegClient("MM_SID=1")
    with (
        patch.object(client, "_get_verification_token", return_value="tok"),
        patch.object(
            client.session,
            "get",
            side_effect=[
                _portal_response(),
                _portal_response(ccf_json),
                _portal_response(dollar_json),
                _portal_response(),
            ],
        ) as get_mock,
        patch.object(
            client.session,
            "post",
            side_effect=[_portal_response(chart_html), _portal_response(), _portal_response()],
        ) as post_mock,
    ):
        fetched = client.fetch_gas_data(13, per_meter=True)

    # Exactly one gas CCF fetch, one Dollar fetch, UsageType restored, electric restored
    assert [c.kwargs["data"]["UsageType"] for c in post_mock.call_args_list] == ["1", "3", "1"]
    assert get_mock.call_args_list[0].kwargs["params"] == {"ServiceType": SERVICE_TYPE_GAS}
    assert get_mock.call_args_list[-1].kwargs["params"] == {"ServiceType": SERVICE_TYPE_ELECTRIC}

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"e1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
            CONF_GAS_METER_SLOTS: {"g1": 1, "g2": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
        },
        subentries={
            "esub1": _elec_sub("esub1", "e1", "11111", 1),
            "gsub1": _gas_sub("gsub1", "g1", "33333", 1),
            "gsub2": _gas_sub("gsub2", "g2", "44444", 2),
        },
    )
    hass = _wire_hass(entry)
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[_disc_gas("g1", "33333"), _disc_gas("g2", "44444")],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    client.fetch_gas_data = MagicMock(return_value=fetched)

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    data = asyncio.run(coord._async_update_data())

    assert client.fetch_gas_data.call_count == 1
    assert [r["sum"] for r in sorted(recorder.rows["pseg:gas_consumption"].values(), key=lambda r: r["start"])] == [10.0, 30.0]
    assert [r["sum"] for r in sorted(recorder.rows["pseg:gas_energy"].values(), key=lambda r: r["start"])] == [10.0, 30.0]
    assert [r["sum"] for r in sorted(recorder.rows["pseg:gas_cost"].values(), key=lambda r: r["start"])] == [15.0, 45.0]

    assert [r["sum"] for r in sorted(recorder.rows["pseg:gas_consumption_2"].values(), key=lambda r: r["start"])] == [5.0, 13.0]
    assert [r["sum"] for r in sorted(recorder.rows["pseg:gas_energy_2"].values(), key=lambda r: r["start"])] == [5.0, 13.0]
    assert [r["sum"] for r in sorted(recorder.rows["pseg:gas_cost_2"].values(), key=lambda r: r["start"])] == [9.0, 23.0]

    # Sensor values match their own meters and never cross-read
    coord.data = data
    s1_ccf = PsegGasConsumptionSensor(coord, entry, internal_id="g1", meter_number="33333", slot=1)
    s2_ccf = PsegGasConsumptionSensor(coord, entry, internal_id="g2", meter_number="44444", slot=2)
    s1_energy = PsegGasEnergySensor(coord, entry, internal_id="g1", meter_number="33333", slot=1)
    s2_energy = PsegGasEnergySensor(coord, entry, internal_id="g2", meter_number="44444", slot=2)
    s1_cost = PsegGasCostSensor(coord, entry, internal_id="g1", meter_number="33333", slot=1)
    s2_cost = PsegGasCostSensor(coord, entry, internal_id="g2", meter_number="44444", slot=2)
    assert s1_ccf.native_value == 20.0
    assert s2_ccf.native_value == 8.0
    assert s1_energy.native_value == 20.0
    assert s2_energy.native_value == 8.0
    assert s1_cost.native_value == 30.0
    assert s2_cost.native_value == 14.0

    # If meter 2 disappears from gas_meters, its sensors return None (never fall back to meter 1 or legacy gas)
    coord.data["gas"] = data["gas_meters"]["g1"]
    coord.data["gas_meters"].pop("g2")
    assert s2_ccf.native_value is None
    assert s2_energy.native_value is None
    assert s2_cost.native_value is None


def test_missing_dollar_series_for_one_meter_never_books_other_meters_dollars(monkeypatch):
    """Subentry path only accepts Dollar series matching that same meter; cost sensor added per meter."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    chart_html = {
        "AjaxResults": [
            {
                "Action": "Replace",
                "Value": (
                    '<select name="UsageType">'
                    '<option value="1">CCF</option>'
                    '<option value="3">Dollar ($)</option>'
                    "</select>"
                ),
            }
        ]
    }
    ccf_json = {
        "Data": {
            "series": [
                {
                    "name": "33333 (PGBRSGH)",
                    "tooltip": {"valueSuffix": " CCF"},
                    "data": [{"y": 20.0, "hs": {"start": "09/01/2026", "end": "09/30/2026"}}],
                },
                {
                    "name": "44444 (PGBRSGH)",
                    "tooltip": {"valueSuffix": " CCF"},
                    "data": [{"y": 8.0, "hs": {"start": "09/01/2026", "end": "09/30/2026"}}],
                },
            ]
        }
    }
    # Dollar chart ONLY has meter 33333, NOT meter 44444
    dollar_json = {
        "Data": {
            "series": [
                {
                    "name": "33333 (PGBRSGH)",
                    "tooltip": {"valuePrefix": "$"},
                    "data": [{"y": 30.0, "hs": {"start": "09/01/2026", "end": "09/30/2026"}}],
                }
            ]
        }
    }

    # Direct check on parse_gas_cost_data: strict returns {}, legacy keeps fallback
    assert parse_gas_cost_data(dollar_json, meter="44444 (PGBRSGH)", allow_fallback=False) == {}
    assert parse_gas_cost_data(dollar_json, meter="44444 (PGBRSGH)", allow_fallback=True) == {
        (date(2026, 9, 1), date(2026, 9, 30)): 30.0
    }

    client = PsegClient("MM_SID=1")
    with (
        patch.object(client, "_get_verification_token", return_value="tok"),
        patch.object(
            client.session,
            "get",
            side_effect=[
                _portal_response(),
                _portal_response(ccf_json),
                _portal_response(dollar_json),
                _portal_response(),
            ],
        ),
        patch.object(
            client.session,
            "post",
            side_effect=[_portal_response(chart_html), _portal_response(), _portal_response()],
        ),
    ):
        fetched = client.fetch_gas_data(13, per_meter=True)

    assert "cost" in fetched["meter_series_data"]["33333 (PGBRSGH)"][0]
    assert "cost" not in fetched["meter_series_data"]["44444 (PGBRSGH)"][0]

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1, "g2": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
        },
        subentries={
            "gsub1": _gas_sub("gsub1", "g1", "33333", 1),
            "gsub2": _gas_sub("gsub2", "g2", "44444", 2),
        },
    )
    hass = _wire_hass(entry)
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[_disc_gas("g1", "33333"), _disc_gas("g2", "44444")],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    client.fetch_gas_data = MagicMock(return_value=fetched)

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.data = asyncio.run(coord._async_update_data())

    # Meter 1 gets pseg:gas_cost, meter 2 does NOT get pseg:gas_cost_2
    assert "pseg:gas_cost" in recorder.rows
    assert "pseg:gas_cost_2" not in recorder.rows

    # Sensor setup adds PsegGasCostSensor ONLY to gsub1, not gsub2; late cost adds to gsub2
    listener = None
    coord.async_add_listener = MagicMock(side_effect=lambda cb: (cb, None)[1] or (lambda: None))

    def _capture_listener(cb):
        nonlocal listener
        listener = cb
        return lambda: None

    coord.async_add_listener = MagicMock(side_effect=_capture_listener)
    hass.data[DOMAIN][entry.entry_id] = coord
    added: list[tuple[list, str | None]] = []

    monkeypatch.setattr(sensor_module, "_async_register_meter_devices", MagicMock())
    asyncio.run(
        async_setup_sensors(
            hass,
            entry,
            lambda ents, *, config_subentry_id=None: added.append((list(ents), config_subentry_id)),
        )
    )

    sub1_types = [type(e) for ents, sid in added if sid == "gsub1" for e in ents]
    sub2_types = [type(e) for ents, sid in added if sid == "gsub2" for e in ents]
    assert sub1_types == [PsegGasConsumptionSensor, PsegGasEnergySensor, PsegGasCostSensor]
    assert sub2_types == [PsegGasConsumptionSensor, PsegGasEnergySensor]

    # When meter 2 later gets cost data, listener adds PsegGasCostSensor to gsub2 once
    coord._gas_meters_data["g2"] = [
        _gas_record(date(2026, 9, 1), date(2026, 9, 30), 8.0, "44444 (PGBRSGH)", cost=12.0)
    ]
    listener()
    listener()
    late_sub2 = [e for ents, sid in added if sid == "gsub2" for e in ents if isinstance(e, PsegGasCostSensor)]
    assert len(late_sub2) == 1
    assert late_sub2[0].unique_id == "entry1_gas_cost_2"
    assert late_sub2[0].entity_id == "sensor.pseg_gas_cost_2"


def test_gas_energy_only_on_therm_portals_for_subentries(monkeypatch):
    """Non-therm portals never create PsegGasEnergySensor or pseg:gas_energy for gas subentries."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_PORTAL_URL: "https://mysmartenergy.other.example.com",
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={"gsub1": _gas_sub("gsub1", "g1", "33333", 1)},
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1", portal_url="https://mysmartenergy.other.example.com")
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.async_add_listener = MagicMock(return_value=lambda: None)
    hass.data[DOMAIN][entry.entry_id] = coord

    asyncio.run(
        coord._async_record_gas_meter(
            1, [_gas_record(date(2026, 9, 1), date(2026, 9, 30), 10.0, "33333 (PGBRSGH)")]
        )
    )
    assert "pseg:gas_consumption" in recorder.rows
    assert "pseg:gas_energy" not in recorder.rows

    monkeypatch.setattr(sensor_module, "_async_register_meter_devices", MagicMock())
    added: list[tuple[list, str | None]] = []
    asyncio.run(
        async_setup_sensors(
            hass,
            entry,
            lambda ents, *, config_subentry_id=None: added.append((list(ents), config_subentry_id)),
        )
    )
    sub1_types = [type(e) for ents, sid in added if sid == "gsub1" for e in ents]
    assert sub1_types == [PsegGasConsumptionSensor]


# ---------------------------------------------------------------------------
# 3. Devices & area preservation
# ---------------------------------------------------------------------------


def test_gas_meter_devices_link_to_account_keep_area_and_do_not_collide_with_electric(monkeypatch):
    """Gas devices use MyMeter Gas / MyMeter Gas 2, keep account area for slot 1, no collision."""
    devices: dict[tuple[str, str], SimpleNamespace] = {}
    updates: list[tuple[str, dict]] = []

    class _Registry:
        def async_get_or_create(self, *, identifiers, **kwargs):
            assert "via_device" not in kwargs
            key = next(iter(identifiers))
            return devices.setdefault(
                key,
                SimpleNamespace(
                    id=key[1],
                    identifiers=identifiers,
                    area_id=None,
                    via_device_id=None,
                    name=kwargs.get("name"),
                ),
            )

        def async_update_device(self, device_id, **changes):
            updates.append((device_id, changes))
            vars(devices[(DOMAIN, device_id)]).update(changes)

    monkeypatch.setattr(
        sensor_module.dr, "async_get", lambda hass: _Registry(), raising=False
    )
    monkeypatch.setattr(
        sensor_module.dr,
        "async_entries_for_config_entry",
        lambda registry, entry_id: list(devices.values()),
        raising=False,
    )
    devices[(DOMAIN, "e1")] = SimpleNamespace(
        id="e1", identifiers={(DOMAIN, "e1")}, area_id="basement", via_device_id=None, name="PSE&G"
    )
    entry = FakeEntry(entry_id="e1")
    elec_subs = [_elec_sub("esub1", "m1", "11111", 1)]
    gas_subs = [_gas_sub("gsub1", "g1", "33333", 1), _gas_sub("gsub2", "g2", "44444", 2)]

    sensor_module._async_register_meter_devices(MagicMock(), entry, elec_subs, gas=False)
    sensor_module._async_register_meter_devices(MagicMock(), entry, gas_subs, gas=True)

    assert updates == [
        ("e1_meter_1", {"via_device_id": "e1", "area_id": "basement"}),
        ("e1_gas_meter_1", {"via_device_id": "e1", "area_id": "basement"}),
        ("e1_gas_meter_2", {"via_device_id": "e1"}),
    ]
    assert devices[(DOMAIN, "e1_gas_meter_1")].name == "MyMeter Gas"
    assert devices[(DOMAIN, "e1_gas_meter_2")].name == "MyMeter Gas 2"
    assert devices[(DOMAIN, "e1_meter_1")].identifiers != devices[(DOMAIN, "e1_gas_meter_1")].identifiers

    # Area cleared by user later stays cleared
    devices[(DOMAIN, "e1_gas_meter_1")].area_id = None
    updates.clear()
    sensor_module._async_register_meter_devices(MagicMock(), entry, gas_subs, gas=True)
    assert updates == []


# ---------------------------------------------------------------------------
# 4. Migration: independent of electric, ambiguous -> later unique, gasless/LI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("electric_migrated", [True, False])
def test_gas_migration_independent_of_electric_migration(monkeypatch, electric_migrated):
    """Gas migrates to slot 1 independently whether electric is migrated or unmigrated."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry_data: dict = {CONF_COOKIE: "MM_SID=1"}
    subs: dict[str, ConfigSubentry] = {}
    if electric_migrated:
        entry_data[CONF_ELECTRIC_METER_SLOTS] = {"e1": 1}
        entry_data[CONF_ELECTRIC_METER_NEXT_SLOT] = 2
        subs["esub1"] = _elec_sub("esub1", "e1", "11111", 1)

    entry = FakeEntry(data=entry_data, subentries=subs)
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1")
    # If electric is not migrated, make electric ambiguous so electric stays unmigrated
    elec_disc = (
        [_disc_elec("e1", "11111")]
        if electric_migrated
        else [_disc_elec("e1", "11111", rate_code=None), _disc_elec("e2", "11111", rate_code=None)]
    )
    client.discover_services = MagicMock(
        return_value=_services(electric=elec_disc, gas=[_disc_gas("g1", "33333")])
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    rec = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 15.0, "33333 (PGBRSGH)", cost=22.5)
    client.fetch_gas_data = MagicMock(
        return_value={"records": [rec], "meter_series_data": {"33333 (PGBRSGH)": [rec]}}
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    data = asyncio.run(coord._async_update_data())

    assert entry.data[CONF_GAS_METER_SLOTS] == {"g1": 1}
    assert entry.data[CONF_GAS_METER_NEXT_SLOT] == 2
    assert coord.is_migrated is electric_migrated
    assert len(coord.gas_subentries) == 1
    assert coord.gas_subentries[0].data["slot"] == 1
    assert coord.gas_subentries[0].unique_id == "g1"
    assert data["gas_meters"] == {"g1": [rec]}
    assert "pseg:gas_consumption" in recorder.rows
    assert "pseg:gas_energy" in recorder.rows
    assert "pseg:gas_cost" in recorder.rows


def test_gas_migration_ambiguous_then_later_unique(monkeypatch):
    """Ambiguous gas keeps legacy path, then migrates on next gas fetch once unique."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    dispatcher = FakeDispatcher()
    entry = FakeEntry(data={CONF_COOKIE: "MM_SID=1"})
    hass = _wire_hass(entry, dispatcher=dispatcher)
    client = PsegClient("MM_SID=1")
    # Two gas meters share number with missing rates -> ambiguous
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[_disc_gas("g1", "33333", rate_code=None), _disc_gas("g2", "33333", rate_code=None)],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    rec1 = _gas_record(date(2026, 8, 1), date(2026, 8, 31), 10.0, "33333 (PGBRSGH)")
    rec2 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 12.0, "33333 (PGBRSGH)")
    client.fetch_gas_data = MagicMock(
        side_effect=[
            {"records": [rec1], "meter_series_data": {"33333 (PGBRSGH)": [rec1]}},
            {"records": [rec1, rec2], "meter_series_data": {"33333 (PGBRSGH)": [rec1, rec2]}},
        ]
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    first = asyncio.run(coord._async_update_data())

    # Electric migrated, gas stayed unmigrated and imported via legacy path
    assert coord.is_migrated is True
    assert coord.is_gas_migrated is False
    assert first["gas"] == [rec1]
    assert len(recorder.rows["pseg:gas_consumption"]) == 1

    # Next day: discovery distinguishes rates -> gas migrates on the next gas fetch
    coord._last_discovery_attempt -= timedelta(hours=25)
    coord._last_gas_attempt -= timedelta(hours=25)
    client.discover_services.return_value = _services(
        electric=[_disc_elec("e1", "11111")],
        gas=[
            _disc_gas("g1", "33333", rate_code="(PGBRSGH)"),
            _disc_gas("g2", "33333", rate_code="(OTHER)"),
        ],
    )
    second = asyncio.run(coord._async_update_data())

    assert coord.is_gas_migrated is True
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g1": 1}
    assert len(coord.gas_subentries) == 1
    assert second["gas_meters"] == {"g1": [rec1, rec2]}
    assert len(recorder.rows["pseg:gas_consumption"]) == 2


def test_gasless_and_long_island_accounts_unchanged(monkeypatch):
    """Accounts without gas and Long Island accounts get no gas subentries or gas fetches."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    for portal_url in (PORTAL_URL_NJ, PORTAL_URL_LI):
        entry = FakeEntry(data={CONF_COOKIE: "MM_SID=1", CONF_PORTAL_URL: portal_url})
        hass = _wire_hass(entry)
        client = PsegClient("MM_SID=1", portal_url=portal_url)
        client.discover_services = MagicMock(
            return_value=_services(electric=[_disc_elec("e1", "11111")])
        )
        client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
        client.fetch_gas_data = MagicMock()

        coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
        data = asyncio.run(coord._async_update_data())

        assert CONF_GAS_METER_SLOTS not in entry.data
        assert coord.gas_subentries == []
        assert "gas" not in data
        assert "gas_meters" not in data
        client.fetch_gas_data.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Matching: no electric filter, ambiguous repair issue, discovery failure
# ---------------------------------------------------------------------------


def test_gas_ambiguous_match_imports_nothing_and_raises_then_clears_repair(monkeypatch):
    """Ambiguous gas meter imports nothing and creates repair; unique sibling still imports."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1, "g2": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
        },
        subentries={
            "gsub1": _gas_sub("gsub1", "g1", "33333", 1, rate_code="(PGBRSGH)"),
            "gsub2": _gas_sub("gsub2", "g2", "44444", 2, rate_code="(PGBRSGH)"),
        },
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1")
    # Another discovered gas meter shares 33333 with same rate -> g1 is ambiguous, g2 is unique
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[
                _disc_gas("g1", "33333", rate_code="(PGBRSGH)"),
                _disc_gas("g1_dup", "33333", rate_code="(PGBRSGH)"),
                _disc_gas("g2", "44444", rate_code="(PGBRSGH)"),
            ],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    r1 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 20.0, "33333 (PGBRSGH)")
    r2 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 8.0, "44444 (PGBRSGH)")
    client.fetch_gas_data = MagicMock(
        return_value={
            "records": [r1],
            "meter_series_data": {"33333 (PGBRSGH)": [r1], "44444 (PGBRSGH)": [r2]},
        }
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    assert "pseg:gas_consumption" not in recorder.rows
    assert "pseg:gas_consumption_2" in recorder.rows
    assert coord.gas_subentry_match_status == {"gsub1": False, "gsub2": True}
    ambig_id = gas_meter_ambiguous_issue_id("entry1", "gsub1")
    assert (DOMAIN, ambig_id) in issues.issues
    assert issues.issues[(DOMAIN, ambig_id)]["translation_key"] == "gas_meter_ambiguous"

    # Once duplicate meter's rate differs, g1 matches uniquely and issue is cleared
    coord._last_discovery_attempt -= timedelta(hours=25)
    coord._last_gas_attempt -= timedelta(hours=25)
    client.discover_services.return_value = _services(
        electric=[_disc_elec("e1", "11111")],
        gas=[
            _disc_gas("g1", "33333", rate_code="(PGBRSGH)"),
            _disc_gas("g1_dup", "33333", rate_code="(OTHER)"),
            _disc_gas("g2", "44444", rate_code="(PGBRSGH)"),
        ],
    )
    asyncio.run(coord._async_update_data())

    assert "pseg:gas_consumption" in recorder.rows
    assert coord.gas_subentry_match_status == {"gsub1": True, "gsub2": True}
    assert (DOMAIN, ambig_id) not in issues.issues


def test_unload_clears_gas_repair_issues(monkeypatch):
    """Unloading the entry deletes the repair issues of its gas meters."""
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, FakeRecorder(), issues)
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={"gsub1": _gas_sub("gsub1", "g1", "33333", 1)},
    )
    hass = _wire_hass(entry)
    coord = PsegDataUpdateCoordinator(
        hass, PsegClient("MM_SID=1"), dict(entry.data), config_entry=entry
    )
    hass.data[DOMAIN] = {entry.entry_id: coord}
    issues.create(hass, DOMAIN, gas_meter_ambiguous_issue_id("entry1", "gsub1"))
    issues.create(hass, DOMAIN, gas_meter_replaced_issue_id("entry1", "gsub1"))

    assert asyncio.run(pseg_init.async_unload_entry(hass, entry))
    assert issues.issues == {}


def test_gas_discovery_failure_uses_all_known_false_and_never_marks_replaced(monkeypatch):
    """If discovery fails on a migrated gas entry, all_known=False matches by rate and raises no issue."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1, "g2": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
        },
        subentries={
            "gsub1": _gas_sub("gsub1", "g1", "33333", 1, rate_code="(PGBRSGH)"),
            # Missing rate_code cannot match with all_known=False (another meter could share number)
            "gsub2": _gas_sub("gsub2", "g2", "44444", 2, rate_code=None),
        },
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1")
    client.discover_services = MagicMock(side_effect=PsegConnectionError("discovery offline"))
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    r1 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 20.0, "33333 (PGBRSGH)")
    r2 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 8.0, "44444 (PGBRSGH)")
    client.fetch_gas_data = MagicMock(
        return_value={
            "records": [r1],
            "meter_series_data": {"33333 (PGBRSGH)": [r1], "44444 (PGBRSGH)": [r2]},
        }
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    assert "pseg:gas_consumption" in recorder.rows
    assert "pseg:gas_consumption_2" not in recorder.rows
    assert coord.gas_subentry_match_status == {"gsub1": True, "gsub2": False}
    # No replaced or ambiguous repair issues when discovery failed
    assert issues.issues == {}


# ---------------------------------------------------------------------------
# 6. Throttle, auth retry, add/reconfigure without waiting 24h
# ---------------------------------------------------------------------------


def test_gas_throttle_auth_retry_and_immediate_fetch_on_add_and_reconfigure(monkeypatch):
    """Keeps 24h throttle and auth retry, and fetches immediately when a gas subentry is added/reconfigured."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={"gsub1": _gas_sub("gsub1", "g1", "33333", 1)},
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1")
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[_disc_gas("g1", "33333"), _disc_gas("g2", "44444"), _disc_gas("g3", "55555")],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    r1 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 20.0, "33333 (PGBRSGH)")
    r2 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 9.0, "44444 (PGBRSGH)")
    r3 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 14.0, "55555 (PGBRSGH)")
    payload_all = {
        "records": [r1],
        "meter_series_data": {
            "33333 (PGBRSGH)": [r1],
            "44444 (PGBRSGH)": [r2],
            "55555 (PGBRSGH)": [r3],
        },
    }
    client.fetch_gas_data = MagicMock(
        side_effect=[
            payload_all,
            payload_all,  # after add g2 without waiting 24h
            payload_all,  # after reconfigure gsub2 -> g3 without waiting 24h
            PsegAuthError("gas auth expired"),  # after 24h -> retries next poll
            payload_all,
        ]
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)

    # Poll 1: fetches gas
    d1 = asyncio.run(coord._async_update_data())
    assert client.fetch_gas_data.call_count == 1
    assert d1["gas_meters"] == {"g1": [r1]}

    # Poll 2 (within 24h): throttled, returns cached gas_meters
    d2 = asyncio.run(coord._async_update_data())
    assert client.fetch_gas_data.call_count == 1
    assert d2["gas_meters"] == {"g1": [r1]}

    # Add gas meter 2 without waiting 24h -> fetches immediately!
    entry.subentries["gsub2"] = _gas_sub("gsub2", "g2", "44444", 2)
    d3 = asyncio.run(coord._async_update_data())
    assert client.fetch_gas_data.call_count == 2
    assert d3["gas_meters"] == {"g1": [r1], "g2": [r2]}
    assert "pseg:gas_consumption_2" in recorder.rows

    # Reconfigure gsub2 -> g3 without waiting 24h -> fetches immediately!
    entry.subentries["gsub2"] = _gas_sub("gsub2", "g3", "55555", 2)
    d4 = asyncio.run(coord._async_update_data())
    assert client.fetch_gas_data.call_count == 3
    assert d4["gas_meters"]["g3"] == [r3]

    # After 24h, PsegAuthError keeps cached data and retries on next poll
    coord._last_gas_attempt -= timedelta(hours=25)
    d5 = asyncio.run(coord._async_update_data())
    assert client.fetch_gas_data.call_count == 4
    assert d5["gas_meters"]["g3"] == [r3]
    assert not coord.auth_required

    d6 = asyncio.run(coord._async_update_data())
    assert client.fetch_gas_data.call_count == 5
    assert d6["gas_meters"]["g3"] == [r3]


# ---------------------------------------------------------------------------
# 7. Replacement inside 13-month chart, side-by-side, and electric independence
# ---------------------------------------------------------------------------


def test_gas_replacement_automatic_inside_13_month_chart_no_double_counting(monkeypatch):
    """Old meter's remaining billing periods and new meter's periods are written together with continuous sums."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={"gsub1": _gas_sub("gsub1", "g1", "33333", 1)},
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1")
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[_disc_gas("g1", "33333", start_date="01/01/2025")],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))

    p_jul = _gas_record(date(2026, 6, 15), date(2026, 7, 14), 8.0, "33333 (PGBRSGH)", cost=10.0)
    p_aug = _gas_record(date(2026, 7, 15), date(2026, 8, 14), 10.0, "33333 (PGBRSGH)", cost=15.0)
    p_sep_old = _gas_record(date(2026, 8, 15), date(2026, 9, 15), 12.0, "33333 (PGBRSGH)", cost=18.0)
    # Stray/overlapping period on new meter sharing 09/15 end date MUST NOT be double-counted
    p_sep_dup = _gas_record(date(2026, 9, 1), date(2026, 9, 15), 99.0, "44444 (PGBRSGH)", cost=99.0)
    p_oct_new = _gas_record(date(2026, 9, 16), date(2026, 10, 15), 25.0, "44444 (PGBRSGH)", cost=35.0)

    client.fetch_gas_data = MagicMock(
        side_effect=[
            {"records": [p_jul, p_aug], "meter_series_data": {"33333 (PGBRSGH)": [p_jul, p_aug]}},
            {
                "records": [p_oct_new],
                "meter_series_data": {
                    "33333 (PGBRSGH)": [p_aug, p_sep_old],
                    "44444 (PGBRSGH)": [p_sep_dup, p_oct_new],
                },
            },
        ]
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())
    assert [r["sum"] for r in sorted(recorder.rows["pseg:gas_consumption"].values(), key=lambda r: r["start"])] == [8.0, 18.0]

    # Meter g1 ends 09/15/2026, replaced by g2 starting 09/15/2026
    recorder.writes.clear()
    coord._last_discovery_attempt -= timedelta(hours=25)
    coord._last_gas_attempt -= timedelta(hours=25)
    client.discover_services.return_value = _services(
        electric=[_disc_elec("e1", "11111")],
        gas=[
            _disc_gas("g1", "33333", active=False, start_date="01/01/2025", end_date="09/15/2026"),
            _disc_gas("g2", "44444", active=True, start_date="09/15/2026"),
        ],
    )
    asyncio.run(coord._async_update_data())

    # Subentry switched to g2 in slot 1, g1 dropped from slot map
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g2": 1}
    assert entry.data[CONF_GAS_METER_NEXT_SLOT] == 2
    assert entry.subentries["gsub1"].unique_id == "g2"
    assert entry.subentries["gsub1"].data["slot"] == 1
    assert issues.issues == {}

    # Old meter's remaining period AND new meter's period were written in the SAME write
    ccf_writes = [rows for sid, rows in recorder.writes if sid == "pseg:gas_consumption"]
    energy_writes = [rows for sid, rows in recorder.writes if sid == "pseg:gas_energy"]
    cost_writes = [rows for sid, rows in recorder.writes if sid == "pseg:gas_cost"]
    assert len(ccf_writes) == 1
    assert len(energy_writes) == 1
    assert len(cost_writes) == 1

    # Sums continue 8 -> 18 -> 30 -> 55 (no 99.0 double count!)
    all_ccf = sorted(recorder.rows["pseg:gas_consumption"].values(), key=lambda r: r["start"])
    assert [r["state"] for r in all_ccf] == [8.0, 10.0, 12.0, 25.0]
    assert [r["sum"] for r in all_ccf] == [8.0, 18.0, 30.0, 55.0]

    all_energy = sorted(recorder.rows["pseg:gas_energy"].values(), key=lambda r: r["start"])
    assert [r["sum"] for r in all_energy] == [8.0, 18.0, 30.0, 55.0]

    all_cost = sorted(recorder.rows["pseg:gas_cost"].values(), key=lambda r: r["start"])
    assert [r["state"] for r in all_cost] == [10.0, 15.0, 18.0, 35.0]
    assert [r["sum"] for r in all_cost] == [10.0, 25.0, 43.0, 78.0]


def test_gas_replacement_side_by_side_and_multiple_active_raise_repair_issue(monkeypatch):
    """Side-by-side gas meters (ran_alongside) or 2+ active gas meters raise repair instead of switching."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    # Case 1: ran_alongside (g2 started months before g1 ended)
    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={"gsub1": _gas_sub("gsub1", "g1", "33333", 1)},
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1")
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[
                _disc_gas("g1", "33333", active=False, start_date="01/01/2025", end_date="09/15/2026"),
                _disc_gas("g2", "44444", active=True, start_date="03/01/2026"),
            ],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    r2 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 8.0, "44444 (PGBRSGH)")
    client.fetch_gas_data = MagicMock(
        return_value={"records": [r2], "meter_series_data": {"44444 (PGBRSGH)": [r2]}}
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    # Did NOT auto-switch; raised gas_meter_replaced repair issue
    assert entry.subentries["gsub1"].unique_id == "g1"
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g1": 1}
    repl_id = gas_meter_replaced_issue_id("entry1", "gsub1")
    assert (DOMAIN, repl_id) in issues.issues
    assert issues.issues[(DOMAIN, repl_id)]["translation_key"] == "gas_meter_replaced"
    assert "pseg:gas_consumption" not in recorder.rows

    # Case 2: two active unused gas meters -> also raises repair issue without switching
    issues.issues.clear()
    coord._last_discovery_attempt -= timedelta(hours=25)
    coord._last_gas_attempt -= timedelta(hours=25)
    client.discover_services.return_value = _services(
        electric=[_disc_elec("e1", "11111")],
        gas=[
            _disc_gas("g1", "33333", active=False, start_date="01/01/2025", end_date="09/15/2026"),
            _disc_gas("g2", "44444", active=True, start_date="09/15/2026"),
            _disc_gas("g3", "55555", active=True, start_date="09/15/2026"),
        ],
    )
    asyncio.run(coord._async_update_data())
    assert entry.subentries["gsub1"].unique_id == "g1"
    assert (DOMAIN, repl_id) in issues.issues


def test_gas_and_electric_replacement_do_not_affect_each_other(monkeypatch):
    """Electric inactive meters never block gas replacement and gas inactive meters never block electric."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"e1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={
            "esub1": _elec_sub("esub1", "e1", "11111", 1),
            "gsub1": _gas_sub("gsub1", "g1", "33333", 1),
        },
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1")
    # Electric has 2 active meters (e1 inactive, e2 & e3 active -> repair, NO auto-switch)
    # Gas has 1 active replacement (g1 inactive, g2 single active -> auto-switch!)
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[
                _disc_elec("e1", "11111", active=False, end_date="09/15/2026"),
                _disc_elec("e2", "22222", active=True, start_date="09/15/2026"),
                _disc_elec("e3", "22223", active=True, start_date="09/15/2026"),
            ],
            gas=[
                _disc_gas("g1", "33333", active=False, end_date="09/15/2026"),
                _disc_gas("g2", "44444", active=True, start_date="09/15/2026"),
            ],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("22222"))
    r2 = _gas_record(date(2026, 9, 16), date(2026, 10, 15), 14.0, "44444 (PGBRSGH)")
    client.fetch_gas_data = MagicMock(
        return_value={"records": [r2], "meter_series_data": {"44444 (PGBRSGH)": [r2]}}
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    asyncio.run(coord._async_update_data())

    # Gas auto-switched cleanly while electric got its own repair issue
    assert entry.subentries["gsub1"].unique_id == "g2"
    assert entry.subentries["esub1"].unique_id == "e1"
    assert (DOMAIN, electric_meter_replaced_issue_id("entry1", "esub1")) in issues.issues
    assert (DOMAIN, gas_meter_replaced_issue_id("entry1", "gsub1")) not in issues.issues


# ---------------------------------------------------------------------------
# 8. Removal, re-add, repair cleanup, removed-all
# ---------------------------------------------------------------------------


def test_remove_and_readd_gas_subentry_keeps_stats_continues_sums_and_cleans_issues(monkeypatch):
    """Removing a gas subentry cleans up its repair issues and keeps stats; re-adding continues sums."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    dispatcher = FakeDispatcher()
    monkeypatch.setattr(pseg_init, "async_dispatcher_connect", dispatcher.connect)
    monkeypatch.setattr(pseg_init, "_async_register_backfill_service", MagicMock())
    monkeypatch.setattr(pseg_init, "_async_start_keep_alive", MagicMock())

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"e1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
            CONF_GAS_METER_SLOTS: {"g1": 1, "g2": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
        },
        subentries={
            "esub1": _elec_sub("esub1", "e1", "11111", 1),
            "gsub1": _gas_sub("gsub1", "g1", "33333", 1),
            "gsub2": _gas_sub("gsub2", "g2", "44444", 2),
        },
    )
    hass = _wire_hass(entry, dispatcher=dispatcher)

    p1 = _gas_record(date(2026, 8, 1), date(2026, 8, 31), 10.0, "44444 (PGBRSGH)", cost=12.0)
    p2 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 15.0, "44444 (PGBRSGH)", cost=18.0)
    r1 = _gas_record(date(2026, 8, 1), date(2026, 8, 31), 5.0, "33333 (PGBRSGH)", cost=6.0)

    def _make_client():
        c = PsegClient("MM_SID=1")
        c.discover_services = MagicMock(
            return_value=_services(
                electric=[_disc_elec("e1", "11111")],
                gas=[_disc_gas("g1", "33333"), _disc_gas("g2", "44444")],
            )
        )
        c.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
        c.fetch_gas_data = MagicMock(
            return_value={
                "records": [r1],
                "meter_series_data": {"33333 (PGBRSGH)": [r1], "44444 (PGBRSGH)": [p1]},
            }
        )
        return c

    with (
        patch.object(pseg_init, "PsegClient", side_effect=lambda *a, **kw: _make_client()),
        patch.object(
            PsegDataUpdateCoordinator,
            "async_config_entry_first_refresh",
            new=lambda self: self._async_update_data(),
            create=True,
        ),
    ):
        asyncio.run(pseg_init.async_setup_entry(hass, entry))

    assert [r["sum"] for r in recorder.rows["pseg:gas_consumption_2"].values()] == [10.0]

    # Seed repair issues on gsub2 and remove gsub2 -> issues deleted, reload scheduled, stats stay
    issues.create(hass, DOMAIN, gas_meter_ambiguous_issue_id("entry1", "gsub2"))
    issues.create(hass, DOMAIN, gas_meter_replaced_issue_id("entry1", "gsub2"))
    hass.config_entries.async_remove_subentry(entry, "gsub2")

    assert (DOMAIN, gas_meter_ambiguous_issue_id("entry1", "gsub2")) not in issues.issues
    assert (DOMAIN, gas_meter_replaced_issue_id("entry1", "gsub2")) not in issues.issues
    hass.config_entries.async_schedule_reload.assert_called_once_with("entry1")
    assert "pseg:gas_consumption_2" in recorder.rows

    # Re-add g2 -> gets slot 2 back and continues sums (10 + 15 = 25, cost 12 + 18 = 30)
    slot, _, _ = allocate_meter_slot(
        entry.data,
        "g2",
        slots_key=CONF_GAS_METER_SLOTS,
        next_slot_key=CONF_GAS_METER_NEXT_SLOT,
    )
    assert slot == 2
    entry.subentries["gsub2_new"] = _gas_sub("gsub2_new", "g2", "44444", slot)
    coord2 = PsegDataUpdateCoordinator(hass, _make_client(), dict(entry.data), config_entry=entry)
    coord2.client.fetch_gas_data.return_value = {
        "records": [r1],
        "meter_series_data": {"33333 (PGBRSGH)": [r1], "44444 (PGBRSGH)": [p2]},
    }
    asyncio.run(coord2._async_update_data())

    ccf2 = sorted(recorder.rows["pseg:gas_consumption_2"].values(), key=lambda r: r["start"])
    cost2 = sorted(recorder.rows["pseg:gas_cost_2"].values(), key=lambda r: r["start"])
    assert [r["sum"] for r in ccf2] == [10.0, 25.0]
    assert [r["sum"] for r in cost2] == [12.0, 30.0]


def test_removed_all_gas_subentries_imports_no_gas_on_daily_and_backfill(monkeypatch):
    """Account whose gas subentries were all removed imports no gas on daily update or backfill."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"e1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={"esub1": _elec_sub("esub1", "e1", "11111", 1)},
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1", user_configured_rate=0.2)
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[_disc_gas("g1", "33333")],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    client.fetch_history_range = MagicMock(
        return_value={"Meter #11111 (RS)": [{"date": "2026-10-19", "kwh": 5.0, "cost": 1.0}]}
    )
    client.fetch_gas_data = MagicMock()

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.async_set_updated_data = MagicMock()
    data = asyncio.run(coord._async_update_data())

    assert data["gas_meters"] == {}
    assert "pseg:gas_consumption" not in recorder.rows
    client.fetch_gas_data.assert_not_called()

    asyncio.run(coord.async_backfill_history("2026-10-01", "2026-10-20", recompute_gas_cost=True))
    assert "pseg:gas_consumption" not in recorder.rows
    client.fetch_gas_data.assert_not_called()


# ---------------------------------------------------------------------------
# 9. Backfill with two gas meters & recompute_gas_cost
# ---------------------------------------------------------------------------


def test_backfill_two_gas_meters_and_recompute_gas_cost(monkeypatch):
    """Backfill covers all gas subentries independently, honoring recompute_gas_cost and exact costs."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    # Seed stored estimated gas costs for both slots
    ts_aug = datetime(2026, 8, 31, 4, tzinfo=UTC)
    ts_sep = datetime(2026, 9, 30, 4, tzinfo=UTC)
    recorder.rows["pseg:gas_cost"] = {
        ts_aug: {"start": ts_aug, "state": 10.0, "sum": 10.0},
        ts_sep: {"start": ts_sep, "state": 20.0, "sum": 30.0},
    }
    recorder.rows["pseg:gas_cost_2"] = {
        ts_aug: {"start": ts_aug, "state": 5.0, "sum": 5.0},
        ts_sep: {"start": ts_sep, "state": 8.0, "sum": 13.0},
    }

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"e1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
            CONF_GAS_METER_SLOTS: {"g1": 1, "g2": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
        },
        options={CONF_GAS_RATE: 2.0},
        subentries={
            "esub1": _elec_sub("esub1", "e1", "11111", 1),
            "gsub1": _gas_sub("gsub1", "g1", "33333", 1),
            "gsub2": _gas_sub("gsub2", "g2", "44444", 2),
        },
    )
    hass = _wire_hass(entry)
    client = PsegClient("MM_SID=1", user_configured_rate=0.2)
    client.fetch_history_range = MagicMock(
        return_value={"Meter #11111 (RS)": [{"date": "2026-10-19", "kwh": 5.0, "cost": 1.0}]}
    )
    # Meter 1: Aug has exact portal cost (24.5), Sep has no portal cost (uses gas_rate=2.0 -> 40.0)
    # Meter 2: Both periods have no portal cost (uses gas_rate=2.0 -> 10.0, 16.0)
    m1_recs = [
        _gas_record(date(2026, 8, 1), date(2026, 8, 31), 10.0, "33333 (PGBRSGH)", cost=24.5),
        _gas_record(date(2026, 9, 1), date(2026, 9, 30), 20.0, "33333 (PGBRSGH)"),
    ]
    m2_recs = [
        _gas_record(date(2026, 8, 1), date(2026, 8, 31), 5.0, "44444 (PGBRSGH)"),
        _gas_record(date(2026, 9, 1), date(2026, 9, 30), 8.0, "44444 (PGBRSGH)"),
    ]
    client.fetch_gas_data = MagicMock(
        return_value={
            "records": m1_recs,
            "meter_series_data": {"33333 (PGBRSGH)": m1_recs, "44444 (PGBRSGH)": m2_recs},
        }
    )

    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    coord.discovered_services = _services(
        electric=[_disc_elec("e1", "11111")],
        gas=[_disc_gas("g1", "33333"), _disc_gas("g2", "44444")],
    )
    coord.async_set_updated_data = MagicMock()
    coord._last_valid_data = {}

    # Normal backfill (recompute_gas_cost=False): exact portal cost wins, estimates preserved
    asyncio.run(coord.async_backfill_history("2025-10-01", "2026-10-20", recompute_gas_cost=False))
    cost1 = sorted(recorder.rows["pseg:gas_cost"].values(), key=lambda r: r["start"])
    cost2 = sorted(recorder.rows["pseg:gas_cost_2"].values(), key=lambda r: r["start"])
    assert [r["state"] for r in cost1] == [24.5, 20.0]
    assert [r["state"] for r in cost2] == [5.0, 8.0]

    # Recompute backfill (recompute_gas_cost=True): estimates recomputed at 2.0, exact 24.5 still wins
    asyncio.run(coord.async_backfill_history("2025-10-01", "2026-10-20", recompute_gas_cost=True))
    cost1_re = sorted(recorder.rows["pseg:gas_cost"].values(), key=lambda r: r["start"])
    cost2_re = sorted(recorder.rows["pseg:gas_cost_2"].values(), key=lambda r: r["start"])
    assert [r["state"] for r in cost1_re] == [24.5, 40.0]
    assert [r["sum"] for r in cost1_re] == [24.5, 64.5]
    assert [r["state"] for r in cost2_re] == [10.0, 16.0]
    assert [r["sum"] for r in cost2_re] == [10.0, 26.0]
    assert [r["sum"] for r in sorted(recorder.rows["pseg:gas_consumption"].values(), key=lambda r: r["start"])] == [10.0, 30.0]
    assert [r["sum"] for r in sorted(recorder.rows["pseg:gas_consumption_2"].values(), key=lambda r: r["start"])] == [5.0, 13.0]


# ---------------------------------------------------------------------------
# 10. Config flow setup combinations & GasMeterSubentryFlow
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


def test_config_flow_setup_two_gas_one_electric(flow_module):
    """2+ active gas meters with 1 electric asks only for gas, preselects today's pick as slot 1."""
    flow = flow_module.PsegConfigFlow()
    flow.hass = _wire_hass(FakeEntry())
    flow.async_show_form = MagicMock(side_effect=lambda **kw: {"type": "form", **kw})
    flow.async_create_entry = MagicMock(side_effect=lambda **kw: {"type": "create_entry", **kw})

    r1 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 0.0, "33333 (PGBRSGH)")
    r2 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 25.0, "44444 (PGBRSGH)")
    fetched_gas = {
        "records": [r2],
        "meter_series_data": {"33333 (PGBRSGH)": [r1], "44444 (PGBRSGH)": [r2]},
    }
    with (
        patch.object(
            flow_module.PsegClient,
            "discover_services",
            return_value=_services(
                electric=[_disc_elec("e1", "11111")],
                gas=[_disc_gas("g1", "33333"), _disc_gas("g2", "44444")],
            ),
        ),
        patch.object(flow_module.PsegClient, "fetch_gas_data", return_value=fetched_gas),
    ):
        res = asyncio.run(
            flow._async_finish_or_select_meters(
                title="PSE&G Energy", data={CONF_COOKIE: "MM_SID=1"}
            )
        )

    assert res["type"] == "form"
    assert res["step_id"] == "select_gas_meters"
    key = next(iter(res["data_schema"].schema))
    assert key.default() == ["g2"]

    empty = asyncio.run(flow.async_step_select_gas_meters({CONF_GAS_METERS: []}))
    assert empty["type"] == "form"
    assert empty["errors"]["base"] == "no_gas_meter_selected"

    created = asyncio.run(flow.async_step_select_gas_meters({CONF_GAS_METERS: ["g1", "g2"]}))
    assert created["type"] == "create_entry"
    assert CONF_ELECTRIC_METER_SLOTS not in created["data"]
    assert created["data"][CONF_GAS_METER_SLOTS] == {"g2": 1, "g1": 2}
    assert created["data"][CONF_GAS_METER_NEXT_SLOT] == 3
    assert [(s["subentry_type"], s["unique_id"], s["data"]["slot"]) for s in created["subentries"]] == [
        (SUBENTRY_TYPE_GAS_METER, "g2", 1),
        (SUBENTRY_TYPE_GAS_METER, "g1", 2),
    ]


def test_config_flow_setup_both_electric_and_gas_multiple(flow_module):
    """2+ active electric AND 2+ active gas prompts electric then gas and creates both."""
    flow = flow_module.PsegConfigFlow()
    flow.hass = _wire_hass(FakeEntry())
    flow.async_show_form = MagicMock(side_effect=lambda **kw: {"type": "form", **kw})
    flow.async_create_entry = MagicMock(side_effect=lambda **kw: {"type": "create_entry", **kw})

    elec_chart = PsegClient("MM_SID=1")._parse_chart_data(
        {
            "AjaxResults": [],
            "Data": {
                "series": [
                    {"visible": False, "data": []},
                    {"name": "Meter #11111 (RS)", "data": [{"x": X0, "y": 0.0, "hs": {"start": "10/20/2026"}}]},
                    {"name": "Meter #22222 (RS)", "data": [{"x": X0, "y": 5.0, "hs": {"start": "10/20/2026"}}]},
                ]
            },
        }
    )
    r1 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 25.0, "33333 (PGBRSGH)")
    r2 = _gas_record(date(2026, 9, 1), date(2026, 9, 30), 0.0, "44444 (PGBRSGH)")
    gas_chart = {
        "records": [r1],
        "meter_series_data": {"33333 (PGBRSGH)": [r1], "44444 (PGBRSGH)": [r2]},
    }

    with (
        patch.object(
            flow_module.PsegClient,
            "discover_services",
            return_value=_services(
                electric=[_disc_elec("e1", "11111"), _disc_elec("e2", "22222")],
                gas=[_disc_gas("g1", "33333"), _disc_gas("g2", "44444")],
            ),
        ),
        patch.object(flow_module.PsegClient, "fetch_energy_data", return_value=elec_chart),
        patch.object(flow_module.PsegClient, "fetch_gas_data", return_value=gas_chart),
    ):
        step1 = asyncio.run(
            flow._async_finish_or_select_meters(
                title="PSE&G Energy", data={CONF_COOKIE: "MM_SID=1"}
            )
        )

    assert step1["type"] == "form"
    assert step1["step_id"] == "select_meters"

    step2 = asyncio.run(flow.async_step_select_meters({CONF_ELECTRIC_METERS: ["e1", "e2"]}))
    assert step2["type"] == "form"
    assert step2["step_id"] == "select_gas_meters"

    created = asyncio.run(flow.async_step_select_gas_meters({CONF_GAS_METERS: ["g2"]}))
    assert created["type"] == "create_entry"
    assert created["data"][CONF_ELECTRIC_METER_SLOTS] == {"e2": 1, "e1": 2}
    assert created["data"][CONF_ELECTRIC_METER_NEXT_SLOT] == 3
    assert created["data"][CONF_GAS_METER_SLOTS] == {"g2": 1}
    assert created["data"][CONF_GAS_METER_NEXT_SLOT] == 2
    assert [(s["subentry_type"], s["unique_id"], s["data"]["slot"]) for s in created["subentries"]] == [
        (SUBENTRY_TYPE_ELECTRIC_METER, "e2", 1),
        (SUBENTRY_TYPE_ELECTRIC_METER, "e1", 2),
        (SUBENTRY_TYPE_GAS_METER, "g2", 1),
    ]


def test_config_flow_setup_one_each_creates_immediately(flow_module):
    """1 active electric + 1 active gas creates entry immediately for automatic migration."""
    flow = flow_module.PsegConfigFlow()
    flow.hass = _wire_hass(FakeEntry())
    flow.async_create_entry = MagicMock(side_effect=lambda **kw: {"type": "create_entry", **kw})

    with patch.object(
        flow_module.PsegClient,
        "discover_services",
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[_disc_gas("g1", "33333"), _disc_gas("g_old", "99999", active=False)],
        ),
    ):
        res = asyncio.run(
            flow._async_finish_or_select_meters(
                title="PSE&G Energy", data={CONF_COOKIE: "MM_SID=1"}
            )
        )

    assert res["type"] == "create_entry"
    assert CONF_ELECTRIC_METER_SLOTS not in res["data"]
    assert CONF_GAS_METER_SLOTS not in res["data"]


def test_config_flow_setup_two_electric_one_gas_and_gas_fetch_fallback(flow_module):
    """2+ electric + 1 gas asks electric only; gas fetch failure preselects first active gas meter."""
    flow = flow_module.PsegConfigFlow()
    flow.hass = _wire_hass(FakeEntry())
    flow.async_show_form = MagicMock(side_effect=lambda **kw: {"type": "form", **kw})
    flow.async_create_entry = MagicMock(side_effect=lambda **kw: {"type": "create_entry", **kw})

    with (
        patch.object(
            flow_module.PsegClient,
            "discover_services",
            return_value=_services(
                electric=[_disc_elec("e1", "11111"), _disc_elec("e2", "22222")],
                gas=[_disc_gas("g1", "33333")],
            ),
        ),
        patch.object(
            flow_module.PsegClient,
            "fetch_energy_data",
            side_effect=RuntimeError("electric chart unavailable"),
        ),
    ):
        step = asyncio.run(
            flow._async_finish_or_select_meters(
                title="PSE&G Energy", data={CONF_COOKIE: "MM_SID=1"}
            )
        )
    assert step["step_id"] == "select_meters"
    created = asyncio.run(flow.async_step_select_meters({CONF_ELECTRIC_METERS: ["e1"]}))
    assert created["type"] == "create_entry"
    assert CONF_ELECTRIC_METER_SLOTS in created["data"]
    assert CONF_GAS_METER_SLOTS not in created["data"]

    # 2+ gas when fetch_gas_data fails -> falls back to first active gas meter preselected
    flow2 = flow_module.PsegConfigFlow()
    flow2.hass = _wire_hass(FakeEntry())
    flow2.async_show_form = MagicMock(side_effect=lambda **kw: {"type": "form", **kw})
    with (
        patch.object(
            flow_module.PsegClient,
            "discover_services",
            return_value=_services(
                electric=[_disc_elec("e1", "11111")],
                gas=[_disc_gas("g1", "33333"), _disc_gas("g2", "44444")],
            ),
        ),
        patch.object(
            flow_module.PsegClient,
            "fetch_gas_data",
            side_effect=RuntimeError("gas chart unavailable"),
        ),
    ):
        step_gas = asyncio.run(
            flow2._async_finish_or_select_meters(
                title="PSE&G Energy", data={CONF_COOKIE: "MM_SID=1"}
            )
        )
    assert step_gas["step_id"] == "select_gas_meters"
    key = next(iter(step_gas["data_schema"].schema))
    assert key.default() == ["g1"]


def test_supported_subentry_types_and_gas_subentry_flow(flow_module, monkeypatch):
    """Offers gas_meter only where account can have gas; covers add, reconfigure, and aborts."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    nj_entry = FakeEntry(data={CONF_COOKIE: "MM_SID=1", CONF_PORTAL_URL: PORTAL_URL_NJ})
    li_entry = FakeEntry(data={CONF_COOKIE: "MM_SID=1", CONF_PORTAL_URL: PORTAL_URL_LI})
    assert set(flow_module.PsegConfigFlow.async_get_supported_subentry_types(nj_entry)) == {
        SUBENTRY_TYPE_ELECTRIC_METER,
        SUBENTRY_TYPE_GAS_METER,
    }
    assert set(flow_module.PsegConfigFlow.async_get_supported_subentry_types(li_entry)) == {
        SUBENTRY_TYPE_ELECTRIC_METER,
    }

    sub1 = _gas_sub("gsub1", "g1", "33333", 1)
    entry = FakeEntry(
        entry_id="entry1",
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1, "g2": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
        },
        subentries={"gsub1": sub1},
        state=ConfigEntryState.NOT_LOADED,
    )
    hass = _wire_hass(entry)
    sf = flow_module.GasMeterSubentryFlow()
    sf.hass = hass
    sf.handler = ("entry1", SUBENTRY_TYPE_GAS_METER)

    # 1. Not loaded
    assert asyncio.run(sf.async_step_user()) == {"type": "abort", "reason": "entry_not_loaded"}

    # 2. NJ electric-only account (discovery ran, no gas service) -> no_gas_service
    entry.state = ConfigEntryState.LOADED
    coord = MagicMock()
    coord.has_gas_service = False
    coord._discovery_attempted = True
    coord.discovered_services = _services(electric=[_disc_elec("e1", "11111")])
    coord.discovered_gas_meters = []
    coord.portal_busy = False
    hass.data[DOMAIN]["entry1"] = coord
    saved_data = entry.data
    entry.data = MappingProxyType({CONF_COOKIE: "MM_SID=1"})
    assert asyncio.run(sf.async_step_user()) == {"type": "abort", "reason": "no_gas_service"}

    # 3. Gas service exists but not migrated yet -> not_migrated
    coord.has_gas_service = True
    assert asyncio.run(sf.async_step_user()) == {"type": "abort", "reason": "not_migrated"}
    entry.data = saved_data

    # 4. Add removed meter g2 -> reuses slot 2; add new meter g3 -> slot 3
    all_gas = [_disc_gas("g1", "33333"), _disc_gas("g2", "44444"), _disc_gas("g3", "55555")]
    coord.discovered_services = _services(electric=[_disc_elec("e1", "11111")], gas=all_gas)
    coord.discovered_gas_meters = all_gas[:1]

    async def _refresh():
        coord.discovered_gas_meters = all_gas
        return []

    coord.async_refresh_discovery = AsyncMock(side_effect=_refresh)

    form = asyncio.run(sf.async_step_user())
    assert form["type"] == "form"
    assert form["step_id"] == "user"

    res_g2 = asyncio.run(sf.async_step_user({CONF_METER: "g2"}))
    assert res_g2["type"] == "create_entry"
    assert res_g2["unique_id"] == "g2"
    assert res_g2["data"]["slot"] == 2
    assert entry.data[CONF_GAS_METER_NEXT_SLOT] == 3

    res_g3 = asyncio.run(sf.async_step_user({CONF_METER: "g3"}))
    assert res_g3["data"]["slot"] == 3
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g1": 1, "g2": 2, "g3": 3}
    assert entry.data[CONF_GAS_METER_NEXT_SLOT] == 4

    # 5. Reconfigure gsub1 (g1, slot 1) -> g2: keeps slot 1, clears gas repair issue
    issues.create(hass, DOMAIN, gas_meter_replaced_issue_id("entry1", "gsub1"))
    sf.context = {"subentry_id": "gsub1"}
    rform = asyncio.run(sf.async_step_reconfigure())
    assert rform["type"] == "form"
    assert rform["description_placeholders"] == {"current_meter": "Meter 33333"}
    rres = asyncio.run(sf.async_step_reconfigure({CONF_METER: "g2"}))
    assert rres == {"type": "abort", "reason": "reconfigure_successful"}
    assert sub1.unique_id == "g2"
    assert dict(sub1.data)["slot"] == 1
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g2": 1, "g3": 3}
    assert entry.data[CONF_GAS_METER_NEXT_SLOT] == 4
    assert (DOMAIN, gas_meter_replaced_issue_id("entry1", "gsub1")) not in issues.issues

    # 6. No available active gas meters left -> no_available_meters
    all_gas[:] = [_disc_gas("g2", "44444")]
    assert asyncio.run(sf.async_step_user()) == {"type": "abort", "reason": "no_available_meters"}

    # 7. Discovery failure -> cannot_connect
    all_gas.clear()
    coord.discovered_gas_meters = []
    coord.discovered_services = []
    coord.has_gas_service = False
    assert asyncio.run(sf.async_step_user()) == {"type": "abort", "reason": "cannot_connect"}


# ---------------------------------------------------------------------------
# 11. Diagnostics & translations
# ---------------------------------------------------------------------------


def test_diagnostics_reports_gas_subentries_without_leaking_ids():
    """Diagnostics reports gas_meters with match status and summary, redacting cutoffs and IDs."""
    sub1 = _gas_sub("gsub1", "secret_gas_1", "77778888", 1, title="Meter 77778888")
    sub2 = _gas_sub("gsub2", "secret_gas_2", "66665555", 2, title="Meter 66665555")
    entry = FakeEntry(
        entry_id="entry1",
        data={
            CONF_COOKIE: "MM_SID=secret_cookie",
            CONF_GAS_METER_SLOTS: {"secret_gas_1": 1, "secret_gas_2": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
            CONF_GAS_METER_HISTORY_END: {"secret_gas_1": "2026-08-31"},
        },
        subentries={"gsub1": sub1, "gsub2": sub2},
    )
    hass = _wire_hass(entry)
    coord = PsegDataUpdateCoordinator(
        hass, PsegClient("MM_SID=secret_cookie"), dict(entry.data), config_entry=entry
    )
    assert not hasattr(coord, "_gas_series_data")
    coord.gas_subentry_match_status = {"gsub1": True, "gsub2": False}
    coord.data = {
        "meter": "Meter #11111111 (RS)",
        "gas_meters": {
            "secret_gas_1": [
                _gas_record(date(2026, 8, 1), date(2026, 8, 31), 15.0, "77778888 (PGBRSGH)"),
                _gas_record(date(2026, 9, 1), date(2026, 9, 30), 20.0, "77778888 (PGBRSGH)"),
            ]
        },
        "hourly_records": [],
    }
    hass.data[DOMAIN]["entry1"] = coord

    diag = asyncio.run(async_get_config_entry_diagnostics(hass, entry))
    dumped = json.dumps(diag, default=str)

    for secret in ("77778888", "66665555", "secret_gas_1", "secret_gas_2", "secret_cookie"):
        assert secret not in dumped

    assert diag["entry"]["data"][CONF_GAS_METER_HISTORY_END] == "**REDACTED**"
    assert diag["gas_meters"] == {
        "count": 2,
        "migrated": True,
        "next_slot": 3,
        "subentries": [
            {
                "slot": 1,
                "matched": True,
                "record_count": 2,
                "latest_period": {"start": "2026-09-01", "end": "2026-09-30"},
            },
            {
                "slot": 2,
                "matched": False,
                "record_count": 0,
                "latest_period": None,
            },
        ],
    }


def test_strings_and_en_translations_include_gas_subentries_and_are_identical():
    """strings.json and translations/en.json are valid JSON, identical, and contain gas keys."""
    base = Path(__file__).resolve().parent.parent / "custom_components" / "pseg"
    strings_text = (base / "strings.json").read_text(encoding="utf-8")
    en_text = (base / "translations" / "en.json").read_text(encoding="utf-8")
    assert strings_text == en_text
    parsed = json.loads(strings_text)
    assert "select_gas_meters" in parsed["config"]["step"]
    assert "no_gas_meter_selected" in parsed["config"]["error"]
    assert "gas_meter" in parsed["config_subentries"]
    assert "no_gas_service" in parsed["config_subentries"]["gas_meter"]["abort"]
    assert "gas_meter_ambiguous" in parsed["issues"]
    assert "gas_meter_replaced" in parsed["issues"]


# ---------------------------------------------------------------------------
# 12. Gas meter history cutoff across auto/manual switches, reload, backfill
# ---------------------------------------------------------------------------


def _sorted_stat_rows(recorder: FakeRecorder, stat_id: str) -> list[tuple[str, float, float]]:
    """Return [(MM-DD in portal tz, state, sum), ...] sorted by start."""
    rows = sorted(recorder.rows.get(stat_id, {}).values(), key=lambda r: r["start"])
    return [
        (r["start"].astimezone(NY).strftime("%m-%d"), r["state"], r["sum"])
        for r in rows
    ]


def _assert_monotonic_sums(recorder: FakeRecorder, stat_ids: tuple[str, ...]) -> None:
    """Assert running sums never decrease for every statistic ID."""
    for stat_id in stat_ids:
        sums = [r["sum"] for r in sorted(recorder.rows[stat_id].values(), key=lambda r: r["start"])]
        assert sums == sorted(sums), f"Sums decreased for {stat_id}: {sums}"


def test_gas_auto_replacement_cutoff_survives_reload_fetch_backfill_and_energy_seeding(
    monkeypatch,
):
    """Auto switch persists cutoff so reload, next fetch, backfill, recompute and energy seeding keep old rows."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        options={CONF_GAS_RATE: 2.0},
        subentries={"s": _gas_sub("s", "g1", "33333", 1)},
    )
    hass = _wire_hass(entry)
    name_a = "33333 (PGBRSGH)"
    name_b = "44444 (PGBRSGH)"
    old_records = [
        _gas_record(date(2026, 5, 15), date(2026, 6, 14), 7.0, name_a, cost=10.0),
        _gas_record(date(2026, 6, 15), date(2026, 7, 14), 8.0, name_a, cost=12.0),
        _gas_record(date(2026, 7, 15), date(2026, 8, 14), 10.0, name_a, cost=15.0),
        _gas_record(date(2026, 8, 15), date(2026, 9, 14), 12.0, name_a, cost=18.0),
    ]
    new_records = [
        _gas_record(date(2026, 9, 10), date(2026, 9, 14), 1.0, name_b, cost=2.0),
        _gas_record(date(2026, 9, 15), date(2026, 10, 14), 25.0, name_b, cost=35.0),
    ]

    def _make_coord(gas_disc, gas_series):
        c = PsegClient("MM_SID=1")
        c.discover_services = MagicMock(
            return_value=_services(electric=[_disc_elec("e1", "11111")], gas=gas_disc)
        )
        c.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
        c.fetch_history_range = MagicMock(
            return_value={"Meter #11111 (RS)": [{"date": "2026-10-19", "kwh": 5.0, "cost": 1.0}]}
        )
        c.fetch_gas_data = MagicMock(
            return_value={"records": new_records, "meter_series_data": gas_series}
        )
        coord = PsegDataUpdateCoordinator(hass, c, dict(entry.data), config_entry=entry)
        coord.async_set_updated_data = MagicMock()
        return coord

    # 1. Initial fetch for meter A
    c1 = _make_coord([_disc_gas("g1", "33333")], {name_a: old_records})
    asyncio.run(c1._async_update_data())
    expected_old_ccf = [("06-14", 7.0, 7.0), ("07-14", 8.0, 15.0), ("08-14", 10.0, 25.0), ("09-14", 12.0, 37.0)]
    expected_old_cost = [("06-14", 10.0, 10.0), ("07-14", 12.0, 22.0), ("08-14", 15.0, 37.0), ("09-14", 18.0, 55.0)]
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_old_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_old_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == expected_old_cost

    # 2. Automatic replacement A -> B (09-14 overlaps on B with 1.0 CCF / $2.0)
    gas_after_switch = [
        _disc_gas("g1", "33333", active=False, end_date="09/14/2026"),
        _disc_gas("g2", "44444", start_date="09/10/2026"),
    ]
    c2 = _make_coord(gas_after_switch, {name_a: old_records, name_b: new_records})
    asyncio.run(c2._async_update_data())

    assert entry.data[CONF_GAS_METER_SLOTS] == {"g2": 1}
    assert entry.data[CONF_GAS_METER_HISTORY_END] == {"g2": "2026-09-14"}
    expected_after_ccf = [*expected_old_ccf, ("10-14", 25.0, 62.0)]
    expected_after_cost = [*expected_old_cost, ("10-14", 35.0, 90.0)]
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_after_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_after_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == expected_after_cost

    # 3. Reload (new coordinator) + second fetch: 09-14 stays 12.0 / $18.0, sum stays 37 -> 62!
    c3 = _make_coord(gas_after_switch, {name_a: old_records, name_b: new_records})
    data3 = asyncio.run(c3._async_update_data())
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_after_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_after_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == expected_after_cost
    # Sensors/card may still see B's full chart data
    assert data3["gas_meters"]["g2"] == new_records

    # 4. Backfill (with and without recompute_gas_cost) using non-exact B records spanning pre-cutoff
    backfill_b = [
        _gas_record(date(2026, 8, 10), date(2026, 8, 14), 3.0, name_b),
        _gas_record(date(2026, 9, 10), date(2026, 9, 14), 1.0, name_b),
        _gas_record(date(2026, 9, 15), date(2026, 10, 14), 25.0, name_b),
        _gas_record(date(2026, 10, 15), date(2026, 11, 14), 30.0, name_b),
    ]
    c3.client.fetch_gas_data.return_value = {"records": backfill_b, "meter_series_data": {name_b: backfill_b}}
    asyncio.run(c3.async_backfill_history("2025-01-01", "2026-11-15", recompute_gas_cost=False))
    expected_bf_ccf = [*expected_after_ccf, ("11-14", 30.0, 92.0)]
    # 10-14 keeps stored $35.0, 11-14 estimated at 30 * 2.0 = $60.0 -> sum 150.0
    expected_bf_cost = [*expected_after_cost, ("11-14", 60.0, 150.0)]
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_bf_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_bf_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == expected_bf_cost

    # Recompute gas cost: ONLY post-cutoff rows (10-14 -> 50.0, 11-14 -> 60.0) recompute; old rows untouched!
    asyncio.run(c3.async_backfill_history("2025-01-01", "2026-11-15", recompute_gas_cost=True))
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_bf_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_bf_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == [
        *expected_old_cost,
        ("10-14", 50.0, 105.0),
        ("11-14", 60.0, 165.0),
    ]

    # 5. Energy seeding (e.g. after HA unit upgrade kWh -> thm): old rows seeded from old consumption, NOT 1.0!
    recorder.metadata["pseg:gas_energy"]["unit_of_measurement"] = "kWh"
    c4 = _make_coord(gas_after_switch, {name_b: backfill_b})
    asyncio.run(c4._async_update_data())
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_bf_ccf
    _assert_monotonic_sums(recorder, ("pseg:gas_consumption", "pseg:gas_energy", "pseg:gas_cost"))


def test_gas_manual_reconfigure_cutoff_prevents_interleaving_after_reload_and_backfill(
    flow_module, monkeypatch
):
    """Manual reconfigure writes cutoff before subentry, handles non-ET timezone/float ts, stops interleaving."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    # Also test float timestamps (as returned by real HA recorder) and a non-Eastern HA timezone
    orig_get_last = recorder.get_last_statistics

    def _float_ts_get_last(hass, number, statistic_id, include_start, types):
        res = orig_get_last(hass, number, statistic_id, include_start, types)
        return {
            sid: [{**row, "start": row["start"].timestamp()} for row in rows]
            for sid, rows in res.items()
        }

    monkeypatch.setattr(coordinator_module, "get_last_statistics", _float_ts_get_last)

    entry = FakeEntry(
        entry_id="entry1",
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_ELECTRIC_METER_SLOTS: {"e1": 1},
            CONF_ELECTRIC_METER_NEXT_SLOT: 2,
            CONF_GAS_METER_SLOTS: {"g1": 1, "g_other": 2},
            CONF_GAS_METER_NEXT_SLOT: 3,
            CONF_GAS_METER_HISTORY_END: {"g_other": "2026-05-01"},
        },
        options={CONF_GAS_RATE: 1.5},
        subentries={
            "s": _gas_sub("s", "g1", "33333", 1),
            "s_other": _gas_sub("s_other", "g_other", "99999", 2),
        },
    )
    hass = _wire_hass(entry)
    hass.config.time_zone = "America/Los_Angeles"

    name_a = "33333 (PGBRSGH)"
    name_b = "44444 (PGBRSGH)"
    old_records = [
        _gas_record(date(2026, 5, 15), date(2026, 6, 14), 7.0, name_a, cost=10.0),
        _gas_record(date(2026, 6, 15), date(2026, 7, 14), 8.0, name_a, cost=12.0),
        _gas_record(date(2026, 7, 15), date(2026, 8, 14), 10.0, name_a, cost=15.0),
        _gas_record(date(2026, 8, 15), date(2026, 9, 14), 12.0, name_a, cost=18.0),
    ]
    b_records = [
        _gas_record(date(2026, 6, 25), date(2026, 7, 24), 3.0, name_b, cost=5.0),
        _gas_record(date(2026, 7, 25), date(2026, 8, 24), 4.0, name_b, cost=6.0),
        _gas_record(date(2026, 8, 25), date(2026, 9, 24), 5.0, name_b, cost=8.0),
    ]
    all_gas = [
        _disc_gas("g1", "33333"),
        _disc_gas("g2", "44444", start_date="06/01/2026"),
        _disc_gas("g_other", "99999"),
    ]

    def _make_coord(series_map):
        c = PsegClient("MM_SID=1")
        c.discover_services = MagicMock(
            return_value=_services(electric=[_disc_elec("e1", "11111")], gas=all_gas)
        )
        c.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
        c.fetch_history_range = MagicMock(return_value={"Meter #11111 (RS)": [{"date": "2026-10-19", "kwh": 5.0, "cost": 1.0}]})
        c.fetch_gas_data = MagicMock(
            return_value={"records": b_records, "meter_series_data": series_map}
        )
        coord = PsegDataUpdateCoordinator(hass, c, dict(entry.data), config_entry=entry)
        coord.async_set_updated_data = MagicMock()
        return coord

    # 1. Fetch meter A before reconfigure
    c1 = _make_coord({name_a: old_records, name_b: b_records})
    hass.data[DOMAIN]["entry1"] = c1
    asyncio.run(c1._async_update_data())

    # 2. Manual reconfigure s (g1, slot 1) -> g2; record call order so entry.data precedes subentry
    call_order: list[str] = []
    orig_update_entry = hass.config_entries.async_update_entry.side_effect
    orig_update_subentry = hass.config_entries.async_update_subentry.side_effect

    def _track_entry(*args, **kwargs):
        call_order.append("update_entry")
        return orig_update_entry(*args, **kwargs)

    def _track_subentry(*args, **kwargs):
        call_order.append("update_subentry")
        # Entry data MUST already carry the cutoff before the subentry changes
        assert entry.data[CONF_GAS_METER_HISTORY_END]["g2"] == "2026-09-14"
        return orig_update_subentry(*args, **kwargs)

    hass.config_entries.async_update_entry.side_effect = _track_entry
    hass.config_entries.async_update_subentry.side_effect = _track_subentry

    sf = flow_module.GasMeterSubentryFlow()
    sf.hass = hass
    sf.handler = ("entry1", SUBENTRY_TYPE_GAS_METER)
    sf.context = {"subentry_id": "s"}
    res = asyncio.run(sf.async_step_reconfigure({CONF_METER: "g2"}))
    assert res == {"type": "abort", "reason": "reconfigure_successful"}
    assert call_order == ["update_entry", "update_subentry"]
    # Cutoff persisted for g2 (in portal TZ 2026-09-14, NOT 2026-09-13 in LA!), g_other untouched
    assert entry.data[CONF_GAS_METER_HISTORY_END] == {
        "g_other": "2026-05-01",
        "g2": "2026-09-14",
    }
    assert entry.data[CONF_ELECTRIC_METER_SLOTS] == {"e1": 1}

    # 3. Reload (new coordinator) + first fetch after reconfigure + second fetch
    c2 = _make_coord({name_a: old_records, name_b: b_records})
    data2 = asyncio.run(c2._async_update_data())
    expected_ccf = [
        ("06-14", 7.0, 7.0),
        ("07-14", 8.0, 15.0),
        ("08-14", 10.0, 25.0),
        ("09-14", 12.0, 37.0),
        ("09-24", 5.0, 42.0),
    ]
    expected_cost = [
        ("06-14", 10.0, 10.0),
        ("07-14", 12.0, 22.0),
        ("08-14", 15.0, 37.0),
        ("09-14", 18.0, 55.0),
        ("09-24", 8.0, 63.0),
    ]
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == expected_cost
    # Full chart data still available for sensors/card
    assert data2["gas_meters"]["g2"] == b_records

    c3 = _make_coord({name_a: old_records, name_b: b_records})
    asyncio.run(c3._async_update_data())
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == expected_cost

    # 4. Backfill afterwards (including recompute_gas_cost) still excludes 07-24 and 08-24
    c3.client.fetch_gas_data.return_value = {
        "records": b_records,
        "meter_series_data": {
            name_b: [
                _gas_record(date(2026, 6, 25), date(2026, 7, 24), 3.0, name_b),
                _gas_record(date(2026, 7, 25), date(2026, 8, 24), 4.0, name_b),
                _gas_record(date(2026, 8, 25), date(2026, 9, 24), 5.0, name_b),
            ]
        },
    }
    asyncio.run(c3.async_backfill_history("2025-01-01", "2026-10-01", recompute_gas_cost=True))
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_ccf
    # Only 09-24 recomputed at 5.0 * 1.5 = 7.5 (sum 55 + 7.5 = 62.5); old rows unchanged!
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == [
        ("06-14", 10.0, 10.0),
        ("07-14", 12.0, 22.0),
        ("08-14", 15.0, 37.0),
        ("09-14", 18.0, 55.0),
        ("09-24", 7.5, 62.5),
    ]
    _assert_monotonic_sums(recorder, ("pseg:gas_consumption", "pseg:gas_energy", "pseg:gas_cost"))

    # 5. Manual reconfigure on an empty slot (slot 2 has no stored rows) sets NO cutoff for new meter
    hass.data[DOMAIN]["entry1"] = c3
    c3.discovered_services = _services(
        electric=[_disc_elec("e1", "11111")],
        gas=[*all_gas, _disc_gas("g3", "55555")],
    )
    sf.context = {"subentry_id": "s_other"}
    hass.config_entries.async_update_subentry.side_effect = orig_update_subentry
    res2 = asyncio.run(sf.async_step_reconfigure({CONF_METER: "g3"}))
    assert res2 == {"type": "abort", "reason": "reconfigure_successful"}
    assert "g3" not in entry.data.get(CONF_GAS_METER_HISTORY_END, {})
    assert entry.data[CONF_GAS_METER_HISTORY_END] == {"g2": "2026-09-14"}


def test_gas_cutoff_switch_back_a_to_b_to_a(flow_module, monkeypatch):
    """Switching A -> B -> A sets cutoff for B, then sets cutoff for A so neither overwrites prior history."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        entry_id="entry1",
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={"s": _gas_sub("s", "g1", "33333", 1)},
    )
    hass = _wire_hass(entry)
    name_a = "33333 (PGBRSGH)"
    name_b = "44444 (PGBRSGH)"

    a_initial = [
        _gas_record(date(2026, 6, 15), date(2026, 7, 14), 8.0, name_a, cost=12.0),
        _gas_record(date(2026, 7, 15), date(2026, 8, 14), 10.0, name_a, cost=15.0),
    ]
    a_with_final = [
        *a_initial,
        _gas_record(date(2026, 8, 15), date(2026, 9, 14), 12.0, name_a, cost=18.0),
    ]
    b_records = [
        _gas_record(date(2026, 9, 10), date(2026, 9, 14), 1.0, name_b, cost=2.0),
        _gas_record(date(2026, 9, 15), date(2026, 10, 14), 25.0, name_b, cost=35.0),
    ]
    a_after_return = [
        *a_with_final,
        _gas_record(date(2026, 10, 15), date(2026, 11, 14), 15.0, name_a, cost=22.0),
    ]

    def _make_coord(gas_disc, series_map):
        c = PsegClient("MM_SID=1")
        c.discover_services = MagicMock(
            return_value=_services(electric=[_disc_elec("e1", "11111")], gas=gas_disc)
        )
        c.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
        c.fetch_gas_data = MagicMock(
            return_value={"records": [], "meter_series_data": series_map}
        )
        return PsegDataUpdateCoordinator(hass, c, dict(entry.data), config_entry=entry)

    # 1. Meter A stores 07-14 and 08-14
    c1 = _make_coord([_disc_gas("g1", "33333")], {name_a: a_initial})
    asyncio.run(c1._async_update_data())

    # 2. Auto switch A -> B where A has final period 09-14 newer than stored 08-14
    disc_b = [
        _disc_gas("g1", "33333", active=False, end_date="09/14/2026"),
        _disc_gas("g2", "44444", start_date="09/10/2026"),
    ]
    c2 = _make_coord(disc_b, {name_a: a_with_final, name_b: b_records})
    asyncio.run(c2._async_update_data())
    assert entry.data[CONF_GAS_METER_HISTORY_END] == {"g2": "2026-09-14"}
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == [
        ("07-14", 8.0, 8.0),
        ("08-14", 10.0, 18.0),
        ("09-14", 12.0, 30.0),
        ("10-14", 25.0, 55.0),
    ]

    # 3. Reload and switch back B -> A via manual reconfigure (A is active again)
    disc_both = [_disc_gas("g1", "33333"), _disc_gas("g2", "44444")]
    c3 = _make_coord(disc_both, {name_a: a_after_return, name_b: b_records})
    hass.data[DOMAIN]["entry1"] = c3
    c3.discovered_services = _services(electric=[_disc_elec("e1", "11111")], gas=disc_both)

    sf = flow_module.GasMeterSubentryFlow()
    sf.hass = hass
    sf.handler = ("entry1", SUBENTRY_TYPE_GAS_METER)
    sf.context = {"subentry_id": "s"}
    res = asyncio.run(sf.async_step_reconfigure({CONF_METER: "g1"}))
    assert res == {"type": "abort", "reason": "reconfigure_successful"}
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g1": 1}
    assert entry.data[CONF_GAS_METER_HISTORY_END] == {"g1": "2026-10-14"}

    # 4. Reload (new coordinator) and fetch A (which still has 07-14..09-14 plus new 11-14)
    c4 = _make_coord(disc_both, {name_a: a_after_return, name_b: b_records})
    asyncio.run(c4._async_update_data())

    expected_ccf = [
        ("07-14", 8.0, 8.0),
        ("08-14", 10.0, 18.0),
        ("09-14", 12.0, 30.0),
        ("10-14", 25.0, 55.0),
        ("11-14", 15.0, 70.0),
    ]
    expected_cost = [
        ("07-14", 12.0, 12.0),
        ("08-14", 15.0, 27.0),
        ("09-14", 18.0, 45.0),
        ("10-14", 35.0, 80.0),
        ("11-14", 22.0, 102.0),
    ]
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == expected_cost
    _assert_monotonic_sums(recorder, ("pseg:gas_consumption", "pseg:gas_energy", "pseg:gas_cost"))


def test_gas_cutoff_survives_remove_and_readd_of_replacement_meter(flow_module, monkeypatch):
    """Removing and re-adding a replacement meter keeps its cutoff on the parent entry."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        entry_id="entry1",
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={"s": _gas_sub("s", "g1", "33333", 1)},
    )
    hass = _wire_hass(entry)
    name_a = "33333 (PGBRSGH)"
    name_b = "44444 (PGBRSGH)"
    old_records = [
        _gas_record(date(2026, 7, 15), date(2026, 8, 14), 10.0, name_a, cost=15.0),
        _gas_record(date(2026, 8, 15), date(2026, 9, 14), 12.0, name_a, cost=18.0),
    ]
    new_records = [
        _gas_record(date(2026, 9, 10), date(2026, 9, 14), 1.0, name_b, cost=2.0),
        _gas_record(date(2026, 9, 15), date(2026, 10, 14), 25.0, name_b, cost=35.0),
    ]
    later_records = [
        *new_records,
        _gas_record(date(2026, 10, 15), date(2026, 11, 14), 14.0, name_b, cost=20.0),
    ]
    gas_switched = [
        _disc_gas("g1", "33333", active=False, end_date="09/14/2026"),
        _disc_gas("g2", "44444", start_date="09/10/2026"),
    ]

    def _make_coord(gas_disc, series_map):
        c = PsegClient("MM_SID=1")
        c.discover_services = MagicMock(
            return_value=_services(electric=[_disc_elec("e1", "11111")], gas=gas_disc)
        )
        c.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
        c.fetch_history_range = MagicMock(
            return_value={"Meter #11111 (RS)": [{"date": "2026-10-19", "kwh": 5.0, "cost": 1.0}]}
        )
        c.fetch_gas_data = MagicMock(
            return_value={"records": later_records, "meter_series_data": series_map}
        )
        coord = PsegDataUpdateCoordinator(hass, c, dict(entry.data), config_entry=entry)
        coord.async_set_updated_data = MagicMock()
        return coord

    # 1. Fetch A, then auto-switch A -> B
    c1 = _make_coord([_disc_gas("g1", "33333")], {name_a: old_records})
    asyncio.run(c1._async_update_data())
    c2 = _make_coord(gas_switched, {name_a: old_records, name_b: new_records})
    asyncio.run(c2._async_update_data())
    assert entry.data[CONF_GAS_METER_HISTORY_END] == {"g2": "2026-09-14"}

    # 2. Remove B's subentry -> cutoff stays on parent entry
    hass.config_entries.async_remove_subentry(entry, "s")
    assert c2.gas_subentries == []
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g2": 1}
    assert entry.data[CONF_GAS_METER_HISTORY_END] == {"g2": "2026-09-14"}

    # 3. Re-add B through GasMeterSubentryFlow -> gets slot 1 back and keeps cutoff
    hass.data[DOMAIN]["entry1"] = c2
    sf = flow_module.GasMeterSubentryFlow()
    sf.hass = hass
    sf.handler = ("entry1", SUBENTRY_TYPE_GAS_METER)
    added = asyncio.run(sf.async_step_user({CONF_METER: "g2"}))
    assert added["type"] == "create_entry"
    assert added["data"]["slot"] == 1
    assert entry.data[CONF_GAS_METER_HISTORY_END] == {"g2": "2026-09-14"}
    entry.subentries["s_readded"] = _gas_sub("s_readded", "g2", "44444", 1)

    # 4. Reload, fetch, and backfill: 09-14 stays A's 12.0 / $18.0!
    c3 = _make_coord(gas_switched, {name_b: later_records})
    asyncio.run(c3._async_update_data())
    asyncio.run(c3.async_backfill_history("2025-01-01", "2026-11-15", recompute_gas_cost=False))

    expected_ccf = [
        ("08-14", 10.0, 10.0),
        ("09-14", 12.0, 22.0),
        ("10-14", 25.0, 47.0),
        ("11-14", 14.0, 61.0),
    ]
    expected_cost = [
        ("08-14", 15.0, 15.0),
        ("09-14", 18.0, 33.0),
        ("10-14", 35.0, 68.0),
        ("11-14", 20.0, 88.0),
    ]
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == expected_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == expected_ccf
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == expected_cost
    _assert_monotonic_sums(recorder, ("pseg:gas_consumption", "pseg:gas_energy", "pseg:gas_cost"))


def test_gas_cutoff_recorder_failure_blocks_auto_and_manual_switch(flow_module, monkeypatch):
    """If the recorder can't be read, auto switch retries on next update and manual aborts unchanged."""
    recorder = FakeRecorder()
    issues = FakeIssueRegistry()
    _patch_runtime(monkeypatch, recorder, issues)

    entry = FakeEntry(
        entry_id="entry1",
        data={
            CONF_COOKIE: "MM_SID=1",
            CONF_GAS_METER_SLOTS: {"g1": 1},
            CONF_GAS_METER_NEXT_SLOT: 2,
        },
        subentries={"s": _gas_sub("s", "g1", "33333", 1)},
    )
    hass = _wire_hass(entry)
    name_a = "33333 (PGBRSGH)"
    name_b = "44444 (PGBRSGH)"
    old_records = [
        _gas_record(date(2026, 8, 15), date(2026, 9, 14), 12.0, name_a, cost=18.0),
    ]
    new_records = [
        _gas_record(date(2026, 9, 10), date(2026, 9, 14), 1.0, name_b, cost=2.0),
        _gas_record(date(2026, 9, 15), date(2026, 10, 14), 25.0, name_b, cost=35.0),
    ]

    client = PsegClient("MM_SID=1")
    client.discover_services = MagicMock(
        return_value=_services(
            electric=[_disc_elec("e1", "11111")],
            gas=[_disc_gas("g1", "33333")],
        )
    )
    client.fetch_energy_data = MagicMock(return_value=_electric_payload("11111"))
    client.fetch_gas_data = MagicMock(
        return_value={"records": old_records, "meter_series_data": {name_a: old_records}}
    )
    coord = PsegDataUpdateCoordinator(hass, client, dict(entry.data), config_entry=entry)
    hass.data[DOMAIN]["entry1"] = coord
    asyncio.run(coord._async_update_data())

    # Break recorder reads
    def _boom(*_args, **_kwargs):
        raise RuntimeError("recorder unavailable")

    monkeypatch.setattr(coordinator_module, "get_last_statistics", _boom)

    # 1. Manual reconfigure aborts cleanly with nothing changed (issues preserved too)
    gas_replaced_disc = [
        _disc_gas("g1", "33333", active=False, end_date="09/14/2026"),
        _disc_gas("g2", "44444", start_date="09/10/2026"),
    ]
    coord.discovered_services = _services(electric=[_disc_elec("e1", "11111")], gas=gas_replaced_disc)
    issues.create(hass, DOMAIN, gas_meter_replaced_issue_id("entry1", "s"))

    sf = flow_module.GasMeterSubentryFlow()
    sf.hass = hass
    sf.handler = ("entry1", SUBENTRY_TYPE_GAS_METER)
    sf.context = {"subentry_id": "s"}
    abort = asyncio.run(sf.async_step_reconfigure({CONF_METER: "g2"}))
    assert abort == {"type": "abort", "reason": "cannot_connect"}
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g1": 1}
    assert CONF_GAS_METER_HISTORY_END not in entry.data
    assert entry.subentries["s"].unique_id == "g1"
    assert (DOMAIN, gas_meter_replaced_issue_id("entry1", "s")) in issues.issues

    # 2. Automatic replacement does NOT switch while recorder fails
    issues.issues.clear()
    coord._last_discovery_attempt -= timedelta(hours=25)
    client.discover_services.return_value = _services(
        electric=[_disc_elec("e1", "11111")], gas=gas_replaced_disc
    )
    client.fetch_gas_data.return_value = {
        "records": new_records,
        "meter_series_data": {name_a: old_records, name_b: new_records},
    }
    asyncio.run(coord._async_update_data())
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g1": 1}
    assert CONF_GAS_METER_HISTORY_END not in entry.data
    assert entry.subentries["s"].unique_id == "g1"
    assert issues.issues == {}

    # 3. Recorder recovers -> next update (even within 24h) retries and switches cleanly!
    monkeypatch.setattr(coordinator_module, "get_last_statistics", recorder.get_last_statistics)
    asyncio.run(coord._async_update_data())
    assert entry.data[CONF_GAS_METER_SLOTS] == {"g2": 1}
    assert entry.data[CONF_GAS_METER_HISTORY_END] == {"g2": "2026-09-14"}
    assert entry.subentries["s"].unique_id == "g2"
    assert _sorted_stat_rows(recorder, "pseg:gas_consumption") == [
        ("09-14", 12.0, 12.0),
        ("10-14", 25.0, 37.0),
    ]
    assert _sorted_stat_rows(recorder, "pseg:gas_energy") == [
        ("09-14", 12.0, 12.0),
        ("10-14", 25.0, 37.0),
    ]
    assert _sorted_stat_rows(recorder, "pseg:gas_cost") == [
        ("09-14", 18.0, 18.0),
        ("10-14", 35.0, 53.0),
    ]
