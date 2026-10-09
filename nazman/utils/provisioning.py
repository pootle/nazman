"""Shared OS-level identity provisioning.

Both NFS (``all_squash``) and SMB (``force user``) rely on one shared
anonymous identity so clients' reads/writes land on the same POSIX user.
Ensuring that identity and preparing dataset directories is one routine,
kept here so the two sharing managers cannot drift apart.
"""

from . import zfs_query
from .commands import run_command, run_zfs

ANON_USER = "nfsanon"
ANON_UID = 65533
ANON_GID = 65533


async def ensure_anon_user() -> None:
    """Idempotently ensure the shared anonymous user/group exists."""
    _, _, rc = await run_command(
        ["getent", "group", ANON_USER], timeout=10, check=False
    )
    if rc != 0:
        await run_command(
            ["groupadd", "-g", str(ANON_GID), ANON_USER], timeout=30
        )
    _, _, rc = await run_command(
        ["getent", "passwd", ANON_USER], timeout=10, check=False
    )
    if rc != 0:
        await run_command(
            [
                "useradd", "-r", "-g", str(ANON_GID),
                "-u", str(ANON_UID), "-M",
                "-s", "/usr/sbin/nologin",
                "-d", "/var/lib/nfs", ANON_USER,
            ],
            timeout=30,
        )


async def _ensure_mounted(dataset_name: str) -> str:
    """Return the dataset's mountpoint, mounting it first if necessary.

    A dataset can be unmounted (or use a custom mountpoint), so the default
    ``/<dataset>`` path is not assumed. Sharing an unmounted dataset would also
    export a path clients cannot see.
    """
    mountpoint = await zfs_query.dataset_mountpoint(dataset_name)
    if mountpoint is None:
        raise RuntimeError(f"Dataset '{dataset_name}' has no usable mountpoint")
    if not await zfs_query.dataset_mounted(dataset_name):
        _, stderr, rc = await run_zfs("mount", dataset_name, check=False)
        if rc != 0 and "already mounted" not in (stderr or "").lower():
            raise RuntimeError(
                f"Failed to mount dataset '{dataset_name}': {stderr.strip()}"
            )
    return mountpoint


async def prepare_dataset_dir(dataset_name: str, category: str) -> None:
    """Make a shared dataset directory group-writable by the anon user."""
    mountpoint = await _ensure_mounted(dataset_name)
    await run_command(
        ["chown", f":{ANON_USER}", mountpoint],
        timeout=30, op="write", category=category,
    )
    # 0775, not 2775: the service runs with RestrictSUIDSGID/NoNewPrivileges,
    # which reject setting the SGID bit. Group inheritance is unnecessary since
    # every client is forced to ANON_USER/ANON_GID anyway.
    await run_command(
        ["chmod", "775", mountpoint],
        timeout=30, op="write", category=category,
    )
