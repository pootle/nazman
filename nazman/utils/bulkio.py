"""Page-aligned O_DIRECT bulk I/O for whole-surface test/wipe operations.

NAZMan's own replacement for ``dd`` pipelines: some distributions ship a
coreutils rewrite whose direct-I/O path misbehaves, and whole-surface work
needs exact sizing, honest end-of-device semantics and byte-precise progress
anyway.  Buffers are page-aligned via :mod:`mmap` so O_DIRECT is always
legal, and the device's logical block size is read from sysfs so 512e and
4Kn media both work.

The functions here are synchronous and blocking: they run in a dedicated
worker thread (see ``DiskJobManager._run_bulk``) and report progress between
chunks, so cancellation takes effect within one chunk.
"""

from __future__ import annotations

import errno
import mmap
import os
from typing import Callable, Optional

from .exceptions import JobCancelledError

_CHUNK = 16 * 1024 * 1024
_DEFAULT_BLOCK = 512


def _logical_block_size(device_path: str) -> int:
    """The device's logical block size from sysfs; 512 when unknown."""
    try:
        st = os.stat(device_path)
        sysfs = f"/sys/dev/block/{os.major(st.st_rdev)}:{os.minor(st.st_rdev)}"
        with open(os.path.join(sysfs, "queue", "logical_block_size")) as fh:
            value = int(fh.read().strip())
        if value > 0:
            return value
    except (OSError, ValueError):
        pass
    return _DEFAULT_BLOCK


def write_surface(
    device_path: str,
    pattern: int,
    total_bytes: int,
    *,
    on_progress: Optional[Callable[[int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> int:
    """Write ``total_bytes`` of repeated ``pattern`` across the device.

    Returns the number of bytes written.  Raises :class:`JobCancelledError`
    when ``should_cancel`` flips between chunks; ENOSPC means the device is
    smaller than recorded and fails loudly instead of pretending success.
    """
    block = _logical_block_size(device_path)
    total_bytes -= total_bytes % block
    written = 0
    fd = os.open(device_path, os.O_WRONLY | os.O_DIRECT)
    try:
        # No explicit mm.close(): a memoryview handed to pwrite keeps the
        # mapping exported, and closing under an in-flight view raises
        # BufferError — the mapping is released with the object instead.
        mm = mmap.mmap(-1, _CHUNK)
        mm[:_CHUNK] = bytes([pattern & 0xFF]) * _CHUNK
        while written < total_bytes:
            if should_cancel is not None and should_cancel():
                raise JobCancelledError(command=f"bulk write of {device_path}")
            size = min(_CHUNK, total_bytes - written)
            size -= size % block
            if size <= 0:
                break
            try:
                written += os.pwrite(fd, memoryview(mm)[:size], written)
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    raise OSError(
                        errno.ENOSPC,
                        f"device full after {written} of {total_bytes} recorded bytes",
                    ) from e
                raise
            if on_progress is not None:
                on_progress(written)
    finally:
        os.close(fd)
    return written


def verify_surface(
    device_path: str,
    pattern: int,
    total_bytes: int,
    *,
    on_progress: Optional[Callable[[int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> int:
    """Read the whole surface back and count bytes differing from ``pattern``.

    Returns the mismatch count (0 means the surface still holds exactly what
    was written).  Read errors (e.g. EIO on damaged sectors) propagate as
    :class:`OSError`.
    """
    block = _logical_block_size(device_path)
    total_bytes -= total_bytes % block
    mismatched = 0
    done = 0
    fd = os.open(device_path, os.O_RDONLY | os.O_DIRECT)
    try:
        # See write_surface: the mapping is released with the object, never
        # closed while a preadv view could still be in flight.
        mm = mmap.mmap(-1, _CHUNK)
        while done < total_bytes:
            if should_cancel is not None and should_cancel():
                raise JobCancelledError(command=f"bulk verify of {device_path}")
            size = min(_CHUNK, total_bytes - done)
            size -= size % block
            if size <= 0:
                break
            got = os.preadv(fd, [memoryview(mm)[:size]], done)
            if got <= 0:
                break
            data = mm[:got]
            mismatched += got - data.count(pattern & 0xFF)
            done += got
            if on_progress is not None:
                on_progress(done)
    finally:
        os.close(fd)
    return mismatched
