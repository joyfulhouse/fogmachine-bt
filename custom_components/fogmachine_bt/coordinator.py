"""Data update coordinator for FogMachine BT."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from datetime import datetime, timedelta
from typing import Any

from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bluetooth_data_tools import monotonic_time_coarse
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    ADVERT_GAP_SECONDS,
    ADVERT_SAMPLE_SECONDS,
    ADVERT_SETTLE_SECONDS,
    CONNECT_TIMEOUT_BACKOFF,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FAILURES_BEFORE_UNAVAILABLE,
    FRESH_ADVERTISEMENT_SECONDS,
    MAX_BACKOFF_INTERVAL,
    MAX_PAUSE_SECONDS,
    MAX_WINDOW_FROM_MINUTES,
    MAX_WORK_SECONDS,
    MIN_PAUSE_SECONDS,
    MIN_WINDOW_TO_MINUTES,
    MIN_WORK_SECONDS,
    SETTLE_MAX_ROUNDS,
)
from .fogmachine.client import (
    FogMachineBLEClient,
    FogMachineCooldownError,
    FogMachineError,
)
from .fogmachine.history import (
    OUTCOME_OK,
    ConnectionHistory,
    describe_error,
    scrub_name,
    utc_iso,
)
from .fogmachine.protocol import (
    MODE_NAME_ADVANCED,
    MODE_NAME_ALWAYS,
    MODE_NAME_NIMBLE,
    MODES,
    FogMachineState,
    FreqEntry,
    TimeEntry,
    is_nimble_schedule,
)

_LOGGER = logging.getLogger(__name__)

type FogMachineConfigEntry = ConfigEntry[FogMachineCoordinator]

# hass.data key for per-address connection histories. Kept outside the entry
# so a reload does not wipe the record of the failure that prompted it.
HISTORY_DATA_KEY = f"{DOMAIN}_history"
ISSUE_CONNECT_TIMEOUT = "connect_timeout"


def connect_timeout_issue_id(address: str) -> str:
    """Repairs issue ID for a device's connect-timeout cooldown."""
    return f"{ISSUE_CONNECT_TIMEOUT}_{address.replace(':', '').lower()}"


