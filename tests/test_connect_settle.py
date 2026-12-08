"""Connect gate: settle period, post-timeout cooldown, run tracking (issue #7).

Over an ESPHome proxy, connecting on the very first advertisement after the
machine (re)appeared timed out at the link layer, after which the module
stopped advertising until power-cycled. These tests drive the REAL
``FogMachineBLEClient`` (command lock, connect gate hook, handshake/query
transactions) over a fake GATT transport, so the gate is exercised exactly
where connections happen:

- no connection until the device has advertised for ADVERT_SETTLE_SECONDS,
  re-checked inside the client's serialized operation (queued ops included);
- any link-level connect timeout (poll, switch or config write) starts a
  cooldown that every later connect observes, and is cleared only when the
  device reappears after being silent;
- runs are tracked from HA's advert history, which updates on every advert
  even when HA suppresses the callback for an identical payload;
- one link attempt per operation, checked against the real
  bleak-retry-connector retry loop.
"""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import timedelta
from types import SimpleNamespace

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakNotFoundError
from homeassistant.components import bluetooth
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.fogmachine_bt import coordinator as coord_mod
from custom_components.fogmachine_bt.const import (
    ADVERT_GAP_SECONDS,
    ADVERT_SAMPLE_SECONDS,
    ADVERT_SETTLE_SECONDS,
    CONNECT_TIMEOUT_BACKOFF,
    DEFAULT_SCAN_INTERVAL,
    FRESH_ADVERTISEMENT_SECONDS,
)
from custom_components.fogmachine_bt.coordinator import FogMachineCoordinator
from custom_components.fogmachine_bt.fogmachine import client as client_mod
from custom_components.fogmachine_bt.fogmachine.client import (
    FogMachineBLEClient,
    FogMachineConnectTimeoutError,
    FogMachineError,
)

ADDRESS = "AA:BB:CC:DD:EE:FF"
_real_sleep = asyncio.sleep  # captured before the clock fixture patches it
QUERY_REPLY = "EE1000000031,EE10011,EE10020,."


def _real_ha_installed() -> bool:
    try:
        return importlib.util.find_spec("homeassistant") is not None
    except ValueError:  # stub module in sys.modules has no __spec__
        return False


stub_only = pytest.mark.skipif(
    _real_ha_installed(), reason="coordinator tests target the conftest HA stubs"
)


def _link_timeout() -> BleakNotFoundError:
    """What bleak-retry-connector raises for a link-level connect timeout."""
    try:
        try:
            raise TimeoutError("Timeout waiting for connect response")
        except TimeoutError as inner:
            raise BleakNotFoundError("Failed to connect after 1 attempt(s)") from inner
    except BleakNotFoundError as err:
        return err


class Clock:
    """Controllable monotonic clock; the fake sleep advances it."""

    def __init__(self) -> None:
        self.now = 10_000.0
        self.sleeps: list[float] = []
        self.on_sleep = None  # optional hook() run after time has advanced

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay
        if self.on_sleep is not None:
            self.on_sleep()
        await _real_sleep(0)  # let other tasks run, like a real sleep


