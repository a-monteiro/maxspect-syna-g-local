"""Maxspect Syna-G Local integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
import inspect
import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

try:  # HA >= 2023.7
    from homeassistant.core import SupportsResponse
except ImportError:  # pragma: no cover - very old HA
    SupportsResponse = None  # type: ignore[assignment]

from . import gagent
from .const import CONF_DEVICES, CONF_SERIAL, DEFAULT_PORT, DEFAULT_SCAN_INTERVAL_SECONDS, DOMAIN
from .gagent import (
    CHANNEL_LABELS_SHORT,
    CHANNEL_NAMES,
    SPECTRUM_PRESET_OPTIONS,
    ProbeResult,
    control,
    encode_device_time,
    lunar_other_update,
    manual_channel_updates,
    probe,
    schedule_auto_update,
    spectrum_preset_updates,
)

_LOGGER = logging.getLogger(__name__)
PLATFORMS = ["binary_sensor", "button", "light", "number", "select", "sensor", "switch"]
SCHEDULE_BACKUPS_STORAGE_KEY = f"{DOMAIN}_schedule_backups"
SCHEDULE_BACKUPS_FORMAT = 2
MAX_SCHEDULE_BACKUPS = 10
MAX_CONSECUTIVE_POLL_FAILURES = 2
PRE_APPLY_BACKUP_LABEL = "pre-apply_schedule"
SHARED_DATA_KEY = f"{DOMAIN}_shared"
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_APPLY_MANUAL_PRESET = "apply_manual_preset"
SERVICE_BACKUP_SCHEDULE = "backup_schedule"
SERVICE_RESTORE_SCHEDULE = "restore_schedule"
SERVICE_APPLY_LUNAR_CONFIG = "apply_lunar_config"
SERVICE_APPLY_SPECTRUM_PRESET = "apply_spectrum_preset"
SERVICE_APPLY_SCHEDULE = "apply_schedule"

SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,31}$")
MANUFACTURER = "Maxspect"
MODEL = "Syna-G / Jump (Gizwits local)"

VALUE_SOURCE_LIVE = "live_manual_output"
VALUE_SOURCE_SETPOINT = "manual_setpoint_not_live"

try:
    _COORDINATOR_ACCEPTS_CONFIG_ENTRY = "config_entry" in inspect.signature(DataUpdateCoordinator.__init__).parameters
except (TypeError, ValueError):  # pragma: no cover - defensive
    _COORDINATOR_ACCEPTS_CONFIG_ENTRY = False


def _spectrum_preset_label(value: Any) -> str:
    """Normalise a preset label/key alias to its canonical UI label."""

    if not isinstance(value, str):
        raise vol.Invalid("preset must be a string")
    key = gagent._normalize_preset_name(value)  # noqa: SLF001 - shared alias logic
    for label, preset_key in SPECTRUM_PRESET_OPTIONS.items():
        if preset_key == key:
            return label
    return value


DEVICE_OPTIONAL_SCHEMA = vol.Schema({vol.Optional("device"): str})
SERVICE_BACKUP_SCHEDULE_SCHEMA = vol.Schema({vol.Optional("device"): str, vol.Optional("label"): str})
SERVICE_RESTORE_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Optional("device"): str,
        vol.Optional("index", default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_SCHEDULE_BACKUPS - 1)),
    }
)
THREE_PERCENTAGES_SCHEMA = vol.All(
    [vol.All(vol.Coerce(int), vol.Range(min=0, max=100))], vol.Length(min=3, max=3)
)
SERVICE_APPLY_LUNAR_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional("device"): str,
        vol.Optional("enabled"): bool,
        vol.Optional("high_channels"): THREE_PERCENTAGES_SCHEMA,
        vol.Optional("low_channels"): THREE_PERCENTAGES_SCHEMA,
        vol.Optional("cycle_day"): vol.All(vol.Coerce(int), vol.Range(min=0, max=29)),
    }
)
SERVICE_APPLY_SPECTRUM_PRESET_SCHEMA = vol.Schema(
    {
        vol.Optional("device"): str,
        vol.Required("preset"): vol.All(_spectrum_preset_label, vol.In(list(SPECTRUM_PRESET_OPTIONS))),
        vol.Optional("intensity", default=100): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
    }
)
SERVICE_APPLY_MANUAL_PRESET_SCHEMA = vol.Schema(
    {
        vol.Optional("device"): str,
        **{
            vol.Required(channel): vol.All(vol.Coerce(int), vol.Range(min=0, max=100))
            for channel in CHANNEL_NAMES
        },
    }
)
SERVICE_APPLY_SCHEDULE_SCHEMA = vol.Schema(
    {
        vol.Optional("device"): str,
        vol.Required("points"): vol.All(list, vol.Length(min=1)),
        vol.Optional("backup_first", default=True): bool,
        vol.Optional("resume_auto", default=True): bool,
    }
)


class NoScheduleBackupError(ServiceValidationError):
    """Raised when a controller has no stored schedule backup."""


# ---------------------------------------------------------------------------
# Presentation helpers shared by entity platforms.
# ---------------------------------------------------------------------------


def value_source(decoded: dict[str, Any] | None) -> str | None:
    """Return whether channel_1..6 currently reflect live output."""

    mode = (decoded or {}).get("MODE")
    if mode is None:
        return None
    return VALUE_SOURCE_SETPOINT if int(mode) == 1 else VALUE_SOURCE_LIVE


def _device_minute_of_day(decoded: dict[str, Any]) -> int | None:
    device_time = decoded.get("device_time")
    if not isinstance(device_time, str) or len(device_time) < 16:
        return None
    try:
        hour, minute = int(device_time[11:13]), int(device_time[14:16])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def scheduled_output(decoded: dict[str, Any] | None) -> dict[str, int] | None:
    """Return the schedule's interpolated channel output at the device clock."""

    decoded = decoded or {}
    points = decoded.get("schedule_points") or []
    minute = _device_minute_of_day(decoded)
    if not points or minute is None:
        return None
    interpolate = getattr(gagent, "interpolate_schedule", None)
    if interpolate is None:
        return None
    try:
        output = interpolate(points, minute)
    except (ValueError, TypeError, KeyError):
        _LOGGER.debug("Could not interpolate schedule %s at minute %s", points, minute, exc_info=True)
        return None
    return {name: int(output[name]) for name in CHANNEL_NAMES if name in output}


