"""wa-community :: db — local SQLite state for Community membership tracking.

One row per customer. Survives VPS restarts so reminders resume correctly and
customers are never re-processed from scratch. Status machine:

    pending  -> first seen from an invoice, not yet acted on
    joined   -> confirmed in the Community (auto-add succeeded OR detected present)
    invited  -> auto-add failed; personal invite link sent; reminder loop running
    manual   -> 7 reminders sent, still not joined; flagged for manual follow-up

The 'runs' table stores one JSON blob per daily run for the audit trail / report.
"""
import json
import os
import sqlite3
from datetime import datetime, timezone

DB_FILENAME = "wa_community.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id        TEXT PRIMARY KEY,
    customer_name      TEXT,
    mobile             TEXT,                 -- normalized E.164-ish digits (country code + number)
    number_source      TEXT,                 -- 'display_name' | 'phone_field' | 'none'
    first_invoice_date TEXT,
    community_status   TEXT NOT NULL DEFAULT 'pending',   -- pending|joined|invited|manual
    joined_date        TEXT,
    invite_sent_date   TEXT,
    reminder_count     INTEGER NOT NULL DEFAULT 0,
    last_reminder_date TEXT,
    last_checked_date  TEXT,
    manual_followup    INTEGER NOT NULL DEFAULT 0,         -- 0/1
    manual_flagged_date TEXT,
    notes              TEXT,
    created_at         TEXT,
    updated_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_cust_status ON customers(community_status);
CREATE INDEX IF NOT EXISTS idx_cust_mobile ON customers(mobile);

CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,            -- timestamp stamp
    started_at  TEXT,
    mode        TEXT,
    report_json TEXT
);

-- Persists the invoice-fetch high-water mark so each run only pulls NEW invoices.
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Telegram-driven skip requests awaiting the owner's approval. A request is
-- created when someone posts '@skip <name>' in the group; it matches a PENDING
-- customer and sits in status 'awaiting_approval' until the owner replies
-- 'all approved' / 'skip approved <name>'. On approval the customer is marked
-- 'skipped' in the customers table and the request moves to 'approved'.
CREATE TABLE IF NOT EXISTS skip_requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id   TEXT NOT NULL,
    customer_name TEXT,
    requested_by  TEXT,              -- Telegram user id / name who asked
    status        TEXT NOT NULL DEFAULT 'awaiting_approval',  -- awaiting_approval|approved|rejected
    created_at    TEXT,
    decided_at    TEXT,
    decided_by    TEXT
);
CREATE INDEX IF NOT EXISTS idx_skipreq_status ON skip_requests(status);
"""


def _now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect(db_path):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


# ---- meta / high-water mark ------------------------------------------------
def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn, key, value):
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    conn.commit()


# ---- customer upsert / reads ----------------------------------------------
def get_customer(conn, customer_id):
    return conn.execute(
        "SELECT * FROM customers WHERE customer_id=?", (customer_id,)
    ).fetchone()


def upsert_customer(conn, customer_id, name, mobile, number_source, invoice_date):
    """Insert a newly-billed customer, or refresh name/number on an existing one.

    NEVER downgrades status or resets reminder progress. first_invoice_date is
    only set once. Returns the (possibly pre-existing) row.
    """
    existing = get_customer(conn, customer_id)
    now = _now()
    if existing is None:
        conn.execute(
            """INSERT INTO customers
               (customer_id, customer_name, mobile, number_source, first_invoice_date,
                community_status, last_checked_date, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
            (customer_id, name, mobile, number_source, invoice_date, now, now, now),
        )
    else:
        # refresh name/number if we now have better data; keep status & progress
        new_mobile = mobile or existing["mobile"]
        new_src = number_source if mobile else existing["number_source"]
        conn.execute(
            """UPDATE customers
               SET customer_name=?, mobile=?, number_source=?, last_checked_date=?, updated_at=?
               WHERE customer_id=?""",
            (name or existing["customer_name"], new_mobile, new_src, now, now, customer_id),
        )
    conn.commit()
    return get_customer(conn, customer_id)


def set_status(conn, customer_id, status, **fields):
    """Update status plus any of the known timestamp/counter columns."""
    cols = {
        "community_status": status,
        "updated_at": _now(),
        "last_checked_date": _now(),
    }
    for k in ("joined_date", "invite_sent_date", "last_reminder_date",
              "manual_flagged_date", "notes"):
        if k in fields:
            cols[k] = fields[k]
    if "reminder_count" in fields:
        cols["reminder_count"] = fields["reminder_count"]
    if "manual_followup" in fields:
        cols["manual_followup"] = 1 if fields["manual_followup"] else 0

    sets = ", ".join(f"{k}=?" for k in cols)
    conn.execute(
        f"UPDATE customers SET {sets} WHERE customer_id=?",
        (*cols.values(), customer_id),
    )
    conn.commit()


