"""LISTEN-ONLY capture of a Midea XYE bus through a transparent RS-485 bridge (nothing is ever sent).

Usage: python tools/xye_sniff.py HOST:PORT [--ccm15 HOST] [--units 0,1,2,3] [--show unusual|all] [--out FILE]
                                           [--seconds N]

* HOST:PORT is a transparent TCP-to-RS-485 bridge (e.g. an Elfin EW11/EW41B on protocol "None") wired to the
  bus's X (A), Y (B) and E (GND) at 4800 baud, 8N1. The bridge only transmits what a TCP client writes to it; this
  tool never writes, so the bus is left to its current master (e.g. a CCM15).
* --ccm15 HOST also reads the CCM15's /status.xml every 10 s into the same log, to line the bus's raw values up with
  what the CCM15 reports (room temperature, setpoint, mode, fan).
* --units lists the indoor units' addresses; a reply from any other address is flagged (an outdoor unit, say).
  Without it, the first reply from each address is flagged once.

Frames are cut at 0xAA ... 0x55 with a valid checksum: lengths 16 (master), 32 and 33 (unit replies; VRF indoor
units are reported to send 33), and any other length from 8 to 64 bytes, which is flagged. Everything, valid or
not, goes to the JSON-lines log with a timestamp.

The terminal shows only what is not the plain "query unit N, unit N answers" exchange (``--show all`` shows every
frame):

* ``!`` a flagged frame: a command other than query/set, a request with a payload, a reply nobody asked for or from
  another address, a new address, an unusual length, bytes that do not fit the usual layout;
* ``~`` the bytes of a unit's status that changed since its last reply (``*`` marks a byte the integration does not
  decode yet: those are the ones to line up with what the CCM15 shows);
* ``?`` bytes that are not a frame at all (another protocol on the wire, or noise).

At the end: what was heard, per address (requests, replies, reply lengths), the flags, and every status byte that
varied with the values it took.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
import json
import re
import sys
import time
from typing import Any, Callable
import urllib.request

REQUEST_LENGTH = 16
LENGTHS = (16, 32, 33)
ODD_LENGTHS = range(8, 65)  # other lengths are framed too (and flagged); max(ODD_LENGTHS) bytes are buffered
COMMANDS = {0xC0: "query", 0xC3: "set", 0xC4: "ext_query", 0xC6: "follow_me", 0xCC: "lock", 0xCD: "unlock"}
STATUS_COMMANDS = (0xC0, 0xC3)
MODES = {0x00: "off", 0x80: "auto", 0x81: "fan", 0x82: "dry", 0x84: "heat", 0x88: "cool"}
# Reply bytes the integration decodes (custom_components/midea_xye/xye.py); a change anywhere else is news.
DECODED = {*range(0, 16), 20, 21, 22, 23, 24, 25, 26}


def checksum(frame: bytes) -> int:
    """0xFF minus the sum of every byte except the checksum slot (second to last), low byte."""
    return (0xFF - (sum(frame) - frame[-2])) & 0xFF


def valid(frame: bytes) -> bool:
    return frame[0] == 0xAA and frame[-1] == 0x55 and frame[-2] == checksum(frame)


def split_frames(buf: bytearray) -> tuple[list[bytes], list[bytes]]:
    """Cut complete frames off the front of buf; return (frames, junk). Incomplete data stays in buf.

    The usual lengths are tried first; a frame of another length is only looked for once enough bytes are buffered
    to rule out the usual ones, so it costs a little delay, never a frame.
    """
    frames, junk = [], []
    while buf:
        start = buf.find(0xAA)
        if start < 0:
            junk.append(bytes(buf))
            buf.clear()
            break
        if start:
            junk.append(bytes(buf[:start]))
            del buf[:start]
        for length in LENGTHS:
            if len(buf) >= length and valid(bytes(buf[:length])):
                break
        else:
            if len(buf) < max(ODD_LENGTHS):
                break  # wait for more bytes
            length = next((n for n in ODD_LENGTHS if n not in LENGTHS and valid(bytes(buf[:n]))), 0)
            if not length:
                junk.append(bytes(buf[:1]))  # not a frame start after all
                del buf[:1]
                continue
        frames.append(bytes(buf[:length]))
        del buf[:length]
    return frames, junk


def is_request(frame: bytes) -> bool:
    return len(frame) == REQUEST_LENGTH and frame[4] == 0x80


def describe(frame: bytes) -> dict[str, Any]:
    cmd = COMMANDS.get(frame[1], f"0x{frame[1]:02X}")
    if len(frame) not in LENGTHS:
        return {"dir": "?", "cmd": cmd, "len": len(frame)}
    if is_request(frame):
        d = {"dir": "master", "cmd": cmd, "to": frame[2], "master": frame[3]}
        if frame[1] == 0xC3:
            d.update(mode=MODES.get(frame[6], frame[6]), fan=frame[7], setpoint=frame[8], b9_12=frame[9:13].hex())
        elif frame[1] == 0xC6:
            d.update(sub=frame[10], temp=frame[11])
        elif any(frame[6:13]):
            d.update(payload=frame[6:13].hex(" "))
        return d
    d = {"dir": "unit", "cmd": cmd, "unit": frame[4], "master": frame[3], "len": len(frame)}
    if frame[1] in STATUS_COMMANDS:
        d.update(
            caps=f"{frame[6]:02X} {frame[7]:02X}",
            mode=MODES.get(frame[8], frame[8]),
            fan=frame[9],
            setpoint=frame[10],
            t1_t2a_t2b_t3=list(frame[11:15]),
            current=frame[15],
            flags=f"{frame[20]:02X} {frame[21]:02X}",
            err=frame[22:24].hex(),
            prot=frame[24:26].hex(),
        )
    return d


class Analyzer:
    """Pairs each request with its reply and flags whatever is not the plain query/set exchange with a known unit."""

    def __init__(self, units: set[int] | None = None) -> None:
        self.units = units  # the expected indoor units; None = flag each address the first time it answers
        self.seen: set[int] = set()
        self.request: bytes | None = None  # the last request, until it is answered
        self.requests: Counter[int] = Counter()  # per address
        self.replies: Counter[int] = Counter()
        self.lengths: dict[int, Counter[int]] = defaultdict(Counter)
        self.commands: Counter[tuple[str, str]] = Counter()
        self.flags: Counter[str] = Counter()
        self.status: dict[int, bytes] = {}  # each unit's last status reply
        self.varied: dict[int, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
        self.junk_bytes = 0

    def junk(self, data: bytes) -> None:
        self.junk_bytes += len(data)
        self.flags["not a frame"] += 1

    def frame(self, frame: bytes) -> tuple[dict[str, Any], list[str], dict[int, tuple[int, int]]]:
        """Return the frame's description, why it is unusual (empty if it is not) and its changed status bytes."""
        d = describe(frame)
        self.commands[(d["dir"], d["cmd"])] += 1
        reasons: list[str] = []
        changes: dict[int, tuple[int, int]] = {}
        if d["dir"] == "?":
            reasons.append(f"length {len(frame)}")
        elif d["dir"] == "master":
            self._request(frame, reasons)
        else:
            changes = self._reply(frame, reasons)
        for reason in reasons:
            self.flags[reason.split(" (")[0]] += 1
        return d, reasons, changes

    def _request(self, frame: bytes, reasons: list[str]) -> None:
        self.request = frame
        self.requests[frame[2]] += 1
        if frame[1] not in STATUS_COMMANDS:
            reasons.append(f"command {COMMANDS.get(frame[1], f'0x{frame[1]:02X}')}")
        if frame[2] == 0xFF:
            reasons.append("broadcast")
        if frame[3] != frame[5]:
            reasons.append(f"master bytes differ ({frame[3]} / {frame[5]})")
        if frame[13] != 0xFF - frame[1]:
            reasons.append(f"byte 13 is 0x{frame[13]:02X}, not FF-cmd")
        if frame[1] == 0xC0 and any(frame[6:13]):
            reasons.append("query with a payload")

    def _reply(self, frame: bytes, reasons: list[str]) -> dict[int, tuple[int, int]]:
        unit, request, self.request = frame[4], self.request, None
        self.replies[unit] += 1
        if request is None:
            reasons.append("unsolicited (no request before it)")
        else:
            if frame[1] != request[1]:
                reasons.append(f"answers command 0x{frame[1]:02X} to a 0x{request[1]:02X}")
            if unit != request[2]:
                reasons.append(f"another address (unit {unit} answered a request to {request[2]})")
            if frame[3] != request[3]:
                reasons.append(f"another master (reply to {frame[3]}, request from {request[3]})")
        if frame[1] not in STATUS_COMMANDS:
            reasons.append(f"command {COMMANDS.get(frame[1], f'0x{frame[1]:02X}')}")
        if frame[2] != 0x80:
            reasons.append(f"byte 2 is 0x{frame[2]:02X}, not 80")
        if (self.units is not None and unit not in self.units) or (self.units is None and unit not in self.seen):
            reasons.append(f"new address (unit {unit})")
        self.seen.add(unit)
        if self.lengths[unit] and len(frame) not in self.lengths[unit]:
            reasons.append(f"length changed ({len(frame)} after {sorted(self.lengths[unit])})")
        self.lengths[unit][len(frame)] += 1
        if frame[1] not in STATUS_COMMANDS:
            return {}
        last, self.status[unit] = self.status.get(unit), frame
        changes = {}
        if last is not None and len(last) == len(frame):
            changes = {
                i: (last[i], frame[i])
                for i in range(len(frame) - 2)  # not the checksum and the epilogue
                if i != 1 and last[i] != frame[i]  # nor the command (a query's and a set's replies alternate)
            }
        for i in range(2, len(frame) - 2):
            self.varied[unit][i].add(frame[i])
        return changes

    def report(self, out: Callable[[str], None] = print) -> None:
        out("Per address: requests, replies, reply lengths")
        for address in sorted(set(self.requests) | set(self.replies)):
            lengths = ", ".join(f"{n} bytes x{c}" for n, c in sorted(self.lengths[address].items()))
            out(f"  {address:3d}: {self.requests[address]:6d} {self.replies[address]:6d}  {lengths}")
        out("Commands")
        for (direction, cmd), n in sorted(self.commands.items()):
            out(f"  {direction:6s} {cmd:10s} {n:6d}")
        if self.flags:
            out("Flagged")
            for reason, n in self.flags.most_common():
                out(f"  {n:6d}  {reason}")
        if self.junk_bytes:
            out(f"Bytes that were not a frame: {self.junk_bytes}")
        for unit, indexes in sorted(self.varied.items()):
            moving = {i: v for i, v in sorted(indexes.items()) if len(v) > 1}
            if moving:
                out(f"Unit {unit}: status bytes that varied (* = not decoded yet)")
                for i, values in moving.items():
                    shown = " ".join(f"{v:02X}" for v in sorted(values)[:16]) + (" ..." if len(values) > 16 else "")
                    out(f"  b{i:<2d}{'*' if i not in DECODED else ' '} {shown}")