def channels_summary(channels: dict[str, Any] | None) -> str | None:
    """Format a channel dict like 'PB=50, Blue=50, ...'."""

    if not channels or any(channels.get(name) is None for name in CHANNEL_NAMES):
        return None
    return ", ".join(f"{CHANNEL_LABELS_SHORT[name]}={channels[name]}" for name in CHANNEL_NAMES)


def _normalize_points(points: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [
        {"time": str(point.get("time")), **{name: int(point.get(name) or 0) for name in CHANNEL_NAMES}}
        for point in (points or [])
    ]


def _is_good(result: ProbeResult | None) -> bool:
    return bool(result is not None and result.online and result.decoded_data)


def _probe_error(result: ProbeResult | None) -> str:
    if result is None:
        return "no result"
    if not result.online:
        return result.error or "device is offline"
    if not result.decoded_data:
        return result.error or "status frame could not be decoded"
    return ""


def _migrate_backups(raw: Any) -> dict[str, Any]:
    """Return backups in the v2 format, migrating the old single-slot host format."""

    if isinstance(raw, dict) and raw.get("format") == SCHEDULE_BACKUPS_FORMAT and isinstance(raw.get("devices"), dict):
        return raw
    migrated: dict[str, Any] = {"format": SCHEDULE_BACKUPS_FORMAT, "devices": {}}
    if not isinstance(raw, dict):
        return migrated
    for host, backup in raw.items():
        if not isinstance(backup, dict) or not backup.get("auto"):
            continue
        entry = _backup_entry_from_legacy(str(host), backup)
        key = entry.get("serial_number") or entry["host"]
        migrated["devices"].setdefault(key, []).append(entry)
    for entries in migrated["devices"].values():
        entries.sort(key=lambda item: item.get("backed_up_at") or "", reverse=True)
        del entries[MAX_SCHEDULE_BACKUPS:]
    return migrated


def _schedule_header_from_hex(auto_hex: str | None) -> int | None:
    func = getattr(gagent, "schedule_header", None)
    if not auto_hex or func is None:
        return None
    try:
        return func(bytes.fromhex(auto_hex))
    except (ValueError, TypeError):
        return None


def _backup_entry_from_legacy(host: str, backup: dict[str, Any]) -> dict[str, Any]:
    return {
        "backed_up_at": backup.get("backed_up_at"),
        "label": backup.get("label"),
        "host": backup.get("host") or host,
        "serial_number": backup.get("serial_number") or None,
        "device_name": backup.get("device_name"),
        "auto": backup["auto"],
        "header": backup.get("header", _schedule_header_from_hex(backup["auto"])),
        "points": backup.get("points") or [],
        "summary": backup.get("summary"),
    }


class MaxspectCoordinator(DataUpdateCoordinator):
    """Coordinator for one Maxspect local device."""

    def __init__(
        self,
        hass: HomeAssistant,
        name: str,
        host: str,
        port: int = DEFAULT_PORT,
        schedule_store: Store | None = None,
        config_entry: ConfigEntry | None = None,
        store_lock: asyncio.Lock | None = None,
    ) -> None:
        kwargs: dict[str, Any] = {
            "name": f"{DOMAIN}:{name}",
            "update_interval": timedelta(seconds=DEFAULT_SCAN_INTERVAL_SECONDS),
        }
        if config_entry is not None and _COORDINATOR_ACCEPTS_CONFIG_ENTRY:
            kwargs["config_entry"] = config_entry
        super().__init__(hass, _LOGGER, **kwargs)
        self.device_name = name
        self.host = host
        self.port = port
        self.schedule_store = schedule_store or Store(hass, 1, SCHEDULE_BACKUPS_STORAGE_KEY)
        self.store_lock = store_lock or asyncio.Lock()
        self.io_lock = asyncio.Lock()
        self._consecutive_failures = 0
        # Stable identity used for unique_ids/device identifiers. Fixed at setup
        # (after the first refresh) so ids never change while the entry is loaded.
        self.serial: str | None = None

    @property
    def identity(self) -> str:
        """Return the stable id prefix: the controller serial, else its host."""

        return self.serial or self.host

    def unique_id_for(self, key: str) -> str:
        """Return the entity unique_id for one entity key."""

        return f"{self.identity}_{key}"

    @property
    def device_info(self) -> dict[str, Any]:
        """Return shared device registry info for this controller."""

        info: dict[str, Any] = {
            "identifiers": {(DOMAIN, self.identity)},
            "name": self.device_name,
            "manufacturer": MANUFACTURER,
            "model": MODEL,
        }
        if self.serial:
            info["serial_number"] = self.serial
        return info

    @property
    def live_serial(self) -> str | None:
        """Return the serial decoded from the latest status, if plausible."""

        return valid_serial(self.cached_decoded.get("serial_number"))

    # -- low-level I/O (callers must hold io_lock for the *_unlocked variants) --

    async def _probe_unlocked(self) -> ProbeResult:
        return await self.hass.async_add_executor_job(probe, self.host, self.port)

    async def _fresh_probe_unlocked(self) -> ProbeResult:
        """Probe and require usable status data (io_lock must be held)."""

        result = await self._probe_unlocked()
        if not _is_good(result):
            raise HomeAssistantError(f"{self.device_name} ({self.host}) status read failed: {_probe_error(result)}")
        return result

    async def async_fresh_probe(self) -> ProbeResult:
        """Read fresh device status under the I/O lock."""

        async with self.io_lock:
            return await self._fresh_probe_unlocked()

    async def _control_unlocked(self, updates: dict[str, Any]) -> ProbeResult:
        """Write updates (io_lock must be held) and return the readback probe."""

        _LOGGER.info("Maxspect write to %s (%s): %s", self.device_name, self.host, sorted(updates))
        try:
            return await self.hass.async_add_executor_job(control, self.host, updates, self.port)
        except ValueError as exc:
            raise ServiceValidationError(f"{self.device_name}: invalid update: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - GAgentError/OSError/timeouts
            raise HomeAssistantError(f"{self.device_name} ({self.host}) write failed: {exc}") from exc

    def _publish_readback(self, result: ProbeResult) -> None:
        """Publish a write readback, or keep previous data and refresh if it failed."""

        if _is_good(result):
            self._consecutive_failures = 0
            self.async_set_updated_data(result)
            return
        _LOGGER.debug(
            "Readback after write to %s failed (%s); keeping previous data and scheduling refresh",
            self.device_name,
            _probe_error(result),
        )
        self.hass.async_create_task(self.async_request_refresh())

    async def async_write(self, updates: dict[str, Any]) -> ProbeResult:
        """Write updates under the I/O lock and publish the readback."""

        async with self.io_lock:
            result = await self._control_unlocked(updates)
        self._publish_readback(result)
        return result

    async def _async_update_data(self):
        async with self.io_lock:
            result = await self._probe_unlocked()
        if _is_good(result):
            self._consecutive_failures = 0
            return result
        self._consecutive_failures += 1
        error = _probe_error(result)
        if self.data is not None and self._consecutive_failures <= MAX_CONSECUTIVE_POLL_FAILURES:
            _LOGGER.debug(
                "Poll of %s failed (%s), keeping last good data (%s/%s)",
                self.device_name,
                error,
                self._consecutive_failures,
                MAX_CONSECUTIVE_POLL_FAILURES,
            )
            return self.data
        raise UpdateFailed(f"{self.device_name} ({self.host}): {error}")

    # -- simple writes --

    @property
    def cached_decoded(self) -> dict[str, Any]:
        return (self.data.decoded_data if self.data is not None else None) or {}

    async def async_resume_auto(self, *, force: bool = True) -> None:
        """Resume the device's stored automatic/lunar schedule."""

        if not force and self.data is not None and self.data.online and self.cached_decoded.get("MODE") == 1:
            _LOGGER.debug("%s already in automatic mode (MODE=1); skipping resume write", self.device_name)
            return
        await self.async_write({"MODE": 1})

    async def async_turn_channels_off(self) -> None:
        """Explicitly set all manual channel outputs to zero."""

        await self.async_write({f"channel_{idx}": 0 for idx in range(1, 7)})

    async def async_apply_manual_preset(self, values: list[int]) -> None:
        """Apply a six-channel manual preset."""

        try:
            updates = manual_channel_updates(values)
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc
        await self.async_write(updates)

    async def async_apply_spectrum_preset(self, preset: str, *, intensity: int = 100) -> None:
        """Apply an APK-derived six-channel spectrum preset."""

        try:
            updates = spectrum_preset_updates(preset, intensity=intensity)
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc
        await self.async_write(updates)

    async def async_set_channel(self, channel: str, value: int) -> None:
        """Set one manual channel output percentage."""

        if channel not in CHANNEL_NAMES:
            raise ServiceValidationError(f"unknown channel {channel}")
        if not 0 <= value <= 100:
            raise ServiceValidationError("channel value must be between 0 and 100")
        await self.async_write({channel: value})

    async def async_sync_device_time(self) -> None:
        """Sync the controller clock to Home Assistant's local time."""

        now = dt_util.now().replace(microsecond=0)
        await self.async_write({"time": encode_device_time(now)})

    async def async_apply_lunar_config(
        self,
        *,
        enabled: bool | None = None,
        high_channels: list[int] | tuple[int, ...] | None = None,
        low_channels: list[int] | tuple[int, ...] | None = None,
        cycle_day: int | None = None,
        high_channel_patch: tuple[int, int] | None = None,
        low_channel_patch: tuple[int, int] | None = None,
    ) -> None:
        """Apply lunar fields via a fresh read-modify-write of the extension block.

        ``*_channel_patch`` = (index, value) replaces one value of the fresh
        triplet (used by the per-value number entities).
        """

        async with self.io_lock:
            current = await self._fresh_probe_unlocked()
            decoded = current.decoded_data
            other_hex = decoded.get("other")
            if not other_hex:
                raise HomeAssistantError(f"{self.device_name}: status does not contain an extension block")
            if high_channel_patch is not None:
                high_channels = _patch_triplet(decoded.get("lunar_high_channels"), *high_channel_patch)
            if low_channel_patch is not None:
                low_channels = _patch_triplet(decoded.get("lunar_low_channels"), *low_channel_patch)
            try:
                updates = lunar_other_update(
                    bytes.fromhex(other_hex),
                    enabled=enabled,
                    high_channels=high_channels,
                    low_channels=low_channels,
                    cycle_day=cycle_day,
                )
            except ValueError as exc:
                raise ServiceValidationError(f"{self.device_name}: {exc}") from exc
            result = await self._control_unlocked(updates)
        self._publish_readback(result)

    # -- schedule backups --

    def _backup_key(self, decoded: dict[str, Any] | None = None) -> str:
        serial = ((decoded if decoded is not None else self.cached_decoded) or {}).get("serial_number")
        return serial or self.host

    async def _async_load_backups_unlocked(self) -> dict[str, Any]:
        return _migrate_backups(await self.schedule_store.async_load())

    async def async_list_backups(self) -> list[dict[str, Any]]:
        """Return stored backups for this device, newest first."""

        async with self.store_lock:
            backups = await self._async_load_backups_unlocked()
        devices = backups["devices"]
        return list(devices.get(self._backup_key()) or devices.get(self.host) or [])

    async def _async_save_backup(self, current: ProbeResult, label: str | None = None) -> dict[str, Any]:
        decoded = current.decoded_data or {}
        auto_hex = decoded.get("auto")
        if not auto_hex:
            raise HomeAssistantError(f"{self.device_name}: status does not contain an auto schedule block")
        raw_auto = bytes.fromhex(auto_hex)
        try:
            schedule_auto_update(raw_auto)
        except ValueError as exc:
            raise HomeAssistantError(f"{self.device_name}: live schedule block is invalid: {exc}") from exc
        backup = {
            "backed_up_at": dt_util.utcnow().isoformat(),
            "label": label,
            "host": self.host,
            "serial_number": decoded.get("serial_number") or None,
            "device_name": self.device_name,
            "auto": auto_hex,
            "header": _schedule_header_from_hex(auto_hex),
            "points": decoded.get("schedule_points") or [],
            "summary": decoded.get("schedule_summary"),
        }
        key = self._backup_key(decoded)
        async with self.store_lock:
            backups = await self._async_load_backups_unlocked()
            entries = backups["devices"].setdefault(key, [])
            entries.insert(0, backup)
            del entries[MAX_SCHEDULE_BACKUPS:]
            await self.schedule_store.async_save(backups)
        _LOGGER.info("Saved schedule backup for %s (key=%s, label=%s)", self.device_name, key, label)
        return backup

    async def async_backup_schedule(self, label: str | None = None) -> dict[str, Any]:
        """Persist the current raw auto/schedule block (fresh read) for this device."""

        async with self.io_lock:
            current = await self._fresh_probe_unlocked()
        self._publish_readback(current)
        return await self._async_save_backup(current, label)

    async def async_restore_schedule(self, index: int = 0) -> dict[str, Any]:
        """Restore a persisted raw auto/schedule block (0 = newest)."""

        async with self.io_lock:
            current = await self._fresh_probe_unlocked()
            live_serial = current.decoded_data.get("serial_number") or None
            async with self.store_lock:
                backups = await self._async_load_backups_unlocked()
            devices = backups["devices"]
            entries = devices.get(self._backup_key(current.decoded_data)) or devices.get(self.host) or []
            if not entries:
                raise NoScheduleBackupError(f"no schedule backup stored for {self.device_name}")
            if not 0 <= index < len(entries):
                raise ServiceValidationError(
                    f"{self.device_name}: backup index {index} out of range (have {len(entries)})"
                )
            backup = entries[index]
            backup_serial = backup.get("serial_number") or None
            if backup_serial and live_serial and backup_serial != live_serial:
                raise HomeAssistantError(
                    f"{self.device_name}: backup serial {backup_serial} does not match device serial {live_serial}"
                )
            try:
                updates = schedule_auto_update(bytes.fromhex(backup["auto"]))
            except ValueError as exc:
                raise HomeAssistantError(f"{self.device_name}: stored backup is invalid: {exc}") from exc
            result = await self._control_unlocked(updates)
        if _is_good(result) and result.decoded_data.get("auto") != backup["auto"]:
            _LOGGER.warning("%s: schedule readback after restore differs from the backup", self.device_name)
        self._publish_readback(result)
        return backup

    # -- apply_schedule --

    async def async_apply_schedule(
        self, points: list[dict[str, Any]], *, backup_first: bool = True, resume_auto: bool = True
    ) -> dict[str, Any]:
        """Write a validated schedule, verify the readback, optionally resume auto."""

        summary: dict[str, Any] = {"device": self.device_name, "host": self.host}
        async with self.io_lock:
            current = await self._fresh_probe_unlocked()
            decoded = current.decoded_data
            summary["serial_number"] = decoded.get("serial_number")
            header = _schedule_header_from_hex(decoded.get("auto"))
            if header is None:
                raise HomeAssistantError(
                    f"{self.device_name}: refusing to write schedule, live schedule header is unavailable"
                )
            summary["header"] = header
            if backup_first:
                await self._async_save_backup(current, PRE_APPLY_BACKUP_LABEL)
            summary["backup_saved"] = bool(backup_first)
            try:
                auto = gagent.encode_schedule(points, header=header)
            except ValueError as exc:
                raise ServiceValidationError(f"{self.device_name}: {exc}") from exc
            result = await self._control_unlocked({"auto": auto})
            if not _is_good(result):
                result = await self._probe_unlocked()
            if not _is_good(result):
                raise HomeAssistantError(
                    f"{self.device_name}: schedule written but readback failed ({_probe_error(result)}); verify manually"
                )
            readback_points = _normalize_points(result.decoded_data.get("schedule_points"))
            if readback_points != _normalize_points(points):
                self.async_set_updated_data(result)
                raise HomeAssistantError(
                    f"{self.device_name}: schedule readback does not match the requested points "
                    f"(read back {readback_points})"
                )
            summary["verified"] = True
            summary["points_written"] = len(points)
            summary["resumed_auto"] = False
            if resume_auto and result.decoded_data.get("MODE") != 1:
                mode_result = await self._control_unlocked({"MODE": 1})
                if not _is_good(mode_result):
                    mode_result = await self._probe_unlocked()
                if not _is_good(mode_result) or mode_result.decoded_data.get("MODE") != 1:
                    self._publish_readback(result)
                    raise HomeAssistantError(f"{self.device_name}: schedule written but MODE=1 could not be verified")
                result = mode_result
                summary["resumed_auto"] = True
            summary["mode"] = result.decoded_data.get("MODE")
        self._publish_readback(result)
        _LOGGER.info("apply_schedule result for %s: %s", self.device_name, summary)
        return summary


def valid_serial(value: Any) -> str | None:
    """Return a plausible controller serial (e.g. MJ-L1B000001) or None."""

    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if SERIAL_RE.match(value) else None


def _resolve_serial(coordinator: MaxspectCoordinator, stored: str | None, used: set[str]) -> str | None:
    """Pick the identity serial for a coordinator after its first refresh."""

    live = coordinator.live_serial
    stored = valid_serial(stored)
    if live and stored and live != stored:
        _LOGGER.warning(
            "%s (%s) reports serial %s but %s was stored; using the live serial (new device?)",
            coordinator.device_name,
            coordinator.host,
            live,
            stored,
        )
    serial = live or stored
    if serial is None:
        _LOGGER.warning(
            "%s (%s): controller serial unknown; using host-based entity ids for now",
            coordinator.device_name,
            coordinator.host,
        )
        return None
    if not live:
        _LOGGER.warning(
            "%s (%s): live serial unavailable, using stored serial %s", coordinator.device_name, coordinator.host, serial
        )
    if serial in used:
        _LOGGER.warning(
            "%s (%s): serial %s is already used by another configured device; using host-based ids",
            coordinator.device_name,
            coordinator.host,
            serial,
        )
        return None
    return serial


def _get_entry_device(dev_reg: dr.DeviceRegistry, entry: ConfigEntry, identifier: str) -> dr.DeviceEntry | None:
    """Return this entry's device with (DOMAIN, identifier), across HA versions."""

    getter = getattr(dev_reg, "async_get_device_by_identifier", None)
    if getter is not None:  # HA >= 2026.x: identifiers are unique per config entry
        return getter((DOMAIN, identifier), entry.entry_id)
    device = dev_reg.async_get_device(identifiers={(DOMAIN, identifier)})  # pragma: no cover - older HA
    if device is not None and entry.entry_id not in device.config_entries:  # pragma: no cover
        return None
    return device  # pragma: no cover


@callback
def async_migrate_identity(hass: HomeAssistant, entry: ConfigEntry, old_prefix: str, new_prefix: str) -> None:
    """Move entity unique_ids and device identifiers from old_prefix to new_prefix.

    Entity ids, names, areas and history are kept because the registry entries
    are updated in place. Idempotent: nothing matches once migrated. Collisions
    (target id already registered) are logged and skipped, never overwritten.
    """

    if not old_prefix or not new_prefix or old_prefix == new_prefix:
        return
    ent_reg = er.async_get(hass)
    old_start = f"{old_prefix}_"
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if not reg_entry.unique_id.startswith(old_start):
            continue
        new_unique_id = f"{new_prefix}_{reg_entry.unique_id[len(old_start):]}"
        existing = ent_reg.async_get_entity_id(reg_entry.domain, reg_entry.platform, new_unique_id)
        if existing is not None:
            _LOGGER.warning(
                "Not migrating %s: unique_id %s already belongs to %s", reg_entry.entity_id, new_unique_id, existing
            )
            continue
        _LOGGER.info("Migrating %s unique_id %s -> %s", reg_entry.entity_id, reg_entry.unique_id, new_unique_id)
        ent_reg.async_update_entity(reg_entry.entity_id, new_unique_id=new_unique_id)

    dev_reg = dr.async_get(hass)
    device = _get_entry_device(dev_reg, entry, old_prefix)
    if device is None:
        return
    if _get_entry_device(dev_reg, entry, new_prefix) is not None:
        _LOGGER.warning("Not migrating device %s: identifier %s already registered", device.name, new_prefix)
        return
    identifiers = {ident for ident in device.identifiers if ident != (DOMAIN, old_prefix)} | {(DOMAIN, new_prefix)}
    _LOGGER.info("Migrating device %s identifier %s -> %s", device.name, old_prefix, new_prefix)
    dev_reg.async_update_device(device.id, new_identifiers=identifiers)


def _async_setup_identities(hass: HomeAssistant, entry: ConfigEntry, coordinators: list[MaxspectCoordinator]) -> None:
    """Assign serial identities, migrate host-based registry ids, persist serials."""

    devices = [dict(device) for device in (entry.data.get(CONF_DEVICES) or [entry.data])]
    used: set[str] = set()
    for coordinator, device in zip(coordinators, devices, strict=True):
        serial = _resolve_serial(coordinator, device.get(CONF_SERIAL), used)
        coordinator.serial = serial
        if serial is None:
            continue
        used.add(serial)
        async_migrate_identity(hass, entry, coordinator.host, serial)
        device[CONF_SERIAL] = serial
    if CONF_DEVICES in entry.data and devices != list(entry.data[CONF_DEVICES]):
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_DEVICES: devices})


