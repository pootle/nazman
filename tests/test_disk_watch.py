import contextlib
import pytest
from unittest.mock import patch, AsyncMock, MagicMock

from nazman.managers.disk_watch_manager import (
    DiskWatchManager, spindown_value, PRESENT, MISMATCH, OFFLINE,
)


def _mk_rec(disk_id=1, **kw):
    rec = MagicMock()
    rec.id = kw.pop("id", 1)
    rec.disk_id = disk_id
    rec.backup_set_id = kw.pop("backup_set_id", None)
    rec.label = kw.pop("label", "offsite-1")
    rec.fs_uuid = kw.pop("fs_uuid", "uuid-1")
    rec.mount_point = kw.pop("mount_point", "/mnt/backup/uuid-1")
    rec.partition_number = kw.pop("partition_number", 1)
    rec.disk_by_id = kw.pop("by_id", "/dev/disk/by-id/usb-X-0:0")
    return rec


@contextlib.contextmanager
def _fake_db(recs):
    db = MagicMock()
    db.query.return_value.order_by.return_value.all.return_value = recs
    yield db


def _settings(minutes=10):
    return MagicMock(disk_spindown_minutes=minutes)


def _sysfs(tmp_path, disks):
    """Create a fake /sys/block tree: {name: rotational 0/1}."""
    root = tmp_path / "block"
    for name, rotational in disks.items():
        q = root / name / "queue"
        q.mkdir(parents=True)
        (q / "rotational").write_text(str(rotational))
    return str(root)


# ── spindown_value encoding ──────────────────────────────────────────────

@pytest.mark.parametrize("minutes,expected", [
    (0, 0),
    (-5, 0),
    (1, 12),
    (10, 120),
    (20, 240),
    (21, 252),
    (29, 252),
    (30, 241),
    (60, 242),
    (330, 251),
    (400, 251),
])
def test_spindown_value_encoding(minutes, expected):
    assert spindown_value(minutes) == expected


# ── presence transitions ─────────────────────────────────────────────────

async def _run_tick(watch, recs, states):
    """Run one watch tick with a scripted presence outcome per rec."""
    watch._apply_spindown = AsyncMock()
    watch._probe_presence = AsyncMock(side_effect=states)
    with patch("nazman.managers.disk_watch_manager.get_db_context",
               side_effect=lambda: _fake_db(recs)):
        await watch._watch_backup_disks()


@pytest.mark.asyncio
async def test_first_tick_is_baseline_only():
    watch = DiskWatchManager()
    rec = _mk_rec()
    await _run_tick(watch, [rec], [PRESENT])
    assert watch.recent_events() == []
    assert watch._states[rec.id] == PRESENT


@pytest.mark.asyncio
@pytest.mark.parametrize("prev,state,kind", [
    (PRESENT, OFFLINE, "removed"),
    (MISMATCH, OFFLINE, "removed"),
    (OFFLINE, PRESENT, "returned"),
    (OFFLINE, MISMATCH, "replaced"),
    (PRESENT, MISMATCH, "changed"),
    (MISMATCH, PRESENT, "restored"),
])
async def test_transition_events(prev, state, kind):
    watch = DiskWatchManager()
    rec = _mk_rec(disk_id=7, backup_set_id=3)
    watch._states[rec.id] = prev
    await _run_tick(watch, [rec], [state])
    events = watch.recent_events()
    assert len(events) == 1
    ev = events[0]
    assert ev["kind"] == kind
    assert ev["label"] == "offsite-1"
    assert ev["disk_id"] == 7
    assert ev["backup_set_id"] == 3
    assert ev["backup_disk_id"] == rec.id
    assert ev["at"]
    if kind == "replaced":
        assert ev["detail"]


@pytest.mark.asyncio
async def test_no_event_when_state_unchanged():
    watch = DiskWatchManager()
    rec = _mk_rec()
    watch._states[rec.id] = PRESENT
    await _run_tick(watch, [rec], [PRESENT])
    assert watch.recent_events() == []


@pytest.mark.asyncio
async def test_states_pruned_for_undeclared_disks():
    watch = DiskWatchManager()
    watch._states = {1: PRESENT, 2: OFFLINE}
    await _run_tick(watch, [], [])
    assert watch._states == {}


