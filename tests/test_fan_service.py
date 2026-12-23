import json
import re
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from nazman import fan_service
from nazman.fan_service import DiskReading, FanController, curve_pct, next_pct, read_bay_disk
from nazman.managers.alert_manager import AlertManager
from nazman.utils import ugreen
from nazman.utils.exceptions import NAZManError


def fan_status(cpu_auto=True, case_rpm=800, nvme=(40,)):
    return {
        "fans": {
            "cpu": {"role": "cpu", "rpm": 1000, "pct": None, "auto": cpu_auto},
            "case": {"role": "case", "rpm": case_rpm, "pct": 45, "auto": False},
        },
        "nvme": list(nvme),
    }


class Rig:
    """A controller with fake disks and a recording fan tool."""

    def __init__(self, monkeypatch, readings, status=None):
        self.readings = readings
        self.sets = []
        self.status = AsyncMock(return_value=status or fan_status())
        self.restore = AsyncMock()

        async def set_case(pct):
            self.sets.append(pct)

        async def read(name):
            return self.readings[name]

        monkeypatch.setattr(ugreen, "bay_disks", lambda: {i + 1: n for i, n in enumerate(self.readings)})
        monkeypatch.setattr(ugreen, "read_fan_status", self.status)
        monkeypatch.setattr(ugreen, "set_case_fan", set_case)
        monkeypatch.setattr(ugreen, "fans_to_automatic", self.restore)
        monkeypatch.setattr(fan_service, "read_bay_disk", read)
        monkeypatch.setattr(fan_service, "io_counters", lambda name: None)
        self.controller = FanController()


@pytest.mark.parametrize("temp,pct", [
    (20, 30), (35, 30), (40, 45), (42, 55), (45, 70), (47, 82), (50, 100), (63, 100),
])
def test_curve(temp, pct):
    assert curve_pct(temp) == pct


def test_speeds_up_at_once_and_slows_down_gradually():
    assert next_pct(30, 100) == 100
    assert next_pct(100, 30) == 95
    assert next_pct(45, 42) == 45
    assert next_pct(33, 30) == 30


async def test_hottest_bay_disk_sets_the_speed(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(40), "sdb": DiskReading(47)})
    state = await rig.controller.step()
    assert rig.sets == [82]
    assert state["hottest"] == 47 and state["faults"] == []


async def test_unreadable_awake_disk_means_full_speed(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(36), "sdb": DiskReading(error="timeout")})
    state = await rig.controller.step()
    assert rig.sets == [100]
    assert "bay 2" in state["faults"][0]


async def test_sleeping_disks_are_not_a_fault(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(asleep=True)})
    state = await rig.controller.step()
    assert rig.sets == [30] and state["faults"] == []


async def test_unreadable_fan_controller_means_full_speed(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(36)})
    rig.status.side_effect = NAZManError("controller timeout")
    state = await rig.controller.step()
    assert rig.sets == [100] and state["faults"] == ["controller timeout"]


async def test_stopped_case_fan_is_a_fault(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(36)}, fan_status(case_rpm=0))
    state = await rig.controller.step()
    assert rig.sets == [100] and "not turning" in state["faults"][0]


async def test_hot_nvme_forces_full_speed_until_it_cools(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(36)}, fan_status(nvme=(40, 70)))
    await rig.controller.step()
    rig.status.return_value = fan_status(nvme=(66,))
    await rig.controller.step()
    rig.status.return_value = fan_status(nvme=(64,))
    await rig.controller.step()
    assert rig.sets == [100, 100, 95]


async def test_cpu_fan_is_handed_back_to_automatic(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(40)}, fan_status(cpu_auto=False))
    await rig.controller.step()
    rig.restore.assert_awaited_once()
    assert rig.sets == [100, 100, 45]


async def test_failed_set_is_reported(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(40)})
    monkeypatch.setattr(ugreen, "set_case_fan", AsyncMock(side_effect=NAZManError("no tool")))
    assert (await rig.controller.step())["faults"] == ["no tool"]


async def test_broken_config_does_not_stop_cooling(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(40)})
    with patch("nazman.fan_service.get_settings", side_effect=PermissionError):
        await rig.controller.step()
    assert rig.sets == [45]


async def test_idle_disk_is_not_reread(monkeypatch):
    rig = Rig(monkeypatch, {"sda": DiskReading(40)})
    monkeypatch.setattr(fan_service, "io_counters", lambda name: "same")
    await rig.controller.step()
    rig.readings["sda"] = DiskReading(48)
    assert (await rig.controller.step())["hottest"] == 40
    monkeypatch.setattr(fan_service, "io_counters", lambda name: "changed")
    assert (await rig.controller.step())["hottest"] == 48


