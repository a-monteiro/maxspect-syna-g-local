from datetime import datetime
from io import BytesIO
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "maxspect_syna_g_local"))

import pytest  # noqa: E402

import gagent  # noqa: E402
from gagent import (  # noqa: E402
    CHANNEL_LABELS,
    CMD_AUTH_REPLY,
    CMD_HANDSHAKE_REPLY,
    CMD_P0_REPLY,
    GAgentError,
    encode_schedule,
    interpolate_schedule,
    schedule_header,
    validate_schedule_points,
    CMD_P0,
    Frame,
    build_control_payload,
    control,
    build_frame,
    decode_maxspect_status_payload,
    decode_other_block,
    decode_schedule,
    decode_varint,
    encode_device_time,
    encode_varint,
    infer_lighting_phase,
    schedule_auto_update,
    labeled_channels_summary,
    manual_channel_updates,
    lunar_other_update,
    normalize_other_block,
    spectrum_preset_updates,
    SPECTRUM_PRESETS,
    probe,
    read_frame,
    status_request_payload,
)

LIVE_STATUS_FRAME_HEX = (
    "00000003c2040000940000000313ffffff0001414141000500003706010a00000000000000020b00323232000300030c0041414100050004120041414100050005130032323200030006140000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000001a06080c1c001900026464641e1e1e000100000000000000000005050000000c000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000004d4a2d4c31423030313334390000000000000000000000000000000000"
)


def test_varint_single_and_multi_byte():
    assert encode_varint(5) == b"\x05"
    assert encode_varint(578) == bytes.fromhex("c204")
    assert decode_varint(BytesIO(bytes.fromhex("c204"))) == 578


def test_build_and_read_frame_roundtrip():
    raw = build_frame(CMD_P0, bytes.fromhex("0000000312ffffff"))
    frame = read_frame(BytesIO(raw))
    assert frame == Frame(flag=0, command=CMD_P0, payload=bytes.fromhex("0000000312ffffff"))


def test_status_request_payload():
    assert status_request_payload(3).hex() == "0000000312ffffff"


def test_decode_full_status_payload_from_live_frame():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    assert decoded is not None
    assert decoded["MODE"] == 1
    assert decoded["channel_1"] == 65
    assert decoded["channel_5"] == 5
    assert decoded["serial_number"] == "MJ-L1B001349"
    assert decoded["time_hex"] == "1a06080c1c00"
    assert decoded["device_time"] == "2026-06-08 12:28:00"
    assert decoded["temperature_alert"] is False
    assert decoded["password_configured"] is False
    assert "password" not in decoded


def test_decode_schedule_points_from_auto_block():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    points = decode_schedule(bytes.fromhex(decoded["auto"]))
    assert points == [
        {"time": "10:00", "channel_1": 0, "channel_2": 0, "channel_3": 0, "channel_4": 0, "channel_5": 0, "channel_6": 0},
        {"time": "11:00", "channel_1": 50, "channel_2": 50, "channel_3": 50, "channel_4": 0, "channel_5": 3, "channel_6": 0},
        {"time": "12:00", "channel_1": 65, "channel_2": 65, "channel_3": 65, "channel_4": 0, "channel_5": 5, "channel_6": 0},
        {"time": "18:00", "channel_1": 65, "channel_2": 65, "channel_3": 65, "channel_4": 0, "channel_5": 5, "channel_6": 0},
        {"time": "19:00", "channel_1": 50, "channel_2": 50, "channel_3": 50, "channel_4": 0, "channel_5": 3, "channel_6": 0},
        {"time": "20:00", "channel_1": 0, "channel_2": 0, "channel_3": 0, "channel_4": 0, "channel_5": 0, "channel_6": 0},
    ]


def test_build_control_payload_uses_full_attribute_lsb_bitmap_and_compact_values():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    assert build_control_payload(decoded, {"MODE": 1}, serial=4).hex() == "000000041100000401"
    assert build_control_payload(
        decoded,
        {"channel_1": 0, "channel_2": 0, "channel_3": 0, "channel_4": 0, "channel_5": 0, "channel_6": 0},
        serial=4,
    ).hex() == "00000004110001f8000000000000"


