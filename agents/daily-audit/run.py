#!/usr/bin/env python3
"""DAILY AUDIT agent (VPS edition).

Runs once a day (11:30 PM). Uses Zoho Books (read) and Telegram.
  1. Audits newly punched ("Sent") invoices: underpricing, back-dated.
  2. Reports edits to previously audited invoices (INTERPOL group).
  3. Syncs Product Master cost price from new purchase bills (the only Zoho write).
  4. Reports selling price changes in the Product Master.

Commands:
  python run.py --seed      one time: record today as the starting point (no audit, no alerts)
  python run.py             nightly run (mode comes from config.json: dry-run | live)
  python run.py --dry-run   force dry-run (nothing saved, nothing sent, no Zoho writes)

All state lives in data/audit.db (SQLite). Messages are queued in an outbox table
and retried on the next run, so a failed Telegram send or a missing group id never loses an alert.
"""
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, date

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    from shared import notify, config as shared_config
    _HAVE_SHARED = True
except Exception as _e:  # pragma: no cover
    _HAVE_SHARED = False
    _SHARED_ERR = _e


def _load_env_file():
    envp = os.path.join(REPO_ROOT, ".env")
    if not os.path.isfile(envp):
        return
    with open(envp, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            os.environ.setdefault(k, v)


_load_env_file()

CONFIG_PATH = os.path.join(HERE, "config.json")
DATA_DIR = os.path.join(HERE, "data")
DB_PATH = os.path.join(DATA_DIR, "audit.db")
RS = "\u20b9"
HTTP_TIMEOUT = 90
HTTP_RETRIES = 4
HTTP_BACKOFF = 5
CALL_GAP = 0.7   # seconds between Zoho calls (stay under the API rate limit)


def log(msg):
    sys.stderr.write(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}\n")


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------ Zoho
def load_zoho_creds(cfg):
    path = os.environ.get("ZOHO_CREDENTIALS") or cfg.get("zoho", {}).get("credentials_path")
    raw = {}
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    g = raw.get
    creds = {
        "client_id": g("client_id") or os.environ.get("ZOHO_CLIENT_ID"),
        "client_secret": g("client_secret") or os.environ.get("ZOHO_CLIENT_SECRET"),
        "refresh_token": g("refresh_token") or os.environ.get("ZOHO_REFRESH_TOKEN"),
        "organization_id": (g("organization_id") or g("org_id") or g("organization")
                            or os.environ.get("ZOHO_ORG_ID")),
        "accounts_domain": (g("accounts_domain") or os.environ.get("ZOHO_ACCOUNTS_DOMAIN")
                            or "https://accounts.zoho.com"),
        "books_base_url": (g("books_base_url") or os.environ.get("ZOHO_BOOKS_BASE_URL")
                           or "https://www.zohoapis.com/books/v3"),
    }
    missing = [k for k in ("client_id", "client_secret", "refresh_token", "organization_id")
               if not creds.get(k)]
    if missing:
        raise RuntimeError(f"Zoho credentials incomplete (missing {missing}).")
    return creds


def _open(req, what):
    last = None
    for attempt in range(1, HTTP_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if e.code == 429 or e.code >= 500:
                last = f"HTTP {e.code} {body}"
                time.sleep(HTTP_BACKOFF * attempt * 2)
                continue
            raise RuntimeError(f"{what} failed: HTTP {e.code} {body}")
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
            last = e
            time.sleep(HTTP_BACKOFF * attempt)
    raise RuntimeError(f"{what} failed after {HTTP_RETRIES} attempts: {last}")


class Zoho:
    def __init__(self, zc):
        self.zc = zc
        self.token = None
        self.token_at = 0

    def _tok(self):
        if self.token and time.time() - self.token_at < 2700:
            return self.token
        body = urllib.parse.urlencode({
            "grant_type": "refresh_token", "refresh_token": self.zc["refresh_token"],
            "client_id": self.zc["client_id"], "client_secret": self.zc["client_secret"],
        }).encode()
        req = urllib.request.Request(f"{self.zc['accounts_domain']}/oauth/v2/token",
                                     data=body, method="POST")
        resp = _open(req, "token refresh")
        if "access_token" not in resp:
            raise RuntimeError(f"Token refresh failed: {resp}")
        self.token, self.token_at = resp["access_token"], time.time()
        return self.token

    def get(self, path, **params):
        params["organization_id"] = self.zc["organization_id"]
        url = f"{self.zc['books_base_url']}/{path}?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Zoho-oauthtoken {self._tok()}")
        time.sleep(CALL_GAP)
        return _open(req, f"GET {path}")

    def put(self, path, payload):
        url = (f"{self.zc['books_base_url']}/{path}?"
               + urllib.parse.urlencode({"organization_id": self.zc["organization_id"]}))
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="PUT")
        req.add_header("Authorization", f"Zoho-oauthtoken {self._tok()}")
        req.add_header("Content-Type", "application/json")
        time.sleep(CALL_GAP)
        return _open(req, f"PUT {path}")

    def list_all(self, path, key, **params):
        out, page = [], 1
        while True:
            d = self.get(path, per_page=200, page=page, **params)
            out.extend(d.get(key, []))
            if not d.get("page_context", {}).get("has_more_page"):
                break
            page += 1
        return out


