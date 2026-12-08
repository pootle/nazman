"""Background watcher: backup-disk presence transitions and idle spin-down.

One loop (default 60 s) with two duties:

* Presence watching — every declared backup disk is checked for removal and
  re-appearance; transitions (removed / returned / replaced / changed) are
  recorded in an in-memory ring buffer that the Backup and Disks pages show.
  Steady-state presence uses filesystem checks only (``os.path.exists`` /
  ``is_mount``) because probing a sleeping disk with blkid would wake it and
  defeat spin-down; the filesystem UUID is re-read only when a disk first
  appears or reappears.
* Spin-down — every rotational disk that is not a member of an imported pool
  and not an OS disk gets an ``hdparm -S`` standby timer
  (``disk_spindown_minutes``; 0 disables).  Pool disks are excluded because
  ZFS I/O can stall or fault a vdev when a member takes seconds to wake, and
  txg syncs would keep them spinning anyway.

Nothing here mounts, wakes or force-spins disks: ``hdparm -S`` only sets the
drive's own idle timer, and the drive wakes on any access.  Events are
ephemeral (they survive only while the process runs); live per-disk probe
state is owned by ZfsBackupManager.
"""

import asyncio
import logging
import os
import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import get_settings
from ..database import get_db_context
from ..models.backup_zfs import BackupDisk
from ..utils import devices as device_utils
from ..utils import zfs_query
from ..utils.commands import run_command
from ..utils.devices import normalize_base_name, partition_by_id, resolve_usb_by_id

logger = logging.getLogger(__name__)

DEFAULT_WATCH_INTERVAL = 60
EVENT_LIMIT = 50

SYS_BLOCK_DIR = "/sys/block"

# Real whole-disk kernel names; excludes dm/md/loop/zram and partitions.
_REAL_DISK_RE = re.compile(
    r"^(?:sd[a-z]+|hd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$"
)

PRESENT = "present"
MISMATCH = "mismatch"
OFFLINE = "offline"

# Transition -> event kind (missing pairs, e.g. present->mismatch variants
# already covered, never fire).
_TRANSITION_KINDS = {
    (PRESENT, OFFLINE): "removed",
    (MISMATCH, OFFLINE): "removed",
    (OFFLINE, PRESENT): "returned",
    (OFFLINE, MISMATCH): "replaced",
    (PRESENT, MISMATCH): "changed",
    (MISMATCH, PRESENT): "restored",
}

_EVENT_DETAILS = {
    "replaced": "a different filesystem is present where the declared volume was",
    "changed": "the filesystem UUID no longer matches the declared volume",
    "restored": "the declared volume is present again",
}


@dataclass(frozen=True)
class _BackupDiskView:
    """Plain snapshot of a declared backup disk.

    The watcher keeps its observations between ticks; ORM instances cannot
    outlive the session that loaded them (the context manager commits,
    which expires them, and closes, which detaches them), so every field
    the loop touches is copied out inside the session.
    """

    id: int
    disk_id: int
    backup_set_id: Optional[int]
    label: Optional[str]
    fs_uuid: Optional[str]
    mount_point: str
    partition_number: Optional[int]
    disk_by_id: Optional[str]


