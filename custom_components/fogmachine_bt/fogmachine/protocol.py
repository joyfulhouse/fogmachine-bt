"""Wire protocol for FG-series BLE fog / misting machines.

Reverse-engineered from the OEM app ``com.spw.mistingapp2`` (SPW Misting).
See ``wiki/ble-protocol.md`` for the annotated spec and source citations.

Frame (both directions), plain ASCII, **no checksum**::

    EE <phase> <cmdId> <code> <payload...> <term>

* header  ``EE``
* phase   ``0`` = request (app->device), ``1`` = response (device->app)
* cmdId   1 char (see CMD_*)
* code    request: always ``0``; response: ``0`` = OK / ``1`` = fail
* payload command-specific
* term    ``.`` end-of-frame; within a query-all reply, sub-blocks are
          separated by ``,`` and the whole reply ends with ``.``

**Booleans are inverted: ``0`` = ON/enabled, ``1`` = OFF/disabled.**
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

# --- GATT (HM-10 serial UART); MistingBLEServiceExecutor UUID_SERVICE/UUID_NOTIFY ---
SERVICE_UUID = "0000ffe0-0000-1000-8000-00805f9b34fb"
CHAR_UUID = "0000ffe1-0000-1000-8000-00805f9b34fb"  # write AND notify
WRITE_CHUNK = 20  # bleWriteBufSize
ENCODING = "ascii"  # device uses GB2312, but all protocol bytes are ASCII

# --- frame literals (MistingCmdConstants) ---
HEADER = "EE"
END = "."
PART = ","
PHASE_REQUEST = "0"
PHASE_RESPONSE = "1"
REQUEST_CODE = "0"  # fixed 4th char in a request (return-code slot echoed as 0)
RC_OK = "0"
RC_FAIL = "1"

# --- command ids ---
CMD_QUERY = "0"  # query-all / running time
CMD_POWER = "1"
CMD_MODE = "2"  # customization mode
CMD_WEEKDAY = "3"
CMD_TIME_CUSTOMIZABLE = "4"
CMD_FREQ_CUSTOMIZABLE = "5"
CMD_TIME_CUSTOMIZE = "6"
CMD_FREQ_CUSTOMIZE = "7"
CMD_BATCH = "8"
CMD_CONNECT = "c"
CMD_DATETIME = "+"

# --- inverted boolean chars ---
ON = "0"
OFF = "1"

# customization mode: the device stores only always-spray vs timer (issue #7).
# The decompiled app names '1' "nimble" and '2' "advanced", but a live FG11777
# reports '1' for BOTH the app's Nimble and Advanced screens; the two differ
# only in the schedule (see is_nimble_schedule). '2' has never been observed
# on a device, so it is parsed for compatibility but never written.
MODE_ALWAYS = "0"
MODE_TIMER = "1"
MODE_LEGACY_ADVANCED = "2"  # app constant; never seen on hardware, never sent
WRITABLE_MODE_CHARS = (MODE_ALWAYS, MODE_TIMER)
# Derived, user-facing mode names.
MODE_NAME_ALWAYS = "always"
MODE_NAME_NIMBLE = "nimble"
MODE_NAME_ADVANCED = "advanced"
MODES = (MODE_NAME_ALWAYS, MODE_NAME_NIMBLE, MODE_NAME_ADVANCED)
# The decompiled app's per-char names. Kept only for callers that map a
# derived name back to a char (sources/ha-scan/ble_verify.py): "advanced"
# maps to '2', which build_mode rejects, so such a caller fails safely
# instead of sending EE0202. New code should use FogMachineState.mode_char.
MODE_NAMES = {
    MODE_ALWAYS: MODE_NAME_ALWAYS,
    MODE_TIMER: MODE_NAME_NIMBLE,
    MODE_LEGACY_ADVANCED: MODE_NAME_ADVANCED,
}
# Nimble's single all-day window (slot 00, 00:00-23:59).
NIMBLE_WINDOW = (0, 0, 23, 59)


class ProtocolError(Exception):
    """Raised when a frame cannot be parsed."""


# --------------------------------------------------------------------------- #
#  State model
# --------------------------------------------------------------------------- #
@dataclass
class FreqEntry:
    """A spray work/pause duty cycle ("frequency") entry (cmd 7)."""

    seq: int
    enabled: bool
    work_s: int
    pause_s: int


@dataclass
class TimeEntry:
    """A schedule time-window entry (cmd 6)."""

    seq: int
    enabled: bool
    from_h: int
    from_m: int
    to_h: int
    to_m: int


@dataclass
class FogMachineState:
    """Decoded device state from a query-all response."""

    power_on: bool | None = None
    running_seconds: int | None = None
    running_hms: tuple[int, int, int] | None = None
    mode: str | None = None  # derived: always / nimble / advanced
    mode_char: str | None = None  # raw sub-2 char as reported by the device
    weekdays: list[bool] | None = None  # Monday..Sunday
    time_customizable: bool | None = None
    freq_customizable: bool | None = None
    device_datetime: str | None = None
    freq_entries: dict[int, FreqEntry] = field(default_factory=dict)
    time_entries: dict[int, TimeEntry] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
#  Request builders
# --------------------------------------------------------------------------- #
def _require_bool(name: str, value: bool) -> None:
    """Wire safety: inverted-boolean fields accept only real bools."""
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool, got {value!r}")


def _require_int(name: str, value: int, lo: int, hi: int) -> None:
    """Wire safety: numeric fields must be ints that fit their fixed width.

    Rejects bools (subclass of int), negatives (a ``-`` would corrupt the
    fixed-width ASCII field) and overflow. Semantic app-level limits (hours
    0-23, work 3-84600 s, ...) are the caller's job, not the wire format's.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, got {value!r}")
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be {lo}..{hi}, got {value}")


