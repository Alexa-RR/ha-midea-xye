"""Auxiliary (electric) heat: a switch, as Home Assistant's climate entities no longer carry aux heat."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import XyeConfigEntry
from .entity import XyeEntity
from .xye import FLAG_AUX_HEAT

PARALLEL_UPDATES = 0  # the bus serialises requests itself


async def async_setup_entry(
    hass: HomeAssistant, entry: XyeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(XyeAuxHeatSwitch(coordinator, address) for address in coordinator.addresses)


class XyeAuxHeatSwitch(XyeEntity, SwitchEntity):
    # Not every unit has a heater, and XYE does not say which do: off by default.
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator, address: int) -> None:
        super().__init__(coordinator, address, "aux_heat")

    @property
    def is_on(self) -> bool | None:
        return self.status.aux_heat if self.status else None

    async def _set(self, on: bool) -> None:
        flags = self.status.flags if self.status else 0
        await self.coordinator.async_set_unit(
            self.address, flags=(flags | FLAG_AUX_HEAT) if on else (flags & ~FLAG_AUX_HEAT)
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set(False)
