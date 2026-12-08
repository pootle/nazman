"""Tests for the disk take-on/dispose workflow: run_tracked, DiskJobManager,
the new disks API endpoints, task-status integration and the schema migration.
"""

import asyncio
import contextlib
import os
import threading
import time
import pytest
from unittest.mock import patch, AsyncMock, MagicMock

from nazman import wiring
from nazman.managers.disk_jobs import DiskJobManager
from nazman.managers.disk_manager import DiskManager
from nazman.models.disk import Disk
from nazman.utils.commands import _proc_io_bytes, run_tracked
from nazman.utils.exceptions import (
    CommandTimeoutError, ConflictError, JobCancelledError, NotFoundError,
)
from nazman.utils.notification_store import notification_store
from nazman.utils.devices import refresh_device_map, clear_device_map


def _mk_disk(name="sda", by_id="/dev/disk/by-id/ata-Test_SN123", serial="SN123", **kw):
    return Disk(
        by_id=by_id,
        model=kw.pop("model", "Test HDD"),
        serial=serial,
        size_bytes=kw.pop("size_bytes", 1_000_000_000_000),
        disk_type=kw.pop("disk_type", "hdd"),
        health_status=kw.pop("health_status", "ok"),
        **kw,
    )


def _present(name="sda", by_id="/dev/disk/by-id/ata-Test_SN123", serial="SN123"):
    refresh_device_map([{
        "device_name": name,
        "device_path": f"/dev/{name}",
        "by_id": by_id,
        "serial": serial,
    }])


@pytest.fixture()
def job_env(db_session):
    """A bare DiskJobManager (no pool-members provider) with a journaled store.

    The bare DiskManager resolves pool membership to {} without touching zpool,
    so guards run for real while nothing external is invoked.  Job workers
    persist through ``get_db_context``; it is redirected at the test session so
    results land where the test reads them back.
    """
    clear_device_map()
    mgr = DiskJobManager(disk=DiskManager())
    journal = MagicMock()

    @contextlib.contextmanager
    def fake_db_context():
        yield db_session

    with patch.object(notification_store, "add", journal.add), \
         patch("nazman.database.get_db_context", fake_db_context):
        yield mgr, db_session, journal


def _smart_report(**overrides):
    report = {
        "model_name": "Test HDD",
        "health_status": "ok",
        "passed": True,
        "temperature": 35,
        "power_on_hours": 100,
        "problems": [],
        "attributes": [],
        "self_test": [],
        "nvme": None,
    }
    report.update(overrides)
    return report


# ── run_tracked (utils/commands) ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_run_tracked_single_command():
    stdout, stderr, rc = await run_tracked([["echo", "hello"]], timeout=30)
    assert stdout.strip() == "hello"
    assert rc == 0


@pytest.mark.asyncio
async def test_run_tracked_pipeline():
    stdout, _, rc = await run_tracked(
        [["echo", "abc"], ["tr", "a-z", "A-Z"]], timeout=30,
    )
    assert stdout.strip() == "ABC"
    assert rc == 0


@pytest.mark.asyncio
async def test_run_tracked_cancel_raises_and_logs():
    with patch("nazman.utils.commands.command_log") as log:
        with pytest.raises(JobCancelledError):
            await run_tracked(
                [["sleep", "30"]], timeout=30, should_cancel=lambda: True,
            )
        assert log.record.call_args.kwargs["status"] == "cancelled"


@pytest.mark.asyncio
async def test_run_tracked_timeout():
    with pytest.raises(CommandTimeoutError):
        await run_tracked([["sleep", "10"]], timeout=1)


def test_proc_io_bytes_reads_own_process():
    assert _proc_io_bytes(os.getpid(), "rchar") > 0
    assert _proc_io_bytes(999999999, "rchar") == 0


