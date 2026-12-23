import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nazman.models.disk import Disk
from nazman.services import panel_status
from nazman.services.panel_status import PanelStatusService, vdev_bay
from nazman.utils import front_panel as fp
from nazman.utils.exceptions import NAZManError

NOW = 1000.0


def looks(fan=None, now=NOW, starting=False, **status):
    return fp.decide({"updated": NOW, **status}, fan, now, starting)


@pytest.mark.parametrize("status,power", [
    ({}, fp.HEALTHY),
    ({"working": True}, fp.WORKING),
    ({"working": True, "waiting": True}, fp.WAITING),
    ({"waiting": True, "warning": True}, fp.WARNING),
    ({"warning": True, "failed": True}, fp.FAILED),
    ({"working": True, "bays": {"2": "warning"}}, fp.WARNING),
    ({"bays": {"1": "warning", "2": "failed"}}, fp.FAILED),
])
def test_most_serious_state_wins_the_power_light(status, power):
    assert looks(**status)["power"] == power


def test_only_the_bay_with_a_problem_is_lit():
    out = looks(working=True, bays={"3": "failed"})
    assert out["disk3"] == fp.FAILED
    assert {out[f"disk{b}"] for b in (1, 2, 4)} == {fp.OFF}


def test_hot_or_unreadable_disk_is_amber_but_a_sleeping_one_is_not():
    fan = {"disks": {"1": {"temp": 50, "asleep": False}, "2": {"temp": None, "asleep": False},
                     "3": {"temp": None, "asleep": True}, "4": {"temp": 49, "asleep": False}}}
    out = looks(fan)
    assert [out[f"disk{b}"] for b in fp.BAYS] == [fp.WARNING, fp.WARNING, fp.OFF, fp.OFF]


def test_failed_is_not_downgraded_by_heat():
    assert looks({"disks": {"1": {"temp": 60}}}, bays={"1": "failed"})["disk1"] == fp.FAILED


def test_find_blinks_until_it_expires():
    assert looks(find={"2": NOW + 5}, bays={"2": "failed"})["disk2"] == fp.FIND
    assert looks(find={"2": NOW - 5})["disk2"] == fp.OFF


def test_power_warns_when_the_web_app_stops():
    assert looks(now=NOW + 600, working=True)["power"] == fp.WARNING
    assert fp.decide(None, None, NOW)["power"] == fp.WARNING
    assert fp.decide(None, None, NOW, starting=True)["power"] == fp.HEALTHY


def test_fan_fault_is_a_warning():
    assert looks({"faults": ["x"]})["power"] == fp.WARNING


async def test_lights_are_only_written_when_they_change(monkeypatch):
    tool = AsyncMock(return_value="")
    monkeypatch.setattr(fp, "_led_tool", tool)
    panel = fp.FrontPanel()
    panel._verified_at = time.monotonic()
    await panel.update({"power": fp.HEALTHY, "disk1": fp.OFF})
    await panel.update({"power": fp.HEALTHY, "disk1": fp.OFF})
    assert [c.args for c in tool.await_args_list] == [
        ("apply", "power", "255", "255", "255", "40", "on"), ("set", "disk1", "off")]


async def test_a_light_that_drifted_is_written_again(monkeypatch):
    tool = AsyncMock(return_value="power on 0 255 255 255 0 0\ndisk1 off 0 0 0 0 0 0\n")
    monkeypatch.setattr(fp, "_led_tool", tool)
    panel = fp.FrontPanel()
    panel._shown = {"power": fp.HEALTHY, "disk1": fp.OFF}
    panel._verified_at = time.monotonic() - fp.VERIFY_SECONDS
    await panel.update({"power": fp.HEALTHY, "disk1": fp.OFF})
    assert [c.args[:2] for c in tool.await_args_list] == [("--plain", "get"), ("apply", "power")]


async def test_blink_sets_the_colour_first(monkeypatch):
    tool = AsyncMock(return_value="")
    monkeypatch.setattr(fp, "_led_tool", tool)
    await fp.show("disk1", fp.FIND)
    assert [c.args[0] for c in tool.await_args_list] == ["apply", "set"]


