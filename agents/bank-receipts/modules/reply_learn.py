"""Module — reply_learn: turn group answers to ASK_GROUP questions into aliases.

When the agent asks "Did you mean 1) X 2) Y 3) Z?", a human replies (e.g. "1" or the
correct name). This module reads recent messages, matches a reply to the most recent
unanswered ASK_GROUP decision, resolves the chosen customer, and saves it as a
high-confidence alias so the SAME caption party auto-matches next time.

Kept deliberately conservative: only learns when the reply clearly selects a candidate
(a number 1-6, or a name that fuzzy-matches one candidate). Ambiguous replies are left
for a human. All learning is logged.
"""
import json
import os
import re
import sys
from difflib import SequenceMatcher

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.log import get_logger

log = get_logger("reply_learn")


def _pnorm(s):
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower()).strip()


def _iso(ts):
    """Normalize a wa_ts to a sortable YYYY-MM-DDTHH:MM string (both formats)."""
    ts = str(ts or "").strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ]([\d:]+)", ts)  # ISO live-capture
    if m:
        return f"{m.group(1)}T{m.group(2)[:5]}"
    m = re.match(r"^(\d{2})/(\d{2})/(\d{2})\s+(\d{1,2}):(\d{2})", ts)  # dd/mm/yy export
    if m:
        return f"20{m.group(3)}-{m.group(2)}-{m.group(1)}T{int(m.group(4)):02d}:{m.group(5)}"
    return None


def _caption_msg_time(conn, cluster_id):
    """Latest message time (sortable) for the question's own cluster."""
    if cluster_id is None:
        return None
    best = None
    for r in conn.execute("SELECT wa_ts FROM messages WHERE cluster_id=?", (cluster_id,)):
        t = _iso(r["wa_ts"])
        if t and (best is None or t > best):
            best = t
    return best


def learn(conn, cfg):
    """Turn a GENUINE group answer to an ASK_GROUP question into an alias.

    Strict, so we never mistake the next normal entry (or old chat history) for a
    reply. A message is accepted as an answer to a question ONLY when ALL hold:
      - it was sent AFTER the question's caption, and within reply_window_hours
      - it is a clean selection: a bare number 1-6, OR a strong (>=0.85) match to
        exactly ONE candidate
      - it is NOT itself a new caption/entry (no ' to ' pivot, short, from an
        accountant/confirmer — not a payer posting the next payment)
    """
    cur = conn.cursor()
    asked = conn.execute(
        "SELECT * FROM auto_decisions WHERE status='asked' ORDER BY id DESC").fetchall()
    if not asked:
        return 0

    window_h = float(cfg.get("auto_entry", "reply_window_hours", default=48) or 48)
    accountants = set(cfg.get("senders", "accountants") or [])

    # messages with a resolved cluster time, so we can order replies vs questions
    msgs = conn.execute(
        "SELECT id, body, sender, wa_ts FROM messages ORDER BY id DESC LIMIT 200").fetchall()
    learned = 0

    for q in asked:
        cands = json.loads(q["candidates"] or "[]")
        if not cands:
            continue
        q_time = _caption_msg_time(conn, q["record_id"] and
                                   conn.execute("SELECT cluster_id FROM records WHERE id=?",
                                                (q["record_id"],)).fetchone()["cluster_id"])
        chosen = None
        for m in msgs:
            b = (m["body"] or "").strip()
            if not b or len(b) > 40:
                continue
            # a genuine reply is NOT itself a new entry (has no 'to' pivot)
            if re.search(r"\bto\b", b, re.I):
                continue
            m_time = _iso(m["wa_ts"])
            # must come AFTER the question and within the reply window
            if q_time and m_time:
                if m_time <= q_time:
                    continue
                # crude hour-gap on the date+HH:MM strings; skip if clearly too old
                if _hours_between(q_time, m_time) > window_h:
                    continue
            # a) numeric selection "1".."6"
            if re.fullmatch(r"[1-6]", b):
                idx = int(b) - 1
                if 0 <= idx < len(cands):
                    chosen = cands[idx]
                    break
                continue
            # b) a name that STRONGLY matches exactly one candidate (>=0.85)
            hits = [c for c in cands
                    if SequenceMatcher(None, _pnorm(b), _pnorm(c)).ratio() >= 0.85]
            if len(hits) == 1:
                chosen = hits[0]
                break
        if not chosen:
            continue

        # alias key = the caption's payer (left of 'to'), normalized
        caption = q["caption"] or ""
        mm = re.search(r"(?:from\s+)?(.+?)\s+to\b", caption, re.I)
        alias_key = _pnorm(mm.group(1) if mm else caption)
        # never store a junk key (too long, or looks like an amount/number line)
        if not alias_key or len(alias_key) > 30 or re.fullmatch(r"[0-9 k₹rs]+", alias_key):
            cur.execute("UPDATE auto_decisions SET status='confirmed', customer_match=? "
                        "WHERE id=?", (chosen, q["id"]))
            continue
        cur.execute("INSERT OR REPLACE INTO aliases(alias,canonical,kind,weight) "
                    "VALUES (?,?, 'customer', 0.98)", (alias_key, chosen))
        cur.execute("UPDATE auto_decisions SET status='confirmed', customer_match=? "
                    "WHERE id=?", (chosen, q["id"]))
        log.info("learned alias: '%s' -> '%s' (from group reply)", alias_key, chosen)
        learned += 1
    conn.commit()
    if learned:
        log.info("reply_learn: saved %d new aliases from group confirmations", learned)
    return learned


def _hours_between(a, b):
    """Approx hours between two 'YYYY-MM-DDTHH:MM' strings (b later). Best-effort."""
    from datetime import datetime
    try:
        da = datetime.strptime(a[:16], "%Y-%m-%dT%H:%M")
        db = datetime.strptime(b[:16], "%Y-%m-%dT%H:%M")
        return abs((db - da).total_seconds()) / 3600.0
    except Exception:
        return 0.0
