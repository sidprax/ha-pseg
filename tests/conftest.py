"""Pytest fixtures and environment configuration."""

import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from types import MappingProxyType, SimpleNamespace
from unittest.mock import MagicMock


class FakeDataUpdateCoordinator:
    """Mock base class so coordinator subclasses behave as real instances."""
    def __init__(self, hass, logger, *, name=None, update_interval=None, **kwargs):
        self.hass = hass
        self.logger = logger
        self.name = name
        self.update_interval = update_interval
        self.data = None

    def __class_getitem__(cls, item):
        return cls

class FakeCoordinatorEntity:
    """Mock coordinator entity base for sensor tests."""
    def __init__(self, coordinator):
        self.coordinator = coordinator

    def __class_getitem__(cls, item):
        return cls

class FakeRestoreEntity:
    """Mock restore entity base for sensor tests."""

class FakeSensorEntity:
    """Mock sensor entity base for sensor tests."""

    @property
    def unique_id(self):
        return getattr(self, "_attr_unique_id", None)

class FakeDeviceInfo:
    """Mock Home Assistant device information."""
    def __init__(self, **kwargs):
        self.values = kwargs

# Stub Home Assistant packages if not installed in current environment
for mod in [
    "homeassistant",
    "homeassistant.components",
    "homeassistant.components.frontend",
    "homeassistant.components.persistent_notification",
    "homeassistant.components.sensor",
    "homeassistant.components.button",
    "homeassistant.components.recorder",
    "homeassistant.components.recorder.statistics",
    "homeassistant.components.recorder.models",
    "homeassistant.config_entries",
    "homeassistant.const",
    "homeassistant.core",
    "homeassistant.exceptions",
    "homeassistant.helpers",
    "homeassistant.helpers.entity",
    "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.entity_registry",
    "homeassistant.helpers.restore_state",
    "homeassistant.helpers.aiohttp_client",
    "homeassistant.helpers.config_validation",
    "homeassistant.helpers.device_registry",
    "homeassistant.helpers.dispatcher",
    "homeassistant.helpers.event",
    "homeassistant.helpers.issue_registry",
    "homeassistant.helpers.selector",
    "homeassistant.helpers.typing",
    "homeassistant.helpers.update_coordinator",
    "homeassistant.util",
    "homeassistant.util.dt",
]:
    if mod not in sys.modules:
        m = MagicMock()
        m.__path__ = []
        sys.modules[mod] = m

class FakeClientError(Exception):
    """Mock aiohttp.ClientError base class."""

class FakeClientConnectorError(FakeClientError):
    """Mock aiohttp.ClientConnectorError so exceptions derive from BaseException."""
    def __init__(self, connection_key=None, os_error=None, *args, **kwargs):
        self.os_error = os_error
        super().__init__(os_error, *args)

if "aiohttp" not in sys.modules:
    aio = MagicMock()
    aio.ClientError = FakeClientError
    aio.ClientConnectorError = FakeClientConnectorError
    sys.modules["aiohttp"] = aio
else:
    aio = sys.modules["aiohttp"]
    aio.ClientError = FakeClientError
    aio.ClientConnectorError = FakeClientConnectorError

class FakeHomeAssistantError(Exception):
    """Mock HomeAssistantError deriving from Exception."""

class FakeConfigEntryAuthFailed(FakeHomeAssistantError):
    """Mock ConfigEntryAuthFailed deriving from HomeAssistantError."""

class FakeUpdateFailed(FakeHomeAssistantError):
    """Mock UpdateFailed deriving from HomeAssistantError."""

# Wire package hierarchy so submodule imports resolve to their configured stubs
sys.modules["homeassistant"].util = sys.modules["homeassistant.util"]
sys.modules["homeassistant.util"].dt = sys.modules["homeassistant.util.dt"]
sys.modules["homeassistant"].helpers = sys.modules["homeassistant.helpers"]
sys.modules["homeassistant"].helpers.aiohttp_client = sys.modules["homeassistant.helpers.aiohttp_client"]
sys.modules["homeassistant"].helpers.update_coordinator = sys.modules["homeassistant.helpers.update_coordinator"]
sys.modules["homeassistant"].components = sys.modules["homeassistant.components"]
sys.modules["homeassistant.components"].persistent_notification = sys.modules["homeassistant.components.persistent_notification"]
sys.modules["homeassistant"].exceptions = sys.modules["homeassistant.exceptions"]

# Configure specific stubs
class FakeConfigFlow:
    """Mock ConfigFlow base class."""

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()


class FakeOptionsFlow:
    """Mock OptionsFlow base class."""


class FakeOptionsFlowWithReload(FakeOptionsFlow):
    """Mock OptionsFlowWithReload deriving from OptionsFlow."""


class FakeConfigSubentryFlow:
    """Mock ConfigSubentryFlow base class."""


class FakeConfigEntryChange(str, Enum):
    """Mock ConfigEntryChange enum."""

    ADDED = "added"
    REMOVED = "removed"
    UPDATED = "updated"


class FakeConfigEntryState(Enum):
    """Mock ConfigEntryState enum."""

    LOADED = "loaded"
    NOT_LOADED = "not_loaded"
    SETUP_ERROR = "setup_error"
    SETUP_RETRY = "setup_retry"
    SETUP_IN_PROGRESS = "setup_in_progress"
    UNLOAD_IN_PROGRESS = "unload_in_progress"


