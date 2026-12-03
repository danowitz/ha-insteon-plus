"""Pure-python safety checks for Insteon Plus (no Home Assistant / pyinsteon imports)."""

from __future__ import annotations

import re
from dataclasses import dataclass

_ADDR_RE = re.compile(r"^[0-9a-fA-F]{6}$")


def normalize_address(value: str) -> str:
    """Return an Insteon address as 'AA.BB.CC' (upper case).

    Accepts 'aabbcc', 'AA.BB.CC', 'aa-bb-cc', 'aa bb cc'.
    Raises ValueError for anything else.
    """
    raw = re.sub(r"[.\-\s:]", "", str(value or ""))
    if not _ADDR_RE.match(raw):
        raise ValueError(f"not an Insteon address: {value!r}")
    raw = raw.upper()
    return f"{raw[0:2]}.{raw[2:4]}.{raw[4:6]}"


# Commands that write a device's link database or raw memory, or put the device
# into linking mode. Refused unless the caller sets allow_aldb_write.
#   0x01/0x02 assign/delete all-link group, 0x09/0x0A enter linking/unlinking,
#   0x28 set MSB (peek/poke address), 0x29 poke, 0x2D poke internal,
#   0x2F extended read/write ALDB when D2 == 0x02 (write).
#   0x03 cmd2 0x04/0x05 set all-link command alias / set all-link.
_ALDB_WRITE_CMD1 = {0x01, 0x02, 0x09, 0x0A, 0x28, 0x29, 0x2D}
_ALDB_RW_CMD1 = 0x2F
_PRODUCT_DATA_CMD1 = 0x03
_PRODUCT_DATA_WRITE_CMD2 = {0x04, 0x05}

# Refused always, no override.
_HARD_BLOCKED_CMD1 = {
    0x34: "factory reset (0x34) is never allowed",
}


@dataclass(frozen=True)
class Verdict:
    """Result of a safety check."""

    allowed: bool
    reason: str = ""
    aldb_write: bool = False


def classify_raw(cmd1: int, cmd2: int, user_data: list[int] | None) -> Verdict:
    """Classify a raw direct command without applying any flags."""
    for name, val in (("cmd1", cmd1), ("cmd2", cmd2)):
        if not isinstance(val, int) or not 0 <= val <= 0xFF:
            return Verdict(False, f"{name} must be 0-255")
    if user_data is not None:
        if len(user_data) > 14:
            return Verdict(False, "user_data has more than 14 bytes")
        if any((not isinstance(b, int)) or b < 0 or b > 0xFF for b in user_data):
            return Verdict(False, "user_data bytes must be 0-255")
    if cmd1 in _HARD_BLOCKED_CMD1:
        return Verdict(False, _HARD_BLOCKED_CMD1[cmd1])
    if cmd1 in _ALDB_WRITE_CMD1:
        return Verdict(True, f"cmd1 0x{cmd1:02X} writes link/memory data", aldb_write=True)
    if cmd1 == _PRODUCT_DATA_CMD1 and cmd2 in _PRODUCT_DATA_WRITE_CMD2:
        return Verdict(True, f"cmd 0x03/0x{cmd2:02X} writes link settings", aldb_write=True)
    if cmd1 == _ALDB_RW_CMD1:
        d2 = user_data[1] if user_data and len(user_data) > 1 else 0
        if d2 == 0x02:
            return Verdict(True, "0x2F with D2=0x02 is an ALDB write", aldb_write=True)
    return Verdict(True)


def check_raw_command(
    address: str,
    cmd1: int,
    cmd2: int,
    user_data: list[int] | None,
    *,
    protected: set[str] | frozenset[str],
    modem_address: str | None,
    allow_aldb_write: bool,
) -> Verdict:
    """Decide whether a raw direct command may be sent."""
    try:
        addr = normalize_address(address)
    except ValueError as err:
        return Verdict(False, str(err))
    if addr in protected:
        return Verdict(False, f"{addr} is a protected address")
    if modem_address and addr == normalize_address(modem_address):
        return Verdict(False, "refusing a direct message addressed to the modem itself")
    verdict = classify_raw(cmd1, cmd2, user_data)
    if not verdict.allowed:
        return verdict
    if verdict.aldb_write and not allow_aldb_write:
        return Verdict(
            False,
            f"{verdict.reason}; set allow_aldb_write: true to send it",
            aldb_write=True,
        )
    return verdict


def check_device_command(address: str, *, protected, modem_address: str | None) -> Verdict:
    """Decide whether fast_on/fast_off may target an address."""
    try:
        addr = normalize_address(address)
    except ValueError as err:
        return Verdict(False, str(err))
    if addr in protected:
        return Verdict(False, f"{addr} is a protected address")
    if modem_address and addr == normalize_address(modem_address):
        return Verdict(False, "the modem is not a valid target")
    return Verdict(True)


def settle_window(members: int, per_member: float, base: float, cap: float) -> float:
    """Seconds to hold other traffic after a group broadcast."""
    members = max(0, int(members))
    return round(min(cap, base + members * per_member), 3)
