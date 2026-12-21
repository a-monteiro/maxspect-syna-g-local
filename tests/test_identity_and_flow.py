"""Serial-based identity migration and config flow tests."""

from __future__ import annotations

import logging

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant import config_entries  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402
import voluptuous as vol  # noqa: E402

import custom_components.maxspect_syna_g_local as integration  # noqa: E402
from custom_components.maxspect_syna_g_local import config_flow, gagent  # noqa: E402
from custom_components.maxspect_syna_g_local.const import DOMAIN  # noqa: E402

from .test_ha_layer import FakeDevice, FakeNetwork  # noqa: E402

SERIAL_1 = "MJ-L1B001349"
SERIAL_2 = "MJ-L1B001248"
HOST_1 = "192.0.2.86"
HOST_2 = "192.0.2.87"

# Legacy (v0.11) host-keyed registry entries with the production entity_ids.
LEGACY_ENTITIES = [
    ("light", "light", "aquarium_light_1"),
    ("sensor", "schedule", "aquarium_light_1_schedule"),
    ("button", "sync_device_time", "aquarium_light_1_sync_device_time"),
    ("switch", "lunar_enabled_switch", "aquarium_light_1_lunar_enabled"),
]


@pytest.fixture
def network(monkeypatch):
    net = FakeNetwork(FakeDevice(HOST_1, SERIAL_1), FakeDevice(HOST_2, SERIAL_2))
    monkeypatch.setattr(integration, "probe", net.probe)
    monkeypatch.setattr(integration, "control", net.control)
    monkeypatch.setattr(config_flow, "probe", net.probe)
    return net


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    return None


def _entry(devices=None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Aquarium lights",
        data={
            "devices": devices
            or [
                {"name": "Aquarium Light 1", "host": HOST_1, "port": 12416},
                {"name": "Aquarium Light 2", "host": HOST_2, "port": 12416},
            ]
        },
    )


def _seed_legacy_registry(hass, entry, host=HOST_1, prefix="aquarium_light_1"):
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, host)}, name="Aquarium Light 1"
    )
    dev_reg.async_update_device(device.id, area_id="living_room")
    ids = {}
    for domain, key, object_id in LEGACY_ENTITIES:
        object_id = object_id.replace("aquarium_light_1", prefix)
        reg = ent_reg.async_get_or_create(
            domain,
            DOMAIN,
            f"{host}_{key}",
            suggested_object_id=object_id,
            config_entry=entry,
            device_id=device.id,
        )
        assert reg.entity_id == f"{domain}.{object_id}"
        ids[reg.entity_id] = key
    ent_reg.async_update_entity("light.aquarium_light_1", name="Reef light", area_id="sump")
    return device, ids


def _entity_snapshot(hass, entry):
    ent_reg = er.async_get(hass)
    return {e.entity_id: e.unique_id for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)}


