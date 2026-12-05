"""Polls the indoor units on the bus and sends their settings."""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .bus import XyeBus, XyeConnectionError, XyeError, XyeForeignMaster, XyeProtocolError, XyeTimeout
from .const import CONF_UNITS, DOMAIN, ISSUE_ANOTHER_MASTER, LOGGER, MISSES_BEFORE_UNAVAILABLE, SCAN_INTERVAL
from .xye import FLAG_AUX_HEAT, FLAG_ECO, FLAG_SWING, Fan, Mode, UnitStatus

if TYPE_CHECKING:
    from . import XyeConfigEntry

KNOWN_FLAGS = FLAG_ECO | FLAG_AUX_HEAT | FLAG_SWING


def fan_of(status: UnitStatus) -> Fan:
    """The fan setting to send back for a unit's current state."""
    if status.fan_auto:
        return Fan.AUTO
    return {1: Fan.HIGH, 2: Fan.MEDIUM}.get(status.fan_speed, Fan.LOW)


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
        self._misses = dict.fromkeys(self.addresses, 0)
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
                data[address] = await self.bus.query(address)
            except XyeForeignMaster as err:
                raise UpdateFailed(translation_domain=DOMAIN, translation_key="another_master") from err
            except XyeConnectionError as err:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="cannot_connect", translation_placeholders={"error": str(err)}
                ) from err
            except (XyeTimeout, XyeProtocolError) as err:
                self._misses[address] += 1
                LOGGER.debug("Unit %s: %s (%s in a row)", address, err, self._misses[address])
                if self._misses[address] >= MISSES_BEFORE_UNAVAILABLE:
                    data[address] = None
            else:
                answered = True
                self._misses[address] = 0
        if not self.bus.foreign_master_active:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        if not answered and all(m >= MISSES_BEFORE_UNAVAILABLE for m in self._misses.values()):
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="no_reply")
        return data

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
        if mode is None:
            mode = Mode(status.mode) if status.mode in Mode._value2member_map_ else Mode.OFF
        try:
            new = await self.bus.set_state(
                address,
                mode=mode,
                fan=fan_of(status) if fan is None else fan,
                setpoint=setpoint if setpoint is not None else (status.setpoint or 24),
                flags=(status.flags if flags is None else flags) & KNOWN_FLAGS,
            )
        except XyeForeignMaster as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="another_master") from err
        except XyeError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="write_failed",
                translation_placeholders={"address": str(address), "error": str(err)},
            ) from err
        self._misses[address] = 0
        self.async_set_updated_data({**(self.data or {}), address: new})
