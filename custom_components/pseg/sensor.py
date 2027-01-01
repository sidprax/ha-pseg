"""Sensors for the PSE&G Energy integration."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import logging
import math
from typing import Any, Dict, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import UnitOfEnergy, UnitOfTemperature, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_DAYS_USED_FOR_RATE,
    ATTR_HISTORY_14D,
    ATTR_IS_EXACT_PORTAL_COST,
    ATTR_LATEST_COST,
    ATTR_LATEST_DATE,
    ATTR_METER,
    ATTR_PREVIOUS_COST,
    ATTR_PREVIOUS_DATE,
    ATTR_PREVIOUS_KWH,
    ATTR_RATE_7D_AVG,
    ATTR_RATE_APPLIED,
    ATTR_RATE_SOURCE,
    ATTR_TEMPERATURE_AVG,
    ATTR_TEMPERATURE_HIGH,
    ATTR_TEMPERATURE_LOW,
    CONF_ELECTRIC_METER_SLOTS,
    CONF_GAS_METER_SLOTS,
    DOMAIN,
    GAS_THERM_PORTALS,
)
from .coordinator import PsegDataUpdateCoordinator, gas_energy_unit
from .gas import billing_period_days, calculate_gas_cost
from .meters import slot_name_suffix, slot_suffix

_LOGGER = logging.getLogger(__name__)


def _meter_device_info(
    entry: ConfigEntry, slot: int, meter_number: str | None, *, gas: bool = False
) -> dict[str, Any]:
    """Return the device details of one electric or gas meter."""
    id_prefix = "gas_meter" if gas else "meter"
    name_prefix = "MyMeter Gas" if gas else "MyMeter"
    return {
        "identifiers": {(DOMAIN, f"{entry.entry_id}_{id_prefix}_{slot}")},
        "name": f"{name_prefix}{slot_name_suffix(slot)}",
        "manufacturer": "Public Service Enterprise Group",
        "model": "Smart AMI Meter",
        "serial_number": meter_number,
    }


def _async_register_meter_devices(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentries: list[ConfigSubentry],
    *,
    gas: bool = False,
) -> None:
    """Register the meter devices and link them to the account device."""
    dev_reg = dr.async_get(hass)
    account = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name="PSE&G",
        manufacturer="Public Service Enterprise Group",
        model="Smart AMI Meter",
    )
    known = {
        identifier
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
        for identifier in device.identifiers
    }
    for subentry in subentries:
        slot = int(subentry.data["slot"])
        info = _meter_device_info(entry, slot, subentry.data["meter_number"], gas=gas)
        is_new = known.isdisjoint(info["identifiers"])
        device = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            config_subentry_id=subentry.subentry_id,
            **info,
        )
        changes: dict[str, Any] = {}
        if device.via_device_id != account.id:
            changes["via_device_id"] = account.id
        # The first meter's entities come from the account device: Keep its area.
        if is_new and slot == 1 and account.area_id and not device.area_id:
            changes["area_id"] = account.area_id
        if changes:
            dev_reg.async_update_device(device.id, **changes)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up PSE&G sensor entries."""
    coordinator: PsegDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Automated migration for entity unique IDs and entity IDs from legacy naming
    try:
        ent_reg = er.async_get(hass)
        migrations = [
            ("electricity_yesterday", "electricity_consumption", "sensor.pseg_electricity_consumption"),
            ("electricity_cost_yesterday", "electricity_cost", "sensor.pseg_electricity_cost"),
            ("outdoor_temperature_yesterday", "outdoor_temperature", "sensor.pseg_outdoor_temperature"),
            ("electricity_meter_id", "meter_id", "sensor.pseg_meter_id"),
            ("electricity_latest_date", "latest_reading_date", "sensor.pseg_latest_reading_date"),
        ]
        for old_suffix, new_suffix, target_entity_id in migrations:
            old_uid = f"{entry.entry_id}_{old_suffix}"
            new_uid = f"{entry.entry_id}_{new_suffix}"
            old_ent_id = ent_reg.async_get_entity_id("sensor", DOMAIN, old_uid)
            if old_ent_id:
                _LOGGER.info(
                    "Migrating entity %s (UID: %s) -> (UID: %s, Entity ID: %s)",
                    old_ent_id,
                    old_uid,
                    new_uid,
                    target_entity_id,
                )
                ent_reg.async_update_entity(
                    old_ent_id,
                    new_unique_id=new_uid,
                    new_entity_id=target_entity_id,
                )
    except Exception as err:
        _LOGGER.warning("Could not run entity registry migration: %s", err)

    entry_data = getattr(entry, "data", None)
    is_migrated = isinstance(entry_data, Mapping) and CONF_ELECTRIC_METER_SLOTS in entry_data
    is_gas_migrated = isinstance(entry_data, Mapping) and CONF_GAS_METER_SLOTS in entry_data

    entities: list[PsegBaseSensor] = []
    if not is_migrated:
        entities.extend([
            PsegElectricityConsumptionSensor(coordinator, entry),
            PsegElectricityCostSensor(coordinator, entry),
            PsegElectricityMeterSensor(coordinator, entry),
            PsegElectricityLatestDateSensor(coordinator, entry),
        ])

    entities.extend([
        PsegTemperatureSensor(coordinator, entry),
        PsegNextUpdateSensor(coordinator, entry),
        PsegConnectionStatusSensor(coordinator, entry),
    ])
    gas_consumption_added = False
    gas_energy_added = False
    gas_cost_added = False
    if not is_gas_migrated and coordinator.has_gas_service:
        entities.append(PsegGasConsumptionSensor(coordinator, entry))
        gas_consumption_added = True
        if coordinator.has_gas_energy:
            entities.append(PsegGasEnergySensor(coordinator, entry))
            gas_energy_added = True
        if coordinator.has_gas_cost:
            entities.append(PsegGasCostSensor(coordinator, entry))
            gas_cost_added = True

    if is_migrated:
        _async_register_meter_devices(hass, entry, coordinator.electric_subentries)
    if is_gas_migrated:
        _async_register_meter_devices(hass, entry, coordinator.gas_subentries, gas=True)

    async_add_entities(entities)

    if is_migrated:
        for subentry in coordinator.electric_subentries:
            internal_id = subentry.data["internal_id"]
            meter_number = subentry.data["meter_number"]
            slot = int(subentry.data["slot"])
            meter_entities: list[PsegBaseSensor] = [
                PsegElectricityConsumptionSensor(
                    coordinator,
                    entry,
                    internal_id=internal_id,
                    meter_number=meter_number,
                    slot=slot,
                ),
                PsegElectricityCostSensor(
                    coordinator,
                    entry,
                    internal_id=internal_id,
                    meter_number=meter_number,
                    slot=slot,
                ),
                PsegElectricityMeterSensor(
                    coordinator,
                    entry,
                    internal_id=internal_id,
                    meter_number=meter_number,
                    slot=slot,
                ),
                PsegElectricityLatestDateSensor(
                    coordinator,
                    entry,
                    internal_id=internal_id,
                    meter_number=meter_number,
                    slot=slot,
                ),
            ]
            async_add_entities(meter_entities, config_subentry_id=subentry.subentry_id)

    gas_cost_added_subentries: set[str] = set()
    if is_gas_migrated:
        is_therm_portal = coordinator.client.base_url in GAS_THERM_PORTALS
        for subentry in coordinator.gas_subentries:
            internal_id = subentry.data["internal_id"]
            meter_number = subentry.data["meter_number"]
            slot = int(subentry.data["slot"])
            gas_entities: list[PsegBaseSensor] = [
                PsegGasConsumptionSensor(
                    coordinator,
                    entry,
                    internal_id=internal_id,
                    meter_number=meter_number,
                    slot=slot,
                ),
            ]
            if is_therm_portal:
                gas_entities.append(
                    PsegGasEnergySensor(
                        coordinator,
                        entry,
                        internal_id=internal_id,
                        meter_number=meter_number,
                        slot=slot,
                    )
                )
            if coordinator.has_gas_cost_for_meter(internal_id):
                gas_cost_added_subentries.add(subentry.subentry_id)
                gas_entities.append(
                    PsegGasCostSensor(
                        coordinator,
                        entry,
                        internal_id=internal_id,
                        meter_number=meter_number,
                        slot=slot,
                    )
                )
            async_add_entities(gas_entities, config_subentry_id=subentry.subentry_id)

    def _add_gas_sensor() -> None:
        nonlocal gas_consumption_added, gas_energy_added, gas_cost_added
        if is_gas_migrated:
            for subentry in coordinator.gas_subentries:
                if subentry.subentry_id in gas_cost_added_subentries:
                    continue
                internal_id = subentry.data["internal_id"]
                if coordinator.has_gas_cost_for_meter(internal_id):
                    gas_cost_added_subentries.add(subentry.subentry_id)
                    async_add_entities(
                        [
                            PsegGasCostSensor(
                                coordinator,
                                entry,
                                internal_id=internal_id,
                                meter_number=subentry.data["meter_number"],
                                slot=int(subentry.data["slot"]),
                            )
                        ],
                        config_subentry_id=subentry.subentry_id,
                    )
            return
        if coordinator.is_gas_migrated:
            return
        new_entities: list[PsegBaseSensor] = []
        if not gas_consumption_added and coordinator.has_gas_service:
            gas_consumption_added = True
            new_entities.append(PsegGasConsumptionSensor(coordinator, entry))
        if not gas_energy_added and coordinator.has_gas_energy:
            gas_energy_added = True
            new_entities.append(PsegGasEnergySensor(coordinator, entry))
        if not gas_cost_added and coordinator.has_gas_service and coordinator.has_gas_cost:
            gas_cost_added = True
            new_entities.append(PsegGasCostSensor(coordinator, entry))
        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(coordinator.async_add_listener(_add_gas_sensor))