# ── DiskJobManager: test flow ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_start_test_hdd_two_pattern(job_env):
    mgr, db, journal = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()

    with patch.object(DiskManager, "get_smart_details",
                      new_callable=AsyncMock, return_value=_smart_report()), \
         patch("nazman.managers.disk_jobs.bulkio.write_surface",
               return_value=disk.size_bytes) as write, \
         patch("nazman.managers.disk_jobs.bulkio.verify_surface",
               return_value=0) as verify:
        view = await mgr.start_test(db, disk.id, two_pattern=True)
        assert view["status"] == "running"
        await mgr._tasks[disk.id]

    assert [c.args[0] for c in write.call_args_list] == ["/dev/sda", "/dev/sda"]
    assert [c.args[1] for c in write.call_args_list] == [0x55, 0xAA]
    assert [c.args[1] for c in verify.call_args_list] == [0x55, 0xAA]

    job = mgr.job_view(disk.id)
    assert job["status"] == "passed"
    assert job["result"] == "passed"

    db.refresh(disk)
    assert disk.last_test_result == "passed"
    assert disk.last_test_at is not None

    journal.add.assert_called_once()
    assert journal.add.call_args.kwargs["level"] == "success"
    assert "sda" in journal.add.call_args.kwargs["message"]


@pytest.mark.asyncio
async def test_start_test_hdd_single_pattern_runs_one_pass(job_env):
    mgr, db, _ = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()

    with patch.object(DiskManager, "get_smart_details",
                      new_callable=AsyncMock, return_value=_smart_report()), \
         patch("nazman.managers.disk_jobs.bulkio.write_surface",
               return_value=disk.size_bytes) as write, \
         patch("nazman.managers.disk_jobs.bulkio.verify_surface",
               return_value=0) as verify:
        await mgr.start_test(db, disk.id, two_pattern=False)
        await mgr._tasks[disk.id]

    assert write.call_count == 1
    assert write.call_args.args[1] == 0x55
    assert verify.call_count == 1


@pytest.mark.asyncio
async def test_start_test_hdd_verify_mismatch_fails(job_env):
    mgr, db, journal = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()

    with patch.object(DiskManager, "get_smart_details",
                      new_callable=AsyncMock, return_value=_smart_report()), \
         patch("nazman.managers.disk_jobs.bulkio.write_surface",
               return_value=disk.size_bytes), \
         patch("nazman.managers.disk_jobs.bulkio.verify_surface",
               return_value=4096):
        await mgr.start_test(db, disk.id, two_pattern=False)
        await mgr._tasks[disk.id]

    job = mgr.job_view(disk.id)
    assert job["status"] == "failed"
    assert "did not match" in job["result"]
    assert journal.add.call_args.kwargs["level"] == "error"


@pytest.mark.asyncio
async def test_start_test_sdd_smart_only_with_lifecycle(job_env):
    mgr, db, _ = job_env
    disk = _mk_disk(disk_type="ssd", by_id="/dev/disk/by-id/ata-SSD_1", serial="SNSSD")
    db.add(disk)
    db.commit()
    _present(name="sdb", by_id="/dev/disk/by-id/ata-SSD_1", serial="SNSSD")

    smart = _smart_report(attributes=[
        {"name": "Wear_Leveling_Count", "value": 90, "raw": 1234},
    ])
    with patch.object(DiskManager, "get_smart_details",
                      new_callable=AsyncMock, return_value=smart), \
         patch("nazman.managers.disk_jobs.bulkio.write_surface") as write, \
         patch("nazman.managers.disk_jobs.bulkio.verify_surface") as verify:
        await mgr.start_test(db, disk.id)
        await mgr._tasks[disk.id]

    write.assert_not_called()
    verify.assert_not_called()
    db.refresh(disk)
    assert disk.lifecycle_used == 10
    assert disk.last_test_result == "passed"


@pytest.mark.asyncio
async def test_start_test_conflict_while_running(job_env):
    mgr, db, _ = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()

    release = threading.Event()

    def slow_write(device, pattern, total, **kwargs):
        release.wait()
        return total

    with patch.object(DiskManager, "get_smart_details",
                      new_callable=AsyncMock, return_value=_smart_report()), \
         patch("nazman.managers.disk_jobs.bulkio.write_surface",
               side_effect=slow_write):
        await mgr.start_test(db, disk.id)
        with pytest.raises(ConflictError):
            await mgr.start_test(db, disk.id)
        release.set()
        await mgr._tasks[disk.id]


