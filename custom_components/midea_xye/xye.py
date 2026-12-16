"""The Midea XYE protocol: frames, checksum and an indoor unit's status. Pure: no I/O, no Home Assistant.

XYE is RS-485 at 4800 baud, 8N1 (X = A, Y = B, E = ground). One master (normally a CCM central controller) polls
the indoor units by address (0x00-0x3F, the unit's network address dial); there is no arbitration, so exactly one
master may transmit on a bus. Requests are 16 bytes; a unit answers with 32 bytes (33 reported for some VRF units).

The protocol is reverse engineered (codeberg.org/xye/xye, HomeOps/ESPHome-Midea-XYE, Bunicutz/ESP32_Midea_RS485);
the sources disagree on a few points, which are collected in ``Profile`` so they can be set from a bus capture
(``tools/xye_sniff.py``) instead of being guessed in several places.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

PREAMBLE = 0xAA
EPILOGUE = 0x55
FROM_MASTER = 0x80
REQUEST_LENGTH = 16
REPLY_LENGTHS = (32, 33)
FRAME_LENGTHS = (REQUEST_LENGTH, *REPLY_LENGTHS)
MAX_ADDRESS = 0x3F
ADDRESSES = range(MAX_ADDRESS + 1)

TEMP_UNKNOWN = 0xFF
SETPOINT_FAN_MODE = 0xFF  # the setpoint byte of a set request in fan-only mode
SETPOINT_MASK = 0xBF  # bit 6 of the reply's setpoint byte is a flag, not part of the temperature

CAP_SWING = 0x10
CAP_EXTENDED_RANGE = 0x80  # 16-32 °C instead of 17-30 °C

FLAG_ECO = 0x01  # eco / sleep
FLAG_AUX_HEAT = 0x02  # auxiliary (electric) heat, called turbo on some units
FLAG_SWING = 0x04

OPER_PUMP = 0x04  # condensate pump running
OPER_LOCKED = 0x80  # local controls locked

PROTECT_DEFROST = 0x0002


class Command(IntEnum):
    """Command codes; a unit answers with the code of the request."""

    QUERY = 0xC0
    SET = 0xC3
    EXT_QUERY = 0xC4
    FOLLOW_ME = 0xC6
    LOCK = 0xCC
    UNLOCK = 0xCD


MODE_POWER = 0x80  # bit 7 of the mode byte: a reply's mode without it is off (08 is seen while cool switches off)


class Mode(IntEnum):
    OFF = 0x00
    AUTO = 0x80
    FAN = 0x81
    DRY = 0x82
    HEAT = 0x84
    COOL = 0x88


class Fan(IntEnum):
    """Fan speeds of a set request. In a reply, bit 7 means auto and the low nibble is the running speed.

    Low is 0x04 (a bit per speed), seen on a real VRF bus with the wired controller on its lowest speed; one source's
    0x03 is wrong.
    """

    AUTO = 0x80
    HIGH = 0x01
    MEDIUM = 0x02
    LOW = 0x04


@dataclass(frozen=True, slots=True)
class Profile:
    """The points the reverse-engineered sources disagree on; to be confirmed from a capture of the real bus.

    * ``temp_offset``: temperatures are ``(raw - offset) / 2`` °C; 0x28 (HomeOps, mdrobnak, and Midea's own CCM-18A
      gateway table: "0~240 = -20~100 °C") or 0x30 (codeberg, Bunicutz). 0x28 is confirmed on a Midea mini VRF.
    * ``set_flags_index``: the mode flags of a set request are byte 11 (HomeOps, Bunicutz; timers at 9 and 10) or
      byte 9 (codeberg; timers at 10 and 11). Byte 11 is confirmed on a Midea mini VRF: swing sent there was taken,
      and no timer was set.
    """

    temp_offset: int = 0x28
    set_flags_index: int = 11


DEFAULT_PROFILE = Profile()


class FrameError(ValueError):
    """Bytes that are not a valid XYE frame."""


def checksum(frame: bytes | bytearray) -> int:
    """0xFF minus the sum of every byte but the checksum itself (the second to last), low byte.

    The preamble and epilogue are included. (Codeberg's ``255 - sum % 256 + 1`` is one too high against captures.)
    """
    return (0xFF - (sum(frame) - frame[-2])) & 0xFF


def is_valid(frame: bytes | bytearray) -> bool:
    return (
        len(frame) in FRAME_LENGTHS
        and frame[0] == PREAMBLE
        and frame[-1] == EPILOGUE
        and frame[-2] == checksum(frame)
    )


def is_request(frame: bytes | bytearray) -> bool:
    """A frame sent by a master (to a unit or broadcast)."""
    return len(frame) == REQUEST_LENGTH and frame[4] == FROM_MASTER


def build_request(command: int, address: int, master: int, payload: bytes = bytes(7)) -> bytes:
    """A 16-byte request: AA cmd dest master 80 master payload[7] (FF-cmd) checksum 55."""
    if not (0 <= address <= MAX_ADDRESS or address == 0xFF):
        raise ValueError(f"address {address} out of range")
    if not 0 <= master <= MAX_ADDRESS:
        raise ValueError(f"master address {master} out of range")
    if len(payload) != 7:
        raise ValueError("payload must be 7 bytes")
    frame = bytearray(
        [PREAMBLE, command, address, master, FROM_MASTER, master, *payload, 0xFF - command, 0, EPILOGUE]
    )
    frame[-2] = checksum(frame)
    return bytes(frame)


def build_query(address: int, master: int) -> bytes:
    return build_request(Command.QUERY, address, master)


def build_set(
    address: int,
    master: int,
    *,
    mode: Mode,
    fan: Fan,
    setpoint: int | None,
    flags: int = 0,
    profile: Profile = DEFAULT_PROFILE,
) -> bytes:
    """A set request with the unit's complete state (a set is not a partial update). Timers are left off. A setpoint
    of None (only when switching off, and in fan mode) is sent as 0xFF, the value a unit reports when it has none."""
    payload = bytearray(7)
    payload[0] = mode
    payload[1] = fan
    payload[2] = SETPOINT_FAN_MODE if mode == Mode.FAN or setpoint is None else setpoint
    payload[profile.set_flags_index - 6] = flags
    return build_request(Command.SET, address, master, bytes(payload))


def _temperature(raw: int, profile: Profile) -> float | None:
    if raw == TEMP_UNKNOWN or raw == 0:
        return None
    return (raw - profile.temp_offset) / 2


@dataclass(frozen=True, slots=True)
class UnitStatus:
    """An indoor unit's answer to a query or a set."""

    address: int
    command: int
    capabilities: int
    mode: int
    fan: int
    setpoint: int | None
    room_temperature: float | None  # T1, the unit's return-air sensor
    coil_inlet_temperature: float | None  # T2A
    coil_outlet_temperature: float | None  # T2B
    outdoor_temperature: float | None  # T3
    current: int | None  # A
    flags: int
    oper_flags: int
    errors: int
    protections: int
    ccm_comm_error: int
    raw: bytes

    @property
    def powered(self) -> bool:
        return bool(self.mode & MODE_POWER)

    @property
    def has_swing(self) -> bool:
        return bool(self.capabilities & CAP_SWING)

    @property
    def extended_range(self) -> bool:
        return bool(self.capabilities & CAP_EXTENDED_RANGE)

    @property
    def fan_auto(self) -> bool:
        return bool(self.fan & 0x80)

    @property
    def fan_speed(self) -> int:
        return self.fan & 0x0F

    @property
    def swing(self) -> bool:
        return bool(self.flags & FLAG_SWING)

    @property
    def eco(self) -> bool:
        return bool(self.flags & FLAG_ECO)

    @property
    def aux_heat(self) -> bool:
        return bool(self.flags & FLAG_AUX_HEAT)

    @property
    def locked(self) -> bool:
        return bool(self.oper_flags & OPER_LOCKED)

    @property
    def pump_running(self) -> bool:
        return bool(self.oper_flags & OPER_PUMP)

    @property
    def defrost(self) -> bool:
        return bool(self.protections & PROTECT_DEFROST)

    # Bit n of the error (protection) bitmap is code En (Pn) in the numbering of Midea's central controllers and
    # network gateways (CCM03, CCM30, CCM-18A); a unit's own display may number the same faults differently.

    @property
    def error_codes(self) -> list[str]:
        return [f"E{bit:X}" for bit in range(16) if self.errors >> bit & 1]

    @property
    def protection_codes(self) -> list[str]:
        return [f"P{bit:X}" for bit in range(16) if self.protections >> bit & 1]


def parse_reply(frame: bytes | bytearray, profile: Profile = DEFAULT_PROFILE) -> UnitStatus:
    """A unit's reply to a query or a set (32 bytes, or 33 from some VRF units; the first 30 are read)."""
    if not is_valid(frame) or len(frame) not in REPLY_LENGTHS:
        raise FrameError(f"not a valid reply: {bytes(frame).hex(' ')}")
    if frame[1] not in (Command.QUERY, Command.SET):
        raise FrameError(f"not a status reply (command 0x{frame[1]:02X})")
    setpoint = frame[10] & SETPOINT_MASK
    current = frame[15]
    return UnitStatus(
        address=frame[4],
        command=frame[1],
        capabilities=frame[7],
        mode=frame[8],
        fan=frame[9],
        setpoint=None if frame[10] == 0xFF or setpoint == 0 else setpoint,
        room_temperature=_temperature(frame[11], profile),
        coil_inlet_temperature=_temperature(frame[12], profile),
        coil_outlet_temperature=_temperature(frame[13], profile),
        outdoor_temperature=_temperature(frame[14], profile),
        current=None if current == 0xFF else current,
        flags=frame[20],
        oper_flags=frame[21],
        errors=frame[22] | frame[23] << 8,
        protections=frame[24] | frame[25] << 8,
        ccm_comm_error=frame[26],
        raw=bytes(frame),
    )


def split_frames(buf: bytearray) -> tuple[list[bytes], list[bytes]]:
    """Cut the complete frames off the front of ``buf``, returning (frames, junk); a partial frame stays in buf.

    A frame is found by its preamble, a known length, its epilogue and a valid checksum, so frames that arrive in
    pieces or back to back (a bridge packing a request and its reply into one TCP segment) are both handled.
    """
    frames: list[bytes] = []
    junk: list[bytes] = []
    while buf:
        start = buf.find(PREAMBLE)
        if start < 0:
            junk.append(bytes(buf))
            buf.clear()
            break
        if start:
            junk.append(bytes(buf[:start]))
            del buf[:start]
        for length in FRAME_LENGTHS:
            if len(buf) >= length and is_valid(buf[:length]):
                frames.append(bytes(buf[:length]))
                del buf[:length]
                break
        else:
            if len(buf) < max(FRAME_LENGTHS):
                break  # wait for the rest
            junk.append(bytes(buf[:1]))  # an 0xAA that does not start a frame
            del buf[:1]
    return frames, junk