async def _setup(hass, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# Identity migration
# ---------------------------------------------------------------------------


async def test_legacy_host_ids_migrate_to_serial_and_keep_entity_ids(hass, network):
    entry = _entry()
    entry.add_to_hass(hass)
    device, ids = _seed_legacy_registry(hass, entry)

    await _setup(hass, entry)
    ent_reg = er.async_get(hass)
    for entity_id, key in ids.items():
        reg = ent_reg.async_get(entity_id)
        assert reg.unique_id == f"{SERIAL_1}_{key}", entity_id
        assert reg.device_id == device.id
        assert hass.states.get(entity_id) is not None, entity_id
    light = ent_reg.async_get("light.aquarium_light_1")
    assert light.name == "Reef light" and light.area_id == "sump"
    assert hass.states.get("light.aquarium_light_1").name == "Reef light"

    dev_reg = dr.async_get(hass)
    migrated = dev_reg.async_get(device.id)
    assert migrated.identifiers == {(DOMAIN, SERIAL_1)}
    assert migrated.area_id == "living_room"
    assert migrated.serial_number == SERIAL_1
    assert dev_reg.async_get_device_by_identifier((DOMAIN, HOST_1), entry.entry_id) is None
    light_2 = dev_reg.async_get_device_by_identifier((DOMAIN, SERIAL_2), entry.entry_id)
    assert light_2 is not None
    assert len(dr.async_entries_for_config_entry(dev_reg, entry.entry_id)) == 2

    # No host-based leftovers, no duplicated (_2) entities.
    snapshot = _entity_snapshot(hass, entry)
    assert not [uid for uid in snapshot.values() if uid.startswith(("192.168.", "10."))]
    assert not [eid for eid in snapshot if eid.endswith("_2") and "light_1" in eid]
    assert [d["serial"] for d in entry.data["devices"]] == [SERIAL_1, SERIAL_2]

    # Second setup (reload) is a no-op for the registries.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _entity_snapshot(hass, entry) == snapshot
    assert dev_reg.async_get(device.id).identifiers == {(DOMAIN, SERIAL_1)}
    assert len(dr.async_entries_for_config_entry(dev_reg, entry.entry_id)) == 2


async def test_ip_change_keeps_same_entities(hass, network):
    entry = _entry()
    entry.add_to_hass(hass)
    _seed_legacy_registry(hass, entry)
    await _setup(hass, entry)
    snapshot = _entity_snapshot(hass, entry)
    dev_reg = dr.async_get(hass)
    devices_before = {d.id for d in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)}

    # DHCP moved light 1 to a new address; same serial answers there.
    moved = network.devices.pop(HOST_1)
    moved.host = "192.0.2.90"
    network.devices["192.0.2.90"] = moved
    data_devices = [dict(d) for d in entry.data["devices"]]
    data_devices[0]["host"] = "192.0.2.90"
    hass.config_entries.async_update_entry(entry, data={**entry.data, "devices": data_devices})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _entity_snapshot(hass, entry) == snapshot
    assert {d.id for d in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)} == devices_before
    assert hass.states.get("light.aquarium_light_1") is not None
    coordinator = hass.data[DOMAIN][entry.entry_id][0]
    assert coordinator.host == "192.0.2.90" and coordinator.identity == SERIAL_1


async def test_unknown_serial_falls_back_to_host_ids(hass, network, caplog):
    network.devices[HOST_1].serial = ""
    entry = _entry()
    entry.add_to_hass(hass)
    _seed_legacy_registry(hass, entry)
    with caplog.at_level(logging.WARNING):
        await _setup(hass, entry)
    assert "serial unknown" in caplog.text
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get("light.aquarium_light_1").unique_id == f"{HOST_1}_light"
    assert hass.states.get("light.aquarium_light_1") is not None
    assert "serial" not in entry.data["devices"][0]
    assert entry.data["devices"][1]["serial"] == SERIAL_2

    # Serial shows up on a later start: migrates then.
    network.devices[HOST_1].serial = SERIAL_1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert ent_reg.async_get("light.aquarium_light_1").unique_id == f"{SERIAL_1}_light"


async def test_stored_serial_used_when_live_serial_missing(hass, network, caplog):
    entry = _entry()
    entry.add_to_hass(hass)
    _seed_legacy_registry(hass, entry)
    await _setup(hass, entry)
    snapshot = _entity_snapshot(hass, entry)

    network.devices[HOST_1].serial = ""
    with caplog.at_level(logging.WARNING):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert "using stored serial" in caplog.text
    assert _entity_snapshot(hass, entry) == snapshot


async def test_migration_collision_is_skipped(hass, network, caplog):
    entry = _entry()
    entry.add_to_hass(hass)
    _seed_legacy_registry(hass, entry)
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("light", DOMAIN, f"{SERIAL_1}_light", suggested_object_id="squatter", config_entry=entry)
    with caplog.at_level(logging.WARNING):
        await _setup(hass, entry)
    assert "already belongs to light.squatter" in caplog.text
    assert ent_reg.async_get("light.aquarium_light_1").unique_id == f"{HOST_1}_light"
    assert ent_reg.async_get("light.squatter").unique_id == f"{SERIAL_1}_light"
    # Other entities still migrated.
    assert ent_reg.async_get("sensor.aquarium_light_1_schedule").unique_id == f"{SERIAL_1}_schedule"


