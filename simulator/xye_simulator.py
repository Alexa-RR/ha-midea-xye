"""A simulated XYE bus behind a transparent TCP bridge: indoor units that answer queries and sets, and optionally a
second master (a CCM central controller still connected) that keeps polling. For the tests and for trying the
integration without hardware: ``python simulator/xye_simulator.py [PORT]`` then add ``socket://127.0.0.1:PORT``.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "midea_xye"))

from xye import (  # noqa: E402  (the component's protocol module, imported without Home Assistant)
    CAP_SWING,
    Command,
    DEFAULT_PROFILE,
    Mode,
    Profile,
    build_query,
    checksum,
    split_frames,
)


@dataclass
class SimUnit:
    mode: int = Mode.OFF
    fan: int = 0x80 | 0x02  # auto, running at medium
    setpoint: int = 24
    room: float = 23.5
    coil_in: float = 12.0
    coil_out: float = 14.5
    outdoor: float | None = None  # VRF indoor units report 0xFF
    flags: int = 0
    oper_flags: int = 0
    errors: int = 0
    protections: int = 0
    capabilities: int = CAP_SWING


@dataclass
class XyeSimulator:
    units: dict[int, SimUnit] = field(default_factory=lambda: {0: SimUnit(), 1: SimUnit(), 2: SimUnit(), 3: SimUnit()})
    reply_length: int = 33  # VRF indoor units reportedly send 33 bytes
    profile: Profile = DEFAULT_PROFILE
    reply_delay: float = 0.02
    echo: bool = False  # an adapter that echoes what it transmits
    port: int = 0
    requests: list[bytes] = field(default_factory=list)
    sets: list[tuple[int, int, int, int, int]] = field(default_factory=list)  # (address, mode, fan, setpoint, flags)
    drop_next: int = 0
    late_reply_next: float = 0.0
    foreign_master: bool = False
    # Like a VRF outdoor unit, which passes a set on to the indoor unit and reports it only after its next refresh:
    # a set is applied this many seconds later (its reply still shows the old state); None ignores sets altogether.
    apply_delay: float | None = 0.0

    def __post_init__(self) -> None:
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._foreign_task: asyncio.Task[None] | None = None
        self._timers: set[asyncio.TimerHandle] = set()

    async def start(self, port: int = 0) -> int:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", port)
        self.port = self._server.sockets[0].getsockname()[1]
        self._foreign_task = asyncio.create_task(self._foreign_loop())
        return self.port

    async def stop(self) -> None:
        if self._foreign_task is not None:
            self._foreign_task.cancel()
        for timer in self._timers:
            timer.cancel()
        for writer in list(self._writers):
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def drop_connections(self) -> None:
        for writer in list(self._writers):
            writer.transport.abort()

    def _broadcast(self, data: bytes) -> None:
        """The bus is shared: everything on it reaches every connected client."""
        for writer in list(self._writers):
            writer.write(data)

    async def _foreign_loop(self) -> None:
        address = 0
        while True:
            await asyncio.sleep(0.13)
            if self.foreign_master:
                self._broadcast(build_query(address, 1))  # a CCM at master address 1 sweeping the bus
                address = (address + 1) % 64

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        buf = bytearray()
        try:
            while data := await reader.read(256):
                buf.extend(data)
                frames, _ = split_frames(buf)
                for frame in frames:
                    if self.echo:
                        self._broadcast(frame)
                    await self._handle(frame)
        except (ConnectionError, OSError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    async def _handle(self, frame: bytes) -> None:
        if len(frame) != 16:
            return
        self.requests.append(frame)
        command, address = frame[1], frame[2]
        unit = self.units.get(address)
        if unit is None:
            return
        if command == Command.SET:
            flags = frame[self.profile.set_flags_index]
            self.sets.append((address, frame[6], frame[7], frame[8], flags))
            if self.apply_delay == 0:
                self._apply(unit, frame, flags)
            elif self.apply_delay is not None:
                self._later(self.apply_delay, self._apply, unit, frame, flags)
        elif command != Command.QUERY:
            return
        if self.drop_next:
            self.drop_next -= 1
            return
        reply = self.reply(address, command)
        delay = self.reply_delay
        if self.late_reply_next:
            delay, self.late_reply_next = self.late_reply_next, 0.0
        self._later(delay, self._broadcast, reply)

    @staticmethod
    def _apply(unit: SimUnit, frame: bytes, flags: int) -> None:
        unit.mode = frame[6]
        unit.fan = frame[7] if frame[7] != 0x80 else 0x80 | (unit.fan & 0x0F or 0x02)
        if frame[8] != 0xFF:
            unit.setpoint = frame[8]
        unit.flags = flags

    def _later(self, delay: float, callback, *args) -> None:
        loop = asyncio.get_running_loop()
        self._timers = {t for t in self._timers if not t.cancelled() and t.when() > loop.time()}
        self._timers.add(loop.call_later(delay, callback, *args))

    def _raw_temp(self, value: float | None) -> int:
        return 0xFF if value is None else int(round(value * 2 + self.profile.temp_offset))

    def reply(self, address: int, command: int) -> bytes:
        u = self.units[address]
        frame = bytearray(self.reply_length)
        frame[0:6] = bytes([0xAA, command, 0x80, 0x00, address, 0x00])
        frame[6] = 0x30
        frame[7] = u.capabilities
        frame[8] = u.mode
        frame[9] = u.fan
        frame[10] = u.setpoint
        frame[11] = self._raw_temp(u.room)
        frame[12] = self._raw_temp(u.coil_in)
        frame[13] = self._raw_temp(u.coil_out)
        frame[14] = self._raw_temp(u.outdoor)
        frame[15] = 0xFF
        frame[16] = 0xFF
        frame[20] = u.flags
        frame[21] = u.oper_flags
        frame[22], frame[23] = u.errors & 0xFF, u.errors >> 8
        frame[24], frame[25] = u.protections & 0xFF, u.protections >> 8
        frame[-1] = 0x55
        frame[-2] = checksum(frame)
        return bytes(frame)


async def _main() -> None:
    sim = XyeSimulator()
    port = await sim.start(int(sys.argv[1]) if len(sys.argv) > 1 else 8899)
    print(f"XYE bus simulator with units {sorted(sim.units)} at socket://127.0.0.1:{port}")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(_main())