def test_status_round_trip(tmp_path):
    path = str(tmp_path / "run" / "panel.json")
    assert fp.read_status(path) is None
    fp.write_status({"updated": 1}, path)
    assert fp.read_status(path) == {"updated": 1}


def leaf(state="ONLINE", port=2, path="/nonexistent/disk", **extra):
    return {"vdev_type": "disk", "state": state, "path": path,
            "phys_path": f"pci-0000:01:00.0-ata-{port}.0", "read_errors": "0", **extra}


def test_a_dead_disk_is_placed_by_its_recorded_port():
    assert vdev_bay(leaf(), {1: "sda", 3: "sdc"}) == 2
    assert vdev_bay(leaf(), {1: "sda", 2: "sdb"}) is None
    assert vdev_bay(leaf(phys_path="pci-0000:00:08.1-usb-0:2:1.0"), {}) is None


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(panel_status.ugreen, "bay_disks", lambda: {1: "sda", 3: "sdc", 4: "sdd"})
    monkeypatch.setattr(PanelStatusService, "enabled", True)
    monkeypatch.setattr(panel_status.front_panel, "write_status", MagicMock())
    tasks = MagicMock(active_tasks=AsyncMock(return_value=[]), pools=AsyncMock(return_value={}))
    return PanelStatusService(task_status=tasks)


def pool(*leaves, state="ONLINE", errors="0"):
    vdevs = {str(i): v for i, v in enumerate(leaves)}
    return {"main": {"state": state, "scan_stats": {"errors": errors}, "vdevs": {
        "main": {"vdev_type": "root", "vdevs": {"raidz1-0": {"vdev_type": "raidz", "vdevs": vdevs}}}}}}


async def test_lost_disk_lights_its_bay(service, db_session):
    service.task_status.pools.return_value = pool(leaf("UNAVAIL"), state="DEGRADED")
    status = await service.build(db_session)
    assert status["bays"] == {"2": "failed"} and status["failed"]


async def test_disk_errors_are_a_warning(service, db_session):
    service.task_status.pools.return_value = pool(leaf(checksum_errors="3"), errors="1")
    status = await service.build(db_session)
    assert status["bays"] == {"2": "warning"} and status["warning"] and not status["failed"]


async def test_problem_outside_the_bays_still_reaches_the_power_light(service, db_session):
    service.task_status.pools.return_value = pool(leaf("FAULTED", phys_path=None))
    status = await service.build(db_session)
    assert status["bays"] == {} and status["failed"]


async def test_waiting_backup_is_not_counted_as_working(service, db_session):
    service.task_status.active_tasks.return_value = [{"kind": "backup", "waiting": True}]
    status = await service.build(db_session)
    assert status["waiting"] and not status["working"]


async def test_failing_smart_lights_the_bay(service, db_session, monkeypatch):
    db_session.add(Disk(by_id="/dev/disk/by-id/x", size_bytes=1, disk_type="hdd", health_status="failing"))
    db_session.commit()
    monkeypatch.setattr(panel_status, "_kernel_disk", lambda path: "sdc")
    assert (await service.build(db_session))["bays"] == {"3": "warning"}


async def test_find_turns_on_and_off(service, monkeypatch):
    monkeypatch.setattr(service, "refresh", AsyncMock())
    assert await service.find("sdc", True) == 3
    assert service.finding(3) and not service.finding(1)
    await service.find("sdc", False)
    assert not service.finding(3)
    with pytest.raises(NAZManError):
        await service.find("sde", True)


def test_find_endpoint(client, db_session):
    from nazman.main import app
    from nazman.wiring import get_disk_view_service, get_panel_status_service
    panel = MagicMock(find=AsyncMock(return_value=3))
    app.dependency_overrides[get_panel_status_service] = lambda: panel
    app.dependency_overrides[get_disk_view_service] = lambda: MagicMock()
    try:
        with patch("nazman.api.disks.get_device_name", return_value="sdc"):
            response = client.post("/api/disks/1/find", json={"on": True})
    finally:
        app.dependency_overrides.pop(get_panel_status_service)
        app.dependency_overrides.pop(get_disk_view_service)
    assert response.json() == {"bay": 3, "finding": True}
    panel.find.assert_awaited_once_with("sdc", True)