async def test_duplicate_serial_in_entry_uses_host_for_second(hass, network, caplog):
    network.devices[HOST_2].serial = SERIAL_1
    entry = _entry()
    entry.add_to_hass(hass)
    with caplog.at_level(logging.WARNING):
        await _setup(hass, entry)
    assert "already used by another configured device" in caplog.text
    coordinators = hass.data[DOMAIN][entry.entry_id]
    assert [c.identity for c in coordinators] == [SERIAL_1, HOST_2]


def test_valid_serial():
    assert integration.valid_serial(" MJ-L1B001349 ") == "MJ-L1B001349"
    for bad in (None, "", "MJ", "MJ-\x00\x01garbage", 12, "x" * 40):
        assert integration.valid_serial(bad) is None


# ---------------------------------------------------------------------------
# Config flow
# ---------------------------------------------------------------------------


async def _start_user_flow(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    return result


async def test_user_flow_creates_entry_with_two_devices(hass, network):
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Aquarium Light 1", "host": HOST_1, "port": 12416}
    )
    assert result["step_id"] == "add_another"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"add_another": True})
    assert result["step_id"] == "extra_device"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Aquarium Light 2", "host": HOST_2}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"add_another": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Maxspect Syna-G Local"
    assert result["data"]["devices"] == [
        {"name": "Aquarium Light 1", "host": HOST_1, "port": 12416, "serial": SERIAL_1},
        {"name": "Aquarium Light 2", "host": HOST_2, "port": 12416, "serial": SERIAL_2},
    ]
    assert result["result"].unique_id == SERIAL_1
    await hass.async_block_till_done()


async def test_user_flow_cannot_connect_then_retry(hass, network):
    network.devices[HOST_1].online = False
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Aquarium Light 1", "host": HOST_1, "port": 12416}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user" and result["errors"] == {"base": "cannot_connect"}
    network.devices[HOST_1].online = True
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Aquarium Light 1", "host": HOST_1, "port": 12416}
    )
    assert result["step_id"] == "add_another"


async def test_extra_device_cannot_connect_and_duplicate_in_flow(hass, network):
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "L1", "host": HOST_1})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"add_another": True})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "Again", "host": HOST_1})
    assert result["step_id"] == "extra_device" and result["errors"] == {"base": "duplicate_host"}
    network.devices[HOST_2].online = False
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "L2", "host": HOST_2})
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize("port", [0, 65536, -1])
async def test_user_flow_rejects_invalid_port(hass, network, port):
    result = await _start_user_flow(hass)
    with pytest.raises(vol.Invalid):
        await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "L1", "host": HOST_1, "port": port})


async def test_user_flow_aborts_for_already_configured_host(hass, network):
    _entry().add_to_hass(hass)
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "Dup", "host": HOST_2})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_extra_device_aborts_for_already_configured_host(hass, network):
    network.devices["10.9.9.9"] = FakeDevice("10.9.9.9", "MJ-NEW0000001")
    _entry().add_to_hass(hass)
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "New", "host": "10.9.9.9"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"add_another": True})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "Dup", "host": HOST_1})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_user_flow_aborts_on_duplicate_serial_unique_id(hass, network):
    MockConfigEntry(domain=DOMAIN, unique_id=SERIAL_1, data={"devices": [{"host": "10.1.1.1"}]}).add_to_hass(hass)
    result = await _start_user_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"name": "L1", "host": HOST_1})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def _setup_migrated_entry(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    _seed_legacy_registry(hass, entry)
    await _setup(hass, entry)
    return entry


async def test_reconfigure_changes_host_and_reloads(hass, network):
    entry = await _setup_migrated_entry(hass)
    snapshot = _entity_snapshot(hass, entry)
    moved = network.devices.pop(HOST_1)
    network.devices["192.0.2.90"] = moved

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"device": "0"})
    assert result["step_id"] == "reconfigure_device"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.90", "port": 12416}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert entry.data["devices"][0]["host"] == "192.0.2.90"
    assert entry.data["devices"][0]["serial"] == SERIAL_1
    assert entry.data["devices"][1]["host"] == HOST_2
    coordinator = hass.data[DOMAIN][entry.entry_id][0]
    assert coordinator.host == "192.0.2.90"
    assert _entity_snapshot(hass, entry) == snapshot
    assert hass.states.get("light.aquarium_light_1").state != "unavailable"


