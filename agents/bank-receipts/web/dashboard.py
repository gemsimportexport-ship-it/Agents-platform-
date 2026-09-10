"""Module 7 — Review dashboard. Local web UI, bound to 127.0.0.1 ONLY.

Queues: Summary · Duplicates · Flags · Pending · OCR failures · Matched · Search.
Shows the receipt image alongside caption + Zoho match. Human confirms/corrects;
corrections are recorded (feed the learning loop) and can mark a flag resolved.

Pure Python stdlib (http.server) — no framework install. Read-only against Zoho.
"""
import html
import json
import os
import sqlite3
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load
from core.log import get_logger

log = get_logger("dashboard")
CFG = load()
DB = CFG.path("database")
IMG_DIR = os.path.join(os.path.dirname(DB), "images")


def q(sql, args=()):
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def exec_(sql, args=()):
    c = sqlite3.connect(DB)
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def summary():
    def one(sql, a=()):
        return q(sql, a)[0][0]
    return {
        "receipts": one("SELECT COUNT(*) FROM receipts"),
        "records": one("SELECT COUNT(*) FROM records"),
        "matched": one("SELECT COUNT(*) FROM records WHERE status='matched'"),
        "pending": one("SELECT COUNT(*) FROM records WHERE status='pending'"),
        "flagged": one("SELECT COUNT(*) FROM records WHERE status='flagged'"),
        "dup_utr": one("SELECT COUNT(*) FROM flags WHERE flag_type='dup_utr'"),
        "similar": one("SELECT COUNT(*) FROM flags WHERE flag_type='similar_payment'"),
        "ocr_fail": one("SELECT COUNT(*) FROM receipts WHERE ocr_confidence<?",
                        (CFG.get("thresholds", "ocr_min_confidence", default=0.55),)),
        "corrections": one("SELECT COUNT(*) FROM corrections"),
    }


PAGE = """<!doctype html><html><head><meta charset=utf-8>
<title>BANK RECEIPTS — Review</title>
<style>
 body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#0f1420;color:#e6edf3}}
 header{{background:#161b26;padding:14px 20px;border-bottom:1px solid #2a3140}}
 h1{{font-size:18px;margin:0}} .sub{{color:#8b98a9;font-size:12px}}
 nav a{{color:#9db4ff;margin-right:14px;text-decoration:none;font-size:14px}}
 nav a.active{{color:#fff;font-weight:600}}
 .wrap{{padding:18px 20px}} .cards{{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:16px}}
 .card{{background:#161b26;border:1px solid #2a3140;border-radius:10px;padding:12px 16px;min-width:110px}}
 .card .n{{font-size:24px;font-weight:700}} .card .l{{color:#8b98a9;font-size:12px}}
 .warn .n{{color:#ffb454}} .bad .n{{color:#ff6b6b}} .ok .n{{color:#5dd66c}}
 table{{width:100%;border-collapse:collapse;font-size:13px}}
 th,td{{text-align:left;padding:8px 10px;border-bottom:1px solid #222836;vertical-align:top}}
 th{{color:#8b98a9;font-weight:600}}
 tr:hover{{background:#141a26}}
 .pill{{padding:2px 8px;border-radius:20px;font-size:11px}}
 .pill.bank{{background:#1d3a5f}} .pill.passthrough{{background:#3a2f5f}}
 .pill.transfer{{background:#2f5f4a}} .pill.unknown{{background:#4a4a4a}}
 img.thumb{{max-height:120px;border-radius:6px;border:1px solid #2a3140}}
 .sev-high{{color:#ff6b6b;font-weight:600}} .sev-warn{{color:#ffb454}} .sev-info{{color:#8b98a9}}
 form.inline{{display:inline}} input,button{{font-size:12px}}
 button{{background:#2b6cb0;color:#fff;border:0;border-radius:6px;padding:4px 10px;cursor:pointer}}
</style></head><body>
<header><h1>👻 BANK RECEIPTS — Review Dashboard <span class=sub>read-only · advisory · localhost</span></h1>
<nav>{nav}</nav></header>
<div class=wrap>{body}</div></body></html>"""

TABS = ["summary", "duplicates", "flags", "pending", "ocr", "matched", "search"]


def nav(active):
    return "".join(f'<a class="{"active" if t==active else ""}" href="/?tab={t}">{t.title()}</a>'
                   for t in TABS)