def test_build_control_payload_orders_values_by_schema_not_input_order():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    payload = build_control_payload(decoded, {"channel_6": 6, "MODE": 1, "channel_1": 10}, serial=4)
    assert payload.hex() == "000000041100010c010a06"


def test_encode_device_time_and_build_time_control_payload():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    device_time = encode_device_time(datetime(2026, 6, 10, 15, 42, 7))
    assert device_time.hex() == "1a060a0f2a07"
    assert build_control_payload(decoded, {"time": device_time}, serial=5).hex() == "00000005110020001a060a0f2a07"


def test_manual_channel_updates_maps_six_percentages_to_channel_updates():
    assert manual_channel_updates([65, 65, 65, 0, 5, 0]) == {
        "channel_1": 65,
        "channel_2": 65,
        "channel_3": 65,
        "channel_4": 0,
        "channel_5": 5,
        "channel_6": 0,
    }


def test_manual_channel_updates_rejects_invalid_preset_shape_and_values():
    for invalid in ([1, 2, 3], [1, 2, 3, 4, 5, 101], [1, 2, 3, 4, 5, -1]):
        try:
            manual_channel_updates(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid preset {invalid}")


def test_spectrum_preset_updates_include_apk_cct_anchors_and_named_spectra():
    assert SPECTRUM_PRESETS["12k"] == [0, 100, 0, 0, 0, 100]
    assert SPECTRUM_PRESETS["16k"] == [100, 100, 0, 80, 0, 80]
    assert SPECTRUM_PRESETS["20k"] == [100, 10, 100, 0, 100, 50]
    assert SPECTRUM_PRESETS["sky_blue"] == [20, 100, 80, 80, 80, 80]
    assert SPECTRUM_PRESETS["hawaii_purple"] == SPECTRUM_PRESETS["20k"]
    assert spectrum_preset_updates("16K") == manual_channel_updates([100, 100, 0, 80, 0, 80])
    assert spectrum_preset_updates("Hawaii Purple") == manual_channel_updates([100, 10, 100, 0, 100, 50])


def test_spectrum_preset_updates_support_intensity_scaling_and_reject_invalid_values():
    assert spectrum_preset_updates("12k", intensity=50) == manual_channel_updates([0, 50, 0, 0, 0, 50])
    for args in (("unknown", 100), ("12k", -1), ("12k", 101)):
        try:
            spectrum_preset_updates(args[0], intensity=args[1])
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid spectrum preset args {args}")


def test_infer_lighting_phase_reports_auto_daylight_for_noon_fixture():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    assert infer_lighting_phase(decoded) == "auto_daylight"


def _live_decoded():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    return decode_maxspect_status_payload(frame.payload)


def _point(time, *levels):
    if len(levels) == 1:
        levels = levels * 6
    return {"time": time, **{f"channel_{idx}": levels[idx - 1] for idx in range(1, 7)}}


def test_infer_lighting_phase_reports_lunar_when_schedule_is_dark_and_lunar_enabled():
    decoded = {**_live_decoded(), "device_time": "2026-06-09 22:00:00"}
    assert decoded["lunar_enabled"] is True
    assert infer_lighting_phase(decoded) == "auto_lunar"


def test_infer_lighting_phase_reports_off_when_dark_and_lunar_disabled():
    decoded = {**_live_decoded(), "device_time": "2026-06-09 22:00:00", "lunar_enabled": False}
    assert infer_lighting_phase(decoded) == "auto_off"
    decoded["lunar_enabled"] = None
    assert infer_lighting_phase(decoded) == "auto_off"


def test_infer_lighting_phase_reports_daylight_during_morning_ramp():
    decoded = {
        "MODE": 1,
        "device_time": "2026-06-09 10:30:00",
        "lunar_enabled": True,
        "schedule_points": [_point("10:00", 0), _point("11:00", 50), _point("20:00", 0)],
    }
    assert interpolate_schedule(decoded["schedule_points"], 10 * 60 + 30)["channel_1"] == 25
    assert infer_lighting_phase(decoded) == "auto_daylight"
    # Live fixture ramp window too (10:00 all zero -> 11:00 50/50/50/0/3/0).
    assert infer_lighting_phase({**_live_decoded(), "device_time": "2026-06-09 10:30:00"}) == "auto_daylight"
    assert infer_lighting_phase({**_live_decoded(), "device_time": "2026-06-09 10:00:00"}) == "auto_lunar"


def test_infer_lighting_phase_wraps_around_midnight():
    points = [_point("02:00", 0), _point("22:00", 60)]
    base = {"MODE": 1, "lunar_enabled": False, "schedule_points": points}
    # After the last point: ramp from 22:00 (60) toward tomorrow 02:00 (0).
    assert infer_lighting_phase({**base, "device_time": "2026-06-09 23:00:00"}) == "auto_daylight"
    # Before the first point: ramp from yesterday 22:00 toward 02:00.
    assert infer_lighting_phase({**base, "device_time": "2026-06-09 01:00:00"}) == "auto_daylight"
    assert infer_lighting_phase({**base, "device_time": "2026-06-09 12:00:00"}) == "auto_daylight"
    dark = {"MODE": 1, "lunar_enabled": False, "schedule_points": [_point("08:00", 0), _point("20:00", 0)]}
    assert infer_lighting_phase({**dark, "device_time": "2026-06-09 23:30:00"}) == "auto_off"


def test_infer_lighting_phase_keeps_manual_and_auto_fallbacks():
    assert infer_lighting_phase({}) is None
    assert infer_lighting_phase({"MODE": 0, "channel_1": 5}) == "manual_on"
    assert infer_lighting_phase({"MODE": 0, "channel_1": 0}) == "manual_off"
    assert infer_lighting_phase({"MODE": 1, "schedule_points": []}) == "auto"
    assert infer_lighting_phase({"MODE": 1, "schedule_points": [_point("10:00", 5)], "device_time": None}) == "auto"


def test_interpolate_schedule_linear_rounding_and_wrap():
    points = [_point("10:00", 0), _point("11:00", 50, 50, 50, 0, 3, 0)]
    assert interpolate_schedule([], 600) == {}
    assert interpolate_schedule([_point("10:00", 7)], 0) == {f"channel_{i}": 7 for i in range(1, 7)}
    assert interpolate_schedule(points, 600) == {f"channel_{i}": 0 for i in range(1, 7)}
    assert interpolate_schedule(points, 660) == {"channel_1": 50, "channel_2": 50, "channel_3": 50, "channel_4": 0, "channel_5": 3, "channel_6": 0}
    mid = interpolate_schedule(points, 630)
    assert mid == {"channel_1": 25, "channel_2": 25, "channel_3": 25, "channel_4": 0, "channel_5": 2, "channel_6": 0}
    # 11:00 (50) -> next day 10:00 (0): 23 hours; at 22:30 = 11.5h in -> 25.
    assert interpolate_schedule(points, 22 * 60 + 30)["channel_1"] == 25
    # Before first point: from previous day's 11:00 (50) to 10:00 (0); at 04:15 -> 17.25h/23h -> 12.5 -> 13.
    assert interpolate_schedule(points, 4 * 60 + 15)["channel_1"] == 13
    # Unsorted input is handled.
    assert interpolate_schedule(list(reversed(points)), 630) == mid


def test_decode_full_status_payload_includes_lighting_phase():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    assert decoded["lighting_phase"] == "auto_daylight"


def test_decode_other_block_extracts_probable_lunar_extension_fields():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    other = decode_other_block(bytes.fromhex(decoded["other"]))
    assert other == {
        "extension_length": 25,
        "extension_type": 0,
        "lunar_profile": 2,
        "lunar_high_channels": [100, 100, 100],
        "lunar_low_channels": [30, 30, 30],
        "lunar_enabled": True,
        "lunar_cycle_day": 12,
    }


def test_decode_full_status_payload_includes_probable_lunar_cycle_day():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    assert decoded["lunar_cycle_day"] == 12
    assert decoded["lunar_enabled"] is True


def test_apk_derived_channel_labels_are_exposed():
    assert CHANNEL_LABELS == {
        "channel_1": "Purplish Blue",
        "channel_2": "Pool Blue",
        "channel_3": "Royal Blue + Cool White",
        "channel_4": "Green",
        "channel_5": "Warm White",
        "channel_6": "Red",
    }
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    assert decoded["channel_labels"]["channel_3"] == {
        "label": "Royal Blue + Cool White",
        "short_label": "RB+CW",
        "value": 65,
    }
    assert decoded["channels_labeled_summary"] == "PB=65, Blue=65, RB+CW=65, Green=0, Warm White=5, Red=0"
    assert labeled_channels_summary(decoded, short=False) == (
        "Purplish Blue=65, Pool Blue=65, Royal Blue + Cool White=65, "
        "Green=0, Warm White=5, Red=0"
    )


def test_schedule_auto_update_accepts_255_byte_raw_auto_block():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    raw_auto = bytes.fromhex(decoded["auto"])
    assert len(raw_auto) == 255
    assert schedule_auto_update(raw_auto) == {"auto": raw_auto}
    assert build_control_payload(decoded, schedule_auto_update(raw_auto), serial=6).hex().startswith("0000000611000400")


def test_schedule_auto_update_rejects_invalid_shape():
    for invalid in (b"", b"\x37" * 254, bytes([0x37, 32]) + b"\x00" * 253):
        try:
            schedule_auto_update(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError("accepted invalid auto schedule block")


def test_lunar_other_update_preserves_unknown_bytes_and_updates_known_fields():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    original = bytes.fromhex(decoded["other"])
    updated = lunar_other_update(
        original,
        enabled=False,
        high_channels=[80, 70, 60],
        low_channels=[5, 4, 3],
        cycle_day=17,
    )["other"]
    assert len(updated) == len(original)
    assert updated[:3] == original[:3]
    assert updated[3:6] == bytes([80, 70, 60])
    assert updated[6:9] == bytes([5, 4, 3])
    assert updated[10] == 0
    assert updated[25] == 17
    assert updated[26:] == original[26:]
    decoded_other = decode_other_block(updated)
    assert decoded_other["lunar_enabled"] is False
    assert decoded_other["lunar_high_channels"] == [80, 70, 60]
    assert decoded_other["lunar_low_channels"] == [5, 4, 3]
    assert decoded_other["lunar_cycle_day"] == 17


def test_lunar_other_update_allows_partial_updates():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    original = bytes.fromhex(decoded["other"])
    updated = lunar_other_update(original, enabled=True)["other"]
    assert updated[10] == 1
    assert updated[:10] == original[:10]
    assert updated[11:] == original[11:]


def test_lunar_other_update_rejects_invalid_values():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    original = bytes.fromhex(decoded["other"])
    invalid_cases = [
        {"high_channels": [1, 2]},
        {"low_channels": [1, 2, 101]},
        {"cycle_day": -1},
        {"cycle_day": 256},
    ]
    for kwargs in invalid_cases:
        try:
            lunar_other_update(original, **kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid lunar update {kwargs}")


def test_build_control_payload_supports_other_block_updates():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    decoded = decode_maxspect_status_payload(frame.payload)
    original = bytes.fromhex(decoded["other"])
    payload = build_control_payload(decoded, lunar_other_update(original, enabled=False), serial=7)
    assert payload[:8].hex() == "0000000711004000"
    assert payload[8:] == lunar_other_update(original, enabled=False)["other"]


LIVE_AUTO_HEX = (
    "3706"
    "010a00000000000000"
    "020b00323232000300"
    "030c00414141000500"
    "041200414141000500"
    "051300323232000300"
    "061400000000000000"
).ljust(510, "0")


def test_encode_schedule_reproduces_live_auto_block_byte_for_byte():
    decoded = _live_decoded()
    live_auto = bytes.fromhex(decoded["auto"])
    assert live_auto == bytes.fromhex(LIVE_AUTO_HEX)
    assert decoded["schedule_header"] == 0x37
    assert schedule_header(live_auto) == 0x37
    assert schedule_header(b"") is None
    points = decode_schedule(live_auto)
    encoded = encode_schedule(points, header=0x37)
    assert len(encoded) == 255
    assert encoded == live_auto
    assert schedule_auto_update(encoded) == {"auto": encoded}


def test_encode_schedule_round_trips_through_decode():
    points = [
        {"time": "6:05", "channel_1": "10", "channel_2": 20.0, "channel_3": 30, "channel_4": 0, "channel_5": 100, "channel_6": " 7 "},
        _point("23:59", 1, 2, 3, 4, 5, 6),
    ]
    validated = validate_schedule_points(points)
    assert validated[0] == {"time": "06:05", "channel_1": 10, "channel_2": 20, "channel_3": 30, "channel_4": 0, "channel_5": 100, "channel_6": 7}
    for header in (0, 0x37, 255):
        block = encode_schedule(points, header=header)
        assert len(block) == 255 and block[0] == header and block[1] == 2
        assert block[2:11] == bytes([1, 6, 5, 10, 20, 30, 0, 100, 7])
        assert block[11:20] == bytes([2, 23, 59, 1, 2, 3, 4, 5, 6])
        assert not any(block[20:])
        assert decode_schedule(block) == validated
    full = [_point(f"{idx // 60:02d}:{idx % 60:02d}", idx % 101) for idx in range(0, 28 * 50, 50)]
    block = encode_schedule(full, header=1)
    assert block[1] == 28 and decode_schedule(block) == validate_schedule_points(full)


@pytest.mark.parametrize(
    "points",
    [
        [],
        [_point("10:00", 0)],
        [_point(f"{idx // 60:02d}:{idx % 60:02d}", 0) for idx in range(0, 29 * 40, 40)],
        [_point("10:00", 0), _point("10:00", 1)],
        [_point("11:00", 0), _point("10:00", 1)],
        [_point("24:00", 0), _point("23:00", 1)],
        [_point("10:60", 0), _point("11:00", 1)],
        [_point("1000", 0), _point("11:00", 1)],
        [{"time": 600, **{f"channel_{i}": 0 for i in range(1, 7)}}, _point("11:00", 1)],
        [_point("10:00", 0), {"time": "11:00", "channel_1": 1}],
        [_point("10:00", 0), _point("11:00", 101)],
        [_point("10:00", 0), _point("11:00", -1)],
        [_point("10:00", 0), _point("11:00", True)],
        [_point("10:00", 0), _point("11:00", 1.5)],
        [_point("10:00", 0), _point("11:00", "1.5")],
        [_point("10:00", 0), _point("11:00", "abc")],
        [_point("10:00", 0), _point("11:00", None)],
        [_point("10:00", 0), "11:00"],
        "10:00",
    ],
)
def test_validate_schedule_points_rejects_invalid_input(points):
    with pytest.raises(ValueError):
        validate_schedule_points(points)
    with pytest.raises(ValueError):
        encode_schedule(points, header=0x37)


def test_encode_schedule_rejects_invalid_header():
    points = [_point("10:00", 0), _point("11:00", 1)]
    for header in (-1, 256, True, "55", None):
        with pytest.raises(ValueError):
            encode_schedule(points, header=header)


def test_decode_schedule_empty_and_invalid_records(caplog):
    assert decode_schedule(bytes([0x37, 0]) + bytes(253)) == []
    block = bytearray(encode_schedule([_point("10:00", 0), _point("11:00", 5)], header=0x37))
    block[2 + 9 + 1] = 25  # second record hour invalid
    with caplog.at_level("DEBUG", logger=gagent.__name__):
        assert decode_schedule(bytes(block)) == [_point("10:00", 0)]
    assert "dropping invalid schedule record 2" in caplog.text
    with pytest.raises(ValueError, match="valid"):
        schedule_auto_update(bytes(block))


def test_schedule_auto_update_rejects_nonzero_padding():
    block = bytearray(encode_schedule([_point("10:00", 0), _point("11:00", 5)], header=0x37))
    block[254] = 1
    with pytest.raises(ValueError, match="padding"):
        schedule_auto_update(bytes(block))


def test_status_summary_is_empty_for_empty_schedule():
    frame = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX)))
    payload = bytearray(frame.payload)
    auto_offset = payload.find(bytes.fromhex("3706010a"))
    payload[auto_offset + 1 : auto_offset + 255] = bytes(254)
    decoded = decode_maxspect_status_payload(bytes(payload))
    assert decoded["schedule_points"] == []
    assert decoded["schedule_summary"] == "empty"
    assert decoded["schedule_header"] == 0x37
    assert decoded["lighting_phase"] == "auto"


