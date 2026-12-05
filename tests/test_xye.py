"""The protocol module: frames, checksum, parsing and frame splitting."""
import pytest

from custom_components.midea_xye.xye import (
    Command,
    Fan,
    FrameError,
    Mode,
    Profile,
    build_query,
    build_set,
    checksum,
    is_request,
    is_valid,
    parse_reply,
    split_frames,
)
from xye_simulator import SimUnit, XyeSimulator


def test_query_frame_layout():
    frame = build_query(0x02, 0x00)
    assert frame.hex(" ") == "aa c0 02 00 80 00 00 00 00 00 00 00 00 3f 7f 55"
    assert is_valid(frame) and is_request(frame)


def test_checksum_is_ff_minus_the_sum():
    frame = bytearray(build_query(5, 0))
    assert frame[-2] == (0xFF - (sum(frame) - frame[-2])) & 0xFF
    frame[6] = 1
    assert not is_valid(frame)
    frame[-2] = checksum(frame)
    assert is_valid(frame)


@pytest.mark.parametrize("index", [9, 11])
def test_set_frame(index):
    frame = build_set(3, 0, mode=Mode.HEAT, fan=Fan.LOW, setpoint=25, flags=0x04, profile=Profile(set_flags_index=index))
    assert frame[1] == Command.SET and frame[2] == 3
    assert (frame[6], frame[7], frame[8], frame[index]) == (0x84, 0x04, 25, 0x04)
    assert frame[13] == 0xFF - 0xC3 and is_valid(frame)


def test_fan_mode_sends_ff_setpoint():
    assert build_set(1, 0, mode=Mode.FAN, fan=Fan.HIGH, setpoint=24)[8] == 0xFF


def test_bad_addresses():
    with pytest.raises(ValueError):
        build_query(64, 0)
    with pytest.raises(ValueError):
        build_query(1, 70)


@pytest.mark.parametrize("length", [32, 33])
@pytest.mark.parametrize("offset", [0x28, 0x30])
def test_parse_reply(length, offset):
    sim = XyeSimulator(reply_length=length, profile=Profile(temp_offset=offset))
    sim.units[7] = SimUnit(mode=Mode.COOL, fan=0x80 | 0x01, setpoint=22, room=24.5, outdoor=None, flags=0x05,
                           oper_flags=0x84, errors=0x0102, protections=0x0002)
    status = parse_reply(sim.reply(7, Command.QUERY), Profile(temp_offset=offset))
    assert status.address == 7 and status.mode == Mode.COOL and status.setpoint == 22
    assert status.room_temperature == 24.5 and status.coil_inlet_temperature == 12.0
    assert status.outdoor_temperature is None and status.current is None
    assert status.fan_auto and status.fan_speed == 1
    assert status.swing and status.eco and not status.aux_heat and status.has_swing
    assert status.locked and status.pump_running and status.defrost
    assert status.error_codes == ["E1", "E8"] and status.protection_codes == ["P1"]


def test_setpoint_flag_bit_is_masked():
    sim = XyeSimulator()
    raw = bytearray(sim.reply(0, Command.QUERY))
    raw[10] = 0x40 | 23
    raw[-2] = checksum(raw)
    assert parse_reply(raw).setpoint == 23


def test_parse_rejects_requests_and_garbage():
    with pytest.raises(FrameError):
        parse_reply(build_query(1, 0))
    with pytest.raises(FrameError):
        parse_reply(bytes(32))


def test_split_frames_in_pieces_back_to_back_and_with_junk():
    sim = XyeSimulator()
    q, r = build_query(1, 0), sim.reply(1, Command.QUERY)
    stream = b"\x00\xaa\x13" + q + r + q[:5]
    buf = bytearray()
    frames, junk = [], []
    for i in range(0, len(stream), 7):
        buf.extend(stream[i : i + 7])
        f, j = split_frames(buf)
        frames += f
        junk += j
    assert frames == [q, r] and bytes(buf) == q[:5]
    assert b"".join(junk) == b"\x00\xaa\x13"
