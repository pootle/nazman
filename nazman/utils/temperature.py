"""Disk temperature reads via smartctl.

Extracts the current temperature from a smartctl JSON report (ATA
``Temperature_Celsius`` attribute or the NVMe health log's ``temperature``
field) and reads it from a device path.  Temperature is best-effort monitoring
data: every failure mode (missing smartctl, unreadable disk, unsupported
controller) yields ``None`` rather than raising.
"""

import json
from typing import Optional

from .commands import run_command
from .validation import validate_device_path


def parse_smart_temperature(data: dict) -> Optional[int]:
    """Return the current temperature (°C) from a smartctl ``-a -j`` report."""
    if not isinstance(data, dict):
        return None
    for attr in data.get("ata_smart_attributes", {}).get("table", []):
        if attr.get("name") == "Temperature_Celsius":
            try:
                return int(attr.get("value"))
            except (TypeError, ValueError):
                return None
    nvme_data = data.get("nvme_smart_health_information_log")
    if isinstance(nvme_data, dict):
        try:
            return int(nvme_data.get("temperature"))
        except (TypeError, ValueError):
            return None
    return None


async def read_disk_temperature(device_path: str) -> Optional[int]:
    """Return the current temperature (°C) of ``device_path``, or None.

    smartctl exits non-zero while still printing a full report when the
    SMART self-assessment fails or a check warns, so the report is parsed
    regardless of the exit code (a struggling disk is exactly when its
    temperature matters).  Only a missing/unusable report yields None.
    """
    try:
        validate_device_path(device_path)
        stdout, _, _ = await run_command(
            ["smartctl", "-a", "-j", device_path],
            timeout=30,
            check=False,
            op="read",
            category="smartctl",
        )
        if not stdout:
            return None
        data = json.loads(stdout)
    except Exception:
        return None
    return parse_smart_temperature(data)