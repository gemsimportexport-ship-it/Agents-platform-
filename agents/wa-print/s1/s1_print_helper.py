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
import traceback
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
# One layout (draw_dialog) is drawn by two painters: TkPainter (the real window on S1) and
# PilPainter (a picture, used to check the design without a Windows screen).
W_LOGICAL, H_LOGICAL = 640, 640
GREEN, GREEN_HOVER = "#16A34A", "#15803D"
FONT_CANDIDATES = ("Segoe UI Variable Display", "Segoe UI Variable Text", "Segoe UI Variable", "Segoe UI", "Calibri", "Arial")


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def mix(c1, c2, t):
    a, b = hex_rgb(c1), hex_rgb(c2)
    return "#%02x%02x%02x" % tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


class TkPainter:
    def __init__(self, canvas, scale, family, semibold):
        self.c, self.s, self.family, self.semibold = canvas, scale, family, semibold
        self._fonts = {}

    def _font(self, size, weight):
        import tkinter.font as tkfont
        key = (size, weight)
        if key not in self._fonts:
            fam, w = self.family, "normal"
            if weight == "bold":
                w = "bold"
            elif weight == "semibold":
                fam, w = (self.semibold, "normal") if self.semibold else (self.family, "bold")
            self._fonts[key] = tkfont.Font(family=fam, size=-max(1, int(size * self.s)), weight=w)
        return self._fonts[key]

    def rrect(self, x1, y1, x2, y2, r, fill="", outline="", width=1, tag=None):
        s = self.s
        x1, y1, x2, y2, r = x1 * s, y1 * s, x2 * s, y2 * s, r * s
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return self.c.create_polygon(pts, smooth=True, fill=fill, outline=outline, width=width * s if outline else 0,
                                     tags=(tag, tag + "bg") if tag else ())

    def oval(self, x1, y1, x2, y2, fill="", outline="", width=1, tag=None):
        s = self.s
        return self.c.create_oval(x1 * s, y1 * s, x2 * s, y2 * s, fill=fill, outline=outline,
                                  width=width * s if outline else 0, tags=(tag,) if tag else ())

    def rect(self, x1, y1, x2, y2, fill):
        s = self.s
        return self.c.create_rectangle(x1 * s, y1 * s, x2 * s, y2 * s, fill=fill, outline="")

    def line(self, x1, y1, x2, y2, color, width=1):
        s = self.s
        return self.c.create_line(x1 * s, y1 * s, x2 * s, y2 * s, fill=color, width=max(1, width * s))

    def gradient(self, x1, y1, x2, y2, c1, c2):
        steps = int((y2 - y1) * self.s)
        for i in range(steps):
            self.c.create_line(x1 * self.s, y1 * self.s + i, x2 * self.s, y1 * self.s + i, fill=mix(c1, c2, i / max(1, steps - 1)))

    def text(self, x, y, text, size, color, weight="normal", anchor="w", tag=None):
        return self.c.create_text(x * self.s, y * self.s, text=text, fill=color, font=self._font(size, weight),
                                  anchor=anchor, tags=(tag,) if tag else ())


class PilPainter:
    """Draws the same layout into a picture (for design checks)."""
    def __init__(self, scale=1.5):
        from PIL import Image, ImageDraw
        self.s = scale
        self.im = Image.new("RGB", (int(W_LOGICAL * scale), int(H_LOGICAL * scale)), "#EEF1F6")
        self.d = ImageDraw.Draw(self.im)
        self._f = {}

    def _font(self, size, weight):
        from PIL import ImageFont
        key = (size, weight)
        if key not in self._f:
            idx = 1 if weight in ("bold", "semibold") else 0
            for path in ("/System/Library/Fonts/Helvetica.ttc", "C:/Windows/Fonts/segoeui.ttf"):
                try:
                    self._f[key] = ImageFont.truetype(path, int(size * self.s), index=idx)
                    break
                except Exception:
                    continue
            else:
                self._f[key] = ImageFont.load_default()
        return self._f[key]

    def rrect(self, x1, y1, x2, y2, r, fill="", outline="", width=1, tag=None):
        s = self.s
        self.d.rounded_rectangle([x1 * s, y1 * s, x2 * s, y2 * s], radius=r * s, fill=fill or None,
                                 outline=outline or None, width=max(1, int(width * s)) if outline else 0)

    def oval(self, x1, y1, x2, y2, fill="", outline="", width=1, tag=None):
        s = self.s
        self.d.ellipse([x1 * s, y1 * s, x2 * s, y2 * s], fill=fill or None, outline=outline or None, width=int(width * s) if outline else 0)

    def rect(self, x1, y1, x2, y2, fill):
        s = self.s
        self.d.rectangle([x1 * s, y1 * s, x2 * s, y2 * s], fill=fill)

    def line(self, x1, y1, x2, y2, color, width=1):
        s = self.s
        self.d.line([x1 * s, y1 * s, x2 * s, y2 * s], fill=color, width=max(1, int(width * s)))

    def gradient(self, x1, y1, x2, y2, c1, c2):
        n = int((y2 - y1) * self.s)
        for i in range(n):
            self.d.line([x1 * self.s, y1 * self.s + i, x2 * self.s, y1 * self.s + i], fill=mix(c1, c2, i / max(1, n - 1)))

    def text(self, x, y, text, size, color, weight="normal", anchor="w", tag=None):
        a = {"w": "lm", "center": "mm", "e": "rm"}[anchor]
        self.d.text((x * self.s, y * self.s), text, fill=color, font=self._font(size, weight), anchor=a)


