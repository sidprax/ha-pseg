"""Tests for the re-authentication menu and Direct MyMeter prefill."""

import asyncio
import importlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.pseg.const import (
    CONF_COOKIE,
    CONF_METER,
    CONF_MFA_CODE,
    CONF_PASSWORD,
    CONF_USERNAME,
    DOMAIN,
)
from tests.conftest import FakeOptionsFlowWithReload


class _Marker:
    def __init__(self, key, default=None):
        self.key = key
        self._default = default

    def default(self):
        return self._default


class _FakeVol:
    """Minimal voluptuous stand-in; the real package is not installed."""

    class Schema:
        def __init__(self, schema):
            self.schema = schema

    Required = _Marker
    Optional = _Marker

    @staticmethod
    def In(values):
        return values

    @staticmethod
    def Coerce(value):
        return value


class _FakeConfigFlow:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()


@pytest.fixture
def config_flow(monkeypatch):
    """Import config_flow with a real base class and a fake voluptuous."""
    config_entries = MagicMock()
    config_entries.ConfigFlow = _FakeConfigFlow
    config_entries.OptionsFlowWithReload = FakeOptionsFlowWithReload
    monkeypatch.setitem(sys.modules, "voluptuous", _FakeVol)
    monkeypatch.setitem(sys.modules, "homeassistant.config_entries", config_entries)
    monkeypatch.setattr(
        sys.modules["homeassistant"], "config_entries", config_entries, raising=False
    )
    monkeypatch.setitem(sys.modules, "homeassistant.data_entry_flow", MagicMock())
    sys.modules.pop("custom_components.pseg.config_flow", None)
    module = importlib.import_module("custom_components.pseg.config_flow")
    yield module
    sys.modules.pop("custom_components.pseg.config_flow", None)


def _make_flow(config_flow, entry_data):
    flow = config_flow.PsegConfigFlow()
    entry = SimpleNamespace(data=entry_data, options={}, entry_id="abc")
    flow.hass = MagicMock()
    flow.hass.data = {}
    flow.hass.config_entries.async_get_entry.return_value = entry
    flow.context = {"entry_id": "abc"}
    flow._reauth_entry = entry
    flow.async_show_menu = MagicMock(side_effect=lambda **kw: kw)
    flow.async_show_form = MagicMock(side_effect=lambda **kw: kw)
    return flow


@pytest.mark.parametrize("detected", ["http://addon:8000", None])
def test_reauth_menu_options(config_flow, detected):
    flow = _make_flow(config_flow, {CONF_USERNAME: "user"})
    flow._async_detect_auth_server = AsyncMock(return_value=detected)
    result = asyncio.run(flow.async_step_reauth({}))
    if detected:
        assert result["menu_options"] == [
            "automated_mymeter",
            "reauth_confirm",
            "cookie_mymeter",
            "cookie_okta",
        ]
    else:
        assert result["menu_options"] == ["cookie_mymeter", "cookie_okta"]


def test_automated_mymeter_prefills_reauth_username(config_flow):
    flow = _make_flow(config_flow, {CONF_USERNAME: "stored@example.com"})
    result = asyncio.run(flow.async_step_automated_mymeter())
    key = next(k for k in result["data_schema"].schema if k.key == CONF_USERNAME)
    assert key.default() == "stored@example.com"


def _services():
    return [
        {"label": "Electric", "meters": [
            {"meter_number": "123", "active": True, "rate_code": "RS"},
            {"meter_number": "123g", "active": True, "rate_code": None},
            {"meter_number": "old", "active": False},
        ]},
        {"label": "Natural Gas", "meters": [
            {"meter_number": "gas", "active": True}
        ]},
    ]


def _schema_field(result, name):
    return next(
        (key, value) for key, value in result["data_schema"].schema.items()
        if key.key == name
    )


