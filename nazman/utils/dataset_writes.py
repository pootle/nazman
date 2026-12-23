"""Spot datasets being written to, from ZFS's own per-dataset counters.

PCs only report to NAZMan when a backup ends, so a running one is recognised
by files arriving in its dataset.  Reading the counters costs no ZFS command
and works for NFS and SMB clients alike.
"""

import time
from pathlib import Path
from typing import Dict, Iterable, Optional, Set, Tuple

KSTAT_DIR = "/proc/spl/kstat/zfs"
# Quiet spells are normal while a client compares unchanged files.
HOLD_SECONDS = 180
# Growth between samples further apart than this says nothing about "now".
MAX_SAMPLE_GAP = 120


def read_write_counters(kstat_dir: str = KSTAT_DIR) -> Dict[str, Tuple[int, int]]:
    """``{dataset: (writes, unlinks)}`` for every mounted dataset."""
    out: Dict[str, Tuple[int, int]] = {}
    for path in Path(kstat_dir).glob("*/objset-*"):
        try:
            rows = [line.split(None, 2) for line in path.read_text().splitlines()[2:]]
            fields = {r[0]: r[2] for r in rows if len(r) == 3}
            out[fields["dataset_name"]] = (int(fields["writes"]), int(fields["nunlinks"]))
        except (OSError, KeyError, ValueError):
            continue
    return out


class DatasetWriteWatcher:
    """Remembers counters between calls; the first call only sets a baseline."""

    def __init__(self, kstat_dir: str = KSTAT_DIR) -> None:
        self._kstat_dir = kstat_dir
        self._counters: Dict[str, Tuple[int, int]] = {}
        self._sampled_at: Optional[float] = None
        self._last_write: Dict[str, float] = {}

    def active(self, datasets: Iterable[str]) -> Set[str]:
        now = time.monotonic()
        counters = read_write_counters(self._kstat_dir)
        if self._sampled_at is not None and now - self._sampled_at <= MAX_SAMPLE_GAP:
            for name, value in counters.items():
                before = self._counters.get(name)
                if before is not None and value != before:
                    self._last_write[name] = now
        self._counters, self._sampled_at = counters, now
        return {
            d for d in datasets
            if d in self._last_write and now - self._last_write[d] < HOLD_SECONDS
        }
