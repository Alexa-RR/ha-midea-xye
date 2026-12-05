"""The integration set up against the simulator: entities, control, unavailable units, another master, unload."""
import asyncio

import pytest

from homeassistant.components.climate import (
    ATTR_FAN_MODE,
    ATTR_HVAC_MODE,
    ATTR_PRESET_MODE,
    ATTR_SWING_MODE,
    DOMAIN as CLIMATE,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, CONF_DEVICE, STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from custom_components.midea_xye.const import CONF_UNITS, DOMAIN
from custom_components.midea_xye.diagnostics import async_get_config_entry_diagnostics
from custom_components.midea_xye.xye import Mode
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import url

CLIMATE_1 = "climate.indoor_unit_1"


@pytest.fixture
async def entry(hass, sim, monkeypatch):
    monkeypatch.setattr("custom_components.midea_xye.bus.RESPONSE_TIMEOUT", 0.2)
    sim.units[1].mode = Mode.COOL
    sim.units[1].setpoint = 22
    entry = MockConfigEntry(domain=DOMAIN, title="Midea XYE", data={CONF_DEVICE: url(sim), CONF_UNITS: [0, 1, 2, 3]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)


async def _climate(hass, service, **data):
    await hass.services.async_call(CLIMATE, service, {ATTR_ENTITY_ID: CLIMATE_1, **data}, blocking=True)


async def test_devices_and_state(hass, entry):
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    outdoor = next(d for d in devices if d.name == "Outdoor unit")
    indoor = sorted((d for d in devices if d is not outdoor), key=lambda d: d.name)
    assert [d.name for d in indoor] == [f"Indoor unit {a}" for a in range(4)]
    assert all(d.via_device_id == outdoor.id for d in indoor)  # each indoor unit is reached through the outdoor unit
    assert outdoor.via_device_id is None
    state = hass.states.get(CLIMATE_1)
    assert state.state == HVACMode.COOL
    assert state.attributes["temperature"] == 22 and state.attributes["current_temperature"] == 23.5
    assert state.attributes["fan_mode"] == "auto" and state.attributes["swing_mode"] == "off"
    assert hass.states.get("sensor.indoor_unit_1_coil_inlet_temperature").state == "12.0"
    assert hass.states.get("sensor.indoor_unit_1_error_code").state == "none"
    assert hass.states.get("binary_sensor.indoor_unit_1_fault").state == "off"


async def test_control(hass, entry, sim):
    await _climate(hass, "set_temperature", **{ATTR_TEMPERATURE: 25.4})
    assert sim.units[1].setpoint == 25 and hass.states.get(CLIMATE_1).attributes["temperature"] == 25
    await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.HEAT})
    assert sim.units[1].mode == Mode.HEAT and hass.states.get(CLIMATE_1).state == HVACMode.HEAT
    await _climate(hass, "set_fan_mode", **{ATTR_FAN_MODE: "high"})
    assert sim.sets[-1][2] == 0x01
    await _climate(hass, "set_swing_mode", **{ATTR_SWING_MODE: "on"})
    await _climate(hass, "set_preset_mode", **{ATTR_PRESET_MODE: "eco"})
    assert sim.units[1].flags == 0x05
    await _climate(hass, "turn_off")
    assert hass.states.get(CLIMATE_1).state == HVACMode.OFF
    await _climate(hass, "turn_on")
    assert hass.states.get(CLIMATE_1).state == HVACMode.HEAT  # back to the last mode
    # every set carried the whole state: setpoint 25 and the flags survived the later changes
    assert sim.sets[-1] == (1, Mode.HEAT, 0x01, 25, 0x05)


async def test_aux_heat_switch(hass, entry, sim):
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    entity_id = "switch.indoor_unit_1_auxiliary_heat"
    assert registry.async_get(entity_id).disabled_by is not None
    registry.async_update_entity(entity_id, disabled_by=None)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call("switch", "turn_on", {ATTR_ENTITY_ID: entity_id}, blocking=True)
    assert sim.units[1].flags == 0x02 and hass.states.get(entity_id).state == "on"
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: entity_id}, blocking=True)
    assert sim.units[1].flags == 0


async def test_unit_that_stops_answering_goes_unavailable(hass, entry, sim, monkeypatch):
    coordinator = entry.runtime_data
    del sim.units[2]
    await coordinator.async_refresh()
    assert hass.states.get("climate.indoor_unit_2").state != STATE_UNAVAILABLE  # one miss is not enough
    monkeypatch.setattr("custom_components.midea_xye.const.UNAVAILABLE_AFTER", 0)
    await coordinator.async_refresh()
    assert hass.states.get("climate.indoor_unit_2").state == STATE_UNAVAILABLE
    assert hass.states.get(CLIMATE_1).state == HVACMode.COOL
    with pytest.raises(HomeAssistantError, match="unit 2 is not answering"):
        await coordinator.async_set_unit(2, mode=Mode.COOL)


async def test_write_failure_is_reported(hass, entry, sim):
    sim.drop_next = 1
    with pytest.raises(HomeAssistantError, match="indoor unit 1"):
        await _climate(hass, "set_temperature", **{ATTR_TEMPERATURE: 20})


async def test_another_master_stops_transmitting_and_raises_a_repair(hass, entry, sim):
    sim.foreign_master = True
    await asyncio.sleep(0.5)
    sent = len(sim.requests)
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert len(sim.requests) == sent  # nothing transmitted while the other master is there
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"another_master_{entry.entry_id}")
    assert hass.states.get(CLIMATE_1).state == STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError, match="Another master"):
        await entry.runtime_data.async_set_unit(1, setpoint=20)
    assert len(sim.requests) == sent


