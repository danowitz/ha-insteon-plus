"""Test harness: real pyinsteon 1.8.1 Protocol wired to a scripted fake PLM."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "custom_components"))

try:  # Home Assistant present: import the real package.
    import homeassistant  # noqa: F401
except ImportError:  # pyinsteon-only venv: load engine/safety without the HA glue.
    import types

    _pkg = types.ModuleType("insteon_plus")
    _pkg.__path__ = [os.path.join(ROOT, "custom_components", "insteon_plus")]
    sys.modules["insteon_plus"] = _pkg

MODEM = "1A.1A.1A"


def _b(addr: str) -> bytes:
    return bytes.fromhex(addr.replace(".", ""))


class FakePLM:
    """Minimal scripted PLM. Records every frame pyinsteon writes."""

    write_wait = 0.0

    def __init__(self):
        self.protocol = None
        self.sent: list[tuple[float, bytes]] = []
        self.t0 = None
        # scene behaviour
        self.cleanup_members: list[str] = []
        self.cleanup_failures: list[str] = []
        self.cleanup_gap = 0.02
        self.send_0x58 = True
        self.status_ok = True
        self.nak_first_0x61 = 0
        self.direct_reply = "ack"  # ack | nak | none

    # transport API used by pyinsteon Protocol
    def is_closing(self):
        return False

    def close(self):
        pass

    async def async_write(self, msg):
        loop = asyncio.get_running_loop()
        if self.t0 is None:
            self.t0 = loop.time()
        raw = bytes(msg)
        self.sent.append((round(loop.time() - self.t0, 3), raw))
        loop.create_task(self._respond(raw))

    def _rx(self, data: bytes):
        self.protocol.data_received(data)

    async def _respond(self, raw: bytes):
        from pyinsteon.constants import MessageFlagType
        from pyinsteon.data_types.message_flags import MessageFlags

        await asyncio.sleep(0.005)
        mid = raw[1]
        if mid == 0x61 and self.nak_first_0x61:
            self.nak_first_0x61 -= 1
            self._rx(raw + b"\x15")
            return
        self._rx(raw + b"\x06")
        if mid == 0x61:
            group, cmd1 = raw[2], raw[3]
            flags = bytes(MessageFlags.create(MessageFlagType.ALL_LINK_CLEANUP_ACK, False, 3, 3))
            for addr in self.cleanup_members:
                await asyncio.sleep(self.cleanup_gap)
                if addr in self.cleanup_failures:
                    continue
                self._rx(b"\x02\x50" + _b(addr) + _b(MODEM) + flags + bytes([cmd1, group]))
            for addr in self.cleanup_failures:
                self._rx(b"\x02\x56\x01" + bytes([group]) + _b(addr))
            if self.send_0x58:
                self._rx(b"\x02\x58" + (b"\x06" if self.status_ok else b"\x15"))
        elif mid == 0x62 and self.direct_reply != "none":
            addr = raw[2:5]
            cmd1, cmd2 = raw[6], raw[7]
            mtype = MessageFlagType.DIRECT_ACK if self.direct_reply == "ack" else MessageFlagType.DIRECT_NAK
            flags = bytes(MessageFlags.create(mtype, False, 3, 3))
            await asyncio.sleep(0.01)
            self._rx(b"\x02\x50" + addr + _b(MODEM) + flags + bytes([cmd1, cmd2]))


DEVICES = [
    # address, cat, subcat, scene groups -> (data1, data2, data3)
    ("11.22.01", 0x01, 0x20, {3: (0, 28, 1), 20: (255, 28, 1)}),  # SwitchLinc dimmer
    ("11.22.02", 0x01, 0x20, {3: (26, 28, 1)}),  # SwitchLinc dimmer, dims to 10%
    ("11.22.03", 0x02, 0x2A, {20: (255, 28, 1)}),  # SwitchLinc relay
    ("11.22.04", 0x01, 0x42, {3: (0, 31, 4)}),  # KeypadLinc button D
    ("11.22.05", 0x01, 0x2E, {}),  # FanLinc (not in scenes)
    ("11.22.06", 0x07, 0x00, {}),  # I/O Linc (valve-like)
]


def _rec(mem, controller, group, target, d1, d2, d3):
    return {
        "memory": mem, "in_use": True, "controller": controller, "high_water_mark": False,
        "bit5": True, "bit4": False, "group": group, "target": target.replace(".", "").lower(),
        "data1": d1, "data2": d2, "data3": d3,
    }


def write_saved_devices(path: str):
    out = []
    modem_aldb = {}
    mem = 0x1FFF
    for addr, cat, sub, groups in DEVICES:
        aldb = {}
        dmem = 0x0FFF
        for g, (d1, d2, d3) in groups.items():
            aldb[str(dmem)] = _rec(dmem, False, g, MODEM, d1, d2, d3)
            dmem -= 8
            modem_aldb[str(mem)] = _rec(mem, True, g, addr, 0, 0, 0)
            mem -= 8
        out.append({"address": addr.replace(".", "").lower(), "cat": cat, "subcat": sub,
                    "firmware": 0x45, "engine_version": 2, "aldb_status": 1, "aldb": aldb,
                    "properties": {}, "operating_flags": {}})
    out.append({"address": MODEM.replace(".", "").lower(), "cat": 3, "subcat": 0x15,
                "firmware": 0x9E, "engine_version": 255, "aldb_status": 1, "aldb": modem_aldb,
                "properties": {}, "operating_flags": {}})
    with open(os.path.join(path, "insteon_devices.json"), "w") as f:
        json.dump(out, f)


@pytest.fixture
async def plm(tmp_path):
    import pyinsteon
    from pyinsteon import devices
    from pyinsteon.device_types.plm import PLM
    from pyinsteon.protocol.protocol import Protocol

    write_saved_devices(str(tmp_path))
    # fresh device table
    devices._devices.clear()  # pylint: disable=protected-access
    import gc

    gc.collect()
    # pyinsteon keeps strong refs to every handler it ever subscribed; previous
    # tests' devices (bound to an old event loop) would otherwise answer too.
    from pubsub import pub as _pub
    import pyinsteon.utils as _pu

    _pub.unsubAll()
    getattr(_pu, "async_listeners", {}).clear()
    modem = PLM(MODEM, 0x03, 0x15, 0x9E)
    devices.modem = modem
    await devices.async_load(workdir=str(tmp_path), id_devices=0, load_modem_aldb=0)
    if not modem.aldb.is_loaded:
        # pyinsteon loads the modem ALDB from the saved file in async_load of the
        # saved manager on some versions; make sure it is present for tests.
        from pyinsteon.managers.saved_devices_manager import SavedDeviceManager, dict_to_aldb_record

        saved = json.load(open(os.path.join(str(tmp_path), "insteon_devices.json")))
        recs = [dict_to_aldb_record(r) for r in saved[-1]["aldb"].values()]
        modem.aldb.load_saved_records(1, recs)
    fake = FakePLM()
    proto = Protocol(connect_method=None)
    fake.protocol = proto
    proto.connection_made(fake)
    proto._start_writer()  # pylint: disable=protected-access
    modem.protocol = proto
    await asyncio.sleep(0.15)
    yield fake
    # let scripted replies and pyinsteon's response handlers finish
    await asyncio.sleep(0.4)
    proto._should_reconnect = False  # pylint: disable=protected-access
    await proto._stop_writer()  # pylint: disable=protected-access
    await asyncio.sleep(0.05)

try:
    import pytest_homeassistant_custom_component  # noqa: F401

    pytest_plugins = ["pytest_homeassistant_custom_component"]
except ImportError:
    pass


@pytest.fixture
def expected_lingering_tasks():
    """pyinsteon leaves short-lived listener tasks behind; that is not ours to fix."""
    return True