class PsegBaseSensor(CoordinatorEntity[PsegDataUpdateCoordinator], RestoreEntity, SensorEntity):
    """Base sensor for PSE&G integration with state restoration support."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        key: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entry = entry
        self._key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="PSE&G",
            manufacturer="Public Service Enterprise Group",
            model="Smart AMI Meter",
        )
        self.entity_id = f"sensor.pseg_{key}"
        self._restored_state = None

    async def async_added_to_hass(self) -> None:
        """Handle entity added to Home Assistant."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state and last_state.state not in ("unknown", "unavailable"):
            self._restored_state = last_state

    @property
    def available(self) -> bool:
        """Return True if data exists or has previously been loaded.
        Prevents full entity blackout across Home Assistant during session expiration or reauth.
        """
        return self._data is not None or self._restored_state is not None

    @property
    def _data(self) -> Optional[Dict[str, Any]]:
        """Return coordinator data, falling back to cached last valid data."""
        return self.coordinator.data or getattr(self.coordinator, "_last_valid_data", None)


class PsegElectricMeterSensor(PsegBaseSensor):
    """Base sensor for a single electric meter (legacy account-level or subentry-scoped)."""

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        key: str,
        *,
        internal_id: str | None = None,
        meter_number: str | None = None,
        slot: int | None = None,
    ) -> None:
        """Initialize an electric meter sensor."""
        super().__init__(coordinator, entry, key)
        self._meter_internal_id = internal_id
        self._meter_number = meter_number
        self._slot = slot
        if slot is not None:
            suffix = slot_suffix(slot)
            self._attr_unique_id = f"{entry.entry_id}_{key}{suffix}"
            self.entity_id = f"sensor.pseg_{key}{suffix}"
            self._attr_device_info = DeviceInfo(**_meter_device_info(entry, slot, meter_number))

    @property
    def _data(self) -> dict[str, Any] | None:
        """Return this meter's data when subentry-scoped, else legacy top-level data."""
        root = super()._data
        if self._meter_internal_id is None:
            return root
        if not isinstance(root, Mapping):
            return None
        meters = root.get("meters")
        if isinstance(meters, Mapping):
            meter_data = meters.get(self._meter_internal_id)
            if isinstance(meter_data, Mapping):
                return meter_data
        return None


