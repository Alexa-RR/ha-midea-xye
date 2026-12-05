"""LISTEN-ONLY capture of a Midea XYE bus through a transparent RS-485 bridge (nothing is ever sent).

Usage: python tools/xye_sniff.py HOST:PORT [--ccm15 HOST] [--out FILE] [--seconds N]

* HOST:PORT is a transparent TCP-to-RS-485 bridge (e.g. an Elfin EW11/EW41B on protocol "None") wired to the
  bus's X (A), Y (B) and E (GND) at 4800 baud, 8N1. The bridge only transmits what a TCP client writes to it; this
  tool never writes, so the bus is left to its current master (e.g. a CCM15).
* --ccm15 HOST also reads the CCM15's /status.xml every 10 s into the same log, to line the bus's raw values up with
  what the CCM15 reports (room temperature, setpoint, mode, fan).

Frames are cut at 0xAA ... 0x55 with a valid checksum, for lengths 16 (master), 32 and 33 (unit replies; VRF
indoor units are reported to send 33). Everything, valid or not, goes to the JSON-lines log with a timestamp.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import urllib.request

LENGTHS = (16, 32, 33)
COMMANDS = {0xC0: "query", 0xC3: "set", 0xC4: "ext_query", 0xC6: "follow_me", 0xCC: "lock", 0xCD: "unlock"}
MODES = {0x00: "off", 0x80: "auto", 0x81: "fan", 0x82: "dry", 0x84: "heat", 0x88: "cool"}


def checksum(frame: bytes) -> int:
    """0xFF minus the sum of every byte except the checksum slot (second to last), low byte."""
    return (0xFF - (sum(frame) - frame[-2])) & 0xFF


def valid(frame: bytes) -> bool:
    return frame[0] == 0xAA and frame[-1] == 0x55 and frame[-2] == checksum(frame)


def split_frames(buf: bytearray) -> tuple[list[bytes], list[bytes]]:
    """Cut complete frames off the front of buf; return (frames, junk). Incomplete data stays in buf."""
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
                frames.append(bytes(buf[:length]))
                del buf[:length]
                break
        else:
            if len(buf) < max(LENGTHS):
                break  # wait for more bytes
            junk.append(bytes(buf[:1]))  # not a frame start after all
            del buf[:1]
    return frames, junk


def describe(frame: bytes) -> dict:
    cmd = COMMANDS.get(frame[1], f"0x{frame[1]:02X}")
    if len(frame) == 16:
        d = {"dir": "master", "cmd": cmd, "to": frame[2], "master": frame[3]}
        if frame[1] == 0xC3:
            d.update(mode=MODES.get(frame[6], frame[6]), fan=frame[7], setpoint=frame[8], b9_12=frame[9:13].hex())
        elif frame[1] == 0xC6:
            d.update(sub=frame[10], temp=frame[11])
        return d
    d = {"dir": "unit", "cmd": cmd, "unit": frame[4], "master": frame[3], "len": len(frame)}
    if frame[1] in (0xC0, 0xC3):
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


def ccm15_status(host: str) -> dict:
    with urllib.request.urlopen(f"http://{host}/status.xml", timeout=5) as r:
        xml = r.read().decode("latin1")
    return {k: v.rstrip(",") for k, v in re.findall(r"<a(\d+)>([^<]+)</a\d+>", xml) if v != "-"}


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("target", help="HOST:PORT of the transparent bridge")
    p.add_argument("--ccm15", help="CCM15 host, to log its /status.xml alongside")
    p.add_argument("--out", default="xye_capture.jsonl")
    p.add_argument("--seconds", type=float, default=600)
    a = p.parse_args()
    host, port = a.target.rsplit(":", 1)
    reader, writer = await asyncio.open_connection(host, int(port))  # the writer is never written to
    buf, stats, end = bytearray(), {}, time.monotonic() + a.seconds
    next_ccm = 0.0
    with open(a.out, "a") as log:
        def emit(rec: dict) -> None:
            rec["t"] = round(time.time(), 3)
            log.write(json.dumps(rec) + "\n")
            log.flush()

        emit({"event": "start", "target": a.target})
        while (left := end - time.monotonic()) > 0:
            if a.ccm15 and time.monotonic() >= next_ccm:
                next_ccm = time.monotonic() + 10
                try:
                    emit({"event": "ccm15", "status": await asyncio.to_thread(ccm15_status, a.ccm15)})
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
                emit({"event": "junk", "hex": j.hex(" ")})
            for f in frames:
                d = describe(f)
                emit({"event": "frame", "hex": f.hex(" "), **d})
                key = (d["dir"], d["cmd"], d.get("to", d.get("unit")))
                stats[key] = stats.get(key, 0) + 1
                if d["dir"] == "unit" or d["cmd"] != "query":
                    print(json.dumps(d), file=sys.stderr)
        emit({"event": "stop"})
    writer.close()
    for key, n in sorted(stats.items(), key=str):
        print(f"{n:6d}  {key}")


asyncio.run(main())
