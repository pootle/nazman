"""What the front LEDs should say: running tasks, pool state and disk faults.

Joins the active-task list, ``zpool status`` and SMART health per drive bay and
writes the result for the fan service, which owns the lights.
"""

import asyncio
import logging
import os
import re
import time
from typing import Any, Dict, Iterator, Optional

from ..database import get_db_context
from ..models.disk import Disk
from ..utils import front_panel, ugreen
from ..utils.devices import normalize_base_name
from ..utils.exceptions import NAZManError
from ..utils.zfs_query import pool_scan

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 10
FIND_SECONDS = 300

_PORT_RE = re.compile(r"-ata-([1-4])(?:\.\d+)?$")
_ERROR_FIELDS = ("read_errors", "write_errors", "checksum_errors")


def _leaf_disks(vdevs: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    for vdev in (vdevs or {}).values():
        if vdev.get("vdevs"):
            yield from _leaf_disks(vdev["vdevs"])
        elif vdev.get("vdev_type") == "disk":
            yield vdev


def _count(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _kernel_disk(path: Optional[str]) -> Optional[str]:
    if not path or not os.path.exists(path):
        return None
    return normalize_base_name(os.path.basename(os.path.realpath(path)))


def vdev_bay(vdev: Dict[str, Any], bays: Dict[int, str]) -> Optional[int]:
    """The bay of a pool disk.

    A dead disk has no device left, so fall back to the port ZFS recorded for
    it, unless another disk is in that bay now.
    """
    name = _kernel_disk(vdev.get("path"))
    if name:
        return next((bay for bay, disk in bays.items() if disk == name), None)
    match = _PORT_RE.search(vdev.get("phys_path") or "")
    bay = int(match.group(1)) if match else None
    return bay if bay not in bays else None


class PanelStatusService:
    def __init__(self, task_status) -> None:
        self.task_status = task_status
        self._find: Dict[int, float] = {}
        self._task: Optional[asyncio.Task] = None

    @property
    def enabled(self) -> bool:
        return os.path.lexists(ugreen.FAN_UNIT_ENABLED)

    def bay_of(self, device_name: Optional[str]) -> Optional[int]:
        """The drive bay of a disk, or None when there are no bay lights."""
        if not device_name or not self.enabled:
            return None
        return next((b for b, d in ugreen.bay_disks().items() if d == device_name), None)

    def finding(self, bay: Optional[int]) -> bool:
        return bay is not None and self._find.get(bay, 0) > time.time()

    async def find(self, device_name: Optional[str], on: bool) -> int:
        """Blink the light of the bay holding ``device_name`` for a few minutes."""
        bay = self.bay_of(device_name)
        if bay is None:
            raise NAZManError("This disk is not in a bay with a light")
        if on:
            self._find[bay] = time.time() + FIND_SECONDS
        else:
            self._find.pop(bay, None)
        await self.refresh()
        return bay

    def _pool_health(self, pools: Dict[str, Any], bays: Dict[int, str]) -> Dict[str, Any]:
        failed = warning = False
        levels: Dict[str, str] = {}
        for info in pools.values():
            failed |= str(info.get("state") or "ONLINE").upper() != "ONLINE"
            warning |= _count(pool_scan(info).get("errors")) > 0
            for vdev in _leaf_disks(info.get("vdevs")):
                bad = str(vdev.get("state") or "ONLINE").upper() != "ONLINE"
                errors = any(_count(vdev.get(f)) for f in _ERROR_FIELDS)
                if not (bad or errors):
                    continue
                bay = vdev_bay(vdev, bays)
                if bay is None:
                    failed, warning = failed or bad, warning or errors
                elif bad or levels.get(str(bay)) != "failed":
                    levels[str(bay)] = "failed" if bad else "warning"
        return {"failed": failed, "warning": warning, "bays": levels}

    async def build(self, db) -> Dict[str, Any]:
        bays = ugreen.bay_disks()
        tasks = await self.task_status.active_tasks(db)
        status = self._pool_health(await self.task_status.pools(), bays)
        for disk in db.query(Disk).filter(Disk.health_status == "failing").all():
            name = _kernel_disk(disk.by_id)
            for bay, present in bays.items():
                if present == name:
                    status["bays"].setdefault(str(bay), "warning")
        now = time.time()
        self._find = {bay: until for bay, until in self._find.items() if until > now}
        status.update(
            updated=now,
            waiting=any(t.get("waiting") for t in tasks),
            working=any(not t.get("waiting") for t in tasks),
            find={str(bay): until for bay, until in self._find.items()},
        )
        return status

    async def refresh(self) -> None:
        with get_db_context() as db:
            status = await self.build(db)
        front_panel.write_status(status)

    async def start(self) -> None:
        if self._task is None and ugreen.is_supported_model():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            if self.enabled:
                try:
                    await self.refresh()
                except Exception:
                    logger.exception("could not update the front panel status")
            await asyncio.sleep(INTERVAL_SECONDS)
