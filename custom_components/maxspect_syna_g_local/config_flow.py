"""Config flow for Maxspect Syna-G Local."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT

from .const import CONF_DEVICES, CONF_SERIAL, DEFAULT_PORT, DOMAIN
from .gagent import probe

_LOGGER = logging.getLogger(__name__)

CONF_DEVICE_INDEX = "device"
PORT_VALIDATOR = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))


def _device_schema(
    default_name: str = "Maxspect Syna-G", default_host: str = "", default_port: int = DEFAULT_PORT
) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_NAME, default=default_name): str,
            vol.Required(CONF_HOST, default=default_host): str,
            vol.Optional(CONF_PORT, default=default_port): PORT_VALIDATOR,
        }
    )


def _host_port_schema(default_host: str, default_port: int) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=default_host): str,
            vol.Optional(CONF_PORT, default=default_port): PORT_VALIDATOR,
        }
    )


def _entry_devices(entry: ConfigEntry) -> list[dict[str, Any]]:
    return [dict(device) for device in (entry.data.get(CONF_DEVICES) or [entry.data])]


def _norm_host(host: Any) -> str:
    return str(host or "").strip().lower()


class MaxspectConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Maxspect Syna-G Local."""

    VERSION = 1

    def __init__(self) -> None:
        self._devices: list[dict[str, Any]] = []
        self._reconfigure_index: int | None = None

    # -- helpers --

    def _configured_hosts(self, *, exclude_entry_id: str | None = None) -> set[str]:
        hosts: set[str] = set()
        for entry in self._async_current_entries(include_ignore=False):
            if entry.entry_id == exclude_entry_id:
                continue
            hosts.update(_norm_host(device.get(CONF_HOST)) for device in _entry_devices(entry))
        return hosts

    async def _async_probe(self, host: str, port: int) -> str | None:
        """Probe a controller; return its serial ('' if unknown) or None if offline."""

        try:
            result = await self.hass.async_add_executor_job(probe, host, port)
        except Exception:  # noqa: BLE001 - probe() normally never raises
            _LOGGER.debug("Probe of %s:%s raised", host, port, exc_info=True)
            return None
        if result is None or not result.online or not result.decoded_data:
            _LOGGER.debug("Probe of %s:%s failed: %s", host, port, getattr(result, "error", None))
            return None
        return str(result.decoded_data.get("serial_number") or "").strip()

    async def _async_add_device(self, step_id: str, user_input: dict[str, Any], schema: vol.Schema) -> ConfigFlowResult:
        host = str(user_input[CONF_HOST]).strip()
        port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
        if _norm_host(host) in self._configured_hosts():
            return self.async_abort(reason="already_configured")
        errors: dict[str, str] = {}
        if _norm_host(host) in {_norm_host(device[CONF_HOST]) for device in self._devices}:
            errors["base"] = "duplicate_host"
        else:
            serial = await self._async_probe(host, port)
            if serial is None:
                errors["base"] = "cannot_connect"
            elif serial and serial in {device.get(CONF_SERIAL) for device in self._devices}:
                errors["base"] = "duplicate_host"
            else:
                device = {CONF_NAME: user_input[CONF_NAME], CONF_HOST: host, CONF_PORT: port}
                if serial:
                    device[CONF_SERIAL] = serial
                self._devices.append(device)
                if len(self._devices) == 1:
                    await self.async_set_unique_id(serial or _norm_host(host))
                    self._abort_if_unique_id_configured()
                return await self.async_step_add_another()
        return self.async_show_form(
            step_id=step_id, data_schema=self.add_suggested_values_to_schema(schema, user_input), errors=errors
        )

    # -- initial setup --

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Configure the first device."""

        schema = _device_schema()
        if user_input is not None:
            return await self._async_add_device("user", user_input, schema)
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_add_another(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask whether to add another device."""

        if user_input is not None:
            if user_input.get("add_another"):
                return await self.async_step_extra_device()
            title = "Maxspect Syna-G Local"
            if len(self._devices) == 1:
                title = self._devices[0][CONF_NAME]
            return self.async_create_entry(title=title, data={CONF_DEVICES: self._devices})

        return self.async_show_form(
            step_id="add_another",
            data_schema=vol.Schema({vol.Required("add_another", default=False): bool}),
        )

    async def async_step_extra_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Configure an additional device."""

        schema = _device_schema(default_name=f"Maxspect Syna-G {len(self._devices) + 1}")
        if user_input is not None:
            return await self._async_add_device("extra_device", user_input, schema)
        return self.async_show_form(step_id="extra_device", data_schema=schema)

    # -- reconfigure --

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick which configured controller to change (skipped for one device)."""

        devices = _entry_devices(self._get_reconfigure_entry())
        if len(devices) == 1:
            self._reconfigure_index = 0
            return await self.async_step_reconfigure_device()
        if user_input is not None:
            self._reconfigure_index = int(user_input[CONF_DEVICE_INDEX])
            return await self.async_step_reconfigure_device()
        options = {
            str(idx): f"{device.get(CONF_NAME) or f'Device {idx + 1}'} ({device.get(CONF_HOST)})"
            for idx, device in enumerate(devices)
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({vol.Required(CONF_DEVICE_INDEX, default="0"): vol.In(options)}),
        )

    async def async_step_reconfigure_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change host/port of one controller and reload the entry."""

        entry = self._get_reconfigure_entry()
        devices = _entry_devices(entry)
        index = self._reconfigure_index or 0
        current = devices[index]
        schema = _host_port_schema(current[CONF_HOST], int(current.get(CONF_PORT, DEFAULT_PORT)))
        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            others = {_norm_host(device[CONF_HOST]) for idx, device in enumerate(devices) if idx != index}
            if _norm_host(host) in others or _norm_host(host) in self._configured_hosts(
                exclude_entry_id=entry.entry_id
            ):
                errors["base"] = "already_configured"
            else:
                serial = await self._async_probe(host, port)
                stored_serial = current.get(CONF_SERIAL)
                if serial is None:
                    errors["base"] = "cannot_connect"
                elif serial and stored_serial and serial != stored_serial:
                    errors["base"] = "wrong_device"
                else:
                    old_host = current[CONF_HOST]
                    devices[index] = {**current, CONF_HOST: host, CONF_PORT: port}
                    if serial:
                        devices[index][CONF_SERIAL] = serial
                    if not stored_serial and _norm_host(old_host) != _norm_host(host):
                        # Entities are still host-keyed: move them to the new host
                        # now so setup (and the serial migration) finds them.
                        from . import async_migrate_identity

                        async_migrate_identity(self.hass, entry, old_host, host)
                    return self.async_update_reload_and_abort(
                        entry, data={**entry.data, CONF_DEVICES: devices}, reason="reconfigure_successful"
                    )
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="reconfigure_device",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": str(current.get(CONF_NAME) or current[CONF_HOST])},
        )

