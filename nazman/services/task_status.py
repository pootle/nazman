"""Aggregate long-running work into one view for the global activity indicator.

Backups, system restores and scheduled tasks each track their own state in
different places, while ZFS alone knows about scrubs, resilvers and files
arriving from a PC backup; this service composes them into a single list
of currently-running tasks so any screen can show what the NAS is busy with.
Cross-domain like the other services, so it reaches into the injected managers
rather than duplicating their queries.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from ..utils.dataset_writes import DatasetWriteWatcher
from ..utils.zfs_query import read_pools, running_scans

logger = logging.getLogger(__name__)


# Every open page polls the active tasks; ask ZFS less often than that.
POOL_CACHE_SECONDS = 30


class TaskStatusService:
    def __init__(self, backup_groups=None, system_restore=None, scheduler=None,
                 disk_jobs=None):
        self.backup_groups = backup_groups
        self.system_restore = system_restore
        self.scheduler = scheduler
        self.disk_jobs = disk_jobs
        self._writes = DatasetWriteWatcher()
        self._pools: dict = {}
        self._pools_at: Optional[float] = None

    async def active_tasks(self, db: Session) -> list[dict]:
        """Every currently-running long task, newest-first within each kind."""
        tasks: list[dict] = []
        tasks.extend(await self._backups(db))
        tasks.extend(self._restores())
        tasks.extend(self._disk_jobs())
        tasks.extend(await self._pool_scans())
        tasks.extend(self._pc_backups(db))
        tasks.extend(await self._scheduled(db))
        return tasks

    async def _backups(self, db: Session) -> list[dict]:
        if self.backup_groups is None:
            return []
        try:
            sessions = await self.backup_groups.list_sessions(db, limit=50)
        except Exception:
            logger.warning("could not list backup sessions", exc_info=True)
            return []
        out = []
        for s in sessions:
            if s.get("status") == "waiting":
                prompt = s.get("prompt") or {}
                out.append({
                    "kind": "backup",
                    "id": s.get("id"),
                    "label": (s.get("group_name") or "Backup") + " — needs you",
                    "waiting": True,
                    "detail": prompt.get("message"),
                    "progress_pct": None,
                    "started_at": s.get("started_at"),
                    "link": "/backup",
                })
                continue
            if s.get("status") != "running":
                continue
            out.append({
                "kind": "backup",
                "id": s.get("id"),
                "label": s.get("group_name") or "Backup",
                "detail": s.get("current_dataset"),
                "progress_pct": s.get("progress_pct"),
                "started_at": s.get("started_at"),
                "link": "/backup",
            })
        return out

    def _restores(self) -> list[dict]:
        if self.system_restore is None:
            return []
        try:
            return self.system_restore.active_jobs()
        except Exception:
            logger.warning("could not read restore job", exc_info=True)
            return []

    def _disk_jobs(self) -> list[dict]:
        if self.disk_jobs is None:
            return []
        try:
            return self.disk_jobs.active_jobs()
        except Exception:
            logger.warning("could not read disk jobs", exc_info=True)
            return []

    async def pools(self) -> dict:
        """Recent ``zpool status`` data, shared with the front panel lights."""
        now = time.monotonic()
        if self._pools_at is None or now - self._pools_at >= POOL_CACHE_SECONDS:
            try:
                self._pools = await read_pools()
            except Exception:
                logger.warning("could not read pool status", exc_info=True)
                self._pools = {}
            self._pools_at = now
        return self._pools

    async def _pool_scans(self) -> list[dict]:
        """Scrubs and resilvers, which ZFS runs in the background."""
        return [
            {
                "kind": s["function"],
                "id": s["pool"],
                "label": f"{s['function'].capitalize()} {s['pool']}",
                "detail": None,
                "progress_pct": s["progress_pct"],
                "speed_bps": s["speed_bps"],
                "eta_seconds": s["eta_seconds"],
                "started_at": (
                    datetime.fromtimestamp(s["started_at"], timezone.utc)
                    if s["started_at"] else None
                ),
                "link": "/pools",
            }
            for s in running_scans(await self.pools())
        ]

    def _pc_backups(self, db: Session) -> list[dict]:
        from ..models.pc_backup import PcBackupEntry

        try:
            entries = db.query(PcBackupEntry).all()
            active = self._writes.active(e.dataset for e in entries)
        except Exception:
            logger.warning("could not check PC backups", exc_info=True)
            return []
        return [
            {
                "kind": "pc-backup",
                "id": e.id,
                "label": e.name,
                "detail": "receiving files",
                "progress_pct": None,
                "started_at": None,
                "link": "/pc-backups",
            }
            for e in entries if e.dataset in active
        ]

    async def _scheduled(self, db: Session) -> list[dict]:
        from ..models.scheduler import ScheduledTask, TaskHistory

        try:
            rows = (
                db.query(TaskHistory, ScheduledTask)
                .join(ScheduledTask, ScheduledTask.id == TaskHistory.task_id)
                .filter(TaskHistory.status == "running")
                .order_by(TaskHistory.id.desc())
                .all()
            )
        except Exception:
            logger.warning("could not list scheduled tasks", exc_info=True)
            return []
        return [
            {
                "kind": "scheduled",
                "id": task.id,
                "label": (task.task_type or "task").replace("_", " ").title(),
                "detail": task.name or task.config,
                "progress_pct": None,
                "started_at": history.started_at,
                "link": "/settings",
            }
            for history, task in rows
        ]