class PsegConnectionStatusSensor(PsegBaseSensor):
    """Sensor for integration connection and authentication status."""

    _attr_name = "Connection Status"

    def __init__(self, coordinator: PsegDataUpdateCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "connection_status")

    @property
    def available(self) -> bool:
        """Status sensor is always available."""
        return True

    @property
    def native_value(self) -> str:
        """Return connection status: connected, auth_required, or error."""
        return self.coordinator.status

    @property
    def icon(self) -> str:
        if self.coordinator.status == "connected":
            return "mdi:check-circle"
        if self.coordinator.status == "auth_required":
            return "mdi:alert-circle"
        return "mdi:alert-octagon"

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return {
            "auth_required": self.coordinator.auth_required,
            "last_successful_update": self.coordinator.last_successful_update,
        }


class PsegElectricityConsumptionSensor(PsegElectricMeterSensor):
    """Sensor for electricity consumption in kWh."""

    _attr_name = "Electricity Consumption"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = None
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_icon = "mdi:lightning-bolt"

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        *,
        internal_id: str | None = None,
        meter_number: str | None = None,
        slot: int | None = None,
    ) -> None:
        super().__init__(
            coordinator,
            entry,
            "electricity_consumption",
            internal_id=internal_id,
            meter_number=meter_number,
            slot=slot,
        )

    @property
    def native_value(self) -> Optional[float]:
        """Return the consumption in kWh."""
        if self._data and "latest_kwh" in self._data:
            return self._data.get("latest_kwh")
        if self._restored_state:
            try:
                return float(self._restored_state.state)
            except (ValueError, TypeError):
                pass
        return None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return full history and context attributes for the custom card."""
        attrs = {}
        if self._restored_state and self._restored_state.attributes:
            attrs.update({
                k: v for k, v in self._restored_state.attributes.items()
                if k not in ("state_class", "device_class", "unit_of_measurement", "icon", "friendly_name")
            })
        if self._data:
            attrs.update({
                ATTR_METER: self._data.get("meter"),
                ATTR_LATEST_DATE: self._data.get("latest_date"),
                ATTR_PREVIOUS_DATE: self._data.get("previous_date"),
                ATTR_PREVIOUS_KWH: self._data.get("previous_kwh"),
                ATTR_PREVIOUS_COST: self._data.get("previous_cost"),
                ATTR_LATEST_COST: self._data.get("latest_cost"),
                ATTR_RATE_APPLIED: self.coordinator.effective_rate,
                ATTR_RATE_SOURCE: self.coordinator.rate_source,
                ATTR_RATE_7D_AVG: self.coordinator.rate_7d_avg,
                ATTR_DAYS_USED_FOR_RATE: self.coordinator.days_used_for_rate,
                ATTR_HISTORY_14D: self._data.get("history_14d", []),
                "last_updated": self._data.get("last_updated"),
                "temperature_range": self._data.get("temperature_range"),
                "next_update": self._data.get("next_update"),
            })
        attrs["auth_required"] = self.coordinator.auth_required
        attrs["connection_status"] = self.coordinator.status
        return attrs


def _iso_date(value: Any) -> str | None:
    """Format a date/datetime as YYYY-MM-DD, passing strings through."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


