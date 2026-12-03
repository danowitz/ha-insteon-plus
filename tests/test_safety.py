"""Safety rule tests (pure python)."""

import pytest

from insteon_plus.safety import (
    check_device_command,
    check_raw_command,
    classify_raw,
    normalize_address,
    settle_window,
)

PROTECTED = frozenset({"AA.BB.01", "AA.BB.02"})


@pytest.mark.parametrize("raw", ["aabb01", "AA.BB.01", "aa-bb-01", "aa bb 01", "AA:BB:01"])
def test_normalize(raw):
    assert normalize_address(raw) == "AA.BB.01"


@pytest.mark.parametrize("raw", ["", "aabb0", "zzbb01", "aabb0101", None])
def test_normalize_bad(raw):
    with pytest.raises(ValueError):
        normalize_address(raw)


def _chk(addr="11.22.33", cmd1=0x19, cmd2=0, ud=None, allow=False, modem="1A.1A.1A"):
    return check_raw_command(addr, cmd1, cmd2, ud, protected=PROTECTED, modem_address=modem, allow_aldb_write=allow)


def test_plain_command_allowed():
    assert _chk().allowed


@pytest.mark.parametrize("addr", ["aabb01", "AA.BB.02", "aa-bb-01"])
def test_protected_refused_even_with_flag(addr):
    v = _chk(addr=addr, allow=True)
    assert not v.allowed and "protected" in v.reason


def test_modem_refused():
    assert not _chk(addr="1a1a1a").allowed


@pytest.mark.parametrize("cmd1", [0x01, 0x02, 0x09, 0x0A, 0x28, 0x29, 0x2D])
def test_aldb_writes_need_flag(cmd1):
    assert not _chk(cmd1=cmd1).allowed
    assert _chk(cmd1=cmd1, allow=True).allowed


def test_2f_read_ok_write_needs_flag():
    assert _chk(cmd1=0x2F, ud=[0, 0x00, 0x0F, 0xFF, 1]).allowed
    v = _chk(cmd1=0x2F, ud=[0, 0x02, 0x0F, 0xFF, 8])
    assert not v.allowed and v.aldb_write
    assert _chk(cmd1=0x2F, ud=[0, 0x02, 0x0F, 0xFF, 8], allow=True).allowed


def test_set_all_link_needs_flag():
    assert not _chk(cmd1=0x03, cmd2=0x05).allowed
    assert _chk(cmd1=0x03, cmd2=0x00).allowed  # product data request is a read


def test_factory_reset_never():
    assert not _chk(cmd1=0x34, allow=True).allowed


@pytest.mark.parametrize("cmd1,cmd2,ud", [(256, 0, None), (0, -1, None), (0x2E, 0, [0] * 15), (0x2E, 0, [300])])
def test_ranges(cmd1, cmd2, ud):
    assert not classify_raw(cmd1, cmd2, ud).allowed


def test_device_command():
    assert check_device_command("11.22.33", protected=PROTECTED, modem_address="1A.1A.1A").allowed
    assert not check_device_command("aabb01", protected=PROTECTED, modem_address=None).allowed
    assert not check_device_command("1a1a1a", protected=PROTECTED, modem_address="1A.1A.1A").allowed


def test_settle_window():
    assert settle_window(25, 0.45, 1.0, 15.0) == 12.25
    assert settle_window(100, 0.45, 1.0, 15.0) == 15.0
    assert settle_window(0, 0.45, 1.0, 15.0) == 1.0
