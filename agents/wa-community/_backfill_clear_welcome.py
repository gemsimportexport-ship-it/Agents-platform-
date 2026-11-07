#!/usr/bin/env python3
"""wa-community :: ONE-OFF — clear stale 'welcome pending' notes.

An earlier live run (before --skip-welcome existed) detected ~83 members who had
joined days/weeks ago and sent them a welcome, leaving status 'joined' with the
note 'joined via roster (welcome pending)'. That note makes a LATER normal run
try to welcome them AGAIN. Since these are old joins, we don't want any welcome.

This script rewrites that note to the backfill note ('joined via roster
(backfill, no welcome)'), which no run ever welcomes. Status stays 'joined' and
follow-ups stay stopped. It touches ONLY the local SQLite DB — it sends nothing
to WhatsApp, so there is no session / logout risk.

Run on the VPS:
    C:\\agents\\.venv\\Scripts\\python.exe _backfill_clear_welcome.py
"""
import os
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "data", "wa_community.db")

OLD = "joined via roster (welcome pending)"
NEW = "joined via roster (backfill, no welcome)"


def main():
    conn = sqlite3.connect(DB)
    before = conn.execute(
        "SELECT COUNT(*) FROM customers WHERE notes=?", (OLD,)
    ).fetchone()[0]
    n = conn.execute(
        "UPDATE customers SET notes=? WHERE notes=?", (NEW, OLD)
    ).rowcount
    conn.commit()
    conn.close()
    print(f"matched {before} 'welcome pending' rows; updated {n} to 'backfill, no welcome'")


if __name__ == "__main__":
    main()
