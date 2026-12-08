"""Background test/wipe jobs for the disk take-on / disposal workflow.

A newly discovered disk shows up with role ``unknown`` until it is taken on
(checked with a **Test**) or disposed of (sanitised with a **Wipe**).  Both
operations are slow enough (whole-surface I/O) that they must outlive the HTTP
request, so this manager runs them as asyncio tasks with phase/progress
tracking for the global activity indicator, cancellation, and a journal entry
on completion.  One job per disk at a time; a second start yields
``ConflictError``.

The disk domain itself (identity, guards, SMART) stays in :class:`DiskManager`
via constructor injection; this module owns only the job lifecycle.  Whole
surface reads/writes go through :mod:`nazman.utils.bulkio` (in-process,
page-aligned O_DIRECT — no dependence on the system ``dd``); device commands
such as secure erase and blkdiscard remain subprocesses via ``run_tracked``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..models.disk import Disk
from ..utils import bulkio
from ..utils.command_log import command_log
from ..utils.commands import run_tracked
from ..utils.devices import get_device_name
from ..utils.exceptions import (
    CommandTimeoutError, ConflictError, JobCancelledError, NotFoundError,
)
from ..utils.notification_store import notification_store

if TYPE_CHECKING:
    from .disk_manager import DiskManager

logger = logging.getLogger(__name__)

# Assumed worst-case sequential throughput used for the generous whole-surface
# timeout backstop (a genuinely sick drive on a slow USB bridge; healthy media
# is far faster, and live speed/ETA reporting makes stalls visible long before
# this backstop would ever fire on slow-but-working media).
_MIN_BYTES_PER_SEC = 5_000_000

# 0x55 / 0xAA fills: the same alternating-bit patterns badblocks uses, chosen
# so pass 2 always proves the write path actually changed the media (a disk
# that merely reports success while still holding zeros fails verification).
_PATTERNS: Tuple[int, ...] = (0x55, 0xAA)

_SAMPLE_BLOCK = 65536
_SAMPLE_MAX = 16384
_SAMPLE_FLOOR = 64


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _bulk_timeout(size_bytes: int) -> int:
    """Generous whole-surface timeout: worst-case rate plus an hour of slack."""
    return max(3600, int(size_bytes / _MIN_BYTES_PER_SEC) + 3600)


def _label(disk: Disk) -> str:
    return get_device_name(disk) or disk.serial or disk.model or str(disk.id)


class DiskJobManager:
    """Registry and orchestration for per-disk Test/Wipe background jobs."""

    def __init__(self, disk: "DiskManager") -> None:
        self.disk = disk
        self._jobs: Dict[int, Dict[str, Any]] = {}
        self._tasks: Dict[int, asyncio.Task] = {}

    # ── Public API ────────────────────────────────────────────────────────

    async def start_test(
        self, db: Session, disk_id: int,
        *, two_pattern: bool = True, retain_knowledge: bool = True,
    ) -> Dict[str, Any]:
        """Start a background surface/SMART test of a disk."""
        disk = await self.disk.assert_writable(db, disk_id)
        self._assert_no_running_job(disk)
        device_path = self.disk.live_device_path(disk, action="test it")
        job = self._new_job(disk, "test")
        self._tasks[disk.id] = asyncio.create_task(self._run_test(
            job, disk.id, device_path, disk.disk_type, disk.size_bytes,
            two_pattern, retain_knowledge,
        ))
        return self._public_view(job)

    async def start_wipe(
        self, db: Session, disk_id: int, *, retain_knowledge: bool = False,
    ) -> Dict[str, Any]:
        """Start a background disposal wipe of a disk."""
        disk = await self.disk.assert_writable(db, disk_id)
        self._assert_no_running_job(disk)
        device_path = self.disk.live_device_path(disk, action="wipe it")
        job = self._new_job(disk, "wipe")
        self._tasks[disk.id] = asyncio.create_task(self._run_wipe(
            job, disk.id, device_path, disk.disk_type, disk.size_bytes,
            retain_knowledge,
        ))
        return self._public_view(job)

    def cancel(self, disk_id: int) -> Dict[str, Any]:
        """Request cancellation of the disk's running job (kill at next poll)."""
        job = self._jobs.get(disk_id)
        if job is None or job["status"] != "running":
            raise NotFoundError(f"No running disk job for disk {disk_id}")
        job["cancel_requested"] = True
        return self._public_view(job)

    def job_view(self, disk_id: int) -> Optional[Dict[str, Any]]:
        """The disk's current or last job (for the disks screen), or None."""
        job = self._jobs.get(disk_id)
        return self._public_view(job) if job else None

    def active_jobs(self) -> List[Dict[str, Any]]:
        """Running disk jobs as task-status entries (global activity feed)."""
        out = []
        for job in self._jobs.values():
            if job["status"] != "running":
                continue
            out.append({
                "kind": "disk",
                "id": job["disk_id"],
                "label": f"{'Test' if job['kind'] == 'test' else 'Wipe'} {job['device_name']}",
                "detail": job.get("detail"),
                "progress_pct": job.get("progress_pct"),
                "speed_bps": job.get("speed_bps"),
                "eta_seconds": job.get("eta_seconds"),
                "started_at": job.get("started_at"),
                "link": "/disks",
            })
        return out

    # ── Job bookkeeping ───────────────────────────────────────────────────

    def _assert_no_running_job(self, disk: Disk) -> None:
        self._prune_finished()
        job = self._jobs.get(disk.id)
        if job is not None and job["status"] == "running":
            raise ConflictError(
                f"A {'test' if job['kind'] == 'test' else 'wipe'} is already running for "
                f"{job['device_name']}"
            )

    def _prune_finished(self) -> None:
        """Forget terminal jobs once a new job starts (bounded registry)."""
        for disk_id in list(self._jobs):
            if self._jobs[disk_id]["status"] != "running":
                self._jobs.pop(disk_id, None)
                self._tasks.pop(disk_id, None)

    def _new_job(self, disk: Disk, kind: str) -> Dict[str, Any]:
        job = {
            "disk_id": disk.id,
            "kind": kind,
            "device_name": _label(disk),
            "status": "running",
            "phase": "starting",
            "detail": None,
            "progress_pct": None,
            "speed_bps": None,
            "eta_seconds": None,
            "_rate": {"bytes": None, "t": None, "speed": None},
            "result": None,
            "cancel_requested": False,
            "started_at": _utcnow(),
        }
        self._jobs[disk.id] = job
        return job

    def _set_phase(
        self, job: Dict[str, Any], phase: str, detail: str,
        progress_pct: Optional[float] = None,
    ) -> None:
        job["phase"] = phase
        job["detail"] = detail
        job["progress_pct"] = progress_pct
        job["speed_bps"] = None
        job["eta_seconds"] = None
        job["_rate"] = {"bytes": None, "t": None, "speed": None}

    def _finish(self, job: Dict[str, Any], status: str, result: Optional[str]) -> None:
        job["status"] = status
        job["result"] = result
        job["detail"] = result
        job["progress_pct"] = 100 if status == "passed" else job.get("progress_pct")
        job["speed_bps"] = None
        job["eta_seconds"] = None

    def _public_view(self, job: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "disk_id": job["disk_id"],
            "kind": job["kind"],
            "device_name": job["device_name"],
            "status": job["status"],
            "phase": job["phase"],
            "detail": job["detail"],
            "progress_pct": job["progress_pct"],
            "speed_bps": job["speed_bps"],
            "eta_seconds": job["eta_seconds"],
            "result": job["result"],
            "cancel_requested": job["cancel_requested"],
            "started_at": job["started_at"],
        }

    def _make_progress_callback(self, job: Dict[str, Any], total: Optional[int]):
        """Byte-precise progress with an EMA-smoothed speed and ETA.

        Called from the bulk-I/O worker thread; only GIL-atomic scalar writes
        into the job dict, which the event loop reads for the job view.
        """
        def callback(bytes_done: int) -> None:
            if not total:
                return
            now = time.monotonic()
            rate = job["_rate"]
            if rate["bytes"] is None:
                rate["bytes"], rate["t"] = bytes_done, now
            elif now - rate["t"] >= 1.0:
                inst = (bytes_done - rate["bytes"]) / (now - rate["t"])
                rate["speed"] = inst if rate["speed"] is None else (
                    0.7 * rate["speed"] + 0.3 * inst
                )
                rate["bytes"], rate["t"] = bytes_done, now
            job["progress_pct"] = min(99.0, round(bytes_done * 100 / total, 2))
            speed = rate["speed"]
            job["speed_bps"] = speed
            job["eta_seconds"] = (
                max(0.0, (total - bytes_done) / speed) if speed and speed > 1 else None
            )
        return callback

    def _should_cancel(self, job: Dict[str, Any]):
        return lambda: bool(job["cancel_requested"])

    async def _run_bulk(
        self, job: Dict[str, Any], fn, *, device_path: str, pattern: Optional[int],
        total_bytes: int, timeout: int, op: str, category: str,
    ) -> Any:
        """Run a blocking :mod:`bulkio` operation in a dedicated worker thread.

        The worker reports exact byte progress (see
        :meth:`_make_progress_callback`) and observes cancellation between
        chunks.  On timeout the stop flag is raised so the worker halts at
        its next chunk boundary instead of carrying on behind a dead job.
        """
        flags = {"stop": False}

        def should_cancel() -> bool:
            return flags["stop"] or bool(job["cancel_requested"])

        desc = f"bulk {op} {device_path}"
        if pattern is not None:
            desc += f" 0x{pattern:02X}"
        start = time.monotonic()
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nazman-bulk")
        future = executor.submit(
            fn, device_path, pattern, total_bytes,
            on_progress=self._make_progress_callback(job, total_bytes),
            should_cancel=should_cancel,
        )
        try:
            result = await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)
        except asyncio.TimeoutError:
            flags["stop"] = True
            command_log.record(
                command=desc, status="timeout",
                duration_ms=int((time.monotonic() - start) * 1000),
                op=op, category=category,
            )
            raise CommandTimeoutError(command=desc, timeout=timeout)
        except JobCancelledError:
            command_log.record(
                command=desc, status="cancelled",
                duration_ms=int((time.monotonic() - start) * 1000),
                op=op, category=category,
            )
            raise
        except Exception as e:
            command_log.record(
                command=desc, status="failed", returncode=-1, stderr=str(e),
                duration_ms=int((time.monotonic() - start) * 1000),
                op=op, category=category,
            )
            raise
        except BaseException:
            flags["stop"] = True
            raise
        else:
            command_log.record(
                command=desc, status="success", returncode=0,
                duration_ms=int((time.monotonic() - start) * 1000),
                op=op, category=category,
            )
            return result
        finally:
            executor.shutdown(wait=False)

    # ── Test worker ───────────────────────────────────────────────────────

    async def _run_test(
        self, job: Dict[str, Any], disk_id: int, device_path: str,
        disk_type: str, size_bytes: int, two_pattern: bool,
        retain_knowledge: bool,
    ) -> None:
        reasons: List[str] = []
        smart_summary = ""
        lifecycle: Optional[int] = None
        try:
            self._set_phase(job, "smart", "reading SMART", None)
            try:
                smart = await self.disk.get_smart_details(device_path)
            except Exception as e:
                smart = {}
                reasons.append(f"SMART unavailable: {e}")
            health = smart.get("health_status") or "unknown"
            smart_summary = f"SMART {health}"
            lifecycle = self._lifecycle_used(smart)
            if health == "failing":
                reasons.append("SMART self-assessment FAILED")

            if disk_type == "hdd":
                patterns = _PATTERNS if two_pattern else _PATTERNS[:1]
                for i, byte_val in enumerate(patterns, start=1):
                    passes = f"pass {i}/{len(patterns)}"
                    label = f"0x{byte_val:02X}"
                    await self._write_pattern(
                        job, device_path, size_bytes, byte_val, label, passes,
                    )
                    await self._verify_pattern(
                        job, device_path, size_bytes, byte_val, label, passes,
                        reasons,
                    )
            else:
                self._set_phase(job, "done", "SMART check complete", 100)

            status = "failed" if reasons else "passed"
            result = "failed — " + "; ".join(reasons) if reasons else "passed"
            self._finish(job, status, result)
            self._persist_test(disk_id, retain_knowledge, result, lifecycle)
            self._journal(
                job,
                level="success" if status == "passed" else "error",
                title=f"Disk test {status}",
                message=(f"{job['device_name']}: {result}"
                         + (f" ({smart_summary})" if smart_summary else "")),
            )
        except JobCancelledError:
            self._handle_cancelled(job)
        except Exception as e:
            logger.error("disk test of %s failed: %s", job["device_name"], e, exc_info=True)
            self._finish(job, "failed", f"failed — {e}")
            self._persist_test(disk_id, retain_knowledge, f"failed — {e}", lifecycle)
            self._journal(job, level="error", title="Disk test failed",
                          message=f"{job['device_name']}: {e}")

    async def _write_pattern(
        self, job: Dict[str, Any], device_path: str, size_bytes: int,
        byte_val: int, label: str, passes: str,
    ) -> None:
        self._set_phase(job, "writing", f"writing {label} ({passes})", 0)
        await self._run_bulk(
            job, bulkio.write_surface,
            device_path=device_path, pattern=byte_val, total_bytes=size_bytes,
            timeout=_bulk_timeout(size_bytes),
            op="write", category="disk-test",
        )

    async def _verify_pattern(
        self, job: Dict[str, Any], device_path: str, size_bytes: int,
        byte_val: int, label: str, passes: str, reasons: List[str],
    ) -> None:
        self._set_phase(job, "verifying", f"verifying {label} ({passes})", 0)
        try:
            mismatched = await self._run_bulk(
                job, bulkio.verify_surface,
                device_path=device_path, pattern=byte_val, total_bytes=size_bytes,
                timeout=_bulk_timeout(size_bytes),
                op="read", category="disk-test",
            )
        except (JobCancelledError, CommandTimeoutError):
            raise
        except OSError as e:
            reasons.append(f"verify read error on {label}: {str(e)[:200]}")
            return
        if mismatched:
            reasons.append(
                f"verify {label}: {mismatched} bytes did not match the written pattern"
            )

    def _lifecycle_used(self, smart: Dict[str, Any]) -> Optional[int]:
        """Best-effort lifecycle-used percentage; None when not reportable."""
        nvme = smart.get("nvme") or {}
        pct = nvme.get("percentage_used")
        if isinstance(pct, int):
            return max(0, min(100, pct))
        for attr in smart.get("attributes") or []:
            name = attr.get("name") or ""
            raw = attr.get("raw")
            value = attr.get("value")
            if name == "Percent_Lifetime_Used" and isinstance(raw, int):
                return max(0, min(100, raw))
            if name in ("Media_Wearout_Indicator", "Wear_Leveling_Count"):
                if isinstance(value, int) and 0 <= value <= 100:
                    return max(0, min(100, 100 - value))
        return None

    def _persist_test(
        self, disk_id: int, retain_knowledge: bool,
        result: str, lifecycle: Optional[int],
    ) -> None:
        if not retain_knowledge:
            return
        try:
            from ..database import get_db_context
            with get_db_context() as db:
                disk = db.query(Disk).filter(Disk.id == disk_id).first()
                if disk is not None:
                    disk.last_test_at = _utcnow()
                    disk.last_test_result = result[:500]
                    if lifecycle is not None:
                        disk.lifecycle_used = lifecycle
                    db.commit()
        except Exception:
            logger.warning("could not persist test result for disk %s", disk_id,
                           exc_info=True)

    # ── Wipe worker ───────────────────────────────────────────────────────

    async def _run_wipe(
        self, job: Dict[str, Any], disk_id: int, device_path: str,
        disk_type: str, size_bytes: int, retain_knowledge: bool,
    ) -> None:
        method: Optional[str] = None
        note: Optional[str] = None
        try:
            if disk_type == "nvme":
                self._set_phase(job, "erasing", "NVMe format (secure erase)", None)
                await run_tracked(
                    [["nvme", "format", device_path, "--ses=1"]],
                    timeout=3600,
                    should_cancel=self._should_cancel(job),
                    op="write", category="disk-wipe",
                )
                method = "nvme format --ses=1"
            elif disk_type == "ssd":
                method, note = await self._erase_sata(job, device_path, size_bytes)
            else:
                method, note = await self._erase_hdd(job, device_path, size_bytes)

            self._set_phase(job, "sampling", "sampled verification", 0)
            verdict, verdict_detail = await self._sample_verify(
                job, device_path, size_bytes,
            )

            self._finish(job, "passed", f"wiped — {method}; {verdict}")
            self._persist_wipe(disk_id, retain_knowledge)
            self._journal(
                job, level="success", title="Disk wipe finished",
                message=(f"{job['device_name']}: {method}; {verdict_detail}"
                         + (f" ({note})" if note else "")),
            )
        except JobCancelledError:
            self._handle_cancelled(job)
        except Exception as e:
            logger.error("disk wipe of %s failed: %s", job["device_name"], e, exc_info=True)
            self._finish(job, "failed", f"failed — {e}")
            self._journal(job, level="error", title="Disk wipe failed",
                          message=f"{job['device_name']}: {e}")

    async def _erase_sata(
        self, job: Dict[str, Any], device_path: str, size_bytes: int,
    ) -> Tuple[str, Optional[str]]:
        """ATA security erase for a SATA SSD, falling back to blkdiscard."""
        self._set_phase(job, "erasing", "ATA security erase", None)
        _, _, rc = await run_tracked(
            [["hdparm", "--security-erase", device_path]],
            timeout=7200,
            should_cancel=self._should_cancel(job),
            op="write", category="disk-wipe", check=False,
        )
        if rc == 0:
            return "ATA security erase", None
        self._set_phase(job, "erasing", "blkdiscard (fallback)", None)
        await run_tracked(
            [["blkdiscard", device_path]],
            timeout=_bulk_timeout(size_bytes),
            should_cancel=self._should_cancel(job),
            op="write", category="disk-wipe",
        )
        return (
            "blkdiscard",
            "ATA security erase unavailable; over-provisioned cells may retain data",
        )

    async def _erase_hdd(
        self, job: Dict[str, Any], device_path: str, size_bytes: int,
    ) -> Tuple[str, Optional[str]]:
        """ATA security erase for an HDD, falling back to a full zeros write."""
        self._set_phase(job, "erasing", "ATA security erase", None)
        _, _, rc = await run_tracked(
            [["hdparm", "--security-erase", device_path]],
            timeout=7200,
            should_cancel=self._should_cancel(job),
            op="write", category="disk-wipe", check=False,
        )
        if rc == 0:
            return "ATA security erase", None
        self._set_phase(job, "erasing", "full zeros write (fallback)", 0)
        await self._run_bulk(
            job, bulkio.write_surface,
            device_path=device_path, pattern=0, total_bytes=size_bytes,
            timeout=_bulk_timeout(size_bytes),
            op="write", category="disk-wipe",
        )
        return (
            "full zeros write",
            "ATA security erase unavailable; slow fallback overwrite used",
        )

    async def _sample_verify(
        self, job: Dict[str, Any], device_path: str, size_bytes: int,
    ) -> Tuple[str, str]:
        """Read one random 64 KiB block per GB and count non-zero samples.

        Best-effort: over-provisioned/hidden areas are not addressable from
        the host, so a clean result means "no residual data found", not a
        cryptographic guarantee.  Returns ``(verdict, human detail)``.
        """
        if size_bytes <= _SAMPLE_BLOCK:
            samples = 1
        else:
            samples = max(_SAMPLE_FLOOR, min(_SAMPLE_MAX, size_bytes // 1_000_000_000))
        usable = max(size_bytes - _SAMPLE_BLOCK, 0)
        rng = random.SystemRandom()
        offsets = sorted({
            rng.randrange(0, usable // 4096 + 1) * 4096 for _ in range(samples)
        })
        if not offsets:
            offsets = [0]

        residual = 0
        errors = 0
        fd = None
        try:
            fd = os.open(device_path, os.O_RDONLY)
            for i, off in enumerate(offsets):
                if job["cancel_requested"]:
                    raise JobCancelledError(command=f"sample verification of {job['device_name']}")
                if i % 32 == 0 or i == len(offsets) - 1:
                    self._set_phase(
                        job, "sampling",
                        f"sampled verification {i + 1}/{len(offsets)}",
                        min(99, int((i + 1) * 100 / len(offsets))),
                    )
                    await asyncio.sleep(0)
                try:
                    os.posix_fadvise(fd, off, _SAMPLE_BLOCK, os.POSIX_FADV_DONTNEED)
                except (OSError, AttributeError, ValueError):
                    pass
                try:
                    data = os.pread(fd, _SAMPLE_BLOCK, off)
                except OSError:
                    errors += 1
                    continue
                if data and data.strip(b"\x00"):
                    residual += 1
        finally:
            if fd is not None:
                os.close(fd)

        n = len(offsets)
        if errors == n:
            return "unverifiable", f"could not read {n} sampled blocks — effectiveness unknown"
        if residual:
            return (
                "residual data found",
                f"residual (non-zero) data in {residual}/{n} sampled blocks — "
                "wipe may not be totally effective",
            )
        suffix = f" ({errors} blocks unreadable)" if errors else ""
        return (
            "no residual data found",
            f"no residual data in {n} sampled blocks (best-effort){suffix}",
        )

    def _persist_wipe(self, disk_id: int, retain_knowledge: bool) -> None:
        if retain_knowledge:
            return
        try:
            from ..database import get_db_context
            with get_db_context() as db:
                disk = db.query(Disk).filter(Disk.id == disk_id).first()
                if disk is not None:
                    disk.last_test_at = None
                    disk.last_test_result = None
                    disk.lifecycle_used = None
                    db.commit()
        except Exception:
            logger.warning("could not clear test knowledge for disk %s", disk_id,
                           exc_info=True)

    # ── Shared completion helpers ─────────────────────────────────────────

    def _handle_cancelled(self, job: Dict[str, Any]) -> None:
        self._finish(job, "cancelled", "cancelled")
        self._journal(
            job, level="warning", title="Disk job cancelled",
            message=f"{job['device_name']}: cancelled during {job['phase']}",
        )

    def _journal(self, job: Dict[str, Any], *, level: str, title: str,
                 message: str) -> None:
        try:
            started = job.get("started_at")
            duration_ms = None
            if isinstance(started, datetime):
                duration_ms = int((_utcnow() - started).total_seconds() * 1000)
            notification_store.add(
                level=level, title=title, message=message, source="disk",
                duration_ms=duration_ms,
            )
        except Exception:
            logger.warning("could not journal disk job result", exc_info=True)