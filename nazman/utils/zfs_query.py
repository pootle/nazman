"""Shared live-ZFS query helpers.

Several managers need the same handful of read-only ZFS facts (does a dataset
exist, what filesystems live under a root, which NFS clients are connected).
Centralising them here keeps the ZFS CLI surface in one auditable place and
removes the duplicated parse loops that previously drifted apart.
"""

import json
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .commands import run_command, run_zfs, run_zpool
from .devices import normalize_base_name


async def dataset_exists(dataset_name: str) -> bool:
    """Confirm a dataset currently exists in ZFS by its full name."""
    stdout, _, rc = await run_zfs(
        "list", "-H", "-o", "name", dataset_name, check=False, op="read"
    )
    return rc == 0 and dataset_name in stdout.split()


async def dataset_mountpoint(dataset_name: str) -> Optional[str]:
    """The dataset's live mountpoint, or ``None`` when it has none.

    Custom mountpoints (``zfs set mountpoint=/fast``) are common, so callers
    must never assume ``/<dataset>``. ``none``/``legacy`` have no managed path.
    """
    stdout, _, rc = await run_zfs(
        "get", "-H", "-o", "value", "mountpoint", dataset_name,
        check=False, op="read",
    )
    if rc != 0:
        return None
    value = stdout.strip()
    if not value or value in ("-", "none", "legacy"):
        return None
    return value


async def dataset_mounted(dataset_name: str) -> bool:
    """Whether ZFS currently reports the dataset as mounted."""
    stdout, _, rc = await run_zfs(
        "get", "-H", "-o", "value", "mounted", dataset_name,
        check=False, op="read",
    )
    return rc == 0 and stdout.strip() == "yes"


async def all_filesystem_names() -> List[str]:
    """Full names of every filesystem dataset on the host, excluding pool roots."""
    stdout, _, rc = await run_zpool("list", "-H", "-o", "name", check=False, op="read")
    if rc != 0:
        return []
    roots = [line.strip() for line in stdout.splitlines() if line.strip()]
    names: List[str] = []
    for root in roots:
        names.extend(await list_filesystem_names(root))
    return names


async def list_filesystem_names(root: str) -> List[str]:
    """Full names of every filesystem dataset under ``root``, excluding root."""
    stdout, _, rc = await run_zfs(
        "list", "-H", "-o", "name", "-t", "filesystem", "-r", root,
        check=False, op="read",
    )
    if rc != 0:
        return []
    return [line.strip() for line in stdout.splitlines()
            if line.strip() and line.strip() != root]


async def showmount_clients(paths: List[str]) -> List[Dict[str, str]]:
    """NFS clients currently connected to any of the given export paths.

    Parses ``showmount -a`` ("client:host/path" lines) and returns
    ``{"client", "path"}`` dicts for entries whose path equals or sits under
    one of ``paths``.  Returns an empty list when showmount is unavailable or
    the NFS server is not running.
    """
    clients: List[Dict[str, str]] = []
    try:
        stdout, _, rc = await run_command(["showmount", "-a"], timeout=15, check=False)
        if rc != 0:
            return clients
        for line in stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("All mount") or ":" not in line:
                continue
            client, path = line.rsplit(":", 1)
            path = path.strip()
            if any(path == p or path.startswith(p + "/") for p in paths):
                clients.append({"client": client.strip(), "path": path})
    except Exception:
        pass  # showmount unavailable or no NFS server
    return clients


def pools_for_by_id(pool_members: Dict[str, str], by_id: Optional[str]) -> List[str]:
    """Distinct pools that own ``by_id``, in the order ``pool_member_for_by_id`` prefers.

    A partitioned disk can supply multiple pools at once (one ``-partN`` leaf in
    each).  Preference matches :func:`pool_member_for_by_id`: an exact
    whole-disk member first, then ``-partN`` children in map order.
    """
    if not by_id:
        return []
    basename = by_id.rsplit("/", 1)[-1]
    pools: List[str] = []
    for key in (by_id, basename):
        pool = pool_members.get(key)
        if pool and pool not in pools:
            pools.append(pool)
    for dev, pool in pool_members.items():
        if dev.startswith((f"{by_id}-part", f"{basename}-part")) and pool not in pools:
            pools.append(pool)
    return pools


def pool_member_for_by_id(pool_members: Dict[str, str], by_id: Optional[str]) -> Optional[str]:
    """Return the pool owning ``by_id`` (exact, basename, or any -partN child).

    ``pool_members`` is a map from device path -> pool name as produced by
    ``zpool status -j`` parsing.  Partitioned pool members are matched via
    their ``-partN`` children.
    """
    pools = pools_for_by_id(pool_members, by_id)
    return pools[0] if pools else None


