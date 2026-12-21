# Maxspect Syna-G Local

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=a-monteiro&repository=maxspect-syna-g-local&category=integration)
[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=maxspect_syna_g_local)

[![Validate](https://github.com/a-monteiro/maxspect-syna-g-local/actions/workflows/validate.yml/badge.svg)](https://github.com/a-monteiro/maxspect-syna-g-local/actions/workflows/validate.yml)
[![Hassfest](https://github.com/a-monteiro/maxspect-syna-g-local/actions/workflows/hassfest.yml/badge.svg)](https://github.com/a-monteiro/maxspect-syna-g-local/actions/workflows/hassfest.yml)
[![Tests](https://github.com/a-monteiro/maxspect-syna-g-local/actions/workflows/tests.yml/badge.svg)](https://github.com/a-monteiro/maxspect-syna-g-local/actions/workflows/tests.yml)
[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2024.11%2B-blue.svg)](https://www.home-assistant.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

Local (no cloud) Home Assistant custom integration for Maxspect Syna-G / Jump reef aquarium lights that speak the local Gizwits/GAgent protocol on TCP `12416`.

Status: **experimental but live-tested**. Read/status support is broad; writes are deliberately explicit and guarded.

> [!WARNING]
> **Unofficial project.** This integration is not affiliated with, endorsed by, or supported by Maxspect or Gizwits. "Maxspect", "Syna-G" and "Gizwits" are trademarks of their respective owners and are used only to describe compatibility.
> The local protocol was reverse-engineered from network captures and the public mobile app; it is undocumented and may change with firmware updates.
> Writes (buttons, services, presets, schedule and lunar changes) change the **live lighting of your aquarium**. A wrong schedule or intensity can stress or harm livestock. Back up your schedule first, test carefully, and use it at your own risk. The software is provided "as is", without warranty (see [LICENSE](LICENSE)).

## Tested hardware

- 2 × Maxspect Syna-G controllers, model **MJ-L1B**, on the local network (Gizwits GAgent LAN, TCP `12416`).

Other Maxspect Jump / Syna-G models using the same Gizwits product may work but are untested. Reports are welcome in the [issue tracker](https://github.com/a-monteiro/maxspect-syna-g-local/issues).

## Features

- Config flow for one or more light controller hosts.
- Local TCP polling; no vendor cloud required.
- One Home Assistant device per controller.
- Connectivity/status binary sensor.
- Main `light` entity per controller:
  - turn on resumes automatic/lunar schedule (`MODE=1`)
  - turn off is intentionally safe and does **not** zero outputs
- Manual channel number entities, 0-100%, labelled with observed APK names:
  - Purplish Blue
  - Pool Blue
  - Royal Blue + Cool White
  - Green
  - Warm White
  - Red
- Lunar controls:
  - enable/disable lunar flag
  - lunar cycle day
  - high channel triplet
  - low channel triplet
- APK-derived spectrum/CCT presets:
  - 12K / 16K / 20K anchors
  - Royal Actinic 420, Sky Blue, Abyss Blue, Aquamarine, Cyan Actinic, Vanuatu Green, Fiji Pink, Hawaii Purple
- Automatic schedule sensors with decoded points, plus a **Scheduled output** sensor (what the schedule drives right now).
- `apply_schedule` service: validated, verified schedule writes with automatic pre-write backup.
- Schedule backup history (last 10 per controller, keyed by serial number) with restore by index.
- Explicit action buttons:
  - resume automatic schedule
  - manual all channels off
  - sync device time
  - backup automatic schedule
  - restore backed-up schedule
- Optional diagnostic raw-block sensors for protocol research.

## Installation

### Marketplace (HACS)

Use the **Open in Marketplace** badge above, or:

1. Open the Marketplace (HACS) in Home Assistant and search for **Maxspect Syna-G Local**.
   If it is not listed yet, add it as a custom repository: three-dot menu → **Custom repositories** → `https://github.com/a-monteiro/maxspect-syna-g-local`, type **Integration**.
2. Install **Maxspect Syna-G Local** and restart Home Assistant.
3. Add the integration with the **Add integration** badge above, or from:

   ```text
   Settings → Devices & services → Add integration → Maxspect Syna-G Local
   ```

## Manual installation

Copy the integration directory into Home Assistant:

```text
custom_components/maxspect_syna_g_local
```

Then restart Home Assistant and add the integration from:

```text
Settings → Devices & services → Add integration → Maxspect Syna-G Local
```

## Configuration

The config flow asks for one or more controller hosts.

Requirements:

- Home Assistant must be able to reach each light controller on TCP port `12416`.
- The controller must already be paired/configured by the official app or existing local setup.
- Static DHCP reservations or stable hostnames are recommended.

Each host is connection-tested when you add it (`cannot_connect` is shown and you can retry if the controller does not answer), the port must be 1–65535, and a host that is already configured in any Maxspect entry aborts the flow.

### Changing a controller's IP address

Use **Settings → Devices & services → Maxspect Syna-G Local → ⋮ → Reconfigure**, pick the controller (when the entry holds several), and enter the new host/port. The new address is probed first; if a *different* controller (serial number) answers there, the change is refused (`wrong_device`). On success the entry is reloaded with the same entities.

### Entity identity (v0.12.0+)

Entities and devices are identified by the controller serial number (for example `MJ-L1B000001_light`, device identifier `MJ-L1B000001`) instead of its IP address, so a DHCP/IP change no longer creates new entities. On the first start of v0.12.0 the existing host-based registry entries (`<ip>_<key>`, device `<ip>`) are migrated in place after the first successful poll: entity IDs, custom names, areas and history are kept. The serial is also stored in the config entry. The migration is idempotent; a registry collision is logged and skipped. If a controller's serial cannot be read, it keeps host-based IDs (a warning is logged) and is migrated on a later start.

## Entities

Entity IDs depend on Home Assistant's entity registry, but each configured controller exposes the following entity types.

### Light

- Main controller light entity.
- `turn_on`: resumes automatic/lunar schedule. Skipped (no write) when the controller is already in automatic mode (`MODE=1`), so scenes, groups and voice assistants do not keep re-sending it. The **resume automatic schedule** button always writes.
- `turn_off`: safe no-op/refresh by design; use the explicit all-off button or service if you really want manual zero output.
- Attributes include `value_source` and `scheduled_output` (see below).

### `value_source`: are the channel values live?

The controller reports `channel_1..6` as its *manual* setpoint. They are the real LED output only in manual mode. In automatic mode (`MODE=1`) the schedule drives the LEDs and the channel values are stale.

Channel sensors, the `channels` sensor, the manual channel numbers and the light carry a `value_source` attribute:

- `live_manual_output` — `MODE != 1`; channel values are the actual output.
- `manual_setpoint_not_live` — `MODE = 1`; channel values are the stored manual setpoint, not what the LEDs show. Use **Scheduled output** instead.

Writing a manual channel while in automatic mode switches the controller to manual (device behaviour).

The **Scheduled output** sensor (and the light's `scheduled_output` attribute) is the schedule linearly interpolated at the controller clock, wrapping around midnight, e.g. `PB=50, Blue=50, RB+CW=46, Green=0, Warm White=0, Red=0`; attributes hold `channel_1..6`. It does not include the internal lunar output.

### Numbers

Manual channel sliders:

- Channel 1: Purplish Blue
- Channel 2: Pool Blue
- Channel 3: Royal Blue + Cool White
- Channel 4: Green
- Channel 5: Warm White
- Channel 6: Red

Lunar sliders:

- Lunar cycle day, 0-29
- Lunar high blue/white/moon, 0-100%
- Lunar low blue/white/moon, 0-100%

### Switches

- Lunar enabled flag.

### Selects

- Spectrum preset, using the APK-derived R6 preset table. Includes 12K / 16K / 20K anchors and the named app spectra.

### Sensors

- Mode
- Lighting phase (`manual_on`, `manual_off`, `auto_daylight`, `auto_lunar`, `auto_off`, `auto`)
- Channel percentages (with `value_source`)
- Scheduled output
- Automatic schedule summary and points
- Lunar enabled
- Lunar cycle day
- Lunar high channels
- Lunar low channels
- Device time
- Serial number
- Identification / alert flags
- Optional disabled diagnostic raw blocks

### Buttons

- Resume automatic schedule
- Manual all channels off
- Sync device time
- Backup automatic schedule
- Restore backed-up schedule

## Services

### `maxspect_syna_g_local.apply_manual_preset`

Apply a six-channel manual preset to one device or all configured devices.

Example:

```yaml
service: maxspect_syna_g_local.apply_manual_preset
data:
  device: aquarium-light-1
  channel_1: 65
  channel_2: 65
  channel_3: 65
  channel_4: 0
  channel_5: 5
  channel_6: 0
```

Omit `device` to apply to all configured controllers.

### `maxspect_syna_g_local.backup_schedule`

Read the current raw automatic schedule block fresh from the device and add it to the backup history.

```yaml
service: maxspect_syna_g_local.backup_schedule
data:
  device: aquarium-light-1
  label: before winter photoperiod   # optional
```

Backups are stored in Home Assistant's `.storage/maxspect_syna_g_local_schedule_backups`, keyed by controller serial number (host if the serial is unknown), so a DHCP address change does not lose them. Each controller keeps the last 10 backups, newest first, each with `backed_up_at`, `label`, `host`, `serial_number`, `auto` (raw hex), `header`, `points` and `summary`. Older single-slot backups are migrated automatically.

### `maxspect_syna_g_local.restore_schedule`

Restore a backed-up raw automatic schedule block.

```yaml
service: maxspect_syna_g_local.restore_schedule
data:
  device: aquarium-light-1
  index: 0   # optional, 0 = newest backup
```

The backup's serial number must match the device. Without `device`, controllers that have no backup are skipped. Failures on several devices are reported together in one error.

This writes configuration back to the light. Use deliberately.

### `maxspect_syna_g_local.apply_schedule`

Write a new automatic schedule.

```yaml
service: maxspect_syna_g_local.apply_schedule
data:
  device: aquarium-light-1     # optional; omitted = every controller, one at a time
  backup_first: true           # default true
  resume_auto: true            # default true
  points:
    - {time: "12:00", channel_1: 0,  channel_2: 0,  channel_3: 0,  channel_4: 0, channel_5: 0, channel_6: 0}
    - {time: "12:30", channel_1: 50, channel_2: 50, channel_3: 46, channel_4: 0, channel_5: 0, channel_6: 0}
    - {time: "18:30", channel_1: 50, channel_2: 50, channel_3: 46, channel_4: 0, channel_5: 0, channel_6: 0}
    - {time: "19:00", channel_1: 0,  channel_2: 0,  channel_3: 0,  channel_4: 0, channel_5: 0, channel_6: 0}
```

Channels: 1 Purplish Blue, 2 Pool Blue, 3 Royal Blue + Cool White, 4 Green, 5 Warm White, 6 Red (0-100). Points use the same format as the schedule sensor's `points` attribute. Times must be strictly increasing (2-28 points).

For each device, in order:

1. Points are validated before any device is touched; bad input fails the whole call.
2. The live schedule is read; its header byte is preserved (the write is refused if it cannot be read).
3. If `backup_first`, the current schedule is saved with label `pre-apply_schedule`.
4. The schedule is written and read back. If the readback does not match exactly, the service fails, names the device and does not continue to the next device.
5. If `resume_auto` and the controller is not in automatic mode, `MODE=1` is written and verified.

Call it with `response_variable` to get the per-device result (`device`, `serial_number`, `header`, `backup_saved`, `verified`, `resumed_auto`, `mode`).

### `maxspect_syna_g_local.apply_lunar_config`

Apply known lunar fields while preserving the rest of the raw extension block byte-for-byte.

```yaml
service: maxspect_syna_g_local.apply_lunar_config
data:
  device: aquarium-light-1
  enabled: true
  cycle_day: 14
  high_channels: [100, 100, 100]
  low_channels: [30, 30, 30]
```

All fields except `device` are optional; omitted fields are preserved from current device state.

### `maxspect_syna_g_local.apply_spectrum_preset`

Apply an APK-derived R6 spectrum/CCT preset.

```yaml
service: maxspect_syna_g_local.apply_spectrum_preset
data:
  device: aquarium-light-1
  preset: 16K
  intensity: 100
```

Supported presets:

- `12K`
- `16K`
- `20K`
- `Royal Actinic 420`
- `Sky Blue`
- `Abyss Blue`
- `Aquamarine`
- `Cyan Actinic`
- `Vanuatu Green`
- `Fiji Pink`
- `Hawaii Purple`

`intensity` scales the selected six-channel table from 0-100%. The 12K/16K/20K entries are the visible anchors from the Syna-G CCT screen; the named spectra come from the same APK R6 preset table.

## Safety model

This integration intentionally avoids surprising aquarium light changes.

- Normal `light.turn_off` does not zero the channels.
- Potentially disruptive writes are explicit buttons or services.
- Schedule restore writes the exact raw backed-up schedule block, not a reconstructed approximation.
- Lunar updates modify only known lunar bytes and preserve unknown extension bytes.
- Spectrum presets are explicit manual channel writes derived from the official APK table.
- Every write requires a device ACK and then refreshes status. Writes are logged at info level with the device name and the updated keys.
- All device I/O for a controller (polls and writes) is serialised, so writes do not race the poller.
- A failed poll keeps the last good values for up to 2 consecutive failures before entities go unavailable. A failed readback after a write keeps the previous values and schedules a refresh.
- Lunar changes read the extension block fresh and write it back in one locked step, so changes made in the phone app are not reverted from a stale cache.
- Bad input raises a validation error; device communication failures raise a Home Assistant error.

## Protocol notes

The local control payload uses the Maxspect/Gizwits `var_len` form:

```text
0093 payload = SN(4) + 0x11 + full-schema LSB bitmap(3) + compact values in schema order
```

Live-verified example:

```text
MODE=1 / resume auto: 000000041100000401
```

The `other` extension attribute is exactly 255 bytes and the 12-byte ASCII serial (`MJ-…`) follows it immediately (live status payload: 575 = 4 + 1 + 3 + 567 bytes). The decoder only falls back to searching for the `MJ-` prefix when it is not at that offset (older captures had zero padding); lunar writes always send exactly 255 bytes (shorter blocks are zero-padded, longer ones rejected).

The controller appears to run lunar/night output internally after the configured schedule reaches the all-zero evening point. The integration therefore exposes an inferred `lighting_phase` sensor using mode, device clock, and decoded schedule, because raw channel datapoints can still show the last daytime channel set during lunar output.

## Troubleshooting

If HACS says the repository is updated but the new services/entities are missing:

1. Use HACS **Redownload** for the integration.
2. Restart Home Assistant.
3. Check **Settings → System → Logs** for `maxspect_syna_g_local` errors.
4. Verify the integration is loaded under **Settings → Devices & services**.

If a controller is unavailable:

- Confirm Home Assistant can reach the controller host on TCP `12416`.
- Confirm the controller has a stable IP/hostname.
- Confirm the official app or original setup can still see the device.

## Development verification

```bash
python3 -m compileall -q custom_components scripts tests
# Python 3.14; installs pytest-homeassistant-custom-component (Home Assistant 2026.10.x)
python3 -m pip install -r requirements_test.txt
python3 -m pytest -q tests
python3 scripts/probe_maxspect.py <device-ip-or-hostname>
```

Before publishing, also scan the repository for private hostnames, private IPs, and credentials.

## Compatibility

- Home Assistant: `2024.11.0` or newer (reconfigure flow), as declared in `hacs.json`.
- Installation type: Marketplace (HACS) or manual custom component copy.
- Network: local polling.

## License

MIT. See [LICENSE](LICENSE).
