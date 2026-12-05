"""The listen-only sniffer (tools/xye_sniff.py): framing, what it flags, and a capture of the simulated bus."""
from __future__ import annotations

import asyncio
import importlib.util
import json

from custom_components.midea_xye.xye import Command, build_query, build_request, build_set, checksum, Mode, Fan

from .conftest import ROOT

_spec = importlib.util.spec_from_file_location("xye_sniff", ROOT / "tools" / "xye_sniff.py")
sniff = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sniff)


def frame_of(length: int, command: int, fill: dict[int, int] | None = None) -> bytes:
    f = bytearray(length)
    f[0], f[1], f[-1] = 0xAA, command, 0x55
    for i, v in (fill or {}).items():
        f[i] = v
    f[-2] = checksum(f)
    return bytes(f)


def test_split_frames_finds_other_lengths_and_junk(sim):
    odd = frame_of(20, 0xD0)
    buf = bytearray(b"\x01\x02" + build_query(1, 0) + odd + sim.reply(1, Command.QUERY) + b"\xaa\x00" * 40)
    frames, junk = sniff.split_frames(buf)
    assert [len(f) for f in frames] == [16, 20, 33]
    assert junk[0] == b"\x01\x02" and sum(map(len, junk)) > 2


def test_plain_exchange_is_quiet_and_changes_are_tracked(sim):
    a = sniff.Analyzer()
    a.frame(build_query(1, 0))
    _, reasons, _ = a.frame(sim.reply(1, Command.QUERY))
    assert reasons == ["new address (unit 1)"]  # learnt once
    sim.units[1].setpoint = 25
    a.frame(build_query(1, 0))
    reply = bytearray(sim.reply(1, Command.QUERY))
    reply[17] = 0x07  # a byte the integration does not decode
    reply[-2] = checksum(reply)
    d, reasons, changes = a.frame(bytes(reply))
    assert reasons == [] and d["setpoint"] == 25
    assert changes == {10: (24, 25), 17: (0, 7)}
    assert sniff.format_changes(1, changes) == "~ unit 1: b10 18>19, b17* 00>07"
    a.frame(build_set(1, 0, mode=Mode.COOL, fan=Fan.AUTO, setpoint=25))
    _, reasons, changes = a.frame(sim.reply(1, Command.SET))
    assert reasons == [] and 1 not in changes  # a set's reply is a status too


def test_unusual_frames_are_flagged(sim):
    a = sniff.Analyzer(units={0, 1, 2, 3})
    _, reasons, _ = a.frame(build_request(Command.EXT_QUERY, 0, 0))
    assert reasons == ["command ext_query"]
    _, reasons, _ = a.frame(frame_of(32, Command.EXT_QUERY, {2: 0x80, 4: 0}))
    assert reasons == ["command ext_query"]
    a.frame(build_query(1, 0))
    _, reasons, _ = a.frame(sim.reply(2, Command.QUERY))
    assert reasons == ["another address (unit 2 answered a request to 1)"]
    _, reasons, _ = a.frame(sim.reply(2, Command.QUERY))
    assert reasons == ["unsolicited (no request before it)"]
    sim.units[0x20] = sim.units[0]
    a.frame(build_query(0x20, 0))
    _, reasons, _ = a.frame(sim.reply(0x20, Command.QUERY))
    assert reasons == ["new address (unit 32)"]  # an outdoor unit, say
    _, reasons, _ = a.frame(build_request(Command.QUERY, 1, 0, bytes([1, 0, 0, 0, 0, 0, 0])))
    assert reasons == ["query with a payload"]
    d, reasons, _ = a.frame(frame_of(20, 0xD0))
    assert d["dir"] == "?" and reasons == ["length 20"]
    sim.reply_length = 32
    a.frame(build_query(3, 0))
    a.frame(build_query(3, 0))
    _, reasons, _ = a.frame(sim.reply(3, Command.QUERY))
    assert reasons == []
    sim.reply_length = 33
    a.frame(build_query(3, 0))
    _, reasons, _ = a.frame(sim.reply(3, Command.QUERY))
    assert reasons == ["length changed (33 after [32])"]
    lines: list[str] = []
    a.report(lines.append)
    text = "\n".join(lines)
    assert "command ext_query" in text and "   3:      3      2  32 bytes x1, 33 bytes x1" in text


async def test_capture_of_the_simulated_bus(sim, tmp_path):
    """A master polls the simulated bus (echoed, as on a real RS-485 line); the sniffer hears both sides."""
    sim.echo = True
    sim.units[1].mode = Mode.COOL
    out = tmp_path / "capture.jsonl"
    lines: list[str] = []
    sniffer = asyncio.create_task(
        sniff.capture(f"127.0.0.1:{sim.port}", out=str(out), seconds=1.5, units={0, 1, 2, 3}, term=lines.append)
    )
    await asyncio.sleep(0.2)
    _, writer = await asyncio.open_connection("127.0.0.1", sim.port)
    requests = [build_query(a, 0) for a in (0, 1, 2, 3, 9)]
    requests += [build_set(1, 0, mode=Mode.HEAT, fan=Fan.HIGH, setpoint=26), build_request(Command.LOCK, 2, 0)]
    for request in requests:
        writer.write(request)
        await writer.drain()
        await asyncio.sleep(0.1)
    writer.close()
    analyzer = await sniffer
    assert sim.requests == requests  # the sniffer itself never transmitted
    assert analyzer.requests == {0: 1, 1: 2, 2: 2, 3: 1, 9: 1}
    assert analyzer.replies == {0: 1, 1: 2, 2: 1, 3: 1}
    assert analyzer.flags == {"command lock": 1}
    assert any(line.startswith("~ unit 1: b8 88>84, b9 82>01, b10 18>1A") for line in lines)
    records = [json.loads(line) for line in out.read_text().splitlines()]
    assert records[0]["event"] == "start" and records[-1]["event"] == "stop"
    assert sum(r["event"] == "frame" for r in records) == 12
