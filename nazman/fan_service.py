"""Case fan control for the UGREEN DXP4800 GT: ``python -m nazman.fan_service``.

Runs as its own systemd unit (nazman-fan) so restarting or updating the web
app never interrupts cooling.  The case fan follows the hottest disk in the
SATA bays; the CPU fan stays on the controller's automatic curve.  Anything
that cannot be read means full speed, and the unit's ExecStopPost sets full
speed however this process ends.

It also drives the front LEDs (``utils/front_panel.py``), in a separate task
that cannot hold up the fan.

The latest state is written to ``ugreen.FAN_STATE_PATH`` for the web app to alert on.
"""

import asyncio
import json
import logging
import os
import signal
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .config import Settings, get_settings
from .utils import front_panel, ugreen
from .utils.command_log import command_log
from .utils.commands import run_command

logger = logging.getLogger(__name__)

POLL_SECONDS = 30

CURVE: Tuple[Tuple[int, int], ...] = ((35, 30), (40, 45), (45, 70), (50, 100))
MIN_PCT = CURVE[0][1]
FULL_PCT = 100
# Slowing down in small steps stops the fan hunting around a temperature.
STEP_DOWN = 5

NVME_HOT = 70
NVME_COOL = 65

STANDBY_EXIT = 3
# A disk with no I/O is re-read rarely: on some drives a SMART read restarts
# the standby timer that disk_watch_manager sets.
IDLE_REREAD_MARGIN = 5 * 60


def curve_pct(temp: float) -> int:
    if temp <= CURVE[0][0]:
        return CURVE[0][1]
    for (t0, p0), (t1, p1) in zip(CURVE, CURVE[1:]):
        if temp <= t1:
            return round(p0 + (p1 - p0) * (temp - t0) / (t1 - t0))
    return FULL_PCT


def next_pct(current: Optional[int], target: int) -> int:
    """Speed up at once; slow down by at most ``STEP_DOWN`` per poll."""
    if current is None or target >= current:
        return target
    if current - target < STEP_DOWN and target != MIN_PCT:
        return current
    return max(target, current - STEP_DOWN)


@dataclass
class DiskReading:
    temp: Optional[int] = None
    asleep: bool = False
    error: Optional[str] = None


async def read_bay_disk(name: str) -> DiskReading:
    """Read one disk's temperature without waking it."""
    try:
        stdout, _, rc = await run_command(
            ["smartctl", "-n", f"standby,{STANDBY_EXIT}", "-A", "-j", f"/dev/{name}"],
            timeout=20, check=False, op="read", category="smartctl",
        )
    except Exception as e:
        return DiskReading(error=str(e)[:200])
    if rc == STANDBY_EXIT:
        return DiskReading(asleep=True)
    try:
        temp = json.loads(stdout)["temperature"]["current"]
    except (ValueError, KeyError, TypeError):
        return DiskReading(error=f"no temperature (smartctl exit {rc})")
    if not isinstance(temp, int) or not 0 < temp < 120:
        return DiskReading(error=f"implausible temperature {temp!r}")
    return DiskReading(temp=temp)


def io_counters(name: str) -> Optional[str]:
    try:
        return Path(ugreen.SYS_BLOCK_DIR, name, "stat").read_text()
    except OSError:
        return None


def spindown_minutes() -> int:
    """The configured standby timer; a broken config must not stop cooling."""
    try:
        return get_settings().disk_spindown_minutes
    except Exception:
        return Settings.model_fields["disk_spindown_minutes"].default