def test_cookie_setup_shows_active_meters_and_saves_choice(config_flow, monkeypatch):
    flow = _make_flow(config_flow, {})
    flow._reauth_entry = None
    client = MagicMock()
    client.discover_services.return_value = _services()
    monkeypatch.setattr(config_flow, "PsegClient", lambda *args, **kwargs: client)

    async def execute(func):
        return func()

    flow.hass.async_add_executor_job = execute
    flow.async_create_entry = MagicMock(side_effect=lambda **kw: kw)
    result = asyncio.run(
        flow._async_validate_and_create_cookie_entry("a=b", "cookie")
    )
    assert result["step_id"] == "meter"
    marker, selector = _schema_field(result, CONF_METER)
    assert marker.default() == "auto"
    assert selector["options"] == [
        {"value": "auto", "label": "Automatic: The meter with usage (recommended)"},
        {"value": "123", "label": "Meter #123 (RS)"},
        {"value": "123g", "label": "Meter #123g"},
    ]
    result = asyncio.run(flow.async_step_meter({CONF_METER: "123g"}))
    assert result["options"] == {CONF_METER: "123g"}
    assert result["data"][CONF_COOKIE] == "a=b"


@pytest.mark.parametrize("discovery", ["single", "failure", "empty"])
def test_setup_skips_meter_when_discovery_unavailable(
    config_flow, monkeypatch, discovery
):
    flow = _make_flow(config_flow, {})
    flow._reauth_entry = None
    client = MagicMock()
    if discovery == "failure":
        client.discover_services.side_effect = config_flow.PsegConnectionError(
            "offline"
        )
    else:
        meters = _services()[0]["meters"][:1] if discovery == "single" else []
        client.discover_services.return_value = [
            {"label": "Electric", "meters": meters}
        ]
    monkeypatch.setattr(config_flow, "PsegClient", lambda *args, **kwargs: client)

    async def execute(func):
        return func()

    flow.hass.async_add_executor_job = execute
    flow.async_create_entry = MagicMock(side_effect=lambda **kw: kw)
    result = asyncio.run(flow._async_finish_sign_in("test", {CONF_COOKIE: "a=b"}))
    assert result["options"] == {CONF_METER: "auto"}


def test_reconfigure_and_reauth_handle_meter_differently(config_flow, monkeypatch):
    flow = _make_flow(config_flow, {CONF_COOKIE: "old"})
    flow._reauth_entry.options = {CONF_METER: "123g", "other": 1}
    flow.context["source"] = "reconfigure"
    client = MagicMock()
    client.discover_services.return_value = _services()
    monkeypatch.setattr(config_flow, "PsegClient", lambda *args, **kwargs: client)

    async def execute(func):
        return func()

    flow.hass.async_add_executor_job = execute
    flow.async_update_reload_and_abort = MagicMock(return_value={"type": "abort"})
    result = asyncio.run(flow._async_finish_sign_in("", {CONF_COOKIE: "new"}))
    assert result["step_id"] == "meter"
    assert _schema_field(result, CONF_METER)[0].default() == "123g"
    asyncio.run(flow.async_step_meter({CONF_METER: "123"}))
    flow.hass.config_entries.async_update_entry.assert_called_once_with(
        flow._reauth_entry, options={CONF_METER: "123", "other": 1}
    )
    flow.async_update_reload_and_abort.assert_called_once_with(
        flow._reauth_entry, data={CONF_COOKIE: "new"}
    )
    flow.context["source"] = "reauth"
    client.discover_services.reset_mock()
    result = asyncio.run(flow._async_finish_sign_in("", {CONF_COOKIE: "new"}))
    assert result == {"type": "abort"}
    client.discover_services.assert_not_called()


def test_reconfigure_keeps_stored_meter_without_choice(config_flow, monkeypatch):
    flow = _make_flow(config_flow, {CONF_COOKIE: "old"})
    flow._reauth_entry.options = {CONF_METER: "123g"}
    flow.context["source"] = "reconfigure"
    client = MagicMock()
    client.discover_services.side_effect = config_flow.PsegConnectionError("offline")
    monkeypatch.setattr(config_flow, "PsegClient", lambda *args, **kwargs: client)

    async def execute(func):
        return func()

    flow.hass.async_add_executor_job = execute
    flow.async_update_reload_and_abort = MagicMock(return_value={"type": "abort"})
    result = asyncio.run(flow._async_finish_sign_in("", {CONF_COOKIE: "new"}))
    assert result == {"type": "abort"}
    flow.hass.config_entries.async_update_entry.assert_not_called()
    flow.async_update_reload_and_abort.assert_called_once_with(
        flow._reauth_entry, data={CONF_COOKIE: "new"}
    )


