"""services/watchdog/run.py — RAM guard that protects MT5.

Every N seconds it reads system free RAM. If free RAM drops below the floor, it
PAUSES the automation services and alerts via Telegram; when free RAM recovers
above floor+hysteresis, it resumes them. MT5 is NEVER touched.

Cross-platform: ctypes on Windows, vm_stat on macOS, /proc on Linux — so it can be
developed/tested on the Mac and run on the VPS.

Config (config.json -> watchdog): free_ram_floor_mb, sample_secs.
"""
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from shared import log, config, notify

_log = log.get_logger("watchdog")

FLOOR_MB = int(config.get("watchdog", "free_ram_floor_mb", default=2048))
SAMPLE = int(config.get("watchdog", "sample_secs", default=30))
HYSTERESIS_MB = 512  # must recover FLOOR+this before resuming (avoid flapping)

MANAGED = ["agents-bank-receipts", "agents-pipeline-api", "agents-wa-capture"]
# NOTE: MT5 (terminal64) is deliberately NOT in this list and is never controlled.


def free_ram_mb():
    if sys.platform.startswith("win"):
        import ctypes

        class MS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        ms = MS()
        ms.dwLength = ctypes.sizeof(MS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
        return ms.ullAvailPhys // (1024 * 1024)
    if sys.platform == "darwin":
        out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
        page = 4096
        free = spec = 0
        for ln in out.split("\n"):
            if "page size of" in ln:
                page = int("".join(c for c in ln.split("page size of")[1] if c.isdigit()))
            if ln.startswith("Pages free"):
                free = int(ln.split(":")[1].strip().rstrip("."))
            if ln.startswith("Pages speculative"):
                spec = int(ln.split(":")[1].strip().rstrip("."))
        return (free + spec) * page // (1024 * 1024)
    with open("/proc/meminfo") as f:
        for ln in f:
            if ln.startswith("MemAvailable"):
                return int(ln.split()[1]) // 1024
    return 999999


def control(action, svc):
    if sys.platform.startswith("win"):
        subprocess.run(["nssm", action, svc], capture_output=True)
    else:
        _log.info("[dev] would %s %s (nssm only on Windows)", action, svc)


def main(loop=True):
    _log.info("watchdog started: floor=%d MB, sample=%ds, managed=%s", FLOOR_MB, SAMPLE, MANAGED)
    paused = False
    while True:
        free = free_ram_mb()
        if not paused and free < FLOOR_MB:
            _log.warning("free RAM %d MB < floor %d MB — PAUSING automation to protect MT5", free, FLOOR_MB)
            for s in MANAGED:
                control("stop", s)
            notify.send(f"⚠ Watchdog: free RAM {free} MB below {FLOOR_MB} MB. Paused automation to protect MT5.")
            paused = True
        elif paused and free > FLOOR_MB + HYSTERESIS_MB:
            _log.info("free RAM %d MB recovered — RESUMING automation", free)
            for s in MANAGED:
                control("start", s)
            notify.send(f"✅ Watchdog: free RAM {free} MB recovered. Automation resumed.")
            paused = False
        else:
            _log.info("free RAM %d MB (floor %d, %s)", free, FLOOR_MB, "PAUSED" if paused else "ok")
        if not loop:
            return free
        time.sleep(SAMPLE)


if __name__ == "__main__":
    main(loop="--once" not in sys.argv)
