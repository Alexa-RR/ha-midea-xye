"""Midea AC over XYE: Home Assistant as the master of a Midea XYE (RS-485) bus."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant

from .bus import XyeBus
from .coordinator import XyeCoordinator

PLATFORMS = [Platform.BINARY_SENSOR, Platform.CLIMATE, Platform.SENSOR, Platform.SWITCH]

type XyeConfigEntry = ConfigEntry[XyeCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: XyeConfigEntry) -> bool:
    bus = XyeBus(entry.data[CONF_DEVICE])
    coordinator = XyeCoordinator(hass, entry, bus)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await bus.close()
        raise
    entry.runtime_data = coordinator

    async def _close(_: Event) -> None:
        await bus.close()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _close))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: XyeConfigEntry) -> bool:
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.bus.close()
    return unloaded
