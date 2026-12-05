"""The unit's state flags: a fault, defrost, the condensate pump and locked local controls."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import XyeConfigEntry
from .entity import XyeEntity
from .xye import UnitStatus

PARALLEL_UPDATES = 0  # read only, from the coordinator


@dataclass(frozen=True, kw_only=True)
class XyeBinarySensorDescription(BinarySensorEntityDescription):
    value: Callable[[UnitStatus], bool]


BINARY_SENSORS: tuple[XyeBinarySensorDescription, ...] = (
    XyeBinarySensorDescription(
        key="fault",
        translation_key="fault",
        value=lambda s: bool(s.errors),
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    XyeBinarySensorDescription(
        key="defrost",
        translation_key="defrost",
        value=lambda s: s.defrost,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    XyeBinarySensorDescription(
        key="pump",
        translation_key="pump",
        value=lambda s: s.pump_running,
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
    ),
    XyeBinarySensorDescription(
        key="controls_locked",
        translation_key="controls_locked",
        value=lambda s: s.locked,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: XyeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        XyeBinarySensor(coordinator, address, description)
        for address in coordinator.addresses
        for description in BINARY_SENSORS
    )


class XyeBinarySensor(XyeEntity, BinarySensorEntity):
    entity_description: XyeBinarySensorDescription

    def __init__(self, coordinator, address: int, description: XyeBinarySensorDescription) -> None:
        super().__init__(coordinator, address, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value(self.status) if self.status else None
