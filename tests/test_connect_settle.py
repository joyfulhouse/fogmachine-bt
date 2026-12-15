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

import bleak_retry_connector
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

    def advertise_mid_settle(self) -> None:
        """Simulate a further advert halfway through a full settle wait."""
        self.last_advert = self.clock.now - ADVERT_SETTLE_SECONDS / 2

    def info(self):  # noqa: ANN201
        if self.last_advert is None:
            return None
        device = BLEDevice(ADDRESS, "FG-test", {"source": "proxy"})
        return SimpleNamespace(device=device, time=self.last_advert)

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
    coordinator = FogMachineCoordinator(SimpleNamespace(data={}), FakeEntry(), ADDRESS)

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
    clock.on_sleep = radio.advertise_mid_settle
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
async def test_old_proxy_callback_cannot_break_a_settled_run(coord, radio, clock):
    advertise_for(coord, radio, clock, 30)
    older = radio.info()
    older.time -= 30
    coord._async_on_advert(older, bluetooth.BluetoothChange.ADVERTISEMENT)
    clock.on_sleep = radio.advertise_mid_settle
    await coord._async_update_data()
    assert clock.sleeps == []


@stub_only
@pytest.mark.parametrize("lag", [0, 11])
async def test_proxy_replay_cannot_backdate_a_reappearing_run(coord, radio, clock, lag):
    advertise_for(coord, radio, clock, 30)
    go_silent_for(coord, radio, clock, FRESH_ADVERTISEMENT_SECONDS + 5)
    start = clock.now
    radio.advertise()
    coord._async_sample()
    older = radio.info()
    older.time -= lag
    radio.last_advert = None
    coord._async_sample()
    coord._async_on_advert(older, bluetooth.BluetoothChange.ADVERTISEMENT)
    clock.now += 1
    advertise_for(coord, radio, clock, 10)
    await coord._async_update_data()
    assert radio.connect_times == [start + 1 + ADVERT_SETTLE_SECONDS]


@stub_only
async def test_short_gap_restarts_the_run(coord, radio, clock):
    advertise_for(coord, radio, clock, 120)
    go_silent_for(coord, radio, clock, ADVERT_GAP_SECONDS + 1)  # quick replug
    radio.advertise()
    clock.on_sleep = radio.advertise_mid_settle
    await coord._async_update_data()
    assert clock.sleeps == [pytest.approx(ADVERT_SETTLE_SECONDS)]


@stub_only
@pytest.mark.parametrize("age", [0, FRESH_ADVERTISEMENT_SECONDS - 5])
async def test_single_advert_never_settles_and_next_run_recovers(
    coord, radio, clock, age
):
    radio.advertise()
    clock.now += age
    with pytest.raises(UpdateFailed, match="not currently reachable"):
        await coord._async_update_data()
    assert radio.connect_times == []
    coord._async_sample()
    assert coord.config_entry.tasks == []

    start = clock.now
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    assert len(coord.config_entry.tasks) == 1
    await coord._async_update_data()
    assert radio.connect_times == [start + ADVERT_SETTLE_SECONDS]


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
    clock.on_sleep = radio.advertise_mid_settle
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
async def test_ha_retry_delay_is_independent_of_ble_cooldown(coord, radio, clock):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    coord._retry_after = 5
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed, match="timed out"):
        await coord._async_update_data()
    assert coord._retry_after == 5

    # HA consumes its delay when scheduling the next refresh.
    coord._retry_after = None
    with pytest.raises(UpdateFailed, match="not connecting for another"):
        await coord._async_update_data()
    assert radio.connect_times == []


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
    assert coord._ble_cooldown_until is None
    assert coord.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL)

    # The recovery poll still waits out the settle period.
    reappeared = radio.last_advert
    clock.on_sleep = radio.advertise_mid_settle
    await coord._async_update_data()
    assert radio.connect_times == [pytest.approx(reappeared + ADVERT_SETTLE_SECONDS)]