# -------------------------------------------------------------- helpers
def num(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def parse_ts(s):
    """Zoho timestamps: 2026-12-16T22:10:05+0530. Returns aware datetime or None."""
    if not s:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S"):
        try:
            d = datetime.strptime(s, fmt)
            return d if d.tzinfo else d.astimezone()
        except ValueError:
            pass
    return None


def zoho_ts(d):
    return d.strftime("%Y-%m-%dT%H:%M:%S%z")


def money(x):
    x = num(x)
    return f"{RS}{x:,.2f}".replace(".00", "")


def fmt_date(s):
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").strftime("%d-%b-%Y")
    except Exception:
        return s or "-"


def fmt_dt(d):
    return d.strftime("%d-%b-%Y %I:%M %p") if d else "-"


def eff_rate(line):
    """Selling price per unit after line discount (before tax)."""
    qty = num(line.get("quantity"))
    total = line.get("item_total")
    if qty > 0 and total not in (None, ""):
        return num(total) / qty
    return num(line.get("rate"))


# ------------------------------------------------------------------- DB
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS baseline(kind TEXT, id TEXT, PRIMARY KEY(kind,id));
CREATE TABLE IF NOT EXISTS invoices(
  invoice_id TEXT PRIMARY KEY, number TEXT, inv_date TEXT, customer TEXT,
  punch_date TEXT, punch_source TEXT, fingerprint TEXT, snapshot TEXT,
  last_modified TEXT, audited_at TEXT);
CREATE TABLE IF NOT EXISTS sales(
  invoice_id TEXT, item_id TEXT, item_name TEXT, sale_date TEXT, qty REAL, rate REAL);
CREATE INDEX IF NOT EXISTS sales_item ON sales(item_id, sale_date);
CREATE TABLE IF NOT EXISTS items_snap(
  item_id TEXT PRIMARY KEY, name TEXT, rate REAL, purchase_rate REAL,
  last_bill_date TEXT, snap_date TEXT);
CREATE TABLE IF NOT EXISTS bills(bill_id TEXT PRIMARY KEY, number TEXT, processed_at TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, ref TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, grp TEXT, text TEXT, created TEXT, sent INTEGER DEFAULT 0);
"""
# events.kind: edit | selling_price | cost_price | cost_already | suspicious | backdated | run


def open_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    db.commit()
    return db


def meta_get(db, k, default=None):
    r = db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def meta_set(db, k, v):
    db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, str(v)))


def event(db, kind, ref, payload):
    db.execute("INSERT INTO events(ts,kind,ref,payload) VALUES(?,?,?,?)",
               (datetime.now().astimezone().isoformat(timespec="seconds"), kind, ref,
                json.dumps(payload, ensure_ascii=False)))


def emit(db, group, text):
    db.execute("INSERT INTO outbox(grp,text,created) VALUES(?,?,?)",
               (group, text, datetime.now().astimezone().isoformat(timespec="seconds")))


# ------------------------------------------------------------ invoices
def invoice_snapshot(inv):
    """Compact content used to detect edits (ignores payments / status changes)."""
    lines = []
    for l in inv.get("line_items", []):
        lines.append([str(l.get("item_id") or l.get("name")), l.get("name"),
                      round(num(l.get("rate")), 4), round(num(l.get("quantity")), 4),
                      round(num(l.get("item_total")), 2)])
    st = (inv.get("status") or "").lower()
    return {
        "customer": inv.get("customer_name"), "date": inv.get("date"),
        "total": round(num(inv.get("total")), 2), "sub_total": round(num(inv.get("sub_total")), 2),
        "discount": str(inv.get("discount") or 0), "adjustment": round(num(inv.get("adjustment")), 2),
        "shipping": round(num(inv.get("shipping_charge")), 2),
        "state": "void" if st == "void" else ("draft" if st == "draft" else "live"),
        "lines": lines,
    }


def diff_snapshots(old, new):
    out = []
    for k, label in (("customer", "Customer"), ("date", "Invoice date"), ("total", "Total"),
                     ("discount", "Discount"), ("adjustment", "Adjustment"),
                     ("shipping", "Shipping"), ("state", "Status")):
        if old.get(k) != new.get(k):
            out.append(f"{label}: {old.get(k)} -> {new.get(k)}")
    om = {l[0]: l for l in old.get("lines", [])}
    nm = {l[0]: l for l in new.get("lines", [])}
    for key, l in nm.items():
        o = om.get(key)
        if o is None:
            out.append(f"Item added: {l[1]} (qty {l[3]:g} @ {l[2]:g})")
        else:
            if o[2] != l[2]:
                out.append(f"{l[1]}: rate {o[2]:g} -> {l[2]:g}")
            if o[3] != l[3]:
                out.append(f"{l[1]}: qty {o[3]:g} -> {l[3]:g}")
    for key, o in om.items():
        if key not in nm:
            out.append(f"Item removed: {o[1]}")
    return out or ["Content changed (see Zoho history)"]


def find_punch_date(zoho, invoice_id, fallback):
    """Date the invoice was marked Sent, from its Zoho comment history.
    Falls back to the invoice's created date (passed in by the caller)."""
    try:
        d = zoho.get(f"invoices/{invoice_id}/comments")
        best = None
        for c in d.get("comments", []):
            desc = (c.get("description") or "").lower()
            if re.search(r"\bsent\b", desc):
                ds = str(c.get("date") or c.get("date_formatted") or "")[:10]
                if re.match(r"\d{4}-\d{2}-\d{2}$", ds) and (best is None or ds < best):
                    best = ds
        if best:
            return best, "zoho-comments"
    except Exception as e:
        log(f"comments lookup failed for {invoice_id}: {e}")
    return fallback, "first-seen"


def last_editor(zoho, invoice_id):
    """Name on the newest non-payment history entry (who last changed the invoice)."""
    try:
        for c in zoho.get(f"invoices/{invoice_id}/comments").get("comments", []):
            if c.get("transaction_type") == "invoice_payment":
                continue
            if c.get("commented_by"):
                return c["commented_by"]
    except Exception as e:
        log(f"editor lookup failed for {invoice_id}: {e}")
    return ""


def avg_price(db, item_id, since, exclude_invoice):
    r = db.execute(
        "SELECT SUM(qty*rate), SUM(qty) FROM sales WHERE item_id=? AND sale_date>=? "
        "AND invoice_id<>? AND rate>0 AND qty>0", (item_id, since, exclude_invoice)).fetchone()
    if r and r[1]:
        return r[0] / r[1]
    return None


def reference_price(master, avg, tol):
    """Returns (price, which). Case 1: master within tol of avg -> master. Case 2: avg."""
    if avg and master and master > 0:
        if abs(master - avg) / avg <= tol:
            return master, "Product Master price"
        return avg, "30-day average"
    if avg:
        return avg, "30-day average"
    if master and master > 0:
        return master, "Product Master price"
    return None, None


def store_sales(db, inv):
    db.execute("DELETE FROM sales WHERE invoice_id=?", (inv["invoice_id"],))
    if (inv.get("status") or "").lower() in ("void", "draft"):
        return
    for l in inv.get("line_items", []):
        r = eff_rate(l)
        db.execute("INSERT INTO sales VALUES(?,?,?,?,?,?)",
                   (inv["invoice_id"], str(l.get("item_id") or ""), l.get("name"),
                    inv.get("date"), num(l.get("quantity")), r))


def check_lines(db, cfg, inv, items, punch_date, today, only_new_vs=None):
    """Returns list of Telegram texts for suspicious lines."""
    a = cfg["audit"]
    since = (today - timedelta(days=a["avg_days"])).isoformat()
    msgs = []
    skip = set()
    if only_new_vs:
        skip = {(l[0], l[2], l[3]) for l in only_new_vs.get("lines", [])}
    for l in inv.get("line_items", []):
        iid = str(l.get("item_id") or "")
        qty = num(l.get("quantity"))
        price = eff_rate(l)
        if not iid or qty <= 0:
            continue
        if (iid, round(num(l.get("rate")), 4), round(qty, 4)) in skip:
            continue
        master = num((items.get(iid) or {}).get("rate"))
        avg = avg_price(db, iid, since, inv["invoice_id"])
        ref, which = reference_price(master, avg, a["master_vs_avg_tolerance"])
        if not ref:
            continue
        diff = (price - ref) / ref * 100
        if price <= ref * (1 - a["underprice_pct"] / 100.0) + 1e-9:
            event(db, "suspicious", inv["invoice_number"],
                  {"item": l.get("name"), "price": price, "ref": ref, "which": which})
            msgs.append(
                f"SUSPICIOUS PRICE\n"
                f"Punch Date: {fmt_date(punch_date)}\n"
                f"Invoice: {inv['invoice_number']}\n"
                f"Invoice Date: {fmt_date(inv.get('date'))}\n"
                f"Customer: {inv.get('customer_name')}\n"
                f"Product: {l.get('name')}\n"
                f"Qty: {qty:g}\n"
                f"Invoice Price: {money(price)}\n"
                f"Reference Price: {money(ref)} ({which})\n"
                f"Difference: {diff:+.0f}%\n"
                f"Reason: Sold more than {a['underprice_pct']:g}% below reference price")
    return msgs


def run_invoices(db, zoho, cfg, items, cutoff, today, live):
    g_audit, g_int = cfg["groups"]["audit"], cfg["groups"]["interpol"]
    params = {"last_modified_time": zoho_ts(cutoff)}
    rows = zoho.list_all("invoices", "invoices", **params)
    rows = [r for r in rows if (parse_ts(r.get("last_modified_time")) or cutoff) >= cutoff]
    log(f"invoices changed since {zoho_ts(cutoff)}: {len(rows)}")
    rows.sort(key=lambda r: r.get("last_modified_time") or "")
    stats = {"new": 0, "edited": 0, "suspicious": 0, "backdated": 0}
    last_num, last_punch = None, None
    for r in rows:
        iid = str(r["invoice_id"])
        status = (r.get("status") or "").lower()
        known = db.execute("SELECT fingerprint, snapshot FROM invoices WHERE invoice_id=?",
                           (iid,)).fetchone()
        if not known:
            if status in ("draft", "void") or db.execute(
                    "SELECT 1 FROM baseline WHERE kind='invoice' AND id=?", (iid,)).fetchone():
                continue
            inv = zoho.get(f"invoices/{iid}")["invoice"]
            created = str(inv.get("created_time") or "")[:10]
            punch, src = find_punch_date(
                zoho, iid, created if re.match(r"\d{4}-\d{2}-\d{2}$", created) else today.isoformat())
            snap = invoice_snapshot(inv)
            store_sales(db, inv)
            texts = check_lines(db, cfg, inv, items, punch, today)
            for t in texts:
                emit(db, g_audit, t)
            stats["suspicious"] += len(texts)
            inv_date = (inv.get("date") or "")[:10]
            if inv_date and inv_date < punch:
                stats["backdated"] += 1
                event(db, "backdated", inv["invoice_number"], {"punch": punch, "date": inv_date})
                emit(db, g_audit,
                     f"BACK-DATED INVOICE\nPunch Date: {fmt_date(punch)}\n"
                     f"Invoice Date: {fmt_date(inv_date)}\nInvoice: {inv['invoice_number']}\n"
                     f"Customer: {inv.get('customer_name')}\nReason: Back-dated invoice entered.")
            fp = json.dumps(snap, sort_keys=True)
            db.execute("INSERT INTO invoices VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (iid, inv["invoice_number"], inv_date, inv.get("customer_name"), punch, src,
                        fp, fp, r.get("last_modified_time"),
                        datetime.now().astimezone().isoformat(timespec="seconds")))
            stats["new"] += 1
            last_num, last_punch = inv["invoice_number"], punch
            continue
        # already audited: check for real content edits
        if (parse_ts(r.get("last_modified_time")) is not None and
                r.get("last_modified_time") == db.execute(
                    "SELECT last_modified FROM invoices WHERE invoice_id=?", (iid,)).fetchone()[0]):
            continue
        inv = zoho.get(f"invoices/{iid}")["invoice"]
        snap = invoice_snapshot(inv)
        fp = json.dumps(snap, sort_keys=True)
        old = json.loads(known[1])
        if fp != known[0]:
            changes = diff_snapshots(old, snap)
            lm = parse_ts(inv.get("last_modified_time") or r.get("last_modified_time"))
            event(db, "edit", inv["invoice_number"], {"changes": changes})
            by = inv.get("last_modified_by") or last_editor(zoho, iid)
            emit(db, g_int,
                 f"INVOICE EDITED\nInvoice: {inv['invoice_number']}\n"
                 f"Invoice Date: {fmt_date(inv.get('date'))}\n"
                 f"Last Modified: {fmt_dt(lm)}\nCustomer: {inv.get('customer_name')}\n"
                 + (f"Modified By: {by}\n" if by else "")
                 + "Fields Changed:\n- " + "\n- ".join(changes[:12])
                 + "\nReason: Previously audited invoice has been modified.")
            store_sales(db, inv)
            texts = check_lines(db, cfg, inv, items, today.isoformat(), today, only_new_vs=old)
            for t in texts:
                emit(db, g_audit, t.replace("SUSPICIOUS PRICE", "SUSPICIOUS PRICE (after edit)", 1))
            stats["edited"] += 1
            stats["suspicious"] += len(texts)
        db.execute("UPDATE invoices SET fingerprint=?, snapshot=?, last_modified=? WHERE invoice_id=?",
                   (fp, fp, r.get("last_modified_time"), iid))
    if last_num:
        meta_set(db, "last_invoice_number", last_num)
        meta_set(db, "last_punch_date", last_punch)
    return stats


