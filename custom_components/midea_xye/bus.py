"""The XYE bus master: one serial line (a serialx URL), one request at a time.

* Any URL serialx opens works: a serial device (``/dev/serial/by-id/...``), ``socket://host:port`` for a transparent
  TCP bridge (an Elfin EW11/EE11 or a Waveshare RS485 TO ETH in transparent mode) or an ESPHome serial proxy.
* Requests are serialised; each waits for the reply from the addressed unit (same command, same source address).
  Late or stray replies are dropped, never matched to a later request. A request is never retried (a set is sent
  exactly once).
* A bus has exactly one master. Requests heard from another master (a CCM central controller still connected)
  make the bus refuse to transmit until the bus has been quiet for ``FOREIGN_MASTER_HOLD`` seconds.
* A dropped link is reopened by the next request; nothing has to be reloaded.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import logging
import time

import serialx

from .xye import (
    ADDRESSES,
    Command,
    Fan,
    Mode,
    Profile,
    DEFAULT_PROFILE,
    FrameError,
    UnitStatus,
    build_query,
    build_set,
    is_request,
    parse_reply,
    split_frames,
)

_LOGGER = logging.getLogger(__name__)

BAUDRATE = 4800
RESPONSE_TIMEOUT = 0.5  # s; a unit answers within ~100 ms on the wire, a TCP bridge adds its packing gap
SCAN_TIMEOUT = 0.3  # s per address while scanning
INTER_FRAME_GAP = 0.03  # s of quiet before the next request
FOREIGN_MASTER_HOLD = 10.0  # s of silence from another master before transmitting again


class XyeError(Exception):
    """Base class of the bus errors."""


class XyeConnectionError(XyeError):
    """The serial line could not be opened or was lost."""


class XyeTimeout(XyeError):
    """The addressed unit did not answer."""


class XyeProtocolError(XyeError):
    """A reply that does not make sense."""


class XyeForeignMaster(XyeError):
    """Another master (e.g. a CCM central controller) is polling this bus; transmitting would collide."""


class XyeBus:
    """The master side of one XYE bus."""

    def __init__(
        self,
        url: str,
        *,
        master: int = 0,
        profile: Profile = DEFAULT_PROFILE,
        response_timeout: float | None = None,
        on_foreign_master: Callable[[bytes], None] | None = None,
    ) -> None:
        self.url = url
        self.master = master
        self.profile = profile
        self.response_timeout = RESPONSE_TIMEOUT if response_timeout is None else response_timeout
        self.on_foreign_master = on_foreign_master
        self._lock = asyncio.Lock()
        self._reader: asyncio.StreamReader | None = None
        self._writer: serialx.SerialStreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._buf = bytearray()
        self._pending: tuple[int, int, asyncio.Future[bytes]] | None = None  # (command, address, future)
        self._last_sent = b""
        self._last_frame_at = 0.0
        self._foreign_seen_at = 0.0
        self.foreign_master_frames = 0
        self.last_frames: list[tuple[float, str]] = []  # recent traffic, for diagnostics

    # -- link ---------------------------------------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._writer is not None and self._reader_task is not None and not self._reader_task.done()

    async def open(self) -> None:
        if self.connected:
            return
        await self._close_link()
        try:
            self._reader, self._writer = await serialx.open_serial_connection(url=self.url, baudrate=BAUDRATE)
        except (OSError, TimeoutError, ValueError) as err:
            raise XyeConnectionError(f"cannot open {serialx.redact_uri(self.url)}: {err}") from err
        self._buf.clear()
        self._reader_task = asyncio.create_task(self._read_loop(), name=f"xye reader {self.url}")

    async def close(self) -> None:
        async with self._lock:
            await self._close_link()

    async def _close_link(self) -> None:
        task, self._reader_task = self._reader_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        writer, self._writer = self._writer, None
        self._reader = None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while chunk := await self._reader.read(256):
                self._buf.extend(chunk)
                frames, junk = split_frames(self._buf)
                for bad in junk:
                    _LOGGER.debug("XYE: dropped %s", bad.hex(" "))
                for frame in frames:
                    self._on_frame(frame)
        except OSError as err:
            _LOGGER.debug("XYE link lost: %r", err)
        finally:
            if self._pending is not None and not self._pending[2].done():
                self._pending[2].set_exception(XyeConnectionError("link closed"))

    def _on_frame(self, frame: bytes) -> None:
        now = time.monotonic()
        self._last_frame_at = now
        self.last_frames = [*self.last_frames[-19:], (round(time.time(), 3), frame.hex(" "))]
        if is_request(frame):
            if frame == self._last_sent:
                return  # our own request echoed by the adapter
            self._foreign_seen_at = now
            self.foreign_master_frames += 1
            if self.on_foreign_master is not None:
                self.on_foreign_master(frame)
            return
        if self._pending is not None:
            command, address, future = self._pending
            if frame[1] == command and frame[4] == address and not future.done():
                future.set_result(frame)
                return
        _LOGGER.debug("XYE: unexpected frame %s", frame.hex(" "))

    # -- requests -----------------------------------------------------------------------------------------------

    @property
    def foreign_master_active(self) -> bool:
        return self._foreign_seen_at > 0 and time.monotonic() - self._foreign_seen_at < FOREIGN_MASTER_HOLD

    async def _request(self, frame: bytes, timeout: float) -> bytes:
        async with self._lock:
            if self.foreign_master_active:
                raise XyeForeignMaster("another master is polling this bus")
            await self.open()
            gap = INTER_FRAME_GAP - (time.monotonic() - self._last_frame_at)
            if gap > 0:
                await asyncio.sleep(gap)
            future: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
            self._pending = (frame[1], frame[2], future)
            self._last_sent = frame
            try:
                assert self._writer is not None
                self._writer.write(frame)
                await self._writer.drain()
                return await asyncio.wait_for(future, timeout)
            except TimeoutError as err:
                raise XyeTimeout(f"no reply from unit {frame[2]}") from err
            except OSError as err:
                await self._close_link()
                raise XyeConnectionError(f"link: {err!r}") from err
            except XyeConnectionError:
                await self._close_link()
                raise
            finally:
                self._pending = None
                self._last_frame_at = time.monotonic()

    async def query(self, address: int, *, timeout: float | None = None) -> UnitStatus:
        reply = await self._request(build_query(address, self.master), timeout or self.response_timeout)
        return self._parse(reply)

    async def set_state(
        self, address: int, *, mode: Mode, fan: Fan, setpoint: int | None, flags: int = 0
    ) -> UnitStatus:
        frame = build_set(
            address, self.master, mode=mode, fan=fan, setpoint=setpoint, flags=flags, profile=self.profile
        )
        return self._parse(await self._request(frame, self.response_timeout))

    def _parse(self, reply: bytes) -> UnitStatus:
        try:
            return parse_reply(reply, self.profile)
        except FrameError as err:
            raise XyeProtocolError(str(err)) from err

    async def listen(self, seconds: float) -> int:
        """Listen without transmitting; return how many requests from another master were heard."""
        await self.open()
        before = self.foreign_master_frames
        await asyncio.sleep(seconds)
        return self.foreign_master_frames - before

    async def scan(
        self,
        addresses: Iterable[int] = ADDRESSES,
        *,
        timeout: float | None = None,
        progress: Callable[[float], None] | None = None,
    ) -> dict[int, UnitStatus]:
        """Query every address; return the units that answered."""
        timeout = SCAN_TIMEOUT if timeout is None else timeout
        addresses = list(addresses)
        found: dict[int, UnitStatus] = {}
        for i, address in enumerate(addresses):
            try:
                found[address] = await self.query(address, timeout=timeout)
            except XyeTimeout:
                pass
            if progress is not None:
                progress((i + 1) / len(addresses))
        return found


__all__ = [
    "BAUDRATE",
    "Command",
    "XyeBus",
    "XyeConnectionError",
    "XyeError",
    "XyeForeignMaster",
    "XyeProtocolError",
    "XyeTimeout",
]
