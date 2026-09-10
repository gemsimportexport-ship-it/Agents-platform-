"""Demo agent — proves the shared core + registry + runner wiring works.
A real agent's run.py looks exactly like this: import shared.*, do work, log.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from shared import log, config, db

_log = log.get_logger("demo")

SCHEMA = "CREATE TABLE IF NOT EXISTS ping (id INTEGER PRIMARY KEY, at TEXT DEFAULT (datetime('now')));"


def main():
    _log.info("demo agent running; ROOT=%s", config.ROOT)
    conn = db.init("demo", SCHEMA)
    conn.execute("INSERT INTO ping DEFAULT VALUES")
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM ping").fetchone()[0]
    _log.info("demo ok — ping rows: %d", n)
    print("demo agent completed, ping rows:", n)


if __name__ == "__main__":
    main()
