"""Gizwits/GAgent local protocol helpers for Maxspect Syna-G devices.

The helpers in this module avoid Home Assistant imports so they can be tested
and used by the standalone probe script.
"""

from __future__ import annotations

import contextlib
import dataclasses
from datetime import datetime
import logging
import math
import re
import socket
import time
from math import ceil
from typing import Any, BinaryIO

_LOGGER = logging.getLogger(__name__)

MAGIC = b"\x00\x00\x00\x03"
CMD_HANDSHAKE = 0x0006
CMD_HANDSHAKE_REPLY = 0x0007
CMD_AUTH = 0x0008
CMD_AUTH_REPLY = 0x0009
CMD_P0 = 0x0093
CMD_P0_REPLY = 0x0094

P0_READ_STATUS = 0x12
P0_READ_STATUS_ACK = 0x13
P0_CONTROL = 0x11

# Maximum number of frames read while waiting for a specific reply. GAgent
# modules may push unsolicited status reports (0x0094) after changes; these
# are skipped, bounded so a misbehaving peer cannot keep us reading forever.
MAX_REPLY_FRAMES = 5

SCHEDULE_BLOCK_LENGTH = 255
SCHEDULE_RECORD_LENGTH = 9
SCHEDULE_MIN_POINTS = 2
OTHER_BLOCK_LENGTH = 255
LUNAR_PREFIX_LENGTH = 26
SERIAL_PREFIX = b"MJ-"
SCHEDULE_MAX_POINTS = 28  # 2-byte header + 28 * 9-byte records fits in 255 bytes.
_HHMM_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")

# APK-derived getDeviceStatus payload for a 17-attribute schema:
# SN(4-byte BE) + P0 read cmd 0x12 + 3-byte attribute bitmap.
ATTRIBUTE_NAMES = [
    "identification",
    "temperature_alert",
    "MODE",
    "channel_1",
    "channel_2",
    "channel_3",
    "channel_4",
    "channel_5",
    "channel_6",
    "special_mode",
    "auto",
    "display",
    "quick_display",
    "time",
    "other",
    "serial_number",
    "password",
]
STATUS_BITMAP = b"\xff" * ceil(len(ATTRIBUTE_NAMES) / 8)
CHANNEL_NAMES = [f"channel_{idx}" for idx in range(1, 7)]
CHANNEL_LABELS = {
    "channel_1": "Purplish Blue",
    "channel_2": "Pool Blue",
    "channel_3": "Royal Blue + Cool White",
    "channel_4": "Green",
    "channel_5": "Warm White",
    "channel_6": "Red",
}
CHANNEL_LABELS_SHORT = {
    "channel_1": "PB",
    "channel_2": "Blue",
    "channel_3": "RB+CW",
    "channel_4": "Green",
    "channel_5": "Warm White",
    "channel_6": "Red",
}

# APK-derived R6 spectrum/CCT table from SYNA-G 1.5.3:
# com.gdut.topview.lemon.maxspect.icv6.ui.SetR6AuxiliaryLightActivity.r6_cct
# The CCT screen snaps to 8 positions; the visible 12K/16K/20K anchors map to
# rows 0/4/7 respectively. The app also labels the rows as named spectra.
SPECTRUM_PRESETS = {
    "12k": [0, 100, 0, 0, 0, 100],
    "royal_actinic_420": [0, 100, 0, 0, 0, 100],
    "sky_blue": [20, 100, 80, 80, 80, 80],
    "abyss_blue": [50, 100, 0, 20, 100, 80],
    "aquamarine": [80, 100, 30, 50, 50, 30],
    "16k": [100, 100, 0, 80, 0, 80],
    "cyan_actinic": [100, 100, 0, 80, 0, 80],
    "vanuatu_green": [100, 80, 0, 80, 0, 30],
    "fiji_pink": [100, 50, 50, 20, 10, 10],
    "20k": [100, 10, 100, 0, 100, 50],
    "hawaii_purple": [100, 10, 100, 0, 100, 50],
}
SPECTRUM_PRESET_OPTIONS = {
    "12K": "12k",
    "16K": "16k",
    "20K": "20k",
    "Royal Actinic 420": "royal_actinic_420",
    "Sky Blue": "sky_blue",
    "Abyss Blue": "abyss_blue",
    "Aquamarine": "aquamarine",
    "Cyan Actinic": "cyan_actinic",
    "Vanuatu Green": "vanuatu_green",
    "Fiji Pink": "fiji_pink",
    "Hawaii Purple": "hawaii_purple",
}


