"""The bus master against the simulator over a real TCP socket (socket:// through serialx)."""
import asyncio

import pytest

from custom_components.midea_xye.bus import (
    XyeBus,
    XyeConnectionError,
    XyeForeignMaster,
    XyeTimeout,
)
from custom_components.midea_xye.xye import Fan, Mode

from .conftest import url


@pytest.fixture
async def bus(sim):
    b = XyeBus(url(sim), response_timeout=0.3)
    yield b
    await b.close()


async def test_query(bus, sim):
    status = await bus.query(2)
    assert status.address == 2 and status.room_temperature == 23.5
    assert sim.requests[-1][1:3] == bytes([0xC0, 2])


async def test_set_returns_the_new_state(bus, sim):
    status = await bus.set_state(1, mode=Mode.HEAT, fan=Fan.HIGH, setpoint=26, flags=0x04)
    assert (status.mode, status.setpoint, status.swing, status.fan_speed) == (Mode.HEAT, 26, True, 1)
    assert sim.sets == [(1, 0x84, 0x01, 26, 0x04)]


async def test_missing_unit_times_out_and_the_bus_keeps_working(bus):
    with pytest.raises(XyeTimeout):
        await bus.query(9)
    assert (await bus.query(0)).address == 0


async def test_a_set_is_never_resent(bus, sim):
    sim.drop_next = 1
    with pytest.raises(XyeTimeout):
        await bus.set_state(1, mode=Mode.COOL, fan=Fan.AUTO, setpoint=22)
    await asyncio.sleep(0.3)
    assert [r[1] for r in sim.requests].count(0xC3) == 1


async def test_late_reply_is_not_taken_for_the_next_one(bus, sim):
    sim.units[3].setpoint = 19
    sim.late_reply_next = 0.45
    with pytest.raises(XyeTimeout):
        await bus.query(3)
    status = await bus.query(0)  # the late reply from unit 3 arrives while this one waits
    assert status.address == 0 and status.setpoint == 24


async def test_echoing_adapter(bus, sim):
    sim.echo = True
    assert (await bus.query(1)).address == 1
    assert bus.foreign_master_frames == 0


async def test_scan_finds_the_units(bus, sim):
    seen = []
    found = await bus.scan(range(6), timeout=0.15, progress=seen.append)
    assert sorted(found) == [0, 1, 2, 3]
    assert seen[-1] == 1.0 and len(seen) == 6


async def test_another_master_blocks_transmitting(bus, sim):
    sim.foreign_master = True
    assert await bus.listen(0.5) > 0
    with pytest.raises(XyeForeignMaster):
        await bus.query(0)
    assert not any(r[1] == 0xC0 and r[3] == 0 for r in sim.requests)  # nothing of ours went out


async def test_connection_refused():
    bus = XyeBus("socket://127.0.0.1:1")
    with pytest.raises(XyeConnectionError):
        await bus.query(0)


async def test_missing_device():
    with pytest.raises(XyeConnectionError):
        await XyeBus("/dev/does-not-exist-xye").query(0)


async def test_reconnects_after_the_link_drops(bus, sim):
    await bus.query(0)
    sim.drop_connections()
    await asyncio.sleep(0.1)
    try:
        await bus.query(0)
    except (XyeConnectionError, XyeTimeout):
        pass  # the request in flight may fail; the next one reopens the link
    assert (await bus.query(1)).address == 1


async def test_requests_never_interleave(bus):
    results = await asyncio.gather(*(bus.query(a) for a in (0, 1, 2, 3, 0)))
    assert [s.address for s in results] == [0, 1, 2, 3, 0]
