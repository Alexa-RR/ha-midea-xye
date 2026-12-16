"""Polls the indoor units on the bus and sends their settings."""
from __future__ import annotations

from dataclasses import dataclass, replace
import time
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .bus import XyeBus, XyeConnectionError, XyeError, XyeForeignMaster, XyeProtocolError, XyeTimeout
from . import const
from .const import CONF_UNITS, DOMAIN, ISSUE_ANOTHER_MASTER, LOGGER, SCAN_INTERVAL
from .xye import FLAG_AUX_HEAT, FLAG_ECO, FLAG_SWING, Fan, Mode, UnitStatus

if TYPE_CHECKING:
    from . import XyeConfigEntry

KNOWN_FLAGS = FLAG_ECO | FLAG_AUX_HEAT | FLAG_SWING
STORE_VERSION = 1
SAVE_DELAY = 10  # s


def fan_of(status: UnitStatus) -> Fan | None:
    """The fan setting a unit reports, or None when it reports none: a unit that is off or whose fan is idle shows
    0x00 (auto stays visible in bit 7). Low is 0x04; one source's 0x03 is taken as low too."""
    if status.fan_auto:
        return Fan.AUTO
    return {1: Fan.HIGH, 2: Fan.MEDIUM, 3: Fan.LOW, 4: Fan.LOW}.get(status.fan_speed)


@dataclass(slots=True)
class Known:
    """A unit's last fan setting and setpoint, as it reported them or as they were sent to it. A set request always
    carries the whole state, and a unit that is off (fan) or in fan mode (setpoint) does not report them."""

    fan: Fan | None = None
    setpoint: int | None = None


@dataclass(frozen=True, slots=True)
class Request:
    """A state sent to a unit, shown until the unit reports it."""

    mode: Mode
    fan: Fan
    setpoint: int | None  # None: only when switching off (sent as 0xFF)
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
            setpoint=status.setpoint if self.mode == Mode.FAN or self.setpoint is None else self.setpoint,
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
        self._known: dict[int, Known] = {address: Known() for address in self.addresses}
        self._store: Store[dict[str, dict[str, int | None]]] = Store(hass, STORE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.outdoor_device_id: str | None = None  # the hub device, registered at setup
        bus.on_foreign_master = self._foreign_master_heard

    async def async_load_known(self) -> None:
        """The fan settings and setpoints remembered before a restart (units that are off do not report a fan)."""
        stored = await self._store.async_load() or {}
        for address, known in self._known.items():
            saved = stored.get(str(address), {})
            fan = saved.get("fan")
            known.fan = Fan(fan) if fan in Fan._value2member_map_ else None
            known.setpoint = saved.get("setpoint")

    async def async_save_known(self) -> None:
        """Unload: write what is known now (a delayed save is otherwise only written when Home Assistant stops)."""
        await self._store.async_save(self._stored())

    def known(self, address: int) -> Known:
        return self._known[address]

    def _remember(self, address: int, fan: Fan | None, setpoint: int | None) -> None:
        known = self._known[address]
        changed = False
        if fan is not None and fan != known.fan:
            known.fan, changed = fan, True
        if setpoint is not None and setpoint != known.setpoint:
            known.setpoint, changed = setpoint, True
        if changed:
            self._store.async_delay_save(self._stored, SAVE_DELAY)

    def _stored(self) -> dict[str, dict[str, int | None]]:
        return {
            str(address): {"fan": None if k.fan is None else int(k.fan), "setpoint": k.setpoint}
            for address, k in self._known.items()
        }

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
                self._remember(address, fan_of(status), status.setpoint)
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
        """Send a unit its complete state with the given changes (XYE has no partial update).

        The values not given are the unit's own: what it reports, else what it last reported or was sent. One that is
        not known is never made up (that would change a setting the user did not touch): the change is refused and
        the user is asked to set it first. Switching off always works: an unknown fan is sent as auto and an unknown
        setpoint as 0xFF, which the unit cannot act on while it is off."""
        status = (self.data or {}).get(address)
        if status is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="unit_unavailable", translation_placeholders={"address": str(address)}
            )
        if mode is None:
            if status.mode not in Mode._value2member_map_:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="mode_unknown",
                    translation_placeholders={"address": str(address), "mode": f"0x{status.mode:02X}"},
                )
            mode = Mode(status.mode)
        known = self._known[address]
        chose_fan, chose_setpoint = fan is not None, setpoint is not None
        # status is what Home Assistant shows, so a change made while an earlier one is still on its way builds on it
        fan = next((f for f in (fan, fan_of(status), known.fan) if f is not None), None)
        if setpoint is None:
            setpoint = status.setpoint if status.setpoint is not None else known.setpoint
        if mode == Mode.OFF:
            fan = Fan.AUTO if fan is None else fan
        elif fan is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="fan_unknown", translation_placeholders={"address": str(address)}
            )
        elif setpoint is None and mode != Mode.FAN:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="setpoint_unknown", translation_placeholders={"address": str(address)}
            )
        request = Request(
            mode=mode,
            fan=fan,
            setpoint=setpoint,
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
        # what the user chose (also while off or in fan mode, for later), and what an on unit was sent
        self._remember(
            address,
            fan if chose_fan or request.mode != Mode.OFF else None,
            setpoint if chose_setpoint or request.mode not in (Mode.OFF, Mode.FAN) else None,
        )
        self._requests[address] = request
        self.async_set_updated_data({**(self.data or {}), address: self._shown(address, new)})
