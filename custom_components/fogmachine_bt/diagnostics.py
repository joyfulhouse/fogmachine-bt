"""Diagnostics for FogMachine BT.

Download from Settings → Devices & Services → FogMachine BT → the three-dot
menu → Download diagnostics.

The ``connection`` section is passive (no radio traffic): recent connection
attempts with UTC timestamps and outcomes, the proxy/adapter and RSSI each was
based on, the last success and failure, retry/backoff and timeout-cooldown
state, and which scanners currently hear the device. ``versions`` lists Home
Assistant, the integration and the Bluetooth libraries. Together they replace
hand-collected, time-aligned debug logs for connection problems (issue #7).

When polling is healthy the file also includes a live BLE dump (every GATT
service/characteristic, readable values and the raw query-all response) for
discovering data the OEM app never surfaces. That dump needs a connection, so
it is skipped before the first poll, during the timeout cooldown, and whenever
the latest poll or the latest BLE operation of any kind failed: an extra
connect to a module that may be stuck could make things worse.
"""

from __future__ import annotations

import importlib.metadata
import platform
from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import DOMAIN
from .coordinator import FogMachineConfigEntry
from .fogmachine.history import describe_error

# "source" is a proxy/adapter Bluetooth address; scanner names identify the
# proxy without it.
TO_REDACT = {"address", "source"}

LIBRARIES = (
    "bleak",
    "bleak-retry-connector",
    "habluetooth",
    "bleak-esphome",
    "aioesphomeapi",
    "bluetooth-adapters",
    "bluetooth-data-tools",
)


def _library_versions() -> dict[str, str | None]:
    """Installed library versions (reads package metadata: run in executor)."""
    versions: dict[str, str | None] = {}
    for name in LIBRARIES:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    return versions


async def _async_versions(hass: HomeAssistant) -> dict[str, Any]:
    try:
        integration_version = str((await async_get_integration(hass, DOMAIN)).version)
    except Exception as err:  # noqa: BLE001 - diagnostics best effort
        integration_version = describe_error(err)
    return {
        "integration": integration_version,
        "home_assistant": HA_VERSION,
        "python": platform.python_version(),
        "libraries": await hass.async_add_executor_job(_library_versions),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: FogMachineConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    # Snapshot the connection state before anything else can add to it.
    connection = coordinator.connection_diagnostics()
    data: dict[str, Any] = {
        "versions": await _async_versions(hass),
        "address": coordinator.address,
        "update_interval_s": coordinator.update_interval.total_seconds()
        if coordinator.update_interval
        else None,
        "last_update_success": coordinator.last_update_success,
        "state": asdict(coordinator.data) if coordinator.data is not None else None,
        "connection": connection,
    }
    reason = coordinator.live_dump_skip_reason()
    if reason is None:
        try:
            dump = await coordinator.async_explore()
        except Exception as err:  # noqa: BLE001
            data["ble_dump_error"] = describe_error(err)
        else:
            reason = dump.get("skipped")
            if reason is None:
                data["ble_dump"] = dump
    if reason is not None:
        data["ble_dump_skipped"] = (
            f"{reason}; not opening an extra BLE connection. Download "
            "diagnostics again after a successful poll for the live dump."
        )
    return async_redact_data(data, TO_REDACT)
