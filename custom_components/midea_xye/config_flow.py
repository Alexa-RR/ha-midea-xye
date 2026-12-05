"""Setup: pick the serial port (or bridge URL), check nobody else is master, scan the bus for indoor units."""
from __future__ import annotations

import asyncio
from typing import Any

import probatio

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_DEVICE
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SerialPortSelector,
)

from .bus import XyeBus, XyeConnectionError, XyeForeignMaster
from .const import CONF_ROOM_SENSORS, CONF_UNITS, DOMAIN, LISTEN_SECONDS, LOGGER
from .xye import UnitStatus

DATA_SCHEMA = probatio.Schema({probatio.Required(CONF_DEVICE): SerialPortSelector()})
CONF_UNIT = "unit"
CONF_ROOM_SENSOR = "room_sensor"
ROOM_SENSOR_SCHEMA = probatio.Schema(
    {
        probatio.Optional(CONF_ROOM_SENSOR): EntitySelector(
            EntitySelectorConfig(filter={"domain": "sensor", "device_class": "temperature"})
        )
    }
)


class XyeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Config flow for Midea AC over XYE."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> XyeOptionsFlow:
        return XyeOptionsFlow()

    def __init__(self) -> None:
        self._device: str | None = None
        self._error: str | None = None
        self._found: dict[int, UnitStatus] = {}
        self._scan_task: asyncio.Task[dict[int, UnitStatus]] | None = None

    @property
    def _form_step(self) -> str:
        return "reconfigure" if self.source == SOURCE_RECONFIGURE else "user"

    def _show_form(self) -> ConfigFlowResult:
        errors = {"base": self._error} if self._error else {}
        self._error = None
        device = self._device
        if device is None and self.source == SOURCE_RECONFIGURE:
            device = self._get_reconfigure_entry().data[CONF_DEVICE]
        return self.async_show_form(
            step_id=self._form_step,
            data_schema=self.add_suggested_values_to_schema(DATA_SCHEMA, {CONF_DEVICE: device} if device else {}),
            errors=errors,
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._show_form()
        self._device = user_input[CONF_DEVICE].strip()
        self._async_abort_entries_match({CONF_DEVICE: self._device})
        return await self.async_step_scan()

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._show_form()
        self._device = user_input[CONF_DEVICE].strip()
        entry = self._get_reconfigure_entry()
        for other in self._async_current_entries(include_ignore=False):
            if other.entry_id != entry.entry_id and other.data.get(CONF_DEVICE) == self._device:
                return self.async_abort(reason="already_configured")
        return await self.async_step_scan()

    async def _async_scan(self) -> dict[int, UnitStatus]:
        assert self._device is not None
        bus = XyeBus(self._device)
        try:
            if await bus.listen(LISTEN_SECONDS):
                raise XyeForeignMaster("another master is polling this bus")
            return await bus.scan(progress=self.async_update_progress)
        finally:
            await bus.close()

    async def async_step_scan(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Listen for another master, then query every address (about 20 s), with a progress bar."""
        if self._scan_task is None:
            self._scan_task = self.hass.async_create_task(self._async_scan(), eager_start=False)
        if not self._scan_task.done():
            return self.async_show_progress(step_id="scan", progress_action="scan", progress_task=self._scan_task)
        task, self._scan_task = self._scan_task, None
        try:
            self._found = task.result()
        except XyeForeignMaster:
            self._error = "another_master"
        except XyeConnectionError:
            self._error = "cannot_connect"
        except Exception:
            LOGGER.exception("Unexpected error scanning the XYE bus")
            self._error = "unknown"
        if self._error:
            return self.async_show_progress_done(next_step_id=self._form_step)
        if not self._found:
            return self.async_show_progress_done(next_step_id="troubleshoot")
        return self.async_show_progress_done(next_step_id="units")

    async def async_step_troubleshoot(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The port opened but no indoor unit answered: wiring and adapter checks, then back to the port."""
        if user_input is None:
            return self.async_show_form(step_id="troubleshoot")
        return self._show_form()

    async def async_step_units(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the units found and confirm."""
        assert self._device is not None
        units = sorted(self._found)
        if user_input is None:
            return self.async_show_form(
                step_id="units",
                description_placeholders={"count": str(len(units)), "units": ", ".join(map(str, units))},
            )
        data = {CONF_DEVICE: self._device, CONF_UNITS: units}
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data=data)
        return self.async_create_entry(title="Midea XYE", data=data)


class XyeOptionsFlow(OptionsFlowWithReload):
    """Per indoor unit: a temperature sensor in the room, for the thermostat to steer by."""

    def __init__(self) -> None:
        self._unit: str | None = None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick the indoor unit (listed by its device name)."""
        if user_input is not None:
            self._unit = user_input[CONF_UNIT]
            return await self.async_step_room_sensor()
        registry = dr.async_get(self.hass)
        options: list[SelectOptionDict] = []
        for address in self.config_entry.data[CONF_UNITS]:
            device = registry.async_get_device_by_identifier(
                (DOMAIN, f"{self.config_entry.entry_id}_{address}"), self.config_entry.entry_id
            )
            name = (device.name_by_user or device.name) if device else None
            options.append(SelectOptionDict(value=str(address), label=name or f"Indoor unit {address}"))
        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_UNIT): SelectSelector(SelectSelectorConfig(options=options))}
            ),
        )

    async def async_step_room_sensor(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose the unit's room sensor, or clear it to use the unit's own."""
        assert self._unit is not None
        sensors: dict[str, str] = dict(self.config_entry.options.get(CONF_ROOM_SENSORS, {}))
        if user_input is not None:
            if sensor := user_input.get(CONF_ROOM_SENSOR):
                sensors[self._unit] = sensor
            else:
                sensors.pop(self._unit, None)
            return self.async_create_entry(data={**self.config_entry.options, CONF_ROOM_SENSORS: sensors})
        current = {CONF_ROOM_SENSOR: sensors[self._unit]} if self._unit in sensors else {}
        return self.async_show_form(
            step_id="room_sensor",
            data_schema=self.add_suggested_values_to_schema(ROOM_SENSOR_SCHEMA, current),
        )