@stub_only
@pytest.mark.parametrize("gap", [10, FRESH_ADVERTISEMENT_SECONDS])
async def test_missing_history_does_not_bypass_cooldown(coord, radio, clock, gap):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed, match="timed out"):
        await coord._async_update_data()
    deadline = coord._ble_cooldown_until
    radio.last_advert = None
    go_silent_for(coord, radio, clock, gap)
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    assert coord.config_entry.tasks == []
    assert coord._ble_cooldown_until == deadline
    with pytest.raises(UpdateFailed, match="not connecting for another"):
        await coord._async_update_data()
    assert radio.connect_times == []


@stub_only
@pytest.mark.parametrize("sample_during_connect", [False, True])
async def test_pre_timeout_advert_cannot_cancel_new_cooldown(
    coord, radio, clock, monkeypatch, sample_during_connect
):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)

    async def timeout(*args, **kwargs):
        clock.now += FRESH_ADVERTISEMENT_SECONDS + 1
        radio.advertise()
        if sample_during_connect:
            coord._async_sample()
        clock.now += 1
        raise _link_timeout()

    monkeypatch.setattr(client_mod, "establish_connection", timeout)
    with pytest.raises(UpdateFailed, match="timed out"):
        await coord._async_update_data()
    coord._async_sample()
    assert coord._ble_cooldown_until == clock.now + CONNECT_TIMEOUT_BACKOFF
    assert coord.config_entry.tasks == []


@stub_only
@pytest.mark.parametrize("downtime", [0, FRESH_ADVERTISEMENT_SECONDS + 5])
async def test_reload_does_not_bypass_or_extend_cooldown(coord, radio, clock, downtime):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed, match="timed out"):
        await coord._async_update_data()
    deadline = clock.now + CONNECT_TIMEOUT_BACKOFF
    await coord.async_shutdown()
    clock.now += downtime
    reloaded = FogMachineCoordinator(coord.hass, FakeEntry(), ADDRESS)
    reloaded._async_sample()
    advertise_for(reloaded, radio, clock, ADVERT_SETTLE_SECONDS)
    with pytest.raises(UpdateFailed, match="not connecting for another"):
        await reloaded._async_update_data()
    assert radio.connect_times == []
    advertise_for(reloaded, radio, clock, deadline - clock.now)
    await reloaded._async_update_data()
    assert radio.connect_times == [deadline]


@stub_only
async def test_reload_after_cooldown_accepts_current_history(coord, radio, clock):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed, match="timed out"):
        await coord._async_update_data()
    await coord.async_shutdown()
    clock.now += CONNECT_TIMEOUT_BACKOFF
    radio.advertise()
    start = clock.now
    reloaded = FogMachineCoordinator(coord.hass, FakeEntry(), ADDRESS)
    assert reloaded._ble_cooldown_until is None
    clock.on_sleep = radio.advertise_mid_settle
    await reloaded._async_update_data()
    assert radio.connect_times == [start + ADVERT_SETTLE_SECONDS]


@stub_only
async def test_reload_can_recover_after_observed_silence(coord, radio, clock):
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed, match="timed out"):
        await coord._async_update_data()
    await coord.async_shutdown()
    clock.now += 30
    reloaded = FogMachineCoordinator(coord.hass, FakeEntry(), ADDRESS)
    reloaded.async_request_refresh = coord.async_request_refresh
    go_silent_for(reloaded, radio, clock, FRESH_ADVERTISEMENT_SECONDS + 1)
    advertise_for(reloaded, radio, clock, ADVERT_SETTLE_SECONDS)
    assert len(reloaded.config_entry.tasks) == 1
    await reloaded._async_update_data()
    assert radio.connect_times == [clock.now]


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
    assert coord._ble_cooldown_until is not None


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


# --- round 2: transient-error retries and between-tick reappearance -------- #
class CountingBackend:
    """Backend client for the REAL establish_connection retry loop."""

    errors: list[BaseException] = []
    attempts: list[float] = []
    clock: Clock | None = None

    def __init__(self, *_a, **_k) -> None:
        pass

    async def connect(self, **_kwargs) -> None:
        cls = type(self)
        cls.attempts.append(cls.clock.now if cls.clock else 0.0)
        raise cls.errors[min(len(cls.attempts), len(cls.errors)) - 1]

    async def disconnect(self) -> None:
        pass


