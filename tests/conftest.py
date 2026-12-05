"""Shared fixtures: the bus simulator as a real TCP server (a transparent bridge), and the custom component."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# The Home Assistant test plugin blocks sockets, but the simulator is a real TCP server on localhost.
import pytest_socket

pytest_socket.disable_socket = lambda *args, **kwargs: None

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "simulator"))

from xye_simulator import XyeSimulator  # noqa: E402


@pytest.fixture
async def sim():
    simulator = XyeSimulator()
    await simulator.start()
    yield simulator
    await simulator.stop()


def url(sim) -> str:
    return f"socket://127.0.0.1:{sim.port}"


@pytest.fixture(autouse=True)
def _enable_custom_integrations(request):
    # Only the Home Assistant tests need this (and the hass fixture); the plain tests run without it.
    if "hass" in request.fixturenames:
        request.getfixturevalue("enable_custom_integrations")