class PsegGasMeterSensor(PsegBaseSensor):
    """Base sensor for a single gas meter (legacy account-level or subentry-scoped)."""

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        key: str,
        *,
        internal_id: str | None = None,
        meter_number: str | None = None,
        slot: int | None = None,
    ) -> None:
        """Initialize a gas meter sensor."""
        super().__init__(coordinator, entry, key)
        self._meter_internal_id = internal_id
        self._meter_number = meter_number
        self._slot = slot
        if slot is not None:
            suffix = slot_suffix(slot)
            self._attr_unique_id = f"{entry.entry_id}_{key}{suffix}"
            self.entity_id = f"sensor.pseg_{key}{suffix}"
            self._attr_device_info = DeviceInfo(
                **_meter_device_info(entry, slot, meter_number, gas=True)
            )

    @property
    def _data(self) -> dict[str, Any] | None:
        """Return this gas meter's data when subentry-scoped, else legacy top-level data."""
        root = super()._data
        if self._meter_internal_id is None:
            return root
        if not isinstance(root, Mapping):
            return None
        gas_meters = root.get("gas_meters")
        if isinstance(gas_meters, Mapping):
            records = gas_meters.get(self._meter_internal_id)
            if isinstance(records, list):
                return {"gas": records}
        return None


class PsegGasUsageSensor(PsegGasMeterSensor):
    """Base sensor for the latest natural gas billing-period usage."""

    _attr_state_class = None
    _attr_icon = "mdi:fire"
    # Key of the usage value in each entry of the history attribute
    _history_key: str

    def _usage(self, record: Mapping[str, Any]) -> float | None:
        """Return the usage of one billing period in the sensor's native unit."""
        raise NotImplementedError

    @property
    def native_value(self) -> float | None:
        """Return the latest billing-period usage."""
        records = self._data.get("gas", []) if self._data else []
        if records:
            return self._usage(records[-1])
        if self._restored_state:
            try:
                return float(self._restored_state.state)
            except (ValueError, TypeError):
                pass
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the latest billing-period metadata and monthly history for the card."""
        records = self._data.get("gas", []) if self._data else []
        if not records:
            if self._restored_state and self._restored_state.attributes:
                return {
                    k: v for k, v in self._restored_state.attributes.items()
                    if k not in ("state_class", "device_class", "unit_of_measurement", "icon", "friendly_name")
                }
            return {}
        latest = records[-1]
        gas_rate = getattr(self.coordinator, "gas_rate", None)
        gas_monthly = getattr(self.coordinator, "gas_monthly_charge", None)
        history = []
        for record in records[-12:]:
            end_iso = _iso_date(record.get("end"))
            start_iso = _iso_date(record.get("start"))
            cost_val, is_exact = calculate_gas_cost(
                record, gas_rate, gas_monthly, decimals=2
            )
            history.append({
                "date": end_iso or start_iso,
                "start": start_iso,
                "end": end_iso,
                self._history_key: self._usage(record),
                "cost": cost_val,
                "is_exact_cost": is_exact,
            })
        attrs: dict[str, Any] = {
            "period_start": latest.get("start"),
            "period_end": latest.get("end"),
            "latest_date": _iso_date(latest.get("end")) or _iso_date(latest.get("start")),
            "period_days": billing_period_days(latest.get("start"), latest.get("end")),
            "billing_interval": "monthly",
            ATTR_METER: latest.get("meter"),
            "history": history,
        }
        latest_cost, _ = calculate_gas_cost(latest, gas_rate, gas_monthly, decimals=2)
        if latest_cost is not None:
            attrs[ATTR_LATEST_COST] = latest_cost
        return attrs


class PsegGasConsumptionSensor(PsegGasUsageSensor):
    """Sensor for the latest natural gas billing-period usage in CCF."""

    _attr_name = "Gas Consumption"
    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CENTUM_CUBIC_FEET
    _history_key = "ccf"

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        *,
        internal_id: str | None = None,
        meter_number: str | None = None,
        slot: int | None = None,
    ) -> None:
        super().__init__(
            coordinator,
            entry,
            "gas_consumption",
            internal_id=internal_id,
            meter_number=meter_number,
            slot=slot,
        )
        if slot is not None:
            self._attr_name = "Consumption"

    def _usage(self, record: Mapping[str, Any]) -> float | None:
        """Return the billing period's usage as reported by the portal."""
        return record.get("ccf")