# --- validation helpers (single choke point for config writes) --------------- #
def _validated_int(name: str, value: int, lo: int, hi: int) -> int:
    """Require an int in [lo, hi] — reject (never clamp) anything else."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ServiceValidationError(f"{name} must be an integer, got {value!r}")
    if not lo <= value <= hi:
        raise ServiceValidationError(f"{name} must be {lo}..{hi}, got {value}")
    return value


def _validated_bool(name: str, value: bool) -> bool:
    if not isinstance(value, bool):
        raise ServiceValidationError(f"{name} must be a boolean, got {value!r}")
    return value


def _validated_hm(name: str, value: tuple[int, int]) -> tuple[int, int]:
    """Require an (hour, minute) pair with hour 0-23 and minute 0-59."""
    if not isinstance(value, tuple) or len(value) != 2:
        raise ServiceValidationError(
            f"{name} must be an (hour, minute) pair, got {value!r}"
        )
    hour = _validated_int(f"{name} hour", value[0], 0, 23)
    minute = _validated_int(f"{name} minute", value[1], 0, 59)
    return hour, minute


class FogMachineCoordinator(DataUpdateCoordinator[FogMachineState]):
    """Polls a fog machine over BLE (via HA proxies) and issues commands.

    Tuned for a weak, single-proxy link: the client connects-per-poll and
    disconnects immediately (so the device keeps advertising), the interval
    backs off exponentially while the device is unreachable, and the last-known
    state is held through a few consecutive failures so entities don't flap to
    ``unavailable`` on an intermittent link.
    """

    def __init__(
        self, hass: HomeAssistant, entry: FogMachineConfigEntry, address: str
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {address}",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
            config_entry=entry,
        )
        self.address = address
        histories: dict[str, ConnectionHistory] = hass.data.setdefault(
            HISTORY_DATA_KEY, {}
        )
        self.history = histories.setdefault(address, ConnectionHistory())
        # Outcome of the most recent poll as HA saw it (includes parse errors
        # that happen after the BLE operation itself succeeded).
        self._last_poll: dict[str, Any] | None = None
        self._client = FogMachineBLEClient(
            self._get_device,
            entry.title or address,
            connect_gate=self._async_connect_gate,
            on_connect_timeout=self._record_connect_timeout,
            history=self.history,
            link_info=self._link_info,
        )
        self._failures = 0
        # Set when a connect was refused because the device was silent; its
        # reappearance then triggers an immediate (settled) poll.
        self._awaiting_advert = False
        # A config-entry reload must not bypass a timeout, but time spent
        # unloaded isn't evidence of radio silence. Never persist monotonic
        # times across HA restarts.
        self._cooldowns: dict[str, float] = hass.data.setdefault(DOMAIN, {})
        self._run_start: float | None = None
        self._last_advert_at: float | None = None
        if (deadline := self._ble_cooldown_until) is not None:
            now = monotonic_time_coarse()
            if now < deadline:
                self._last_advert_at = now
            else:
                self._cooldowns.pop(self.address)
        # Serialises config writes so a cmd 6/7 partial-delta merge cannot
        # read self.data while another write is in flight (lost update).
        self._config_lock = asyncio.Lock()

    @property
    def _ble_cooldown_until(self) -> float | None:
        """Monotonic BLE deadline, separate from HA's one-shot retry delay."""
        return self._cooldowns.get(self.address)

    def _last_info(self) -> bluetooth.BluetoothServiceInfoBleak | None:
        return bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )

    def _get_device(self) -> BLEDevice | None:
        """Return the device only if a proxy heard it advertise recently.

        HA restores cached advertisements at startup and keeps a device for
        minutes after it goes quiet, so a non-None BLEDevice does not mean the
        machine is advertising *now*. It stops advertising while any central
        holds it, so a stale entry means busy / stuck / out of range. Connecting
        then just burns attempts (ESPHome ``status=133``) against a unit that
        is not listening (issue #5).
        """
        info = self._last_info()
        if info is None or not self._is_fresh(info):
            return None
        return info.device

    @staticmethod
    def _is_fresh(info: bluetooth.BluetoothServiceInfoBleak) -> bool:
        return monotonic_time_coarse() - info.time <= FRESH_ADVERTISEMENT_SECONDS

    # -- advertising-run tracking ----------------------------------------- #
    # HA suppresses integration (and bleak) advertisement callbacks for
    # payloads identical to the previous one, but it updates the history
    # behind async_last_service_info on every advertisement. So runs are
    # tracked by sampling that history every ADVERT_SAMPLE_SECONDS (plus on
    # callbacks and in the connect gate), not by counting callbacks.

    def _observe(self, info: bluetooth.BluetoothServiceInfoBleak | None) -> bool:
        """Return whether the latest advert still belongs to an active run."""
        if info is None:
            self._run_start = None
            return False
        gap = None if self._last_advert_at is None else info.time - self._last_advert_at
        if gap is not None and (gap < 0 or (gap == 0 and self._run_start is None)):
            return False
        self._last_advert_at = info.time
        if monotonic_time_coarse() - info.time > ADVERT_GAP_SECONDS:
            self._run_start = None
            return False
        if self._run_start is None or gap is None or gap > ADVERT_GAP_SECONDS:
            self._run_start = info.time

        if (deadline := self._ble_cooldown_until) is not None:
            if (
                gap is not None
                and gap > FRESH_ADVERTISEMENT_SECONDS
                and info.time > deadline - CONNECT_TIMEOUT_BACKOFF
            ):
                self._async_on_reappeared()
        elif self._awaiting_advert:
            self._async_on_reappeared()
        return True

    @callback
    def _async_on_reappeared(self) -> None:
        """The device advertises again after being silent: recover promptly.

        Ordinary recovery needs an active run. During cooldown, _observe
        additionally requires a timestamp gap longer than the freshness
        window: missing proxy history alone does not prove a power-cycle.
        The recovery poll still settles in the connect gate.
        """
        self._awaiting_advert = False
        self._cooldowns.pop(self.address, None)
        self.update_interval = timedelta(seconds=DEFAULT_SCAN_INTERVAL)
        _LOGGER.debug("%s: advertising again; polling now", self.address)
        self.config_entry.async_create_background_task(
            self.hass,
            self.async_request_refresh(),
            name=f"{DOMAIN} advert refresh {self.address}",
        )

    @callback
    def async_start(self) -> None:
        """Watch the device's advertisements for run tracking and recovery."""
        assert self.config_entry is not None
        self.config_entry.async_on_unload(
            bluetooth.async_register_callback(
                self.hass,
                self._async_on_advert,
                bluetooth.BluetoothCallbackMatcher(
                    address=self.address, connectable=True
                ),
                bluetooth.BluetoothScanningMode.PASSIVE,
            )
        )
        self.config_entry.async_on_unload(
            async_track_time_interval(
                self.hass,
                self._async_sample,
                timedelta(seconds=ADVERT_SAMPLE_SECONDS),
                name=f"{DOMAIN} advert sampler {self.address}",
            )
        )

    @callback
    def _async_on_advert(
        self,
        info: bluetooth.BluetoothServiceInfoBleak,
        _change: bluetooth.BluetoothChange,
    ) -> None:
        """A (non-duplicate) advertisement: update tracking immediately."""
        self._observe(info)

    @callback
    def _async_sample(self, _now: datetime | None = None) -> None:
        """Periodic sample of HA's advert history (sees identical adverts)."""
        self._observe(self._last_info())

    # -- connect gate (runs inside the client's serialized connect) ------- #
    async def _async_connect_gate(self) -> None:
        """Allow a connection only when it is safe to try.

        Called by the client right before ``establish_connection``, while it
        holds its command lock, so an operation queued behind another one is
        gated at the moment it actually connects. Every wait is followed by a
        full re-check. Raises :class:`FogMachineError` to refuse.
        """
        for _ in range(SETTLE_MAX_ROUNDS):
            now = monotonic_time_coarse()
            if (deadline := self._ble_cooldown_until) is not None:
                if now < deadline:
                    raise FogMachineCooldownError(
                        f"{self.address}: not connecting for another "
                        f"{int(deadline - now)}s after a BLE connect "
                        "timeout (power-cycling the machine retries sooner)"
                    )
                self._cooldowns.pop(self.address)
            if not self._observe(self._last_info()):
                self._awaiting_advert = True
                raise FogMachineError(
                    f"{self.address} not currently reachable by any Bluetooth proxy"
                )
            assert self._run_start is not None
            wait = self._run_start + ADVERT_SETTLE_SECONDS - now
            if wait <= 0:
                return
            _LOGGER.debug(
                "%s: advertising for <%ss; waiting %.1fs before connecting",
                self.address,
                ADVERT_SETTLE_SECONDS,
                wait,
            )
            await asyncio.sleep(wait)
        raise FogMachineError(
            f"{self.address}: advertising kept restarting; not connecting"
        )

    @callback
    def _record_connect_timeout(self) -> None:
        """A link-level connect timed out (any operation): start the cooldown."""
        self._cooldowns[self.address] = (
            monotonic_time_coarse() + CONNECT_TIMEOUT_BACKOFF
        )
        if self.update_interval < timedelta(seconds=CONNECT_TIMEOUT_BACKOFF):
            self.update_interval = timedelta(seconds=CONNECT_TIMEOUT_BACKOFF)
        self._async_raise_connect_timeout_issue()

    @callback
    def _async_raise_connect_timeout_issue(self) -> None:
        """Point the user at diagnostics while the timeout cooldown runs.

        Runs inside the client's connect error path, so a Repairs failure
        is logged and never replaces the connect error.
        """
        try:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                connect_timeout_issue_id(self.address),
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_CONNECT_TIMEOUT,
                translation_placeholders={
                    "name": self.config_entry.title or self.address,
                    "minutes": str(CONNECT_TIMEOUT_BACKOFF // 60),
                },
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("%s: could not create Repairs issue", self.address)

    def _on_success(self) -> None:
        self._failures = 0
        self.update_interval = timedelta(seconds=DEFAULT_SCAN_INTERVAL)
        try:
            ir.async_delete_issue(
                self.hass, DOMAIN, connect_timeout_issue_id(self.address)
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("%s: could not clear Repairs issue", self.address)

    def _on_failure(self) -> None:
        self._failures += 1
        backoff = min(DEFAULT_SCAN_INTERVAL * 2**self._failures, MAX_BACKOFF_INTERVAL)
        if (deadline := self._ble_cooldown_until) is not None:
            backoff = max(backoff, deadline - monotonic_time_coarse())
        self.update_interval = timedelta(seconds=backoff)

    async def _async_update_data(self) -> FogMachineState:
        try:
            data = await self._client.async_query()
        except Exception as err:
            self._last_poll = {"at": utc_iso(), "error": describe_error(err)}
            if not isinstance(err, FogMachineError | BleakError):
                raise
            self._on_failure()
            # Ride out brief dropouts on a marginal link: keep the last-known
            # state (entities stay available) until failures pile up.
            if self.data is not None and self._failures < FAILURES_BEFORE_UNAVAILABLE:
                _LOGGER.debug(
                    "%s: poll failed (%s); holding last state, retry in %ss",
                    self.address,
                    err,
                    int(self.update_interval.total_seconds()),
                )
                return self.data
            raise UpdateFailed(str(err)) from err
        self._last_poll = {"at": utc_iso(), "error": None}
        self._on_success()
        return data

    async def async_set_power(self, on: bool) -> None:
        """Turn the fogger on/off and reflect the new state optimistically.

        The device acknowledges the command (return code OK), so we trust it and
        update state immediately. We deliberately do NOT re-query right away: on a
        weak link the reconnect-and-read can return the device's stale pre-change
        state and bounce the switch back. The next scheduled poll reconciles.
        """
        try:
            await self._client.async_set_power(on)
        except (FogMachineError, BleakError) as err:
            raise HomeAssistantError(str(err)) from err
        if self.data is not None:
            self.data.power_on = on
            self.async_update_listeners()

    # -- verified config writes (cmd 2-7) ---------------------------------- #
    # Unlike the power switch above, these are NOT optimistic: the client
    # writes, re-queries on the same connection and raises if the change did
    # not stick; the coordinator then adopts the freshly-read device state.
    # A config write that silently fails must surface as an error, not lie
    # until the next poll.
    #
    # Every setter holds self._config_lock across its whole read-merge ->
    # write+verify -> adopt-read-back sequence, making read-modify-write
    # atomic per device: without it, two concurrent partial updates to the
    # same window/cycle would both merge against stale self.data and silently
    # lose one of the changes (each whole-entry write still verify-passes).

    async def _async_write_config(self, write: Awaitable[FogMachineState]) -> None:
        """Run a verified client write and adopt the read-back state.

        Caller must hold ``self._config_lock``.
        """
        try:
            state = await write
        except (FogMachineError, BleakError) as err:
            raise HomeAssistantError(str(err)) from err
        self.async_set_updated_data(state)

    async def async_set_mode(self, mode: str) -> None:
        """Set the customization mode: 'always' | 'nimble' | 'advanced'.

        The device stores only always (``EE0200.``) vs timer (``EE0201.``);
        Nimble vs Advanced is derived from the schedule (issue #7). So
        'nimble'/'advanced' write the timer mode and are accepted only when the
        last-polled schedule already derives to the requested variant; to
        switch between them, change the weekdays / windows / customizable
        flags instead. The unverified ``EE0202.`` is never sent.
        """
        if not isinstance(mode, str) or mode not in MODES:
            raise ServiceValidationError(
                f"mode must be one of {sorted(MODES)}, got {mode!r}"
            )
        async with self._config_lock:
            if mode != MODE_NAME_ALWAYS:
                if self.data is None:
                    raise HomeAssistantError(
                        f"cannot set mode {mode!r}: the current schedule is "
                        "unknown (device not polled yet)"
                    )
                schedule_mode = (
                    MODE_NAME_NIMBLE
                    if is_nimble_schedule(self.data)
                    else MODE_NAME_ADVANCED
                )
                if mode != schedule_mode:
                    raise ServiceValidationError(
                        f"cannot set mode {mode!r}: Nimble vs Advanced is "
                        "determined by the schedule, which currently makes "
                        f"timer mode {schedule_mode!r}. Nimble = all weekdays "
                        "on, time + frequency customization on, window 0 "
                        "enabled 00:00-23:59 and no other window enabled; "
                        "anything else is Advanced."
                    )
            await self._async_write_config(self._client.async_set_mode(mode))

    async def async_set_weekday(self, day_idx: int, enabled: bool) -> None:
        """Enable/disable one scheduled weekday (0=Monday .. 6=Sunday)."""
        _validated_int("day_idx", day_idx, 0, 6)
        _validated_bool("enabled", enabled)
        async with self._config_lock:
            await self._async_write_config(
                self._client.async_set_weekday(day_idx, enabled)
            )

    async def async_set_window(
        self,
        seq: int,
        from_hm: tuple[int, int] | None = None,
        to_hm: tuple[int, int] | None = None,
        enabled: bool | None = None,
    ) -> None:
        """Set a schedule time window (cmd 6); ``None`` keeps current values.

        The wire frame always carries the whole entry, so a partial delta is
        merged with the last-polled entry before building the frame.
        """
        _validated_int("seq", seq, 0, 99)
        async with self._config_lock:
            current = self.data.time_entries.get(seq) if self.data else None
            if (
                from_hm is None or to_hm is None or enabled is None
            ) and current is None:
                raise HomeAssistantError(
                    f"window {seq}: partial update requested but the current "
                    "entry is unknown (device not polled yet)"
                )
            if from_hm is None:
                from_h, from_m = current.from_h, current.from_m
            else:
                from_h, from_m = _validated_hm("from", from_hm)
            if to_hm is None:
                to_h, to_m = current.to_h, current.to_m
            else:
                to_h, to_m = _validated_hm("to", to_hm)
            if enabled is not None:
                _validated_bool("enabled", enabled)
            else:
                enabled = current.enabled
            if from_h * 60 + from_m > MAX_WINDOW_FROM_MINUTES:
                raise ServiceValidationError(
                    "window start must be no later than 23:58, "
                    f"got {from_h:02d}:{from_m:02d}"
                )
            if to_h * 60 + to_m < MIN_WINDOW_TO_MINUTES:
                raise ServiceValidationError(
                    "window end must be no earlier than 00:01, "
                    f"got {to_h:02d}:{to_m:02d}"
                )
            entry = TimeEntry(
                seq=seq,
                enabled=enabled,
                from_h=from_h,
                from_m=from_m,
                to_h=to_h,
                to_m=to_m,
            )
            await self._async_write_config(self._client.async_set_time_entry(entry))

    async def async_set_cycle(
        self,
        seq: int,
        work_s: int | None = None,
        pause_s: int | None = None,
        enabled: bool | None = None,
    ) -> None:
        """Set a spray work/pause cycle (cmd 7); ``None`` keeps current values.

        The wire frame always carries the whole entry, so a partial delta is
        merged with the last-polled entry before building the frame.
        """
        _validated_int("seq", seq, 0, 99)
        async with self._config_lock:
            current = self.data.freq_entries.get(seq) if self.data else None
            if (
                work_s is None or pause_s is None or enabled is None
            ) and current is None:
                raise HomeAssistantError(
                    f"cycle {seq}: partial update requested but the current "
                    "entry is unknown (device not polled yet)"
                )
            if work_s is not None:
                _validated_int("work_s", work_s, MIN_WORK_SECONDS, MAX_WORK_SECONDS)
            else:
                work_s = current.work_s
            if pause_s is not None:
                _validated_int("pause_s", pause_s, MIN_PAUSE_SECONDS, MAX_PAUSE_SECONDS)
            else:
                pause_s = current.pause_s
            if enabled is not None:
                _validated_bool("enabled", enabled)
            else:
                enabled = current.enabled
            entry = FreqEntry(seq=seq, enabled=enabled, work_s=work_s, pause_s=pause_s)
            await self._async_write_config(self._client.async_set_freq_entry(entry))

    async def async_set_time_customizable(self, enabled: bool) -> None:
        """Enable/disable the schedule-time customization feature (cmd 4)."""
        _validated_bool("enabled", enabled)
        async with self._config_lock:
            await self._async_write_config(
                self._client.async_set_time_customizable(enabled)
            )

    async def async_set_freq_customizable(self, enabled: bool) -> None:
        """Enable/disable the frequency customization feature (cmd 5)."""
        _validated_bool("enabled", enabled)
        async with self._config_lock:
            await self._async_write_config(
                self._client.async_set_freq_customizable(enabled)
            )

    # -- diagnostics (read-only; never connects) ---------------------------- #
    def _link_info(self) -> dict[str, Any] | None:
        """Describe the latest advertisement: which proxy/adapter, RSSI, age."""
        info = self._last_info()
        if info is None:
            return None
        source = getattr(info, "source", None)
        return {
            "scanner": self._scanner_name(source),
            "source": source,
            "rssi": getattr(info, "rssi", None),
            "advert_age_s": round(monotonic_time_coarse() - info.time, 1),
        }

    def _scanner_name(self, source: str | None) -> str | None:
        by_source = getattr(bluetooth, "async_scanner_by_source", None)
        if source is None or by_source is None:
            return None
        name = getattr(by_source(self.hass, source), "name", None)
        # Local adapters are named "hciN (<MAC>)".
        return scrub_name(name) if isinstance(name, str) else None

    def _scanners_hearing_device(self) -> list[dict[str, Any]]:
        """Every connectable scanner/proxy that currently has the device."""
        devices_by_address = getattr(
            bluetooth, "async_scanner_devices_by_address", None
        )
        if devices_by_address is None:
            return []
        result = []
        for dev in devices_by_address(self.hass, self.address, connectable=True):
            scanner = dev.scanner
            name = getattr(scanner, "name", None)
            result.append(
                {
                    "scanner": scrub_name(name) if isinstance(name, str) else None,
                    "source": getattr(scanner, "source", None),
                    "connectable": getattr(scanner, "connectable", None),
                    "type": type(scanner).__name__,
                    "rssi": getattr(dev.advertisement, "rssi", None),
                }
            )
        return result

    def connection_diagnostics(self) -> dict[str, Any]:
        """Connection/retry state for the diagnostics download (issue #7).

        Passive: reads HA's Bluetooth state and the recorded history only.
        Timestamps are UTC so they can be lined up with HA and proxy logs.
        """
        now = monotonic_time_coarse()
        deadline = self._ble_cooldown_until
        cooldown_left = (
            round(deadline - now) if deadline is not None and deadline > now else 0
        )
        try:
            scanners = self._scanners_hearing_device()
        except Exception as err:  # noqa: BLE001 - diagnostics best effort
            scanners = [{"error": describe_error(err)}]
        try:
            link = self._link_info()
        except Exception as err:  # noqa: BLE001
            link = {"error": describe_error(err)}
        return {
            "generated_at": utc_iso(),
            "last_poll": self._last_poll,
            "consecutive_poll_failures": self._failures,
            "failures_before_unavailable": FAILURES_BEFORE_UNAVAILABLE,
            "next_poll_interval_s": self.update_interval.total_seconds()
            if self.update_interval
            else None,
            "timeout_cooldown_remaining_s": cooldown_left,
            "timeout_cooldown_s": CONNECT_TIMEOUT_BACKOFF,
            "waiting_for_advertisement": self._awaiting_advert,
            "advertising": {
                "latest": link,
                "current_run_s": round(now - self._run_start, 1)
                if self._run_start is not None
                else None,
                "settle_required_s": ADVERT_SETTLE_SECONDS,
                "fresh_window_s": FRESH_ADVERTISEMENT_SECONDS,
            },
            "scanners_hearing_device": scanners,
            "history": self.history.as_dict(),
        }

    def live_dump_skip_reason(self) -> str | None:
        """Why diagnostics should not open a BLE connection right now.

        The live dump is an extra connection. After a failure the module may
        be wedged (issue #7), so only dump while polling is healthy and the
        most recent BLE operation of any kind (poll, switch, config write,
        earlier dump) succeeded. The client re-checks this under its command
        lock, so a dump queued behind an operation that then fails is
        skipped too.
        """
        deadline = self._ble_cooldown_until
        if deadline is not None and deadline > monotonic_time_coarse():
            return "connect-timeout cooldown active"
        if self._failures:
            return f"last {self._failures} poll(s) failed"
        if self._last_poll is None:
            return "no poll has completed yet"
        if self._last_poll.get("error"):
            return "last poll failed"
        if self.history.attempts:
            latest = self.history.attempts[-1]
            if latest.outcome is None:
                return f"a BLE operation ({latest.operation}) is in progress"
            if latest.outcome != OUTCOME_OK:
                return (
                    f"the last BLE operation ({latest.operation}) ended with "
                    f"{latest.outcome}"
                )
        return None

    async def async_explore(self) -> dict:
        """Return a full BLE dump of the device (for diagnostics).

        Returns ``{"skipped": reason}`` without connecting when
        :meth:`live_dump_skip_reason` refuses, checked under the client lock.
        """
        return await self._client.async_explore(skip_reason=self.live_dump_skip_reason)

    async def async_shutdown(self) -> None:
        await super().async_shutdown()
        await self._client.disconnect()
