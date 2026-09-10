"""shared.db — SQLite connection helper, one DB file per agent.

Abstracted so a Postgres backend can slot in later without touching agents.
Each agent calls connect(agent_name) and gets its own data/<agent>.db.
"""
import os
import sqlite3

from . import config


def db_path(agent):
    return os.path.join(config.data_dir(agent), f"{agent}.db")


def connect(agent):
    p = db_path(agent)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")  # safer concurrent reads
    return conn


def init(agent, schema_sql):
    conn = connect(agent)
    conn.executescript(schema_sql)
    conn.commit()
    return conn