def _normalize_preset_name(preset: str) -> str:
    key = preset.strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {label.lower().replace(" ", "_").replace("-", "_"): value for label, value in SPECTRUM_PRESET_OPTIONS.items()}
    return aliases.get(key, key)


def spectrum_preset_updates(preset: str, *, intensity: int = 100) -> dict[str, int]:
    """Return channel updates for an APK-derived R6 spectrum preset."""

    level = int(intensity)
    if not 0 <= level <= 100:
        raise ValueError("spectrum preset intensity must be between 0 and 100")
    key = _normalize_preset_name(preset)
    values = SPECTRUM_PRESETS.get(key)
    if values is None:
        raise ValueError(f"unknown spectrum preset: {preset}")
    scaled = [round(value * level / 100) for value in values]
    return manual_channel_updates(scaled)


def labeled_channels(decoded_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return APK-derived channel labels paired with decoded brightness values."""

    return {
        name: {
            "label": CHANNEL_LABELS[name],
            "short_label": CHANNEL_LABELS_SHORT[name],
            "value": decoded_data.get(name),
        }
        for name in CHANNEL_NAMES
    }


def labeled_channels_summary(decoded_data: dict[str, Any], *, short: bool = True) -> str | None:
    """Format channel brightness values with APK-derived labels."""

    if any(decoded_data.get(name) is None for name in CHANNEL_NAMES):
        return None
    labels = CHANNEL_LABELS_SHORT if short else CHANNEL_LABELS
    return ", ".join(f"{labels[name]}={decoded_data[name]}" for name in CHANNEL_NAMES)


def manual_channel_updates(values: list[int]) -> dict[str, int]:
    """Return channel update mapping for a six-value manual preset."""

    if len(values) != len(CHANNEL_NAMES):
        raise ValueError("manual preset must contain exactly six channel values")
    updates: dict[str, int] = {}
    for name, value in zip(CHANNEL_NAMES, values, strict=True):
        level = int(value)
        if not 0 <= level <= 100:
            raise ValueError("manual preset channel values must be between 0 and 100")
        updates[name] = level
    return updates


def schedule_auto_update(auto: bytes) -> dict[str, bytes]:
    """Return a validated raw 255-byte auto/schedule update mapping.

    Checks the block length, the point count, that every one of the `count`
    records decodes to a valid point, and that the padding after the records
    is all zero.
    """

    value = bytes(auto)
    if len(value) != SCHEDULE_BLOCK_LENGTH:
        raise ValueError("auto schedule block must be exactly 255 bytes")
    count = value[1]
    if count > SCHEDULE_MAX_POINTS:
        raise ValueError("auto schedule block contains too many points")
    end = 2 + count * SCHEDULE_RECORD_LENGTH
    if end > len(value):
        raise ValueError("auto schedule point count exceeds block length")
    points = decode_schedule(value)
    if len(points) != count:
        raise ValueError(
            f"auto schedule block declares {count} points but only {len(points)} are valid"
        )
    if any(value[end:]):
        raise ValueError("auto schedule block padding after the records must be all zero")
    return {"auto": value}


def _coerce_channel_level(value: Any, *, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer between 0 and 100, not a boolean")
    if isinstance(value, int):
        level = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{label} must be a whole number between 0 and 100, got {value!r}")
        level = int(value)
    elif isinstance(value, str):
        text = value.strip()
        try:
            level = int(text)
        except ValueError:
            try:
                number = float(text)
            except ValueError:
                raise ValueError(f"{label} must be an integer between 0 and 100, got {value!r}") from None
            if not math.isfinite(number) or not number.is_integer():
                raise ValueError(f"{label} must be a whole number between 0 and 100, got {value!r}") from None
            level = int(number)
    else:
        raise ValueError(f"{label} must be an integer between 0 and 100, got {value!r}")
    if not 0 <= level <= 100:
        raise ValueError(f"{label} must be between 0 and 100, got {level}")
    return level


def _parse_hhmm(value: Any, *, label: str) -> tuple[int, int]:
    if not isinstance(value, str):
        raise ValueError(f"{label} time must be a 'HH:MM' string, got {value!r}")
    match = _HHMM_RE.match(value)
    if not match:
        raise ValueError(f"{label} time must be in 'HH:MM' format, got {value!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError(f"{label} time {value!r} is out of range (00:00-23:59)")
    return hour, minute


def validate_schedule_points(points: list[dict]) -> list[dict]:
    """Validate and normalise schedule points for writing.

    Each point is ``{"time": "HH:MM", "channel_1".."channel_6": 0..100}``.
    Requires 2..28 points with strictly increasing times. Returns normalised
    copies (zero-padded time, int channels, only known keys).
    """

    if isinstance(points, (str, bytes)) or not isinstance(points, (list, tuple)):
        raise ValueError("schedule points must be a list of point objects")
    if not SCHEDULE_MIN_POINTS <= len(points) <= SCHEDULE_MAX_POINTS:
        raise ValueError(
            f"schedule must contain between {SCHEDULE_MIN_POINTS} and {SCHEDULE_MAX_POINTS} points, got {len(points)}"
        )
    normalized: list[dict] = []
    previous_minute: int | None = None
    for position, point in enumerate(points, start=1):
        label = f"schedule point {position}"
        if not isinstance(point, dict):
            raise ValueError(f"{label} must be an object, got {type(point).__name__}")
        if "time" not in point:
            raise ValueError(f"{label} is missing 'time'")
        hour, minute = _parse_hhmm(point["time"], label=label)
        minute_of_day = hour * 60 + minute
        if previous_minute is not None and minute_of_day <= previous_minute:
            raise ValueError(f"{label} time {hour:02d}:{minute:02d} must be later than the previous point")
        previous_minute = minute_of_day
        item: dict[str, Any] = {"time": f"{hour:02d}:{minute:02d}"}
        for name in CHANNEL_NAMES:
            if name not in point:
                raise ValueError(f"{label} is missing '{name}'")
            item[name] = _coerce_channel_level(point[name], label=f"{label} {name}")
        normalized.append(item)
    return normalized


def encode_schedule(points: list[dict], *, header: int) -> bytes:
    """Encode schedule points into the 255-byte auto/schedule block.

    Layout: header byte, count byte, then count 9-byte records
    (1-based index, hour, minute, channel_1..channel_6), zero padded.
    The header byte's meaning is unknown; callers should copy it from the
    current live block (see `schedule_header`).
    """

    if isinstance(header, bool) or not isinstance(header, int) or not 0 <= header <= 255:
        raise ValueError(f"schedule header must be an integer between 0 and 255, got {header!r}")
    validated = validate_schedule_points(points)
    block = bytearray(SCHEDULE_BLOCK_LENGTH)
    block[0] = header
    block[1] = len(validated)
    offset = 2
    for index, point in enumerate(validated, start=1):
        hour, minute = (int(part) for part in point["time"].split(":"))
        record = bytes([index, hour, minute, *(point[name] for name in CHANNEL_NAMES)])
        block[offset : offset + SCHEDULE_RECORD_LENGTH] = record
        offset += SCHEDULE_RECORD_LENGTH
    return bytes(block)


def schedule_header(auto: bytes) -> int | None:
    """Return the (semantically unknown) header byte of an auto block."""

    return auto[0] if auto else None


def _validate_three_percentages(values: list[int] | tuple[int, ...], field: str) -> list[int]:
    if len(values) != 3:
        raise ValueError(f"{field} must contain exactly three values")
    levels = [int(value) for value in values]
    if any(level < 0 or level > 100 for level in levels):
        raise ValueError(f"{field} values must be between 0 and 100")
    return levels


def normalize_other_block(other: bytes) -> bytes:
    """Return `other` as exactly OTHER_BLOCK_LENGTH bytes for a control write.

    Blocks shorter than 255 bytes (only produced by the serial-search fallback
    in the status decoder) are zero-padded; longer blocks are rejected because
    the device schema defines a fixed 255-byte attribute.
    """

    value = bytes(other)
    if len(value) < LUNAR_PREFIX_LENGTH:
        raise ValueError("other block is too short for lunar fields")
    if len(value) > OTHER_BLOCK_LENGTH:
        raise ValueError(f"other block must be at most {OTHER_BLOCK_LENGTH} bytes, got {len(value)}")
    return value.ljust(OTHER_BLOCK_LENGTH, b"\x00")


def lunar_other_update(
    other: bytes,
    *,
    enabled: bool | None = None,
    high_channels: list[int] | tuple[int, ...] | None = None,
    low_channels: list[int] | tuple[int, ...] | None = None,
    cycle_day: int | None = None,
) -> dict[str, bytes]:
    """Return a raw `other` block update with only known lunar fields changed.

    The layout beyond the known APK/live-capture prefix is intentionally
    preserved byte-for-byte.
    """

    value = bytearray(normalize_other_block(other))
    if value[0] < 25:
        raise ValueError("other block is too short for lunar fields")
    if high_channels is not None:
        value[3:6] = bytes(_validate_three_percentages(high_channels, "high_channels"))
    if low_channels is not None:
        value[6:9] = bytes(_validate_three_percentages(low_channels, "low_channels"))
    if enabled is not None:
        value[10] = 1 if enabled else 0
    if cycle_day is not None:
        day = int(cycle_day)
        if not 0 <= day <= 255:
            raise ValueError("cycle_day must be between 0 and 255")
        value[25] = day
    return {"other": bytes(value)}


class GAgentError(RuntimeError):
    """Protocol or connection error."""


@dataclasses.dataclass(slots=True)
class Frame:
    """A decoded GAgent frame."""

    flag: int
    command: int
    payload: bytes


@dataclasses.dataclass(slots=True)
class ProbeResult:
    """Result of a local probe."""

    host: str
    port: int
    online: bool
    last_command: int | None = None
    last_payload_hex: str = ""
    status_payload_length: int = 0
    decoded_data: dict[str, Any] = dataclasses.field(default_factory=dict)
    elapsed_ms: int = 0
    error: str = ""


def encode_varint(value: int) -> bytes:
    """Encode an unsigned integer as LEB128/varint."""

    if value < 0:
        raise ValueError("value must be non-negative")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def decode_varint(stream: BinaryIO) -> int:
    """Decode an unsigned LEB128/varint from a stream."""

    shift = 0
    value = 0
    for _ in range(5):
        raw = stream.read(1)
        if not raw:
            raise EOFError("unexpected EOF while reading varint")
        byte = raw[0]
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value
        shift += 7
    raise GAgentError("varint too long")


def build_frame(command: int, payload: bytes = b"", flag: int = 0) -> bytes:
    """Build a GAgent frame.

    Frame shape: 4-byte magic, varint length, 1-byte flag, 2-byte big-endian
    command, payload. Older simple examples use one-byte length; varint keeps
    this compatible with larger Maxspect replies.
    """

    body = bytes([flag]) + command.to_bytes(2, "big") + payload
    return MAGIC + encode_varint(len(body)) + body


def read_exact(stream: BinaryIO, size: int) -> bytes:
    """Read exactly size bytes or raise EOFError."""

    chunks = bytearray()
    while len(chunks) < size:
        data = stream.read(size - len(chunks))
        if not data:
            raise EOFError(f"expected {size} bytes, got {len(chunks)}")
        chunks.extend(data)
    return bytes(chunks)


def read_frame(stream: BinaryIO) -> Frame:
    """Read and decode one GAgent frame from a stream."""

    magic = read_exact(stream, 4)
    if magic != MAGIC:
        raise GAgentError(f"unexpected magic {magic.hex()}")
    length = decode_varint(stream)
    if length < 3:
        raise GAgentError(f"invalid body length {length}")
    body = read_exact(stream, length)
    return Frame(flag=body[0], command=int.from_bytes(body[1:3], "big"), payload=body[3:])


def status_request_payload(serial: int = 3) -> bytes:
    """Build the read-only status request payload for command 0x0093."""

    return serial.to_bytes(4, "big") + bytes([P0_READ_STATUS]) + STATUS_BITMAP


def _control_flags(names: list[str]) -> bytes:
    value = 0
    for name in names:
        value |= 1 << ATTRIBUTE_NAMES.index(name)
    return value.to_bytes(len(STATUS_BITMAP), "big")


def encode_device_time(value: datetime) -> bytes:
    """Encode a local device time as the Maxspect 6-byte time attribute."""

    if not 2000 <= value.year <= 2099:
        raise ValueError("device time year must be between 2000 and 2099")
    return bytes([value.year - 2000, value.month, value.day, value.hour, value.minute, value.second])


def build_control_payload(_decoded_data: dict[str, Any], updates: dict[str, int | bytes], serial: int = 4) -> bytes:
    """Build Maxspect/Gizwits var_len control payload.

    The product uses Gizwits `protocolType: var_len`. Control uses a bitmap over
    the full product attribute list, LSB-ordered by attribute id, followed by the
    updated values in attribute order. It is compact, not a full attr_vals block.
    """

    unsupported = [name for name in updates if name not in {"MODE", *CHANNEL_NAMES, "special_mode", "identification", "auto", "time", "other"}]
    if unsupported:
        raise ValueError(f"unsupported control attributes: {', '.join(unsupported)}")
    ordered = [name for name in ATTRIBUTE_NAMES if name in updates]
    values = bytearray()
    for name in ordered:
        if name == "auto":
            value = bytes(updates[name])
            if len(value) != 255:
                raise ValueError("auto must be exactly 255 bytes")
            values.extend(value)
            continue
        if name == "time":
            value = bytes(updates[name])
            if len(value) != 6:
                raise ValueError("time must be exactly 6 bytes")
            values.extend(value)
            continue
        if name == "other":
            values.extend(normalize_other_block(bytes(updates[name])))
            continue
        value = int(updates[name])
        if not 0 <= value <= 255:
            raise ValueError(f"{name} must fit in one byte")
        values.append(value)
    return serial.to_bytes(4, "big") + bytes([P0_CONTROL]) + _control_flags(ordered) + bytes(values)


def _minutes_from_hhmm(value: str) -> int | None:
    try:
        hour, minute = value.split(":", 1)
        return int(hour) * 60 + int(minute)
    except (AttributeError, TypeError, ValueError):
        return None


def interpolate_schedule(points: list[dict], minute_of_day: int) -> dict[str, int]:
    """Return the linearly interpolated channel output at `minute_of_day`.

    Interpolates between the previous and next schedule point, wrapping around
    midnight: after the last point it ramps toward the first point of the next
    day, before the first point it ramps from the last point of the previous
    day. Values are rounded to the nearest integer (halves round up).
    """

    timed: list[tuple[int, dict]] = []
    for point in points or []:
        minute = _minutes_from_hhmm(point.get("time")) if isinstance(point, dict) else None
        if minute is None:
            continue
        timed.append((minute, point))
    if not timed:
        return {}
    timed.sort(key=lambda item: item[0])

    def levels(point: dict) -> list[float]:
        return [float(point.get(name) or 0) for name in CHANNEL_NAMES]

    if len(timed) == 1:
        return {name: int(math.floor(value + 0.5)) for name, value in zip(CHANNEL_NAMES, levels(timed[0][1]), strict=True)}

    now = int(minute_of_day) % 1440
    previous = None
    following = None
    for minute, point in timed:
        if minute <= now:
            previous = (minute, point)
        elif following is None:
            following = (minute, point)
    if previous is None:  # before the first point: ramp from yesterday's last point
        previous = (timed[-1][0] - 1440, timed[-1][1])
    if following is None:  # after the last point: ramp toward tomorrow's first point
        following = (timed[0][0] + 1440, timed[0][1])

    start_minute, start_point = previous
    end_minute, end_point = following
    span = end_minute - start_minute
    fraction = 0.0 if span <= 0 else (now - start_minute) / span
    start_levels = levels(start_point)
    end_levels = levels(end_point)
    return {
        name: int(math.floor(start + (end - start) * fraction + 0.5))
        for name, start, end in zip(CHANNEL_NAMES, start_levels, end_levels, strict=True)
    }


def infer_lighting_phase(decoded_data: dict[str, Any]) -> str | None:
    """Infer the user-visible lighting phase from mode, clock, and schedule.

    In auto mode the raw channel datapoints are stale manual values, so the
    phase is derived from the schedule interpolated at the device clock: any
    channel above zero is daylight (including ramps between points); all zero
    is lunar when the lunar feature is enabled, otherwise off.
    """

    mode = decoded_data.get("MODE")
    if mode is None:
        return None
    channels_on = any(int(decoded_data.get(f"channel_{idx}") or 0) > 0 for idx in range(1, 7))
    if int(mode) != 1:
        return "manual_on" if channels_on else "manual_off"

    points = decoded_data.get("schedule_points") or []
    device_time = decoded_data.get("device_time")
    if not points or not device_time:
        return "auto"
    now = _minutes_from_hhmm(device_time[11:16])
    if now is None:
        return "auto"
    expected = interpolate_schedule(points, now)
    if not expected:
        return "auto"
    if any(level > 0 for level in expected.values()):
        return "auto_daylight"
    return "auto_lunar" if decoded_data.get("lunar_enabled") else "auto_off"


def decode_other_block(other: bytes) -> dict[str, Any]:
    """Decode the known prefix of the Maxspect `other` extension block.

    The public schema only describes this as "extension between app and
    firmware". Live captures show a 25-byte prefix whose final byte increments
    day-to-day and matches the app-visible lunar-cycle suspicion. Field names are
    deliberately conservative until APK/UI capture confirms the labels.
    """

    if not other:
        return {}
    length = other[0]
    decoded: dict[str, Any] = {"extension_length": length}
    if len(other) < 26 or length < 25:
        return decoded
    decoded.update(
        {
            "extension_type": other[1],
            "lunar_profile": other[2],
            "lunar_high_channels": list(other[3:6]),
            "lunar_low_channels": list(other[6:9]),
            "lunar_enabled": bool(other[10]),
            "lunar_cycle_day": other[25],
        }
    )
    return decoded


def decode_schedule(auto: bytes) -> list[dict[str, int | str]]:
    """Decode the 255-byte auto/schedule block into time/channel points.

    Observed layout begins with header byte, count byte, then count fixed
    9-byte records: point index, hour, minute, channel1..channel6.
    """

    if len(auto) < 2:
        return []
    count = auto[1]
    points: list[dict[str, int | str]] = []
    offset = 2
    for position in range(1, count + 1):
        chunk = auto[offset : offset + SCHEDULE_RECORD_LENGTH]
        if len(chunk) < SCHEDULE_RECORD_LENGTH:
            _LOGGER.debug("schedule record %s truncated (%s bytes); stopping", position, len(chunk))
            break
        _, hour, minute, *channels = chunk
        if hour <= 23 and minute <= 59:
            point: dict[str, int | str] = {"time": f"{hour:02d}:{minute:02d}"}
            point.update({f"channel_{idx}": channels[idx - 1] for idx in range(1, 7)})
            points.append(point)
        else:
            _LOGGER.debug("dropping invalid schedule record %s: %s", position, bytes(chunk).hex())
        offset += SCHEDULE_RECORD_LENGTH
    return points


def _decode_device_time(time_value: bytes) -> str | None:
    if len(time_value) != 6:
        return None
    yy, month, day, hour, minute, second = time_value
    if 1 <= month <= 12 and 1 <= day <= 31 and hour <= 23 and minute <= 59 and second <= 59:
        return f"20{yy:02d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{second:02d}"
    return None


def decode_maxspect_status_payload(payload: bytes) -> dict[str, Any] | None:
    """Decode a Maxspect/Syna-G 0x0094 status payload.

    The device response is SN(4) + 0x13(read-datapoint-response) + bitmap(3)
    + fixed schema data from product key 401dff8180744f02b071f476edf6363b.
    """

    minimum = 4 + 1 + len(STATUS_BITMAP) + 567
    if len(payload) < minimum or payload[4] != P0_READ_STATUS_ACK:
        return None

    sn = int.from_bytes(payload[:4], "big")
    bitmap = payload[5 : 5 + len(STATUS_BITMAP)]
    data = payload[5 + len(STATUS_BITMAP) :]
    offset = 0

    flags = data[offset]
    offset += 1
    values: dict[str, Any] = {
        "sn": sn,
        "p0_cmd": f"{P0_READ_STATUS_ACK:02x}",
        "requested_bitmap": bitmap.hex(),
        "identification": bool(flags & 0x01),
        "temperature_alert": bool(flags & 0x02),
    }
    for name in ["MODE", *CHANNEL_NAMES, "special_mode"]:
        values[name] = data[offset]
        offset += 1

    auto = data[offset : offset + 255]
    offset += 255
    display = data[offset : offset + 6]
    offset += 6
    quick_display = data[offset : offset + 7]
    offset += 7
    time_value = data[offset : offset + 6]
    offset += 6
    # `other` is exactly OTHER_BLOCK_LENGTH (255) bytes and the fixed 12-byte
    # ASCII serial ("MJ-...") follows immediately (verified live: payload 575 =
    # 4+1+3+567). Older captures had a few zero pad bytes before the serial, so
    # search for the "MJ-" anchor only when it is not at the expected offset.
    other_end = offset + OTHER_BLOCK_LENGTH
    serial_offset = other_end
    if data[other_end : other_end + 3] != SERIAL_PREFIX:
        found = data.find(SERIAL_PREFIX, offset)
        _LOGGER.debug(
            "Serial prefix not at expected offset %s; fallback search found it at %s", other_end, found
        )
        if found >= 0:
            serial_offset = found
    other = data[offset : min(serial_offset, other_end)]
    serial = data[serial_offset : serial_offset + 12]
    password = data[serial_offset + 12 : serial_offset + 29]

    schedule_points = decode_schedule(auto)
    other_decoded = decode_other_block(other)
    values.update(
        {
            "auto": auto.hex(),
            "schedule_header": schedule_header(auto),
            "schedule_points": schedule_points,
            "schedule_summary": "; ".join(
                f"{point['time']} {point['channel_1']}/{point['channel_2']}/{point['channel_3']}/{point['channel_4']}/{point['channel_5']}/{point['channel_6']}"
                for point in schedule_points
            ) or "empty",
            "display": display.hex(),
            "quick_display": quick_display.hex(),
            "time_hex": time_value.hex(),
            "device_time": _decode_device_time(time_value),
            "other": other.hex(),
            "other_decoded": other_decoded,
            "lunar_cycle_day": other_decoded.get("lunar_cycle_day"),
            "lunar_enabled": other_decoded.get("lunar_enabled"),
            "lunar_high_channels": other_decoded.get("lunar_high_channels"),
            "lunar_low_channels": other_decoded.get("lunar_low_channels"),
            "serial_number": serial.rstrip(b"\x00").decode("ascii", errors="ignore"),
            "password_configured": any(password),
        }
    )
    values["channel_labels"] = labeled_channels(values)
    values["channels_labeled_summary"] = labeled_channels_summary(values)
    values["lighting_phase"] = infer_lighting_phase(values)
    return values


def _read_matching_frame(stream: BinaryIO, matches: Any, description: str, timeout: float | None) -> Frame:
    """Read up to MAX_REPLY_FRAMES frames until `matches(frame)` is true.

    Non-matching frames (e.g. unsolicited status pushes) are skipped. Each
    read is additionally bounded by the socket timeout; the overall loop is
    bounded by `timeout` seconds when given.
    """

    deadline = None if timeout is None else time.monotonic() + timeout
    for _ in range(MAX_REPLY_FRAMES):
        if deadline is not None and time.monotonic() > deadline:
            break
        frame = read_frame(stream)
        if matches(frame):
            return frame
        _LOGGER.debug("skipping frame %04x while waiting for %s: %s", frame.command, description, frame.payload[:16].hex())
    raise GAgentError(f"no {description} received within {MAX_REPLY_FRAMES} frames")


def _is_status_reply(frame: Frame) -> bool:
    return frame.command == CMD_P0_REPLY and len(frame.payload) > 4 and frame.payload[4] == P0_READ_STATUS_ACK


def _read_status_after_handshake(stream: BinaryIO, serial: int = 3, timeout: float | None = None) -> Frame:
    stream.write(build_frame(CMD_P0, status_request_payload(serial)))
    return _read_matching_frame(stream, _is_status_reply, "0094 status reply", timeout)


def _expect_control_ack(stream: BinaryIO, serial: int, timeout: float | None = None) -> Frame:
    expected = serial.to_bytes(4, "big")
    return _read_matching_frame(
        stream,
        lambda frame: frame.command == CMD_P0_REPLY and frame.payload == expected,
        f"0094 control ACK for serial {serial}",
        timeout,
    )


def _close_quietly(*resources: Any) -> None:
    for resource in resources:
        if resource is None:
            continue
        try:
            resource.close()
        except Exception:  # noqa: BLE001 - best effort cleanup
            pass


def _open_authenticated_stream(host: str, port: int, timeout: float) -> tuple[socket.socket, Any]:
    """Connect, handshake and authenticate. Closes everything on failure."""

    sock = socket.create_connection((host, port), timeout=timeout)
    stream = None
    try:
        sock.settimeout(timeout)
        stream = sock.makefile("rwb", buffering=0)

        stream.write(build_frame(CMD_HANDSHAKE))
        hello = read_frame(stream)
        if hello.command != CMD_HANDSHAKE_REPLY:
            raise GAgentError(f"expected 0007, got {hello.command:04x}")

        stream.write(build_frame(CMD_AUTH, hello.payload))
        auth = read_frame(stream)
        if auth.command != CMD_AUTH_REPLY:
            raise GAgentError(f"expected 0009, got {auth.command:04x}")
    except BaseException:
        _close_quietly(stream, sock)
        raise
    return sock, stream


@contextlib.contextmanager
def _authenticated_session(host: str, port: int, timeout: float):
    """Yield an authenticated stream; always closes the stream and socket.

    `sock.makefile()` holds a reference on the socket's fd, so closing only the
    socket would leave the fd open while the stream lives.
    """

    sock, stream = _open_authenticated_stream(host, port, timeout)
    try:
        yield stream
    finally:
        _close_quietly(stream, sock)


def control(host: str, updates: dict[str, int | bytes], port: int = 12416, timeout: float = 5.0, serial: int = 4) -> ProbeResult:
    """Send a local control update and return a fresh readback probe result.

    No pre-write probe: `build_control_payload` encodes only the requested
    updates (compact var_len control) and never reads the current state, for
    every supported attribute including `auto` and `other` (callers that do a
    read-modify-write pass the complete new block).
    """

    payload = build_control_payload({}, updates, serial=serial)
    with _authenticated_session(host, port, timeout) as stream:
        stream.write(build_frame(CMD_P0, payload))
        _expect_control_ack(stream, serial, timeout)
    # ACK only means accepted; success is determined by a fresh readback.
    return probe(host, port, timeout)


def probe(host: str, port: int = 12416, timeout: float = 5.0) -> ProbeResult:
    """Run a local handshake/status probe against a local device."""

    started = time.monotonic()
    result = ProbeResult(host=host, port=port, online=False)
    try:
        with _authenticated_session(host, port, timeout) as stream:
            status = _read_status_after_handshake(stream, timeout=timeout)
        result.last_command = status.command
        result.last_payload_hex = status.payload[:64].hex()
        result.status_payload_length = len(status.payload)
        decoded = decode_maxspect_status_payload(status.payload)
        if decoded is None:
            result.error = "undecodable status payload"
        else:
            result.decoded_data = decoded
            result.online = True
    except Exception as exc:  # noqa: BLE001 - surfaced as diagnostic sensor
        result.error = f"{type(exc).__name__}: {exc}"
    finally:
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
    return result