def build_request(cmd_id: str, payload: str = "") -> bytes:
    """Build a request frame: ``EE`` + ``0`` + cmd_id + ``0`` + payload + ``.``."""
    return f"{HEADER}{PHASE_REQUEST}{cmd_id}{REQUEST_CODE}{payload}{END}".encode(
        "ascii"
    )


def build_power(on: bool) -> bytes:
    """Power ON (``EE0100.``) or OFF (``EE0101.``). Note inversion."""
    return build_request(CMD_POWER, ON if on else OFF)


def build_connect() -> bytes:
    """Protocol init handshake sent right after GATT connect+discovery.

    The app's ``c`` command writes ``EE0c0.`` once services are discovered and
    expects ``EE1c<rc>.`` back (MistingBLEServiceExecutor.run/inRun via the
    pending connect command). Send this before any query/control command.
    """
    return build_request(CMD_CONNECT, "")


def build_query_all() -> bytes:
    """Query all device state (``EE000.``). Read-only; does not actuate."""
    return build_request(CMD_QUERY, "")


def build_first_query(now: datetime) -> bytes:
    """First query after connect, carrying a clock sync (production path).

    Mirrors ``MistingDevQueryCmd.getCommandString()`` on first use:
    ``EE000+yyyyMMddHHmmssW.`` (W = weekday, Mon=0..Sun=6). Returns the full
    query-all state *and* sets the device clock.
    """
    payload = "+" + now.strftime("%Y%m%d%H%M%S") + str(now.weekday())
    return build_request(CMD_QUERY, payload)


def build_datetime_sync(now: datetime) -> bytes:
    """Direct datetime command ``EE0+0yyyyMMddHHmmssW.`` (cmd ``+``).

    NB: the OEM app does not send this standalone form in production — it embeds
    the clock in the first query (:func:`build_first_query`). Provided for
    completeness; prefer ``build_first_query`` to match the device's expectations.
    """
    payload = now.strftime("%Y%m%d%H%M%S") + str(now.weekday())
    return build_request(CMD_DATETIME, payload)


def build_weekday(day_index: int, on: bool) -> bytes:
    """Enable/disable a single scheduled weekday (cmd 3). day_index 0=Mon..6=Sun."""
    _require_int("day_index", day_index, 0, 6)
    _require_bool("on", on)
    return build_request(CMD_WEEKDAY, f"{day_index}{ON if on else OFF}")


