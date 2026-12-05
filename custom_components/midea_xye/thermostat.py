"""Thermostat logic on top of an indoor unit's own control: a heat/cool range, a room sensor, and what the unit is
doing. Pure: no I/O, no Home Assistant.

The unit keeps regulating itself (its compressor, fan and valves follow its own setpoint against its return-air
sensor). Home Assistant only chooses what to ask of it:

* Heat/cool range (like a Nest's Heat·Cool): heat towards the low end when the room is below the range, cool towards
  the high end when it is above, and keep the current choice inside the range so the unit can rest. It changes over
  only once the room is ``CHANGEOVER_MARGIN`` past the other end.
* Room sensor: the unit's return-air sensor sits in the ceiling or the unit, not where people are. With a sensor in
  the room, the unit's setpoint is shifted by the difference between the two, so the room (not the unit) reaches the
  target. The shift is bounded and only changed in whole degrees, at most every ``ADJUST_INTERVAL``.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from .xye import Mode, UnitStatus

CHANGEOVER_MARGIN = 1.0  # °C past the other end of the range before changing between heating and cooling
MIN_RANGE = 2.0  # °C between the low and the high target
MAX_OFFSET = 5.0  # °C the unit's setpoint may be shifted from the target for a room sensor
SETPOINT_DEADBAND = 1.0  # °C the wanted setpoint must differ from the unit's before it is changed
ADJUST_INTERVAL = 120.0  # s between automatic setpoint changes
COIL_DELTA = 4.0  # °C between the coil and the return air that means the unit is moving heat


class Action(StrEnum):
    """What a unit is doing (mirrors Home Assistant's HVACAction values)."""

    OFF = "off"
    IDLE = "idle"
    HEATING = "heating"
    COOLING = "cooling"
    DRYING = "drying"
    FAN = "fan"
    DEFROSTING = "defrosting"


def action(status: UnitStatus) -> Action | None:
    """Whether the unit is heating, cooling or resting, from its coil against its return air."""
    if not status.powered:
        return Action.OFF
    if status.mode == Mode.FAN:
        return Action.FAN
    if status.defrost:
        return Action.DEFROSTING
    coils = [t for t in (status.coil_inlet_temperature, status.coil_outlet_temperature) if t is not None]
    if not coils or status.room_temperature is None:
        return None
    delta = sum(coils) / len(coils) - status.room_temperature
    if delta <= -COIL_DELTA:
        return Action.DRYING if status.mode == Mode.DRY else Action.COOLING
    if delta >= COIL_DELTA:
        return Action.HEATING
    return Action.IDLE


def changeover(running: Mode | None, room: float, low: float, high: float) -> Mode:
    """Heat or cool for a heat/cool range, given what the unit is running now."""
    if running == Mode.HEAT:
        return Mode.COOL if room > high + CHANGEOVER_MARGIN else Mode.HEAT
    if running == Mode.COOL:
        return Mode.HEAT if room < low - CHANGEOVER_MARGIN else Mode.COOL
    return Mode.HEAT if room < (low + high) / 2 else Mode.COOL


def unit_setpoint(target: float, unit_room: float | None, room: float | None) -> float:
    """The setpoint for the unit so that the room reaches target (unrounded): shifted by how much warmer the unit's own
    sensor reads than the room sensor, within ``MAX_OFFSET``."""
    if unit_room is None or room is None:
        return target
    offset = max(-MAX_OFFSET, min(MAX_OFFSET, unit_room - room))
    return target + offset


def needs_change(wanted: float, current: int | None) -> bool:
    """Whether to change the unit's setpoint: by a whole degree past the deadband, not on every half-degree wobble."""
    return current is None or abs(wanted - current) >= SETPOINT_DEADBAND


@dataclass(frozen=True, slots=True)
class Plan:
    mode: Mode
    setpoint: int  # what the unit takes: whole degrees, within its range
    wanted: float  # before rounding, to compare against the unit's setpoint with a deadband


def plan(
    *,
    heat_cool: bool,
    mode: Mode,
    target: float | None,
    low: float,
    high: float,
    room: float | None,
    unit_room: float | None,
    running: Mode | None,
    min_temp: float,
    max_temp: float,
) -> Plan | None:
    """What to ask of the unit, or None when there is nothing to steer (off, fan only, no target or room temperature).

    ``room`` is the temperature to control (the room sensor, or the unit's own when there is none); ``unit_room`` is
    the unit's own return-air reading.
    """
    if heat_cool:
        if room is None:
            return None
        mode = changeover(running, room, low, high)
        target = low if mode == Mode.HEAT else high
    elif mode in (Mode.OFF, Mode.FAN) or target is None:
        return None
    wanted = max(min_temp, min(max_temp, unit_setpoint(target, unit_room, room)))
    return Plan(mode, round(wanted), wanted)