@pytest.mark.asyncio
async def test_watch_survives_session_close(db_engine):
    """Regression: rows must be snapshotted inside the session.

    ``get_db_context`` commits (which expires every loaded instance) and
    closes (which detaches them) before the watcher's loop reads the
    results; touching an ORM object after that raises DetachedInstanceError.
    The fake db in the tests above cannot catch this, so drive a real one
    with the same commit-on-exit, close-always semantics as production.
    """
    from nazman.models.backup_zfs import BackupDisk
    from nazman.models.disk import Disk
    from sqlalchemy.orm import sessionmaker

    LiveSession = sessionmaker(bind=db_engine)  # expire_on_commit=True, as in prod
    with LiveSession() as seed:
        disk = Disk(by_id="/dev/disk/by-id/usb-REG-0:0", model="M", serial="S",
                    size_bytes=1000, disk_type="hdd")
        seed.add(disk)
        seed.commit()
        seed.add(BackupDisk(disk_id=disk.id, mount_point="/mnt/backup/reg-1",
                            fs_uuid="reg-1", partition_number=1, label="offsite-1"))
        seed.commit()

    @contextlib.contextmanager
    def live_db_context():
        session = LiveSession()
        try:
            yield session
            session.commit()
        finally:
            session.close()

    watch = DiskWatchManager()
    with patch("nazman.managers.disk_watch_manager.get_db_context", live_db_context), \
         patch("nazman.managers.disk_watch_manager.os.path.exists", return_value=False), \
         patch("nazman.managers.disk_watch_manager.resolve_usb_by_id", return_value=None):
        await watch._watch_backup_disks()

    assert watch._states == {1: OFFLINE}
    assert watch.recent_events() == []


@pytest.mark.asyncio
async def test_recent_events_newest_first_and_limited():
    watch = DiskWatchManager()
    for i in range(5):
        rec = _mk_rec(id=i)
        watch._record_transition(rec, PRESENT, OFFLINE)
    events = watch.recent_events(limit=3)
    assert len(events) == 3
    assert [ev["backup_disk_id"] for ev in events] == [4, 3, 2]


@pytest.mark.asyncio
async def test_probe_presence_offline_when_device_missing():
    watch = DiskWatchManager()
    rec = _mk_rec()
    with patch("nazman.managers.disk_watch_manager.os.path.exists", return_value=False), \
         patch("nazman.managers.disk_watch_manager.resolve_usb_by_id", return_value=None):
        assert await watch._probe_presence(rec, verify_uuid=True) == OFFLINE


@pytest.mark.asyncio
async def test_probe_presence_mounted_is_present_without_blkid():
    watch = DiskWatchManager()
    rec = _mk_rec()
    with patch("nazman.managers.disk_watch_manager.os.path.exists", return_value=True), \
         patch("pathlib.Path.is_mount", return_value=True), \
         patch("nazman.managers.disk_watch_manager.run_command", new_callable=AsyncMock) as rc:
        assert await watch._probe_presence(rec, verify_uuid=True) == PRESENT
        rc.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_presence_skips_blkid_when_not_verifying():
    watch = DiskWatchManager()
    rec = _mk_rec()
    with patch("nazman.managers.disk_watch_manager.os.path.exists", return_value=True), \
         patch("pathlib.Path.is_mount", return_value=False), \
         patch("nazman.managers.disk_watch_manager.run_command", new_callable=AsyncMock) as rc:
        assert await watch._probe_presence(rec, verify_uuid=False) == PRESENT
        rc.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_presence_uuid_mismatch():
    watch = DiskWatchManager()
    rec = _mk_rec()
    with patch("nazman.managers.disk_watch_manager.os.path.exists", return_value=True), \
         patch("pathlib.Path.is_mount", return_value=False), \
         patch("nazman.managers.disk_watch_manager.run_command",
               new=AsyncMock(return_value=("other-uuid", "", 0))):
        assert await watch._probe_presence(rec, verify_uuid=True) == MISMATCH


# ── spin-down ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_spindown_targets_only_eligible_rotational_disks(tmp_path):
    watch = DiskWatchManager()
    sysfs = _sysfs(tmp_path, {
        "sda": 1, "sdb": 1, "sde": 1, "nvme0n1": 0,
        "dm-0": 1, "md0": 1, "loop0": 0,
    })
    hdparm = AsyncMock(return_value=("", "", 0))
    with patch("nazman.managers.disk_watch_manager.SYS_BLOCK_DIR", sysfs), \
         patch("nazman.managers.disk_watch_manager.get_settings", return_value=_settings(10)), \
         patch("nazman.utils.zfs_query.pool_member_paths",
               new=AsyncMock(return_value={"/dev/sda": "main"})), \
         patch("nazman.utils.devices.os_disk_names", new=AsyncMock(return_value={"sdb"})), \
         patch("nazman.managers.disk_watch_manager.run_command", hdparm):
        await watch._apply_spindown()

    hdparm.assert_awaited_once()
    cmd = hdparm.await_args.args[0]
    assert cmd == ["hdparm", "-S", "120", "/dev/sde"]

    with patch("nazman.managers.disk_watch_manager.get_settings", return_value=_settings(10)):
        report = watch.power_report()
    assert report["enabled"] is True
    assert report["minutes"] == 10
    disks = report["disks"]
    assert set(disks) == {"sda", "sdb", "sde", "nvme0n1"}  # dm/md/loop filtered
    assert disks["sda"]["reason"] == "pool"
    assert disks["sda"]["eligible"] is False
    assert disks["sdb"]["reason"] == "os"
    assert disks["sde"]["eligible"] is True
    assert disks["sde"]["applied"] is True
    assert disks["nvme0n1"]["rotational"] is False
    assert watch.power_for("sde") is disks["sde"]
    assert watch.power_for("nope") is None


