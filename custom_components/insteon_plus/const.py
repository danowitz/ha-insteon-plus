"""Constants for Insteon Plus."""

from __future__ import annotations

DOMAIN = "insteon_plus"

# pyinsteon versions this code was written and tested against. Any other version
# makes the integration refuse to register services unless the user sets
# `allow_untested_pyinsteon: true`.
TESTED_PYINSTEON_VERSIONS = frozenset({"1.8.1"})

CONF_PROTECTED_ADDRESSES = "protected_addresses"
CONF_RAW_COMMANDS_ENABLED = "raw_commands_enabled"
CONF_FAST_SCENES_ENABLED = "fast_scenes_enabled"
CONF_FAST_COMMANDS_ENABLED = "fast_commands_enabled"
CONF_ALLOW_UNTESTED_PYINSTEON = "allow_untested_pyinsteon"
CONF_HOLD_TRAFFIC = "hold_traffic"
CONF_SETTLE_PER_MEMBER = "settle_per_member"
CONF_SETTLE_BASE = "settle_base"
CONF_SETTLE_MAX = "settle_max"
CONF_PROTECTED_SCENE_POLICY = "protected_scene_policy"

DEFAULT_SETTLE_PER_MEMBER = 0.45  # s; PLM cleanups were 0.25-0.4 s apart in captures
DEFAULT_SETTLE_BASE = 1.0  # s
DEFAULT_SETTLE_MAX = 15.0  # s; hard cap on how long other traffic is held

SERVICE_SEND_RAW = "send_raw"
SERVICE_FAST_SCENE_ON = "fast_scene_on"
SERVICE_FAST_SCENE_OFF = "fast_scene_off"
SERVICE_FAST_ON = "fast_on"
SERVICE_FAST_OFF = "fast_off"
