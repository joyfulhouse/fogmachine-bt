# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.14] - 2026-12-23

### Fixed

- The power switch no longer shows the wrong state when an ESPHome Bluetooth
  proxy is slow to close the connection. If the machine had already
  acknowledged the command and only the disconnect timed out, Home Assistant
  reported an error and the switch kept its old state until the next poll, so
  it could show off while the machine was running. A successful poll
  followed by a slow disconnect was discarded in the same way.
- A proxy that does not answer a Bluetooth write or notification request in
  time now counts as an ordinary failed operation: polls back off and hold the
  last state through brief dropouts, and the power switch reports a normal
  Home Assistant error. Before, entities went unavailable at once and polling
  did not back off.

### Changed

- The minimum Home Assistant version is now stated correctly as 2025.3.0.
  Earlier versions were listed as supported, but the switch and sensors could
  not load on them.

## [0.1.13] - 2026-12-18

### Fixed

- A garbled or truncated reply from the machine now counts as an ordinary
  failed poll: the poll interval backs off and the last state is held through
  brief dropouts, as for other Bluetooth failures. Before, Home Assistant
  logged it as an unexpected error with a traceback, entities went
  unavailable at once and polling did not back off. The power switch now
  reports such a reply as a normal Home Assistant error, and connection
  diagnostics record it, and a power command the machine rejects, as a
  `command_error` instead of a success
  ([#16](https://github.com/joyfulhouse/fogmachine-bt/pull/16)).

## [0.1.12] - 2026-12-18

### Added

- **Connection diagnostics for proxy problems**
  ([#7](https://github.com/joyfulhouse/fogmachine-bt/issues/7)). The
  diagnostics download now has a `connection` section. It lists the last 20
  connection attempts with UTC timestamps, outcome and failing stage, the
  Bluetooth proxy or adapter and RSSI each was based on, the last success
  and failure, the retry interval and timeout pause, and the scanners
  hearing the machine. A `versions` section covers Home Assistant, the
  integration and the Bluetooth libraries. Device and proxy addresses are
  removed ([#14](https://github.com/joyfulhouse/fogmachine-bt/pull/14)).
- A **Repairs** notice appears after a Bluetooth connection timeout, while
  connections are paused, and asks for that download. It clears after the
  next successful poll.

### Changed

- Downloading diagnostics no longer opens a Bluetooth connection after a
  failed poll, switch press or config write, during the timeout pause, while
  another Bluetooth operation is running, or before the first poll. The live
  BLE dump is included only while polling is healthy. Connection behaviour is
  otherwise unchanged. Physical proxy reliability still needs field
  confirmation.

## [0.1.11] - 2026-12-14

### Fixed

- Keep Home Assistant's retry delay separate from the Bluetooth timeout
  cooldown. This fixes a setup error on Home Assistant 2026.12.2 in the
  unreleased reload changes and prevents HA from consuming the Bluetooth
  deadline when scheduling a refresh
  ([#12](https://github.com/joyfulhouse/fogmachine-bt/pull/12)).
- Require ongoing advertising before connecting. A lone advertisement or
  an older packet from another proxy can no longer establish a fresh run
  ([#10](https://github.com/joyfulhouse/fogmachine-bt/pull/10),
  [#11](https://github.com/joyfulhouse/fogmachine-bt/pull/11)).
- Preserve the 15-minute timeout cooldown across missing proxy history
  and integration reloads within the same Home Assistant process. Early
  recovery needs an advertisement after the timeout and a gap of more
  than 60 seconds between observations. Thanks to @kobbybest for the logs
  and examples in [#7](https://github.com/joyfulhouse/fogmachine-bt/issues/7).
  Physical proxy reliability still needs field confirmation.

## [0.1.10] - 2026-12-09

### Fixed

- **Connections timing out through a Bluetooth proxy, after which the machine
  stops advertising until power-cycled**
  ([#7](https://github.com/joyfulhouse/fogmachine-bt/issues/7)):
  - The integration now waits until the machine has been advertising
    continuously for 20 s before connecting. 0.1.9 connected on the very first
    advertisement after the machine reappeared, which is where the reported
    link-layer timeouts happened.
  - After a connection timeout, all connections (polls, switch presses, config
    writes) pause for 15 minutes so a module that may be wedged isn't hammered.
    The pause ends early if the machine reappears after being silent for more
    than 60 s (e.g. it was power-cycled).
  - Each operation now makes exactly one physical connection attempt. Retries
    go through the normal poll backoff, and the settle and pause rules above,
    instead of up to several back-to-back attempts inside the Bluetooth stack.
- **Mode sensor showed the app's Advanced schedule as Nimble.** The device only
  reports always vs. timer; Nimble vs. Advanced is now worked out from the
  schedule (Nimble = every day, all-day window 00:00–23:59, no other windows).
  The integration no longer sends the unconfirmed `EE0202.` command.

## [0.1.9] - 2026-11-01

### Fixed

- **Entities stuck unavailable after a restart**
  ([#5](https://github.com/joyfulhouse/fogmachine-bt/issues/5)):
  - The integration now only connects when a Bluetooth proxy has heard the
    machine advertise in the last 60 s. Previously it also connected using
    advertisement data Home Assistant restores at startup, which produced a
    burst of failed connections (`status=133`) to a device that wasn't
    listening.
  - When the machine starts advertising again after being unreachable, it is
    polled immediately. Previously recovery could wait up to 30 min of backoff.
  - A connection that fails partway through setup (for example while enabling
    notifications, or on cancellation) is now always closed. A leaked
    connection keeps the machine connected and invisible to every proxy.

## [0.1.8] - 2026-10-31

### Fixed

- **Adding a device no longer fails with "Setup of config entry … cancelled"**
  ([#3](https://github.com/joyfulhouse/fogmachine-bt/issues/3)). Setup used to
  wait for the first BLE poll, and Home Assistant runs that setup inside the
  config-dialog HTTP request, cancelling it if the client disconnects (dialog
  closed, mobile app backgrounded, reverse-proxy timeout). A slow first connect
  over a Bluetooth proxy (up to ~2 min) could therefore cancel setup into a
  permanent error state that HA never retries. Setup now returns immediately;
  entities show as unavailable until the first poll (run in the background)
  succeeds, and the normal poll/backoff keeps retrying.

## [0.1.7] - 2026-08-25

### Added

- **Diagnostics** (Download diagnostics from the device page). Includes a full
  live BLE dump: every GATT service/characteristic, the value of every readable
  characteristic (hex + ascii), and the raw query-all response — useful for
  discovering any device data the OEM app never surfaces (e.g. a water /
  low-water status).

## [0.1.6] - 2026-08-25

### Fixed

- **Running-time sensor now displays in hours.** Uses the canonical duration unit
  (seconds) with `suggested_unit_of_measurement=hours` so Home Assistant converts
  and labels it correctly (0.1.5's hours-native approach left a value/unit
  mismatch on the `DURATION` device class, whose base unit is seconds).

## [0.1.5] - 2026-08-25

### Fixed

- **Power switch no longer bounces.** Turning the switch off (or on) could flip
  back ~12 s later: the post-command re-query, over a weak link, sometimes
  returned the device's stale pre-change state. The command is now applied
  **optimistically** (the device acknowledges it with a success code) and the
  racy immediate read-back is removed; the regular poll reconciles state.
- **Running-time sensor reports hours** instead of seconds (the device reports
  cumulative running time as `HH:MM:SS`).

### Added

- Brand assets (`custom_components/fogmachine_bt/brand/{icon,logo}.png` + hDPI
  `@2x` variants, SVG sources under `brand/`) so HACS renders an icon and passes
  brand validation without the `ignore: brands` workaround.

### Changed

- Rewrote `README.md` to the standard JoyfulHouse integration layout (badges,
  features, install, entities, automations, troubleshooting).
- Scrubbed environment-specific network details (proxy names, host/VLAN
  addresses, token paths) from the wiki and helper scripts; the wiki now
  documents the device/protocol and the integration's design generically.

## [0.1.4] - 2026-08-25

### Changed

- **Optimised for weak, single-proxy links** (no closer proxy is deployable).
  Root cause found live: the device allows only one BLE central and **stops
  advertising while connected**, so a persistently-held GATT link hid FG53850
  from every proxy and blocked reconnection once the marginal link dropped.
  - The client now **connects per poll and disconnects immediately**
    (`disconnect_after=True`), so the device keeps advertising and stays
    discoverable/reconnectable between polls.
  - Base poll interval raised to 180 s; the coordinator applies **exponential
    backoff** (up to 30 min) while the device is unreachable, and resets on the
    next success.
  - Entities **hold their last-known state** through up to 4 consecutive poll
    failures instead of flapping to `unavailable` on an intermittent link.

## [0.1.3] - 2026-08-24

### Fixed

- Live-device fix (supersedes 0.1.2, which shipped unformatted): the FG53850's
  `FFE1` characteristic is **write-without-response only**; writing with response returned GATT error 3 ("write not
  permitted") and left the entry in `setup_retry`. The client now selects the
  write type from the characteristic's advertised properties (prefers
  write-without-response). First confirmed live connection via an ESPHome proxy.

## [0.1.1] - 2026-08-24

### Fixed

- **Critical:** the Bluetooth discovery matcher used `local_name: "FG*"`, which
  Home Assistant rejects (local-name matchers may not have a wildcard in the
  first 3 characters). This failed the whole `bluetooth` component setup and
  cascaded to `esphome`/`bluetooth_adapters`. The matcher now keys on the
  `FFE0` service UUID only, and the `FG` name filter moved into the config flow
  (`async_step_bluetooth` aborts non-`FG` devices).

## [0.1.0] - 2026-08-24

### Added

- Initial release: local **Bluetooth** control of FG-series fog / patio-misting
  machines (OEM app `com.spw.mistingapp2`), with no cloud dependency.
- Reverse-engineered the HM-10 (`FFE0`/`FFE1`) plain-ASCII protocol
  (`EE <phase> <cmd> <code> <payload> .`, inverted on/off, connect handshake
  `EE0c0.`, clock-sync first query). Framework-free protocol library with unit
  tests.
- Home Assistant integration: Bluetooth-discovery config flow, power **switch**,
  running-time + mode **sensors**, all over HA's Bluetooth proxies via
  `bleak-retry-connector`.
- Knowledge base under `wiki/` (protocol, transport, HA proxy coverage,
  integration plan) plus an independent Codex protocol cross-check.

### Known limitations

- Not yet validated against a live device; the first Home Assistant connection
  is the live test.
- Scheduling entities (time windows, work/pause frequency cycles, weekdays) are
  supported in the protocol library but not yet surfaced as HA entities.