async def test_setup_retries_when_nothing_answers(hass, sim, monkeypatch):
    monkeypatch.setattr("custom_components.midea_xye.const.UNAVAILABLE_AFTER", 0)
    monkeypatch.setattr("custom_components.midea_xye.bus.RESPONSE_TIMEOUT", 0.05)
    sim.units.clear()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_DEVICE: url(sim), CONF_UNITS: [0]})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_retries_when_the_port_is_gone(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_DEVICE: "socket://127.0.0.1:1", CONF_UNITS: [0]})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_diagnostics(hass, entry):
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["units"]["1"]["setpoint"] == 22 and diag["units"]["1"]["raw"].startswith("aa c0")
    assert diag["bus"]["recent_frames"]


async def test_unload(hass, entry):
    bus = entry.runtime_data.bus
    assert bus.connected
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert not bus.connected


async def test_a_setting_shows_at_once_and_holds_until_the_unit_reports_it(hass, entry, sim):
    """Like a VRF outdoor unit: the set's reply and the next polls still show the old state for a while."""
    sim.apply_delay = 0.5
    await _climate(hass, "set_temperature", **{ATTR_TEMPERATURE: 26})
    assert hass.states.get(CLIMATE_1).attributes["temperature"] == 26  # at once, from the request
    await _climate(hass, "set_fan_mode", **{ATTR_FAN_MODE: "high"})  # a second change builds on the first
    assert sim.sets[-1] == (1, Mode.COOL, 0x01, 26, 0)
    coordinator = entry.runtime_data
    await coordinator.async_refresh()
    assert sim.units[1].setpoint == 22  # the unit still reports the old state...
    state = hass.states.get(CLIMATE_1)
    assert state.attributes["temperature"] == 26 and state.attributes["fan_mode"] == "high"  # ...not shown
    await asyncio.sleep(0.6)
    await coordinator.async_refresh()
    assert sim.units[1].setpoint == 26 and not coordinator._requests  # taken: the unit's own state from here on
    sim.units[1].setpoint = 23  # a change at the wall controller shows as usual
    await coordinator.async_refresh()
    assert hass.states.get(CLIMATE_1).attributes["temperature"] == 23


async def test_a_setting_the_unit_never_takes_is_dropped(hass, entry, sim, caplog):
    from dataclasses import replace

    sim.apply_delay = None
    await _climate(hass, "set_temperature", **{ATTR_TEMPERATURE: 27})
    assert hass.states.get(CLIMATE_1).attributes["temperature"] == 27
    coordinator = entry.runtime_data
    coordinator._requests[1] = replace(coordinator._requests[1], until=0)  # the hold has run out
    await coordinator.async_refresh()
    assert hass.states.get(CLIMATE_1).attributes["temperature"] == 22
    assert "did not take the setting" in caplog.text


async def test_turning_off_is_taken_whatever_the_fan_reports(hass, entry, sim):
    await _climate(hass, "turn_off")
    sim.units[1].fan = 0x00  # off units report no fan
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE_1).state == HVACMode.OFF and not entry.runtime_data._requests


async def test_a_mode_without_the_power_bit_is_off(hass, entry, sim):
    sim.units[1].mode = 0x08  # cool, switching off: seen on a real VRF bus
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE_1).state == HVACMode.OFF


async def test_unit_availability_is_logged_once(hass, entry, sim, monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO)
    saved = sim.units.pop(2)
    monkeypatch.setattr("custom_components.midea_xye.const.UNAVAILABLE_AFTER", 0)
    for _ in range(2):
        await entry.runtime_data.async_refresh()
    assert caplog.text.count("Indoor unit 2 is not answering") == 1
    sim.units[2] = saved
    await entry.runtime_data.async_refresh()
    assert "Indoor unit 2 is answering again" in caplog.text


async def test_devices_of_units_no_longer_configured_are_removed(hass, entry):
    registry = dr.async_get(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_UNITS: [0, 1]})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    names = sorted(d.name for d in dr.async_entries_for_config_entry(registry, entry.entry_id))
    assert names == ["Indoor unit 0", "Indoor unit 1", "Outdoor unit"]


async def test_only_a_unit_that_is_gone_can_be_deleted(hass, entry, sim, monkeypatch):
    from custom_components.midea_xye import async_remove_config_entry_device

    registry = dr.async_get(hass)
    devices = {d.name: d for d in dr.async_entries_for_config_entry(registry, entry.entry_id)}
    assert not await async_remove_config_entry_device(hass, entry, devices["Indoor unit 1"])
    assert not await async_remove_config_entry_device(hass, entry, devices["Outdoor unit"])
    del sim.units[1]
    monkeypatch.setattr("custom_components.midea_xye.const.UNAVAILABLE_AFTER", 0)
    await entry.runtime_data.async_refresh()
    assert await async_remove_config_entry_device(hass, entry, devices["Indoor unit 1"])


async def test_error_code_states_are_lowercase_keys(hass, entry, sim):
    sim.units[1].errors = 0x0102  # E1 and E8: the lowest is shown
    await entry.runtime_data.async_refresh()
    state = hass.states.get("sensor.indoor_unit_1_error_code")
    assert state.state == "e1" and "e1" in state.attributes["options"]
