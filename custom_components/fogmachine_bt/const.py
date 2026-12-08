"""Constants for the FogMachine BT integration."""

from __future__ import annotations

from .fogmachine.protocol import (  # re-export protocol-level GATT constants
    CHAR_UUID,
    ENCODING,
    SERVICE_UUID,
    WRITE_CHUNK,
)

DOMAIN = "fogmachine_bt"

# Advertised name prefix for FG-series fog machines (e.g. "FG53850").
NAME_PREFIX = "FG"

# --- weak-link tuning ---
# These devices are cheap HM-10 modules that may be reachable by only a single,
# distant Bluetooth proxy at marginal RSSI (-80..-90 dBm). Two consequences shape
# the polling strategy (see wiki/ha-proxy-coverage.md):
#   1. The device allows ONE central connection and STOPS ADVERTISING while
#      connected — so a persistently-held GATT link hides it from every proxy and
#      makes reconnection impossible once the marginal link drops. We therefore
#      connect-per-poll and disconnect immediately, maximising advertise time.
#   2. State changes slowly (schedules/duty cycles), so a long base interval is
#      fine and reduces link churn.
DEFAULT_SCAN_INTERVAL = 180  # seconds between query-all polls (base)
MAX_BACKOFF_INTERVAL = 1800  # cap for exponential backoff on repeated failure
# Keep the last-known state (entities stay available) through this many
# consecutive poll failures before surfacing as unavailable — avoids flapping on
# a marginal link that succeeds intermittently.
FAILURES_BEFORE_UNAVAILABLE = 4
# Only connect if a proxy heard the device advertise within this window. The
# device advertises continuously while idle, so anything older means it is
# connected elsewhere / stuck / out of range, or the entry is a cached advert
# HA restored at startup (issue #5).
FRESH_ADVERTISEMENT_SECONDS = 60
# Don't connect until the device has been advertising continuously for this
# long. Connecting on the very first advert after it reappears (power-up,
# recovery, HA start) failed at the link layer over an ESPHome proxy, after
# which the module went silent until power-cycled (issue #7).
ADVERT_SETTLE_SECONDS = 20
# Minimum retry interval after a link-layer connect *timeout* (vs. the normal
# exponential backoff): a timed-out connect may have wedged the module, and
# hammering it does not help (issue #7).
CONNECT_TIMEOUT_BACKOFF = 900

# --- config-write validation limits (choke point: coordinator) ---
# Mirror the OEM app's input limits: spray duty cycle work 3–84600 s / pause
# 5–84600 s (wiki/ble-protocol.md); schedule windows start no later than 23:58
# and end no earlier than 00:01 (sources/codex-analysis/PROTOCOL_CODEX.md,
# CustomizedTime.adjustFromTime()/adjustToTime()). Out-of-range values are
# rejected, never clamped.
MIN_WORK_SECONDS = 3
MAX_WORK_SECONDS = 84600
MIN_PAUSE_SECONDS = 5
MAX_PAUSE_SECONDS = 84600
MAX_WINDOW_FROM_MINUTES = 23 * 60 + 58  # latest window start: 23:58
MIN_WINDOW_TO_MINUTES = 1  # earliest window end: 00:01

__all__ = [
    "DOMAIN",
    "SERVICE_UUID",
    "CHAR_UUID",
    "WRITE_CHUNK",
    "ENCODING",
    "NAME_PREFIX",
    "DEFAULT_SCAN_INTERVAL",
    "MAX_BACKOFF_INTERVAL",
    "FAILURES_BEFORE_UNAVAILABLE",
    "FRESH_ADVERTISEMENT_SECONDS",
    "ADVERT_SETTLE_SECONDS",
    "CONNECT_TIMEOUT_BACKOFF",
    "MIN_WORK_SECONDS",
    "MAX_WORK_SECONDS",
    "MIN_PAUSE_SECONDS",
    "MAX_PAUSE_SECONDS",
    "MAX_WINDOW_FROM_MINUTES",
    "MIN_WINDOW_TO_MINUTES",
]
