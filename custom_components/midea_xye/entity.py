"""The base entity: one indoor unit on the bus is one device, reached through the outdoor unit."""
from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import XyeCoordinator
from .xye import UnitStatus


class XyeEntity(CoordinatorEntity[XyeCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: XyeCoordinator, address: int, key: str | None) -> None:
        super().__init__(coordinator)
        self.address = address
        entry_id = coordinator.config_entry.entry_id
        self._attr_unique_id = f"{entry_id}_{address}" if key is None else f"{entry_id}_{address}_{key}"
        if key is not None:
            self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_{address}")},
            translation_key="indoor_unit",
            translation_placeholders={"address": str(address)},
            manufacturer=MANUFACTURER,
            model="Indoor unit (XYE)",
            via_device_id=coordinator.outdoor_device_id,
        )

    @property
    def status(self) -> UnitStatus | None:
        return (self.coordinator.data or {}).get(self.address)

    @property
    def available(self) -> bool:
        return super().available and self.status is not None

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity ID changes (Home Assistant 2026.11)."""
        if (parent := getattr(super(), "async_entity_id_changed", None)) is not None:
            parent(old_entity_id)