def esc(x):
    return html.escape(str(x if x is not None else ""))


def render_summary():
    s = summary()
    cards = [
        ("ok", s["matched"], "Matched"),
        ("", s["pending"], "Pending"),
        ("warn", s["flagged"], "Flagged"),
        ("bad", s["dup_utr"], "Dup UTR"),
        ("warn", s["similar"], "Similar pay"),
        ("warn", s["ocr_fail"], "OCR low-conf"),
        ("", s["receipts"], "Receipts"),
        ("", s["corrections"], "Corrections"),
    ]
    ch = "".join(f'<div class="card {c}"><div class=n>{n}</div><div class=l>{l}</div></div>'
                 for c, n, l in cards)
    return f"<div class=cards>{ch}</div><p class=sub>Everything below is advisory. " \
           f"Nothing is written to Zoho. Corrections you make train the matcher.</p>"


def render_duplicates():
    rows = q("SELECT f.detail, f.severity, f.id FROM flags f "
             "WHERE f.flag_type IN ('dup_utr','dup_image','similar_payment') "
             "ORDER BY CASE f.severity WHEN 'high' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END")
    body = "<h3>Duplicate & similar-payment warnings</h3><table><tr><th>Severity</th><th>Detail</th><th></th></tr>"
    for r in rows:
        body += (f"<tr><td class=sev-{esc(r['severity'])}>{esc(r['severity'])}</td>"
                 f"<td>{esc(r['detail'])}</td>"
                 f"<td><form class=inline method=post action=/resolve>"
                 f"<input type=hidden name=flag_id value={r['id']}>"
                 f"<button>Mark reviewed</button></form></td></tr>")
    return body + "</table>"


def render_flags():
    rows = q("SELECT f.id,f.flag_type,f.severity,f.detail,r.caption_raw "
             "FROM flags f LEFT JOIN records r ON r.id=f.record_id "
             "WHERE f.flag_type NOT IN ('dup_utr','dup_image','similar_payment') "
             "AND f.resolved=0 ORDER BY f.id DESC LIMIT 200")
    body = "<h3>Open flags</h3><table><tr><th>Type</th><th>Sev</th><th>Caption</th><th>Detail</th><th></th></tr>"
    for r in rows:
        body += (f"<tr><td>{esc(r['flag_type'])}</td><td class=sev-{esc(r['severity'])}>{esc(r['severity'])}</td>"
                 f"<td>{esc(r['caption_raw'])}</td><td>{esc(r['detail'])}</td>"
                 f"<td><form class=inline method=post action=/resolve>"
                 f"<input type=hidden name=flag_id value={r['id']}><button>Reviewed</button></form></td></tr>")
    return body + "</table>"


def render_records(status):
    rows = q("SELECT id,caption_raw,party_from,target_raw,caption_type,amount,utr,rcpt_date "
             "FROM records WHERE status=? ORDER BY id DESC LIMIT 300", (status,))
    body = f"<h3>{status.title()} payments ({len(rows)})</h3><table>" \
           "<tr><th>Caption</th><th>Type</th><th>Party</th><th>Target</th><th>Amount</th><th>UTR</th><th>Correct</th></tr>"
    for r in rows:
        body += (f"<tr><td>{esc(r['caption_raw'])}</td>"
                 f"<td><span class='pill {esc(r['caption_type'])}'>{esc(r['caption_type'])}</span></td>"
                 f"<td>{esc(r['party_from'])}</td><td>{esc(r['target_raw'])}</td>"
                 f"<td>{esc(r['amount'])}</td><td>{esc(r['utr'])}</td>"
                 f"<td><form class=inline method=post action=/correct>"
                 f"<input type=hidden name=record_id value={r['id']}>"
                 f"<input name=target placeholder='fix target' size=10>"
                 f"<button>Save</button></form></td></tr>")
    return body + "</table>"


