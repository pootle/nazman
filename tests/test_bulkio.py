"""Tests for the page-aligned O_DIRECT bulk I/O helpers (nazman.utils.bulkio)."""

import errno
import io
import os
import tempfile
import types
import pytest
from unittest.mock import patch

from nazman.utils import bulkio
from nazman.utils.exceptions import JobCancelledError

_CHUNK = bulkio._CHUNK


@pytest.fixture()
def fake_device(tmp_path):
    """A real backing file standing in for a block device at /dev/fake.

    O_DIRECT is asserted at open time but stripped: tmpfs cannot honour it,
    and the chunking/alignment logic under test is flag-independent.
    """
    path = tmp_path / "device"
    path.write_bytes(b"")
    real_open = os.open

    def fake_open(dev_path, flags, *args, **kwargs):
        if dev_path == "/dev/fake":
            assert flags & os.O_DIRECT, "bulk I/O must request O_DIRECT"
            dev_path = str(path)
            flags &= ~os.O_DIRECT
        return real_open(dev_path, flags, *args, **kwargs)

    with patch.object(bulkio.os, "open", fake_open):
        yield str(path)


def test_write_then_verify_roundtrip(fake_device):
    total = 5 * 1024 * 1024
    assert bulkio.write_surface("/dev/fake", 0x55, total) == total
    assert bulkio.verify_surface("/dev/fake", 0x55, total) == 0

    with open(fake_device, "r+b") as fh:
        fh.seek(1234)
        fh.write(b"\x00")
    assert bulkio.verify_surface("/dev/fake", 0x55, total) == 1


def test_write_surface_multi_chunk_offsets_and_progress(fake_device):
    total = 2 * _CHUNK + 8 * 1024 * 1024
    progress = []
    written = bulkio.write_surface(
        "/dev/fake", 0xAA, total, on_progress=progress.append,
    )
    assert written == total
    assert progress == [_CHUNK, 2 * _CHUNK, total]
    assert os.path.getsize(fake_device) == total


def test_write_surface_cancels_between_chunks(fake_device):
    checks = {"n": 0}

    def should_cancel():
        checks["n"] += 1
        return checks["n"] > 2

    progress = []
    with pytest.raises(JobCancelledError):
        bulkio.write_surface(
            "/dev/fake", 0x55, 7 * _CHUNK,
            on_progress=progress.append, should_cancel=should_cancel,
        )
    assert progress == [_CHUNK, 2 * _CHUNK]


def test_verify_surface_cancels_between_chunks(fake_device):
    total = 3 * _CHUNK
    bulkio.write_surface("/dev/fake", 0x55, total)
    checks = {"n": 0}

    def should_cancel():
        checks["n"] += 1
        return checks["n"] > 1

    with pytest.raises(JobCancelledError):
        bulkio.verify_surface(
            "/dev/fake", 0x55, total, should_cancel=should_cancel,
        )


def test_write_surface_enospc_fails_loudly():
    def fake_pwrite(fd, buf, offset):
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch.object(bulkio.os, "open", return_value=3), \
         patch.object(bulkio.os, "close"), \
         patch.object(bulkio.os, "pwrite", side_effect=fake_pwrite), \
         patch.object(bulkio, "_logical_block_size", return_value=512):
        with pytest.raises(OSError) as exc:
            bulkio.write_surface("/dev/fake", 0x55, 1024)
    assert "device full after 0 of 1024" in str(exc.value)


def test_verify_surface_counts_mismatches():
    def fake_preadv(fd, buffers, offset):
        size = len(buffers[0])
        data = b"\x55" * (size - 10) + b"\x00" * 10
        buffers[0][:len(data)] = data
        return size

    with patch.object(bulkio.os, "open", return_value=3), \
         patch.object(bulkio.os, "close"), \
         patch.object(bulkio.os, "preadv", side_effect=fake_preadv), \
         patch.object(bulkio, "_logical_block_size", return_value=512):
        assert bulkio.verify_surface("/dev/fake", 0x55, 1024) == 10


def test_write_surface_trims_to_logical_block(fake_device):
    with patch.object(bulkio, "_logical_block_size", return_value=4096):
        written = bulkio.write_surface("/dev/fake", 0x55, 4096 + 100)
    assert written == 4096
    assert os.path.getsize(fake_device) == 4096


def test_logical_block_size_falls_back_to_512():
    assert bulkio._logical_block_size("/nonexistent/device") == 512


def test_logical_block_size_reads_sysfs():
    fake_stat = types.SimpleNamespace(st_rdev=os.makedev(8, 0))
    with patch.object(bulkio.os, "stat", return_value=fake_stat), \
         patch("builtins.open", return_value=io.StringIO("4096\n")):
        assert bulkio._logical_block_size("/dev/fake") == 4096


@pytest.fixture(scope="module")
def odirect_dir():
    """A directory on a filesystem that genuinely supports O_DIRECT."""
    for d in (tempfile.gettempdir(), os.path.dirname(os.path.abspath(__file__))):
        try:
            fd, probe = tempfile.mkstemp(dir=d)
            os.close(fd)
            try:
                ofd = os.open(probe, os.O_RDWR | os.O_DIRECT)
                os.close(ofd)
            finally:
                os.unlink(probe)
        except OSError:
            continue
        yield d
        return
    pytest.skip("no O_DIRECT-capable filesystem available")


def test_real_odirect_roundtrip(odirect_dir):
    total = 8 * 1024 * 1024
    path = os.path.join(odirect_dir, "bulkio-odirect-test.bin")
    try:
        with open(path, "wb") as fh:
            fh.truncate(total)
        assert bulkio.write_surface(path, 0x55, total) == total
        assert bulkio.verify_surface(path, 0x55, total) == 0
        with open(path, "r+b") as fh:
            fh.seek(total // 2 + 7)
            fh.write(b"\x00")
        assert bulkio.verify_surface(path, 0x55, total) == 1
    finally:
        os.unlink(path)
