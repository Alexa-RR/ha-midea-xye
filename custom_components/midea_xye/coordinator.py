"""Polls the indoor units on the bus and sends their settings."""
from __future__ import annotations

from dataclasses import dataclass, replace
import time
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .bus import XyeBus, XyeConnectionError, XyeError, XyeForeignMaster, XyeProtocolError, XyeTimeout
from . import const
from .const import CONF_UNITS, DOMAIN, ISSUE_ANOTHER_MASTER, LOGGER, SCAN_INTERVAL
from .xye import FLAG_AUX_HEAT, FLAG_ECO, FLAG_SWING, Fan, Mode, UnitStatus

if TYPE_CHECKING:
    from . import XyeConfigEntry

KNOWN_FLAGS = FLAG_ECO | FLAG_AUX_HEAT | FLAG_SWING


def fan_of(status: UnitStatus) -> Fan:
    """The fan setting to send back for a unit's current state."""
    if status.fan_auto:
        return Fan.AUTO
    return {1: Fan.HIGH, 2: Fan.MEDIUM}.get(status.fan_speed, Fan.LOW)


@dataclass(frozen=True, slots=True)
class Request:
    """A state sent to a unit, shown until the unit reports it."""

    mode: Mode
    fan: Fan
    setpoint: int
    flags: int
    until: float  # time.monotonic() after which the unit's real state is shown again

    def taken(self, status: UnitStatus) -> bool:
        """Whether the unit reports this state (off is off, whatever its fan and flags; fan mode has no setpoint)."""
        if self.mode == Mode.OFF:
            return not status.powered
        if status.mode != self.mode:
            return False
        fan_ok = status.fan_auto if self.fan == Fan.AUTO else not status.fan_auto and status.fan_speed == self.fan
        setpoint_ok = self.mode == Mode.FAN or status.setpoint == self.setpoint
        return fan_ok and setpoint_ok and status.flags & KNOWN_FLAGS == self.flags

    def shown_over(self, status: UnitStatus) -> UnitStatus:
        """The unit's status with this request's settings in place of the reported ones."""
        return replace(
            status,
            mode=self.mode,
            fan=Fan.AUTO | status.fan_speed if self.fan == Fan.AUTO else self.fan,
            setpoint=status.setpoint if self.mode == Mode.FAN else self.setpoint,
            flags=status.flags & ~KNOWN_FLAGS | self.flags,
        )


class XyeCoordinator(DataUpdateCoordinator[dict[int, UnitStatus | None]]):
    """One bus: queries every configured unit each interval; a unit that stops answering goes unavailable on its own,
    a bus that does not answer at all (or another master on it) fails the update."""

    config_entry: XyeConfigEntry

    def __init__(self, hass: HomeAssistant, entry: XyeConfigEntry, bus: XyeBus) -> None:
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=SCAN_INTERVAL,
            always_update=False,
        )
        self.bus = bus
        self.addresses: list[int] = list(entry.data[CONF_UNITS])
        self._last_answer = dict.fromkeys(self.addresses, time.monotonic())
        self._requests: dict[int, Request] = {}
        self.outdoor_device_id: str | None = None  # the hub device, registered at setup
        bus.on_foreign_master = self._foreign_master_heard

    def _foreign_master_heard(self, frame: bytes) -> None:
        if not ir.async_get(self.hass).async_get_issue(DOMAIN, self._issue_id):
            LOGGER.warning("Another XYE master is polling %s (%s); not transmitting", self.bus.url, frame.hex(" "))
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self._issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_ANOTHER_MASTER,
                translation_placeholders={"title": self.config_entry.title},
                config_entry_id=self.config_entry.entry_id,
            )

    @property
    def _issue_id(self) -> str:
        return f"{ISSUE_ANOTHER_MASTER}_{self.config_entry.entry_id}"

    async def _async_update_data(self) -> dict[int, UnitStatus | None]:
        data: dict[int, UnitStatus | None] = dict(self.data or dict.fromkeys(self.addresses))
        answered = False
        for address in self.addresses:
            try:
                status = await self.bus.query(address)
            except XyeForeignMaster as err:
                raise UpdateFailed(translation_domain=DOMAIN, translation_key="another_master") from err
            except XyeConnectionError as err:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="cannot_connect", translation_placeholders={"error": str(err)}
                ) from err
            except (XyeTimeout, XyeProtocolError) as err:
                LOGGER.debug("Unit %s: %s", address, err)
                if self._silent(address):
                    if data.get(address) is not None:
                        LOGGER.info("Indoor unit %s is not answering", address)
                    data[address] = None
                    self._requests.pop(address, None)
            else:
                answered = True
                self._last_answer[address] = time.monotonic()
                if address in data and data[address] is None and self.data is not None:
                    LOGGER.info("Indoor unit %s is answering again", address)
                data[address] = self._shown(address, status)
        if not self.bus.foreign_master_active:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        if not answered and all(self._silent(address) for address in self.addresses):
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="no_reply")
        return data

    def pending(self, address: int) -> bool:
        """Whether a setting sent to the unit is still on its way (not reported by the unit yet)."""
        return address in self._requests

    def _silent(self, address: int) -> bool:
        return time.monotonic() - self._last_answer[address] >= const.UNAVAILABLE_AFTER

    def _shown(self, address: int, status: UnitStatus) -> UnitStatus:
        """What Home Assistant shows for a unit: its reported status, or a setting sent to it that it has not
        reported yet (a VRF outdoor unit passes it on and refreshes its copy of the unit's state only every ~12 s)."""
        request = self._requests.get(address)
        if request is None:
            return status
        if request.taken(status):
            del self._requests[address]
            return status
        if time.monotonic() < request.until:
            return request.shown_over(status)
        del self._requests[address]
        LOGGER.warning("Indoor unit %s did not take the setting sent to it; showing its own state again", address)
        return status

    async def async_set_unit(
        self,
        address: int,
        *,
        mode: Mode | None = None,
        fan: Fan | None = None,
        setpoint: int | None = None,
        flags: int | None = None,
    ) -> None:
        """Send a unit its complete state with the given changes (XYE has no partial update)."""
        status = (self.data or {}).get(address)
        if status is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="unit_unavailable", translation_placeholders={"address": str(address)}
            )
        # status is what Home Assistant shows, so a change made while an earlier one is still on its way builds on it
        request = Request(
            mode=mode if mode is not None else Mode(status.mode) if status.mode in Mode._value2member_map_ else Mode.OFF,
            fan=fan_of(status) if fan is None else fan,
            setpoint=setpoint if setpoint is not None else (status.setpoint or 24),
            flags=(status.flags if flags is None else flags) & KNOWN_FLAGS,
            until=time.monotonic() + const.REQUEST_HOLD,
        )
        try:
            new = await self.bus.set_state(
                address, mode=request.mode, fan=request.fan, setpoint=request.setpoint, flags=request.flags
            )
        except XyeForeignMaster as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="another_master") from err
        except XyeError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"address": str(address), "error": str(err)},
            ) from err
        self._last_answer[address] = time.monotonic()
        self._requests[address] = request
        self.async_set_updated_data({**(self.data or {}), address: self._shown(address, new)})
