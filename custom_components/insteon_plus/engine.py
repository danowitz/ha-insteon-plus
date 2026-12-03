"""pyinsteon-level logic for Insteon Plus.

Everything here talks to the pyinsteon objects that Home Assistant's core
`insteon` integration already created (pyinsteon keeps them in module-level
singletons such as `pyinsteon.devices`). Nothing here imports Home Assistant,
so it can be unit-tested against pyinsteon alone.

Written against pyinsteon 1.8.1. The pieces that go beyond pyinsteon's
documented device API are kept in this file and listed in README.md:
  * `outbound_write_manager.protocol_write` (wrapped temporarily to hold traffic)
  * pypubsub `ALL_TOPICS` listener (read-only tap used to collect replies)
  * `scene_manager.async_get_scene` / `scene_states` (cached link data, no traffic)
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import logging
import time
import weakref
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from pubsub import pub

from .safety import normalize_address, settle_window

_LOGGER = logging.getLogger(__name__)

MSG_ID_SEND_ALL_LINK = 0x61
CLEANUP_ACK_SUFFIX = "all_link_cleanup_ack"

# One fast scene at a time per event loop; a second call waits for the first.
_SCENE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _scene_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _SCENE_LOCKS.get(loop)
    if lock is None:
        lock = _SCENE_LOCKS[loop] = asyncio.Lock()
    return lock


def pyinsteon_version() -> str | None:
    """Return the installed pyinsteon version, or None."""
    try:
        return importlib.metadata.version("pyinsteon")
    except importlib.metadata.PackageNotFoundError:
        return None


def _addr_id(address: str) -> str:
    """'AA.BB.CC' -> 'aabbcc' (pyinsteon Address.id form used in topics)."""
    return normalize_address(address).replace(".", "").lower()


def _devices():
    from pyinsteon import devices  # pylint: disable=import-outside-toplevel

    return devices


def modem_address() -> str | None:
    """Address of the modem pyinsteon is connected to, if any."""
    modem = getattr(_devices(), "modem", None)
    if modem is None:
        return None
    return normalize_address(str(modem.address))


# --------------------------------------------------------------------------
# Reply tap
# --------------------------------------------------------------------------


class ReplyTap:
    """Collect pyinsteon pubsub messages that mention given addresses.

    Read-only: it only listens. Subscribed to pubsub ALL_TOPICS for the life of
    a `with` block.
    """

    def __init__(self, address_ids: Iterable[str], predicate: Callable[[str], bool] | None = None):
        self._ids = {a.lower() for a in address_ids}
        self._pred = predicate
        self.records: list[dict[str, Any]] = []
        self._t0 = time.monotonic()
        self.event = asyncio.Event()

    def _listener(self, topic=pub.AUTO_TOPIC, **kwargs):
        name = topic.getName()
        parts = name.split(".")
        if self._ids and not self._ids.intersection(parts):
            return
        if self._pred is not None and not self._pred(name):
            return
        rec = {"t": round(time.monotonic() - self._t0, 3), "topic": name}
        for key in ("cmd1", "cmd2", "group", "hops_left"):
            if key in kwargs and kwargs[key] is not None:
                rec[key] = int(kwargs[key])
        user_data = kwargs.get("user_data")
        if user_data is not None:
            try:
                rec["user_data"] = list(bytes(user_data))
            except Exception:  # noqa: BLE001
                rec["user_data"] = str(user_data)
        target = kwargs.get("target")
        if target is not None:
            rec["target"] = str(target)
        self.records.append(rec)
        self.event.set()

    def __enter__(self):
        pub.subscribe(self._listener, pub.ALL_TOPICS)
        return self

    def __exit__(self, *exc):
        try:
            pub.unsubscribe(self._listener, pub.ALL_TOPICS)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("ReplyTap unsubscribe failed", exc_info=True)
        return False


# --------------------------------------------------------------------------
# Traffic hold
# --------------------------------------------------------------------------


class TrafficHold:
    """Temporarily buffer pyinsteon's outbound writes (nothing is dropped).

    While active, every message pyinsteon tries to queue for the modem is kept
    in a local list, except messages that `allow(msg)` accepts. On release the
    original writer is restored and the held messages are queued in their
    original order and priority. A watchdog releases the hold after
    `max_seconds` even if the caller never does.
    """

    def __init__(self, allow: Callable[[Any], bool], max_seconds: float):
        from pyinsteon.protocol.messages.outbound import (  # pylint: disable=import-outside-toplevel
            outbound_write_manager,
        )

        self._mgr = outbound_write_manager
        self._allow = allow
        self._max = max_seconds
        self._orig = None
        self._held: list[tuple[Any, int]] = []
        self._watchdog: asyncio.TimerHandle | None = None
        self.active = False
        self.released_by_watchdog = False

    @property
    def held_count(self) -> int:
        return len(self._held)

    def _write(self, msg, priority):
        try:
            allowed = self._allow(msg)
        except Exception:  # noqa: BLE001
            allowed = False
        if allowed:
            self._orig(msg=msg, priority=priority)
        else:
            self._held.append((msg, priority))

    def start(self) -> None:
        if self.active:
            return
        self._orig = self._mgr.protocol_write
        if self._orig is None:
            raise RuntimeError("pyinsteon has no modem writer (modem not connected?)")
        self._mgr.protocol_write = self._write
        self.active = True
        loop = asyncio.get_running_loop()
        self._watchdog = loop.call_later(self._max, self._watchdog_release)

    def _watchdog_release(self) -> None:
        if self.active:
            _LOGGER.warning("insteon_plus: traffic hold hit its %.1f s cap; releasing", self._max)
            self.released_by_watchdog = True
            self.release()

    def release(self) -> int:
        """Restore the writer and replay held messages. Returns how many were replayed."""
        if not self.active:
            return 0
        self.active = False
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None
        # Only put the original back if nobody replaced the writer meanwhile.
        if self._mgr.protocol_write == self._write:
            self._mgr.protocol_write = self._orig
        writer = self._mgr.protocol_write
        held, self._held = self._held, []
        for msg, priority in held:
            try:
                writer(msg=msg, priority=priority)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("insteon_plus: failed to replay a held modem message")
        return len(held)

    async def __aenter__(self):
        self.start()
        return self

    async def __aexit__(self, *exc):
        self.release()
        return False


# --------------------------------------------------------------------------
# Raw command
# --------------------------------------------------------------------------


async def async_send_raw(
    address: str,
    cmd1: int,
    cmd2: int,
    user_data: list[int] | None = None,
    checksum: str = "auto",
    wait: float = 2.0,
    hops: int = 3,
    priority: int = 5,
) -> dict[str, Any]:
    """Send one direct standard/extended message and collect replies for `wait` s.

    Safety checks are the caller's job (see safety.check_raw_command).
    """
    from pyinsteon.address import Address  # pylint: disable=import-outside-toplevel
    from pyinsteon.constants import MessageFlagType  # pylint: disable=import-outside-toplevel
    from pyinsteon.data_types.message_flags import MessageFlags  # pylint: disable=import-outside-toplevel
    from pyinsteon.data_types.user_data import UserData  # pylint: disable=import-outside-toplevel
    from pyinsteon.protocol.messages.outbound import (  # pylint: disable=import-outside-toplevel
        send_extended,
        send_standard,
    )

    addr = Address(normalize_address(address))
    extended = user_data is not None
    flags = MessageFlags.create(MessageFlagType.DIRECT, extended, hops, hops)
    result: dict[str, Any] = {
        "address": normalize_address(address),
        "cmd1": cmd1,
        "cmd2": cmd2,
        "extended": extended,
    }
    tap = ReplyTap([addr.id])
    t0 = time.monotonic()
    with tap:
        if extended:
            ud_bytes = bytearray(14)
            ud_bytes[: len(user_data)] = bytes(user_data)
            ud = UserData(ud_bytes)
            if checksum in ("auto", "v1") and len(user_data) < 14:
                ud.set_checksum(cmd1, cmd2)
            elif checksum == "crc":
                ud.set_crc(cmd1, cmd2)
            result["user_data_sent"] = list(bytes(ud))
            send_extended(
                address=addr, cmd1=cmd1, cmd2=cmd2, user_data=ud, flags=flags, priority=priority
            )
        else:
            send_standard(address=addr, cmd1=cmd1, cmd2=cmd2, flags=flags, priority=priority)
        await asyncio.sleep(max(0.2, min(float(wait), 10.0)))
    result["elapsed"] = round(time.monotonic() - t0, 3)
    result["replies"] = tap.records
    result["modem_ack"] = _first_prefix(tap.records, ("ack", "nak"))
    result["device_reply"] = _first_suffix(tap.records, ("direct_ack", "direct_nak"))
    return result


def _first_prefix(records, prefixes):
    for rec in records:
        head = rec["topic"].split(".", 1)[0]
        if head in prefixes:
            return head
    return None


def _first_suffix(records, suffixes):
    for rec in records:
        tail = rec["topic"].rsplit(".", 1)[-1]
        if tail in suffixes:
            return tail
    return None


# --------------------------------------------------------------------------
# Fast scene
# --------------------------------------------------------------------------


@dataclass
class SceneMember:
    """One responder link of a modem scene."""

    address: str  # 'AA.BB.CC'
    data1: int
    data2: int
    data3: int


@dataclass
class FastSceneResult:
    """Outcome of a fast scene call."""

    group: int
    on: bool
    fast: bool
    members: list[str] = field(default_factory=list)
    modem_ack: bool = False
    cleanup_report: str = "none"  # ack | nak | none
    settle_window: float = 0.0
    settle_secs: float = 0.0
    hold_traffic: bool = False
    held_messages: int = 0
    released_by_watchdog: bool = False
    cleanup_acks: list[str] = field(default_factory=list)
    cleanup_failures: list[str] = field(default_factory=list)
    states_set: dict[str, int] = field(default_factory=dict)
    states_skipped: dict[str, str] = field(default_factory=dict)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


async def async_scene_members(group: int) -> list[SceneMember]:
    """Responder links for a modem group, from pyinsteon's cached link tables (no traffic)."""
    from pyinsteon.managers import scene_manager  # pylint: disable=import-outside-toplevel

    scene = await scene_manager.async_get_scene(group)
    members: list[SceneMember] = []
    for addr, links in scene.get("devices", {}).items():
        for link in links:
            members.append(
                SceneMember(normalize_address(str(addr)), int(link.data1), int(link.data2), int(link.data3))
            )
    return members


