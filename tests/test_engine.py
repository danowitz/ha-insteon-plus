"""Engine tests against real pyinsteon 1.8.1 with a scripted fake PLM."""

import asyncio

import pytest

from insteon_plus import engine

KW = dict(settle_per_member=0.2, settle_base=0.5, settle_max=3.0)


def _frames(plm, mid):
    return [f for _, f in plm.sent if f[1] == mid]


async def test_version():
    assert engine.pyinsteon_version() == "1.8.1"


async def test_scene_members_from_cache(plm):
    members = await engine.async_scene_members(3)
    assert {(m.address, m.data1, m.data3) for m in members} == {
        ("11.22.01", 0, 1), ("11.22.02", 26, 1), ("11.22.04", 0, 4)
    }
    assert engine.modem_controller_targets(20) == {"11.22.01", "11.22.03"}
    assert plm.sent == []  # reading the cached links sends nothing


async def test_fast_scene_on_sets_states_without_polling(plm):
    from pyinsteon import devices

    devices["11.22.01"].groups[1].value = 255
    devices["11.22.02"].groups[1].value = 0
    plm.cleanup_members = ["11.22.01", "11.22.02", "11.22.04"]
    res = await engine.async_fast_scene(3, True, **KW)
    assert res.modem_ack and res.cleanup_report == "ack"
    assert res.cleanup_acks == ["11.22.01", "11.22.02", "11.22.04"]
    assert res.cleanup_failures == []
    assert res.settle_secs < res.settle_window  # finished on the 0x58, not the timer
    assert devices["11.22.01"].groups[1].value == 0
    assert devices["11.22.02"].groups[1].value == 26
    assert devices["11.22.04"].groups[4].value == 0
    # exactly one frame written: the 0x61 broadcast. No 0x62 status requests.
    assert [f[:5] for _, f in plm.sent] == [bytes([0x02, 0x61, 3, 0x11, 0x00])]


async def test_fast_scene_off_and_fast_variant(plm):
    from pyinsteon import devices

    plm.cleanup_members = ["11.22.01", "11.22.03"]
    res = await engine.async_fast_scene(20, False, fast=True, **KW)
    assert res.modem_ack
    assert _frames(plm, 0x61)[0][:4] == bytes([0x02, 0x61, 20, 0x14])
    assert devices["11.22.03"].groups[1].value == 0
    assert res.states_set == {"11.22.01/1": 0, "11.22.03/1": 0}


async def test_cleanup_failure_left_alone(plm):
    from pyinsteon import devices

    devices["11.22.02"].groups[1].value = 0
    plm.cleanup_members = ["11.22.01", "11.22.02", "11.22.04"]
    plm.cleanup_failures = ["11.22.02"]
    res = await engine.async_fast_scene(3, True, **KW)
    assert res.cleanup_failures == ["11.22.02"]
    assert "11.22.02/1" in res.states_skipped
    assert devices["11.22.02"].groups[1].value == 0  # untouched


async def test_no_0x58_falls_back_to_timer(plm):
    plm.cleanup_members = ["11.22.01"]
    plm.send_0x58 = False
    res = await engine.async_fast_scene(20, True, **KW)
    assert res.cleanup_report == "none"
    assert res.settle_secs >= res.settle_window - 0.05


async def test_nak_0x58_reported(plm):
    plm.status_ok = False
    res = await engine.async_fast_scene(20, True, **KW)
    assert res.cleanup_report == "nak"


async def test_modem_nak_retry_then_ack(plm):
    plm.nak_first_0x61 = 2
    res = await engine.async_fast_scene(20, True, **KW)
    assert res.modem_ack
    assert len(_frames(plm, 0x61)) == 3


async def test_hold_traffic_buffers_and_replays_in_order(plm):
    from pyinsteon import devices

    plm.cleanup_members = ["11.22.01", "11.22.02", "11.22.04"]
    plm.cleanup_gap = 0.15

    async def other_traffic():
        await asyncio.sleep(0.05)
        # someone else (HA) turns a relay on and a dimmer off mid-scene
        asyncio.create_task(devices["11.22.03"].async_on())
        await asyncio.sleep(0.01)
        asyncio.create_task(devices["11.22.01"].async_off())

    task = asyncio.create_task(other_traffic())
    res = await engine.async_fast_scene(3, True, hold_traffic=True, **KW)
    await task
    await asyncio.sleep(0.3)
    assert res.held_messages == 2
    order = [f[1] for _, f in plm.sent]
    assert order[0] == 0x61
    # the held 0x62 frames were written only after the 0x58 arrived
    t_61 = plm.sent[0][0]
    later = [t for t, f in plm.sent if f[1] == 0x62]
    assert len(later) == 2 and min(later) >= t_61 + 3 * 0.15 - 0.05
    # writer restored
    from pyinsteon.protocol.messages.outbound import outbound_write_manager

    assert outbound_write_manager.protocol_write.__self__ is plm.protocol


async def test_hold_watchdog_releases(plm):
    from pyinsteon.protocol.messages.outbound import outbound_write_manager

    hold = engine.TrafficHold(lambda m: False, max_seconds=0.2)
    hold.start()
    from pyinsteon import devices

    task = asyncio.create_task(devices["11.22.03"].async_on())
    await asyncio.sleep(0.05)
    assert _frames(plm, 0x62) == []
    await asyncio.sleep(0.4)
    assert hold.released_by_watchdog and not hold.active
    assert len(_frames(plm, 0x62)) == 1
    await task
    assert outbound_write_manager.protocol_write.__self__ is plm.protocol


async def test_send_raw_standard(plm):
    res = await engine.async_send_raw("11.22.01", 0x19, 0x00, wait=0.3)
    f = _frames(plm, 0x62)
    assert len(f) == 1 and f[0][2:5] == bytes.fromhex("112201") and f[0][6:8] == b"\x19\x00"
    assert f[0][5] & 0x10 == 0  # standard
    assert res["modem_ack"] == "ack" and res["device_reply"] == "direct_ack"


async def test_send_raw_extended_checksum(plm):
    ud = [0x01, 0x00, 0x00]
    res = await engine.async_send_raw("11.22.04", 0x2E, 0x00, user_data=ud, wait=0.3)
    f = _frames(plm, 0x62)[0]
    assert len(f) == 22 and f[5] & 0x10
    body = f[6:22]
    assert sum(body) % 256 == 0  # v1 checksum makes cmd1+cmd2+D1..D14 == 0 mod 256
    assert res["user_data_sent"][:3] == ud


async def test_send_raw_no_reply(plm):
    plm.direct_reply = "none"
    res = await engine.async_send_raw("11.22.01", 0x19, 0x00, wait=0.3)
    assert res["modem_ack"] == "ack" and res["device_reply"] is None


async def test_fast_on_dimmer_uses_0x12(plm):
    res = await engine.async_fast_onoff("11.22.01", True)
    f = _frames(plm, 0x62)[0]
    assert f[6] == 0x12 and f[7] == 0xFF
    assert res["ok"]


async def test_fast_off_dimmer_uses_0x14(plm):
    res = await engine.async_fast_onoff("11.22.01", False)
    assert _frames(plm, 0x62)[0][6] == 0x14
    assert res["ok"]


async def test_fast_on_relay_refused(plm):
    res = await engine.async_fast_onoff("11.22.03", True)
    assert "error" in res and plm.sent == []
