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
    """
    return conn.execute(
        "SELECT * FROM customers WHERE community_status='pending'"
    ).fetchall()


def record_run(conn, run_id, mode, report):
    conn.execute(
        "INSERT OR REPLACE INTO runs(run_id, started_at, mode, report_json) VALUES (?,?,?,?)",
        (run_id, _now(), mode, json.dumps(report, ensure_ascii=False)),
    )
    conn.commit()