class Radio:
    """HA's advert history for the device plus a fake GATT link to it."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.last_advert: float | None = None
        self.connect_times: list[float] = []
        self.connect_errors: list[BaseException] = []

    # -- advertising (what async_last_service_info returns) -------------- #
    def advertise(self) -> None:
        self.last_advert = self.clock.now

    def info(self):  # noqa: ANN201
        if self.last_advert is None:
            return None
        return SimpleNamespace(
            device=SimpleNamespace(address=ADDRESS), time=self.last_advert
        )

    # -- GATT link (what establish_connection returns) ------------------- #
    async def establish(self, *_a, **_k):  # noqa: ANN002, ANN003
        if self.connect_errors:
            raise self.connect_errors.pop(0)
        self.connect_times.append(self.clock.now)
        return FakeGatt()


class FakeGatt:
    """Connected BleakClient stand-in answering the FG ASCII protocol."""

    def __init__(self) -> None:
        self.is_connected = True
        self._notify = None
        char = SimpleNamespace(properties=["write-without-response", "notify"])
        self.services = SimpleNamespace(get_characteristic=lambda _uuid: char)

    async def start_notify(self, _uuid, callback) -> None:  # noqa: ANN001
        self._notify = callback

    async def write_gatt_char(self, _uuid, data, response=False) -> None:  # noqa: ANN001
        request = bytes(data).decode()
        reply = {
            "EE0c0.": "EE1c0.",
            "EE000.": QUERY_REPLY,
            "EE0100.": "EE110.",
            "EE0101.": "EE110.",
            "EE0200.": "EE120.",
        }[request]
        self._notify(None, bytearray(reply.encode()))

    async def disconnect(self) -> None:
        self.is_connected = False


class FakeEntry:
    title = "FG-test"

    def __init__(self) -> None:
        self.tasks: list[str] = []

    def async_on_unload(self, func) -> None:  # noqa: ANN001
        pass

    def async_create_background_task(self, hass, target, name):  # noqa: ANN001
        self.tasks.append(name)
        target.close()  # not awaited in these tests


@pytest.fixture
def clock(monkeypatch) -> Clock:  # noqa: ANN001
    c = Clock()
    monkeypatch.setattr(coord_mod, "monotonic_time_coarse", c)
    monkeypatch.setattr(coord_mod.asyncio, "sleep", c.sleep)
    return c


@pytest.fixture
def radio(monkeypatch, clock) -> Radio:  # noqa: ANN001
    r = Radio(clock)
    monkeypatch.setattr(
        bluetooth, "async_last_service_info", lambda *_a, **_k: r.info(), raising=False
    )
    monkeypatch.setattr(client_mod, "establish_connection", r.establish)
    return r


@pytest.fixture
async def coord(radio) -> FogMachineCoordinator:  # noqa: ANN001
    coordinator = FogMachineCoordinator(SimpleNamespace(), FakeEntry(), ADDRESS)

    async def request_refresh() -> None:
        pass

    coordinator.async_request_refresh = request_refresh
    return coordinator


def advertise_for(coord, radio, clock, seconds: float) -> None:  # noqa: ANN001
    """Device advertises continuously; HA's sampler observes it periodically.

    Only the history is updated (identical payloads: HA fires no callback).
    """
    end = clock.now + seconds
    while True:
        radio.advertise()
        coord._async_sample()
        if clock.now >= end:
            return
        clock.now = min(end, clock.now + ADVERT_SAMPLE_SECONDS)


def go_silent_for(coord, radio, clock, seconds: float) -> None:  # noqa: ANN001
    end = clock.now + seconds
    while clock.now < end:
        clock.now = min(end, clock.now + ADVERT_SAMPLE_SECONDS)
        coord._async_sample()


# --- settle ------------------------------------------------------------------ #
@stub_only
async def test_first_poll_waits_for_settle_before_connecting(coord, radio, clock):
    radio.advertise()  # HA start / first sighting: run just began
    start = clock.now
    await coord._async_update_data()
    assert clock.sleeps == [pytest.approx(ADVERT_SETTLE_SECONDS)]
    assert radio.connect_times == [pytest.approx(start + ADVERT_SETTLE_SECONDS)]


@stub_only
async def test_steady_identical_adverts_never_wait_again(coord, radio, clock):
    # Regression (review finding 4): HA suppresses callbacks for identical
    # payloads, so only the history timestamp moves. A long-running device
    # must not be treated as a new run at every poll.
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS + 1)
    await coord._async_update_data()
    advertise_for(coord, radio, clock, DEFAULT_SCAN_INTERVAL)
    await coord._async_update_data()
    assert clock.sleeps == []
    assert len(radio.connect_times) == 2


@stub_only
async def test_short_gap_restarts_the_run(coord, radio, clock):
    advertise_for(coord, radio, clock, 120)
    go_silent_for(coord, radio, clock, ADVERT_GAP_SECONDS + 1)  # quick replug
    radio.advertise()
    await coord._async_update_data()
    assert clock.sleeps == [pytest.approx(ADVERT_SETTLE_SECONDS)]


@stub_only
async def test_silent_during_settle_does_not_connect(coord, radio, clock):
    radio.advertise()

    def go_stale() -> None:
        clock.now += FRESH_ADVERTISEMENT_SECONDS  # no advert since

    clock.on_sleep = go_stale
    with pytest.raises(UpdateFailed, match="not currently reachable"):
        await coord._async_update_data()
    assert radio.connect_times == []
    assert coord._awaiting_advert


@stub_only
async def test_gate_gives_up_if_advertising_keeps_restarting(coord, radio, clock):
    radio.advertise()

    # Each settle wait ends on the first advert after a >gap silence.
    clock.on_sleep = radio.advertise
    with pytest.raises(UpdateFailed, match="kept restarting"):
        await coord._async_update_data()
    assert radio.connect_times == []


@stub_only
async def test_queued_operation_settles_on_a_run_that_started_while_queued(
    coord, radio, clock
):
    # Regression (review finding 3): the gate must run inside the client's
    # serialized operation, right before connecting -- not before queueing.
    advertise_for(coord, radio, clock, 120)  # long settled
    client = coord._client
    await client._lock.acquire()  # another BLE operation is in progress
    switch = asyncio.create_task(coord.async_set_power(True))
    await _real_sleep(0)
    go_silent_for(coord, radio, clock, FRESH_ADVERTISEMENT_SECONDS + 1)
    radio.advertise()  # power-cycled: first advert of a new run
    coord._async_sample()
    new_run = radio.last_advert
    client._lock.release()
    await switch
    assert radio.connect_times == [pytest.approx(new_run + ADVERT_SETTLE_SECONDS)]


# --- cooldown after a link-level connect timeout --------------------------- #
@stub_only
async def test_poll_timeout_blocks_immediate_refresh(coord, radio, clock):
    # Regression (review finding 2): update_interval is not a connect deadline.
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed, match="timed out"):
        await coord._async_update_data()
    assert coord.update_interval >= timedelta(seconds=CONNECT_TIMEOUT_BACKOFF)

    advertise_for(coord, radio, clock, 30)  # still advertising
    with pytest.raises(UpdateFailed, match="not connecting for another"):
        await coord._async_update_data()  # manual refresh
    with pytest.raises(HomeAssistantError, match="not connecting for another"):
        await coord.async_set_power(True)
    assert radio.connect_times == []


@stub_only
async def test_switch_timeout_records_the_cooldown(coord, radio, clock):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(HomeAssistantError, match="timed out"):
        await coord.async_set_power(True)
    assert coord.update_interval >= timedelta(seconds=CONNECT_TIMEOUT_BACKOFF)
    with pytest.raises(UpdateFailed, match="not connecting for another"):
        await coord._async_update_data()
    assert radio.connect_times == []


@stub_only
async def test_config_write_timeout_records_the_cooldown(coord, radio, clock):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(HomeAssistantError, match="timed out"):
        await coord.async_set_mode("always")
    assert coord.update_interval >= timedelta(seconds=CONNECT_TIMEOUT_BACKOFF)
    with pytest.raises(HomeAssistantError, match="not connecting for another"):
        await coord.async_set_mode("always")
    assert radio.connect_times == []


@stub_only
async def test_operation_queued_behind_a_timed_out_poll_observes_cooldown(
    coord, radio, clock
):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    poll = asyncio.create_task(coord._async_update_data())
    switch = asyncio.create_task(coord.async_set_power(True))
    results = await asyncio.gather(poll, switch, return_exceptions=True)
    assert isinstance(results[0], UpdateFailed)
    assert isinstance(results[1], HomeAssistantError)
    assert "not connecting for another" in str(results[1])
    assert radio.connect_times == []


@stub_only
async def test_other_connect_failures_do_not_start_cooldown(coord, radio, clock):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [BleakError("status=133")]
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    assert coord.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL * 2)
    await coord._async_update_data()  # next attempt is allowed
    assert len(radio.connect_times) == 1


@stub_only
async def test_cooldown_expires(coord, radio, clock):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    advertise_for(coord, radio, clock, CONNECT_TIMEOUT_BACKOFF)
    await coord._async_update_data()
    assert len(radio.connect_times) == 1


@stub_only
async def test_reappearance_from_history_alone_clears_cooldown_and_polls(
    coord, radio, clock
):
    # Regression (review finding 4): the reappearing advert has the same
    # payload, so HA fires no callback; the sampler must still see it.
    entry = coord.config_entry
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()

    go_silent_for(coord, radio, clock, FRESH_ADVERTISEMENT_SECONDS + 1)  # wedged
    assert entry.tasks == []
    radio.advertise()  # power-cycled
    coord._async_sample()
    assert len(entry.tasks) == 1
    assert coord._retry_after is None
    assert coord.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL)

    # The recovery poll still waits out the settle period.
    reappeared = radio.last_advert
    await coord._async_update_data()
    assert radio.connect_times == [pytest.approx(reappeared + ADVERT_SETTLE_SECONDS)]


@stub_only
async def test_proxy_scan_pause_does_not_clear_cooldown(coord, radio, clock):
    # The proxy stops scanning for ~20 s while it tries to connect; that is a
    # gap (new run) but not a reappearance from silence.
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    go_silent_for(coord, radio, clock, 20)
    advertise_for(coord, radio, clock, 60)
    assert coord.config_entry.tasks == []
    assert coord._retry_after is not None


@stub_only
async def test_callback_path_also_tracks_reappearance(coord, radio, clock):
    # A poll found the device silent; a (non-duplicate) advert callback is the
    # fastest reappearance signal.
    with pytest.raises(UpdateFailed, match="not currently reachable"):
        await coord._async_update_data()
    radio.advertise()
    coord._async_on_advert(radio.info(), bluetooth.BluetoothChange.ADVERTISEMENT)
    assert len(coord.config_entry.tasks) == 1
    coord._async_on_advert(radio.info(), bluetooth.BluetoothChange.ADVERTISEMENT)
    assert len(coord.config_entry.tasks) == 1  # steady adverts: no re-trigger


# --- client: one link attempt, timeouts classified ------------------------ #
async def test_real_connector_makes_a_single_attempt_on_timeout(monkeypatch):
    # Regression (review finding 1): drive bleak-retry-connector's real retry
    # loop; only the backend connect() is faked.
    attempts: list[float] = []

    class TimingOutBleak:
        def __init__(self, *_a, **_k) -> None:
            pass

        async def connect(self, **_kwargs) -> None:
            attempts.append(1)
            raise TimeoutError("Timeout waiting for connect response")

    monkeypatch.setattr(client_mod, "BleakClientWithServiceCache", TimingOutBleak)
    timeouts: list[int] = []
    device = BLEDevice(ADDRESS, "FG-test", {"source": "proxy"})
    client = FogMachineBLEClient(
        lambda: device, "FG-test", on_connect_timeout=lambda: timeouts.append(1)
    )
    with pytest.raises(FogMachineConnectTimeoutError):
        await client._ensure_connected()
    assert len(attempts) == 1
    assert timeouts == [1]


@pytest.mark.parametrize(
    "exc", [BleakError("status=133"), BleakNotFoundError("device not found")]
)
async def test_client_passes_other_connect_errors_through(monkeypatch, exc):
    async def establish(*_a, **_k):
        raise exc

    monkeypatch.setattr(client_mod, "establish_connection", establish)
    timeouts: list[int] = []
    client = FogMachineBLEClient(
        lambda: SimpleNamespace(address=ADDRESS),
        "FG-test",
        on_connect_timeout=lambda: timeouts.append(1),
    )
    with pytest.raises(type(exc)) as info:
        await client._ensure_connected()
    assert info.value is exc
    assert timeouts == []


async def test_client_gate_refusal_prevents_connect(monkeypatch):
    connects: list[int] = []

    async def establish(*_a, **_k):
        connects.append(1)

    async def refuse() -> None:
        raise FogMachineError("not now")

    monkeypatch.setattr(client_mod, "establish_connection", establish)
    client = FogMachineBLEClient(
        lambda: SimpleNamespace(address=ADDRESS), "FG-test", connect_gate=refuse
    )
    with pytest.raises(FogMachineError, match="not now"):
        await client.async_query()
    assert connects == []


async def test_client_does_not_swallow_cancellation(monkeypatch):
    async def establish(*_a, **_k):
        raise asyncio.CancelledError

    monkeypatch.setattr(client_mod, "establish_connection", establish)
    client = FogMachineBLEClient(lambda: SimpleNamespace(address=ADDRESS), "FG-test")
    with pytest.raises(asyncio.CancelledError):
        await client._ensure_connected()