# --------------------------------------------------------------- bills
def run_bills(db, zoho, cfg, items, cutoff, live):
    g = cfg["groups"]["audit"]
    rows = zoho.list_all("bills", "bills", last_modified_time=zoho_ts(cutoff))
    rows = [r for r in rows if (parse_ts(r.get("last_modified_time")) or cutoff) >= cutoff]
    best = {}   # item_id -> (bill_date, created, bill_number, name, rate)
    new_ids = []
    for r in rows:
        bid = str(r["bill_id"])
        if (r.get("status") or "").lower() in ("draft", "void"):
            continue
        if db.execute("SELECT 1 FROM bills WHERE bill_id=?", (bid,)).fetchone() or db.execute(
                "SELECT 1 FROM baseline WHERE kind='bill' AND id=?", (bid,)).fetchone():
            continue
        b = zoho.get(f"bills/{bid}")["bill"]
        new_ids.append((bid, b.get("bill_number")))
        key_t = (b.get("date") or "", b.get("created_time") or "")
        for l in b.get("line_items", []):
            iid = str(l.get("item_id") or "")
            rate = num(l.get("rate"))
            if not iid or rate <= 0:
                continue
            cur = best.get(iid)
            if not cur or key_t >= cur[0]:
                best[iid] = (key_t, b.get("bill_number"), l.get("name"), rate, b.get("date"))
    stats = {"bills": len(new_ids), "cost_updated": 0, "cost_already": 0, "cost_errors": 0}
    today_s = date.today().isoformat()
    for iid, (key_t, bnum, name, rate, bdate) in best.items():
        it = items.get(iid)
        if not it:
            continue
        snap = db.execute("SELECT purchase_rate, last_bill_date FROM items_snap WHERE item_id=?",
                          (iid,)).fetchone()
        if snap and snap[1] and (bdate or "") < snap[1]:
            continue   # an older bill than one already applied
        cur = num(it.get("purchase_rate"))
        if abs(cur - rate) < 0.005:
            if snap and abs(num(snap[0]) - cur) >= 0.005:
                event(db, "cost_already", name, {"old": snap[0], "new": cur, "bill": bnum})
                emit(db, g, f"COST PRICE ALREADY UPDATED\nProduct: {name}\n"
                            f"Old Cost Price: {money(snap[0])}\nNew Cost Price: {money(cur)}\n"
                            f"Purchase Bill: {bnum}\nPurchase Date: {fmt_date(bdate)}\n"
                            f"Reason: Cost price already matches the latest purchase bill "
                            f"(it was changed after the previous check).")
                stats["cost_already"] += 1
            db.execute("UPDATE items_snap SET last_bill_date=? WHERE item_id=?", (bdate, iid))
            continue
        if live:
            try:
                resp = zoho.put(f"items/{iid}", {"purchase_rate": rate})
                if resp.get("code") != 0:
                    raise RuntimeError(resp.get("message") or resp)
            except Exception as e:
                stats["cost_errors"] += 1
                event(db, "cost_error", name, {"error": str(e)})
                emit(db, g, f"COST PRICE UPDATE FAILED\nProduct: {name}\nPurchase Bill: {bnum}\n"
                            f"Wanted Cost: {money(rate)}\nError: {str(e)[:200]}")
                continue
        event(db, "cost_price", name, {"old": cur, "new": rate, "bill": bnum, "date": bdate})
        emit(db, g, f"COST PRICE UPDATED\nProduct: {name}\nOld Cost Price: {money(cur)}\n"
                    f"New Cost Price: {money(rate)}\nPurchase Bill: {bnum}\n"
                    f"Purchase Date: {fmt_date(bdate)}\n"
                    f"Reason: Product Cost Price updated automatically using the latest purchase bill."
                    + ("" if live else "\n(DRY RUN - Zoho not changed)"))
        it["purchase_rate"] = rate   # so the snapshot below records the new value
        db.execute("INSERT OR IGNORE INTO items_snap(item_id,name,rate,purchase_rate,snap_date) "
                   "VALUES(?,?,?,?,?)", (iid, name, num(it.get("rate")), cur, today_s))
        db.execute("UPDATE items_snap SET last_bill_date=? WHERE item_id=?", (bdate, iid))
    for bid, bnum in new_ids:
        db.execute("INSERT OR IGNORE INTO bills VALUES(?,?,?)",
                   (bid, bnum, datetime.now().astimezone().isoformat(timespec="seconds")))
    return stats


