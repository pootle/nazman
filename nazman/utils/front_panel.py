"""Front LEDs of the UGREEN DXP4800 GT.

The web app writes what it knows to ``STATUS_PATH``; the fan service turns that
plus its own disk temperatures into lights.  Splitting it this way lets the
power light warn when the web app itself has stopped.
"""

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from .commands import run_command
from .exceptions import NAZManError
from .ugreen import UGREEN_TOOL

logger = logging.getLogger(__name__)

STATUS_PATH = "/run/nazman/panel.json"
STATUS_MAX_AGE = 90
STARTUP_GRACE = 180
POLL_SECONDS = 3
VERIFY_SECONDS = 60
HOT_DISK = 50
BAYS = (1, 2, 3, 4)


@dataclass(frozen=True)
class Look:
    mode: str = "off"  # off, on, breath (slow pulse) or blink
    color: str = "0 0 0"
    brightness: int = 0


OFF = Look()
HEALTHY = Look("on", "255 255 255", 40)
WORKING = Look("breath", "0 0 255", 180)
WAITING = Look("breath", "255 100 0", 180)
WARNING = Look("on", "255 100 0", 180)
FAILED = Look("on", "255 0 0", 180)
FIND = Look("blink", "255 255 255", 255)


def decide(status: Optional[Dict[str, Any]], fan: Optional[Dict[str, Any]],
           now: float, starting: bool = False) -> Dict[str, Look]:
    """The look of every LED; ``status`` is None when the web app has none."""
    live = status is not None and now - status.get("updated", 0) <= STATUS_MAX_AGE
    status = status if live and status else {}
    fan = fan or {}

    levels = {int(bay): level for bay, level in (status.get("bays") or {}).items()}
    for bay, disk in (fan.get("disks") or {}).items():
        temp = disk.get("temp")
        if (temp is not None and temp >= HOT_DISK) or (temp is None and not disk.get("asleep")):
            levels.setdefault(int(bay), "warning")

    if status.get("failed") or "failed" in levels.values():
        power = FAILED
    elif (levels or status.get("warning") or fan.get("faults") or not (live or starting)):
        power = WARNING
    elif status.get("waiting"):
        power = WAITING
    elif status.get("working"):
        power = WORKING
    else:
        power = HEALTHY

    looks = {"power": power, "netdev": OFF}
    find = {int(bay): until for bay, until in (status.get("find") or {}).items()}
    for bay in BAYS:
        if find.get(bay, 0) > now:
            look = FIND
        else:
            look = {"failed": FAILED, "warning": WARNING}.get(levels.get(bay, ""), OFF)
        looks[f"disk{bay}"] = look
    return looks


async def _led_tool(*args: str) -> str:
    stdout, stderr, rc = await run_command(
        [UGREEN_TOOL, "led-i2c", *args], timeout=15, check=False, op="system", category="led",
    )
    if rc != 0:
        raise NAZManError(f"LED tool failed: {(stderr or stdout).strip()[:200] or f'exit {rc}'}")
    return stdout


async def show(led: str, look: Look) -> None:
    if look.mode == "off":
        await _led_tool("set", led, "off")
        return
    # Colour alone can leave an LED "on" at zero brightness, so always send all three.
    mode = ["breath", "1500", "1500"] if look.mode == "breath" else ["on"]
    await _led_tool("apply", led, *look.color.split(), str(look.brightness), *mode)
    if look.mode == "blink":
        await _led_tool("set", led, "blink", "250", "250")


def matches(line: str, look: Look) -> bool:
    """Whether one ``get --plain`` line shows ``look``."""
    fields = line.split()
    if len(fields) < 6 or fields[1] != look.mode:
        return False
    if look.mode == "off":
        return True
    if " ".join(fields[3:6]) != look.color:
        return False
    return look.mode == "breath" or int(fields[2]) == look.brightness


class FrontPanel:
    def __init__(self) -> None:
        self._shown: Dict[str, Look] = {}
        self._verified_at = time.monotonic()

    async def update(self, looks: Dict[str, Look]) -> None:
        now = time.monotonic()
        if self._shown and now - self._verified_at >= VERIFY_SECONDS:
            self._verified_at = now
            lines = (await _led_tool("--plain", "get", ",".join(self._shown))).splitlines()
            by_led = {line.split()[0]: line for line in lines if line.split()}
            for led in list(self._shown):
                if not matches(by_led.get(led, ""), self._shown[led]):
                    del self._shown[led]
        for led, look in looks.items():
            if self._shown.get(led) != look:
                await show(led, look)
                self._shown[led] = look


def read_status(path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(Path(path or STATUS_PATH).read_text())
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def write_status(status: Dict[str, Any], path: Optional[str] = None) -> None:
    target = path or STATUS_PATH
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = f"{target}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(status, fh)
    os.replace(tmp, target)


async def run_panel(fan_state) -> None:
    """Drive the LEDs until cancelled; ``fan_state()`` is the latest fan state.

    LED trouble is only logged: it must never disturb the fan loop.
    """
    panel = FrontPanel()
    started = time.monotonic()
    failing = False
    while True:
        try:
            starting = time.monotonic() - started < STARTUP_GRACE
            await panel.update(decide(read_status(), fan_state(), time.time(), starting))
            failing = False
        except Exception as e:
            if not failing:
                logger.warning("front LEDs: %s", e)
            failing = True
        await asyncio.sleep(POLL_SECONDS)