@pytest.mark.asyncio
async def test_spindown_not_reapplied_while_unchanged(tmp_path):
    watch = DiskWatchManager()
    sysfs = _sysfs(tmp_path, {"sde": 1})
    hdparm = AsyncMock(return_value=("", "", 0))
    with patch("nazman.managers.disk_watch_manager.SYS_BLOCK_DIR", sysfs), \
         patch("nazman.managers.disk_watch_manager.get_settings", return_value=_settings(10)), \
         patch("nazman.utils.zfs_query.pool_member_paths", new=AsyncMock(return_value={})), \
         patch("nazman.utils.devices.os_disk_names", new=AsyncMock(return_value=set())), \
         patch("nazman.managers.disk_watch_manager.run_command", hdparm):
        await watch._apply_spindown()
        await watch._apply_spindown()
    assert hdparm.await_count == 1


@pytest.mark.asyncio
async def test_spindown_reapplied_when_setting_changes(tmp_path):
    watch = DiskWatchManager()
    sysfs = _sysfs(tmp_path, {"sde": 1})
    hdparm = AsyncMock(return_value=("", "", 0))
    with patch("nazman.managers.disk_watch_manager.SYS_BLOCK_DIR", sysfs), \
         patch("nazman.utils.zfs_query.pool_member_paths", new=AsyncMock(return_value={})), \
         patch("nazman.utils.devices.os_disk_names", new=AsyncMock(return_value=set())), \
         patch("nazman.managers.disk_watch_manager.run_command", hdparm):
        with patch("nazman.managers.disk_watch_manager.get_settings", return_value=_settings(10)):
            await watch._apply_spindown()
        with patch("nazman.managers.disk_watch_manager.get_settings", return_value=_settings(30)):
            await watch._apply_spindown()
    assert [c.args[0] for c in hdparm.await_args_list] == [
        ["hdparm", "-S", "120", "/dev/sde"],
        ["hdparm", "-S", "241", "/dev/sde"],
    ]


@pytest.mark.asyncio
async def test_spindown_disabled_clears_state(tmp_path):
    watch = DiskWatchManager()
    sysfs = _sysfs(tmp_path, {"sde": 1})
    hdparm = AsyncMock(return_value=("", "", 0))
    with patch("nazman.managers.disk_watch_manager.SYS_BLOCK_DIR", sysfs), \
         patch("nazman.utils.zfs_query.pool_member_paths", new=AsyncMock(return_value={})), \
         patch("nazman.utils.devices.os_disk_names", new=AsyncMock(return_value=set())), \
         patch("nazman.managers.disk_watch_manager.run_command", hdparm):
        with patch("nazman.managers.disk_watch_manager.get_settings", return_value=_settings(10)):
            await watch._apply_spindown()
        with patch("nazman.managers.disk_watch_manager.get_settings", return_value=_settings(0)):
            await watch._apply_spindown()
            report = watch.power_report()
    assert hdparm.await_count == 1
    assert report["enabled"] is False
    assert report["disks"] == {}
    assert watch._applied == {}


@pytest.mark.asyncio
async def test_spindown_failure_reported_and_retried(tmp_path):
    watch = DiskWatchManager()
    sysfs = _sysfs(tmp_path, {"sde": 1})
    hdparm = AsyncMock(side_effect=[("", "HDIO_DRIVE_CMD(setidle) failed", 5), ("", "", 0)])
    with patch("nazman.managers.disk_watch_manager.SYS_BLOCK_DIR", sysfs), \
         patch("nazman.managers.disk_watch_manager.get_settings", return_value=_settings(10)), \
         patch("nazman.utils.zfs_query.pool_member_paths", new=AsyncMock(return_value={})), \
         patch("nazman.utils.devices.os_disk_names", new=AsyncMock(return_value=set())), \
         patch("nazman.managers.disk_watch_manager.run_command", hdparm):
        await watch._apply_spindown()
        first = watch.power_report()["disks"]["sde"]
        assert first["applied"] is False
        assert "setidle" in first["error"]
        await watch._apply_spindown()
        second = watch.power_report()["disks"]["sde"]
        assert second["applied"] is True
        assert second["error"] is None
    assert hdparm.await_count == 2


@pytest.mark.asyncio
async def test_block_disks_filters_non_disk_names(tmp_path):
    watch = DiskWatchManager()
    sysfs = _sysfs(tmp_path, {"sdb": 1, "sda": 0, "nvme0n1": 0, "dm-0": 1, "loop0": 1, "sda1": 1})
    with patch("nazman.managers.disk_watch_manager.SYS_BLOCK_DIR", sysfs):
        assert watch._block_disks() == [("nvme0n1", False), ("sda", False), ("sdb", True)]


# ── lifecycle ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_start_stop():
    watch = DiskWatchManager(interval=3600)
    with patch.object(watch, "_tick", new=AsyncMock()):
        await watch.start()
        task = watch._task
        assert task is not None and not task.done()
        await watch.stop()
        assert watch._task is None
        assert task.done()