def spindown_value(minutes: int) -> int:
    """Encode a minute count as an ``hdparm -S`` standby timer value.

    Values 1-240 are 5-second units (up to 20 minutes); 252 is 21 minutes;
    241-251 are 30-minute units (30 minutes up to 5.5 hours).  Counts past
    the encodable range clamp to the longest supported timeout; <= 0 means
    disabled (0).
    """
    m = max(0, int(minutes))
    if m == 0:
        return 0
    if m <= 20:
        return m * 12
    if m <= 29:
        return 252
    return min(240 + (m + 29) // 30, 251)


class DiskWatchManager:
    """Watches declared backup disks and keeps idle rotational disks asleep."""

    def __init__(
        self,
        interval: int = DEFAULT_WATCH_INTERVAL,
        event_limit: int = EVENT_LIMIT,
    ) -> None:
        self._interval = interval
        self._task: Optional[asyncio.Task] = None
        self._events = deque(maxlen=event_limit)
        self._states: Dict[int, str] = {}
        self._applied: Dict[str, int] = {}
        self._power: Dict[str, Dict[str, Any]] = {}

    # ── Lifecycle ────────────────────────────────────────────────────────

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Disk watch tick failed")
            await asyncio.sleep(self._interval)

    async def _tick(self) -> None:
        await self._watch_backup_disks()
        await self._apply_spindown()

    # ── Public views ─────────────────────────────────────────────────────

    def recent_events(self, limit: int = 20) -> List[Dict[str, Any]]:
        """The ``limit`` most recent transition events (newest first)."""
        return list(self._events)[:max(0, limit)]

    def power_report(self) -> Dict[str, Any]:
        """Spin-down configuration + per-disk state for the UI."""
        minutes = max(0, get_settings().disk_spindown_minutes)
        return {
            "enabled": minutes > 0,
            "minutes": minutes,
            "disks": dict(self._power),
        }

    def power_for(self, base: Optional[str]) -> Optional[Dict[str, Any]]:
        """The watcher's spin-down state for one disk's kernel base name."""
        if not base:
            return None
        return self._power.get(base)

    # ── Backup-disk presence watching ────────────────────────────────────

    async def _watch_backup_disks(self) -> None:
        with get_db_context() as db:
            recs = db.query(BackupDisk).order_by(BackupDisk.id).all()
            views = [
                _BackupDiskView(
                    id=r.id,
                    disk_id=r.disk_id,
                    backup_set_id=r.backup_set_id,
                    label=r.label,
                    fs_uuid=r.fs_uuid,
                    mount_point=r.mount_point,
                    partition_number=r.partition_number,
                    disk_by_id=r.disk.by_id if r.disk else None,
                )
                for r in recs
            ]
        live_ids = set()
        for rec in views:
            live_ids.add(rec.id)
            prev = self._states.get(rec.id)
            state = await self._probe_presence(rec, verify_uuid=prev is None or prev == OFFLINE)
            self._states[rec.id] = state
            if prev is not None and prev != state:
                self._record_transition(rec, prev, state)
        for disk_id in list(self._states):
            if disk_id not in live_ids:
                del self._states[disk_id]

    async def _probe_presence(self, rec: _BackupDiskView, verify_uuid: bool) -> str:
        """Where is the declared volume right now, without waking anything?

        ``verify_uuid`` reads the filesystem UUID with blkid, which spins up a
        sleeping disk; callers pass it only for the first observation and for
        disks that just (re)appeared.  A mounted volume is implicitly verified
        by the mount itself.
        """
        dev = self._dev_path(rec)
        if not dev or not os.path.exists(dev):
            return OFFLINE
        if Path(rec.mount_point).is_mount():
            return PRESENT
        if not verify_uuid or not rec.fs_uuid:
            return PRESENT
        current = await self._fs_uuid(dev)
        return PRESENT if current == rec.fs_uuid else MISMATCH

    def _dev_path(self, rec: _BackupDiskView) -> Optional[str]:
        """Current device path of the declared volume (port-move aware)."""
        if not rec.disk_by_id:
            return None
        dev = partition_by_id(rec.disk_by_id, rec.partition_number or 1)
        if dev and os.path.exists(dev):
            return dev
        alt = resolve_usb_by_id(rec.disk_by_id)
        if alt:
            alt_dev = partition_by_id(alt, rec.partition_number or 1)
            if alt_dev and os.path.exists(alt_dev):
                return alt_dev
        return dev

    async def _fs_uuid(self, dev: str) -> Optional[str]:
        try:
            out, _, rc = await run_command(
                ["blkid", "-s", "UUID", "-o", "value", dev],
                timeout=30, check=False, op="read", category="disk",
            )
        except Exception:
            return None
        if rc != 0:
            return None
        value = out.strip()
        return value or None

    def _record_transition(self, rec: _BackupDiskView, prev: str, state: str) -> None:
        kind = _TRANSITION_KINDS.get((prev, state))
        if kind is None:
            return
        self._events.appendleft({
            "backup_disk_id": rec.id,
            "disk_id": rec.disk_id,
            "backup_set_id": rec.backup_set_id,
            "label": rec.label or rec.fs_uuid,
            "kind": kind,
            "at": datetime.now(timezone.utc).isoformat(),
            "detail": _EVENT_DETAILS.get(kind),
        })
        logger.info("Backup disk %r: %s -> %s (%s)", rec.label or rec.id, prev, state, kind)

    # ── Spin-down ────────────────────────────────────────────────────────

    async def _apply_spindown(self) -> None:
        minutes = max(0, get_settings().disk_spindown_minutes)
        disks = self._block_disks()
        if minutes <= 0 or not disks:
            self._power = {}
            self._applied.clear()
            return
        value = spindown_value(minutes)
        members = await zfs_query.pool_member_paths()
        pool_bases = {normalize_base_name(path) for path in members}
        os_bases = await device_utils.os_disk_names()

        power: Dict[str, Dict[str, Any]] = {}
        for base, rotational in disks:
            entry: Dict[str, Any] = {
                "rotational": rotational,
                "eligible": False,
                "reason": None,
                "minutes": minutes,
                "applied": False,
                "error": None,
            }
            if not rotational:
                power[base] = entry
                self._applied.pop(base, None)
                continue
            if base in pool_bases:
                entry["reason"] = "pool"
                power[base] = entry
                self._applied.pop(base, None)
                continue
            if base in os_bases:
                entry["reason"] = "os"
                power[base] = entry
                self._applied.pop(base, None)
                continue
            entry["eligible"] = True
            if self._applied.get(base) == value:
                entry["applied"] = True
                power[base] = entry
                continue
            ok, error = await self._set_standby(base, value)
            if ok:
                self._applied[base] = value
                entry["applied"] = True
            else:
                self._applied.pop(base, None)
                entry["error"] = error
            power[base] = entry
        for base in list(self._applied):
            if base not in {name for name, _ in disks}:
                self._applied.pop(base)
        self._power = power

    def _block_disks(self) -> List[tuple]:
        """``(kernel_name, rotational)`` for every real whole disk in sysfs."""
        out: List[tuple] = []
        try:
            names = os.listdir(SYS_BLOCK_DIR)
        except OSError:
            return out
        for name in sorted(names):
            if not _REAL_DISK_RE.match(name):
                continue
            try:
                with open(os.path.join(SYS_BLOCK_DIR, name, "queue", "rotational")) as fh:
                    rotational = fh.read().strip() == "1"
            except OSError:
                continue
            out.append((name, rotational))
        return out

    async def _set_standby(self, base: str, value: int) -> tuple:
        """Apply the standby timer; returns ``(ok, error_or_None)``."""
        try:
            _, err, rc = await run_command(
                ["hdparm", "-S", str(value), f"/dev/{base}"],
                timeout=30, check=False, op="system", category="disk",
            )
        except Exception as e:
            return False, str(e)
        if rc != 0:
            message = (err or "").strip()[:200] or f"hdparm exited {rc}"
            logger.warning("hdparm -S %s on /dev/%s failed: %s", value, base, message)
            return False, message
        return True, None
