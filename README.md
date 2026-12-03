# Insteon Plus for Home Assistant

**Experimental.** This custom integration is new. It has been unit-tested against
pyinsteon 1.8.1 with a simulated modem, and **has not been tested on hardware**.
Use it at your own risk. Start with every service disabled, put any device you
must not poke in `protected_addresses`, and try a low-stakes scene first.

Extra direct-control services for Home Assistant's built-in **Insteon** integration:

| Service | What it does |
|---|---|
| `insteon_plus.fast_scene_on` / `fast_scene_off` | Sends a modem scene (ALL-Link group) broadcast, lets the modem finish its own per-member cleanups, then sets member states from the cached link table. **No per-device status requests.** |
| `insteon_plus.fast_on` / `fast_off` | Fast on (0x12) / fast off (0x14) for a dimmable device: jumps straight to the level, ignoring ramp rate. |
| `insteon_plus.send_raw` | Sends one direct standard or extended Insteon message and returns the modem ACK and device replies. |

All services return response data (`response_variable:` in scripts).

## Why

The core integration's `insteon.scene_on` sends the modem broadcast, sleeps 2 s, and then
status-polls every scene member one at a time. On a 25-member scene that keeps the modem
busy for ~30 s, and every other Insteon command waits behind it. The polls also interrupt the
modem's own ALL-Link cleanup sequence (the PLM aborts its cleanups when the host sends
anything). `fast_scene_on` sends the same broadcast but leaves the modem alone until it
reports its cleanups are done (PLM message 0x58) or a timer runs out, and reports any member
whose cleanup failed (0x56) instead of polling everyone.

## Requirements

* Home Assistant 2026.12 or later with the core **Insteon** integration set up (PLM / USB modem; Hub untested).
* pyinsteon **1.8.1** (the version HA 2026.12 ships). On any other pyinsteon version the
  integration logs an error and registers no services unless you set `allow_untested_pyinsteon: true`.

## Install

HACS → Custom repositories → add this repo as an *Integration*, install, then add YAML config
(there is no UI config flow) and restart Home Assistant. Manual install: copy
`custom_components/insteon_plus` into your `config/custom_components/`.

Nothing is sent to the modem at startup. Without an `insteon_plus:` block the integration is not loaded at all.

## Configuration

```yaml
insteon_plus:
  # Devices the raw and fast_on/fast_off services must never touch, and that
  # fast scenes refuse to broadcast to (see protected_scene_policy).
  # Put bedrooms, water valves, garage-door relays, anything that must not be poked here.
  protected_addresses:
    - AA.BB.CC
  raw_commands_enabled: false     # send_raw
  fast_scenes_enabled: false      # fast_scene_on / fast_scene_off
  fast_commands_enabled: false    # fast_on / fast_off
  hold_traffic: false             # default for fast scenes, see below
  settle_per_member: 0.45         # seconds per scene member to wait for the modem's cleanups
  settle_base: 1.0
  settle_max: 15                  # hard cap (also the cap on holding other traffic)
  protected_scene_policy: refuse  # refuse | allow
  allow_untested_pyinsteon: false
```

Every service is disabled until you turn it on. A disabled service raises a validation error.

### Protecting devices

`protected_addresses` is how you keep bedrooms, water shut-off valves, garage-door
relays, and anything else you must not poke out of reach of `send_raw` and
`fast_on` / `fast_off`. Those services always refuse a listed address; there is
no per-call override. Fast scenes that include a listed address are also refused
unless you set `protected_scene_policy: allow`. Addresses can be written as
`AA.BB.CC` or `aabbcc`. Leave the list empty only if you are sure you want the
services able to reach every Insteon device on the modem.

### `hold_traffic`

Off by default. When on, `fast_scene_*` temporarily wraps pyinsteon's outbound writer so any
other Insteon command HA tries to send during the settle window is **buffered, not dropped**,
and written in its original order as soon as the modem reports its cleanups finished (or the
window ends; a watchdog releases it after `settle_max + 2` s no matter what). This is what lets
the modem complete its own cleanups. Without it, `fast_scene_*` still avoids the status sweep but
other HA traffic may interrupt the modem's cleanups. Start with it off and turn it on after testing.

## Services

### `fast_scene_on` / `fast_scene_off`

```yaml
action: insteon_plus.fast_scene_on
data:
  group: 20
  fast: false          # true = 0x12/0x14 group fast on/off (ignore ramp rates)
  hold_traffic: true   # optional, overrides the configured default
response_variable: scene
```

Response (abridged):

```yaml
modem_ack: true
cleanup_report: ack            # ack = modem finished its cleanups, nak = modem aborted them, none = timer ran out
settle_secs: 3.1
cleanup_acks: [..]             # members that ACKed the modem's cleanup
cleanup_failures: [..]         # members the modem reported as failed (0x56); their states were NOT changed
failed_entity_ids: [..]        # same, as HA entity ids, ready for a retry/verify step
states_set: {"AA.BB.CC/1": 0, ...}
held_messages: 2
```

States are set the same way pyinsteon itself pre-sets responders after a button press:
`data1` of the responder's link for ON, 0 for OFF. Members whose cleanup failed are left alone.

### `fast_on` / `fast_off`

```yaml
action: insteon_plus.fast_on
data:
  entity_id: light.some_insteon_dimmer   # or address: AA.BB.CC (+ group:)
  on_level: 255
```

Relays (on/off-only devices) have no fast mode in pyinsteon and are refused.

### `send_raw`

```yaml
action: insteon_plus.send_raw
data:
  address: AA.BB.CC
  cmd1: "0x19"
  cmd2: "0x00"
  # user_data: [1, 0, 0]   # makes it extended; checksum added unless checksum: none / 14 bytes given
  wait: 2
response_variable: raw
```

Safety rules:

* Addresses in `protected_addresses` are always refused (no per-call override).
* The modem's own address is refused.
* Link-database / memory writes need `allow_aldb_write: true` on the call:
  0x01, 0x02 (assign/delete group), 0x09, 0x0A (linking modes), 0x28, 0x29, 0x2D (set MSB / poke),
  0x03 with cmd2 0x04/0x05, and 0x2F with D2 = 0x02 (ALDB write).
* 0x34 (factory reset) is always refused.
* Every raw send is logged at WARNING with its address and bytes.

## How it hooks in (and what can break)

It does not open its own modem connection; it uses the pyinsteon objects the core integration
already created. These are the pyinsteon internals it relies on, all checked against 1.8.1:

* `pyinsteon.devices` (device table, modem, cached link tables)
* `pyinsteon.managers.scene_manager.async_get_scene` and `scene_states`
* `pyinsteon.handlers.send_all_link.SendAllLinkCommandHandler`, `AllLinkCleanupStatusReport`, `AllLinkCleanupFailureReport`
* `pyinsteon.protocol.messages.outbound.send_standard` / `send_extended` / `outbound_write_manager.protocol_write` (wrapped only while `hold_traffic` is active)
* a read-only pypubsub `ALL_TOPICS` listener while a command waits for replies

A pyinsteon upgrade can change any of these, which is why the version gate exists.

## Tests

```
pip install -r requirements_test.txt
pytest
```

The engine tests run real pyinsteon 1.8.1 against a scripted fake PLM (no hardware).

## License

MIT. Copyright (c) 2026 Joel Danowitz. See [LICENSE](LICENSE).