@dataclass(frozen=True, kw_only=True)
class FakeConfigSubentry:
    """Mock ConfigSubentry matching Home Assistant's dataclass."""

    data: MappingProxyType
    subentry_type: str
    title: str
    unique_id: str | None = None
    subentry_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def __post_init__(self):
        if not isinstance(self.data, MappingProxyType):
            object.__setattr__(self, "data", MappingProxyType(dict(self.data)))


config_entries_mod = sys.modules["homeassistant.config_entries"]
sys.modules["homeassistant"].config_entries = config_entries_mod
config_entries_mod.ConfigFlow = FakeConfigFlow
config_entries_mod.OptionsFlow = FakeOptionsFlow
config_entries_mod.OptionsFlowWithReload = FakeOptionsFlowWithReload
config_entries_mod.ConfigSubentryFlow = FakeConfigSubentryFlow
config_entries_mod.ConfigSubentry = FakeConfigSubentry
config_entries_mod.ConfigSubentryData = dict
config_entries_mod.ConfigEntryChange = FakeConfigEntryChange
config_entries_mod.ConfigEntryState = FakeConfigEntryState
config_entries_mod.SIGNAL_CONFIG_ENTRY_CHANGED = "config_entry_changed"

sys.modules["homeassistant.helpers"].device_registry = sys.modules["homeassistant.helpers.device_registry"]
sys.modules["homeassistant.helpers"].dispatcher = sys.modules["homeassistant.helpers.dispatcher"]
sys.modules["homeassistant.helpers"].issue_registry = sys.modules["homeassistant.helpers.issue_registry"]
sys.modules["homeassistant.helpers"].selector = sys.modules["homeassistant.helpers.selector"]

ir_mod = sys.modules["homeassistant.helpers.issue_registry"]
ir_mod.IssueSeverity = SimpleNamespace(WARNING="warning", ERROR="error", CRITICAL="critical")
ir_mod.async_create_issue = MagicMock()
ir_mod.async_delete_issue = MagicMock()

sys.modules["homeassistant.core"].callback = lambda func: func

selector_mod = sys.modules["homeassistant.helpers.selector"]
selector_mod.SelectOptionDict = lambda **kw: dict(kw)
selector_mod.SelectSelectorMode = SimpleNamespace(DROPDOWN="dropdown", LIST="list")
selector_mod.SelectSelectorConfig = lambda **kw: SimpleNamespace(**kw)
selector_mod.SelectSelector = lambda config: SimpleNamespace(config=config)

if "homeassistant.components.diagnostics" not in sys.modules:
    import types as _types

    _REDACTED = "**REDACTED**"

    def _redact(data, to_redact):
        if not isinstance(data, (dict, list)):
            return data
        if isinstance(data, list):
            return [_redact(item, to_redact) for item in data]
        redacted = {**data}
        for key, value in redacted.items():
            if value is None:
                continue
            if isinstance(value, str) and not value:
                continue
            if key in to_redact:
                redacted[key] = _REDACTED
            elif isinstance(value, dict):
                redacted[key] = _redact(value, to_redact)
            elif isinstance(value, list):
                redacted[key] = [_redact(item, to_redact) for item in value]
        return redacted

    _diag_mod = _types.ModuleType("homeassistant.components.diagnostics")
    _diag_mod.REDACTED = _REDACTED
    _diag_mod.async_redact_data = _redact
    sys.modules["homeassistant.components.diagnostics"] = _diag_mod

exc_mod = sys.modules["homeassistant.exceptions"]
exc_mod.HomeAssistantError = FakeHomeAssistantError
exc_mod.ConfigEntryAuthFailed = FakeConfigEntryAuthFailed

coord_mod = sys.modules["homeassistant.helpers.update_coordinator"]
coord_mod.DataUpdateCoordinator = FakeDataUpdateCoordinator
coord_mod.CoordinatorEntity = FakeCoordinatorEntity
coord_mod.UpdateFailed = FakeUpdateFailed
sys.modules["homeassistant.helpers.entity"].DeviceInfo = FakeDeviceInfo
sys.modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
sys.modules["homeassistant.helpers.entity_registry"].async_get = MagicMock()
sys.modules["homeassistant.helpers.restore_state"].RestoreEntity = FakeRestoreEntity
sensor_mod = sys.modules["homeassistant.components.sensor"]
sensor_mod.SensorDeviceClass = SimpleNamespace(
    ENERGY="energy", GAS="gas", MONETARY="monetary", TEMPERATURE="temperature",
    TIMESTAMP="timestamp",
)
sensor_mod.SensorStateClass = SimpleNamespace(MEASUREMENT="measurement")
sensor_mod.SensorEntity = FakeSensorEntity
const_mod = sys.modules["homeassistant.const"]
const_mod.UnitOfEnergy = SimpleNamespace(KILO_WATT_HOUR="kWh")
const_mod.UnitOfTemperature = SimpleNamespace(FAHRENHEIT="\u00b0F")
const_mod.UnitOfVolume = SimpleNamespace(CENTUM_CUBIC_FEET="CCF")

dt_mod = sys.modules["homeassistant.util.dt"]
dt_mod.utcnow = MagicMock(side_effect=lambda: datetime.now(UTC))
dt_mod.now = MagicMock(side_effect=lambda: datetime.now(UTC))
dt_mod.as_utc = MagicMock(side_effect=lambda d: d)
dt_mod.get_time_zone = MagicMock()
dt_mod.UTC = UTC
