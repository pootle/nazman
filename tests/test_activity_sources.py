import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nazman.models.pc_backup import PcBackupEntry
from nazman.services.task_status import TaskStatusService
from nazman.utils import dataset_writes
from nazman.utils.dataset_writes import DatasetWriteWatcher
from nazman.utils.zfs_query import running_scans

NOW = 1_798_000_000


def scan(**overrides):
    base = {
        "function": "SCRUB", "state": "SCANNING", "start_time": str(NOW - 100),
        "to_examine": "1100", "skipped": "100", "issued": "250",
        "issued_bytes_per_scan": "250", "pass_start": str(NOW - 100),
        "scrub_pause": "0", "scrub_spent_paused": "0", "errors": "0",
    }
    return {**base, **overrides}


async def scans_for(**overrides):
    out = json.dumps({"pools": {"main": {"state": "ONLINE", "scan_stats": scan(**overrides)}}})
    with patch("nazman.utils.zfs_query.run_zpool", AsyncMock(return_value=(out, "", 0))), \
         patch("nazman.utils.zfs_query.time.time", return_value=NOW):
        return await running_scans()


async def test_running_scrub_progress():
    [s] = await scans_for()
    assert (s["pool"], s["function"], s["progress_pct"]) == ("main", "scrub", 25.0)
    assert (s["speed_bps"], s["eta_seconds"]) == (2, 300)


@pytest.mark.parametrize("overrides", [
    {"state": "FINISHED"}, {"state": "CANCELED"}, {"scrub_pause": str(NOW - 5)},
])
async def test_scans_not_in_progress_are_ignored(overrides):
    assert await scans_for(**overrides) == []


async def test_scan_with_no_figures_yet():
    [s] = await scans_for(function="RESILVER", to_examine="0", issued="0", pass_start=str(NOW))
    assert s["function"] == "resilver"
    assert s["progress_pct"] is None and s["eta_seconds"] is None


def service():
    return TaskStatusService(
        backup_groups=MagicMock(list_sessions=AsyncMock(return_value=[])), scheduler=MagicMock())


async def test_resilver_is_an_active_task_and_zfs_is_not_asked_every_poll(db_session):
    running = AsyncMock(return_value=[{
        "pool": "main", "function": "resilver", "progress_pct": 12.5,
        "started_at": NOW, "speed_bps": 9, "eta_seconds": 60}])
    svc = service()
    with patch("nazman.services.task_status.running_scans", running):
        [task] = await svc.active_tasks(db_session)
        await svc.active_tasks(db_session)
    assert task["label"] == "Resilver main" and task["link"] == "/pools"
    assert running.await_count == 1


def write_kstat(root, name, writes, unlinks=0):
    pool = root / "main"
    pool.mkdir(exist_ok=True)
    (pool / f"objset-{name.replace('/', '_')}").write_text(
        "128 1 0x01 28 7872 1 2\nname type data\n"
        f"dataset_name                    7    {name}\n"
        f"writes                          4    {writes}\n"
        f"nunlinks                        4    {unlinks}\n")


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(dataset_writes.time, "monotonic", lambda: now["t"])
    return now


def test_writes_make_a_dataset_active_until_it_goes_quiet(tmp_path, clock):
    watcher = DatasetWriteWatcher(str(tmp_path))
    write_kstat(tmp_path, "main/pc", 5)
    write_kstat(tmp_path, "main/other", 5)
    both = ["main/pc", "main/other"]
    assert watcher.active(both) == set()
    clock["t"] += 10
    write_kstat(tmp_path, "main/pc", 6)
    assert watcher.active(both) == {"main/pc"}
    clock["t"] += 100
    assert watcher.active(both) == {"main/pc"}
    clock["t"] += 100
    assert watcher.active(both) == set()


def test_old_writes_seen_after_a_gap_do_not_count(tmp_path, clock):
    watcher = DatasetWriteWatcher(str(tmp_path))
    write_kstat(tmp_path, "main/pc", 5)
    watcher.active(["main/pc"])
    clock["t"] += 3600
    write_kstat(tmp_path, "main/pc", 500)
    assert watcher.active(["main/pc"]) == set()


async def test_pc_backup_is_an_active_task(db_session):
    db_session.add(PcBackupEntry(name="Laptop", username="u", pc_label="l", dataset="main/pc",
                                 parent_dataset="main", token="t"))
    db_session.commit()
    svc = service()
    svc._writes = MagicMock(active=MagicMock(return_value={"main/pc"}))
    with patch("nazman.services.task_status.running_scans", AsyncMock(return_value=[])):
        [task] = await svc.active_tasks(db_session)
    assert (task["kind"], task["label"], task["link"]) == ("pc-backup", "Laptop", "/pc-backups")
