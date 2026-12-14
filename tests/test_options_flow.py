"""Tests for the options flow reload behavior."""

import importlib
import sys
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def config_flow(monkeypatch):
    """Import config_flow with a fake voluptuous."""
    monkeypatch.setitem(sys.modules, "voluptuous", MagicMock())
    monkeypatch.setitem(sys.modules, "homeassistant.data_entry_flow", MagicMock())
    sys.modules.pop("custom_components.pseg.config_flow", None)
    module = importlib.import_module("custom_components.pseg.config_flow")
    yield module
    sys.modules.pop("custom_components.pseg.config_flow", None)


def test_options_flow_inherits_reload_handler(config_flow):
    """The options flow uses Home Assistant's reload handler."""
    base = sys.modules["homeassistant.config_entries"].OptionsFlowWithReload
    assert issubclass(config_flow.PsegOptionsFlowHandler, base)


def test_no_update_listener_helper():
    """The module no longer exposes the old update listener."""
    pseg = importlib.import_module("custom_components.pseg")
    assert not hasattr(pseg, "async_reload_entry")


def test_options_flow_normalizes_gas_rate(config_flow):
    """Positive gas_rate is kept; non-positive or non-finite values normalize to None."""
    import asyncio

    from custom_components.pseg.const import CONF_GAS_RATE

    def submit(gas_rate):
        handler = config_flow.PsegOptionsFlowHandler()
        handler.config_entry = MagicMock(data={}, options={})
        handler.async_create_entry = MagicMock(side_effect=lambda title, data: data)
        return asyncio.run(handler.async_step_init({CONF_GAS_RATE: gas_rate}))

    assert submit(1.45)[CONF_GAS_RATE] == 1.45
    assert submit(0)[CONF_GAS_RATE] is None
    assert submit(-2.0)[CONF_GAS_RATE] is None
    assert submit("bad")[CONF_GAS_RATE] is None
    assert submit(float("nan"))[CONF_GAS_RATE] is None


def test_options_flow_normalizes_gas_monthly_charge(config_flow):
    """Positive gas_monthly_charge is kept; non-positive or invalid values normalize to None."""
    import asyncio

    from custom_components.pseg.const import CONF_GAS_MONTHLY_CHARGE

    def submit(val):
        handler = config_flow.PsegOptionsFlowHandler()
        handler.config_entry = MagicMock(data={}, options={})
        handler.async_create_entry = MagicMock(side_effect=lambda title, data: data)
        return asyncio.run(handler.async_step_init({CONF_GAS_MONTHLY_CHARGE: val}))

    assert submit(8.05)[CONF_GAS_MONTHLY_CHARGE] == 8.05
    assert submit(0)[CONF_GAS_MONTHLY_CHARGE] is None
    assert submit(-3.0)[CONF_GAS_MONTHLY_CHARGE] is None
    assert submit("bad")[CONF_GAS_MONTHLY_CHARGE] is None
