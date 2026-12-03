"""Insteon Plus: extra direct-control services on top of Home Assistant's insteon integration.

Adds:
  insteon_plus.send_raw        one direct standard/extended Insteon message
  insteon_plus.fast_scene_on   modem group broadcast without the per-device status sweep
  insteon_plus.fast_scene_off
  insteon_plus.fast_on         device fast-on (0x12), ignores ramp rate
  insteon_plus.fast_off        device fast-off (0x14)

It does not open its own modem connection. It uses the pyinsteon objects that the
core `insteon` integration already created, and sends nothing at startup.
Every service is off until enabled in configuration.yaml.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType

from . import engine
from .const import (
    CONF_ALLOW_UNTESTED_PYINSTEON,
    CONF_FAST_COMMANDS_ENABLED,
    CONF_FAST_SCENES_ENABLED,
    CONF_HOLD_TRAFFIC,
    CONF_PROTECTED_ADDRESSES,
    CONF_PROTECTED_SCENE_POLICY,
    CONF_RAW_COMMANDS_ENABLED,
    CONF_SETTLE_BASE,
    CONF_SETTLE_MAX,
    CONF_SETTLE_PER_MEMBER,
    DEFAULT_SETTLE_BASE,
    DEFAULT_SETTLE_MAX,
    DEFAULT_SETTLE_PER_MEMBER,
    DOMAIN,
    SERVICE_FAST_OFF,
    SERVICE_FAST_ON,
    SERVICE_FAST_SCENE_OFF,
    SERVICE_FAST_SCENE_ON,
    SERVICE_SEND_RAW,
    TESTED_PYINSTEON_VERSIONS,
)
from .safety import check_device_command, check_raw_command, normalize_address

_LOGGER = logging.getLogger(__name__)


def _address(value: Any) -> str:
    try:
        return normalize_address(value)
    except ValueError as err:
        raise vol.Invalid(str(err)) from err


def _byte(value: Any) -> int:
    if isinstance(value, str):
        value = int(value, 0)
    value = int(value)
    if not 0 <= value <= 0xFF:
        raise vol.Invalid("must be 0-255 (0x00-0xFF)")
    return value


CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Optional(CONF_PROTECTED_ADDRESSES, default=[]): vol.All(cv.ensure_list, [_address]),
                vol.Optional(CONF_RAW_COMMANDS_ENABLED, default=False): cv.boolean,
                vol.Optional(CONF_FAST_SCENES_ENABLED, default=False): cv.boolean,
                vol.Optional(CONF_FAST_COMMANDS_ENABLED, default=False): cv.boolean,
                vol.Optional(CONF_HOLD_TRAFFIC, default=False): cv.boolean,
                vol.Optional(CONF_SETTLE_PER_MEMBER, default=DEFAULT_SETTLE_PER_MEMBER): vol.All(
                    vol.Coerce(float), vol.Range(min=0.1, max=2.0)
                ),
                vol.Optional(CONF_SETTLE_BASE, default=DEFAULT_SETTLE_BASE): vol.All(
                    vol.Coerce(float), vol.Range(min=0.0, max=5.0)
                ),
                vol.Optional(CONF_SETTLE_MAX, default=DEFAULT_SETTLE_MAX): vol.All(
                    vol.Coerce(float), vol.Range(min=1.0, max=30.0)
                ),
                vol.Optional(CONF_PROTECTED_SCENE_POLICY, default="refuse"): vol.In(["refuse", "allow"]),
                vol.Optional(CONF_ALLOW_UNTESTED_PYINSTEON, default=False): cv.boolean,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)

SEND_RAW_SCHEMA = vol.Schema(
    {
        vol.Required("address"): _address,
        vol.Required("cmd1"): _byte,
        vol.Optional("cmd2", default=0): _byte,
        vol.Optional("user_data"): vol.All(cv.ensure_list, vol.Length(max=14), [_byte]),
        vol.Optional("checksum", default="auto"): vol.In(["auto", "v1", "crc", "none"]),
        vol.Optional("wait", default=2.0): vol.All(vol.Coerce(float), vol.Range(min=0.2, max=10.0)),
        vol.Optional("allow_aldb_write", default=False): cv.boolean,
    }
)

FAST_SCENE_SCHEMA = vol.Schema(
    {
        vol.Required("group"): vol.All(vol.Coerce(int), vol.Range(min=1, max=253)),
        vol.Optional("fast", default=False): cv.boolean,
        vol.Optional("hold_traffic"): cv.boolean,
    }
)

FAST_DEVICE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Exclusive("address", "target"): _address,
            vol.Exclusive("entity_id", "target"): cv.entity_id,
            vol.Optional("group"): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
            vol.Optional("on_level", default=255): vol.All(vol.Coerce(int), vol.Range(min=1, max=255)),
        }
    ),
    cv.has_at_least_one_key("address", "entity_id"),
)


def _insteon_entity_map(hass: HomeAssistant) -> dict[tuple[str, int], str]:
    """(address 'AA.BB.CC', insteon group) -> entity_id, from the entity registry."""
    out: dict[tuple[str, int], str] = {}
    for entry in er.async_get(hass).entities.values():
        if entry.platform != "insteon" or not entry.unique_id:
            continue
        uid = entry.unique_id
        base, _, grp = uid.partition("_")
        try:
            addr = normalize_address(base)
            group = int(grp) if grp else 1
        except ValueError:
            continue
        out[(addr, group)] = entry.entity_id
    return out


def _resolve_entity(hass: HomeAssistant, entity_id: str) -> tuple[str, int]:
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None or entry.platform != "insteon":
        raise ServiceValidationError(f"{entity_id} is not an Insteon entity")
    base, _, grp = entry.unique_id.partition("_")
    return normalize_address(base), int(grp) if grp else 1


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up Insteon Plus from configuration.yaml."""
    conf = config.get(DOMAIN)
    if conf is None:
        return True

    # importlib.metadata reads files; keep it off the event loop
    version = await hass.async_add_executor_job(engine.pyinsteon_version)
    if version not in TESTED_PYINSTEON_VERSIONS and not conf[CONF_ALLOW_UNTESTED_PYINSTEON]:
        _LOGGER.error(
            "insteon_plus: pyinsteon %s is not a tested version (%s); services not registered. "
            "Set allow_untested_pyinsteon: true to override.",
            version,
            ", ".join(sorted(TESTED_PYINSTEON_VERSIONS)),
        )
        return True

    protected = frozenset(conf[CONF_PROTECTED_ADDRESSES])
    hass.data[DOMAIN] = {"config": conf, "last": {}}

    def _modem() -> str:
        try:
            addr = engine.modem_address()
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(f"Insteon modem not available: {err}") from err
        if addr is None:
            raise HomeAssistantError("Insteon modem not connected (is the insteon integration loaded?)")
        return addr

    def _require(flag: str, what: str) -> None:
        if not conf[flag]:
            raise ServiceValidationError(f"insteon_plus: {what} is disabled ({flag}: false)")

    def _remember(name: str, data: dict[str, Any]) -> dict[str, Any]:
        hass.data[DOMAIN]["last"][name] = data
        return data

    async def handle_send_raw(call: ServiceCall) -> ServiceResponse:
        _require(CONF_RAW_COMMANDS_ENABLED, "send_raw")
        modem = _modem()
        data = call.data
        user_data = data.get("user_data")
        verdict = check_raw_command(
            data["address"],
            data["cmd1"],
            data["cmd2"],
            user_data,
            protected=protected,
            modem_address=modem,
            allow_aldb_write=data["allow_aldb_write"],
        )
        if not verdict.allowed:
            raise ServiceValidationError(f"insteon_plus.send_raw refused: {verdict.reason}")
        _LOGGER.warning(
            "insteon_plus.send_raw %s cmd1=0x%02X cmd2=0x%02X ext=%s aldb_write=%s (context %s)",
            data["address"],
            data["cmd1"],
            data["cmd2"],
            user_data is not None,
            verdict.aldb_write,
            call.context.user_id,
        )
        result = await engine.async_send_raw(
            data["address"],
            data["cmd1"],
            data["cmd2"],
            user_data=user_data,
            checksum=data["checksum"],
            wait=data["wait"],
        )
        return _remember(SERVICE_SEND_RAW, result)

    async def _fast_scene(call: ServiceCall, on: bool) -> ServiceResponse:
        _require(CONF_FAST_SCENES_ENABLED, "fast scenes")
        _modem()
        group = call.data["group"]
        members = await engine.async_scene_members(group)
        if not members:
            raise ServiceValidationError(f"modem group {group} has no responders in the link cache")
        hits = sorted({m.address for m in members} & protected)
        if hits and conf[CONF_PROTECTED_SCENE_POLICY] == "refuse":
            raise ServiceValidationError(
                f"group {group} includes protected addresses {', '.join(hits)} "
                f"({CONF_PROTECTED_SCENE_POLICY}: refuse)"
            )
        hold = call.data.get("hold_traffic", conf[CONF_HOLD_TRAFFIC])
        res = await engine.async_fast_scene(
            group,
            on,
            fast=call.data["fast"],
            hold_traffic=hold,
            settle_per_member=conf[CONF_SETTLE_PER_MEMBER],
            settle_base=conf[CONF_SETTLE_BASE],
            settle_max=conf[CONF_SETTLE_MAX],
            members=members,
        )
        out = res.as_dict()
        emap = _insteon_entity_map(hass)
        failed_entities = []
        for m in members:
            if m.address in res.cleanup_failures and (ent := emap.get((m.address, m.data3 or 1))):
                failed_entities.append(ent)
        out["failed_entity_ids"] = sorted(set(failed_entities))
        out["protected_members"] = hits
        if res.error:
            _LOGGER.warning("insteon_plus fast scene %s: %s", group, res.error)
        return _remember(SERVICE_FAST_SCENE_ON if on else SERVICE_FAST_SCENE_OFF, out)

    async def handle_fast_scene_on(call: ServiceCall) -> ServiceResponse:
        return await _fast_scene(call, True)

    async def handle_fast_scene_off(call: ServiceCall) -> ServiceResponse:
        return await _fast_scene(call, False)

    async def _fast_device(call: ServiceCall, on: bool) -> ServiceResponse:
        _require(CONF_FAST_COMMANDS_ENABLED, "fast_on/fast_off")
        modem = _modem()
        if "entity_id" in call.data:
            address, group = _resolve_entity(hass, call.data["entity_id"])
        else:
            address, group = call.data["address"], 0
        group = call.data.get("group", group)
        verdict = check_device_command(address, protected=protected, modem_address=modem)
        if not verdict.allowed:
            raise ServiceValidationError(f"insteon_plus fast command refused: {verdict.reason}")
        res = await engine.async_fast_onoff(address, on, group=group, on_level=call.data["on_level"])
        if "error" in res:
            raise ServiceValidationError(res["error"])
        return _remember(SERVICE_FAST_ON if on else SERVICE_FAST_OFF, res)

    async def handle_fast_on(call: ServiceCall) -> ServiceResponse:
        return await _fast_device(call, True)

    async def handle_fast_off(call: ServiceCall) -> ServiceResponse:
        return await _fast_device(call, False)

    opt = SupportsResponse.OPTIONAL
    hass.services.async_register(DOMAIN, SERVICE_SEND_RAW, handle_send_raw, SEND_RAW_SCHEMA, opt)
    hass.services.async_register(DOMAIN, SERVICE_FAST_SCENE_ON, handle_fast_scene_on, FAST_SCENE_SCHEMA, opt)
    hass.services.async_register(DOMAIN, SERVICE_FAST_SCENE_OFF, handle_fast_scene_off, FAST_SCENE_SCHEMA, opt)
    hass.services.async_register(DOMAIN, SERVICE_FAST_ON, handle_fast_on, FAST_DEVICE_SCHEMA, opt)
    hass.services.async_register(DOMAIN, SERVICE_FAST_OFF, handle_fast_off, FAST_DEVICE_SCHEMA, opt)
    _LOGGER.info(
        "insteon_plus ready (pyinsteon %s): raw=%s fast_scenes=%s fast_commands=%s hold_traffic=%s protected=%d",
        version,
        conf[CONF_RAW_COMMANDS_ENABLED],
        conf[CONF_FAST_SCENES_ENABLED],
        conf[CONF_FAST_COMMANDS_ENABLED],
        conf[CONF_HOLD_TRAFFIC],
        len(protected),
    )
    return True
