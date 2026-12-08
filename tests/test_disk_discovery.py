"""Tests for exact device-size discovery (whole-surface test/wipe sizing).

lsblk's human-readable SIZE column rounds (sde's 10,000,831,348,736 bytes
report as "9.1T"), so a disk discovered from it carries a size larger than
the real device and whole-surface writes ENOSPC before reaching the true
end.  Discovery must take the exact figure from sysfs instead.
"""

import io
import json

import pytest
from unittest.mock import patch, AsyncMock

from nazman.managers.disk_manager import DiskManager
from nazman.utils import devices as devices_mod
from nazman.utils.devices import sysfs_device_size, read_slot_uuids
from nazman.utils.sizes import parse_size_to_bytes

_SECTORS = 19532873728
_EXACT = _SECTORS * 512
_HUMAN = "9.1T"


def test_sysfs_device_size_uses_512_byte_sector_units(monkeypatch):
    monkeypatch.setattr(devices_mod, "open",
                        lambda path: io.StringIO(f"{_SECTORS}\n"),
                        raising=False)
    assert sysfs_device_size("sde") == _EXACT


def test_sysfs_device_size_missing_device_returns_none(monkeypatch):
    def boom(path):
        raise OSError(2, "No such file or directory", path)

    monkeypatch.setattr(devices_mod, "open", boom, raising=False)
    assert sysfs_device_size("zzzz") is None


def _lsblk_payload(size_str):
    return json.dumps({"blockdevices": [{
        "name": "sde", "size": size_str, "type": "disk",
        "model": "HGST HUH721010ALE600", "serial": "2YHRB2BD",
        "rota": 1, "tran": "sata",
    }]})


def _discover_patches(exact_size):
    return (
        patch("nazman.managers.disk_manager.run_command",
              AsyncMock(return_value=(_lsblk_payload(_HUMAN), "", 0))),
        patch("nazman.managers.disk_manager.os_disk_names",
              AsyncMock(return_value=set())),
        patch("nazman.managers.disk_manager.resolve_by_id", return_value=None),
        patch("nazman.managers.disk_manager.sysfs_device_size",
              return_value=exact_size),
    )


async def test_discover_disks_prefers_exact_sysfs_size():
    p1, p2, p3, p4 = _discover_patches(_EXACT)
    with p1, p2, p3, p4:
        disks = await DiskManager().discover_disks()
    assert disks[0]["size_bytes"] == _EXACT


async def test_discover_disks_falls_back_to_parsed_lsblk_size():
    p1, p2, p3, p4 = _discover_patches(None)
    with p1, p2, p3, p4:
        disks = await DiskManager().discover_disks()
    assert disks[0]["size_bytes"] == parse_size_to_bytes(_HUMAN)


async def test_read_slot_uuids_requests_exact_byte_sizes():
    payload = json.dumps({"blockdevices": [{
        "name": "sde", "type": "disk",
        "children": [
            {"name": "sde1", "type": "part", "partlabel": "nazman:slot-1",
             "partuuid": "1111", "size": _EXACT},
        ],
    }]})
    captured = {}

    async def fake_run_command(cmd, **kwargs):
        captured["cmd"] = cmd
        return payload, "", 0

    with patch("nazman.utils.devices.run_command", fake_run_command):
        result = await read_slot_uuids(["/dev/sde"])

    assert "-b" in captured["cmd"]
    assert result["/dev/sde"]["partitions"][0]["size_bytes"] == _EXACT