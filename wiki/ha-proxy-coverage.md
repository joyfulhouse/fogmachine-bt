# Connectivity: Bluetooth proxies & weak links

Purpose: how FG-series machines behave on a Bluetooth link and how the
integration is designed to stay reliable over a marginal one.
Status: **verified live** — device behaviour confirmed against real hardware.
Scanner: `sources/ha-scan/ble_scan.py` (reports which proxy hears the device and
at what RSSI).

## The machine is reachable over HA's Bluetooth mesh

FG-series machines advertise a **connectable** GATT peripheral with service
`FFE0` ([ble-transport](ble-transport.md)), so any Home Assistant Bluetooth path
— a local adapter or an **ESPHome BLE proxy** — can connect and control them.
Because these are low-power modules with small antennas, RSSI is often weak
(commonly around −80 dBm or worse) when the nearest proxy is not close.

## Critical: the device stops advertising while connected

These are **single-connection** HM-10-class modules: while a BLE central is
connected, the device **stops broadcasting advertisements entirely**. On a
marginal link this has two important consequences:

- A **persistently-held GATT connection hides the device from every proxy.** If
  the weak link then drops, Home Assistant can no longer see an advertisement to
  reconnect, and the entity is stuck `unavailable`.
- Holding the connection also monopolises the one marginal RF path.