# --- fake socket / stream tests -------------------------------------------------


class FakeStream:
    def __init__(self, incoming: bytes):
        self._incoming = BytesIO(incoming)
        self.written = bytearray()
        self.closed = False

    def read(self, size=-1):
        return self._incoming.read(size)

    def write(self, data):
        self.written.extend(data)
        return len(data)

    def close(self):
        self.closed = True


class FakeSocket:
    def __init__(self, incoming: bytes):
        self.stream = FakeStream(incoming)
        self.closed = False
        self.timeout = None

    def settimeout(self, value):
        self.timeout = value

    def makefile(self, *args, **kwargs):
        return self.stream

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


HANDSHAKE_OK = build_frame(CMD_HANDSHAKE_REPLY, b"\x01\x02") + build_frame(CMD_AUTH_REPLY, b"\x00")


@pytest.fixture
def fake_sockets(monkeypatch):
    scripts: list[bytes] = []
    created: list[FakeSocket] = []

    def create_connection(address, timeout=None):
        sock = FakeSocket(scripts.pop(0))
        created.append(sock)
        return sock

    monkeypatch.setattr(gagent.socket, "create_connection", create_connection)
    return scripts, created


def _live_status_frame() -> bytes:
    return bytes.fromhex(LIVE_STATUS_FRAME_HEX)


def test_probe_skips_unrelated_frames_before_status(fake_sockets):
    scripts, created = fake_sockets
    unsolicited = build_frame(CMD_P0_REPLY, bytes.fromhex("0000000914ffffff00"))
    scripts.append(HANDSHAKE_OK + unsolicited + build_frame(0x0015) + _live_status_frame())
    result = probe("192.0.2.1", timeout=1.0)
    assert result.online is True, result.error
    assert result.decoded_data["serial_number"] == "MJ-L1B001349"
    assert created[0].closed and created[0].stream.closed


def test_probe_reports_undecodable_status_as_offline(fake_sockets):
    scripts, created = fake_sockets
    short_status = build_frame(CMD_P0_REPLY, bytes.fromhex("0000000313ffffff00"))
    scripts.append(HANDSHAKE_OK + short_status)
    result = probe("192.0.2.1", timeout=1.0)
    assert result.online is False
    assert result.error == "undecodable status payload"
    assert result.decoded_data == {}
    assert result.last_command == CMD_P0_REPLY
    assert created[0].closed and created[0].stream.closed


def test_probe_closes_socket_after_handshake_failure(fake_sockets):
    scripts, created = fake_sockets
    scripts.append(build_frame(0x0099))
    result = probe("192.0.2.1", timeout=1.0)
    assert result.online is False
    assert "expected 0007" in result.error
    assert created[0].closed and created[0].stream.closed


def test_probe_closes_socket_on_eof_during_auth(fake_sockets):
    scripts, created = fake_sockets
    scripts.append(build_frame(CMD_HANDSHAKE_REPLY, b"\x01"))
    result = probe("192.0.2.1", timeout=1.0)
    assert result.online is False
    assert result.error.startswith("EOFError")
    assert created[0].closed and created[0].stream.closed


def test_control_finds_ack_after_unrelated_frame_without_pre_probe(fake_sockets):
    scripts, created = fake_sockets
    push = build_frame(CMD_P0_REPLY, read_frame(BytesIO(_live_status_frame())).payload)  # unsolicited status push
    other_ack = build_frame(CMD_P0_REPLY, (9).to_bytes(4, "big"))
    scripts.append(HANDSHAKE_OK + push + other_ack + build_frame(CMD_P0_REPLY, (4).to_bytes(4, "big")))
    scripts.append(HANDSHAKE_OK + _live_status_frame())
    result = control("192.0.2.1", {"MODE": 1}, timeout=1.0, serial=4)
    assert len(created) == 2  # control session + readback probe only
    assert result.online is True
    written = bytes(created[0].stream.written)
    assert written.endswith(build_frame(CMD_P0, bytes.fromhex("000000041100000401")))
    assert all(sock.closed and sock.stream.closed for sock in created)


def test_control_raises_when_ack_missing(fake_sockets):
    scripts, created = fake_sockets
    unrelated = build_frame(CMD_P0_REPLY, (9).to_bytes(4, "big"))
    scripts.append(HANDSHAKE_OK + unrelated * 5 + build_frame(CMD_P0_REPLY, (4).to_bytes(4, "big")))
    with pytest.raises(GAgentError, match="control ACK"):
        control("192.0.2.1", {"MODE": 1}, timeout=1.0, serial=4)
    assert len(created) == 1
    assert created[0].closed and created[0].stream.closed


def test_control_raises_on_eof_before_ack_and_closes(fake_sockets):
    scripts, created = fake_sockets
    scripts.append(HANDSHAKE_OK)
    with pytest.raises(EOFError):
        control("192.0.2.1", {"MODE": 1}, timeout=1.0)
    assert created[0].closed and created[0].stream.closed


# --- `other` extension block length (live: exactly 255 bytes, serial follows) ---

STATUS_DATA_PREFIX = 4 + 1 + 3  # SN + P0 cmd + bitmap
OTHER_OFFSET = 1 + 8 + 255 + 6 + 7 + 6  # flags, mode/channels/special, auto, display, quick, time


def _live_layout_payload() -> bytes:
    """Fixture capture re-laid-out as current firmware sends it (no pad before serial)."""

    payload = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX))).payload
    head, data = payload[:STATUS_DATA_PREFIX], payload[STATUS_DATA_PREFIX:]
    serial_at = data.find(b"MJ-", OTHER_OFFSET)
    rebuilt = data[: OTHER_OFFSET + 255] + data[serial_at:]
    rebuilt = rebuilt.ljust(567, b"\x00")
    return head + rebuilt


def test_decode_live_layout_other_is_exactly_255_bytes(caplog):
    payload = _live_layout_payload()
    assert len(payload) == 575
    assert payload[STATUS_DATA_PREFIX + OTHER_OFFSET + 255 :][:3] == b"MJ-"
    with caplog.at_level("DEBUG", logger=gagent.__name__):
        decoded = decode_maxspect_status_payload(payload)
    assert len(bytes.fromhex(decoded["other"])) == 255
    assert bytes.fromhex(decoded["other"])[0] == 25
    assert decoded["serial_number"] == "MJ-L1B001349"
    assert decoded["lunar_high_channels"] == [100, 100, 100]
    assert "fallback" not in caplog.text


def test_decode_padded_capture_uses_serial_fallback_and_trims_other(caplog):
    payload = read_frame(BytesIO(bytes.fromhex(LIVE_STATUS_FRAME_HEX))).payload
    with caplog.at_level("DEBUG", logger=gagent.__name__):
        decoded = decode_maxspect_status_payload(payload)
    assert decoded["serial_number"] == "MJ-L1B001349"
    assert len(bytes.fromhex(decoded["other"])) == 255
    assert "fallback" in caplog.text


def test_short_other_block_is_zero_padded_to_255():
    original = bytes.fromhex(decode_maxspect_status_payload(_live_layout_payload())["other"])
    short = original[:30]
    updated = lunar_other_update(short, enabled=False)["other"]
    assert len(updated) == 255
    assert updated[:10] == short[:10] and updated[10] == 0 and updated[11:30] == short[11:30]
    assert updated[30:] == b"\x00" * 225
    payload = build_control_payload({}, {"other": short}, serial=7)
    assert len(payload) == 8 + 255
    assert payload[8:] == short + b"\x00" * 225
    assert normalize_other_block(original) == original


def test_long_other_block_is_rejected():
    original = bytes.fromhex(decode_maxspect_status_payload(_live_layout_payload())["other"])
    too_long = original + b"\x00"
    with pytest.raises(ValueError, match="at most 255"):
        lunar_other_update(too_long, enabled=True)
    with pytest.raises(ValueError, match="at most 255"):
        build_control_payload({}, {"other": too_long})
    with pytest.raises(ValueError, match="too short"):
        build_control_payload({}, {"other": original[:25]})
