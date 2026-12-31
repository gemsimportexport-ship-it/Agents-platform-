"""
S2 helper v3: polls the VPS for QR label jobs and prints them on the local label printer.
Uses the approved label design in s2_print.py (same folder).

Changes from v2 (so "Cannot reach S2" stops happening):
  - Long polling: one request about every 20 seconds, instead of one every 1.5 seconds.
    Far fewer connections go through the shop modem, and new jobs still start at once.
  - The helper never stops: every error is caught and logged.
  - Windows printer calls run in a worker thread with a time limit, so a stuck Windows
    print service cannot freeze the helper.
  - The result of a print is sent again if the network drops for a moment.
  - heartbeat.txt is written every loop. s2_watchdog.py restarts the helper if it stops.
  - The log shows how long every network outage lasted.

Config file  helper_config.json  (same folder):
  {"url": "http://103.109.181.60:4377", "token": "<the shared token>", "worker": "S2"}
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import win32con
import win32print
from PIL import Image, ImageWin

import s2_print

CFG = json.load(open(os.path.join(HERE, "helper_config.json"), encoding="utf-8"))
URL = CFG["url"].rstrip("/")
TOKEN = CFG["token"]
WORKER = CFG.get("worker", "S2")
WAIT_SECS = 20              # the server holds each request this long when there is no job
HTTP_TIMEOUT = 40           # must be longer than WAIT_SECS
FAST_POLL_SECS = 1.5        # used when the server answers at once (older servers)
DRAIN_TIMEOUT = 75          # seconds to wait for the job to leave the Windows queue
PRINT_TIMEOUT = 300         # give up on one print job after this many seconds
CHECK_TIMEOUT = 8           # give up on a printer-state check after this many seconds
LOG = os.path.join(HERE, "helper.log")
BEAT = os.path.join(HERE, "heartbeat.txt")

# Windows printer status bits -> message
PROBLEMS = [
    (0x80, "Printer is OFFLINE (switched off or cable unplugged)"),
    (0x1000, "Printer is not available (switched off or cable unplugged)"),
    (0x10, "Printer is out of labels"),
    (0x8, "Label jam in the printer"),
    (0x40, "Label problem in the printer"),
    (0x400000, "Printer cover is open"),
    (0x100000, "Printer needs attention (user intervention)"),
    (0x2, "Printer error"),
]
JOB_PRINTING = 0x10
JOB_BAD = 0x2 | 0x20 | 0x40 | 0x400 | 0x1000   # error, offline, paperout, blocked, user intervention


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def call(method, path, body=None, timeout=15):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(URL + path, data=data, method=method,
                                 headers={"X-Token": TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return r.status, (json.loads(raw.decode("utf-8")) if raw else None)


# ------------------------------------------------------------ printer state
def printer_problem():
    """'' if the printer looks fine, otherwise a short problem text."""
    try:
        h = win32print.OpenPrinter(s2_print.PRINTER)
        try:
            info = win32print.GetPrinter(h, 2)
        finally:
            win32print.ClosePrinter(h)
    except Exception as e:
        return "Printer not found in Windows (%s)" % e
    if info.get("Attributes", 0) & 0x400:
        return "Printer is OFFLINE (marked offline in Windows)"
    status = info.get("Status", 0)
    for bit, msg in PROBLEMS:
        if status & bit:
            return msg
    return ""


def queue_jobs():
    h = win32print.OpenPrinter(s2_print.PRINTER)
    try:
        return win32print.EnumJobs(h, 0, -1, 1)
    finally:
        win32print.ClosePrinter(h)


def delete_jobs(job_ids):
    h = win32print.OpenPrinter(s2_print.PRINTER)
    try:
        for jid in job_ids:
            try:
                win32print.SetJob(h, jid, 0, None, win32print.JOB_CONTROL_DELETE)
            except Exception as e:
                log("could not delete queue job %s: %r" % (jid, e))
    finally:
        win32print.ClosePrinter(h)


def wait_for_drain(new_ids):
    """Return '' if our job left the queue (printer took it), else a problem text."""
    end = time.time() + DRAIN_TIMEOUT
    while time.time() < end:
        cur = {j["JobId"]: j for j in queue_jobs()}
        pending = [cur[i] for i in new_ids if i in cur]
        if not pending:
            return ""
        if any(j["Status"] & JOB_BAD for j in pending):
            break
        time.sleep(1)
    cur = {j["JobId"]: j for j in queue_jobs()}
    pending = [cur[i] for i in new_ids if i in cur]
    if not pending:
        return ""
    prob = printer_problem()
    printing = any(j["Status"] & JOB_PRINTING for j in pending)
    bad = any(j["Status"] & JOB_BAD for j in pending)
    if printing and not prob and not bad:
        return ""                    # a long job that is still printing normally
    delete_jobs([j["JobId"] for j in pending])
    return prob or "The printer did not take the job. It may be off or disconnected."


# ------------------------------------------------------------------ printing
def print_job(job):
    lines = job["lines"]
    label = s2_print.make_label(job["sku"], lines[0], lines[1] if len(lines) > 1 else "")
    before = {j["JobId"] for j in queue_jobs()}
    h, hdc = s2_print.open_dc()
    try:
        w = hdc.GetDeviceCaps(win32con.HORZRES)
        hh = hdc.GetDeviceCaps(win32con.VERTRES)
        rows, left = [], int(job["qty"])
        while left > 0:
            row = Image.new("1", (w, hh), 1)
            for c in range(min(left, 4)):
                row.paste(label, (c * s2_print.CELL_W, 0))
            rows.append(row)
            left -= 4
        hdc.StartDoc("QR job " + job["id"])
        for r in rows:
            hdc.StartPage()
            hdc.SetMapMode(win32con.MM_TEXT)
            ImageWin.Dib(r.convert("RGB")).draw(hdc.GetHandleOutput(), (0, 0, w, hh))
            hdc.EndPage()
        hdc.EndDoc()
    finally:
        hdc.DeleteDC()
        win32print.ClosePrinter(h)
    new_ids = {j["JobId"] for j in queue_jobs()} - before
    return wait_for_drain(new_ids)


# ------------------------------------------------------------ safety helpers
def beat():
    try:
        with open(BEAT, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


_check = {"thread": None}


def printer_problem_safe():
    """printer_problem() with a time limit. A stuck Windows print service cannot freeze the helper."""
    t = _check["thread"]
    if t is not None and t.is_alive():
        return "The Windows print service is not answering"
    box = {}

    def run():
        box["v"] = printer_problem()

    t = threading.Thread(target=run, daemon=True)
    _check["thread"] = t
    t.start()
    t.join(CHECK_TIMEOUT)
    if t.is_alive():
        return "The Windows print service is not answering"
    return box.get("v", "")


def run_with_timeout(fn, timeout, arg):
    box = {}

    def run():
        try:
            box["v"] = fn(arg)
        except Exception as e:
            box["e"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError("Printing took too long. Check the printer and the Windows print queue.")
    if "e" in box:
        raise box["e"]
    return box["v"]


def post_result(job_id, body):
    """Send the result to the server. Try again if the network drops, so a finished job is never lost."""
    for attempt in range(6):
        try:
            call("POST", "/jobs/%s/result" % job_id, body)
            return True
        except Exception as e:
            log("could not send the result of job %s (try %d): %s" % (job_id, attempt + 1, e))
            time.sleep(4)
    return False


def handle_job(job, problem):
    log("job %s: sku %s qty %s %s" % (job["id"], job["sku"], job["qty"], job["lines"]))
    try:
        err = problem or run_with_timeout(print_job, PRINT_TIMEOUT, job)
    except Exception as e:
        err = "Printer error: %s" % e
    if err:
        log("job %s FAILED: %s" % (job["id"], err))
        post_result(job["id"], {"ok": False, "error": err})
    else:
        post_result(job["id"], {"ok": True})
        log("job %s printed" % job["id"])


def main():
    log("helper v3 started, server %s" % URL)
    down_since = None
    while True:
        beat()
        try:
            problem = printer_problem_safe()
            t0 = time.time()
            code, job = call("GET", "/jobs/next?worker=%s&wait=%d&problem=%s" % (
                urllib.parse.quote(WORKER), WAIT_SECS, urllib.parse.quote(problem)), timeout=HTTP_TIMEOUT)
            if down_since is not None:
                log("server reachable again after %d seconds" % int(time.time() - down_since))
                down_since = None
            if code == 200 and job:
                handle_job(job, problem)
                continue
            if time.time() - t0 < 1.0:          # the server answered at once: do not hammer it
                time.sleep(FAST_POLL_SECS)
        except Exception as e:                   # nothing may stop the helper
            if down_since is None:
                down_since = time.time()
                log("cannot reach server: %s" % e)
            time.sleep(3)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("helper stopped by an unexpected error: %r" % e)
        raise
