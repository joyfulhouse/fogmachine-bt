"""BLE client for FG-series fog machines (bleak + bleak-retry-connector).

HA-agnostic: give it a callable that returns the current ``BLEDevice`` and it
handles connect/reconnect, notification reassembly and command serialisation.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any, NoReturn

from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from . import history as h
from . import protocol as p

_LOGGER = logging.getLogger(__name__)

DEFAULT_COMMAND_TIMEOUT = 15.0
# One physical link attempt per (gated) operation. bleak-retry-connector
# retries a timed-out connect up to max_attempts times, and separately retries
# "transient" errors (e.g. ESPHome ESP_GATT_CONN_FAIL_ESTABLISH) up to 9 times
# regardless of max_attempts. Each retry would bypass the coordinator's
# settle/cooldown gate, and a failed connect can wedge the FG module (issue
# #7). So max_attempts=1 caps the counted path and _single_attempt_class stops
# the transient path; retries are left to the gated coordinator scheduling.
CONNECT_ATTEMPTS = 1
# Delay before the single read-back retry when a verified config write is not
# yet reflected in the device state (the firmware may commit asynchronously).
VERIFY_RETRY_DELAY = 1.0


class FogMachineError(Exception):
    """Communication error talking to the fog machine."""


class FogMachineCooldownError(FogMachineError):
    """A connection was refused by the connect gate's post-timeout cooldown."""


class FogMachineConnectTimeoutError(FogMachineError):
    """The BLE link could not be established in time.

    Over an ESPHome proxy this is a link-layer connection timeout, after which
    the FG module tends to stop advertising until power-cycled (issue #7), so
    callers should back off harder than for other failures.
    """


class FogMachineProtocolError(FogMachineError):
    """The device answered with a frame that could not be parsed.

    A marginal link can deliver a garbled or truncated frame. It is an
    ordinary failed operation (the coordinator backs off and holds the last
    state), not an unexpected error.
    """


class _RetrySuppressedError(Exception):
    """Raised by the one-shot client on a 2nd connect() within one operation.

    Deliberately not a BleakError / TimeoutError / KeyError / EOFError /
    BrokenPipeError, which are the types establish_connection's retry loop
    catches, so it propagates straight out of the loop carrying the error of
    the single real attempt.
    """

    def __init__(self, first_error: BaseException | None) -> None:
        super().__init__("connection retry suppressed")
        self.first_error = first_error


@functools.cache
def _single_attempt_class(base: type) -> type:
    """Subclass ``base`` so each instance makes at most one connect() call.

    establish_connection creates one client instance per operation and loops
    over ``client.connect()``; the second call never reaches the radio.
    Built lazily from whatever class is bound at connect time, because Home
    Assistant replaces ``BleakClientWithServiceCache`` with its proxy-aware
    wrapper at runtime.
    """

    class _SingleAttemptClient(base):  # type: ignore[valid-type, misc]
        _fm_attempted = False
        _fm_first_error: BaseException | None = None

        async def connect(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            if self._fm_attempted:
                raise _RetrySuppressedError(self._fm_first_error)
            self._fm_attempted = True
            try:
                return await super().connect(*args, **kwargs)
            except BaseException as err:
                self._fm_first_error = err
                raise

    _SingleAttemptClient.__name__ = f"SingleAttempt{base.__name__}"
    return _SingleAttemptClient


def _is_timeout(err: BaseException) -> bool:
    """True if ``err`` or anything in its cause chain is a TimeoutError.

    bleak-retry-connector re-raises a connect timeout as ``BleakNotFoundError``
    chained ``from`` the original ``TimeoutError``.
    """
    seen: set[int] = set()
    cur: BaseException | None = err
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, TimeoutError):
            return True
        seen.add(id(cur))
        cur = cur.__cause__
    return False