def format_changes(unit: int, changes: dict[int, tuple[int, int]]) -> str:
    parts = [f"b{i}{'*' if i not in DECODED else ''} {a:02X}>{b:02X}" for i, (a, b) in sorted(changes.items())]
    return f"~ unit {unit}: " + ", ".join(parts)


def ccm15_status(host: str) -> dict:
    with urllib.request.urlopen(f"http://{host}/status.xml", timeout=5) as r:
        xml = r.read().decode("latin1")
    return {k: v.rstrip(",") for k, v in re.findall(r"<a(\d+)>([^<]+)</a\d+>", xml) if v != "-"}


async def capture(
    target: str,
    *,
    out: str = "xye_capture.jsonl",
    seconds: float = 600,
    ccm15: str | None = None,
    units: set[int] | None = None,
    show: str = "unusual",
    term: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
    analyzer: Analyzer | None = None,
) -> Analyzer:
    host, port = target.rsplit(":", 1)
    reader, writer = await asyncio.open_connection(host, int(port))  # the writer is never written to
    analyzer = analyzer or Analyzer(units)
    buf, end, next_ccm = bytearray(), time.monotonic() + seconds, 0.0
    try:
        with open(out, "a") as log:
            def emit(rec: dict) -> None:
                rec["t"] = round(time.time(), 3)
                log.write(json.dumps(rec) + "\n")
                log.flush()

            emit({"event": "start", "target": target})
            while (left := end - time.monotonic()) > 0:
                if ccm15 and time.monotonic() >= next_ccm:
                    next_ccm = time.monotonic() + 10
                    try:
                        emit({"event": "ccm15", "status": await asyncio.to_thread(ccm15_status, ccm15)})
                    except OSError as err:
                        emit({"event": "ccm15_error", "error": repr(err)})
                try:
                    chunk = await asyncio.wait_for(reader.read(256), timeout=min(left, 1.0))
                except TimeoutError:
                    continue
                if not chunk:
                    emit({"event": "closed"})
                    break
                buf.extend(chunk)
                frames, junk = split_frames(buf)
                for j in junk:
                    analyzer.junk(j)
                    emit({"event": "junk", "hex": j.hex(" ")})
                    term(f"? {j.hex(' ')}")
                for f in frames:
                    d, reasons, changes = analyzer.frame(f)
                    rec = {"event": "frame", "hex": f.hex(" "), **d}
                    if reasons:
                        rec["unusual"] = reasons
                    if changes:
                        rec["changed"] = {str(i): [a, b] for i, (a, b) in changes.items()}
                    emit(rec)
                    if reasons:
                        term(f"! {'; '.join(reasons)}: {f.hex(' ')}")
                    elif show == "all":
                        term(f"  {json.dumps(d)}")
                    if changes:
                        term(format_changes(f[4], changes))
            emit({"event": "stop", "flags": dict(analyzer.flags)})
    finally:
        writer.close()
    return analyzer


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", help="HOST:PORT of the transparent bridge")
    p.add_argument("--ccm15", help="CCM15 host, to log its /status.xml alongside")
    p.add_argument("--units", help="the indoor units' addresses, e.g. 0,1,2,3; replies from others are flagged")
    p.add_argument("--show", choices=("unusual", "all"), default="unusual", help="what the terminal shows")
    p.add_argument("--out", default="xye_capture.jsonl")
    p.add_argument("--seconds", type=float, default=600)
    a = p.parse_args()
    analyzer = Analyzer({int(u, 0) for u in a.units.split(",")} if a.units else None)
    try:
        asyncio.run(capture(a.target, out=a.out, seconds=a.seconds, ccm15=a.ccm15, show=a.show, analyzer=analyzer))
    except KeyboardInterrupt:
        pass  # Ctrl-C ends the capture early; the summary still follows
    analyzer.report()


if __name__ == "__main__":
    main()