This is the opposite of the usual HA-Bluetooth advice ("keep the connection
open"), and it drives the integration's polling design below.

## Integration design for weak links

Implemented in `fogmachine/client.py` + `coordinator.py` (see `const.py` for the
tunables):

- **Connect per poll, disconnect immediately** (`disconnect_after=True`). The
  device spends almost all its time advertising, so it stays discoverable and
  reconnectable between polls.
- **Long base poll interval** (state changes slowly) with **exponential backoff**
  while the device is unreachable, reset on the next success — avoids hammering a
  bad link.
- **Hold last-known state** through a few consecutive failures instead of
  flapping entities to `unavailable` on an intermittent link.
- **Connect only on a fresh advertisement** (`FRESH_ADVERTISEMENT_SECONDS` =
  60 s, `coordinator._get_device`). `async_ble_device_from_address` is not
  enough: HA restores cached advertisements at startup
  (`habluetooth` `BaseHaScanner.restore_discovered_devices`) and keeps a device
  for minutes after it goes quiet. A silent device is connected elsewhere,
  stuck, or out of range, so connecting just burns attempts.
- **Advertisement-driven recovery.** A passive `async_register_callback` on the
  address triggers an immediate poll (and resets the backoff) on the
  silent → advertising transition only. Without it, recovery waited out the
  backoff (up to 30 min). Connect *failures* to an advertising device stay on
  the backoff so a flaky unit is not hammered.
- **Never leak a GATT link.** If anything after `establish_connection` fails
  (notify enable, cancellation, …) the client disconnects before re-raising.
  A leaked link keeps the device connected, and so silent to every proxy.

Field evidence for the last three:
[issue #5](https://github.com/joyfulhouse/fogmachine-bt/issues/5). On an HA
restart the first poll fired on restored advertisement data, the ESPHome proxy
logged `Connection open failed, status=133` ×3 (ESP-IDF `ESP_GATT_ERROR`), and
from then on the FG11777 was not heard by any proxy for at least 34 min.
⚠️ unverified *why* the unit went silent after failed connects. The leading
hypothesis is the HM-10 believing a half-established link is up; the
alternative is RF. Fixed in 0.1.9 (`tests/test_reachability.py`).

- **One connect gate, inside the serialized operation** (`coordinator._async_connect_gate`).
  The client awaits it right before `establish_connection`, while holding its
  command lock, so an operation queued behind another is gated when it
  actually connects. Every wait is followed by a full re-check. The gate
  enforces:
  - **Settle** (`ADVERT_SETTLE_SECONDS` = 20 s): the device must have been
    advertising continuously for 20 s. This covers polls, the switch, config
    writes, HA start and recovery polls. The latest advert must still be
    within the 15 s run gap at the end of the wait. A lone cached advert
    cannot settle just because 20 s elapsed (`tests/test_connect_settle.py`).
  - **Cooldown after a link timeout** (`CONNECT_TIMEOUT_BACKOFF` = 900 s): any
    operation's connect timeout (poll, switch or write; client hook
    `on_connect_timeout`) sets a monotonic retry deadline that every later
    connect observes. It is cleared early only when the device *reappears*
    after being silent for longer than the 60 s freshness window (a
    possible power-cycle). `coordinator._observe` compares HA's advert
    timestamps across sampler ticks. Missing history alone is not evidence
    of a 60 s silence, nor is a short proxy scan pause while connecting.
    An advert from before the timeout cannot clear that timeout. Deadlines
    are per address in HA memory, so a config-entry reload keeps the deadline
    but does not count unloaded time as silence. They do not survive an HA
    process restart (`FogMachineCoordinator`, `tests/test_connect_settle.py`).
- **One physical link attempt per gated operation.** bleak-retry-connector
  4.6.3 retries in two separate ways:
  - timeouts and connect errors, up to `max_attempts` (default 4);
  - "transient" errors (e.g. ESPHome `ESP_GATT_CONN_FAIL_ESTABLISH`, out of
    slots, `BleakNotFoundError`, `EOFError`), up to `MAX_TRANSIENT_ERRORS` = 9
    regardless of `max_attempts`.

  Neither retry passes through the gate. The client passes `max_attempts=1`
  and also wraps the client class (`client._single_attempt_class`, built from
  whatever class is bound, since HA swaps in its proxy wrapper). A second
  `connect()` on the same instance raises an exception the retry loop does not
  catch, carrying the first attempt's error. Retries are left to the gated
  coordinator.
- **Run tracking samples HA's advert history**
  (`ADVERT_SAMPLE_SECONDS` = 5, `ADVERT_GAP_SECONDS` = 15). HA (habluetooth
  7.2.2 `BluetoothManager.scanner_adv_received`) suppresses integration *and*
  bleak callbacks for an advert whose payload is identical to the previous
  one. It does update the history that `async_last_service_info` returns on
  every advert, so the coordinator samples that. Observed advert times more
  than 15 s apart start a new run. Silences shorter than that are not
  detected. Older proxy timestamps cannot rewind the run or reset a newer
  one. After missing history, the next run requires a newer timestamp.

Field evidence for these two: [issue #7](https://github.com/joyfulhouse/fogmachine-bt/issues/7)
(0.1.9). The ESPHome proxy logged `Connecting`, then ~10 s later
`hcif disc complete … rsn 0x8` (link-layer connection timeout), and HA timed out
after 20 s inside `establish_connection`. After that the unit stopped
advertising until it was power-cycled. 0.1.9's advert-triggered recovery
connected on the **first** advert after power-up. In the same report, a direct
ESPHome `ble_client` with an hourly poll and short post-connect delays worked
reliably. ⚠️ unverified: that the settle period alone prevents the timeout.
That needs a field test.

**Which radio parameters a proxy connect uses (issue #7).** ESPHome picks them
from the request type before it opens the link. The proxy code is
`BLEClientBase::connect()` up to 2026.7 and `BluedroidGattClient` in
`bluetooth_connection/` from 2026.8, with the same values:

| Path | Interval | Supervision timeout |
|---|---|---|
| Proxy, "v3 without cache" | 7.5 ms (BLE minimum) until service discovery ends, then as below | 10 s |
| Proxy, "v3 with cache" | 8.75–11.25 ms | 8 s |
| Direct `ble_client` | not set: ESP-IDF defaults (12.5–15 ms per ESPHome's source comment; may differ by chip) | ESP-IDF default |

- A connect is "without cache" only until one succeeds. bleak-esphome keeps
  the service cache in memory per proxy connection, so an HA restart or a
  proxy reconnect empties it, and a failed connect never fills it. Checked by
  running the 0.1.9 and 0.1.14 clients through the Bluetooth library versions
  that HA 2026.12.3 pins, with a simulated proxy and machine: polls after the
  first success were cached on both. An earlier note here said every poll was
  uncached; that was wrong.
- From ESPHome 2026.12.0, an uncached connect uses the cached values after two
  failed-to-establish errors (`0x3e`) in a row at 7.5 ms. The reporter's log
  matches 2026.10.x by its line numbers, which has no such fallback, and its
  `0x8` drop does not appear to count as that error. Do not treat 2026.12.0
  as a fix without a field test.
- No public API sets the interval before connecting; the proxy only changes
  parameters on an open link. Settle time, cooldown and poll rate stay under
  the integration's control.
- ⚠️ unverified, one open hypothesis among several: the module may connect only
  unreliably at 7.5 ms.
  - For: the direct `ble_client`, which does not use that interval, works.
    That setup also differs in poll rate, firmware and possibly hardware.
  - Against: a 0.1.9 connect did succeed (~8.7 s for connect plus discovery),
    and by the cache rules above it was almost certainly uncached.
  - Neutral: the reporter's link dropped ~10.4 s after `Connecting`. Any lost
    uncached link would drop at about its 10 s supervision timeout, whatever
    the cause.
  - Connecting too soon after the machine powers up remains the other main
    candidate, and the settle fix for it is not field-tested. Telling them
    apart needs proxy logs of several uncached and several cached connects,
    identified by `Connecting v3 without cache` / `Connecting v3 with cache`.
    Do not use `medium conn params` for this: from 2026.8 it is logged after
    discovery on an *uncached* connect.

This makes a weak link *behave well*; it cannot make a very weak link *fast or
certain*. Expect polls to succeed intermittently at low RSSI, and time-based
sensors (e.g. running time) to update on a coarser cadence.

- **A malformed frame is a failed operation.** `protocol.parse_*` raise
  `ProtocolError` on a garbled or truncated frame. The client parses inside the
  recorded operation and re-raises it as `FogMachineProtocolError` (a
  `FogMachineError`), so polls back off and hold the last state, and the
  switch and config writes raise `HomeAssistantError`
  (`tests/test_protocol_error_handling.py`).
- **A proxy timeout on an open link is a failed operation too.** bleak-esphome
  (read in 2.13.1 and 4.1.0, `api_error_as_bleak_error`) raises a bare
  `TimeoutError`, not a `BleakError`, when the proxy does not answer a GATT
  write, notify subscription or disconnect in time. `_operation` re-raises it
  as `FogMachineError`. `disconnect()` only logs it, because the command's
  result is already known by then. Neither starts the connect-timeout
  cooldown. ⚠️ unverified on hardware: found by reading the libraries and
  tested with a simulated link (`tests/test_gatt_timeouts.py`).
- **Connection diagnostics** (`fogmachine/history.py`, `diagnostics.py`).
  Every operation (poll, switch, config write, diagnostics dump) is recorded
  in a bounded per-address history in HA memory. Each record holds the UTC
  start time, outcome, failing stage (gate / connect / setup / command),
  duration, the time spent in `establish_connection` and the advertisement
  it was based on: scanner name, RSSI and age. The history survives an entry
  reload but not an HA restart. The diagnostics download exposes it together
  with retry/backoff, cooldown, run-tracking state, the scanners currently
  hearing the device and library versions. All of this is passive. The live
  GATT dump runs only while polling is healthy and the latest BLE operation
  of any kind succeeded, re-checked under the client's command lock. Scanner
  names are scrubbed of MACs and of ESPHome's default six-hex MAC suffix.
  A link timeout also raises a
  non-persistent Repairs issue that points to the download and clears on the
  next successful poll (`tests/test_connection_diagnostics.py`).
  ESPHome proxy firmware versions are not included: ESPHome registers proxies
  in the device registry by network MAC, not by the Bluetooth source address,
  so there is no public mapping.

## Improving reliability

1. **Put a Bluetooth proxy near the machine.** A proxy with line-of-sight and
   good RSSI (roughly −70 dBm or better) makes GATT connections solid. This is
   the single most effective improvement, and worth doing before adding more
   units. Where a closer proxy is not physically possible (e.g. an outdoor
   machine with nowhere to mount one), the weak-link design above is what keeps
   it usable.
2. **Check coverage with the scanner.** Run `sources/ha-scan/ble_scan.py`
   (`FILTER=FG`, `SCAN_SECONDS=60`) to see which proxy hears each machine and at
   what RSSI. **Stop/disable the integration first** — otherwise its held
   connection suppresses the advertisement you're trying to observe.
3. **With multiple units,** confirm each is heard by *some* proxy; Home Assistant
   automatically picks the best scanner per device.

## Live GATT validation

A laptop generally **cannot** reach an ESPHome proxy's native API (port 6053) —
it's typically firewalled to the Home Assistant host only. So proxied-GATT
validation should run **where Home Assistant runs** (which is exactly where the
integration itself runs). `sources/ha-scan/ble_probe.py` performs a read-only
connect + query-all and logs the raw response; point it at a reachable proxy via
the `ESPHOME_HOST` / `ESPHOME_NOISE_PSK` / `TARGET_MAC` env vars.

## Reproduce the advertisement scan

```bash
export HA_TOKEN=<a Home Assistant long-lived access token>
export HA_WS_URL=ws://<your-ha-host>:8123/api/websocket   # optional
export FILTER=FG SCAN_SECONDS=60
uv run sources/ha-scan/ble_scan.py
```

The script subscribes to `bluetooth/subscribe_advertisements` and prints every
proxy that hears the filter target, with per-proxy RSSI (strongest first).