@pytest.mark.parametrize("stdout,rc,expected", [
    (json.dumps({"temperature": {"current": 44}}), 0, DiskReading(44)),
    (json.dumps({"temperature": {"current": 51}}), 8, DiskReading(51)),
    ("{}", 3, DiskReading(asleep=True)),
])
async def test_read_bay_disk(stdout, rc, expected):
    with patch("nazman.fan_service.run_command", AsyncMock(return_value=(stdout, "", rc))) as run:
        assert await read_bay_disk("sda") == expected
    assert "standby,3" in run.call_args[0][0]


@pytest.mark.parametrize("stdout", ["", "{}", "not json", '{"temperature": {"current": 0}}'])
async def test_read_bay_disk_reports_unusable_output(stdout):
    with patch("nazman.fan_service.run_command", AsyncMock(return_value=(stdout, "", 2))):
        assert (await read_bay_disk("sda")).error


def test_bay_disks_ignores_usb_and_nvme(tmp_path):
    devices = {
        "sda": "pci0000:00/0000:01:00.0/ata1/host0/target0:0:0/0:0:0:0/block/sda",
        "sdd": "pci0000:00/0000:01:00.0/ata4/host3/target3:0:0/3:0:0:0/block/sdd",
        "sde": "pci0000:00/0000:00:08.1/usb2/2-1/2-1:1.0/host4/target4:0:0/4:0:0:0/block/sde",
        "nvme0n1": "pci0000:00/0000:00:01.4/nvme/nvme0/nvme0n1",
    }
    block = tmp_path / "block"
    block.mkdir()
    for name, path in devices.items():
        target = tmp_path / "devices" / path
        target.mkdir(parents=True)
        (block / name).symlink_to(target)
    assert ugreen.bay_disks(str(block)) == {1: "sda", 4: "sdd"}


async def test_fan_status_parses_the_tool_output():
    raw = {
        "fans": [{"role": "cpu", "rpm": 1026, "pct": None, "auto": True},
                 {"role": "case", "rpm": 816, "pct": 40, "auto": False}],
        "sensors": {"nvme": [{"name": "nvme0", "temp": 31}]},
    }
    with patch("nazman.utils.ugreen.run_command", AsyncMock(return_value=(json.dumps(raw), "", 0))):
        status = await ugreen.read_fan_status()
    assert status["fans"]["case"]["rpm"] == 816 and status["nvme"] == [31]


@pytest.mark.parametrize("raw", [{"chip_error": "timeout"}, {"fans": []}])
async def test_fan_status_rejects_an_unusable_answer(raw):
    with patch("nazman.utils.ugreen.run_command", AsyncMock(return_value=(json.dumps(raw), "", 0))):
        with pytest.raises(NAZManError):
            await ugreen.read_fan_status()


def test_fan_problem(tmp_path):
    unit, state = tmp_path / "unit", tmp_path / "state.json"

    def problem(**fields):
        if fields:
            state.write_text(json.dumps({"updated": time.time(), "faults": [], **fields}))
        return ugreen.fan_problem(str(state), str(unit))

    assert problem() is None
    unit.symlink_to("/nonexistent")
    assert "not running" in problem()
    assert problem(updated=time.time()) is None
    assert "stopped responding" in problem(updated=time.time() - 600)
    assert problem(faults=["x"], fault_since=time.time()) is None
    assert problem(faults=["x"], fault_since=time.time() - 90) == "x"


async def test_fan_problem_is_alerted():
    manager = AlertManager()
    manager.notify = AsyncMock()
    with patch("nazman.managers.alert_manager.fan_problem", return_value="the fan service is not running"):
        await manager._check_fan()
    assert "not running" in manager.notify.call_args[0][1]


def test_setup_script_matches_the_code():
    script = (Path(__file__).parents[1] / "fan-setup.sh").read_text()
    assert f'"{ugreen.SUPPORTED_MODEL}"' in script
    assert f"ExecStopPost={ugreen.UGREEN_TOOL} fan set case 100" in script
    assert f"RuntimeDirectory={Path(ugreen.FAN_STATE_PATH).parent.name}\n" in script
    assert re.search(r'^TOOL_SHA256="[0-9a-f]{64}"$', script, re.M)
    watchdog = int(re.search(r"WatchdogSec=(\d+)", script).group(1))
    assert watchdog > 3 * fan_service.POLL_SECONDS