def button_fill(spec, kind, hovered):
    if kind == "primary":
        return spec.get("primary_hover", GREEN_HOVER) if hovered else spec.get("primary", GREEN)
    return "#F1F5F9" if hovered else "#FFFFFF"


def draw_dialog(p, spec, hover=None):
    """Lay out the whole popup. Coordinates are logical (640 x 640); the painter scales them."""
    top, bottom = spec["accent"]
    p.rect(0, 0, W_LOGICAL, H_LOGICAL, "#EEF1F6")
    p.gradient(0, 0, W_LOGICAL, 140, top, bottom)
    # printer icon on a white disc
    p.oval(28, 34, 88, 94, fill="#FFFFFF")
    p.rrect(40, 58, 76, 78, 5, fill=top)                       # printer body
    p.rrect(47, 45, 69, 61, 2, fill="#FFFFFF", outline=top, width=2)   # paper going in
    p.rrect(47, 70, 69, 84, 2, fill="#FFFFFF", outline=top, width=2)   # paper coming out
    p.text(108, 52, spec["title"], 28, "#FFFFFF", "bold")
    p.text(108, 88, spec["subtitle"], 14, "#DBEAFE")
    if spec.get("pill"):
        txt, bg, fg = spec["pill"]
        p.rrect(404, 24, 616, 52, 14, fill=bg)
        p.text(510, 38, txt, 12, fg, "bold", "center")
    # white card
    p.rrect(22, 112, 618, 528, 20, fill="#FFFFFF", outline="#E2E8F0")
    p.text(48, 142, spec["card_label"], 12, "#64748B", "bold")
    for b in spec["blocks"]:
        p.rrect(b["x1"], 162, b["x2"], 282, 16, fill=b["fill"], outline=b["outline"], width=2)
        cx = (b["x1"] + b["x2"]) / 2
        lines = b["big"].split("\n")
        base = 214 if b.get("caption") else 222
        for k, ln in enumerate(lines):          # several lines (problem text) are centred as a block
            p.text(cx, base + (k - (len(lines) - 1) / 2.0) * 38, ln, b.get("size", 64), b["color"], "bold", "center")
        if b.get("caption"):
            p.text(cx, 260, b["caption"], 14, b["color"], "semibold", "center")
    p.line(48, 304, 592, 304, "#E2E8F0")
    y = 332
    for label, value in spec["rows"]:
        p.text(48, y, label, 13, "#64748B", "bold")
        p.text(160, y, value, 16, "#0F172A", "semibold")
        y += 36
    if spec.get("waiting") is not None:
        p.oval(48, 492, 58, 502, fill="#F59E0B")
        p.text(68, 497, spec["waiting"], 13, "#64748B", "normal", tag="waiting")
    # buttons
    for i, (label, value, kind) in enumerate(spec["buttons"]):
        x1, x2 = spec["button_x"][i]
        tag = "btn%d" % i
        h = hover == i
        if kind == "primary":
            p.rrect(x1, 548, x2, 612, 16, fill=button_fill(spec, kind, h), tag=tag)
            p.text((x1 + x2) / 2, 580, label, 20, "#FFFFFF", "bold", "center", tag=tag)
        else:
            p.rrect(x1, 548, x2, 612, 16, fill=button_fill(spec, kind, h), outline="#CBD5E1", width=2, tag=tag)
            p.text((x1 + x2) / 2, 580, label, 20, "#475569", "semibold", "center", tag=tag)


