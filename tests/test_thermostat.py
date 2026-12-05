"""The thermostat logic (thermostat.py): what the unit is doing, heat/cool changeover and the room sensor shift."""

import pytest

from custom_components.midea_xye.thermostat import Action, Plan, action, changeover, needs_change, plan, unit_setpoint
from custom_components.midea_xye.xye import Mode, UnitStatus, parse_reply

from .conftest import ROOT  # noqa: F401  (puts the simulator on the path)
from xye_simulator import XyeSimulator  # noqa: E402


def status(**unit) -> UnitStatus:
    sim = XyeSimulator()
    for key, value in unit.items():
        setattr(sim.units[1], key, value)
    return parse_reply(sim.reply(1, 0xC0))


@pytest.mark.parametrize(
    ("unit", "expected"),
    [
        ({"mode": Mode.OFF}, Action.OFF),
        ({"mode": Mode.FAN}, Action.FAN),
        ({"mode": Mode.COOL, "room": 26, "coil_in": 10, "coil_out": 12}, Action.COOLING),
        ({"mode": Mode.DRY, "room": 26, "coil_in": 10, "coil_out": 12}, Action.DRYING),
        ({"mode": Mode.HEAT, "room": 19, "coil_in": 38, "coil_out": 35}, Action.HEATING),
        ({"mode": Mode.COOL, "room": 24, "coil_in": 23, "coil_out": 22}, Action.IDLE),  # reached the setpoint
    ],
)
def test_action(unit, expected):
    assert action(status(**unit)) is expected


def test_changeover_keeps_its_choice_inside_the_range():
    assert changeover(None, 19, 20, 24) is Mode.HEAT
    assert changeover(None, 23, 20, 24) is Mode.COOL
    assert changeover(Mode.HEAT, 24.5, 20, 24) is Mode.HEAT  # within the margin: keep heating
    assert changeover(Mode.HEAT, 25.5, 20, 24) is Mode.COOL
    assert changeover(Mode.COOL, 19.5, 20, 24) is Mode.COOL
    assert changeover(Mode.COOL, 18.5, 20, 24) is Mode.HEAT


def test_room_sensor_shift_is_bounded():
    assert unit_setpoint(22, 25, 23) == 24  # the unit reads 2 °C warmer than the room: set it 2 °C higher
    assert unit_setpoint(22, 20, 23) == 19
    assert unit_setpoint(22, 35, 23) == 27  # at most 5 °C
    assert unit_setpoint(22, None, 23) == 22


def test_needs_change_has_a_deadband():
    assert not needs_change(22.6, 22) and needs_change(23.0, 22) and needs_change(22, None)


def test_plan():
    base = dict(heat_cool=False, mode=Mode.COOL, target=22, low=20, high=24, room=None, unit_room=None, running=None,
                min_temp=17, max_temp=30)
    assert plan(**base) == Plan(Mode.COOL, 22, 22)
    assert plan(**{**base, "room": 23, "unit_room": 25.4}) == Plan(Mode.COOL, 24, 24.4)
    assert plan(**{**base, "mode": Mode.FAN}) is None and plan(**{**base, "target": None}) is None
    assert plan(**{**base, "target": 29, "room": 20, "unit_room": 25}) == Plan(Mode.COOL, 30, 30)  # within range
    hc = {**base, "heat_cool": True, "room": 19}
    assert plan(**hc) == Plan(Mode.HEAT, 20, 20)
    assert plan(**{**hc, "room": 26}) == Plan(Mode.COOL, 24, 24)
    assert plan(**{**hc, "room": None}) is None
