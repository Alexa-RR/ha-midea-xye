"""Midea AC over XYE: Home Assistant as the master of a Midea XYE (RS-485) bus."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_DEVICE, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntry

from .bus import XyeBus
from .const import DOMAIN, MANUFACTURER
from .coordinator import XyeCoordinator

PLATFORMS = [Platform.BINARY_SENSOR, Platform.CLIMATE, Platform.SENSOR, Platform.SWITCH]

type XyeConfigEntry = ConfigEntry[XyeCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: XyeConfigEntry) -> bool:
    bus = XyeBus(entry.data[CONF_DEVICE])
    coordinator = XyeCoordinator(hass, entry, bus)
    await coordinator.async_load_known()
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await bus.close()
        raise
    entry.runtime_data = coordinator
    # The bus ends at the outdoor unit's X/Y/E port, which relays to the indoor units: the outdoor unit is the hub
    # device and each indoor unit is reached through it (via_device_id). Not child devices: an indoor unit is a
    # separate machine in its own room, with its own area, not a part of the outdoor unit.
    outdoor = dr.async_get(hass).async_get_or_create_from_info(
        config_entry_id=entry.entry_id,
        device_info=dr.DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_outdoor")},
            translation_key="outdoor_unit",
            manufacturer=MANUFACTURER,
            model="VRF outdoor unit (XYE)",
        ),
    )
    coordinator.outdoor_device_id = outdoor.id
    # A rescan (reconfigure) may have dropped units: remove their devices
    registry = dr.async_get(hass)
    keep = {f"{entry.entry_id}_outdoor", *(f"{entry.entry_id}_{a}" for a in coordinator.addresses)}
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if not any(domain == DOMAIN and ident in keep for domain, ident in device.identifiers):
            registry.async_remove_device(device.id)

    async def _close(_: Event) -> None:
        await bus.close()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _close))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: XyeConfigEntry) -> bool:
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.bus.close()
        await entry.runtime_data.async_save_known()
    return unloaded


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: XyeConfigEntry, device: DeviceEntry
) -> bool:
    """Allow deleting an indoor unit's device once the unit is no longer on the bus (or the outdoor unit's, never)."""
    coordinator = entry.runtime_data
    for domain, ident in device.identifiers:
        if domain != DOMAIN or ident == f"{entry.entry_id}_outdoor":
            continue
        address = int(ident.rsplit("_", 1)[1])
        return address not in coordinator.addresses or (coordinator.data or {}).get(address) is None
    return False
