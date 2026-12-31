"""wa-print :: S1 print helper -- runs ONLY on the S1 PC (the one with the Canon printer).

It asks the VPS for the next print job, shows a popup that stays above every window
("Please load A4 paper ... press CONFIRM"), and only after CONFIRM prints the job on the
Canon printer. It then reports Completed / Failed / Cancelled back to the VPS.

Needs (on S1):  pip install pywin32 pillow pymupdf
Config file s1_print_config.json next to this file:
  {"url": "http://103.109.181.60:4388", "token": "<secret>", "printer": ""}
  printer "" = the Windows default printer, or put the exact printer name.

Only S1 runs this file, so only S1 ever shows the popup.
"""
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "s1_print_helper.log")
POLL_SECS = 2.0
DRAIN_TIMEOUT = 120
RENDER_DPI = 300
PAPER_CODES = {"A4": 9, "A5": 11}   # Windows DMPAPER_A4, DMPAPER_A5

PROBLEMS = [
    (0x80, "Printer is OFFLINE (switched off or cable unplugged)"),
    (0x1000, "Printer is not available (switched off or cable unplugged)"),
    (0x10, "Printer is out of paper"),
    (0x8, "Paper jam in the printer"),
    (0x40, "Paper problem in the printer"),
    (0x400000, "Printer cover is open"),
    (0x100000, "Printer needs attention"),
    (0x2, "Printer error"),
]
JOB_PRINTING = 0x10
JOB_BAD = 0x2 | 0x20 | 0x40 | 0x400 | 0x1000


def load_cfg():
    with open(os.path.join(HERE, "s1_print_config.json"), encoding="utf-8") as f:
        c = json.load(f)
    c["url"] = c["url"].rstrip("/")
    return c


