"""A proxy timeout after the link is up is an ordinary BLE failure.

ESPHome's Bluetooth client raises a bare ``TimeoutError`` (not a
``BleakError``) when the proxy does not answer a GATT write, a notify
subscription or a disconnect request in time. Before this fix it escaped the
client as-is:

- a disconnect that timed out *after* a command had succeeded replaced the
  result: an acknowledged power-on raised and left the switch showing off
  while the machine was running, and a good poll was thrown away;
- a poll skipped ``_on_failure``: entities went unavailable at once, with no
  hold-last-state and no backoff;
- the switch and config writes raised a raw ``TimeoutError`` instead of
  ``HomeAssistantError``.

These tests drive the REAL client and coordinator over a fake GATT link. No
radio is involved.
"""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import timedelta
from types import SimpleNamespace

import pytest
from bleak.backends.device import BLEDevice
from homeassistant.components import bluetooth
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.fogmachine_bt import coordinator as coord_mod
from custom_components.fogmachine_bt.const import (
    ADVERT_SAMPLE_SECONDS,
    ADVERT_SETTLE_SECONDS,
    DEFAULT_SCAN_INTERVAL,
)
from custom_components.fogmachine_bt.coordinator import FogMachineCoordinator
from custom_components.fogmachine_bt.fogmachine import client as client_mod
from custom_components.fogmachine_bt.fogmachine import history as h
from custom_components.fogmachine_bt.fogmachine import protocol as p

ADDRESS = "AA:BB:CC:DD:EE:FF"
REPLIES = {
    "EE0c0.": "EE1c0.",
    "EE000.": "EE1000000031,EE10011,EE10020,EE10030000000,.",
    "EE0100.": "EE110.",
    p.build_weekday(0, True).decode(): "EE130.",
}
_real_sleep = asyncio.sleep


def _real_ha_installed() -> bool:
    try:
        return importlib.util.find_spec("homeassistant") is not None
    except ValueError:
        return False


pytestmark = pytest.mark.skipif(
    _real_ha_installed(), reason="these tests target the conftest HA stubs"
)


class FakeGatt:
    """Answers every request; calls named in ``stalled`` time out."""

    def __init__(self, stalled: set[str]) -> None:
        self.is_connected = True
        self.stalled = stalled
        self.disconnects = 0
        self._notify = None
        char = SimpleNamespace(properties=["write-without-response", "notify"])
        self.services = SimpleNamespace(get_characteristic=lambda _uuid: char)

    async def start_notify(self, _uuid, callback) -> None:  # noqa: ANN001
        if "start_notify" in self.stalled:
            raise TimeoutError("proxy did not answer")
        self._notify = callback

    async def write_gatt_char(self, _uuid, data, response=False) -> None:  # noqa: ANN001
        request = bytes(data).decode()
        if request in self.stalled:
            raise TimeoutError("proxy did not answer")
        self._notify(None, bytearray(REPLIES[request].encode()))

    async def disconnect(self) -> None:
        self.disconnects += 1
        self.is_connected = False
        if "disconnect" in self.stalled:
            raise TimeoutError("proxy did not answer")


class FakeEntry:
    title = "FG-test"
    unique_id = ADDRESS


@pytest.fixture
def stalled() -> set[str]:
    return set()


@pytest.fixture
def gatts() -> list[FakeGatt]:
    return []


@pytest.fixture
async def coord(monkeypatch, stalled, gatts) -> FogMachineCoordinator:  # noqa: ANN001
    now = 10_000.0

    async def sleep(delay: float) -> None:
        nonlocal now
        now += delay
        await _real_sleep(0)

    monkeypatch.setattr(coord_mod, "monotonic_time_coarse", lambda: now)
    monkeypatch.setattr(coord_mod.asyncio, "sleep", sleep)

    def info(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        return SimpleNamespace(
            device=BLEDevice(ADDRESS, "FG-test", {}), time=now, rssi=-70
        )

    async def establish(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        gatts.append(FakeGatt(stalled))
        return gatts[-1]

    monkeypatch.setattr(bluetooth, "async_last_service_info", info, raising=False)
    monkeypatch.setattr(client_mod, "establish_connection", establish)
    coordinator = FogMachineCoordinator(SimpleNamespace(data={}), FakeEntry(), ADDRESS)
    # A steady advertising run past the settle period.
    coordinator._async_sample()
    for _ in range(ADVERT_SETTLE_SECONDS // ADVERT_SAMPLE_SECONDS + 1):
        now += ADVERT_SAMPLE_SECONDS
        coordinator._async_sample()
    return coordinator


# -- the command succeeded; only the disconnect afterwards timed out ------- #
async def test_acknowledged_power_on_survives_disconnect_timeout(coord, stalled, gatts):
    coord.data = p.FogMachineState(power_on=False)
    stalled.add("disconnect")
    await coord.async_set_power(True)
    assert coord.data.power_on is True
    assert coord.history.last_success.operation == "power"
    assert coord.history.last_failure is None
    assert gatts[0].disconnects == 1


async def test_good_poll_survives_disconnect_timeout(coord, stalled):
    stalled.add("disconnect")
    state = await coord._async_update_data()
    assert state.running_seconds == 31
    assert coord._failures == 0
    assert coord.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL)
    assert coord.history.last_success.operation == "poll"


async def test_verified_config_write_survives_disconnect_timeout(coord, stalled):
    stalled.add("disconnect")
    await coord.async_set_weekday(0, True)
    assert coord.history.last_success.operation.startswith("config: weekday")


# -- the operation itself timed out ---------------------------------------- #
@pytest.mark.parametrize(
    ("step", "outcome"),
    [
        ("EE000.", h.OUTCOME_COMMAND_ERROR),
        ("start_notify", h.OUTCOME_SETUP_ERROR),
        ("EE0c0.", h.OUTCOME_SETUP_ERROR),
    ],
)
async def test_stalled_poll_backs_off_and_holds_last_state(
    coord, stalled, gatts, step, outcome
):
    coord.data = held = p.FogMachineState(power_on=True)
    stalled.add(step)
    assert await coord._async_update_data() is held
    assert coord._failures == 1
    assert coord.update_interval > timedelta(seconds=DEFAULT_SCAN_INTERVAL)
    assert coord.history.last_failure.outcome == outcome
    assert gatts[0].disconnects == 1  # link still released
    # The link came up, so this is not the link-level timeout of issue #7.
    assert coord._ble_cooldown_until is None


async def test_stalled_first_poll_raises_update_failed(coord, stalled):
    stalled.add("EE000.")
    with pytest.raises(UpdateFailed, match="timed out"):
        await coord._async_update_data()


async def test_stalled_power_write_raises_home_assistant_error(coord, stalled):
    coord.data = p.FogMachineState(power_on=False)
    stalled.add("EE0100.")
    with pytest.raises(HomeAssistantError, match="timed out"):
        await coord.async_set_power(True)
    assert coord.data.power_on is False
    assert coord.history.last_failure.outcome == h.OUTCOME_COMMAND_ERROR


async def test_stalled_config_write_raises_home_assistant_error(coord, stalled):
    stalled.add(p.build_weekday(0, True).decode())
    with pytest.raises(HomeAssistantError, match="timed out"):
        await coord.async_set_weekday(0, True)