def customers_awaiting_reminder(conn):
    """Rows in 'invited' status that still need reminders (not yet manual)."""
    return conn.execute(
        "SELECT * FROM customers WHERE community_status='invited' AND manual_followup=0"
    ).fetchall()


def customers_pending(conn):
    """Rows still in 'pending' from a PRIOR run (seen before, not yet added/invited).

    These are customers who had no WhatsApp number (or a timed-out add/invite) on
    an earlier day. Each new run re-checks them: if a number is now present in
    Zoho they get added/invited; if still none they stay pending for the next day.
    So no billed customer is ever permanently skipped.

    'skipped' customers are intentionally EXCLUDED (status != 'pending'), so an
    approved skip permanently removes a customer from the retry loop.
    """
    return conn.execute(
        "SELECT * FROM customers WHERE community_status='pending'"
    ).fetchall()


# ---- skip-list (Telegram-driven, approval-gated) --------------------------
def search_pending_by_name(conn, query):
    """Fuzzy-find PENDING customers whose name matches `query` (case-insensitive
    substring + token overlap). Only 'pending' rows are searchable, so a joined
    or already-skipped customer can never be matched by a skip command.

    Returns a list of (customer_id, customer_name, mobile) tuples, best first.
    """
    # collapse ALL runs of whitespace to a single space so a name stored with
    # double/trailing spaces (e.g. "KARAN  VARDHANI") still matches a query
    # typed with a single space ("karan vardhani").
    q = " ".join((query or "").lower().replace(",", " ").split())
    if not q:
        return []
    q_tokens = [t for t in q.split() if t]
    rows = conn.execute(
        "SELECT customer_id, customer_name, mobile FROM customers "
        "WHERE community_status='pending'"
    ).fetchall()
    scored = []
    for r in rows:
        name = " ".join((r["customer_name"] or "").lower().split())
        if not name:
            continue
        score = 0
        if q in name:
            score = 100 + (50 if name.startswith(q) else 0)
        else:
            # token overlap: how many query words appear in the name
            hits = sum(1 for t in q_tokens if t in name)
            if hits:
                score = int(100 * hits / len(q_tokens))
        if score > 0:
            scored.append((score, r["customer_id"], r["customer_name"], r["mobile"]))
    scored.sort(key=lambda x: (-x[0], x[2] or ""))
    return [(cid, nm, mob) for _, cid, nm, mob in scored]


def mark_skipped(conn, customer_id, note="skipped via Telegram approval"):
    """Permanently remove a customer from the add/invite loop. Only a PENDING
    customer can be skipped (a joined customer is left alone)."""
    row = get_customer(conn, customer_id)
    if not row:
        return False
    if row["community_status"] == "joined":
        return False
    set_status(conn, customer_id, "skipped", notes=note)
    return True


def unskip(conn, customer_id, note="unskipped via Telegram"):
    """Bring a skipped customer back into the pending loop."""
    row = get_customer(conn, customer_id)
    if not row or row["community_status"] != "skipped":
        return False
    set_status(conn, customer_id, "pending", notes=note)
    return True


def list_skipped(conn):
    return conn.execute(
        "SELECT customer_id, customer_name, mobile FROM customers "
        "WHERE community_status='skipped' ORDER BY customer_name"
    ).fetchall()


# ---- skip_requests (approval queue) ---------------------------------------
def add_skip_request(conn, customer_id, customer_name, requested_by):
    """Create an awaiting-approval skip request. If one already awaits approval
    for this customer, return that one instead of duplicating."""
    existing = conn.execute(
        "SELECT * FROM skip_requests WHERE customer_id=? AND status='awaiting_approval'",
        (customer_id,),
    ).fetchone()
    if existing:
        return existing["id"], False
    cur = conn.execute(
        "INSERT INTO skip_requests(customer_id, customer_name, requested_by, status, created_at) "
        "VALUES (?, ?, ?, 'awaiting_approval', ?)",
        (customer_id, customer_name, requested_by, _now()),
    )
    conn.commit()
    return cur.lastrowid, True


def pending_skip_requests(conn):
    return conn.execute(
        "SELECT * FROM skip_requests WHERE status='awaiting_approval' ORDER BY id"
    ).fetchall()


def decide_skip_request(conn, req_id, approved, decided_by):
    conn.execute(
        "UPDATE skip_requests SET status=?, decided_at=?, decided_by=? WHERE id=?",
        ("approved" if approved else "rejected", _now(), decided_by, req_id),
    )
    conn.commit()


def record_run(conn, run_id, mode, report):
    conn.execute(
        "INSERT OR REPLACE INTO runs(run_id, started_at, mode, report_json) VALUES (?,?,?,?)",
        (run_id, _now(), mode, json.dumps(report, ensure_ascii=False)),
    )
    conn.commit()
