"""The unit's temperatures, current and error codes."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfElectricCurrent, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import XyeConfigEntry
from .entity import XyeEntity
from .xye import UnitStatus

PARALLEL_UPDATES = 0  # read only, from the coordinator

CODES = [f"{letter}{n:X}" for letter in "EP" for n in range(16)]


@dataclass(frozen=True, kw_only=True)
class XyeSensorDescription(SensorEntityDescription):
    value: Callable[[UnitStatus], float | int | str | None]


def _temperature(key: str, value: Callable[[UnitStatus], float | None], **kw) -> XyeSensorDescription:
    return XyeSensorDescription(
        key=key,
        translation_key=key,
        value=value,
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        **kw,
    )


SENSORS: tuple[XyeSensorDescription, ...] = (
    _temperature("room_temperature", lambda s: s.room_temperature, entity_registry_enabled_default=False),
    XyeSensorDescription(  # what the unit itself is set to: with a room sensor, shifted from the thermostat's target
        key="unit_setpoint",
        translation_key="unit_setpoint",
        value=lambda s: s.setpoint,
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    _temperature("coil_inlet_temperature", lambda s: s.coil_inlet_temperature, entity_category=EntityCategory.DIAGNOSTIC),
    _temperature("coil_outlet_temperature", lambda s: s.coil_outlet_temperature, entity_category=EntityCategory.DIAGNOSTIC),
    _temperature(
        "outdoor_temperature",
        lambda s: s.outdoor_temperature,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,  # VRF indoor units do not report it
    ),
    XyeSensorDescription(
        key="current",
        translation_key="current",
        value=lambda s: s.current,
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    XyeSensorDescription(
        key="error_code",
        translation_key="error_code",
        value=lambda s: (s.error_codes or ["none"])[0].lower(),
        device_class=SensorDeviceClass.ENUM,
        options=["none", *(c.lower() for c in CODES[:16])],  # state keys must be lowercase
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    XyeSensorDescription(
        key="protection_code",
        translation_key="protection_code",
        value=lambda s: (s.protection_codes or ["none"])[0].lower(),
        device_class=SensorDeviceClass.ENUM,
        options=["none", *(c.lower() for c in CODES[16:])],
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: XyeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        XyeSensor(coordinator, address, description) for address in coordinator.addresses for description in SENSORS
    )


class XyeSensor(XyeEntity, SensorEntity):
    entity_description: XyeSensorDescription

    def __init__(self, coordinator, address: int, description: XyeSensorDescription) -> None:
        super().__init__(coordinator, address, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | int | str | None:
        return self.entity_description.value(self.status) if self.status else None
