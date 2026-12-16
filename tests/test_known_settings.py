"""A set always carries the whole state: values a unit does not report are never made up."""
import pytest
from homeassistant.components.climate import ATTR_FAN_MODE, ATTR_HVAC_MODE, HVACMode
from homeassistant.components.climate import DOMAIN as CLIMATE
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, CONF_DEVICE
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.midea_xye.const import CONF_UNITS, DOMAIN
from custom_components.midea_xye.xye import Mode

from .conftest import url

CLIMATE_1 = "climate.indoor_unit_1"


@pytest.fixture
async def entry(hass, sim, monkeypatch):
    monkeypatch.setattr("custom_components.midea_xye.bus.RESPONSE_TIMEOUT", 0.2)
    entry = MockConfigEntry(domain=DOMAIN, title="Midea XYE", data={CONF_DEVICE: url(sim), CONF_UNITS: [1]})
    entry.add_to_hass(hass)
    return entry


async def _setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _climate(hass, service, **data):
    await hass.services.async_call(CLIMATE, service, {ATTR_ENTITY_ID: CLIMATE_1, **data}, blocking=True)


async def test_turning_on_with_a_fan_never_seen_is_refused_until_one_is_chosen(hass, entry, sim):
    sim.units[1].mode, sim.units[1].fan = Mode.OFF, 0x00  # off with a manual speed: no fan reported
    await _setup(hass, entry)
    assert hass.states.get(CLIMATE_1).attributes[ATTR_FAN_MODE] is None  # unknown, not "low"
    with pytest.raises(ServiceValidationError) as err:
        await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.COOL})
    assert err.value.translation_key == "fan_unknown" and sim.sets == []
    await _climate(hass, "set_fan_mode", **{ATTR_FAN_MODE: "high"})  # chosen while off: sent with off, remembered
    assert sim.sets[-1][1:3] == (Mode.OFF, 0x01)
    sim.units[1].fan = 0x00
    await entry.runtime_data.async_refresh()
    await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.COOL})
    assert sim.sets[-1][1:3] == (Mode.COOL, 0x01)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_the_fan_a_unit_had_is_sent_when_it_is_turned_on_again(hass, entry, sim):
    sim.units[1].mode, sim.units[1].fan = Mode.COOL, 0x02  # running at medium
    await _setup(hass, entry)
    sim.units[1].mode, sim.units[1].fan = Mode.OFF, 0x00  # switched off at the wall
    await entry.runtime_data.async_refresh()
    assert hass.states.get(CLIMATE_1).attributes[ATTR_FAN_MODE] == "medium"
    await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.HEAT})
    assert sim.sets[-1][1:3] == (Mode.HEAT, 0x02)  # medium, not a made-up low
    await hass.config_entries.async_unload(entry.entry_id)


async def test_leaving_fan_mode_without_a_known_setpoint_is_refused(hass, entry, sim):
    sim.units[1].mode, sim.units[1].setpoint = Mode.FAN, 0xFF  # no setpoint in fan mode
    await _setup(hass, entry)
    with pytest.raises(ServiceValidationError) as err:
        await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.COOL})
    assert err.value.translation_key == "setpoint_unknown" and sim.sets == []
    await _climate(hass, "set_temperature", **{ATTR_TEMPERATURE: 23})  # in fan mode: sent as 0xFF, remembered
    assert sim.sets[-1][1] == Mode.FAN
    await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.COOL})
    assert sim.sets[-1][1] == Mode.COOL and sim.sets[-1][3] == 23
    await hass.config_entries.async_unload(entry.entry_id)


async def test_switching_off_always_works(hass, entry, sim):
    sim.units[1].mode, sim.units[1].fan, sim.units[1].setpoint = Mode.FAN, 0x00, 0xFF  # fan idle, no setpoint
    await _setup(hass, entry)
    await _climate(hass, "turn_off")
    assert sim.sets[-1][1:4] == (Mode.OFF, 0x80, 0xFF)  # the unit cannot act on them while off
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_mode_home_assistant_does_not_know_is_not_overwritten(hass, entry, sim):
    sim.units[1].mode = 0x90  # not a mode this integration knows
    await _setup(hass, entry)
    with pytest.raises(ServiceValidationError) as err:
        await _climate(hass, "set_fan_mode", **{ATTR_FAN_MODE: "high"})
    assert err.value.translation_key == "mode_unknown" and sim.sets == []
    await hass.config_entries.async_unload(entry.entry_id)


async def test_known_settings_survive_a_restart(hass, entry, sim, hass_storage):
    sim.units[1].mode, sim.units[1].fan, sim.units[1].setpoint = Mode.COOL, 0x01, 21
    await _setup(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)  # saves what it knows
    await hass.async_block_till_done()
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["1"] == {"fan": 0x01, "setpoint": 21}
    sim.units[1].mode, sim.units[1].fan = Mode.OFF, 0x00
    await _setup(hass, entry)
    assert hass.states.get(CLIMATE_1).attributes[ATTR_FAN_MODE] == "high"
    await _climate(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: HVACMode.COOL})
    assert sim.sets[-1][1:4] == (Mode.COOL, 0x01, 21)
    await hass.config_entries.async_unload(entry.entry_id)
