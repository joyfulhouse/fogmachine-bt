"""Connection history, diagnostics download and Repairs issue (issue #7).

The integration records every BLE operation (poll, switch, config write,
diagnostics dump) with UTC timestamps, outcome, failing stage and the
advertisement it was based on (proxy/adapter, RSSI), so a user can download
one diagnostics file right after a failure. These tests drive the REAL
coordinator gate and client over a fake GATT link; no radio is involved.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
from types import SimpleNamespace

import pytest
from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakNotFoundError
from homeassistant.components import bluetooth
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.fogmachine_bt import async_remove_entry
from custom_components.fogmachine_bt import coordinator as coord_mod
from custom_components.fogmachine_bt.const import (
    ADVERT_SAMPLE_SECONDS,
    ADVERT_SETTLE_SECONDS,
    CONNECT_TIMEOUT_BACKOFF,
    DOMAIN,
)
from custom_components.fogmachine_bt.coordinator import (
    FogMachineCoordinator,
    connect_timeout_issue_id,
)
from custom_components.fogmachine_bt.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.fogmachine_bt.fogmachine import client as client_mod
from custom_components.fogmachine_bt.fogmachine import history as h
from custom_components.fogmachine_bt.fogmachine.client import FogMachineBLEClient

ADDRESS = "AA:BB:CC:DD:EE:FF"
PROXY_MAC = "11:22:33:44:55:66"
QUERY_REPLY = "EE1000000031,EE10011,EE10020,."
_real_sleep = asyncio.sleep


def _real_ha_installed() -> bool:
    try:
        return importlib.util.find_spec("homeassistant") is not None
    except ValueError:
        return False


pytestmark = pytest.mark.skipif(
    _real_ha_installed(), reason="these tests target the conftest HA stubs"
)


def _link_timeout() -> BleakNotFoundError:
    try:
        try:
            raise TimeoutError(f"Timeout waiting for connect response {ADDRESS}")
        except TimeoutError as inner:
            raise BleakNotFoundError(
                f"FG-test - {ADDRESS}: Failed to connect after 1 attempt(s)"
            ) from inner
    except BleakNotFoundError as err:
        return err


class Clock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay
        await _real_sleep(0)


class FakeGatt:
    def __init__(self, silent: bool = False) -> None:
        self.is_connected = True
        self.silent = silent
        self._notify = None
        char = SimpleNamespace(properties=["write-without-response", "notify"])
        self.services = SimpleNamespace(get_characteristic=lambda _uuid: char)

    async def start_notify(self, _uuid, callback) -> None:  # noqa: ANN001
        self._notify = callback

    async def write_gatt_char(self, _uuid, data, response=False) -> None:  # noqa: ANN001
        request = bytes(data).decode()
        if self.silent and request == "EE000.":
            return  # answers the handshake, never the query
        reply = {"EE0c0.": "EE1c0.", "EE000.": QUERY_REPLY}[request]
        self._notify(None, bytearray(reply.encode()))

    async def disconnect(self) -> None:
        self.is_connected = False


class Radio:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.last_advert: float | None = None
        self.connects = 0
        self.errors: list[BaseException] = []

    def info(self):  # noqa: ANN201
        if self.last_advert is None:
            return None
        return SimpleNamespace(
            device=BLEDevice(ADDRESS, "FG-test", {"source": PROXY_MAC}),
            time=self.last_advert,
            source=PROXY_MAC,
            rssi=-82,
        )

    async def establish(self, *_a, **_k):  # noqa: ANN002, ANN003
        self.connects += 1
        if self.errors:
            raise self.errors.pop(0)
        return FakeGatt()


class FakeEntry:
    title = "FG-test"
    unique_id = ADDRESS

    def __init__(self) -> None:
        self.tasks: list[str] = []

    def async_on_unload(self, func) -> None:  # noqa: ANN001
        pass

    def async_create_background_task(self, hass, target, name):  # noqa: ANN001
        self.tasks.append(name)
        target.close()


async def _executor(func, *args):  # noqa: ANN001, ANN002, ANN202
    return func(*args)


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
    monkeypatch.setattr(
        bluetooth,
        "async_scanner_by_source",
        lambda _hass, source: (
            SimpleNamespace(name="kitchen-proxy") if source == PROXY_MAC else None
        ),
        raising=False,
    )
    monkeypatch.setattr(client_mod, "establish_connection", r.establish)
    ir.issues.clear()
    return r


@pytest.fixture
def hass() -> SimpleNamespace:
    return SimpleNamespace(data={}, async_add_executor_job=_executor)


def _coordinator(hass) -> FogMachineCoordinator:  # noqa: ANN001
    coordinator = FogMachineCoordinator(hass, FakeEntry(), ADDRESS)

    async def request_refresh() -> None:
        pass

    coordinator.async_request_refresh = request_refresh
    return coordinator


def _advertise_for(coord, radio, clock, seconds: float) -> None:  # noqa: ANN001
    end = clock.now + seconds
    while clock.now < end:
        radio.last_advert = clock.now
        coord._async_sample()
        clock.now += ADVERT_SAMPLE_SECONDS
    radio.last_advert = clock.now
    coord._async_sample()


# --- history ---------------------------------------------------------------- #
async def test_successful_poll_records_link_source_and_timing(hass, radio, clock):
    coord = _coordinator(hass)
    _advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS + 1)
    await coord._async_update_data()

    last = coord.history.last_success
    assert last is not None and last.operation == "poll"
    assert last.outcome == h.OUTCOME_OK and last.stage == h.STAGE_COMMAND
    assert last.connect_s is not None
    assert last.link == {
        "scanner": "kitchen-proxy",
        "source": PROXY_MAC,
        "rssi": -82,
        "advert_age_s": 0.0,
    }
    assert last.started_at.endswith("+00:00")
    assert coord.history.last_failure is None
    assert coord._last_poll["error"] is None


async def test_connect_timeout_recorded_with_repair_issue_then_cleared(
    hass, radio, clock
):
    coord = _coordinator(hass)
    _advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS + 1)
    radio.errors.append(_link_timeout())
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()

    timeout = coord.history.last_connect_timeout
    assert timeout is not None and timeout is coord.history.last_failure
    assert timeout.outcome == h.OUTCOME_CONNECT_TIMEOUT
    assert timeout.stage == h.STAGE_CONNECT
    assert "TimeoutError" in timeout.error
    assert ADDRESS not in timeout.error  # addresses are scrubbed
    assert timeout.link["scanner"] == "kitchen-proxy"

    issue = ir.issues[(DOMAIN, connect_timeout_issue_id(ADDRESS))]
    assert issue["translation_key"] == "connect_timeout"
    assert issue["translation_placeholders"] == {
        "name": "FG-test",
        "minutes": str(CONNECT_TIMEOUT_BACKOFF // 60),
    }
    assert issue["is_fixable"] is False

    # During the cooldown a poll is refused without touching the radio.
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    assert radio.connects == 1
    assert coord.history.last_failure.outcome == h.OUTCOME_COOLDOWN
    assert coord.history.totals == {
        h.OUTCOME_CONNECT_TIMEOUT: 1,
        h.OUTCOME_COOLDOWN: 1,
    }

    # Cooldown over and a steady advertising run: the poll succeeds and
    # clears the Repairs issue.
    clock.now += CONNECT_TIMEOUT_BACKOFF
    _advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS + 1)
    await coord._async_update_data()
    assert (DOMAIN, connect_timeout_issue_id(ADDRESS)) not in ir.issues
    assert coord.history.last_success.outcome == h.OUTCOME_OK


async def test_refusal_when_not_advertising_is_recorded(hass, radio, clock):
    coord = _coordinator(hass)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    assert radio.connects == 0
    failure = coord.history.last_failure
    assert failure.outcome == h.OUTCOME_NOT_READY
    assert failure.link is None
    assert "not currently reachable" in failure.error


async def test_response_timeout_is_a_command_error(monkeypatch):
    gatt = FakeGatt(silent=True)

    async def establish(*_a, **_k):  # noqa: ANN002, ANN003
        return gatt

    monkeypatch.setattr(client_mod, "establish_connection", establish)
    client = FogMachineBLEClient(
        lambda: BLEDevice(ADDRESS, "FG-test", {}),
        "FG-test",
        link_info=lambda: {"scanner": "x"},
    )
    with pytest.raises(client_mod.FogMachineError, match="waiting for response"):
        await client.async_query(timeout=0.01)
    failure = client.history.last_failure
    assert failure.outcome == h.OUTCOME_COMMAND_ERROR
    assert failure.operation == "poll"
    assert not gatt.is_connected  # still disconnected afterwards


async def test_link_info_failure_never_breaks_a_connect(monkeypatch):
    async def establish(*_a, **_k):  # noqa: ANN002, ANN003
        return FakeGatt()

    def broken() -> dict:
        raise RuntimeError("scanner lookup broke")

    monkeypatch.setattr(client_mod, "establish_connection", establish)
    client = FogMachineBLEClient(
        lambda: BLEDevice(ADDRESS, "FG-test", {}), "FG-test", link_info=broken
    )
    await client.async_query()
    assert client.history.last_success.link == {
        "error": "RuntimeError: scanner lookup broke"
    }


async def test_cancelled_operation_is_recorded_and_propagates(monkeypatch):
    async def establish(*_a, **_k):  # noqa: ANN002, ANN003
        raise asyncio.CancelledError

    monkeypatch.setattr(client_mod, "establish_connection", establish)
    client = FogMachineBLEClient(lambda: BLEDevice(ADDRESS, "FG-test", {}), "FG")
    with pytest.raises(asyncio.CancelledError):
        await client.async_query()
    assert client.history.last_failure.outcome == h.OUTCOME_CANCELLED


def test_history_is_bounded_and_scrubs_addresses():
    history = h.ConnectionHistory(maxlen=3)
    for i in range(5):
        history.finish(history.begin(f"op{i}"), FogMachineErrorish(i))
    assert [a.operation for a in history.attempts] == ["op2", "op3", "op4"]
    assert history.totals == {h.OUTCOME_NOT_READY: 5}
    assert ADDRESS not in json.dumps(history.as_dict())
    assert h.scrub("x" * 1000).endswith("...")
    assert len(h.scrub("x" * 1000)) == h.MAX_ERROR_CHARS


class FogMachineErrorish(Exception):
    def __init__(self, i: int) -> None:
        super().__init__(f"attempt {i} to {ADDRESS} failed")


async def test_history_survives_entry_reload(hass, radio, clock):
    coord = _coordinator(hass)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    reloaded = _coordinator(hass)
    assert reloaded.history is coord.history
    assert reloaded.history.last_failure is not None


# --- diagnostics download ---------------------------------------------------- #
async def _diagnostics(hass, coord):  # noqa: ANN001, ANN202
    entry = SimpleNamespace(runtime_data=coord)
    return await async_get_config_entry_diagnostics(hass, entry)


async def test_diagnostics_after_failure_skip_live_dump_and_redact(
    hass, radio, clock, monkeypatch
):
    coord = _coordinator(hass)
    _advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS + 1)
    radio.errors.append(_link_timeout())
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()

    monkeypatch.setattr(
        bluetooth,
        "async_scanner_devices_by_address",
        lambda _hass, _address, connectable: [
            SimpleNamespace(
                scanner=SimpleNamespace(
                    name=f"hci0 ({PROXY_MAC})", source=PROXY_MAC, connectable=True
                ),
                advertisement=SimpleNamespace(rssi=-84),
            )
        ],
        raising=False,
    )
    connects_before = radio.connects
    data = await _diagnostics(hass, coord)

    assert radio.connects == connects_before  # diagnostics never connected
    assert "ble_dump" not in data
    assert "cooldown" in data["ble_dump_skipped"]
    conn = data["connection"]
    assert conn["timeout_cooldown_remaining_s"] == CONNECT_TIMEOUT_BACKOFF
    assert conn["consecutive_poll_failures"] == 1
    assert conn["next_poll_interval_s"] >= CONNECT_TIMEOUT_BACKOFF
    assert conn["history"]["last_connect_timeout"]["outcome"] == "connect_timeout"
    assert conn["history"]["last_failure"]["link"]["scanner"] == "kitchen-proxy"
    assert conn["scanners_hearing_device"][0]["rssi"] == -84
    assert conn["scanners_hearing_device"][0]["scanner"] == "hci0 (**REDACTED**)"
    assert conn["scanners_hearing_device"][0]["type"] == "SimpleNamespace"
    assert conn["last_poll"]["error"].startswith("FogMachineConnectTimeoutError")

    versions = data["versions"]
    manifest = json.loads(
        open("custom_components/fogmachine_bt/manifest.json").read()  # noqa: SIM115
    )
    assert versions["integration"] == manifest["version"]
    assert versions["libraries"]["bleak"]
    assert "bleak-retry-connector" in versions["libraries"]

    dumped = json.dumps(data, default=str)
    assert ADDRESS not in dumped
    assert PROXY_MAC not in dumped


async def test_diagnostics_when_healthy_include_live_dump(hass, radio, clock):
    coord = _coordinator(hass)
    _advertise_for(coord, radio, clock, ADVERT_SETTLE_SECONDS + 1)
    await coord._async_update_data()

    dumps: list[int] = []

    async def explore() -> dict:
        dumps.append(1)
        return {"services": [], "query_all_raw": QUERY_REPLY}

    coord.async_explore = explore
    data = await _diagnostics(hass, coord)
    assert dumps == [1]
    assert data["ble_dump"]["query_all_raw"] == QUERY_REPLY
    assert "ble_dump_skipped" not in data
    assert data["connection"]["history"]["last_success"]["operation"] == "poll"


async def test_diagnostics_before_first_poll_skip_live_dump(hass, radio, clock):
    coord = _coordinator(hass)
    data = await _diagnostics(hass, coord)
    assert data["ble_dump_skipped"].startswith("no poll has completed yet")
    assert radio.connects == 0


async def test_remove_entry_deletes_repair_issue(hass):
    ir.issues[(DOMAIN, connect_timeout_issue_id(ADDRESS))] = {}
    await async_remove_entry(hass, FakeEntry())
    assert ir.issues == {}