class FanController:
    def __init__(self) -> None:
        self._pct: Optional[int] = None
        self._nvme_hot = False
        self._cache: Dict[str, Tuple[Optional[str], float, DiskReading]] = {}
        self._known_bays: Dict[int, str] = {}

    async def take_over(self) -> None:
        """Case fan to full, CPU fan to automatic.

        The BIOS may have set both to a fixed full speed; ``restore`` is the
        only way back to automatic and needs the snapshot ``set`` leaves.
        """
        await ugreen.set_case_fan(FULL_PCT)
        await ugreen.fans_to_automatic()
        await ugreen.set_case_fan(FULL_PCT)
        self._pct = FULL_PCT

    async def _read_disk(self, name: str) -> DiskReading:
        io = io_counters(name)
        cached = self._cache.get(name)
        spindown = spindown_minutes()
        if cached and spindown > 0 and io is not None:
            last_io, read_at, reading = cached
            if (io == last_io and reading.error is None
                    and time.monotonic() - read_at < spindown * 60 + IDLE_REREAD_MARGIN):
                return reading
        reading = await read_bay_disk(name)
        self._cache[name] = (io, time.monotonic(), reading)
        return reading

    async def step(self) -> dict:
        """One poll: read everything, set the case fan, return the state."""
        faults: List[str] = []
        bays = ugreen.bay_disks()
        for bay, name in self._known_bays.items():
            if bay not in bays:
                logger.warning("bay %d: disk %s is gone", bay, name)
        self._known_bays = bays

        names = list(bays.values())
        readings = dict(zip(names, await asyncio.gather(*(self._read_disk(n) for n in names))))
        for bay, name in bays.items():
            if readings[name].error:
                faults.append(f"cannot read the temperature of the disk in bay {bay} ({name})")

        fans: dict = {}
        nvme: List[int] = []
        try:
            status = await ugreen.read_fan_status()
            fans, nvme = status["fans"], status["nvme"]
        except Exception as e:
            faults.append(str(e))

        temps = [r.temp for r in readings.values() if r.temp is not None]
        hottest = max(temps) if temps else None
        target = curve_pct(hottest) if hottest is not None else MIN_PCT
        if nvme:
            self._nvme_hot = max(nvme) >= (NVME_COOL if self._nvme_hot else NVME_HOT)
        if faults or self._nvme_hot:
            target = FULL_PCT
        pct = next_pct(self._pct, target)

        case, cpu = fans.get("case") or {}, fans.get("cpu") or {}
        if case and case.get("rpm") == 0 and not case.get("auto") and (case.get("pct") or 0) >= MIN_PCT:
            faults.append("the case fan is not turning")
            pct = FULL_PCT
        try:
            if cpu and not cpu.get("auto"):
                logger.warning("CPU fan is not on automatic; handing it back")
                await self.take_over()
            await ugreen.set_case_fan(pct)
            self._pct = pct
        except Exception as e:
            faults.append(str(e))

        return {
            "updated": time.time(),
            "case_pct": self._pct,
            "case_rpm": case.get("rpm"),
            "cpu_rpm": cpu.get("rpm"),
            "hottest": hottest,
            "nvme_hot": self._nvme_hot,
            "disks": {
                str(bay): {
                    "name": name,
                    "temp": readings[name].temp,
                    "asleep": readings[name].asleep,
                }
                for bay, name in bays.items()
            },
            "faults": faults,
        }


def write_state(state: dict, path: str = ugreen.FAN_STATE_PATH) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def sd_notify(message: str) -> None:
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(message.encode(), address)


async def run() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    controller = FanController()
    await controller.take_over()
    sd_notify("READY=1")
    fault_since: Optional[float] = None
    last_logged: Tuple = ()
    state: Optional[dict] = None
    panel = asyncio.create_task(front_panel.run_panel(lambda: state))
    while not stop.is_set():
        state = await controller.step()
        fault_since = (fault_since or time.time()) if state["faults"] else None
        state["fault_since"] = fault_since
        write_state(state)
        sd_notify("WATCHDOG=1")
        summary = (state["case_pct"], tuple(state["faults"]))
        if summary != last_logged:
            logger.info("case fan %s%%, hottest disk %s°C%s", state["case_pct"], state["hottest"],
                        f", faults: {'; '.join(state['faults'])}" if state["faults"] else "")
            last_logged = summary
        try:
            await asyncio.wait_for(stop.wait(), POLL_SECONDS)
        except asyncio.TimeoutError:
            pass
    panel.cancel()
    await asyncio.gather(panel, return_exceptions=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not ugreen.is_supported_model():
        raise SystemExit(f"fan control supports only the UGREEN {ugreen.SUPPORTED_MODEL}")
    command_log.disable()
    asyncio.run(run())


if __name__ == "__main__":
    main()
