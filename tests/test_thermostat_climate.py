"""The climate entity as a thermostat against the simulator: heat/cool range, room sensor, what the unit is doing,
changes at the wall controller, and the options flow that picks a room sensor."""
import pytest

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    DOMAIN as CLIMATE,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, ATTR_UNIT_OF_MEASUREMENT, CONF_DEVICE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError

from custom_components.midea_xye.const import CONF_ROOM_SENSORS, CONF_UNITS, DOMAIN
from custom_components.midea_xye.xye import Mode
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import url

CLIMATE_1 = "climate.indoor_unit_1"
ROOM = "sensor.living_room_temperature"


async def _setup(hass, sim, monkeypatch, options=None):
    monkeypatch.setattr("custom_components.midea_xye.bus.RESPONSE_TIMEOUT", 0.2)
    sim.units[1].mode = Mode.COOL
    sim.units[1].setpoint = 22
    entry = MockConfigEntry(
        domain=DOMAIN, title="Midea XYE", data={CONF_DEVICE: url(sim), CONF_UNITS: [0, 1, 2, 3]}, options=options or {}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def entry(hass, sim, monkeypatch):
    entry = await _setup(hass, sim, monkeypatch)
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.fixture
async def sensor_entry(hass, sim, monkeypatch):
    hass.states.async_set(ROOM, "21.5", {ATTR_UNIT_OF_MEASUREMENT: "°C", "device_class": "temperature"})
    entry = await _setup(hass, sim, monkeypatch, {CONF_ROOM_SENSORS: {"1": ROOM}})
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)


async def _climate(hass, service, **data):
    await hass.services.async_call(CLIMATE, service, {ATTR_ENTITY_ID: CLIMATE_1, **data}, blocking=True)


async def _refresh(hass, entry):
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def test_hvac_action_follows_the_coil(hass, entry, sim):
    assert hass.states.get(CLIMATE_1).attributes["hvac_action"] == HVACAction.COOLING  # coil ~10 °C under the air
    sim.units[1].coil_in = sim.units[1].coil_out = 23
    await _refresh(hass, entry)
    assert hass.states.get(CLIMATE_1).attributes["hvac_action"] == HVACAction.IDLE
    sim.units[1].mode = Mode.OFF
    await _refresh(hass, entry)
    assert hass.states.get(CLIMATE_1).attributes["hvac_action"] == HVACAction.OFF


async def test_heat_cool_range(hass, entry, sim):
    await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.HEAT_COOL})
    state = hass.states.get(CLIMATE_1)
    assert state.state == HVACMode.HEAT_COOL and state.attributes["temperature"] is None
    assert (state.attributes["target_temp_low"], state.attributes["target_temp_high"]) == (20, 24)
    assert (sim.units[1].mode, sim.units[1].setpoint) == (Mode.COOL, 24)  # 23.5 °C: cool to the top of the range
    await _climate(hass, "set_temperature", **{ATTR_TARGET_TEMP_LOW: 18, ATTR_TARGET_TEMP_HIGH: 22})
    assert (sim.units[1].mode, sim.units[1].setpoint) == (Mode.COOL, 22)
    sim.units[1].room = 17.5  # in the range's margin: keep cooling (the unit rests)
    await _refresh(hass, entry)
    assert sim.units[1].mode == Mode.COOL
    sim.units[1].room = 16.5  # a degree under the range: heat to its bottom
    await _refresh(hass, entry)
    assert (sim.units[1].mode, sim.units[1].setpoint) == (Mode.HEAT, 18)
    assert hass.states.get(CLIMATE_1).state == HVACMode.HEAT_COOL
    await _climate(hass, "set_temperature", **{ATTR_TEMPERATURE: 21})  # one temperature: a range around it
    state = hass.states.get(CLIMATE_1)
    assert (state.attributes["target_temp_low"], state.attributes["target_temp_high"]) == (20, 22)
    with pytest.raises(ServiceValidationError, match="at least 2 °C apart"):
        await _climate(hass, "set_temperature", **{ATTR_TARGET_TEMP_LOW: 21, ATTR_TARGET_TEMP_HIGH: 22})


async def test_heat_cool_from_off_and_back_on(hass, entry, sim):
    await _climate(hass, "turn_off")
    sim.units[1].room = 18
    await _refresh(hass, entry)
    await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.HEAT_COOL})
    assert (sim.units[1].mode, sim.units[1].setpoint) == (Mode.HEAT, 20)
    await _refresh(hass, entry)
    await _climate(hass, "turn_off")
    await _refresh(hass, entry)
    assert hass.states.get(CLIMATE_1).state == HVACMode.OFF
    await _climate(hass, "turn_on")
    assert hass.states.get(CLIMATE_1).state == HVACMode.HEAT_COOL


async def test_a_change_at_the_wall_controller_wins(hass, entry, sim):
    await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.HEAT_COOL})
    await _refresh(hass, entry)
    assert hass.states.get(CLIMATE_1).state == HVACMode.HEAT_COOL
    sim.units[1].setpoint = 26  # someone at the wall
    await _refresh(hass, entry)
    state = hass.states.get(CLIMATE_1)
    assert state.state == HVACMode.COOL and state.attributes["temperature"] == 26
    assert sim.units[1].setpoint == 26  # and Home Assistant leaves it


async def test_room_sensor(hass, sensor_entry, sim):
    state = hass.states.get(CLIMATE_1)
    assert state.attributes["current_temperature"] == 21.5 and state.attributes["temperature"] == 22
    # the unit reads 23.5 °C where it is, 2 °C over the room: it is set 2 °C higher so the room gets to 22
    assert sim.units[1].setpoint == 24
    assert hass.states.get("sensor.indoor_unit_1_unit_setpoint").state == "24"
    await _climate(hass, "set_temperature", **{ATTR_TEMPERATURE: 21})
    assert sim.units[1].setpoint == 23 and hass.states.get(CLIMATE_1).attributes["temperature"] == 21
    hass.states.async_set(ROOM, "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE_1).attributes["current_temperature"] == 23.5  # the unit's own, meanwhile
    hass.states.async_set(ROOM, "71.6", {ATTR_UNIT_OF_MEASUREMENT: "°F"})
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE_1).attributes["current_temperature"] == 22


async def test_room_sensor_target_follows_the_wall_controller(hass, sensor_entry, sim):
    await _refresh(hass, sensor_entry)
    sim.units[1].setpoint = 25
    await _refresh(hass, sensor_entry)
    assert hass.states.get(CLIMATE_1).attributes["temperature"] == 25


async def test_options_flow_sets_and_clears_a_room_sensor(hass, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
    labels = [o["label"] for o in result["data_schema"].schema["unit"].config["options"]]
    assert labels == ["Indoor unit 0", "Indoor unit 1", "Indoor unit 2", "Indoor unit 3"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"unit": "1"})
    assert result["step_id"] == "room_sensor"
    hass.states.async_set(ROOM, "21.5", {ATTR_UNIT_OF_MEASUREMENT: "°C", "device_class": "temperature"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"room_sensor": ROOM})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options == {CONF_ROOM_SENSORS: {"1": ROOM}}
    assert hass.states.get(CLIMATE_1).attributes["current_temperature"] == 21.5  # reloaded with the sensor
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"unit": "1"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()
    assert entry.options == {CONF_ROOM_SENSORS: {}}