CFG = None


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- talking to the VPS
def call(method, path, body=None, timeout=20, raw=False):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(CFG["url"] + path, data=data, method=method,
                                 headers={"X-Token": CFG["token"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        payload = r.read()
        if raw:
            return r.status, payload
        return r.status, (json.loads(payload.decode("utf-8")) if payload else None)


def call_retry(method, path, body=None, tries=3, timeout=30, raw=False):
    """Like call(), but tries again when the VPS is slow to answer."""
    last = None
    for i in range(tries):
        try:
            return call(method, path, body, timeout=timeout, raw=raw)
        except (urllib.error.URLError, OSError) as e:
            if isinstance(e, urllib.error.HTTPError):
                raise
            last = e
            log("VPS slow or unreachable (%s), try %d of %d" % (e, i + 1, tries))
            time.sleep(2)
    raise last


def fetch_next(problem=""):
    code, job = call("GET", "/next?worker=S1&problem=" + urllib.parse.quote(problem or ""))
    return job if code == 200 else None


def download_pdf(job_id):
    code, data = call_retry("GET", "/file/" + urllib.parse.quote(job_id), raw=True, timeout=60)
    return data


def report_status(job_id, status):
    return call_retry("POST", "/status/" + urllib.parse.quote(job_id), {"status": status})


def report_result(job_id, **body):
    return call_retry("POST", "/result/" + urllib.parse.quote(job_id), body, tries=5)


# ---------------------------------------------------------------- pages -> pictures
def render_pages(pdf_bytes, dpi=RENDER_DPI):
    import fitz
    from PIL import Image
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    out = []
    for page in doc:
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        out.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    return out


def fit_box(img_w, img_h, area_w, area_h):
    """Largest size of the picture that fits the printable area, and its top-left corner."""
    s = min(area_w / img_w, area_h / img_h)
    w, h = int(img_w * s), int(img_h * s)
    return (area_w - w) // 2, (area_h - h) // 2, w, h


def turn_for_paper(img_w, img_h, area_w, area_h):
    """True when the picture should be turned 90 degrees to fill the paper better."""
    return (img_w > img_h) != (area_w > area_h)


# ---------------------------------------------------------------- printer (Windows only)
def printer_name():
    import win32print
    return CFG.get("printer") or win32print.GetDefaultPrinter()


def printer_problem():
    import win32print
    try:
        h = win32print.OpenPrinter(printer_name())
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
    import win32print
    h = win32print.OpenPrinter(printer_name())
    try:
        return win32print.EnumJobs(h, 0, -1, 1)
    finally:
        win32print.ClosePrinter(h)


def delete_jobs(ids):
    import win32print
    h = win32print.OpenPrinter(printer_name())
    try:
        for jid in ids:
            try:
                win32print.SetJob(h, jid, 0, None, win32print.JOB_CONTROL_DELETE)
            except Exception as e:
                log("could not delete queue job %s: %r" % (jid, e))
    finally:
        win32print.ClosePrinter(h)


def wait_for_drain(new_ids):
    """Wait until Windows has handed the job to the printer. Returns '' or a problem text."""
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
    if any(j["Status"] & JOB_PRINTING for j in pending) and not prob and not any(j["Status"] & JOB_BAD for j in pending):
        return ""
    delete_jobs([j["JobId"] for j in pending])
    return prob or "The printer did not take the job. It may be off or disconnected."


def open_dc(paper):
    import win32con
    import win32gui
    import win32print
    import win32ui
    name = printer_name()
    h = win32print.OpenPrinter(name)
    try:
        dm = win32print.GetPrinter(h, 2)["pDevMode"]
    finally:
        win32print.ClosePrinter(h)
    dm.PaperSize = PAPER_CODES.get(paper, 9)
    dm.Orientation = win32con.DMORIENT_PORTRAIT
    dm.Fields |= win32con.DM_PAPERSIZE | win32con.DM_ORIENTATION
    return win32ui.CreateDCFromHandle(win32gui.CreateDC("WINSPOOL", name, dm))


def print_images(images, paper, title):
    """Print each picture on one sheet of `paper`. Returns '' when handed to the printer, else a problem text."""
    import win32con
    from PIL import ImageWin
    before = {j["JobId"] for j in queue_jobs()}
    dc = open_dc(paper)
    try:
        aw, ah = dc.GetDeviceCaps(win32con.HORZRES), dc.GetDeviceCaps(win32con.VERTRES)
        dc.StartDoc(title)
        for img in images:
            if turn_for_paper(img.width, img.height, aw, ah):
                img = img.rotate(90, expand=True)
            x, y, w, h = fit_box(img.width, img.height, aw, ah)
            dc.StartPage()
            dc.SetMapMode(win32con.MM_TEXT)
            ImageWin.Dib(img).draw(dc.GetHandleOutput(), (x, y, x + w, y + h))
            dc.EndPage()
        dc.EndDoc()
    finally:
        dc.DeleteDC()
    return wait_for_drain({j["JobId"] for j in queue_jobs()} - before)


# ---------------------------------------------------------------- the popup
def popup(title_lines, big_line, info_lines, buttons, banner="", color="#14532d"):
    """Window that stays above everything. Returns the label of the button pressed."""
    import tkinter as tk
    result = {"v": None}
    root = tk.Tk()
    root.title("Print Station")
    root.configure(bg="white")
    root.protocol("WM_DELETE_WINDOW", lambda: None)   # cannot be closed by accident
    w, h = 760, 560
    root.geometry("%dx%d+%d+%d" % (w, h, (root.winfo_screenwidth() - w) // 2, (root.winfo_screenheight() - h) // 3))

    timer = {"id": None}

    def front():
        try:
            root.attributes("-topmost", True)
            root.lift()
            root.focus_force()
        except Exception:
            pass
        timer["id"] = root.after(500, front)

    def close(label):
        result["v"] = label
        if timer["id"] is not None:
            try:
                root.after_cancel(timer["id"])   # stop the keep-on-top timer before the window goes
            except Exception:
                pass
        root.destroy()

    tk.Label(root, text=title_lines, font=("Segoe UI", 26, "bold"), bg="white", fg="#111").pack(pady=(24, 4))
    if banner:
        tk.Label(root, text=banner, font=("Segoe UI", 13, "bold"), bg="#fde68a", fg="#7c2d12").pack(fill="x", pady=4)
    tk.Label(root, text=big_line, font=("Segoe UI", 54, "bold"), bg="white", fg=color).pack(pady=(10, 6))
    for line in info_lines:
        tk.Label(root, text=line, font=("Segoe UI", 17), bg="white", fg="#222", wraplength=700).pack(pady=2)
    row = tk.Frame(root, bg="white")
    row.pack(side="bottom", pady=26)
    for label, bg in buttons:
        def make(lbl):
            return lambda: close(lbl)
        tk.Button(row, text=label, font=("Segoe UI", 20, "bold"), bg=bg, fg="white", activebackground=bg,
                  width=11, height=1, command=make(label)).pack(side="left", padx=18)
    try:
        import winsound
        winsound.MessageBeep()
    except Exception:
        pass
    front()
    root.mainloop()
    return result["v"]


def confirm_popup(job, printer):
    paper = job["paper"]
    info = ["Please load:   %s paper" % paper, "Printer:   %s" % printer,
            "%s  -  %s page(s)    [%s]" % (job.get("what", ""), job.get("pages", "?"), job["job_id"]),
            "Press CONFIRM to start printing."]
    banner = "TEST MODE: nothing will really print" if job.get("dry_run") else ""
    return popup("Print Job Ready", paper, info, [("CONFIRM", "#15803d"), ("CANCEL", "#6b7280")], banner)


def problem_popup(job, printer, problem):
    info = [problem, "Printer:   %s" % printer, "Fix the problem, then press RETRY."]
    return popup("Printer Problem", "!", info, [("RETRY", "#b45309"), ("CANCEL", "#6b7280")], color="#b91c1c")


# ---------------------------------------------------------------- one job
def run_job(job):
    """Show the popup, print after CONFIRM, report back. Never raises."""
    jid = job["job_id"]
    try:
        printer = printer_name()
    except Exception as e:
        printer = "(unknown: %s)" % e
    if confirm_popup(job, printer) != "CONFIRM":
        log("%s cancelled on S1" % jid)
        report_result(jid, ok=False, cancelled=True)
        return
    try:
        try:
            report_status(jid, "printing")      # information only: a slow reply must not stop the print
        except Exception as e:
            log("%s could not report 'printing' (%s); printing anyway" % (jid, e))
        if job.get("dry_run"):
            log("%s dry run: not printed" % jid)
            report_result(jid, ok=True, dry_run=True)
            return
        images = render_pages(download_pdf(jid))
        while True:
            problem = printer_problem()
            if not problem:
                problem = print_images(images, job["paper"], "WhatsApp print %s" % jid)
            if not problem:
                break
            log("%s problem: %s" % (jid, problem))
            if problem_popup(job, printer, problem) != "RETRY":
                report_result(jid, ok=False, error=problem)
                return
        log("%s printed" % jid)
        report_result(jid, ok=True)
    except Exception as e:
        log("%s FAILED: %r" % (jid, e))
        try:
            report_result(jid, ok=False, error="S1 error: %s" % e)
        except Exception:
            pass


def main():
    global CFG
    CFG = load_cfg()
    log("S1 print helper started, server %s" % CFG["url"])
    last_err = ""
    while True:
        try:
            try:
                prob = printer_problem()
            except Exception:
                prob = ""
            job = fetch_next(prob)
            last_err = ""
            if job:
                log("job %s (%s)" % (job["job_id"], job.get("paper")))
                run_job(job)
                continue
        except (urllib.error.URLError, OSError, ValueError) as e:
            if str(e) != last_err:
                log("cannot reach server: %s" % e)
                last_err = str(e)
        time.sleep(POLL_SECS)


if __name__ == "__main__":
    main()