class FogMachineBLEClient:
    """Connection-managed client for one FG fog machine."""

    def __init__(
        self,
        device_getter: Callable[[], BLEDevice | None],
        name: str,
        *,
        connect_gate: Callable[[], Awaitable[None]] | None = None,
        on_connect_timeout: Callable[[], None] | None = None,
        history: h.ConnectionHistory | None = None,
        link_info: Callable[[], dict[str, Any] | None] | None = None,
    ) -> None:
        self._device_getter = device_getter
        self._name = name
        # Awaited right before every connection attempt, while the command
        # lock is held; may wait (settle) or raise FogMachineError (refuse).
        self._connect_gate = connect_gate
        # Called whenever a connection attempt times out at the link layer,
        # whichever operation (poll, switch, config write) made it.
        self._on_connect_timeout = on_connect_timeout
        # Diagnostics only: every high-level operation is recorded here, and
        # link_info describes the advertisement a connection is based on
        # (which proxy/adapter heard it, RSSI). Neither affects behaviour.
        self.history = history if history is not None else h.ConnectionHistory()
        self._attempt: h.Attempt | None = None
        self._link_info = link_info
        self._client: BleakClientWithServiceCache | None = None
        self._lock = asyncio.Lock()  # serialise commands (single-central device)
        self._connect_lock = asyncio.Lock()
        self._buffer = bytearray()
        self._response: asyncio.Future[str] | None = None
        self._loop = asyncio.get_running_loop()
        # Determined from the FFE1 characteristic at connect time. HM-10 clones
        # are commonly write-without-response only (write-with-response returns
        # GATT error 3 "write not permitted").
        self._write_response = False

    # -- connection ------------------------------------------------------- #
    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.is_connected

    @contextlib.asynccontextmanager
    async def _operation(self, name: str) -> AsyncIterator[h.Attempt]:
        """Record one high-level operation in :attr:`history`.

        A bare ``TimeoutError`` leaves as :class:`FogMachineError`. ESPHome's
        client raises it (not a ``BleakError``) when the proxy does not answer
        a GATT write or notify subscription in time. Link-level connect
        timeouts never get here as one: ``_raise_connect_error`` has already
        classified them.
        """
        attempt = self.history.begin(name)
        self._attempt = attempt
        try:
            yield attempt
        except BaseException as err:
            self._attempt = None
            outcome = None
            if isinstance(err, FogMachineCooldownError):
                outcome = h.OUTCOME_COOLDOWN
            elif isinstance(err, FogMachineConnectTimeoutError):
                outcome = h.OUTCOME_CONNECT_TIMEOUT
            self.history.finish(attempt, err, outcome)
            if isinstance(err, TimeoutError):
                raise FogMachineError(
                    f"{self._name}: Bluetooth operation timed out: {err}"
                ) from err
            raise
        self._attempt = None
        self.history.finish(attempt)

    def _describe_link(self) -> dict[str, Any] | None:
        if self._link_info is None:
            return None
        try:
            return self._link_info()
        except Exception as err:  # noqa: BLE001 - diagnostics must never break a connect
            return {"error": h.describe_error(err)}

    async def _ensure_connected(self) -> BleakClientWithServiceCache:
        # The operation being recorded (set by _operation while the command
        # lock is held, so it is never another operation's).
        attempt = self._attempt
        client = await self._ensure_connected_inner(attempt)
        if attempt is not None:
            attempt.stage = h.STAGE_COMMAND
        return client

    async def _ensure_connected_inner(
        self, attempt: h.Attempt | None
    ) -> BleakClientWithServiceCache:
        if self.is_connected:
            return self._client  # type: ignore[return-value]
        async with self._connect_lock:
            if self.is_connected:
                return self._client  # type: ignore[return-value]
            if self._connect_gate is not None:
                await self._connect_gate()
            device = self._device_getter()
            if device is None:
                raise FogMachineError(
                    f"{self._name}: no BLE device available (out of range?)"
                )
            _LOGGER.debug("%s: connecting to %s", self._name, device.address)
            if attempt is not None:
                attempt.begin_connect(self._describe_link())
            try:
                client = await establish_connection(
                    _single_attempt_class(BleakClientWithServiceCache),
                    device,
                    self._name,
                    self._on_disconnected,
                    max_attempts=CONNECT_ATTEMPTS,
                    use_services_cache=True,
                )
            except _RetrySuppressedError as suppressed:
                self._raise_connect_error(suppressed.first_error or suppressed)
            except (BleakError, TimeoutError) as err:
                self._raise_connect_error(err)
            if attempt is not None:
                attempt.connected()
            # From here on the device is connected and has stopped advertising
            # (single-central HM-10). Any failure before `return` must drop the
            # link, otherwise the leaked connection keeps the machine invisible
            # to every proxy until the link times out (issue #5).
            try:
                await client.start_notify(p.CHAR_UUID, self._on_notify)
                # Pick write type from the characteristic's advertised properties:
                # prefer write-without-response (HM-10 serial pipe) to avoid GATT
                # error 3 on write-without-response-only clones.
                char = client.services.get_characteristic(p.CHAR_UUID)
                props = list(char.properties) if char else []
                self._write_response = (
                    "write-without-response" not in props and "write" in props
                )
                _LOGGER.debug(
                    "%s: FFE1 properties=%s -> write_response=%s",
                    self._name,
                    props,
                    self._write_response,
                )
                self._client = client
                # Protocol init handshake: the app writes EE0c0. once services are
                # discovered and expects EE1c0. back. Best-effort (some units may
                # not reply); the following query is the real readiness check.
                try:
                    await self._txn(
                        client, p.build_connect(), True, DEFAULT_COMMAND_TIMEOUT
                    )
                except FogMachineError:
                    _LOGGER.debug(
                        "%s: connect handshake had no reply; continuing", self._name
                    )
            except BaseException:
                self._client = None
                with contextlib.suppress(BleakError, TimeoutError):
                    await client.disconnect()
                raise
            _LOGGER.debug("%s: connected + notifications enabled", self._name)
            return client

    def _raise_connect_error(self, err: BaseException) -> NoReturn:
        """Classify the single connect attempt's failure and raise it."""
        if _is_timeout(err):
            if self._on_connect_timeout is not None:
                self._on_connect_timeout()
            raise FogMachineConnectTimeoutError(
                f"{self._name}: timed out establishing the BLE link: {err}"
            ) from err
        if isinstance(err, BleakError):
            raise err
        raise FogMachineError(f"{self._name}: BLE connect failed: {err!r}") from err

    def _on_disconnected(self, _client: BleakClientWithServiceCache) -> None:
        _LOGGER.debug("%s: disconnected", self._name)
        self._client = None
        if self._response and not self._response.done():
            self._response.set_exception(FogMachineError("disconnected mid-command"))

    async def disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.disconnect()
            except (BleakError, TimeoutError) as err:
                # Best effort. This runs after the command's result is known
                # (often in a ``finally``), so raising here would turn an
                # acknowledged power command or a good poll into a failure.
                _LOGGER.debug("%s: error on disconnect: %r", self._name, err)

    # -- notification reassembly ----------------------------------------- #
    def _on_notify(self, _char: BleakGATTCharacteristic, data: bytearray) -> None:
        self._buffer.extend(data)
        # A frame is complete once the end terminator '.' is present.
        if (
            p.END.encode() in self._buffer
            and self._response
            and not self._response.done()
        ):
            frame = self._buffer.decode("latin1")
            self._buffer = bytearray()
            self._response.set_result(frame)

    def _parse(self, parse: Callable[[str], Any], frame: str) -> Any:
        """Parse ``frame``; a :class:`protocol.ProtocolError` becomes a
        :class:`FogMachineProtocolError` so callers handle it like any other
        failed operation."""
        try:
            return parse(frame)
        except p.ProtocolError as err:
            raise FogMachineProtocolError(
                f"{self._name}: malformed response from device: {err}"
            ) from err

    # -- command core ----------------------------------------------------- #
    async def _txn(
        self,
        client: BleakClientWithServiceCache,
        request: bytes,
        expect_response: bool,
        timeout: float,
    ) -> str:
        """One request/response transaction on an already-connected client.

        Caller must serialise (hold ``self._lock`` or ``self._connect_lock``).
        """
        self._buffer = bytearray()
        self._response = self._loop.create_future() if expect_response else None
        _LOGGER.debug("%s: -> %s", self._name, request)
        for i in range(0, len(request), p.WRITE_CHUNK):
            await client.write_gatt_char(
                p.CHAR_UUID,
                request[i : i + p.WRITE_CHUNK],
                response=self._write_response,
            )
        if not expect_response:
            return ""
        try:
            frame = await asyncio.wait_for(self._response, timeout)
        except TimeoutError as err:
            raise FogMachineError(
                f"{self._name}: timed out waiting for response"
            ) from err
        finally:
            self._response = None
        _LOGGER.debug("%s: <- %s", self._name, frame)
        return frame

    async def _send(
        self,
        request: bytes,
        expect_response: bool,
        timeout: float,
        disconnect_after: bool = False,
        operation: str = "command",
        parse: Callable[[str], Any] | None = None,
    ) -> Any:
        """Run one transaction; ``parse`` runs inside the recorded operation,
        so a malformed reply is recorded (and raised) as its failure."""
        async with self._lock, self._operation(operation):
            try:
                client = await self._ensure_connected()
                frame = await self._txn(client, request, expect_response, timeout)
                return frame if parse is None else self._parse(parse, frame)
            finally:
                # On a weak single-proxy link we release the connection slot after
                # every operation so the device resumes advertising and stays
                # discoverable/reconnectable (it stops advertising while a central
                # is connected). See const.py / wiki/ha-proxy-coverage.md.
                if disconnect_after:
                    await self.disconnect()

    # -- high level ops --------------------------------------------------- #
    async def async_query(
        self,
        timeout: float = DEFAULT_COMMAND_TIMEOUT,
        disconnect_after: bool = True,
    ) -> p.FogMachineState:
        """Read all device state (read-only). Disconnects after by default."""
        return await self._send(
            p.build_query_all(),
            True,
            timeout,
            disconnect_after=disconnect_after,
            operation="poll",
            parse=p.parse_query_all,
        )

    async def async_set_power(
        self,
        on: bool,
        timeout: float = DEFAULT_COMMAND_TIMEOUT,
        disconnect_after: bool = True,
    ) -> None:

        def check_ack(frame: str) -> None:
            _cmd, rc, _payload = p.parse_simple_response(frame)
            if rc != p.RC_OK:
                raise FogMachineError(f"{self._name}: power command rejected (rc={rc})")

        await self._send(
            p.build_power(on),
            True,
            timeout,
            disconnect_after=disconnect_after,
            operation="power",
            parse=check_ack,
        )

    async def async_sync_clock(
        self,
        now: datetime,
        timeout: float = DEFAULT_COMMAND_TIMEOUT,
        disconnect_after: bool = True,
    ) -> p.FogMachineState:
        """Push the device clock (production first-query form) and return state."""
        return await self._send(
            p.build_first_query(now),
            True,
            timeout,
            disconnect_after=disconnect_after,
            operation="clock_sync",
            parse=p.parse_query_all,
        )

    # -- verified config writes ------------------------------------------- #
    async def _write_verified(
        self,
        request: bytes,
        describe: str,
        verify: Callable[[p.FogMachineState], bool],
        timeout: float,
    ) -> p.FogMachineState:
        """Write a config frame, then read the state back on the SAME connection.

        Requires the device ack (rc OK), re-queries the full state and checks
        that the affected field actually changed. On mismatch the read is
        retried once after ``VERIFY_RETRY_DELAY``; if the device still reports
        the old value, raises :class:`FogMachineError`. The caller always gets
        the freshly-read device state — never an optimistic guess — so config
        writes that silently fail surface as errors. Disconnects when done
        (weak-link policy, see ``_send``).
        """
        async with self._lock, self._operation(f"config: {describe}"):
            try:
                client = await self._ensure_connected()
                frame = await self._txn(client, request, True, timeout)
                cmd, rc, _payload = self._parse(p.parse_simple_response, frame)
                # The ack must be for the command we sent: a stale/foreign ack
                # with rc OK must not false-pass (even if a later read-back
                # coincidentally matches the intent).
                expected_cmd = chr(request[3])  # EE <phase> <cmdId> <code> ...
                if cmd != expected_cmd:
                    raise FogMachineError(
                        f"{self._name}: {describe} ack was for command {cmd!r}, "
                        f"expected {expected_cmd!r}"
                    )
                if rc != p.RC_OK:
                    raise FogMachineError(
                        f"{self._name}: {describe} rejected by device (rc={rc})"
                    )
                # The firmware may need a beat to commit; retry the read once.
                for attempt in range(2):
                    if attempt:
                        await asyncio.sleep(VERIFY_RETRY_DELAY)
                    state = self._parse(
                        p.parse_query_all,
                        await self._txn(client, p.build_query_all(), True, timeout),
                    )
                    if verify(state):
                        return state
                raise FogMachineError(
                    f"{self._name}: {describe} was acked but is not reflected "
                    "in the device state after read-back"
                )
            finally:
                await self.disconnect()

    async def async_set_mode(
        self, mode: str, timeout: float = DEFAULT_COMMAND_TIMEOUT
    ) -> p.FogMachineState:
        """Set the user-facing mode and verify via read-back.

        Only ``EE0200.`` (always) / ``EE0201.`` (timer) are ever written.
        Nimble vs Advanced is not a device field: it is derived from the
        schedule (:func:`protocol.is_nimble_schedule`), so the read-back must
        show the timer char AND a schedule that derives to ``mode``.
        """
        if mode not in p.MODES:
            raise ValueError(f"mode must be one of {p.MODES}, got {mode!r}")
        mode_char = p.MODE_ALWAYS if mode == p.MODE_NAME_ALWAYS else p.MODE_TIMER
        return await self._write_verified(
            p.build_mode(mode_char),
            f"mode={mode}",
            lambda st: st.mode_char == mode_char and st.mode == mode,
            timeout,
        )

    async def async_set_weekday(
        self, day_index: int, on: bool, timeout: float = DEFAULT_COMMAND_TIMEOUT
    ) -> p.FogMachineState:
        """Set one scheduled weekday (cmd 3) and verify via read-back."""
        return await self._write_verified(
            p.build_weekday(day_index, on),
            f"weekday[{day_index}]={'on' if on else 'off'}",
            lambda st: (
                st.weekdays is not None
                and len(st.weekdays) > day_index
                and st.weekdays[day_index] == on
            ),
            timeout,
        )

    async def async_set_time_entry(
        self, entry: p.TimeEntry, timeout: float = DEFAULT_COMMAND_TIMEOUT
    ) -> p.FogMachineState:
        """Set a whole schedule window entry (cmd 6) and verify via read-back."""
        return await self._write_verified(
            p.build_time_entry(
                entry.seq,
                entry.enabled,
                entry.from_h,
                entry.from_m,
                entry.to_h,
                entry.to_m,
            ),
            f"time window {entry.seq}",
            lambda st: st.time_entries.get(entry.seq) == entry,
            timeout,
        )

    async def async_set_freq_entry(
        self, entry: p.FreqEntry, timeout: float = DEFAULT_COMMAND_TIMEOUT
    ) -> p.FogMachineState:
        """Set a whole work/pause cycle entry (cmd 7) and verify via read-back."""
        return await self._write_verified(
            p.build_freq_entry(entry.seq, entry.enabled, entry.work_s, entry.pause_s),
            f"freq cycle {entry.seq}",
            lambda st: st.freq_entries.get(entry.seq) == entry,
            timeout,
        )

    async def async_set_time_customizable(
        self, on: bool, timeout: float = DEFAULT_COMMAND_TIMEOUT
    ) -> p.FogMachineState:
        """Toggle schedule-time customization (cmd 4) and verify via read-back."""
        return await self._write_verified(
            p.build_time_customizable(on),
            f"time_customizable={on}",
            lambda st: st.time_customizable == on,
            timeout,
        )

    async def async_set_freq_customizable(
        self, on: bool, timeout: float = DEFAULT_COMMAND_TIMEOUT
    ) -> p.FogMachineState:
        """Toggle frequency customization (cmd 5) and verify via read-back."""
        return await self._write_verified(
            p.build_freq_customizable(on),
            f"freq_customizable={on}",
            lambda st: st.freq_customizable == on,
            timeout,
        )

    async def async_explore(
        self,
        timeout: float = DEFAULT_COMMAND_TIMEOUT,
        skip_reason: Callable[[], str | None] | None = None,
    ) -> dict:
        """Dump everything the device exposes over BLE, for diagnostics.

        Enumerates every GATT service + characteristic, reads every readable
        characteristic (hex + ascii), and captures the raw query-all response.
        Useful for discovering data the OEM app never surfaces (e.g. a water /
        low-water status on a characteristic the app does not read).
        """
        async with self._lock:
            # Checked once no other operation can run, so a dump queued
            # behind one that fails does not connect anyway.
            if skip_reason is not None and (reason := skip_reason()) is not None:
                return {"skipped": reason}
            return await self._explore_locked(timeout)

    async def _explore_locked(self, timeout: float) -> dict:
        async with self._operation("diagnostics_dump"):
            client = await self._ensure_connected()
            try:
                services: list[dict] = []
                for svc in client.services:
                    chars: list[dict] = []
                    for ch in svc.characteristics:
                        props = list(ch.properties)
                        entry: dict = {
                            "uuid": str(ch.uuid),
                            "handle": ch.handle,
                            "properties": props,
                        }
                        if "read" in props:
                            try:
                                val = bytes(await client.read_gatt_char(ch))
                                entry["value_hex"] = val.hex()
                                entry["value_ascii"] = val.decode("latin1", "replace")
                            except Exception as err:  # noqa: BLE001
                                entry["read_error"] = f"{type(err).__name__}: {err}"
                        chars.append(entry)
                    services.append(
                        {"service": str(svc.uuid), "characteristics": chars}
                    )
                raw = await self._txn(client, p.build_query_all(), True, timeout)
                return {"services": services, "query_all_raw": raw}
            finally:
                await self.disconnect()
