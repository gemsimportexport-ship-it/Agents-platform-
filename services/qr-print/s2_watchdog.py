"""
S2 watchdog: runs every 2 minutes (Windows Task Scheduler). If the S2 helper has stopped writing
heartbeat.txt, it stops the helper (if it is still there) and starts it again.
It only touches the process that runs s2_helper.py.
"""
import os
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BEAT = os.path.join(HERE, "heartbeat.txt")
LOG = os.path.join(HERE, "watchdog.log")
STALE_SECS = 240
NO_WINDOW = 0x08000000


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def run(args):
    return subprocess.run(args, creationflags=NO_WINDOW, capture_output=True, text=True, timeout=60)


try:
    age = time.time() - os.path.getmtime(BEAT)
except OSError:
    age = 10 ** 9
if age > STALE_SECS:
    log("heartbeat is %s seconds old: restarting the helper" % ("missing" if age >= 10 ** 9 else int(age)))
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
          "Where-Object { $_.CommandLine -like '*s2_helper.py*' } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")
    run(["powershell", "-NoProfile", "-Command", ps])
    time.sleep(2)
    r = run(["schtasks", "/Run", "/TN", "QR Print Helper"])
    log("start result: %s %s" % (r.returncode, (r.stdout or r.stderr).strip()[:120]))