# ------------------------------------------------- selling price changes
def run_selling_prices(db, cfg, items):
    g = cfg["groups"]["audit"]
    today_s = date.today().isoformat()
    n = 0
    for iid, it in items.items():
        rate, cost = num(it.get("rate")), num(it.get("purchase_rate"))
        row = db.execute("SELECT rate FROM items_snap WHERE item_id=?", (iid,)).fetchone()
        if row is None:
            db.execute("INSERT INTO items_snap(item_id,name,rate,purchase_rate,snap_date) "
                       "VALUES(?,?,?,?,?)", (iid, it.get("item_name") or it.get("name"), rate, cost,
                                             today_s))
            continue
        if abs(num(row[0]) - rate) >= 0.005:
            lm = parse_ts(it.get("last_modified_time"))
            nm = it.get("item_name") or it.get("name")
            event(db, "selling_price", nm, {"old": row[0], "new": rate})
            emit(db, g, f"SELLING PRICE CHANGED\nProduct: {nm}\nOld Selling Price: {money(row[0])}\n"
                        f"New Selling Price: {money(rate)}\nDate & Time: {fmt_dt(lm)}")
            n += 1
        db.execute("UPDATE items_snap SET name=?, rate=?, purchase_rate=?, snap_date=? WHERE item_id=?",
                   (it.get("item_name") or it.get("name"), rate, cost, today_s, iid))
    return {"selling_changed": n}