def test_reconfigure_discovery_holds_portal_lock(config_flow, monkeypatch):
    flow = _make_flow(config_flow, {CONF_COOKIE: "old"})
    flow.context["source"] = "reconfigure"
    lock_seen = []

    async def run():
        lock = asyncio.Lock()
        flow.hass.data = {DOMAIN: {"abc": SimpleNamespace(_portal_lock=lock)}}
        client = MagicMock()

        def discover():
            lock_seen.append(lock.locked())
            return _services()

        client.discover_services.side_effect = discover
        monkeypatch.setattr(
            config_flow, "PsegClient", lambda *args, **kwargs: client
        )

        async def execute(func):
            return func()

        flow.hass.async_add_executor_job = execute
        return await flow._async_finish_sign_in("", {CONF_COOKIE: "new"})

    result = asyncio.run(run())
    assert result["step_id"] == "meter"
    assert lock_seen == [True]


@pytest.mark.parametrize("step", ["automated_mymeter", "automated_okta", "mfa"])
def test_automated_sign_in_paths_reach_meter_discovery(
    config_flow, monkeypatch, step
):
    flow = _make_flow(config_flow, {})
    flow._reauth_entry = None
    flow.context.update({"username": "user", "password": "pass"})
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = MagicMock()
    response = MagicMock(status=200)
    response.json = AsyncMock(return_value={"success": True, "cookies": "a=b"})
    request = MagicMock()
    request.__aenter__ = AsyncMock(return_value=response)
    request.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.post.return_value = request
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda hass: session)
    flow._async_finish_sign_in = AsyncMock(return_value={"step_id": "meter"})
    user_input = (
        {CONF_MFA_CODE: "123456"} if step == "mfa"
        else {CONF_USERNAME: "user", CONF_PASSWORD: "pass"}
    )
    result = asyncio.run(getattr(flow, f"async_step_{step}")(user_input))
    assert result == {"step_id": "meter"}
    assert flow._async_finish_sign_in.await_args.args[1][CONF_COOKIE] == "a=b"


@pytest.mark.parametrize("count", [0, 1, 2])
def test_options_meter_field_and_save(config_flow, count):
    handler = config_flow.PsegOptionsFlowHandler()
    handler.config_entry = SimpleNamespace(
        data={}, options={CONF_METER: "123g"}, entry_id="entry"
    )
    handler.hass = MagicMock()
    services = _services()
    services[0]["meters"] = services[0]["meters"][:count]
    coordinator = SimpleNamespace(
        discovered_services=services, data={"meter": "Meter #123 (RS)"}
    )
    handler.hass.data = {DOMAIN: {"entry": coordinator}}
    handler.async_show_form = MagicMock(side_effect=lambda **kw: kw)
    handler.async_create_entry = MagicMock(side_effect=lambda **kw: kw)
    result = asyncio.run(handler.async_step_init())
    fields = {
        key.key: (key, value) for key, value in result["data_schema"].schema.items()
    }
    assert (CONF_METER in fields) == (count == 2)
    if count == 2:
        assert fields[CONF_METER][0].default() == "123g"
        # A manual choice is polled, so it is not shown as the automatic pick.
        assert fields[CONF_METER][1]["options"][0]["label"] == (
            "Automatic: The meter with usage (recommended)"
        )
        handler.config_entry.options = {CONF_METER: "auto"}
        auto_result = asyncio.run(handler.async_step_init())
        auto_field = next(
            value for key, value in auto_result["data_schema"].schema.items()
            if key.key == CONF_METER
        )
        assert auto_field["options"][0]["label"] == (
            "Automatic, currently Meter #123 (RS)"
        )
        handler.config_entry.options = {CONF_METER: "123g"}
    result = asyncio.run(
        handler.async_step_init({CONF_METER: "123"} if count == 2 else {})
    )
    assert result["data"][CONF_METER] == ("123" if count == 2 else "123g")