@pytest.fixture
def backend(monkeypatch):  # noqa: ANN001, ANN201
    class Backend(CountingBackend):
        errors = []
        attempts = []

    monkeypatch.setattr(client_mod, "BleakClientWithServiceCache", Backend)
    monkeypatch.setattr(
        client_mod, "establish_connection", bleak_retry_connector.establish_connection
    )
    cleanups: list[float] = []

    async def fast_wait_for_disconnect(_device, delay: float) -> None:  # noqa: ANN001
        cleanups.append(delay)
        if Backend.on_cleanup is not None:
            Backend.on_cleanup()

    Backend.on_cleanup = None
    Backend.cleanups = cleanups
    # Real retry loop; only its inter-attempt backoff sleep is shortened.
    monkeypatch.setattr(
        bleak_retry_connector, "wait_for_disconnect", fast_wait_for_disconnect
    )
    return Backend


@pytest.mark.parametrize(
    "error",
    [
        BleakError("ESP_GATT_CONN_FAIL_ESTABLISH"),
        BleakError("le-connection-abort-by-local"),
        BleakError("ESP_GATT_CONN_CONN_CANCEL"),  # out-of-slots, also transient
        BleakNotFoundError("device not found"),  # counted as transient
        EOFError("dbus socket died"),
    ],
)
async def test_real_connector_transient_errors_make_one_attempt(backend, error):
    # Regression (round-2 finding 1): max_attempts does not cap the
    # connector's separate transient-error retries (up to 9).
    backend.errors = [error]
    timeouts: list[int] = []
    device = BLEDevice(ADDRESS, "FG-test", {"source": "proxy"})
    client = FogMachineBLEClient(
        lambda: device, "FG-test", on_connect_timeout=lambda: timeouts.append(1)
    )
    with pytest.raises((BleakError, FogMachineError)) as info:
        await client._ensure_connected()
    assert len(backend.attempts) == 1
    assert timeouts == []
    if isinstance(error, BleakError):
        assert info.value is error  # the single real attempt's own error


@stub_only
async def test_reappearance_during_connector_cleanup_cannot_connect_unsettled(
    coord, radio, clock, backend
):
    # Round-2 finding 1, end to end: the first attempt fails transiently
    # while the device was in a gap; a new run starts during the connector's
    # cleanup/backoff. No second physical attempt may happen at run age 0.
    backend.clock = clock
    backend.errors = [BleakError("ESP_GATT_CONN_FAIL_ESTABLISH")]
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    gate_calls: list[float] = []
    real_gate = coord._async_connect_gate

    async def counting_gate() -> None:
        gate_calls.append(clock.now)
        await real_gate()

    coord._client._connect_gate = counting_gate

    def new_run_starts() -> None:
        clock.now += ADVERT_GAP_SECONDS + 1
        radio.advertise()

    backend.on_cleanup = new_run_starts
    with pytest.raises(HomeAssistantError, match="ESP_GATT_CONN_FAIL_ESTABLISH"):
        await coord.async_set_power(True)
    assert len(backend.attempts) == 1
    assert len(gate_calls) == 1

    # The next operation goes through the gate and settles on the new run.
    backend.errors = [BleakError("ESP_GATT_CONN_FAIL_ESTABLISH")]
    new_run = radio.last_advert
    clock.on_sleep = radio.advertise_mid_settle
    with pytest.raises(HomeAssistantError):
        await coord.async_set_power(True)
    assert backend.attempts[1] == pytest.approx(new_run + ADVERT_SETTLE_SECONDS)


@stub_only
async def test_reappearance_between_sampler_ticks_clears_cooldown(coord, radio, clock):
    # Regression (round-2 finding 2): with the real 5 s cadence, the ticks at
    # +5..+60 s all see the last advert as fresh (age <= 60 s); the identical
    # advert at +61 s fires no callback; the +65 s tick must still recognise
    # the >60 s gap from HA's own timestamps.
    entry = coord.config_entry
    advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS)
    radio.connect_errors = [_link_timeout()]
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    last = radio.last_advert
    for tick in range(5, 61, 5):
        clock.now = last + tick
        coord._async_sample()
    assert coord._ble_cooldown_until is not None
    assert entry.tasks == []
    clock.now = last + 61
    radio.advertise()  # identical payload: history only, no callback
    clock.now = last + 65
    coord._async_sample()
    assert len(entry.tasks) == 1
    assert coord._ble_cooldown_until is None