def _patch_triplet(values: list[int] | None, index: int, value: int) -> list[int]:
    current = [int(v) for v in (values or [0, 0, 0])][:3]
    while len(current) < 3:
        current.append(0)
    current[index] = int(value)
    return current


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register domain services once per Home Assistant run."""

    _async_register_services(hass)
    return True


def _shared(hass: HomeAssistant) -> dict[str, Any]:
    shared = hass.data.setdefault(SHARED_DATA_KEY, {})
    if "store" not in shared:
        shared["store"] = Store(hass, 1, SCHEDULE_BACKUPS_STORAGE_KEY)
        shared["store_lock"] = asyncio.Lock()
    return shared


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Maxspect Syna-G Local from a config entry."""

    devices = entry.data.get(CONF_DEVICES) or [entry.data]
    coordinators: list[MaxspectCoordinator] = []
    shared = _shared(hass)

    for idx, device in enumerate(devices, start=1):
        host = device[CONF_HOST]
        name = device.get(CONF_NAME) or f"Maxspect Syna-G {idx}"
        port = int(device.get("port", DEFAULT_PORT))
        coordinator = MaxspectCoordinator(
            hass,
            name,
            host,
            port,
            shared["store"],
            config_entry=entry,
            store_lock=shared["store_lock"],
        )
        await coordinator.async_config_entry_first_refresh()
        coordinators.append(coordinator)

    _async_setup_identities(hass, entry, coordinators)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinators
    _async_register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def _all_coordinators(hass: HomeAssistant) -> list[MaxspectCoordinator]:
    """Return all loaded Maxspect coordinators."""

    return [coordinator for entry_coordinators in hass.data.get(DOMAIN, {}).values() for coordinator in entry_coordinators]


