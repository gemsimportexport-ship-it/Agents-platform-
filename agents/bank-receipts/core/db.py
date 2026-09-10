"""SQLite schema + connection helper. One file DB, zero-install."""
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY,
  wa_ts TEXT, sender TEXT, body TEXT,
  attachment_file TEXT,
  is_caption INTEGER DEFAULT 0,
  is_done INTEGER DEFAULT 0,
  cluster_id INTEGER,
  created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS receipts (
  id INTEGER PRIMARY KEY,
  file TEXT UNIQUE, sha256 TEXT,
  ocr_text TEXT, amount REAL, utr TEXT, txn_id TEXT,
  paid_to TEXT, bank TEXT, rcpt_date TEXT, rcpt_time TEXT,
  ocr_confidence REAL, app TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_receipts_utr ON receipts(utr);
CREATE INDEX IF NOT EXISTS idx_receipts_sha ON receipts(sha256);

CREATE TABLE IF NOT EXISTS records (
  id INTEGER PRIMARY KEY,
  cluster_id INTEGER, caption_raw TEXT,
  party_from TEXT, target_raw TEXT,
  caption_type TEXT,            -- bank | passthrough | transfer | unknown
  amount REAL, utr TEXT, rcpt_date TEXT,
  status TEXT DEFAULT 'new',    -- new|matched|pending|flagged|ocr_failed
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_records_utr ON records(utr);
CREATE INDEX IF NOT EXISTS idx_records_status ON records(status);

CREATE TABLE IF NOT EXISTS zoho_payments (
  payment_id TEXT PRIMARY KEY,
  kind TEXT,                    -- customer | vendor
  payment_number TEXT, date TEXT, amount REAL,
  party TEXT, account_name TEXT, reference_number TEXT,
  notes TEXT, created_time TEXT, fetched_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_zoho_notes ON zoho_payments(notes);
CREATE INDEX IF NOT EXISTS idx_zoho_ref ON zoho_payments(reference_number);
CREATE INDEX IF NOT EXISTS idx_zoho_amtdate ON zoho_payments(amount, date);

CREATE TABLE IF NOT EXISTS matches (
  id INTEGER PRIMARY KEY,
  record_id INTEGER, zoho_payment_id TEXT,
  leg TEXT,                     -- in | out
  match_method TEXT,            -- notes_exact | utr | amount_date_party
  score REAL, created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS flags (
  id INTEGER PRIMARY KEY,
  record_id INTEGER, flag_type TEXT, severity TEXT,
  detail TEXT, resolved INTEGER DEFAULT 0,
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_flags_type ON flags(flag_type, resolved);

CREATE TABLE IF NOT EXISTS aliases (
  id INTEGER PRIMARY KEY,
  alias TEXT, canonical TEXT, kind TEXT, weight REAL DEFAULT 1.0,
  UNIQUE(alias, kind)
);

CREATE TABLE IF NOT EXISTS corrections (
  id INTEGER PRIMARY KEY,
  record_id INTEGER, field TEXT,
  old_value TEXT, new_value TEXT, corrected_by TEXT,
  created_at TEXT DEFAULT (datetime('now'))
);
"""


def connect(db_path):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path):
    conn = connect(db_path)
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from core.config import load
    cfg = load()
    conn = init_db(cfg.path("database"))
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    print("DB initialized at", cfg.path("database"))
    print("Tables:", tables)