# ------------------------------------------------------------ delivery
def chat_id_for(group):
    if not _HAVE_SHARED:
        return None
    v = shared_config.get("notifications", "telegram_chat_ids", group, default=None)
    s = str(v or "").strip()
    return s if s.lstrip("-").isdigit() else None


def deliver(db, cfg):
    """Send queued messages. A group with no chat id yet keeps its messages queued."""
    if not _HAVE_SHARED:
        log(f"shared.notify unavailable ({_SHARED_ERR}); messages stay queued")
        return 0
    sent, blocked = 0, set()
    for oid, grp, text in db.execute(
            "SELECT id,grp,text FROM outbox WHERE sent=0 ORDER BY id").fetchall():
        if grp in blocked:
            continue
        if not chat_id_for(grp):
            log(f"no Telegram chat id for group '{grp}' yet; messages stay queued")
            blocked.add(grp)
            continue
        if notify.send(text, group=grp):
            db.execute("UPDATE outbox SET sent=1 WHERE id=?", (oid,))
            db.commit()
            sent += 1
            time.sleep(3.5)   # Telegram allows ~20 messages a minute per group
        else:
            blocked.add(grp)   # retry next run
    return sent


# ---------------------------------------------------------------- seed
def seed(cfg, force=False):
    db = open_db()
    if meta_get(db, "seeded_at") and not force:
        print("Already seeded at", meta_get(db, "seeded_at"), "- use --seed --force to redo.")
        return 1
    zoho = Zoho(load_zoho_creds(cfg))
    today = date.today()
    since = (today - timedelta(days=cfg["audit"]["avg_days"] + 2)).isoformat()
    started = datetime.now().astimezone()
    log("seed: listing all invoices ...")
    invs = zoho.list_all("invoices", "invoices")
    for r in invs:
        if (r.get("status") or "").lower() not in ("draft", "void"):
            db.execute("INSERT OR IGNORE INTO baseline VALUES('invoice',?)", (str(r["invoice_id"]),))
    log(f"seed: {len(invs)} invoices on record; listing bills ...")
    for b in zoho.list_all("bills", "bills"):
        if (b.get("status") or "").lower() not in ("draft", "void"):
            db.execute("INSERT OR IGNORE INTO baseline VALUES('bill',?)", (str(b["bill_id"]),))
    log("seed: snapshotting items ...")
    for it in zoho.list_all("items", "items"):
        db.execute("INSERT OR REPLACE INTO items_snap(item_id,name,rate,purchase_rate,snap_date) "
                   "VALUES(?,?,?,?,?)", (str(it["item_id"]), it.get("item_name") or it.get("name"),
                                         num(it.get("rate")), num(it.get("purchase_rate")),
                                         today.isoformat()))
    db.commit()
    recent = [r for r in invs if (r.get("date") or "") >= since
              and (r.get("status") or "").lower() not in ("draft", "void")]
    log(f"seed: loading {len(recent)} invoices from the last {cfg['audit']['avg_days']} days "
        f"for price averages (slow, ~1 call per invoice) ...")
    have = {r[0] for r in db.execute("SELECT DISTINCT invoice_id FROM sales")}
    for i, r in enumerate(recent, 1):
        if str(r["invoice_id"]) in have:
            continue
        inv = zoho.get(f"invoices/{r['invoice_id']}")["invoice"]
        store_sales(db, inv)
        if i % 25 == 0:
            db.commit()
            log(f"seed: {i}/{len(recent)}")
    meta_set(db, "seeded_at", started.isoformat(timespec="seconds"))
    meta_set(db, "last_success", started.isoformat(timespec="seconds"))
    event(db, "run", "seed", {"invoices_on_record": len(invs), "history_loaded": len(recent)})
    db.commit()
    print(f"Seed done. Starting point: {started.isoformat(timespec='seconds')}. "
          f"Nothing before this will be audited.")
    return 0


