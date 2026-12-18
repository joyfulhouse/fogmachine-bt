"""A malformed device frame is an ordinary BLE failure, not an unexpected error.

``protocol.parse_*`` raise ``ProtocolError`` on a garbled or truncated frame
(a marginal link can deliver one). Before this fix it escaped the client and
coordinator as-is:

- a poll skipped ``_on_failure``: no backoff, no hold-last-state, and HA
  logged "Unexpected error fetching" with a traceback;
- the switch and config writes raised a raw ``ProtocolError`` instead of
  ``HomeAssistantError``;
- connection history recorded the poll as ``ok`` because parsing happened
  after the recorded operation ended.

These tests drive the REAL client and coordinator over a fake GATT link that
answers with a malformed frame. No radio is involved.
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
from custom_components.fogmachine_bt.fogmachine.client import (
    FogMachineBLEClient,
    FogMachineError,
)

ADDRESS = "AA:BB:CC:DD:EE:FF"
GOOD_QUERY = "EE1000000031,EE10011,EE10020,."
# Terminated (so the notify reassembly completes) but not parseable.
GARBLED = "EE1Z."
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
    """Answers the handshake; other replies come from ``replies``."""

    def __init__(self, replies: dict[str, str]) -> None:
        self.is_connected = True
        self.replies = replies
        self._notify = None
        char = SimpleNamespace(properties=["write-without-response", "notify"])
        self.services = SimpleNamespace(get_characteristic=lambda _uuid: char)

    async def start_notify(self, _uuid, callback) -> None:  # noqa: ANN001
        self._notify = callback

    async def write_gatt_char(self, _uuid, data, response=False) -> None:  # noqa: ANN001
        request = bytes(data).decode()
        reply = "EE1c0." if request == "EE0c0." else self.replies[request]
        self._notify(None, bytearray(reply.encode()))

    async def disconnect(self) -> None:
        self.is_connected = False


class Clock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay
        await _real_sleep(0)


class FakeEntry:
    title = "FG-test"
    unique_id = ADDRESS

    def async_on_unload(self, func) -> None:  # noqa: ANN001
        pass

    def async_create_background_task(self, hass, target, name):  # noqa: ANN001
        target.close()


@pytest.fixture
def replies() -> dict[str, str]:
    return {"EE000.": GOOD_QUERY}


@pytest.fixture
def gatts() -> list[FakeGatt]:
    return []


@pytest.fixture
async def coord(monkeypatch, replies, gatts) -> FogMachineCoordinator:  # noqa: ANN001
    clock = Clock()
    monkeypatch.setattr(coord_mod, "monotonic_time_coarse", clock)
    monkeypatch.setattr(coord_mod.asyncio, "sleep", clock.sleep)
    last: dict[str, float] = {}

    def info(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        return SimpleNamespace(
            device=BLEDevice(ADDRESS, "FG-test", {}), time=last["t"], rssi=-70
        )

    async def establish(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        gatt = FakeGatt(replies)
        gatts.append(gatt)
        return gatt

    monkeypatch.setattr(bluetooth, "async_last_service_info", info, raising=False)
    monkeypatch.setattr(client_mod, "establish_connection", establish)
    coordinator = FogMachineCoordinator(SimpleNamespace(data={}), FakeEntry(), ADDRESS)
    # A steady advertising run past the settle period.
    end = clock.now + ADVERT_SETTLE_SECONDS + 1
    while clock.now < end:
        last["t"] = clock.now
        coordinator._async_sample()
        clock.now += ADVERT_SAMPLE_SECONDS
    last["t"] = clock.now
    coordinator._async_sample()
    return coordinator


async def test_garbled_poll_is_a_poll_failure_with_backoff(coord, replies, gatts):
    replies["EE000."] = GARBLED
    with pytest.raises(UpdateFailed, match="malformed"):
        await coord._async_update_data()
    assert coord._failures == 1
    assert coord.update_interval > timedelta(seconds=DEFAULT_SCAN_INTERVAL)
    failure = coord.history.last_failure
    assert failure is not None and failure.operation == "poll"
    assert failure.outcome == h.OUTCOME_COMMAND_ERROR
    assert coord.history.last_success is None
    assert coord._last_poll["error"].startswith("FogMachineProtocolError")
    assert all(not g.is_connected for g in gatts)  # link still released


async def test_garbled_poll_holds_last_state_then_recovers(coord, replies):
    await coord._async_update_data()
    coord.data = held = p.FogMachineState(power_on=True)
    replies["EE000."] = GARBLED
    assert await coord._async_update_data() is held  # brief garble ridden out
    assert coord._failures == 1

    replies["EE000."] = GOOD_QUERY
    await coord._async_update_data()
    assert coord._failures == 0
    assert coord.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL)


async def test_garbled_power_ack_raises_home_assistant_error(coord, replies):
    replies["EE0100."] = GARBLED
    with pytest.raises(HomeAssistantError, match="malformed"):
        await coord.async_set_power(True)
    assert coord.history.last_failure.operation == "power"
    assert coord.history.last_failure.outcome == h.OUTCOME_COMMAND_ERROR


async def test_garbled_config_ack_raises_home_assistant_error(coord, replies):
    replies[p.build_weekday(0, True).decode()] = GARBLED
    with pytest.raises(HomeAssistantError, match="malformed"):
        await coord.async_set_weekday(0, True)
    assert coord.history.last_failure.operation.startswith("config: weekday")


async def test_valid_ack_then_garbled_read_back_raises_home_assistant_error(
    coord, replies
):
    # Review finding: the verified-write read-back is a parse site too.
    ack = f"{p.HEADER}{p.PHASE_RESPONSE}{p.CMD_WEEKDAY}{p.RC_OK}{p.END}"
    replies[p.build_weekday(0, True).decode()] = ack
    replies["EE000."] = GARBLED
    with pytest.raises(HomeAssistantError, match="malformed"):
        await coord.async_set_weekday(0, True)
    failure = coord.history.last_failure
    assert failure.operation.startswith("config: weekday")
    assert failure.outcome == h.OUTCOME_COMMAND_ERROR


async def test_power_rejected_by_device_is_recorded_as_failure(coord, replies):
    rejected = f"{p.HEADER}{p.PHASE_RESPONSE}{p.CMD_POWER}{p.RC_FAIL}{p.END}"
    replies["EE0100."] = rejected
    with pytest.raises(HomeAssistantError, match="rejected"):
        await coord.async_set_power(True)
    assert coord.history.last_failure.operation == "power"
    assert coord.history.last_failure.outcome == h.OUTCOME_COMMAND_ERROR
    assert coord.history.last_success is None


async def test_client_wraps_protocol_error_and_keeps_cause(monkeypatch):
    gatt = FakeGatt({"EE000.": GARBLED})

    async def establish(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        return gatt

    monkeypatch.setattr(client_mod, "establish_connection", establish)
    client = FogMachineBLEClient(lambda: BLEDevice(ADDRESS, "FG-test", {}), "FG")
    with pytest.raises(FogMachineError) as info:
        await client.async_query()
    assert isinstance(info.value.__cause__, p.ProtocolError)
    assert not gatt.is_connected
