"""Connect settle period + connect-timeout backoff (issue #7).

Over an ESPHome proxy, connecting on the very first advertisement after the
machine (re)appeared timed out at the link layer, after which the module
stopped advertising until power-cycled. The coordinator therefore:

- waits until the device has been advertising for ADVERT_SETTLE_SECONDS before
  connecting (polls, power and config writes; HA start included),
- treats a gap longer than the freshness window as a new advertising run,
- backs off at least CONNECT_TIMEOUT_BACKOFF after a link-level connect
  timeout, and only lets a *reappearance* (new run) trigger an early poll.
"""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import timedelta
from types import SimpleNamespace

import pytest
from bleak.exc import BleakError
from bleak_retry_connector import BleakNotFoundError
from homeassistant.components import bluetooth
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.fogmachine_bt import coordinator as coord_mod
from custom_components.fogmachine_bt.const import (
    ADVERT_SETTLE_SECONDS,
    CONNECT_TIMEOUT_BACKOFF,
    DEFAULT_SCAN_INTERVAL,
    FRESH_ADVERTISEMENT_SECONDS,
)
from custom_components.fogmachine_bt.coordinator import FogMachineCoordinator
from custom_components.fogmachine_bt.fogmachine import client as client_mod
from custom_components.fogmachine_bt.fogmachine import protocol as p
from custom_components.fogmachine_bt.fogmachine.client import (
    FogMachineBLEClient,
    FogMachineConnectTimeoutError,
)

ADDRESS = "AA:BB:CC:DD:EE:FF"


def _real_ha_installed() -> bool:
    try:
        return importlib.util.find_spec("homeassistant") is not None
    except ValueError:  # stub module in sys.modules has no __spec__
        return False


stub_only = pytest.mark.skipif(
    _real_ha_installed(), reason="coordinator tests target the conftest HA stubs"
)


class Clock:
    """Controllable monotonic clock shared by the coordinator and fake sleep."""

    def __init__(self) -> None:
        self.now = 10_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


class FakeEntry:
    title = "FG-test"

    def __init__(self) -> None:
        self.tasks: list = []

    def async_on_unload(self, func) -> None:  # noqa: ANN001
        pass

    def async_create_background_task(self, hass, target, name):  # noqa: ANN001
        self.tasks.append(name)
        target.close()  # not awaited in these tests


class FakeClient:
    def __init__(self, clock: Clock, error: Exception | None = None) -> None:
        self.clock = clock
        self.error = error
        self.connect_times: list[float] = []

    async def async_query(self) -> p.FogMachineState:
        self.connect_times.append(self.clock.now)
        if self.error is not None:
            raise self.error
        return p.FogMachineState(power_on=True)

    async def async_set_power(self, on: bool) -> None:
        self.connect_times.append(self.clock.now)


@pytest.fixture
def clock(monkeypatch) -> Clock:  # noqa: ANN001
    c = Clock()
    monkeypatch.setattr(coord_mod, "monotonic_time_coarse", c)
    monkeypatch.setattr(coord_mod.asyncio, "sleep", c.sleep)
    return c


def _advert(clock: Clock, age: float = 0.0) -> SimpleNamespace:
    return SimpleNamespace(device=object(), time=clock.now - age)


def _make(monkeypatch, clock: Clock, client: FakeClient | None = None):  # noqa: ANN001
    latest: dict = {"info": None}
    monkeypatch.setattr(
        bluetooth,
        "async_last_service_info",
        lambda *_a, **_k: latest["info"],
        raising=False,
    )
    entry = FakeEntry()
    coordinator = FogMachineCoordinator(SimpleNamespace(), entry, ADDRESS)
    coordinator._client = client or FakeClient(clock)

    async def request_refresh() -> None:
        pass

    coordinator.async_request_refresh = request_refresh
    return coordinator, entry, latest


def _hear(coordinator, latest, clock: Clock, age: float = 0.0) -> None:  # noqa: ANN001
    """A proxy hears an advert: HA updates last_service_info + fires callback."""
    info = _advert(clock, age)
    latest["info"] = info
    coordinator._async_on_advert(info, bluetooth.BluetoothChange.ADVERTISEMENT)


# --- settle before connecting ---------------------------------------------- #
@stub_only
async def test_first_poll_waits_for_settle_before_connecting(monkeypatch, clock):
    # HA start / first sighting: device just began advertising.
    coordinator, _, latest = _make(monkeypatch, clock)
    latest["info"] = _advert(clock, age=0)
    start = clock.now
    await coordinator._async_update_data()
    assert clock.sleeps == [pytest.approx(ADVERT_SETTLE_SECONDS)]
    assert coordinator._client.connect_times == [start + ADVERT_SETTLE_SECONDS]


@stub_only
async def test_no_wait_once_advertising_long_enough(monkeypatch, clock):
    coordinator, _, latest = _make(monkeypatch, clock)
    _hear(coordinator, latest, clock)  # run starts
    clock.now += ADVERT_SETTLE_SECONDS + 1
    _hear(coordinator, latest, clock)  # still advertising
    await coordinator._async_update_data()
    assert clock.sleeps == []
    assert len(coordinator._client.connect_times) == 1


@stub_only
async def test_reappearance_after_silence_triggers_poll_that_settles(
    monkeypatch, clock
):
    coordinator, entry, latest = _make(monkeypatch, clock)
    with pytest.raises(UpdateFailed):  # device silent -> arms recovery
        await coordinator._async_update_data()
    assert coordinator._awaiting_advert

    _hear(coordinator, latest, clock)  # first advert after power-up
    assert len(entry.tasks) == 1  # recovery poll scheduled...
    clock.now += 0.5
    await coordinator._async_update_data()  # ...but it does not connect yet
    assert clock.sleeps == [pytest.approx(ADVERT_SETTLE_SECONDS - 0.5)]
    assert coordinator._client.connect_times == [
        pytest.approx(latest["info"].time + ADVERT_SETTLE_SECONDS)
    ]


