"""One climate entity per indoor unit, with a Nest-like heat/cool range, an optional room sensor and what the unit is
doing (heating, cooling, idle). The steering itself is in thermostat.py."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    FAN_AUTO,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    PRESET_ECO,
    PRESET_NONE,
    SWING_OFF,
    SWING_ON,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
    RestoreClimate,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util.unit_conversion import TemperatureConverter

from . import XyeConfigEntry
from .const import CONF_ROOM_SENSORS, DOMAIN, LOGGER
from .coordinator import XyeCoordinator, fan_of
from .entity import XyeEntity
from .thermostat import ADJUST_INTERVAL, MIN_RANGE, Plan, action, needs_change, plan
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
DEFAULT_LOW, DEFAULT_HIGH = 20.0, 24.0


async def async_setup_entry(
    hass: HomeAssistant, entry: XyeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    sensors: dict[str, str] = entry.options.get(CONF_ROOM_SENSORS, {})
    async_add_entities(XyeClimate(coordinator, address, sensors.get(str(address))) for address in coordinator.addresses)


class XyeClimate(XyeEntity, RestoreClimate):
    _attr_name = None  # the unit's main feature: named after the device
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 1
    _attr_hvac_modes = [*MODE_TO_HVAC.values(), HVACMode.HEAT_COOL]
    _attr_fan_modes = [FAN_AUTO, FAN_LOW, FAN_MEDIUM, FAN_HIGH]
    _attr_preset_modes = [PRESET_NONE, PRESET_ECO]
    _attr_swing_modes = [SWING_OFF, SWING_ON]
    _attr_translation_key = "indoor_unit"

    def __init__(self, coordinator: XyeCoordinator, address: int, room_sensor: str | None) -> None:
        super().__init__(coordinator, address, None)
        self._room_sensor = room_sensor
        self._heat_cool = False  # Home Assistant runs a heat/cool range on the unit
        self._low, self._high = DEFAULT_LOW, DEFAULT_HIGH
        self._target: float | None = None  # with a room sensor: the room's target (the unit's setpoint is shifted)
        self._last_on = HVACMode.AUTO
        self._sent: Plan | None = None  # the last mode and setpoint Home Assistant chose for the unit
        self._last_adjust: float | None = None  # monotonic time of the last setpoint change Home Assistant made
        self._control_lock = asyncio.Lock()

    # -- lifecycle ----------------------------------------------------------------------------------------------

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (data := await self.async_get_last_climate_data(validate_range=True)) is not None:
            self._low = data.native_target_temperature_low or self._low
            self._high = data.native_target_temperature_high or self._high
            if self._room_sensor:
                self._target = data.native_target_temperature
        if (last := await self.async_get_last_state()) is not None and last.state == HVACMode.HEAT_COOL:
            self._heat_cool = True
            self._last_on = HVACMode.HEAT_COOL
        if self._room_sensor:
            self.async_on_remove(
                async_track_state_change_event(self.hass, [self._room_sensor], self._room_sensor_changed)
            )
        self._start_target()
        self._schedule_control()  # steer from the first poll, not the next one

    @callback
    def _room_sensor_changed(self, event: Event[EventStateChangedData]) -> None:
        self.async_write_ha_state()
        self._schedule_control()

    @callback
    def _handle_coordinator_update(self) -> None:
        status = self.status
        settled = status is not None and not self.coordinator.pending(self.address) and not self._control_lock.locked()
        if settled and self._sent is not None:
            self._follow_wall_controller()
        if settled and not status.powered:
            self._heat_cool = False  # off (at the unit, or while Home Assistant was down): turning on brings it back
        self._start_target()
        if self.hvac_mode not in (None, HVACMode.OFF):
            self._last_on = self.hvac_mode
        super()._handle_coordinator_update()
        self._schedule_control()

    def _start_target(self) -> None:
        """A new room sensor starts from what the unit was set to."""
        if self._room_sensor and self._target is None and self.status is not None:
            self._target = self.status.setpoint

    def _follow_wall_controller(self) -> None:
        """A change made at the unit (its wall controller or remote) wins over what Home Assistant last chose."""
        status, sent = self.status, self._sent
        assert status is not None and sent is not None
        if status.powered and status.mode == sent.mode and status.setpoint == sent.setpoint:
            return
        LOGGER.debug("Indoor unit %s changed at the unit: %s %s", self.address, hex(status.mode), status.setpoint)
        self._sent = None
        self._heat_cool = False
        if self._room_sensor and status.powered and status.setpoint is not None:
            self._target = status.setpoint

    # -- state --------------------------------------------------------------------------------------------------

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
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
        if not self.status.powered:
            return HVACMode.OFF
        if self._heat_cool:
            return HVACMode.HEAT_COOL
        return MODE_TO_HVAC.get(self.status.mode)

    @property
    def hvac_action(self) -> HVACAction | None:
        if self.status is None or (doing := action(self.status)) is None:
            return None
        return HVACAction(doing.value)

    @property
    def native_current_temperature(self) -> float | None:
        room = self._room_temperature()
        if room is not None:
            return room
        return self.status.room_temperature if self.status else None

    @property
    def native_target_temperature(self) -> float | None:
        if self.status is None or self._heat_cool:
            return None
        if self._room_sensor and self._target is not None:
            return self._target
        return self.status.setpoint

    @property
    def native_target_temperature_low(self) -> float | None:
        return self._low if self._heat_cool else None

    @property
    def native_target_temperature_high(self) -> float | None:
        return self._high if self._heat_cool else None

    @property
    def fan_mode(self) -> str | None:
        if (status := self.status) is None:
            return None
        # a unit that is off (or whose fan is idle) reports no speed: show the one it last had, else unknown
        fan = fan_of(status) or self.coordinator.known(self.address).fan
        return None if fan is None else FAN_TO_HA[fan]

    @property
    def preset_mode(self) -> str | None:
        return (PRESET_ECO if self.status.eco else PRESET_NONE) if self.status else None

    @property
    def swing_mode(self) -> str | None:
        return (SWING_ON if self.status.swing else SWING_OFF) if self.status else None

    def _room_temperature(self) -> float | None:
        """The room sensor's temperature in °C, or None when there is no sensor or it has no valid reading."""
        if not self._room_sensor or (state := self.hass.states.get(self._room_sensor)) is None:
            return None
        if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, UnitOfTemperature.CELSIUS)
        if unit not in TemperatureConverter.VALID_UNITS:
            return None
        return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)

    # -- steering -----------------------------------------------------------------------------------------------

    @property
    def _steering(self) -> bool:
        """Whether Home Assistant chooses the unit's mode or setpoint (otherwise settings go to the unit as they are)."""
        return self._heat_cool or bool(self._room_sensor)

    def _plan(self) -> Plan | None:
        status = self.status
        if status is None or not status.powered:
            return None
        running = Mode(status.mode) if status.mode in (Mode.HEAT, Mode.COOL) else None
        room = self._room_temperature()
        if room is None:
            room = status.room_temperature
        return plan(
            heat_cool=self._heat_cool,
            mode=Mode(status.mode) if status.mode in Mode._value2member_map_ else Mode.OFF,
            target=self._target if self._room_sensor else status.setpoint,
            low=self._low,
            high=self._high,
            room=room,
            unit_room=status.room_temperature if self._room_temperature() is not None else None,
            running=running,
            min_temp=self.min_temp,
            max_temp=self.max_temp,
        )

    @callback
    def _schedule_control(self) -> None:
        if self._steering and not self._control_lock.locked() and self.hass is not None:
            self.coordinator.config_entry.async_create_task(
                self.hass, self._async_control(), f"midea_xye control {self.address}"
            )

    async def _async_control(self, *, now: bool = False) -> None:
        async with self._control_lock:
            await self._control(now=now)

    async def _control(self, *, now: bool = False) -> None:
        """Ask the unit for the planned mode and setpoint when they differ from what it has (a setpoint change only
        once per ADJUST_INTERVAL unless ``now``, e.g. right after the user changed something). Call with the lock."""
        status = self.status
        if status is None or not self._steering or (wanted := self._plan()) is None:
            return
        mode_change = wanted.mode != status.mode
        if not (mode_change or needs_change(wanted.wanted, status.setpoint)):
            # what the unit has is what Home Assistant wants: a change from here on was made at the unit
            self._sent = Plan(wanted.mode, status.setpoint, wanted.wanted)
            return
        recent = self._last_adjust is not None and time.monotonic() - self._last_adjust < ADJUST_INTERVAL
        if recent and not (mode_change or now):
            return
        try:
            await self.coordinator.async_set_unit(self.address, mode=wanted.mode, setpoint=wanted.setpoint)
        except HomeAssistantError as err:
            if now:
                raise
            LOGGER.warning("Indoor unit %s: could not adjust: %s", self.address, err)
            return
        self._sent = wanted
        self._last_adjust = time.monotonic()

    # -- actions ------------------------------------------------------------------------------------------------

    def _flags(self, flag: int, on: bool) -> int:
        current = self.status.flags if self.status else 0
        return (current | flag) if on else (current & ~flag)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.HEAT_COOL:
            async with self._control_lock:  # so an update while it is still off does not end heat/cool
                self._heat_cool = True
                if self.status is not None and not self.status.powered:
                    # switch it on in the direction the range needs; the plan then fixes the setpoint
                    room = self._room_temperature() or self.status.room_temperature or self._low
                    await self._set(mode=Mode.HEAT if room < (self._low + self._high) / 2 else Mode.COOL)
                await self._control(now=True)
            self.async_write_ha_state()
            return
        self._heat_cool = False
        self._sent = None
        mode = HVAC_TO_MODE[hvac_mode]
        if self._room_sensor and mode not in (Mode.OFF, Mode.FAN):
            if self._target is None and self.status is not None:
                self._target = self.status.setpoint
            await self._set(mode=mode)
            await self._async_control(now=True)
        else:
            await self._set(mode=mode)
        self.async_write_ha_state()

    async def _set(self, **changes: Any) -> None:
        await self.coordinator.async_set_unit(self.address, **changes)
        if "mode" in changes and self._sent is not None:
            self._sent = Plan(changes["mode"], self._sent.setpoint, self._sent.wanted)

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(self._last_on)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if ATTR_HVAC_MODE in kwargs and kwargs[ATTR_HVAC_MODE] != self.hvac_mode:
            await self.async_set_hvac_mode(kwargs[ATTR_HVAC_MODE])
        if ATTR_TARGET_TEMP_LOW in kwargs or ATTR_TARGET_TEMP_HIGH in kwargs:
            low = kwargs.get(ATTR_TARGET_TEMP_LOW, self._low)
            high = kwargs.get(ATTR_TARGET_TEMP_HIGH, self._high)
            if high - low < MIN_RANGE:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="range_too_narrow",
                    translation_placeholders={"range": f"{MIN_RANGE:g}"},
                )
            self._low, self._high = low, high
        if ATTR_TEMPERATURE in kwargs:
            temperature = kwargs[ATTR_TEMPERATURE]
            if self._heat_cool:  # one temperature (say, by voice) in heat/cool: a range around it
                self._low, self._high = temperature - MIN_RANGE / 2, temperature + MIN_RANGE / 2
            elif self._room_sensor:
                self._target = temperature
            else:
                await self.coordinator.async_set_unit(self.address, setpoint=round(temperature))
        await self._async_control(now=True)
        self.async_write_ha_state()

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self.coordinator.async_set_unit(self.address, fan=HA_TO_FAN[fan_mode])

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self.coordinator.async_set_unit(self.address, flags=self._flags(FLAG_ECO, preset_mode == PRESET_ECO))

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self.coordinator.async_set_unit(self.address, flags=self._flags(FLAG_SWING, swing_mode == SWING_ON))
