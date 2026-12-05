"""One climate entity per indoor unit."""
from __future__ import annotations

from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    FAN_AUTO,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    PRESET_ECO,
    PRESET_NONE,
    SWING_OFF,
    SWING_ON,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import XyeConfigEntry
from .entity import XyeEntity
from .xye import FLAG_ECO, FLAG_SWING, Fan, Mode

PARALLEL_UPDATES = 0  # the bus serialises requests itself

MODE_TO_HVAC = {
    Mode.OFF: HVACMode.OFF,
    Mode.AUTO: HVACMode.AUTO,
    Mode.COOL: HVACMode.COOL,
    Mode.HEAT: HVACMode.HEAT,
    Mode.DRY: HVACMode.DRY,
    Mode.FAN: HVACMode.FAN_ONLY,
}
HVAC_TO_MODE = {hvac: mode for mode, hvac in MODE_TO_HVAC.items()}
FAN_TO_HA = {Fan.AUTO: FAN_AUTO, Fan.HIGH: FAN_HIGH, Fan.MEDIUM: FAN_MEDIUM, Fan.LOW: FAN_LOW}
HA_TO_FAN = {name: fan for fan, name in FAN_TO_HA.items()}


async def async_setup_entry(
    hass: HomeAssistant, entry: XyeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(XyeClimate(coordinator, address) for address in coordinator.addresses)


class XyeClimate(XyeEntity, ClimateEntity):
    _attr_name = None  # the unit's main feature: named after the device
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 1
    _attr_hvac_modes = list(MODE_TO_HVAC.values())
    _attr_fan_modes = [FAN_AUTO, FAN_LOW, FAN_MEDIUM, FAN_HIGH]
    _attr_preset_modes = [PRESET_NONE, PRESET_ECO]
    _attr_swing_modes = [SWING_OFF, SWING_ON]
    _attr_translation_key = "indoor_unit"

    def __init__(self, coordinator, address: int) -> None:
        super().__init__(coordinator, address, None)
        self._last_on_mode = Mode.AUTO

    @callback
    def _handle_coordinator_update(self) -> None:
        if (status := self.status) is not None and status.mode in MODE_TO_HVAC and status.mode != Mode.OFF:
            self._last_on_mode = Mode(status.mode)
        super()._handle_coordinator_update()

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if (status := self.status) is not None and status.has_swing:
            features |= ClimateEntityFeature.SWING_MODE
        return features

    @property
    def min_temp(self) -> float:
        return 16 if self.status is not None and self.status.extended_range else 17

    @property
    def max_temp(self) -> float:
        return 32 if self.status is not None and self.status.extended_range else 30

    @property
    def hvac_mode(self) -> HVACMode | None:
        if self.status is None:
            return None
        return MODE_TO_HVAC.get(self.status.mode) if self.status.powered else HVACMode.OFF

    @property
    def native_current_temperature(self) -> float | None:
        return self.status.room_temperature if self.status else None

    @property
    def native_target_temperature(self) -> float | None:
        return self.status.setpoint if self.status else None

    @property
    def fan_mode(self) -> str | None:
        if (status := self.status) is None:
            return None
        if status.fan_auto:
            return FAN_AUTO
        return {1: FAN_HIGH, 2: FAN_MEDIUM}.get(status.fan_speed, FAN_LOW)

    @property
    def preset_mode(self) -> str | None:
        return (PRESET_ECO if self.status.eco else PRESET_NONE) if self.status else None

    @property
    def swing_mode(self) -> str | None:
        return (SWING_ON if self.status.swing else SWING_OFF) if self.status else None

    def _flags(self, flag: int, on: bool) -> int:
        current = self.status.flags if self.status else 0
        return (current | flag) if on else (current & ~flag)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        await self.coordinator.async_set_unit(self.address, mode=HVAC_TO_MODE[hvac_mode])

    async def async_turn_on(self) -> None:
        await self.coordinator.async_set_unit(self.address, mode=self._last_on_mode)

    async def async_turn_off(self) -> None:
        await self.coordinator.async_set_unit(self.address, mode=Mode.OFF)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        mode = HVAC_TO_MODE[kwargs[ATTR_HVAC_MODE]] if ATTR_HVAC_MODE in kwargs else None
        setpoint = round(kwargs[ATTR_TEMPERATURE]) if ATTR_TEMPERATURE in kwargs else None
        await self.coordinator.async_set_unit(self.address, mode=mode, setpoint=setpoint)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self.coordinator.async_set_unit(self.address, fan=HA_TO_FAN[fan_mode])

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self.coordinator.async_set_unit(self.address, flags=self._flags(FLAG_ECO, preset_mode == PRESET_ECO))

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self.coordinator.async_set_unit(self.address, flags=self._flags(FLAG_SWING, swing_mode == SWING_ON))