@stub_only
async def test_gap_longer_than_freshness_window_restarts_the_run(monkeypatch, clock):
    # Only callbacks observe the device (no poll saw it stale in between).
    coordinator, _, latest = _make(monkeypatch, clock)
    _hear(coordinator, latest, clock)
    clock.now += 30
    _hear(coordinator, latest, clock)  # settled run...
    clock.now += FRESH_ADVERTISEMENT_SECONDS + 1
    _hear(coordinator, latest, clock)  # ...then a >60 s gap (power cycle)
    await coordinator._async_update_data()
    assert clock.sleeps == [pytest.approx(ADVERT_SETTLE_SECONDS)]


@stub_only
async def test_power_write_also_waits_for_settle(monkeypatch, clock):
    coordinator, _, latest = _make(monkeypatch, clock)
    _hear(coordinator, latest, clock)
    await coordinator.async_set_power(True)
    assert clock.sleeps == [pytest.approx(ADVERT_SETTLE_SECONDS)]


@stub_only
async def test_silent_after_settle_does_not_connect(monkeypatch, clock):
    coordinator, _, latest = _make(monkeypatch, clock)
    _hear(coordinator, latest, clock)

    # Advert goes stale during the settle wait (device went silent).
    async def sleep_and_go_silent(delay: float) -> None:
        clock.now += FRESH_ADVERTISEMENT_SECONDS + 1

    monkeypatch.setattr(coord_mod.asyncio, "sleep", sleep_and_go_silent)
    with pytest.raises(UpdateFailed, match="stopped advertising"):
        await coordinator._async_update_data()
    assert coordinator._client.connect_times == []
    assert coordinator._awaiting_advert


# --- connect-timeout backoff ----------------------------------------------- #
@stub_only
async def test_connect_timeout_backs_off_harder(monkeypatch, clock):
    client = FakeClient(clock, error=FogMachineConnectTimeoutError("link timeout"))
    coordinator, _, latest = _make(monkeypatch, clock, client)
    latest["info"] = _advert(clock, age=ADVERT_SETTLE_SECONDS)  # settled
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert coordinator.update_interval >= timedelta(seconds=CONNECT_TIMEOUT_BACKOFF)
    assert coordinator._connect_timed_out


@stub_only
async def test_other_connect_failures_keep_normal_backoff(monkeypatch, clock):
    client = FakeClient(clock, error=BleakError("status=133"))
    coordinator, _, latest = _make(monkeypatch, clock, client)
    latest["info"] = _advert(clock, age=ADVERT_SETTLE_SECONDS)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()
    assert coordinator.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL * 2)
    assert not coordinator._connect_timed_out


@stub_only
async def test_after_timeout_only_a_reappearance_triggers_a_poll(monkeypatch, clock):
    client = FakeClient(clock, error=FogMachineConnectTimeoutError("link timeout"))
    coordinator, entry, latest = _make(monkeypatch, clock, client)
    _hear(coordinator, latest, clock)
    clock.now += ADVERT_SETTLE_SECONDS
    _hear(coordinator, latest, clock)
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    clock.now += 5
    _hear(coordinator, latest, clock)  # same run continues: stay on backoff
    assert entry.tasks == []

    clock.now += 600  # silent (wedged) ... then power-cycled
    _hear(coordinator, latest, clock)
    assert len(entry.tasks) == 1
    assert not coordinator._connect_timed_out
    assert coordinator.update_interval == timedelta(seconds=DEFAULT_SCAN_INTERVAL)
    _hear(coordinator, latest, clock)  # steady adverts: no re-trigger
    assert len(entry.tasks) == 1


# --- client: classify link-level connect timeouts -------------------------- #
def _raising_establish(exc: BaseException):
    async def establish(*_a, **_k):
        raise exc

    return establish


async def test_client_maps_chained_connect_timeout(monkeypatch):
    # bleak-retry-connector re-raises a timeout as BleakNotFoundError from it.
    try:
        try:
            raise TimeoutError("Timeout waiting for connect response")
        except TimeoutError as inner:
            raise BleakNotFoundError("Failed to connect after 1 attempt(s)") from inner
    except BleakNotFoundError as err:
        chained = err
    monkeypatch.setattr(client_mod, "establish_connection", _raising_establish(chained))
    client = FogMachineBLEClient(lambda: SimpleNamespace(address=ADDRESS), "FG-test")
    with pytest.raises(FogMachineConnectTimeoutError) as info:
        await client._ensure_connected()
    assert info.value.__cause__ is chained


@pytest.mark.parametrize(
    "exc", [BleakError("status=133"), BleakNotFoundError("device not found")]
)
async def test_client_passes_other_connect_errors_through(monkeypatch, exc):
    monkeypatch.setattr(client_mod, "establish_connection", _raising_establish(exc))
    client = FogMachineBLEClient(lambda: SimpleNamespace(address=ADDRESS), "FG-test")
    with pytest.raises(type(exc)) as info:
        await client._ensure_connected()
    assert info.value is exc


async def test_client_does_not_swallow_cancellation(monkeypatch):
    monkeypatch.setattr(
        client_mod, "establish_connection", _raising_establish(asyncio.CancelledError())
    )
    client = FogMachineBLEClient(lambda: SimpleNamespace(address=ADDRESS), "FG-test")
    with pytest.raises(asyncio.CancelledError):
        await client._ensure_connected()