def pool_member_for_disk(pool_members: Dict[str, str], disk) -> Optional[str]:
    """Return the name of the pool that owns ``disk`` (whole disk or any partition)."""
    return pool_member_for_by_id(pool_members, disk.by_id if disk else None)


def pools_for_disk(pool_members: Dict[str, str], disk) -> List[str]:
    """Every distinct pool that owns ``disk`` (whole disk or any of its partitions)."""
    return pools_for_by_id(pool_members, disk.by_id if disk else None)


def iter_vdev_disks(vdev: Dict[str, Any]) -> Iterator[Tuple[Dict[str, Any], Optional[str], Optional[str]]]:
    """Yield ``(leaf, path, name)`` for every leaf disk entry in a vdev tree."""
    kind = vdev.get("type") or vdev.get("vdev_type")
    if kind == "disk":
        yield vdev, vdev.get("path"), vdev.get("name")
    children = vdev.get("vdevs", {})
    if isinstance(children, dict):
        for child in children.values():
            yield from iter_vdev_disks(child)
    elif isinstance(children, list):
        for child in children:
            yield from iter_vdev_disks(child)


async def pool_member_paths() -> Dict[str, str]:
    """Map every leaf device used by imported pools to its pool name.

    Keys are the device paths reported by ``zpool status -j`` (stable
    by-id whole-disk paths or ``-partN`` partition paths), so partitioned
    pool members are matched exactly rather than via whole-disk identity.
    Special/log/cache leaves live under separate top-level keys in the
    status JSON and are included too.  Returns ``{}`` on any failure.
    """
    members: Dict[str, str] = {}
    try:
        stdout, _, rc = await run_zpool("status", "-j", check=False, op="read")
        if rc != 0:
            return members
        data = json.loads(stdout)
        pools = data.get("pools", {})
        if not isinstance(pools, dict):
            return members
        for pool_name, pool_data in pools.items():
            trees = [pool_data.get("vdevs", {})]
            trees.extend(pool_data.get(key, {}) for key in ("special", "log", "cache"))
            for tree in trees:
                if not isinstance(tree, dict):
                    continue
                for vdev in tree.values():
                    for leaf, path, name in iter_vdev_disks(vdev):
                        members.setdefault(path or name, pool_name)
        return members
    except Exception:
        return {}


def pool_vdev_bases(
    status_info: Dict,
    valid_bases: List[str],
    groups: tuple = ("data_vdevs", "special_vdevs", "log_vdevs", "cache_vdevs"),
    limit: Optional[int] = None,
) -> List[str]:
    """Base disk names of a pool's vdev leaves, restricted to ``valid_bases``.

    ``status_info`` is the parsed dict from ``zpool status -j`` (as returned
    by ZfsManager.get_pool_status).  Groups are scanned in order so data
    disks take precedence over special/log/cache on the dashboard.
    """
    bases: List[str] = []
    for group in groups:
        for vdev in status_info.get(group, []):
            for child in vdev.get("children", []):
                leaf = child.get("name") or child.get("path") or ""
                base = normalize_base_name(leaf)
                if base in valid_bases and base not in bases:
                    bases.append(base)
                if limit is not None and len(bases) >= limit:
                    return bases[:limit]
    return bases[:limit] if limit else bases


def pool_scan(pool_info: Dict[str, Any]) -> Dict[str, Any]:
    """The scrub/resilver block of one pool from ``zpool status -j``."""
    return pool_info.get("scan_stats") or pool_info.get("scan") or {}


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


async def read_pools() -> Dict[str, Any]:
    """``zpool status`` of every imported pool, with exact numbers."""
    stdout, _, rc = await run_zpool("status", "-j", "-p", op="read", check=False)
    return (json.loads(stdout).get("pools") or {}) if rc == 0 else {}


def running_scans(pools: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Scrubs and resilvers in progress; a paused scrub is not running."""
    scans = []
    for name, info in pools.items():
        scan = pool_scan(info)
        if str(scan.get("state", "")).upper() != "SCANNING" or _int(scan.get("scrub_pause")):
            continue
        total = _int(scan.get("to_examine")) - _int(scan.get("skipped"))
        issued = _int(scan.get("issued"))
        elapsed = time.time() - _int(scan.get("pass_start")) - _int(scan.get("scrub_spent_paused"))
        speed = _int(scan.get("issued_bytes_per_scan")) / elapsed if elapsed > 0 else 0
        scans.append({
            "pool": name,
            "function": str(scan.get("function") or "scan").lower(),
            "progress_pct": round(min(100.0, 100 * issued / total), 1) if total > 0 else None,
            "started_at": _int(scan.get("start_time")) or None,
            "speed_bps": int(speed) or None,
            "eta_seconds": int(max(0, total - issued) / speed) if speed > 0 and total > 0 else None,
        })
    return scans
