"""The config flow against the simulator: scan, errors, another master, duplicates and reconfigure."""
from unittest.mock import patch

import pytest

from homeassistant import config_entries
from homeassistant.const import CONF_DEVICE
from homeassistant.data_entry_flow import FlowResultType

from custom_components.midea_xye.const import CONF_UNITS, DOMAIN
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import url


@pytest.fixture(autouse=True)
def fast_scan(monkeypatch):
    monkeypatch.setattr("custom_components.midea_xye.config_flow.LISTEN_SECONDS", 0.3)
    monkeypatch.setattr("custom_components.midea_xye.bus.SCAN_TIMEOUT", 0.03)


@pytest.fixture(autouse=True)
def no_setup():
    with patch("custom_components.midea_xye.async_setup_entry", return_value=True):
        yield


async def _run_scan(hass, result):
    assert result["type"] is FlowResultType.SHOW_PROGRESS and result["progress_action"] == "scan"
    await hass.async_block_till_done(wait_background_tasks=True)
    return await hass.config_entries.flow.async_configure(result["flow_id"])


async def test_full_flow(hass, sim):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: f" {url(sim)} "})
    result = await _run_scan(hass, result)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "units"
    assert result["description_placeholders"] == {"count": "4", "units": "0, 1, 2, 3"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_DEVICE: url(sim), CONF_UNITS: [0, 1, 2, 3]}
    assert not any(r[1] == 0xC3 for r in sim.requests)  # setup only ever queries


async def test_cannot_connect_then_recovers(hass, sim):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: "socket://127.0.0.1:1"})
    result = await _run_scan(hass, result)
    assert result["step_id"] == "user" and result["errors"] == {"base": "cannot_connect"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: url(sim)})
    result = await _run_scan(hass, result)
    assert result["step_id"] == "units"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_another_master_is_refused_without_transmitting(hass, sim):
    sim.foreign_master = True
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: url(sim)})
    result = await _run_scan(hass, result)
    assert result["step_id"] == "user" and result["errors"] == {"base": "another_master"}
    assert sim.requests == []


async def test_no_units_goes_to_troubleshooting(hass, sim):
    sim.units.clear()
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: url(sim)})
    result = await _run_scan(hass, result)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "troubleshoot"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "user"
    sim.units[5] = __import__("xye_simulator").SimUnit()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: url(sim)})
    result = await _run_scan(hass, result)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["data"][CONF_UNITS] == [5]


async def test_unexpected_error(hass, sim):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch("custom_components.midea_xye.bus.XyeBus.scan", side_effect=RuntimeError("boom")):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: url(sim)})
        result = await _run_scan(hass, result)
    assert result["errors"] == {"base": "unknown"}


async def test_same_port_twice_is_refused(hass, sim):
    MockConfigEntry(domain=DOMAIN, data={CONF_DEVICE: url(sim), CONF_UNITS: [0]}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: url(sim)})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_reconfigure_rescans(hass, sim):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_DEVICE: "socket://old:1", CONF_UNITS: [0]})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: url(sim)})
    result = await _run_scan(hass, result)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_DEVICE: url(sim), CONF_UNITS: [0, 1, 2, 3]}


async def test_reconfigure_to_a_port_in_use(hass, sim):
    MockConfigEntry(domain=DOMAIN, data={CONF_DEVICE: url(sim), CONF_UNITS: [0]}).add_to_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_DEVICE: "socket://old:1", CONF_UNITS: [0]})
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE: url(sim)})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
