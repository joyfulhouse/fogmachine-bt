# Sources registry (raw, immutable evidence)

Purpose: index of the raw inputs the wiki is distilled from. Never edit files
under `/sources/`; add new evidence and record it here. See [SCHEMA](SCHEMA.md).

| Source | Path | What it provides |
|---|---|---|
| APK (SPW Misting v2.2.8) | `sources/apk/com.spw.mistingapp2.apk` | The app binary. 6.4 MB, single dex, no native libs. Pulled via `apkeep` (apk-pure) 2026-08-24. |
| jadx decompile | `sources/decompiled/jadx/` | 940 Java files; app code under `sources/com/spw/mistingapp` (43 files). Primary RE source. |
| apktool decode | `sources/decompiled/apktool/` | `AndroidManifest.xml`, `apktool.yml`, resources, smali. BLE perms; versionCode 23, minSdk 18, targetSdk 35. |
| BLE scan script | `sources/ha-scan/ble_scan.py` | HA websocket `bluetooth/subscribe_advertisements` scanner (per-proxy RSSI). |
| BLE scan dumps | `sources/ha-scan/ble_devices_dump.json`, `…_60s.json` | Live advertisement captures 2026-08-24 proving proxy visibility. |
| Codex analysis | `sources/codex-analysis/PROTOCOL_CODEX.md` | Independent second-opinion protocol doc (parallel RE cross-check). |
| Live-verify probe | `sources/ha-scan/ble_verify.py` | Human-run safety gate for cmd 2–7: read-only query + opt-in no-op writes with raw-byte capture and read-back diff. Checklist: [live-verify](live-verify.md). |
| Live-verify transcripts | `sources/ha-scan/live-verify/` | Raw `tee` transcripts of each live-verify run (request/response bytes, rc, diffs). ⚠️ empty until the human runs the gate. |
| GitHub issue #3 | <https://github.com/joyfulhouse/fogmachine-bt/issues/3> | Field report (FG11777 + M5Stack Atom Lite proxy): setup-cancelled traceback that drove the non-blocking-setup fix; confirms power + mode on a second FG model. |
| GitHub issue #5 | <https://github.com/joyfulhouse/fogmachine-bt/issues/5> | Field logs (FG11777, HA restart on 0.1.8): ESPHome proxy `status=133` ×3 at startup, then "not currently reachable" for 34+ min. Drove the 0.1.9 reachability fixes. |
| GitHub issue #7 | <https://github.com/joyfulhouse/fogmachine-bt/issues/7> | Field logs (FG11777, 0.1.9, ESPHome proxy): link-layer connect timeout (`rsn 0x8`) on the first advert after power-up, then silent until power-cycled. Also two query-all frames showing Nimble/Advanced share mode char `1`. Drove the connect-settle/timeout-backoff and mode-derivation changes. |
| ESPHome source | <https://github.com/esphome/esphome> tags `2025.10.4` to `2026.12.0`: `esp32_ble_client/ble_client_base.cpp` (direct `ble_client`; proxy up to 2026.7), `bluetooth_connection/` (proxy from 2026.8), `bluetooth_proxy/bluetooth_proxy.cpp`, `ble_device_base/` | Connection parameters per request type (cached / uncached / direct `ble_client`) |

## Key app classes (jadx) — quick map

Under `sources/decompiled/jadx/sources/com/spw/mistingapp/`:

- `MistingBLEServiceExecutor.java` — BLE transport: GATT, connect, chunked
  writes, notify reassembly → [ble-transport](ble-transport.md).
- `cmd/MistingCmdConstants.java` — headers, cmd ids, ranges, inverted booleans.
- `cmd/AbstractMistingDevCmd.java` — `packRequest()`/`unpackResponse()` framing.
- `cmd/MistingDevCmdDataFormat.java` — authoritative payload widths/encodings.
- `cmd/imp/MistingDev*Cmd.java` — one class per command (power, query, freq,
  time, weekday, mode, batch, sync) → [ble-protocol](ble-protocol.md).
- `cmd/imp/MistingDevCmdFactory.java` — command dispatch + `getTestResponse`
  example frames.
- `MistingDevInfo.java` — device state model (power, running time, schedules).
- `FunctionListActivity.java` — unfiltered LE scan + device picker.

## Provenance / notes

- APK from a public mirror (apk-pure) — matches the observed device app name
  ("sp-android" help assets, package `com.spw.mistingapp2`). If exact-version
  fidelity matters later, re-pull with `adb pull` from a device.
- The decompiled output and the APK are large; they are git-ignored (see repo
  `.gitignore`). The wiki + scan dumps + Codex analysis are the durable record.
