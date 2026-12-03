"""Home Assistant glue tests (needs pytest-homeassistant-custom-component)."""

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.exceptions import ServiceValidationError  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.setup import async_setup_component  # noqa: E402

DOMAIN = "insteon_plus"


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations):
    """Point the harness's custom_components package at this repo's integration."""
    import os
    import sys

    import custom_components

    ours = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "custom_components")
    if ours not in custom_components.__path__:
        custom_components.__path__.append(ours)
    yield
    for name in [n for n in sys.modules if n.startswith("custom_components.insteon_plus")]:
        sys.modules.pop(name, None)


@pytest.fixture
def no_insteon_dep(monkeypatch):
    """Don't require the real core insteon integration (needs a modem config entry)."""
    import homeassistant.loader as loader

    orig = loader.Integration.dependencies

    def deps(self):
        return [] if self.domain == DOMAIN else orig.fget(self)

    monkeypatch.setattr(loader.Integration, "dependencies", property(deps))


BASE = {
    "protected_addresses": ["11.22.06", "aabbcc"],
    "raw_commands_enabled": True,
    "fast_scenes_enabled": True,
    "fast_commands_enabled": True,
    "settle_per_member": 0.2,
    "settle_base": 0.5,
    "settle_max": 3,
}


async def _setup(hass, conf):
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: conf})
    await hass.async_block_till_done()


async def test_not_configured_registers_nothing(hass, no_insteon_dep):
    assert await async_setup_component(hass, DOMAIN, {})
    assert not hass.services.has_service(DOMAIN, "send_raw")


async def test_version_gate(hass, no_insteon_dep, monkeypatch):
    from custom_components.insteon_plus import engine

    monkeypatch.setattr(engine, "pyinsteon_version", lambda: "9.9.9")
    await _setup(hass, BASE)
    assert not hass.services.has_service(DOMAIN, "send_raw")


async def test_disabled_by_default(hass, no_insteon_dep, plm):
    await _setup(hass, {})
    for svc, data in (
        ("send_raw", {"address": "11.22.01", "cmd1": 0x19}),
        ("fast_scene_on", {"group": 20}),
        ("fast_on", {"address": "11.22.01"}),
    ):
        with pytest.raises(ServiceValidationError, match="disabled"):
            await hass.services.async_call(DOMAIN, svc, data, blocking=True, return_response=True)
    assert plm.sent == []


async def test_raw_protected_and_aldb(hass, no_insteon_dep, plm):
    await _setup(hass, BASE)
    with pytest.raises(ServiceValidationError, match="protected"):
        await hass.services.async_call(
            DOMAIN, "send_raw", {"address": "11.22.06", "cmd1": "0x11", "cmd2": 255}, blocking=True, return_response=True
        )
    with pytest.raises(ServiceValidationError, match="allow_aldb_write"):
        await hass.services.async_call(
            DOMAIN, "send_raw",
            {"address": "11.22.01", "cmd1": "0x2F", "user_data": [0, 2, 0x0F, 0xFF, 8]},
            blocking=True, return_response=True,
        )
    assert plm.sent == []
    res = await hass.services.async_call(
        DOMAIN, "send_raw", {"address": "112201", "cmd1": "0x48", "wait": 0.3}, blocking=True, return_response=True
    )
    assert res["modem_ack"] == "ack" and res["device_reply"] == "direct_ack"


async def test_fast_scene_response_and_states(hass, no_insteon_dep, plm):
    from pyinsteon import devices

    reg = er.async_get(hass)
    reg.async_get_or_create("light", "insteon", "112202", suggested_object_id="dimmer_2")
    plm.cleanup_members = ["11.22.01", "11.22.02", "11.22.04"]
    plm.cleanup_failures = ["11.22.02"]
    await _setup(hass, BASE)
    res = await hass.services.async_call(DOMAIN, "fast_scene_on", {"group": 3}, blocking=True, return_response=True)
    assert res["modem_ack"] and res["cleanup_failures"] == ["11.22.02"]
    assert res["failed_entity_ids"] == ["light.dimmer_2"]
    assert devices["11.22.04"].groups[4].value == 0
    assert sum(1 for _, f in plm.sent if f[1] == 0x62) == 0


async def test_fast_scene_protected_member_refused(hass, no_insteon_dep, plm):
    conf = dict(BASE, protected_addresses=["11.22.03"])
    await _setup(hass, conf)
    with pytest.raises(ServiceValidationError, match="protected"):
        await hass.services.async_call(DOMAIN, "fast_scene_on", {"group": 20}, blocking=True, return_response=True)
    assert plm.sent == []


async def test_fast_on_entity_and_protected(hass, no_insteon_dep, plm):
    # NB: pyinsteon device handlers from earlier tests (other event loops) stay
    # subscribed to known command topics; this test runs last on purpose.
    reg = er.async_get(hass)
    reg.async_get_or_create("light", "insteon", "112201", suggested_object_id="dimmer_1")
    await _setup(hass, BASE)
    res = await hass.services.async_call(
        DOMAIN, "fast_on", {"entity_id": "light.dimmer_1"}, blocking=True, return_response=True
    )
    assert res["ok"] and [f[6] for _, f in plm.sent] == [0x12]
    with pytest.raises(ServiceValidationError, match="protected"):
        await hass.services.async_call(DOMAIN, "fast_on", {"address": "11.22.06"}, blocking=True, return_response=True)
    with pytest.raises(ServiceValidationError, match="no fast mode"):
        await hass.services.async_call(DOMAIN, "fast_off", {"address": "11.22.03"}, blocking=True, return_response=True)