class PsegGasEnergySensor(PsegGasUsageSensor):
    """Sensor for the latest gas billing-period usage as energy.

    In therms where Home Assistant supports them, otherwise in kWh. Only for
    portals whose reported CCF values are therms.
    """

    _attr_name = "Gas Energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _history_key = "energy"

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        *,
        internal_id: str | None = None,
        meter_number: str | None = None,
        slot: int | None = None,
    ) -> None:
        super().__init__(
            coordinator,
            entry,
            "gas_energy",
            internal_id=internal_id,
            meter_number=meter_number,
            slot=slot,
        )
        if slot is not None:
            self._attr_name = "Energy"
        self._attr_native_unit_of_measurement, self._factor = gas_energy_unit()

    def _usage(self, record: Mapping[str, Any]) -> float | None:
        """Return the billing period's usage in the native energy unit."""
        therms = record.get("ccf")
        return None if therms is None else round(therms * self._factor, 4)

    def _restored_attributes(self) -> Mapping[str, Any]:
        """Return the restored attributes if they are in the current native unit.

        The unit changes from kWh to therms when Home Assistant is upgraded to a
        version that supports them.
        """
        attributes = self._restored_state.attributes if self._restored_state else None
        if attributes and attributes.get("energy_unit") == self._attr_native_unit_of_measurement:
            return attributes
        return {}

    @property
    def native_value(self) -> float | None:
        """Return the latest billing-period energy.

        The restored value comes from the history attribute: The restored state
        itself is in the display unit, which the user can change.
        """
        if self._data and self._data.get("gas"):
            return super().native_value
        history = self._restored_attributes().get("history")
        return history[-1].get("energy") if history else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the billing-period attributes and the unit of the history values."""
        if not (self._data and self._data.get("gas")) and not self._restored_attributes():
            return {}
        return {
            **super().extra_state_attributes,
            "energy_unit": self._attr_native_unit_of_measurement,
        }


class PsegGasCostSensor(PsegGasMeterSensor):
    """Sensor for the latest natural gas billing-period cost in USD."""

    _attr_name = "Gas Cost"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _attr_native_unit_of_measurement = "USD"
    _attr_icon = "mdi:currency-usd"

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        *,
        internal_id: str | None = None,
        meter_number: str | None = None,
        slot: int | None = None,
    ) -> None:
        super().__init__(
            coordinator,
            entry,
            "gas_cost",
            internal_id=internal_id,
            meter_number=meter_number,
            slot=slot,
        )
        if slot is not None:
            self._attr_name = "Cost"

    @property
    def native_value(self) -> float | None:
        """Return the latest billing-period gas cost in USD."""
        records = self._data.get("gas", []) if self._data else []
        if records:
            cost_val, _ = calculate_gas_cost(
                records[-1],
                getattr(self.coordinator, "gas_rate", None),
                getattr(self.coordinator, "gas_monthly_charge", None),
                decimals=2,
            )
            return cost_val
        if self._restored_state:
            try:
                return float(self._restored_state.state)
            except (ValueError, TypeError):
                pass
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the latest billing-period boundaries, meter, and cost source metadata."""
        records = self._data.get("gas", []) if self._data else []
        if not records:
            if self._restored_state and self._restored_state.attributes:
                return {
                    k: v for k, v in self._restored_state.attributes.items()
                    if k not in ("state_class", "device_class", "unit_of_measurement", "icon", "friendly_name")
                }
            return {}
        latest = records[-1]
        rate = getattr(self.coordinator, "gas_rate", None)
        monthly_charge = getattr(self.coordinator, "gas_monthly_charge", None)
        portal_cost = latest.get("cost")
        has_portal_cost = False
        parsed_portal_cost: float | None = None
        if portal_cost is not None and not isinstance(portal_cost, bool):
            try:
                parsed = float(portal_cost)
                if math.isfinite(parsed):
                    has_portal_cost = True
                    parsed_portal_cost = parsed
            except (TypeError, ValueError):
                pass
        if has_portal_cost:
            is_exact = bool(latest.get("is_exact_cost"))
            ccf = latest.get("ccf")
            rate_applied: float | None = None
            if parsed_portal_cost is not None and ccf:
                try:
                    ccf_val = float(ccf)
                    if ccf_val > 0:
                        rate_applied = round(parsed_portal_cost / ccf_val, 4)
                except (TypeError, ValueError):
                    rate_applied = None
            rate_source = "portal" if is_exact else "none"
        elif rate is not None:
            is_exact = False
            rate_applied = rate
            rate_source = "user_configured"
        else:
            is_exact = False
            rate_applied = None
            rate_source = "none"
        attrs: dict[str, Any] = {
            "period_start": latest.get("start"),
            "period_end": latest.get("end"),
            "period_days": billing_period_days(latest.get("start"), latest.get("end")),
            "billing_interval": "monthly",
            ATTR_METER: latest.get("meter"),
            ATTR_RATE_APPLIED: rate_applied,
            ATTR_RATE_SOURCE: rate_source,
            ATTR_IS_EXACT_PORTAL_COST: is_exact,
            "estimated": not is_exact,
        }
        if (
            rate_source == "user_configured"
            and isinstance(monthly_charge, (int, float))
            and not isinstance(monthly_charge, bool)
            and monthly_charge > 0
        ):
            attrs["monthly_base_charge"] = monthly_charge
        return attrs


