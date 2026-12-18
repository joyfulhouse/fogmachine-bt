"""Bounded record of BLE operation attempts, for diagnostics (issue #7).

HA-agnostic. The client opens one :class:`Attempt` per high-level operation
(poll, power, config write, diagnostics dump), moves it through its stages
(``gate`` -> ``connect`` -> ``setup`` -> ``command``) and finishes it with an
outcome. The coordinator exposes the result in the config-entry diagnostics so
a user can download one file right after a failure instead of collecting
time-aligned debug logs by hand.

Nothing here talks to the radio or changes connection behaviour.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

MAX_ATTEMPTS = 20
MAX_ERROR_CHARS = 300

# Outcomes (stable strings; they appear in downloaded diagnostics).
OUTCOME_OK = "ok"
OUTCOME_COOLDOWN = "refused_cooldown"
OUTCOME_NOT_READY = "refused_not_ready"
OUTCOME_CONNECT_TIMEOUT = "connect_timeout"
OUTCOME_CONNECT_ERROR = "connect_error"
OUTCOME_SETUP_ERROR = "setup_error"
OUTCOME_COMMAND_ERROR = "command_error"
OUTCOME_CANCELLED = "cancelled"

STAGE_GATE = "gate"
STAGE_CONNECT = "connect"
STAGE_SETUP = "setup"
STAGE_COMMAND = "command"

_MAC_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
REDACTED_MAC = "**REDACTED**"
# ESPHome's name_add_mac_suffix appends the last three MAC bytes as six
# lowercase hex digits (e.g. "esp32-bluetooth-proxy-a1b2c3"). Proxy names
# also appear inside library error messages, so errors are masked too.
_MAC_SUFFIX_RE = re.compile(r"(?<=-)[0-9a-f]{6}\b")


def scrub(text: str) -> str:
    """Remove MAC addresses and ESPHome MAC name suffixes; cap the length."""
    text = _MAC_SUFFIX_RE.sub("xxxxxx", _MAC_RE.sub(REDACTED_MAC, text))
    if len(text) > MAX_ERROR_CHARS:
        text = text[: MAX_ERROR_CHARS - 3] + "..."
    return text


def scrub_name(name: str) -> str:
    """Scrub a scanner/proxy name: full MACs and an ESPHome MAC suffix."""
    return scrub(name)


def describe_error(err: BaseException) -> str:
    """``Type: message`` plus the cause chain's types, addresses removed."""
    parts = [f"{type(err).__name__}: {err}"]
    seen = {id(err)}
    cur = err.__cause__
    while cur is not None and id(cur) not in seen and len(parts) < 4:
        parts.append(f"caused by {type(cur).__name__}: {cur}")
        seen.add(id(cur))
        cur = cur.__cause__
    return scrub(" | ".join(parts))


def utc_iso(ts: float | None = None) -> str:
    """Wall-clock UTC timestamp (aligns with HA / ESPHome log lines)."""
    return datetime.fromtimestamp(time.time() if ts is None else ts, tz=UTC).isoformat(
        timespec="milliseconds"
    )


@dataclass
class Attempt:
    """One high-level BLE operation and how far it got."""

    operation: str
    started_at: str = field(default_factory=utc_iso)
    stage: str = STAGE_GATE
    outcome: str | None = None
    error: str | None = None
    duration_s: float | None = None
    # Seconds spent inside establish_connection (only when it was called).
    connect_s: float | None = None
    # Advertisement the connection was based on, sampled right before
    # establish_connection: which scanner/proxy heard it, RSSI and age.
    link: dict[str, Any] | None = None
    _t0: float = field(default_factory=time.monotonic, repr=False)
    _connect_t0: float | None = field(default=None, repr=False)

    def begin_connect(self, link: dict[str, Any] | None) -> None:
        self.stage = STAGE_CONNECT
        self.link = link
        self._connect_t0 = time.monotonic()

    def connected(self) -> None:
        if self._connect_t0 is not None:
            self.connect_s = round(time.monotonic() - self._connect_t0, 2)
        self.stage = STAGE_SETUP

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if not k.startswith("_")}


class ConnectionHistory:
    """Ring buffer of recent attempts plus the last success and failure."""

    def __init__(self, maxlen: int = MAX_ATTEMPTS) -> None:
        self.attempts: deque[Attempt] = deque(maxlen=maxlen)
        self.last_success: Attempt | None = None
        self.last_failure: Attempt | None = None
        self.last_connect_timeout: Attempt | None = None
        self.totals: dict[str, int] = {}

    def begin(self, operation: str) -> Attempt:
        attempt = Attempt(operation)
        self.attempts.append(attempt)
        return attempt

    def finish(
        self,
        attempt: Attempt,
        error: BaseException | None = None,
        outcome: str | None = None,
    ) -> None:
        """Close ``attempt``; ``outcome`` defaults to one derived from the stage."""
        attempt.duration_s = round(time.monotonic() - attempt._t0, 2)
        if error is None:
            attempt.outcome = OUTCOME_OK
            self.last_success = attempt
        else:
            if outcome is None:
                outcome = _outcome_for(attempt.stage, error)
            attempt.outcome = outcome
            attempt.error = describe_error(error)
            self.last_failure = attempt
            if outcome == OUTCOME_CONNECT_TIMEOUT:
                self.last_connect_timeout = attempt
        self.totals[attempt.outcome] = self.totals.get(attempt.outcome, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        def one(a: Attempt | None) -> dict[str, Any] | None:
            return a.as_dict() if a is not None else None

        return {
            "totals_by_outcome": dict(self.totals),
            "last_success": one(self.last_success),
            "last_failure": one(self.last_failure),
            "last_connect_timeout": one(self.last_connect_timeout),
            "recent_attempts": [a.as_dict() for a in self.attempts],
        }


def _outcome_for(stage: str, error: BaseException) -> str:
    if isinstance(error, asyncio.CancelledError):
        return OUTCOME_CANCELLED
    return {
        STAGE_GATE: OUTCOME_NOT_READY,
        STAGE_CONNECT: OUTCOME_CONNECT_ERROR,
        STAGE_SETUP: OUTCOME_SETUP_ERROR,
        STAGE_COMMAND: OUTCOME_COMMAND_ERROR,
    }.get(stage, OUTCOME_COMMAND_ERROR)