# ----------------------------------------------------------------- main
def probe(cfg, number):
    """Print what Zoho returns for one invoice (to debug the Sent-date lookup)."""
    zoho = Zoho(load_zoho_creds(cfg))
    rows = zoho.get("invoices", invoice_number=number).get("invoices", [])
    if not rows:
        print("Invoice not found:", number)
        return 1
    iid = rows[0]["invoice_id"]
    inv = zoho.get(f"invoices/{iid}")["invoice"]
    keep = {k: v for k, v in inv.items()
            if k in ("invoice_number", "date", "status", "created_time", "last_modified_time",
                     "created_by", "last_modified_by", "sent_date", "is_emailed")}
    print("INVOICE FIELDS:", json.dumps(keep, indent=1, ensure_ascii=False))
    c = zoho.get(f"invoices/{iid}/comments")
    print("COMMENTS:", json.dumps(c.get("comments", [])[:15], indent=1, ensure_ascii=False))
    return 0


def main():
    cfg = load_config()
    args = sys.argv[1:]
    if "--probe" in args:
        return probe(cfg, args[args.index("--probe") + 1])
    if "--seed" in args:
        return seed(cfg, force="--force" in args)
    mode = "dry-run" if "--dry-run" in args else cfg.get("run", {}).get("mode", "dry-run")
    live = mode == "live"
    if cfg.get("run", {}).get("emergency_stop"):
        print("emergency_stop is on; exiting.")
        return 0
    db = open_db()
    if not meta_get(db, "seeded_at"):
        print("Not seeded yet. Run:  python run.py --seed")
        return 2
    started = datetime.now().astimezone()
    cutoff = parse_ts(meta_get(db, "last_success")) - timedelta(minutes=10)
    today = started.date()
    zoho = Zoho(load_zoho_creds(cfg))
    log(f"mode={mode} cutoff={zoho_ts(cutoff)}")
    items = {str(i["item_id"]): i for i in zoho.list_all("items", "items")}
    result = {}
    try:
        result.update(run_invoices(db, zoho, cfg, items, cutoff, today, live))
        result.update(run_bills(db, zoho, cfg, items, cutoff, live))
        result.update(run_selling_prices(db, cfg, items))
    except Exception as e:
        db.rollback()   # keep state consistent; next run retries from the same point
        log(f"RUN FAILED: {e}")
        try:
            notify.send(f"DAILY AUDIT run failed: {str(e)[:300]}",
                        group=cfg["groups"].get("errors", "agents-manager-report"))
        except Exception:
            pass
        return 1
    if live:
        meta_set(db, "last_success", started.isoformat(timespec="seconds"))
        event(db, "run", "nightly", result)
        db.commit()
        sent = deliver(db, cfg)
        log(f"done: {result}; telegram sent={sent}")
    else:
        pend = db.execute("SELECT grp,text FROM outbox WHERE sent=0 ORDER BY id").fetchall()
        for grp, text in pend:
            print(f"\n--- would send to [{grp}] ---\n{text}")
        db.rollback()   # dry run saves nothing
        print(f"\nDRY RUN done. Summary: {result}. {len(pend)} message(s) would be sent.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