def build_mode(mode_char: str) -> bytes:
    """Set customization mode (cmd 2): '0' always-spray / '1' timer.

    ``'2'`` is deliberately rejected: the device has only been seen to store
    0/1 and ``EE0202.`` has never been verified on hardware (issue #7).
    """
    if mode_char not in WRITABLE_MODE_CHARS:
        raise ValueError("mode_char must be '0' (always) or '1' (timer)")
    return build_request(CMD_MODE, mode_char)


def build_freq_entry(seq: int, enabled: bool, work_s: int, pause_s: int) -> bytes:
    """Set a freq (work/pause) entry (cmd 7). 13-char payload.

    Bounds here are wire-width only; app-level limits (work 3-84600 s,
    pause 5-84600 s) are enforced by the caller.
    """
    _require_int("seq", seq, 0, 99)
    _require_bool("enabled", enabled)
    _require_int("work_s", work_s, 0, 99999)
    _require_int("pause_s", pause_s, 0, 99999)
    payload = f"{seq:02d}{ON if enabled else OFF}{work_s:05d}{pause_s:05d}"
    return build_request(CMD_FREQ_CUSTOMIZE, payload)


def build_time_entry(
    seq: int, enabled: bool, from_h: int, from_m: int, to_h: int, to_m: int
) -> bytes:
    """Set a schedule time window (cmd 6). 11-char payload.

    Bounds here are wire-width only; app-level limits (hours 0-23,
    minutes 0-59, window edges) are enforced by the caller.
    """
    _require_int("seq", seq, 0, 99)
    _require_bool("enabled", enabled)
    for name, value in (
        ("from_h", from_h),
        ("from_m", from_m),
        ("to_h", to_h),
        ("to_m", to_m),
    ):
        _require_int(name, value, 0, 99)
    payload = (
        f"{seq:02d}{ON if enabled else OFF}{from_h:02d}{from_m:02d}{to_h:02d}{to_m:02d}"
    )
    return build_request(CMD_TIME_CUSTOMIZE, payload)


def build_time_customizable(on: bool) -> bytes:
    """Enable/disable schedule-time customization (cmd 4). Inverted bool payload."""
    _require_bool("on", on)
    return build_request(CMD_TIME_CUSTOMIZABLE, ON if on else OFF)


def build_freq_customizable(on: bool) -> bytes:
    """Enable/disable frequency customization (cmd 5). Inverted bool payload."""
    _require_bool("on", on)
    return build_request(CMD_FREQ_CUSTOMIZABLE, ON if on else OFF)


# --------------------------------------------------------------------------- #
#  Response parsers
# --------------------------------------------------------------------------- #
def _to_text(frame: bytes | str) -> str:
    if isinstance(frame, (bytes, bytearray)):
        return bytes(frame).decode("latin1")
    return frame


def parse_simple_response(frame: bytes | str) -> tuple[str, str, str]:
    """Parse a non-query response frame.

    Returns ``(cmd_id, return_code, payload)``. Mirrors
    ``AbstractMistingDevCmd.unpackResponse``.
    """
    s = _to_text(frame)
    if len(s) < 6:
        raise ProtocolError(f"response too short: {s!r}")
    if s[0:2] != HEADER:
        raise ProtocolError(f"bad header: {s!r}")
    if s[2:3] != PHASE_RESPONSE:
        raise ProtocolError(f"not a response phase: {s!r}")
    cmd_id = s[3:4]
    return_code = s[4:5]
    end = s.find(END, 5)
    if end < 5:
        raise ProtocolError(f"missing terminator: {s!r}")
    return cmd_id, return_code, s[5:end]


def parse_query_all(frame: bytes | str) -> FogMachineState:
    """Parse a query-all response into a :class:`FogMachineState`.

    The reply is a concatenation of ``EE 1 0 <rc> <subId> <data> ,`` blocks
    ending with ``.`` (``MistingDevQueryCmd.unpackResponse``).
    """
    s = _to_text(frame)
    if len(s) < 6:
        raise ProtocolError(f"query response too short: {s!r}")
    st = FogMachineState()
    i = 0
    n = len(s)
    while i < n - 1:
        if s[i : i + 2] != HEADER:
            raise ProtocolError(f"block header error at {i}: {s!r}")
        if s[i + 2 : i + 3] != PHASE_RESPONSE:
            raise ProtocolError(f"block phase error at {i}: {s!r}")
        if s[i + 3 : i + 4] != CMD_QUERY:
            raise ProtocolError(f"block id error at {i}: {s!r}")
        rc = s[i + 4 : i + 5]
        if rc != RC_OK:
            break  # device reported failure; stop (matches app)
        tail = s.find(PART, i + 5)
        if tail < i + 5:
            raise ProtocolError(f"block tail error at {i}: {s!r}")
        sub_id = s[i + 5 : i + 6]
        data = s[i + 6 : tail]
        _apply_sub(st, sub_id, data)
        i = tail + 1
    st.mode = derive_mode(st)
    return st