@pytest.mark.asyncio
async def test_cancel_running_job(job_env):
    mgr, db, journal = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()

    def cancellable_write(device, pattern, total, *, should_cancel=None, **kwargs):
        while should_cancel is not None and not should_cancel():
            time.sleep(0.02)
        raise JobCancelledError(command="cancelled in test")

    with patch.object(DiskManager, "get_smart_details",
                      new_callable=AsyncMock, return_value=_smart_report()), \
         patch("nazman.managers.disk_jobs.bulkio.write_surface",
               side_effect=cancellable_write):
        await mgr.start_test(db, disk.id)
        view = mgr.cancel(disk.id)
        assert view["cancel_requested"] is True
        await mgr._tasks[disk.id]

    job = mgr.job_view(disk.id)
    assert job["status"] == "cancelled"
    assert journal.add.call_args.kwargs["level"] == "warning"


def test_cancel_without_job_raises_404(job_env):
    mgr, _, _ = job_env
    with pytest.raises(NotFoundError):
        mgr.cancel(12345)


# ── Progress, speed and ETA ────────────────────────────────────────────────

def test_progress_callback_fractional_pct_speed_eta(job_env):
    mgr, _, _ = job_env
    job = mgr._new_job(_mk_disk(), "test")
    total = 10_000_000_000_000
    cb = mgr._make_progress_callback(job, total)

    with patch("nazman.managers.disk_jobs.time") as fake_time:
        fake_time.monotonic.return_value = 100.0
        cb(59_000_000_000)
        # The old int() truncation rendered this as 0 — an invisible bar.
        assert job["progress_pct"] == 0.59
        assert job["speed_bps"] is None
        assert job["eta_seconds"] is None

        fake_time.monotonic.return_value = 102.0
        cb(89_000_000_000)  # 30 GB in 2 s
        assert job["speed_bps"] == 15_000_000_000
        assert job["eta_seconds"] == pytest.approx(
            (total - 89_000_000_000) / 15_000_000_000)

        fake_time.monotonic.return_value = 104.0
        cb(119_000_000_000)  # same rate → EMA stays put
        assert job["speed_bps"] == pytest.approx(15_000_000_000)
        assert job["progress_pct"] == 1.19


def test_speed_state_resets_per_phase_and_clears_on_finish(job_env):
    mgr, _, _ = job_env
    job = mgr._new_job(_mk_disk(), "test")
    cb = mgr._make_progress_callback(job, 1_000_000)
    cb(500_000)
    assert job["progress_pct"] == 50.0

    mgr._set_phase(job, "verifying", "verifying 0x55 (pass 2/2)", 0)
    assert job["speed_bps"] is None
    assert job["eta_seconds"] is None
    assert job["_rate"] == {"bytes": None, "t": None, "speed": None}

    job["speed_bps"] = 123.0
    job["eta_seconds"] = 45.0
    view = mgr._public_view(job)
    assert view["speed_bps"] == 123.0
    assert view["eta_seconds"] == 45.0

    mgr._finish(job, "passed", "passed")
    assert job["progress_pct"] == 100
    assert job["speed_bps"] is None
    assert job["eta_seconds"] is None