async def test_reconfigure_errors_and_retry(hass, network):
    entry = await _setup_migrated_entry(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"device": "0"})
    flow_id = result["flow_id"]

    # Host of the other configured light.
    result = await hass.config_entries.flow.async_configure(flow_id, {"host": HOST_2, "port": 12416})
    assert result["errors"] == {"base": "already_configured"}
    # Offline address.
    network.devices["192.168.2.91"] = FakeDevice("192.168.2.91", SERIAL_1)
    network.devices["192.168.2.91"].online = False
    result = await hass.config_entries.flow.async_configure(flow_id, {"host": "192.168.2.91", "port": 12416})
    assert result["errors"] == {"base": "cannot_connect"}
    # A different controller answers.
    network.devices["192.168.2.92"] = FakeDevice("192.168.2.92", "MJ-OTHER00001")
    result = await hass.config_entries.flow.async_configure(flow_id, {"host": "192.168.2.92", "port": 12416})
    assert result["errors"] == {"base": "wrong_device"}
    # Invalid port.
    with pytest.raises(vol.Invalid):
        await hass.config_entries.flow.async_configure(flow_id, {"host": "192.168.2.91", "port": 70000})
    # Retry succeeds.
    network.devices["192.168.2.91"].online = True
    result = await hass.config_entries.flow.async_configure(flow_id, {"host": "192.168.2.91", "port": 12416})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.data["devices"][0]["host"] == "192.168.2.91"


async def test_reconfigure_moves_host_based_ids_when_serial_unknown(hass, network):
    network.devices[HOST_1].serial = ""
    entry = _entry()
    entry.add_to_hass(hass)
    _seed_legacy_registry(hass, entry)
    await _setup(hass, entry)
    assert er.async_get(hass).async_get("light.aquarium_light_1").unique_id == f"{HOST_1}_light"
    moved = network.devices.pop(HOST_1)
    network.devices["192.168.2.95"] = moved

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"device": "0"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": "192.168.2.95"})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    ent_reg = er.async_get(hass)
    assert ent_reg.async_get("light.aquarium_light_1").unique_id == "192.168.2.95_light"
    assert ent_reg.async_get("sensor.aquarium_light_1_schedule").unique_id == "192.168.2.95_schedule"
    assert dr.async_get(hass).async_get_device_by_identifier((DOMAIN, "192.168.2.95"), entry.entry_id) is not None
    assert not [eid for eid in _entity_snapshot(hass, entry) if eid.startswith("light.aquarium_light_1_")]


async def test_reconfigure_single_device_entry_skips_picker(hass, network):
    entry = _entry([{"name": "Solo", "host": HOST_2, "port": 12416}])
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure_device"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"host": HOST_2, "port": 12416})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()


def test_translations_cover_flow_keys():
    import json
    from pathlib import Path

    path = Path(gagent.__file__).parent / "translations" / "en.json"
    strings = json.loads(path.read_text())["config"]
    assert {"cannot_connect", "duplicate_host", "already_configured", "wrong_device"} <= set(strings["error"])
    assert {"already_configured", "reconfigure_successful"} <= set(strings["abort"])
    assert {"user", "extra_device", "add_another", "reconfigure", "reconfigure_device"} <= set(strings["step"])