def is_nimble_schedule(st: FogMachineState) -> bool:
    """True if the schedule matches what the OEM app shows as "Nimble".

    Field evidence (issue #7, FG11777): with the device in timer mode, the app
    shows Nimble exactly when all seven weekdays are on, both the time- and
    frequency-customizable flags are on, window 00 is enabled 00:00-23:59 and
    no other window is enabled. Changing any of these makes it "Advanced".
    Missing data never counts as Nimble.
    """
    window0 = st.time_entries.get(0)
    return (
        st.weekdays is not None
        and len(st.weekdays) == 7
        and all(st.weekdays)
        and st.time_customizable is True
        and st.freq_customizable is True
        and window0 is not None
        and window0.enabled
        and (window0.from_h, window0.from_m, window0.to_h, window0.to_m)
        == NIMBLE_WINDOW
        and not any(e.enabled for seq, e in st.time_entries.items() if seq != 0)
    )


def derive_mode(st: FogMachineState) -> str | None:
    """User-facing mode from the raw mode char plus the schedule."""
    if st.mode_char == MODE_ALWAYS:
        return MODE_NAME_ALWAYS
    if st.mode_char == MODE_TIMER:
        return MODE_NAME_NIMBLE if is_nimble_schedule(st) else MODE_NAME_ADVANCED
    if st.mode_char == MODE_LEGACY_ADVANCED:
        return MODE_NAME_ADVANCED
    return st.mode_char  # unknown char (or None): surface as-is


def _apply_sub(st: FogMachineState, sub_id: str, data: str) -> None:
    """Decode one query-all sub-block into ``st`` (best-effort per field)."""
    try:
        if sub_id == CMD_DATETIME:
            st.device_datetime = data
        elif sub_id == CMD_QUERY:  # "0" running time HHMMSS
            hh, mm, ss = int(data[0:2]), int(data[2:4]), int(data[4:6])
            st.running_hms = (hh, mm, ss)
            st.running_seconds = hh * 3600 + mm * 60 + ss
        elif sub_id == CMD_POWER:  # "1"
            st.power_on = data[0:1] == ON
        elif sub_id == CMD_MODE:  # "2"
            st.mode_char = data[0:1]  # mode is derived after all blocks
        elif sub_id == CMD_WEEKDAY:  # "3" 7 chars Mon..Sun
            st.weekdays = [c == ON for c in data[:7]]
        elif sub_id == CMD_TIME_CUSTOMIZABLE:  # "4"
            st.time_customizable = data[0:1] == ON
        elif sub_id == CMD_FREQ_CUSTOMIZABLE:  # "5"
            st.freq_customizable = data[0:1] == ON
        elif sub_id == CMD_TIME_CUSTOMIZE:  # "6" 11 chars
            st.time_entries[int(data[0:2])] = TimeEntry(
                seq=int(data[0:2]),
                enabled=data[2:3] == ON,
                from_h=int(data[3:5]),
                from_m=int(data[5:7]),
                to_h=int(data[7:9]),
                to_m=int(data[9:11]),
            )
        elif sub_id == CMD_FREQ_CUSTOMIZE:  # "7" 13 chars
            st.freq_entries[int(data[0:2])] = FreqEntry(
                seq=int(data[0:2]),
                enabled=data[2:3] == ON,
                work_s=int(data[3:8]),
                pause_s=int(data[8:13]),
            )
        # unknown sub_ids are ignored (forward-compatible)
    except (ValueError, IndexError) as err:
        raise ProtocolError(f"bad sub-block {sub_id!r} data {data!r}: {err}") from err