def render_ocr():
    thr = CFG.get("thresholds", "ocr_min_confidence", default=0.55)
    rows = q("SELECT file,app,amount,utr,rcpt_date,ocr_confidence FROM receipts "
             "WHERE ocr_confidence<? ORDER BY ocr_confidence LIMIT 100", (thr,))
    body = f"<h3>OCR low-confidence receipts ({len(rows)})</h3><table>" \
           "<tr><th>Receipt</th><th>App</th><th>Amount</th><th>UTR</th><th>Date</th><th>Conf</th></tr>"
    for r in rows:
        body += (f"<tr><td><a href='/img?f={urllib.parse.quote(r['file'])}' target=_blank>"
                 f"{esc(r['file'])}</a></td><td>{esc(r['app'])}</td><td>{esc(r['amount'])}</td>"
                 f"<td>{esc(r['utr'])}</td><td>{esc(r['rcpt_date'])}</td>"
                 f"<td class=sev-warn>{esc(r['ocr_confidence'])}</td></tr>")
    return body + "</table>"


def render_search(term=""):
    box = (f"<h3>Search</h3><form method=get action=/>"
           f"<input type=hidden name=tab value=search>"
           f"<input name=q value='{esc(term)}' placeholder='UTR, customer, vendor, amount, date, bank...' "
           f"size=40 autofocus><button>Search</button></form>")
    if not term:
        return box + "<p class=sub>Search across captions, receipts (OCR), and Zoho payments.</p>"
    from modules.search import search as do_search
    res = do_search(CFG, term)
    rows = "".join(
        f"<tr><td><span class='pill {esc(r['kind']) if r['source']=='caption' else ''}'>{esc(r['source'])}</span></td>"
        f"<td>{esc(r['kind'])}</td><td>{esc(r['date'])}</td><td>{esc(r['amount'])}</td>"
        f"<td>{esc(r['party'])}</td><td>{esc(r['account'])}</td><td>{esc(r['utr'])}</td>"
        f"<td>{esc((r['notes'] or '')[:40])}</td></tr>" for r in res)
    return (box + f"<p class=sub>{len(res)} results for '{esc(term)}'</p>"
            "<table><tr><th>Source</th><th>Kind</th><th>Date</th><th>Amount</th>"
            "<th>Party</th><th>Account</th><th>UTR</th><th>Notes</th></tr>" + rows + "</table>")


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, ctype="text/html; charset=utf-8", code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body if isinstance(body, bytes) else body.encode())

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/img":
            f = qs.get("f", [""])[0]
            p = os.path.join(IMG_DIR, os.path.basename(f))
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    return self._send(fh.read(), "image/jpeg")
            return self._send(b"not found", "text/plain", 404)
        tab = qs.get("tab", ["summary"])[0]
        if tab == "search":
            self._send(PAGE.format(nav=nav("search"),
                                   body=render_search(qs.get("q", [""])[0])))
            return
        render = {
            "summary": render_summary, "duplicates": render_duplicates,
            "flags": render_flags, "ocr": render_ocr,
            "pending": lambda: render_records("pending"),
            "matched": lambda: render_records("matched"),
        }.get(tab, render_summary)
        self._send(PAGE.format(nav=nav(tab), body=render()))

    def do_POST(self):
        ln = int(self.headers.get("Content-Length", 0))
        data = urllib.parse.parse_qs(self.rfile.read(ln).decode())
        if self.path == "/resolve":
            fid = data.get("flag_id", [""])[0]
            exec_("UPDATE flags SET resolved=1 WHERE id=?", (fid,))
            log.info("flag %s marked reviewed", fid)
        elif self.path == "/correct":
            rid = data.get("record_id", [""])[0]
            new = data.get("target", [""])[0].strip()
            if rid and new:
                old = q("SELECT target_raw FROM records WHERE id=?", (rid,))
                oldv = old[0]["target_raw"] if old else None
                exec_("INSERT INTO corrections(record_id,field,old_value,new_value,corrected_by)"
                      " VALUES (?,?,?,?,?)", (rid, "target_raw", oldv, new, "dashboard"))
                exec_("UPDATE records SET target_raw=? WHERE id=?", (new, rid))
                log.info("correction on record %s: %s -> %s", rid, oldv, new)
        self.send_response(303)
        self.send_header("Location", self.headers.get("Referer", "/"))
        self.end_headers()


def serve():
    host = CFG.get("dashboard", "bind_host", default="127.0.0.1")
    port = CFG.get("dashboard", "port", default=4200)
    srv = ThreadingHTTPServer((host, port), Handler)
    log.info("Dashboard on http://%s:%d (localhost only)", host, port)
    print(f"Dashboard running at http://{host}:{port}  (Ctrl-C to stop)")
    srv.serve_forever()


if __name__ == "__main__":
    serve()