@pytest.mark.asyncio
async def test_run_bulk_reports_worker_progress(job_env):
    mgr, _, _ = job_env
    job = mgr._new_job(_mk_disk(), "test")
    total = 1_000_000

    def fn(device, pattern, total_bytes, *, on_progress=None, should_cancel=None, **kw):
        on_progress(total_bytes // 2)
        on_progress(total_bytes)
        return total_bytes

    result = await mgr._run_bulk(
        job, fn, device_path="/dev/sda", pattern=0x55, total_bytes=total,
        timeout=10, op="write", category="disk-test",
    )
    assert result == total
    assert job["progress_pct"] == 99.0  # capped until the phase finishes
    assert job["speed_bps"] is None     # sub-second samples don't estimate speed


@pytest.mark.asyncio
async def test_run_bulk_timeout_stops_worker(job_env):
    mgr, _, _ = job_env
    job = mgr._new_job(_mk_disk(), "test")
    started = threading.Event()
    stopped = threading.Event()

    def fn(device, pattern, total_bytes, *, should_cancel=None, **kw):
        started.set()
        while should_cancel is not None and not should_cancel():
            time.sleep(0.01)
        stopped.set()
        return total_bytes

    with pytest.raises(CommandTimeoutError):
        await mgr._run_bulk(
            job, fn, device_path="/dev/sda", pattern=0x55, total_bytes=1024,
            timeout=0.2, op="write", category="disk-test",
        )
    assert started.is_set()
    assert stopped.wait(2), "worker did not observe the stop flag"


@pytest.mark.asyncio
async def test_active_jobs_feeds_task_status(job_env):
    from nazman.services.task_status import TaskStatusService

    mgr, db, _ = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()

    release = threading.Event()

    def slow_write(device, pattern, total, **kwargs):
        release.wait()
        return total

    with patch.object(DiskManager, "get_smart_details",
                      new_callable=AsyncMock, return_value=_smart_report()), \
         patch("nazman.managers.disk_jobs.bulkio.write_surface",
               side_effect=slow_write):
        await mgr.start_test(db, disk.id)
        entries = mgr.active_jobs()
        assert len(entries) == 1
        assert entries[0]["kind"] == "disk"
        assert entries[0]["label"] == "Test sda"
        assert entries[0]["link"] == "/disks"
        assert entries[0]["speed_bps"] is None
        assert entries[0]["eta_seconds"] is None

        backup_groups = MagicMock()
        backup_groups.list_sessions = AsyncMock(return_value=[])
        service = TaskStatusService(backup_groups=backup_groups,
                                    system_restore=None, scheduler=MagicMock(),
                                    disk_jobs=mgr)
        tasks = await service.active_tasks(db)
        assert any(t["kind"] == "disk" and t["label"] == "Test sda" for t in tasks)
        release.set()
        await mgr._tasks[disk.id]


# ── DiskJobManager: wipe flow ─────────────────────────────────────────────

_CLEAN_VERDICT = ("no residual data found", "no residual data in 64 sampled blocks (best-effort)")


@pytest.mark.asyncio
async def test_start_wipe_nvme_secure_erase(job_env):
    mgr, db, journal = job_env
    disk = _mk_disk(disk_type="nvme", by_id="/dev/disk/by-id/nvme-TEST_1", serial="SNV")
    db.add(disk)
    db.commit()
    _present(name="nvme0n1", by_id="/dev/disk/by-id/nvme-TEST_1", serial="SNV")

    with patch("nazman.managers.disk_jobs.run_tracked",
               new_callable=AsyncMock, return_value=("", "", 0)) as tracked, \
         patch.object(DiskJobManager, "_sample_verify",
                      new_callable=AsyncMock, return_value=_CLEAN_VERDICT):
        await mgr.start_wipe(db, disk.id)
        await mgr._tasks[disk.id]

    assert tracked.call_args.args[0] == [["nvme", "format", "/dev/nvme0n1", "--ses=1"]]
    job = mgr.job_view(disk.id)
    assert job["status"] == "passed"
    assert "nvme format --ses=1" in job["result"]
    assert journal.add.call_args.kwargs["level"] == "success"


@pytest.mark.asyncio
async def test_start_wipe_hdd_security_erase_success(job_env):
    mgr, db, _ = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()

    with patch("nazman.managers.disk_jobs.run_tracked",
               new_callable=AsyncMock, return_value=("", "", 0)) as tracked, \
         patch.object(DiskJobManager, "_sample_verify",
                      new_callable=AsyncMock, return_value=_CLEAN_VERDICT):
        await mgr.start_wipe(db, disk.id)
        await mgr._tasks[disk.id]

    assert tracked.call_args.args[0] == [["hdparm", "--security-erase", "/dev/sda"]]
    assert mgr.job_view(disk.id)["status"] == "passed"


@pytest.mark.asyncio
async def test_start_wipe_hdd_falls_back_to_zeros_write(job_env):
    mgr, db, journal = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()

    calls = []

    async def fake_tracked(stages, **kwargs):
        calls.append(stages)
        return ("", "Security mode is frozen", 1)

    with patch("nazman.managers.disk_jobs.run_tracked", side_effect=fake_tracked), \
         patch("nazman.managers.disk_jobs.bulkio.write_surface",
               return_value=disk.size_bytes) as zeros, \
         patch.object(DiskJobManager, "_sample_verify",
                      new_callable=AsyncMock, return_value=_CLEAN_VERDICT):
        await mgr.start_wipe(db, disk.id)
        await mgr._tasks[disk.id]

    assert len(calls) == 1
    assert calls[0][0][0] == "hdparm"
    assert zeros.call_count == 1
    assert zeros.call_args.args[0] == "/dev/sda"
    assert zeros.call_args.args[1] == 0
    job = mgr.job_view(disk.id)
    assert job["status"] == "passed"
    assert "full zeros write" in job["result"]
    assert "frozen" not in job["result"]
    assert "ATA security erase unavailable" in journal.add.call_args.kwargs["message"]


@pytest.mark.asyncio
async def test_start_wipe_clears_knowledge_by_default(job_env):
    mgr, db, _ = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()
    from datetime import datetime, timezone
    disk.last_test_at = datetime.now(timezone.utc)
    disk.last_test_result = "passed"
    disk.lifecycle_used = 42
    db.commit()

    with patch("nazman.managers.disk_jobs.run_tracked",
               new_callable=AsyncMock, return_value=("", "", 0)), \
         patch.object(DiskJobManager, "_sample_verify",
                      new_callable=AsyncMock, return_value=_CLEAN_VERDICT):
        await mgr.start_wipe(db, disk.id)
        await mgr._tasks[disk.id]

    db.refresh(disk)
    assert disk.last_test_at is None
    assert disk.last_test_result is None
    assert disk.lifecycle_used is None


@pytest.mark.asyncio
async def test_start_wipe_retain_knowledge_keeps_columns(job_env):
    mgr, db, _ = job_env
    disk = _mk_disk()
    db.add(disk)
    db.commit()
    _present()
    from datetime import datetime, timezone
    disk.last_test_at = datetime.now(timezone.utc)
    disk.last_test_result = "passed"
    disk.lifecycle_used = 42
    db.commit()

    with patch("nazman.managers.disk_jobs.run_tracked",
               new_callable=AsyncMock, return_value=("", "", 0)), \
         patch.object(DiskJobManager, "_sample_verify",
                      new_callable=AsyncMock, return_value=_CLEAN_VERDICT):
        await mgr.start_wipe(db, disk.id, retain_knowledge=True)
        await mgr._tasks[disk.id]

    db.refresh(disk)
    assert disk.last_test_result == "passed"
    assert disk.lifecycle_used == 42


def _fake_job():
    return {"disk_id": 1, "kind": "wipe", "device_name": "sda", "status": "running",
            "phase": "sampling", "detail": None, "progress_pct": None, "result": None,
            "cancel_requested": False, "started_at": None}


@pytest.mark.asyncio
async def test_sample_verify_clean_file(tmp_path):
    mgr = DiskJobManager(disk=DiskManager())
    path = tmp_path / "disk"
    path.write_bytes(b"\x00" * (4 * 1024 * 1024))
    verdict, detail = await mgr._sample_verify(_fake_job(), str(path), 4 * 1024 * 1024)
    assert verdict == "no residual data found"
    assert "sampled blocks" in detail


@pytest.mark.asyncio
async def test_sample_verify_residual_file(tmp_path):
    mgr = DiskJobManager(disk=DiskManager())
    path = tmp_path / "disk"
    path.write_bytes(b"\x01" * (4 * 1024 * 1024))
    verdict, detail = await mgr._sample_verify(_fake_job(), str(path), 4 * 1024 * 1024)
    assert verdict == "residual data found"
    assert "may not be totally effective" in detail


@pytest.mark.asyncio
async def test_sample_verify_unreadable(tmp_path):
    mgr = DiskJobManager(disk=DiskManager())
    path = tmp_path / "disk"
    path.write_bytes(b"\x00" * 4096)
    with patch("nazman.managers.disk_jobs.os.pread", side_effect=OSError("EIO")):
        verdict, _ = await mgr._sample_verify(_fake_job(), str(path), 4 * 1024 * 1024)
    assert verdict == "unverifiable"


# ── API surface ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_api_start_test_and_conflict_and_cancel(client, db_session):
    disk = _mk_disk()
    db_session.add(disk)
    db_session.commit()
    _present()

    def cancellable(device, pattern, total, *, should_cancel=None, **kwargs):
        # Runs in the bulk worker thread; blocks until cancellation is
        # requested, so the job is guaranteed to still be running for the
        # conflict check.
        while should_cancel is not None and not should_cancel():
            time.sleep(0.01)
        raise JobCancelledError(command="cancelled in api test")

    with patch("nazman.managers.zfs_manager.ZfsManager.get_pool_members",
               new_callable=AsyncMock, return_value={}), \
         patch.object(DiskManager, "get_smart_details",
                      new_callable=AsyncMock, return_value=_smart_report()), \
         patch("nazman.managers.disk_jobs.bulkio.write_surface",
               side_effect=cancellable):
        response = client.post(f"/api/disks/{disk.id}/test", json={})
        assert response.status_code == 200
        assert response.json()["status"] == "running"
        assert response.json()["kind"] == "test"

        again = client.post(f"/api/disks/{disk.id}/test", json={})
        assert again.status_code == 409

        cancelled = client.post(f"/api/disks/{disk.id}/cancel-job")
        assert cancelled.status_code == 200
        assert cancelled.json()["cancel_requested"] is True

        # The worker runs on the app's loop; poll until it observes the
        # cancellation and records the terminal status.
        mgr = wiring.get_container().disk_jobs
        for _ in range(200):
            job = mgr.job_view(disk.id)
            if job and job["status"] != "running":
                break
            await asyncio.sleep(0.02)
        assert mgr.job_view(disk.id)["status"] == "cancelled"


@pytest.mark.asyncio
async def test_api_cancel_without_job_404(client):
    response = client.post("/api/disks/12345/cancel-job")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_api_secure_wipe_starts_job(client, db_session):
    disk = _mk_disk(disk_type="nvme", by_id="/dev/disk/by-id/nvme-API_1", serial="SNVA")
    db_session.add(disk)
    db_session.commit()
    _present(name="nvme1n1", by_id="/dev/disk/by-id/nvme-API_1", serial="SNVA")

    with patch("nazman.managers.zfs_manager.ZfsManager.get_pool_members",
               new_callable=AsyncMock, return_value={}), \
         patch("nazman.managers.disk_jobs.run_tracked",
               new_callable=AsyncMock, return_value=("", "", 0)), \
         patch.object(DiskJobManager, "_sample_verify",
                      new_callable=AsyncMock, return_value=_CLEAN_VERDICT):
        response = client.post(f"/api/disks/{disk.id}/secure-wipe", json={})
        assert response.status_code == 200
        assert response.json()["kind"] == "wipe"

        mgr = wiring.get_container().disk_jobs
        for _ in range(50):
            job = mgr.job_view(disk.id)
            if job and job["status"] != "running":
                break
            await asyncio.sleep(0.02)
        assert mgr.job_view(disk.id)["status"] == "passed"


@pytest.mark.asyncio
async def test_api_os_disk_rejected(client, db_session):
    disk = _mk_disk(by_id="/dev/disk/by-id/ata-OSJ", serial="SN_OSJ", is_os_disk=True)
    db_session.add(disk)
    db_session.commit()
    _present(name="sdz", by_id="/dev/disk/by-id/ata-OSJ", serial="SN_OSJ")

    with patch("nazman.managers.zfs_manager.ZfsManager.get_pool_members",
               new_callable=AsyncMock, return_value={}):
        response = client.post(f"/api/disks/{disk.id}/test", json={})
    assert response.status_code == 400
    assert "OS disk" in response.json()["detail"]


@pytest.mark.asyncio
async def test_api_list_includes_test_fields_and_job(client, db_session):
    from datetime import datetime, timezone

    disk = _mk_disk()
    disk.last_test_result = "passed"
    disk.lifecycle_used = 7
    disk.last_test_at = datetime.now(timezone.utc)
    db_session.add(disk)
    db_session.commit()
    db_session.refresh(disk)
    _present()

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch(
            "nazman.managers.zfs_manager.ZfsManager.get_members_and_errors",
            new_callable=AsyncMock, return_value=({}, {})))
        stack.enter_context(patch(
            "nazman.managers.zfs_backup_manager.ZfsBackupManager.list_backup_disks",
            new_callable=AsyncMock, return_value=[]))
        stack.enter_context(patch(
            "nazman.managers.disk_manager.DiskManager.get_disk_usage",
            new_callable=AsyncMock, return_value={}))
        stack.enter_context(patch(
            "nazman.managers.disk_manager.DiskManager.sync_disks_to_database",
            new_callable=AsyncMock, return_value=[disk]))
        response = client.get("/api/disks/")

    assert response.status_code == 200
    data = response.json()[0]
    assert data["last_test_result"] == "passed"
    assert data["lifecycle_used"] == 7
    assert data["last_test_at"] is not None
    assert data["job"] is None