class PsegElectricityCostSensor(PsegElectricMeterSensor):
    """Sensor for electricity cost in USD."""

    _attr_name = "Electricity Cost"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _attr_native_unit_of_measurement = "USD"
    _attr_icon = "mdi:currency-usd"

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        *,
        internal_id: str | None = None,
        meter_number: str | None = None,
        slot: int | None = None,
    ) -> None:
        super().__init__(
            coordinator,
            entry,
            "electricity_cost",
            internal_id=internal_id,
            meter_number=meter_number,
            slot=slot,
        )

    @property
    def native_value(self) -> Optional[float]:
        """Return the cost in dollars."""
        if self._data and "latest_cost" in self._data:
            return self._data.get("latest_cost")
        if self._restored_state:
            try:
                return float(self._restored_state.state)
            except (ValueError, TypeError):
                pass
        return None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return extra state attributes."""
        attrs: Dict[str, Any] = {}
        if self._restored_state and self._restored_state.attributes:
            attrs.update({
                k: v for k, v in self._restored_state.attributes.items()
                if k not in ("state_class", "device_class", "unit_of_measurement", "icon", "friendly_name")
            })
        is_exact = False
        if self._data:
            is_exact = self._data.get("is_exact_latest_cost", False)
        attrs[ATTR_IS_EXACT_PORTAL_COST] = is_exact
        attrs["estimated"] = not is_exact
        attrs[ATTR_RATE_APPLIED] = self.coordinator.effective_rate
        attrs[ATTR_RATE_SOURCE] = self.coordinator.rate_source
        attrs[ATTR_RATE_7D_AVG] = self.coordinator.rate_7d_avg
        attrs[ATTR_DAYS_USED_FOR_RATE] = self.coordinator.days_used_for_rate
        return attrs


class PsegElectricityMeterSensor(PsegElectricMeterSensor):
    """Sensor for the meter ID/description."""

    _attr_name = "Meter ID"
    _attr_icon = "mdi:meter-electric"

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        *,
        internal_id: str | None = None,
        meter_number: str | None = None,
        slot: int | None = None,
    ) -> None:
        super().__init__(
            coordinator,
            entry,
            "meter_id",
            internal_id=internal_id,
            meter_number=meter_number,
            slot=slot,
        )

    @property
    def native_value(self) -> Optional[str]:
        if self._data and "meter" in self._data:
            return self._data.get("meter")
        if self._restored_state:
            return self._restored_state.state
        return None


class PsegElectricityLatestDateSensor(PsegElectricMeterSensor):
    """Sensor for the latest reading date."""

    _attr_name = "Latest Reading Date"
    _attr_icon = "mdi:calendar-clock"

    def __init__(
        self,
        coordinator: PsegDataUpdateCoordinator,
        entry: ConfigEntry,
        *,
        internal_id: str | None = None,
        meter_number: str | None = None,
        slot: int | None = None,
    ) -> None:
        super().__init__(
            coordinator,
            entry,
            "latest_reading_date",
            internal_id=internal_id,
            meter_number=meter_number,
            slot=slot,
        )

    @property
    def native_value(self) -> Optional[str]:
        if self._data and "latest_date" in self._data:
            return self._data.get("latest_date")
        if self._restored_state:
            return self._restored_state.state
        return None


class PsegTemperatureSensor(PsegBaseSensor):
    """Sensor for the outdoor average temperature."""

    _attr_name = "Outdoor Temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_icon = "mdi:thermometer"

    def __init__(self, coordinator: PsegDataUpdateCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "outdoor_temperature")

    @property
    def native_value(self) -> Optional[float]:
        if self._data and "temperature_avg" in self._data:
            return self._data.get("temperature_avg")
        if self._restored_state:
            try:
                return float(self._restored_state.state)
            except (ValueError, TypeError):
                pass
        return None


class PsegNextUpdateSensor(PsegBaseSensor):
    """Sensor for the next scheduled data update timestamp."""

    _attr_name = "Next Update"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-outline"

    def __init__(self, coordinator: PsegDataUpdateCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "next_update")

    @property
    def native_value(self) -> Optional[datetime]:
        """Return the next scheduled update time as a timezone-aware datetime."""
        if self.coordinator.next_update_time:
            return self.coordinator.next_update_time
        if self._restored_state:
            try:
                return dt_util.parse_datetime(self._restored_state.state)
            except Exception:
                pass
        return None