def plural(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def confirm_spec(job, printer):
    pages = int(job.get("pages") or 1)
    paper = job["paper"]
    test = bool(job.get("dry_run"))
    return {
        "title": "Print Job Ready", "subtitle": "%s   \u2022   %s" % (job["job_id"], job.get("what", "")),
        "accent": ("#1E3A8A", "#2563EB"),
        "pill": ("TEST MODE: nothing will print", "#FEF3C7", "#92400E") if test else None,
        "card_label": "PLEASE LOAD",
        "blocks": [
            {"x1": 48, "x2": 300, "fill": "#ECFDF5", "outline": "#34D399", "big": paper, "color": "#047857", "size": 72,
             "caption": "paper size"},
            {"x1": 320, "x2": 592, "fill": "#EFF6FF", "outline": "#93C5FD", "big": str(pages), "color": "#1D4ED8", "size": 72,
             "caption": "sheet%s needed" % ("" if pages == 1 else "s")},
        ],
        "rows": [("Printer", printer), ("Content", job.get("what", "")),
                 ("Pages", "%s, printed on one side" % plural(pages, "page")), ("Job ID", job["job_id"])],
        "waiting": "Waiting for your confirmation   0:00",
        "buttons": [("Confirm & Print", "CONFIRM", "primary"), ("Cancel", "CANCEL", "secondary")],
        "button_x": [(22, 400), (420, 618)],
    }


def problem_spec(job, printer, problem):
    import textwrap
    lines = textwrap.wrap(problem, 34)[:2] or ["Printer problem"]
    return {
        "title": "Printer Problem", "subtitle": "%s   \u2022   %s" % (job["job_id"], job.get("what", "")),
        "accent": ("#991B1B", "#DC2626"), "pill": None, "card_label": "WHAT HAPPENED",
        "blocks": [{"x1": 48, "x2": 592, "fill": "#FEF2F2", "outline": "#FCA5A5", "big": "\n".join(lines),
                    "color": "#B91C1C", "size": 28}],
        "rows": [("Printer", printer), ("Job ID", job["job_id"]), ("Then", "Fix the problem and press Retry")],
        "waiting": None,
        "buttons": [("Retry", "RETRY", "primary"), ("Cancel", "CANCEL", "secondary")],
        "button_x": [(22, 400), (420, 618)],
        "primary": "#D97706", "primary_hover": "#B45309",
    }


def render_preview(spec, path, hover=None):
    p = PilPainter()
    draw_dialog(p, spec, hover)
    p.im.save(path)


def dialog(spec, auto=None, probe=None):
    """Show the popup above everything. Returns the button value.
    auto=(ms, value) and probe=fn(root, canvas, hover, click) are only for tests."""
    import tkinter as tk
    import tkinter.font as tkfont
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)    # crisp text on high-DPI screens
    except Exception:
        pass
    root = tk.Tk()
    root.title("Print Station")
    root.resizable(False, False)
    scale = max(1.0, root.winfo_fpixels("1i") / 96.0)
    fam = set(tkfont.families(root))
    family = next((f for f in FONT_CANDIDATES if f in fam), "Arial")
    semibold = "Segoe UI Semibold" if "Segoe UI Semibold" in fam else None
    w, h = int(W_LOGICAL * scale), int(H_LOGICAL * scale)
    root.geometry("%dx%d+%d+%d" % (w, h, (root.winfo_screenwidth() - w) // 2, max(10, (root.winfo_screenheight() - h) // 3)))
    canvas = tk.Canvas(root, width=w, height=h, highlightthickness=0, bd=0, bg="#EEF1F6")
    canvas.pack()
    painter = TkPainter(canvas, scale, family, semibold)
    state = {"hover": None, "value": None, "t0": time.time(), "timer": None}

    def bind_buttons():
        for i, (_, value, _k) in enumerate(spec["buttons"]):
            tag = "btn%d" % i
            canvas.tag_bind(tag, "<Enter>", lambda e, i=i: hover(i))
            canvas.tag_bind(tag, "<Leave>", lambda e, i=i: hover(None))
            # Never destroy the window inside its own click handler: Tk is still using it and its memory
            # gets corrupted ("alloc: invalid block", the helper dies). Close a moment later instead.
            canvas.tag_bind(tag, "<Button-1>", lambda e, v=value: root.after(40, lambda: close(v)))

    def hover(i):
        """Recolour the button under the pointer. Nothing is deleted or redrawn, so the button
        stays under the pointer and the click reaches it."""
        if state["hover"] == i:
            return
        state["hover"] = i
        canvas.configure(cursor="hand2" if i is not None else "")
        for j, (_, _v, kind) in enumerate(spec["buttons"]):
            canvas.itemconfigure("btn%dbg" % j, fill=button_fill(spec, kind, j == i))

    def tick():
        if spec.get("waiting") is not None:
            sec = int(time.time() - state["t0"])
            txt = "Waiting for your confirmation   %d:%02d" % (sec // 60, sec % 60)
            for item in canvas.find_withtag("waiting"):
                canvas.itemconfigure(item, text=txt)
        try:
            root.attributes("-topmost", True)    # stay above every window, keep asking for attention
            root.lift()
            root.focus_force()
        except Exception:
            pass
        state["timer"] = root.after(500, tick)

    def close(value):
        if state.get("done"):          # a double click must not close twice
            return
        state["done"] = True
        state["value"] = value
        if state["timer"] is not None:
            try:
                root.after_cancel(state["timer"])
            except Exception:
                pass
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", lambda: None)    # cannot be closed by accident
    draw_dialog(painter, spec, None)
    bind_buttons()
    try:
        import winsound
        winsound.MessageBeep()
    except Exception:
        pass
    tick()
    if auto:
        root.after(auto[0], lambda: close(auto[1]))
    if probe:
        root.after(200, lambda: probe(root, canvas, hover, lambda i: close(spec["buttons"][i][1])))
    root.mainloop()
    return state["value"]


def confirm_popup(job, printer, auto=None, probe=None):
    return dialog(confirm_spec(job, printer), auto, probe)


def problem_popup(job, printer, problem, auto=None):
    return dialog(problem_spec(job, printer, problem), auto)


def simple_box(text, title, buttons):
    """Plain Windows message box, always on top. Used only if the modern popup cannot open.
    buttons: 'yesno' -> returns 'YES'/'NO'; 'retrycancel' -> returns 'RETRY'/'CANCEL'."""
    import ctypes
    flags = (0x4 if buttons == "yesno" else 0x5) | 0x30 | 0x1000 | 0x40000   # buttons | warning icon | system modal | topmost
    res = ctypes.windll.user32.MessageBoxW(0, text, title, flags)
    return {6: "YES", 7: "NO", 4: "RETRY", 2: "CANCEL"}.get(res, "CANCEL")


def ask_confirm(job, printer):
    """Show the Print Job popup. If it cannot open, log why and use the plain box instead."""
    try:
        return confirm_popup(job, printer)
    except Exception:
        log("modern popup failed, using plain box:\n" + traceback.format_exc())
        text = ("Please load %s paper\n%s sheet(s) needed  (%s)\n\nPrinter: %s\nJob: %s\n\nPrint now?"
                % (job["paper"], job.get("pages", "?"), job.get("what", ""), printer, job["job_id"]))
        return "CONFIRM" if simple_box(text, "Print Job Ready - " + job["job_id"], "yesno") == "YES" else "CANCEL"


def ask_retry(job, printer, problem):
    try:
        return problem_popup(job, printer, problem)
    except Exception:
        log("problem popup failed, using plain box:\n" + traceback.format_exc())
        text = "%s\n\nPrinter: %s\nJob: %s\n\nFix the problem, then press Retry." % (problem, printer, job["job_id"])
        return simple_box(text, "Printer Problem", "retrycancel")


# ---------------------------------------------------------------- one job
def run_job(job):
    """Show the popup, print after CONFIRM, report back. Never raises."""
    jid = job["job_id"]
    try:
        printer = printer_name()
    except Exception as e:
        printer = "(unknown: %s)" % e
    if ask_confirm(job, printer) != "CONFIRM":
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
            if ask_retry(job, printer, problem) != "RETRY":
                report_result(jid, ok=False, error=problem)
                return
        log("%s printed" % jid)
        report_result(jid, ok=True)
    except Exception as e:
        log("%s FAILED: %r\n%s" % (jid, e, traceback.format_exc()))
        try:
            report_result(jid, ok=False, error="S1 error: %s" % e)
        except Exception:
            pass


def main():
    global CFG
    CFG = load_cfg()
    log("S1 print helper started (popup v3), server %s" % CFG["url"])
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
        except Exception:
            log("unexpected error (helper keeps running):\n" + traceback.format_exc())
        time.sleep(POLL_SECS)


if __name__ == "__main__":
    main()