def _matching_coordinators(hass: HomeAssistant, device: str | None) -> list[MaxspectCoordinator]:
    """Return loaded coordinators matching an optional device name or host."""

    coordinators = _all_coordinators(hass)
    if device:
        coordinators = [
            coordinator for coordinator in coordinators if coordinator.device_name == device or coordinator.host == device
        ]
    if not coordinators:
        raise ServiceValidationError(f"no Maxspect Syna-G devices matched {device!r}")
    return coordinators


def _raise_combined(failures: list[tuple[MaxspectCoordinator, BaseException]]) -> None:
    if not failures:
        return
    if len(failures) == 1 and isinstance(failures[0][1], HomeAssistantError):
        raise failures[0][1]
    message = "; ".join(f"{coordinator.device_name}: {exc}" for coordinator, exc in failures)
    if all(isinstance(exc, ServiceValidationError) for _, exc in failures):
        raise ServiceValidationError(message)
    raise HomeAssistantError(message)


async def _run_all(
    coordinators: list[MaxspectCoordinator],
    action: Callable[[MaxspectCoordinator], Awaitable[Any]],
    *,
    skip: tuple[type[BaseException], ...] = (),
) -> list[Any]:
    """Run per-device actions concurrently and raise one combined error."""

    results = await asyncio.gather(*(action(coordinator) for coordinator in coordinators), return_exceptions=True)
    failures: list[tuple[MaxspectCoordinator, BaseException]] = []
    successes: list[Any] = []
    for coordinator, result in zip(coordinators, results, strict=True):
        if isinstance(result, BaseException):
            if skip and isinstance(result, skip):
                _LOGGER.info("Skipping %s: %s", coordinator.device_name, result)
                continue
            if not isinstance(result, Exception):
                raise result
            failures.append((coordinator, result))
        else:
            successes.append(result)
    _raise_combined(failures)
    return successes


