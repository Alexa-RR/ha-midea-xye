"""Diagnostics: each unit's last reply (raw and decoded) and the recent bus traffic."""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.core import HomeAssistant

from . import XyeConfigEntry


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: XyeConfigEntry) -> dict[str, Any]:
    coordinator = entry.runtime_data
    bus = coordinator.bus
    units: dict[str, Any] = {}
    for address, status in (coordinator.data or {}).items():
        if status is None:
            units[str(address)] = None
            continue
        decoded = asdict(status)
        decoded["raw"] = status.raw.hex(" ")
        decoded["error_codes"] = status.error_codes
        decoded["protection_codes"] = status.protection_codes
        units[str(address)] = decoded
    return {
        "entry": {"units": entry.data.get("units")},
        "bus": {
            "connected": bus.connected,
            "foreign_master_frames": bus.foreign_master_frames,
            "profile": asdict(bus.profile),
            "recent_frames": bus.last_frames,
        },
        "units": units,
    }
