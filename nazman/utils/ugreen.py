"""UGREEN DXP4800 GT hardware access through the pinned ``ugreen-nas`` tool.

The tool talks to the IT5571 embedded controller from userspace, so there is
no kernel module to rebuild.  Only its one-shot commands are used: its own
daemon reads disk temperatures from Unraid files and would see no disks here.
"""

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .commands import run_command
from .exceptions import NAZManError

UGREEN_TOOL = "/usr/local/lib/nazman/ugreen-nas"
SYS_BLOCK_DIR = "/sys/block"
DMI_PRODUCT = "/sys/class/dmi/id/product_name"
SUPPORTED_MODEL = "DXP4800 GT"
FAN_STATE_PATH = "/run/nazman-fan/state.json"
FAN_UNIT_ENABLED = "/etc/systemd/system/multi-user.target.wants/nazman-fan.service"
FAN_STATE_MAX_AGE = 150
# A single failed read already runs the fan at full speed; only alert if it lasts.
FAN_FAULT_GRACE = 60

_BAY_RE = re.compile(r"/ata([1-4])/host\d+/")


def is_supported_model(dmi_path: str = DMI_PRODUCT) -> bool:
    try:
        return Path(dmi_path).read_text().strip() == SUPPORTED_MODEL
    except OSError:
        return False


def bay_disks(sys_block: str = SYS_BLOCK_DIR) -> Dict[int, str]:
    """``{bay: kernel_name}`` for disks in the four SATA bays, left to right.

    Bays are identified by physical connection, so a USB disk never counts
    even when it belongs to a pool, and a bay disk counts even when it does not.
    """
    bays: Dict[int, str] = {}
    try:
        entries = sorted(Path(sys_block).iterdir())
    except OSError:
        return bays
    for entry in entries:
        if not re.fullmatch(r"sd[a-z]+", entry.name):
            continue
        match = _BAY_RE.search(str(entry.resolve()))
        if match:
            bays[int(match.group(1))] = entry.name
    return bays


async def _fan_tool(*args: str, op: str) -> str:
    stdout, stderr, rc = await run_command(
        [UGREEN_TOOL, "fan", *args], timeout=20, check=False, op=op, category="fan",
    )
    if rc != 0:
        detail = (stderr or stdout).strip()[:200]
        raise NAZManError(f"fan tool '{' '.join(args)}' failed: {detail or f'exit {rc}'}")
    return stdout


async def read_fan_status() -> Dict[str, Any]:
    """Fan readings as ``{"fans": {role: {...}}, "nvme": [°C, ...]}``."""
    try:
        data = json.loads(await _fan_tool("status", op="read"))
    except ValueError as e:
        raise NAZManError("fan tool returned invalid status") from e
    if data.get("chip_error"):
        raise NAZManError(f"fan controller: {data['chip_error']}")
    fans = {f.get("role"): f for f in data.get("fans") or []}
    for role in ("cpu", "case"):
        if role not in fans:
            raise NAZManError(f"fan controller reported no {role} fan")
        if fans[role].get("error"):
            raise NAZManError(f"{role} fan: {fans[role]['error']}")
    sensors = data.get("sensors") or {}
    nvme = [n["temp"] for n in sensors.get("nvme") or [] if isinstance(n.get("temp"), int)]
    return {"fans": fans, "nvme": nvme}


async def set_case_fan(pct: int) -> None:
    await _fan_tool("set", "case", str(pct), op="system")


async def fans_to_automatic() -> None:
    """Hand both fans to the controller's own curve.

    The tool only does this once it has saved a snapshot, which ``set`` creates.
    """
    await _fan_tool("restore", op="system")


def fan_problem(state_path: Optional[str] = None, unit_path: Optional[str] = None) -> Optional[str]:
    """What is wrong with fan control, or None (also when it is not enabled)."""
    if not os.path.lexists(unit_path or FAN_UNIT_ENABLED):
        return None
    try:
        state = json.loads(Path(state_path or FAN_STATE_PATH).read_text())
        now = time.time()
        if now - state["updated"] > FAN_STATE_MAX_AGE:
            return "the fan service has stopped responding"
        if state["faults"] and now - (state.get("fault_since") or now) >= FAN_FAULT_GRACE:
            return "; ".join(state["faults"])
    except (OSError, ValueError, KeyError, TypeError):
        return "the fan service is not running"
    return None