def _async_register_services(hass: HomeAssistant) -> None:
    """Register domain services once; handlers resolve coordinators at call time."""

    async def async_apply_manual_preset(call: ServiceCall) -> None:
        values = [call.data[channel] for channel in CHANNEL_NAMES]
        coordinators = _matching_coordinators(hass, call.data.get("device"))
        await _run_all(coordinators, lambda c: c.async_apply_manual_preset(values))

    async def async_backup_schedule(call: ServiceCall) -> None:
        coordinators = _matching_coordinators(hass, call.data.get("device"))
        await _run_all(coordinators, lambda c: c.async_backup_schedule(call.data.get("label")))

    async def async_restore_schedule(call: ServiceCall) -> None:
        device = call.data.get("device")
        index = call.data.get("index", 0)
        coordinators = _matching_coordinators(hass, device)
        skip = () if device else (NoScheduleBackupError,)
        restored = await _run_all(coordinators, lambda c: c.async_restore_schedule(index), skip=skip)
        if not restored:
            raise ServiceValidationError("no configured Maxspect Syna-G controller has a schedule backup")

    async def async_apply_lunar_config(call: ServiceCall) -> None:
        coordinators = _matching_coordinators(hass, call.data.get("device"))
        await _run_all(
            coordinators,
            lambda c: c.async_apply_lunar_config(
                enabled=call.data.get("enabled"),
                high_channels=call.data.get("high_channels"),
                low_channels=call.data.get("low_channels"),
                cycle_day=call.data.get("cycle_day"),
            ),
        )

    async def async_apply_spectrum_preset(call: ServiceCall) -> None:
        coordinators = _matching_coordinators(hass, call.data.get("device"))
        await _run_all(
            coordinators,
            lambda c: c.async_apply_spectrum_preset(call.data["preset"], intensity=call.data["intensity"]),
        )

    async def async_apply_schedule(call: ServiceCall) -> dict[str, Any] | None:
        try:
            points = gagent.validate_schedule_points(call.data["points"])
        except ValueError as exc:
            raise ServiceValidationError(f"invalid schedule points: {exc}") from exc
        coordinators = _matching_coordinators(hass, call.data.get("device"))
        results: list[dict[str, Any]] = []
        for coordinator in coordinators:  # deliberately sequential; stop on first failure
            try:
                results.append(
                    await coordinator.async_apply_schedule(
                        points,
                        backup_first=call.data.get("backup_first", True),
                        resume_auto=call.data.get("resume_auto", True),
                    )
                )
            except HomeAssistantError as exc:
                done = ", ".join(result["device"] for result in results) or "none"
                raise type(exc)(
                    f"apply_schedule failed on {coordinator.device_name}: {exc} "
                    f"(completed before failure: {done}; remaining devices not touched)"
                ) from exc
        _LOGGER.info("apply_schedule completed: %s", results)
        if getattr(call, "return_response", False):
            return {"results": results}
        return None

    services: list[tuple[str, Callable[[ServiceCall], Awaitable[Any]], vol.Schema, Any]] = [
        (SERVICE_APPLY_MANUAL_PRESET, async_apply_manual_preset, SERVICE_APPLY_MANUAL_PRESET_SCHEMA, None),
        (SERVICE_BACKUP_SCHEDULE, async_backup_schedule, SERVICE_BACKUP_SCHEDULE_SCHEMA, None),
        (SERVICE_RESTORE_SCHEDULE, async_restore_schedule, SERVICE_RESTORE_SCHEDULE_SCHEMA, None),
        (SERVICE_APPLY_LUNAR_CONFIG, async_apply_lunar_config, SERVICE_APPLY_LUNAR_CONFIG_SCHEMA, None),
        (SERVICE_APPLY_SPECTRUM_PRESET, async_apply_spectrum_preset, SERVICE_APPLY_SPECTRUM_PRESET_SCHEMA, None),
        (
            SERVICE_APPLY_SCHEDULE,
            async_apply_schedule,
            SERVICE_APPLY_SCHEDULE_SCHEMA,
            SupportsResponse.OPTIONAL if SupportsResponse is not None else None,
        ),
    ]
    for name, handler, schema, supports_response in services:
        if hass.services.has_service(DOMAIN, name):
            continue
        if supports_response is not None:
            hass.services.async_register(DOMAIN, name, handler, schema=schema, supports_response=supports_response)
        else:
            hass.services.async_register(DOMAIN, name, handler, schema=schema)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry (services stay registered and resolve devices at call time)."""

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok
