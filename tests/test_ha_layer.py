"""Home Assistant layer tests (coordinator, services, entities).

Requires pytest-homeassistant-custom-component (skipped otherwise) and
asyncio auto mode: ``pytest -o asyncio_mode=auto tests``. No real device is
contacted: `probe`/`control` are replaced by an in-memory fake.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError  # noqa: E402
from homeassistant.helpers.storage import Store  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402
import voluptuous as vol  # noqa: E402

import custom_components.maxspect_syna_g_local as integration  # noqa: E402
from custom_components.maxspect_syna_g_local import gagent  # noqa: E402
from custom_components.maxspect_syna_g_local.const import DOMAIN  # noqa: E402

ORIGINAL_POINTS = [
    {"time": "10:00", "channel_1": 0, "channel_2": 0, "channel_3": 0, "channel_4": 0, "channel_5": 0, "channel_6": 0},
    {"time": "11:00", "channel_1": 80, "channel_2": 80, "channel_3": 70, "channel_4": 10, "channel_5": 10, "channel_6": 5},
    {"time": "20:00", "channel_1": 80, "channel_2": 80, "channel_3": 70, "channel_4": 10, "channel_5": 10, "channel_6": 5},
    {"time": "21:00", "channel_1": 0, "channel_2": 0, "channel_3": 0, "channel_4": 0, "channel_5": 0, "channel_6": 0},
]
RECOVERY_POINTS = [
    {"time": "12:00", "channel_1": 0, "channel_2": 0, "channel_3": 0, "channel_4": 0, "channel_5": 0, "channel_6": 0},
    {"time": "12:30", "channel_1": 50, "channel_2": 50, "channel_3": 46, "channel_4": 0, "channel_5": 0, "channel_6": 0},
    {"time": "18:30", "channel_1": 50, "channel_2": 50, "channel_3": 46, "channel_4": 0, "channel_5": 0, "channel_6": 0},
    {"time": "19:00", "channel_1": 0, "channel_2": 0, "channel_3": 0, "channel_4": 0, "channel_5": 0, "channel_6": 0},
]


class FakeDevice:
    """In-memory stand-in for one controller."""

    def __init__(self, host: str, serial: str, *, header: int = 0x05, mode: int = 1, device_time: str = "2026-12-20 15:00:00") -> None:
        self.host = host
        self.serial = serial
        self.auto = gagent.encode_schedule(ORIGINAL_POINTS, header=header)
        self.mode = mode
        self.channels = [65, 65, 65, 0, 5, 0]
        self.other = bytearray(30)
        self.other[0] = 29
        self.other[3:6] = bytes([100, 100, 100])
        self.other[6:9] = bytes([30, 30, 30])
        self.device_time = device_time
        self.online = True
        self.readback_online = True
        self.corrupt_auto_writes = False
        self.ignore_mode_writes = False
        self.writes: list[dict[str, Any]] = []
        self.probes = 0
        self._active = 0
        self.max_active = 0
        self._guard = threading.Lock()

    def decoded(self) -> dict[str, Any]:
        points = gagent.decode_schedule(self.auto)
        data: dict[str, Any] = {
            "MODE": self.mode,
            **{f"channel_{idx}": value for idx, value in enumerate(self.channels, start=1)},
            "auto": self.auto.hex(),
            "schedule_points": points,
            "schedule_summary": "; ".join(p["time"] for p in points) or "unknown",
            "schedule_header": self.auto[0] if self.auto else None,
            "device_time": self.device_time,
            "other": bytes(self.other).hex(),
            "lunar_high_channels": list(self.other[3:6]),
            "lunar_low_channels": list(self.other[6:9]),
            "lunar_enabled": bool(self.other[10]),
            "serial_number": self.serial,
        }
        data["lighting_phase"] = gagent.infer_lighting_phase(data)
        return data

    def _enter(self) -> None:
        with self._guard:
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        time.sleep(0.02)

    def _exit(self) -> None:
        with self._guard:
            self._active -= 1

    def probe(self, host: str, port: int = 12416, timeout: float = 5.0) -> gagent.ProbeResult:
        self._enter()
        try:
            self.probes += 1
            if not self.online:
                return gagent.ProbeResult(host=host, port=port, online=False, error="TimeoutError: timed out")
            return gagent.ProbeResult(host=host, port=port, online=True, decoded_data=self.decoded())
        finally:
            self._exit()

    def control(self, host: str, updates: dict[str, Any], port: int = 12416, timeout: float = 5.0, serial: int = 4) -> gagent.ProbeResult:
        self._enter()
        try:
            if not self.online:
                raise gagent.GAgentError("device is offline")
            self.writes.append(dict(updates))
            for key, value in updates.items():
                if key == "MODE" and not self.ignore_mode_writes:
                    self.mode = value
                elif key.startswith("channel_"):
                    self.channels[int(key[-1]) - 1] = value
                    self.mode = 0
                elif key == "auto":
                    block = bytearray(value)
                    if self.corrupt_auto_writes:
                        block[2 + 3] = (block[2 + 3] + 1) % 100  # first point channel_1
                    self.auto = bytes(block)
                elif key == "other":
                    self.other = bytearray(value)
        finally:
            self._exit()
        if not self.readback_online:
            return gagent.ProbeResult(host=host, port=port, online=False, error="readback failed")
        return self.probe(host, port, timeout)


class FakeNetwork:
    def __init__(self, *devices: FakeDevice) -> None:
        self.devices = {device.host: device for device in devices}

    def probe(self, host, port=12416, timeout=5.0):
        return self.devices[host].probe(host, port, timeout)

    def control(self, host, updates, port=12416, timeout=5.0, serial=4):
        return self.devices[host].control(host, updates, port, timeout, serial)


@pytest.fixture
def network(monkeypatch):
    net = FakeNetwork(FakeDevice("10.0.0.1", "MJ-AAAA00001"), FakeDevice("10.0.0.2", "MJ-BBBB00002"))
    monkeypatch.setattr(integration, "probe", net.probe)
    monkeypatch.setattr(integration, "control", net.control)
    return net


async def _make_coordinators(hass, network, names=("Light 1", "Light 2")):
    entry = MockConfigEntry(domain=DOMAIN, data={"host": "10.0.0.1"})
    entry.add_to_hass(hass)
    shared = integration._shared(hass)
    coordinators = []
    for name, host in zip(names, network.devices, strict=False):
        coordinator = integration.MaxspectCoordinator(
            hass, name, host, 12416, shared["store"], config_entry=entry, store_lock=shared["store_lock"]
        )
        await coordinator.async_refresh()
        coordinators.append(coordinator)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinators
    integration._async_register_services(hass)
    return coordinators


async def test_poll_failure_tolerance(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    device = network.devices["10.0.0.1"]
    good = coordinator.data
    assert good.online and coordinator.last_update_success
    device.online = False
    for _ in range(2):
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.data is good
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    device.online = True
    await coordinator.async_refresh()
    assert coordinator.last_update_success and coordinator.data is not good


async def test_first_refresh_offline_fails(hass, network):
    network.devices["10.0.0.1"].online = False
    (coordinator, _) = await _make_coordinators(hass, network)
    assert not coordinator.last_update_success


async def test_all_device_io_is_serialized(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    device = network.devices["10.0.0.1"]
    device.max_active = 0
    await asyncio.gather(
        coordinator.async_refresh(),
        coordinator.async_write({"MODE": 0}),
        coordinator.async_backup_schedule(),
        coordinator.async_apply_lunar_config(enabled=True),
        coordinator.async_resume_auto(),
    )
    assert device.max_active == 1


@pytest.mark.parametrize("expected_lingering_timers", [True])  # debounced refresh it schedules
async def test_offline_readback_keeps_previous_data(hass, network, expected_lingering_timers):
    (coordinator, _) = await _make_coordinators(hass, network)
    before = coordinator.data
    device = network.devices["10.0.0.1"]
    device.readback_online = False
    probes = device.probes
    await coordinator.async_write({"MODE": 0})
    assert coordinator.data is before
    await hass.async_block_till_done()
    assert device.probes > probes  # a refresh was scheduled and ran
    assert coordinator.data.decoded_data["MODE"] == 0


async def test_write_failure_is_home_assistant_error(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    network.devices["10.0.0.1"].online = False
    with pytest.raises(HomeAssistantError):
        await coordinator.async_write({"MODE": 1})
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_channel("channel_9", 5)


async def test_resume_auto_skips_when_already_auto(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    device = network.devices["10.0.0.1"]
    await coordinator.async_resume_auto(force=False)
    assert device.writes == []
    await coordinator.async_resume_auto(force=True)
    assert device.writes == [{"MODE": 1}]
    device.mode = 0
    await coordinator.async_refresh()
    await coordinator.async_resume_auto(force=False)
    assert device.writes[-1] == {"MODE": 1}


async def test_backup_history_keyed_by_serial(hass, network, hass_storage):
    (coordinator, _) = await _make_coordinators(hass, network)
    for idx in range(12):
        await coordinator.async_backup_schedule(label=f"b{idx}")
    backups = await coordinator.async_list_backups()
    assert len(backups) == 10
    assert [b["label"] for b in backups[:2]] == ["b11", "b10"]
    first = backups[0]
    assert first["serial_number"] == "MJ-AAAA00001"
    assert first["host"] == "10.0.0.1"
    assert first["header"] == 0x05
    assert first["points"] == ORIGINAL_POINTS
    for field in ("backed_up_at", "auto", "summary"):
        assert first[field]
    stored = hass_storage[integration.SCHEDULE_BACKUPS_STORAGE_KEY]["data"]
    assert list(stored["devices"]) == ["MJ-AAAA00001"]


async def test_legacy_backup_store_is_migrated(hass, network, hass_storage):
    legacy_auto = gagent.encode_schedule(ORIGINAL_POINTS, header=0x05).hex()
    hass_storage[integration.SCHEDULE_BACKUPS_STORAGE_KEY] = {
        "version": 1,
        "key": integration.SCHEDULE_BACKUPS_STORAGE_KEY,
        "data": {
            "10.0.0.1": {
                "host": "10.0.0.1",
                "device_name": "Light 1",
                "serial_number": "MJ-AAAA00001",
                "backed_up_at": "2026-06-01T00:00:00+00:00",
                "auto": legacy_auto,
                "points": ORIGINAL_POINTS,
                "summary": "legacy",
            }
        },
    }
    (coordinator, _) = await _make_coordinators(hass, network)
    backups = await coordinator.async_list_backups()
    assert len(backups) == 1 and backups[0]["summary"] == "legacy" and backups[0]["header"] == 0x05
    await coordinator.async_backup_schedule(label="new")
    backups = await coordinator.async_list_backups()
    assert [b["label"] for b in backups] == ["new", None]


async def test_restore_checks_serial_and_index(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    device = network.devices["10.0.0.1"]
    await coordinator.async_backup_schedule(label="original")
    device.auto = gagent.encode_schedule(RECOVERY_POINTS, header=0x05)
    await coordinator.async_backup_schedule(label="recovery")
    await coordinator.async_restore_schedule(index=1)
    assert gagent.decode_schedule(device.auto) == ORIGINAL_POINTS
    with pytest.raises(ServiceValidationError):
        await coordinator.async_restore_schedule(index=5)
    device.serial = "MJ-OTHER0009"  # same host, different controller -> backup keyed by host fallback absent
    with pytest.raises(ServiceValidationError):
        await coordinator.async_restore_schedule()


async def test_restore_serial_mismatch_refused(hass, network, hass_storage):
    (coordinator, _) = await _make_coordinators(hass, network)
    auto = gagent.encode_schedule(RECOVERY_POINTS, header=0x05).hex()
    store = integration._shared(hass)["store"]
    await store.async_save(
        {"format": 2, "devices": {"MJ-AAAA00001": [{"auto": auto, "serial_number": "MJ-ZZZZ99999", "host": "10.0.0.1"}]}}
    )
    with pytest.raises(HomeAssistantError, match="does not match"):
        await coordinator.async_restore_schedule()
    assert network.devices["10.0.0.1"].writes == []


async def test_restore_service_skips_devices_without_backup(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    await coordinator.async_backup_schedule()
    await hass.services.async_call(DOMAIN, "restore_schedule", {}, blocking=True)
    assert network.devices["10.0.0.1"].writes and not network.devices["10.0.0.2"].writes
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "restore_schedule", {"device": "Light 2"}, blocking=True)


async def test_backup_service_label(hass, network):
    (coordinator, second) = await _make_coordinators(hass, network)
    await hass.services.async_call(DOMAIN, "backup_schedule", {"label": "manual"}, blocking=True)
    assert (await coordinator.async_list_backups())[0]["label"] == "manual"
    assert (await second.async_list_backups())[0]["serial_number"] == "MJ-BBBB00002"


async def test_apply_schedule_writes_verifies_and_resumes(hass, network):
    (coordinator, second) = await _make_coordinators(hass, network)
    device = network.devices["10.0.0.1"]
    device.mode = 0
    await coordinator.async_refresh()
    response = await hass.services.async_call(
        DOMAIN, "apply_schedule", {"device": "Light 1", "points": RECOVERY_POINTS}, blocking=True, return_response=True
    )
    assert gagent.decode_schedule(device.auto) == RECOVERY_POINTS
    assert device.auto[0] == 0x05  # header preserved from live block
    assert device.writes == [{"auto": gagent.encode_schedule(RECOVERY_POINTS, header=0x05)}, {"MODE": 1}]
    assert device.mode == 1
    result = response["results"][0]
    assert result["device"] == "Light 1" and result["verified"] and result["resumed_auto"] and result["mode"] == 1
    backups = await coordinator.async_list_backups()
    assert backups[0]["label"] == "pre-apply_schedule" and backups[0]["points"] == ORIGINAL_POINTS
    assert coordinator.data.decoded_data["schedule_points"] == RECOVERY_POINTS
    assert network.devices["10.0.0.2"].writes == []


async def test_apply_schedule_options_and_no_response(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    device = network.devices["10.0.0.1"]
    device.mode = 0
    await coordinator.async_refresh()
    await hass.services.async_call(
        DOMAIN,
        "apply_schedule",
        {"device": "10.0.0.1", "points": RECOVERY_POINTS, "backup_first": False, "resume_auto": False},
        blocking=True,
    )
    assert len(device.writes) == 1 and device.mode == 0
    assert await coordinator.async_list_backups() == []


async def test_apply_schedule_mismatch_stops_before_next_device(hass, network):
    await _make_coordinators(hass, network)
    network.devices["10.0.0.1"].corrupt_auto_writes = True
    with pytest.raises(HomeAssistantError, match="Light 1"):
        await hass.services.async_call(DOMAIN, "apply_schedule", {"points": RECOVERY_POINTS}, blocking=True)
    assert network.devices["10.0.0.2"].writes == []
    assert all("MODE" not in w for w in network.devices["10.0.0.1"].writes)


async def test_apply_schedule_all_devices_sequential(hass, network):
    await _make_coordinators(hass, network)
    response = await hass.services.async_call(
        DOMAIN, "apply_schedule", {"points": RECOVERY_POINTS}, blocking=True, return_response=True
    )
    assert [r["device"] for r in response["results"]] == ["Light 1", "Light 2"]
    for device in network.devices.values():
        assert gagent.decode_schedule(device.auto) == RECOVERY_POINTS


async def test_apply_schedule_mode_not_verified(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    device = network.devices["10.0.0.1"]
    device.mode = 0
    device.ignore_mode_writes = True
    await coordinator.async_refresh()
    with pytest.raises(HomeAssistantError, match="MODE=1"):
        await coordinator.async_apply_schedule(gagent.validate_schedule_points(RECOVERY_POINTS))


@pytest.mark.parametrize(
    "points",
    [
        [RECOVERY_POINTS[0]],
        [RECOVERY_POINTS[1], RECOVERY_POINTS[0]],
        [{**RECOVERY_POINTS[0], "channel_1": 101}, RECOVERY_POINTS[1]],
        [{"time": "25:00"}, RECOVERY_POINTS[1]],
    ],
)
async def test_apply_schedule_rejects_bad_points_before_io(hass, network, points):
    await _make_coordinators(hass, network)
    before = {host: device.probes for host, device in network.devices.items()}
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "apply_schedule", {"points": points}, blocking=True)
    assert {host: device.probes for host, device in network.devices.items()} == before
    assert all(not device.writes for device in network.devices.values())


async def test_apply_schedule_unknown_device(hass, network):
    await _make_coordinators(hass, network)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "apply_schedule", {"device": "nope", "points": RECOVERY_POINTS}, blocking=True)


async def test_apply_schedule_refuses_without_header(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    network.devices["10.0.0.1"].auto = b""
    with pytest.raises(HomeAssistantError, match="header"):
        await coordinator.async_apply_schedule(gagent.validate_schedule_points(RECOVERY_POINTS))
    assert network.devices["10.0.0.1"].writes == []


async def test_lunar_number_patch_uses_fresh_state(hass, network):
    (coordinator, _) = await _make_coordinators(hass, network)
    device = network.devices["10.0.0.1"]
    device.other[3:6] = bytes([90, 91, 92])  # changed behind HA's back (phone app)
    await coordinator.async_apply_lunar_config(high_channel_patch=(1, 50))
    assert list(device.other[3:6]) == [90, 50, 92]


async def test_services_registered_once_and_spectrum_validated(hass, network):
    await _make_coordinators(hass, network)
    integration._async_register_services(hass)  # second entry / reload must not fail
    for name in ("apply_manual_preset", "backup_schedule", "restore_schedule", "apply_lunar_config", "apply_spectrum_preset", "apply_schedule"):
        assert hass.services.has_service(DOMAIN, name)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, "apply_spectrum_preset", {"preset": "nope"}, blocking=True)
    await hass.services.async_call(DOMAIN, "apply_spectrum_preset", {"device": "Light 1", "preset": "16k"}, blocking=True)
    assert network.devices["10.0.0.1"].channels == gagent.SPECTRUM_PRESETS["16k"]


async def test_gather_errors_are_combined(hass, network):
    await _make_coordinators(hass, network)
    network.devices["10.0.0.1"].online = False
    network.devices["10.0.0.2"].online = False
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "apply_manual_preset", {f"channel_{i}": 1 for i in range(1, 7)}, blocking=True)
    assert "Light 1" in str(err.value) and "Light 2" in str(err.value)


def test_value_source_and_scheduled_output():
    decoded = {"MODE": 1, "device_time": "2026-12-20 12:15:00", "schedule_points": RECOVERY_POINTS}
    assert integration.value_source(decoded) == "manual_setpoint_not_live"
    assert integration.value_source({"MODE": 0}) == "live_manual_output"
    assert integration.value_source({}) is None
    output = integration.scheduled_output(decoded)
    assert output == {"channel_1": 25, "channel_2": 25, "channel_3": 23, "channel_4": 0, "channel_5": 0, "channel_6": 0}
    decoded["device_time"] = "2026-12-20 15:00:00"
    assert integration.channels_summary(integration.scheduled_output(decoded)) == (
        "PB=50, Blue=50, RB+CW=46, Green=0, Warm White=0, Red=0"
    )
    assert integration.scheduled_output({"schedule_points": RECOVERY_POINTS}) is None


async def test_entities_expose_value_source_and_scheduled_output(hass, network):
    from custom_components.maxspect_syna_g_local.light import MaxspectSynaGLight
    from custom_components.maxspect_syna_g_local.number import NUMBERS, MaxspectControlNumber
    from custom_components.maxspect_syna_g_local.sensor import SENSORS, MaxspectDiagnosticSensor

    (coordinator, _) = await _make_coordinators(hass, network)
    light = MaxspectSynaGLight(coordinator)
    assert light.unique_id == "10.0.0.1_light"
    attrs = light.extra_state_attributes
    assert attrs["value_source"] == "manual_setpoint_not_live"
    assert attrs["scheduled_output"]["channel_1"] == 80

    sensors = {d.key: MaxspectDiagnosticSensor(coordinator, d) for d in SENSORS}
    scheduled = sensors["scheduled_output"]
    assert scheduled.unique_id == "10.0.0.1_scheduled_output"
    assert scheduled.native_value == "PB=80, Blue=80, RB+CW=70, Green=10, Warm White=10, Red=5"
    assert scheduled.extra_state_attributes["channel_3"] == 70
    assert sensors["channel_1"].unique_id == "10.0.0.1_channel_1"
    assert sensors["channel_1"].native_value == 65
    assert sensors["channel_1"].extra_state_attributes == {"value_source": "manual_setpoint_not_live"}
    assert sensors["schedule"].extra_state_attributes["points"] == ORIGINAL_POINTS

    numbers = {d.key: MaxspectControlNumber(coordinator, d) for d in NUMBERS}
    assert numbers["channel_1_manual_level"].extra_state_attributes == {"value_source": "manual_setpoint_not_live"}
    assert numbers["lunar_high_1"].extra_state_attributes is None

    network.devices["10.0.0.1"].device_time = "2026-12-20 22:00:00"
    network.devices["10.0.0.1"].other[10] = 0
    await coordinator.async_refresh()
    phase = sensors["lighting_phase"]
    assert phase.native_value == "auto_off"  # lunar disabled, between all-zero points
    assert phase.icon == "mdi:lightbulb-off-outline"


async def test_light_turn_on_skips_when_auto(hass, network):
    from custom_components.maxspect_syna_g_local.light import MaxspectSynaGLight

    (coordinator, _) = await _make_coordinators(hass, network)
    light = MaxspectSynaGLight(coordinator)
    await light.async_turn_on()
    assert network.devices["10.0.0.1"].writes == []


async def test_select_sticky_option_cleared(hass, network):
    from custom_components.maxspect_syna_g_local.select import MaxspectSpectrumPresetSelect

    (coordinator, _) = await _make_coordinators(hass, network)
    select = MaxspectSpectrumPresetSelect(coordinator)
    select.async_write_ha_state = lambda: None
    await select.async_select_option("Cyan Actinic")
    assert select.current_option == "Cyan Actinic"  # sticky even though 16K has identical values
    select._handle_coordinator_update()
    assert select.current_option == "Cyan Actinic"
    await coordinator.async_set_channel("channel_1", 10)
    select._handle_coordinator_update()
    assert select.current_option == "Custom/manual"


async def test_full_setup_reload_keeps_entities_and_services(hass, network, enable_custom_integrations):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"devices": [{"host": "10.0.0.1", "name": "Light 1"}, {"host": "10.0.0.2", "name": "Light 2"}]},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for entity_id in (
        "light.light_1",
        "sensor.light_1_scheduled_output",
        "sensor.light_1_purplish_blue_channel",
        "number.light_1_purplish_blue_channel",
        "select.light_1_spectrum_preset",
        "button.light_1_resume_automatic_schedule",
    ):
        assert hass.states.get(entity_id) is not None, entity_id
    state = hass.states.get("sensor.light_1_purplish_blue_channel")
    assert state.attributes["value_source"] == "manual_setpoint_not_live"
    assert hass.states.get("light.light_1").attributes["scheduled_output"]["channel_1"] == 80
    coordinator = hass.data[DOMAIN][entry.entry_id][0]
    if integration._COORDINATOR_ACCEPTS_CONFIG_ENTRY:
        assert coordinator.config_entry is entry

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call(
        DOMAIN, "apply_schedule", {"device": "Light 2", "points": RECOVERY_POINTS}, blocking=True
    )
    assert gagent.decode_schedule(network.devices["10.0.0.2"].auto) == RECOVERY_POINTS
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.light_1_resume_automatic_schedule"}, blocking=True
    )
    assert network.devices["10.0.0.1"].writes == [{"MODE": 1}]
    await hass.services.async_call("light", "turn_on", {"entity_id": "light.light_1"}, blocking=True)
    assert network.devices["10.0.0.1"].writes == [{"MODE": 1}]  # already auto -> skipped
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