def modem_controller_targets(group: int) -> set[str]:
    """Addresses the modem's own link table lists as controller targets for `group`."""
    modem = _devices().modem
    out = set()
    for rec in modem.aldb.find(group=group, is_controller=True, in_use=True):
        out.add(normalize_address(str(rec.target)))
    return out


def _set_expected_state(device, member: SceneMember, on: bool) -> str | None:
    """Mirror pyinsteon 1.8.1 device_link_manager._set_expected_state.

    Returns None on success or a reason string when skipped.
    """
    if getattr(device, "cat", None) not in (0x01, 0x02):
        return f"category {getattr(device, 'cat', None)} not a lighting device"
    value = member.data1 if on else 0
    group = member.data3
    groups = device.groups
    if group == 0 and len(groups) == 1:
        group = next(iter(groups))
    state = groups.get(group)
    if state is None:
        return f"device has no group {group}"
    state.value = value
    return None


async def async_fast_scene(
    group: int,
    on: bool,
    *,
    fast: bool = False,
    hold_traffic: bool = False,
    settle_per_member: float,
    settle_base: float,
    settle_max: float,
    members: list[SceneMember] | None = None,
) -> FastSceneResult:
    """Send a modem group broadcast, let the PLM finish its cleanups, set states from links.

    No status requests are sent. Members whose cleanup failed (0x56 report) are
    left untouched and listed in `cleanup_failures` so the caller can decide
    what to do with them.
    """
    from pyinsteon.handlers.all_link_cleanup_failure_report import (  # pylint: disable=import-outside-toplevel
        AllLinkCleanupFailureReport,
    )
    from pyinsteon.handlers.all_link_cleanup_status_report import (  # pylint: disable=import-outside-toplevel
        AllLinkCleanupStatusReport,
    )
    from pyinsteon.handlers.send_all_link import (  # pylint: disable=import-outside-toplevel
        SendAllLinkCommandHandler,
    )
    from pyinsteon.constants import ResponseStatus  # pylint: disable=import-outside-toplevel

    devices = _devices()
    result = FastSceneResult(group=group, on=on, fast=fast, hold_traffic=hold_traffic)
    if members is None:
        members = await async_scene_members(group)
    member_addrs = sorted({m.address for m in members})
    result.members = member_addrs
    window = settle_window(len(member_addrs), settle_per_member, settle_base, settle_max)
    result.settle_window = window

    cmd1 = (0x12 if on else 0x14) if fast else (0x11 if on else 0x13)

    done = asyncio.Event()
    failures: list[str] = []

    def _on_status(success: bool) -> None:
        result.cleanup_report = "ack" if success else "nak"
        done.set()

    def _on_failure(success: bool, group: int, target) -> None:  # noqa: ARG001
        if group == result.group:
            try:
                failures.append(normalize_address(str(target)))
            except ValueError:
                failures.append(str(target))

    member_ids = {a.replace(".", "").lower() for a in member_addrs}

    def _is_cleanup_ack(name: str) -> bool:
        return name.endswith(CLEANUP_ACK_SUFFIX)

    status_handler = AllLinkCleanupStatusReport()
    failure_handler = AllLinkCleanupFailureReport()
    status_handler.subscribe(_on_status)
    failure_handler.subscribe(_on_failure)

    def _allow(msg) -> bool:
        return (
            int(getattr(msg, "message_id", -1)) == MSG_ID_SEND_ALL_LINK
            and int(getattr(msg, "group", -1)) == group
        )

    hold = TrafficHold(_allow, max_seconds=window + 2.0) if hold_traffic else None
    tap = ReplyTap(member_ids, predicate=_is_cleanup_ack)
    async with _scene_lock():
        t0 = time.monotonic()
        try:
            with tap:
                if hold is not None:
                    hold.start()
                try:
                    status = await SendAllLinkCommandHandler().async_send(
                        group=group, cmd1=cmd1, cmd2=0x00
                    )
                    result.modem_ack = status == ResponseStatus.SUCCESS
                    if result.modem_ack:
                        try:
                            await asyncio.wait_for(done.wait(), timeout=window)
                        except asyncio.TimeoutError:
                            pass
                finally:
                    if hold is not None:
                        result.released_by_watchdog = hold.released_by_watchdog
                        result.held_messages = hold.held_count
                        hold.release()
            result.settle_secs = round(time.monotonic() - t0, 3)
        finally:
            try:
                status_handler.unsubscribe(_on_status)
                failure_handler.unsubscribe(_on_failure)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("handler unsubscribe failed", exc_info=True)

    acked = set()
    for rec in tap.records:
        for part in rec["topic"].split("."):
            if part in member_ids:
                acked.add(normalize_address(part))
    result.cleanup_acks = sorted(acked)
    result.cleanup_failures = sorted(set(failures))

    if not result.modem_ack:
        result.error = "modem did not ACK the group command; no states changed"
        return result

    failed = set(result.cleanup_failures)
    for member in members:
        if member.address in failed:
            result.states_skipped[f"{member.address}/{member.data3}"] = "cleanup failed"
            continue
        device = devices[member.address]
        if device is None:
            result.states_skipped[f"{member.address}/{member.data3}"] = "not a known device"
            continue
        reason = _set_expected_state(device, member, on)
        if reason:
            result.states_skipped[f"{member.address}/{member.data3}"] = reason
        else:
            result.states_set[f"{member.address}/{member.data3}"] = member.data1 if on else 0

    try:
        from pyinsteon.managers import scene_manager  # pylint: disable=import-outside-toplevel

        scene_state = scene_manager.scene_states.get(group)
        if scene_state is not None:
            scene_state.set_state(on)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("scene state update skipped", exc_info=True)

    return result


# --------------------------------------------------------------------------
# Fast on / off
# --------------------------------------------------------------------------


async def async_fast_onoff(address: str, on: bool, group: int = 0, on_level: int = 0xFF) -> dict[str, Any]:
    """Fast on (0x12) / fast off (0x14) using the pyinsteon device API."""
    import inspect  # pylint: disable=import-outside-toplevel

    devices = _devices()
    addr = normalize_address(address)
    device = devices[addr]
    out: dict[str, Any] = {"address": addr, "on": on, "group": group}
    if device is None:
        out["error"] = "not a known device"
        return out
    method = device.async_on if on else device.async_off
    params = inspect.signature(method).parameters
    if "fast" not in params:
        out["error"] = (
            f"{type(device).__name__} has no fast mode in pyinsteon (on/off relay or "
            "non-lighting device); use the normal light/switch service"
        )
        return out
    if on:
        status = await device.async_on(on_level=on_level, group=group, fast=True)
    else:
        status = await device.async_off(group=group, fast=True)
    out["status"] = str(getattr(status, "name", status))
    out["ok"] = getattr(status, "name", "") == "SUCCESS"
    return out
