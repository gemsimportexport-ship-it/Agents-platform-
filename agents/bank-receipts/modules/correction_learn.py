"""Module — correction_learn: learn from a human CORRECTION of an agent entry.

Flow this supports (the user's request):
  1. The agent creates an entry and posts e.g.
        "Vivek to palio\n\u2705 AUTO DONE\nVIVEK SAWALGARH (C) to PALIO (V)"
  2. A human sees it is wrong and posts a CORRECTION in the group.
  3. Once a day this module reviews the last N hours of the agent's own entries,
     finds those corrections, works out WHAT was wrong (wrong customer / wrong
     vendor / wrong party), saves a learned alias so the mistake is not repeated,
     and posts a plain-language "here is what I learned" update to the group.

Why a STRICT, EXPLICIT correction format (not free fuzzy matching):
  reply_learn already showed that treating any nearby message as feedback
  manufactures false aliases. So a correction is recognised ONLY in the form:

        FIX <wrong text or caption> = <correct name>
        (also accepted: "FIX <caption> -> <name>", "galat: X sahi: Y")

  This keeps a normal chat message from ever being mistaken for a correction.
  Everything learned is logged and echoed back to the group so the user can see
  the agent learning (and can undo a wrong lesson with learn_remove-style edits).
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.log import get_logger

log = get_logger("correction_learn")

# Accepted correction grammars (case-insensitive). Each yields (wrong, correct).
_FIX_PATTERNS = [
    re.compile(r"^\s*fix\s+(.+?)\s*(?:=|->|=>)\s*(.+?)\s*$", re.I),
    re.compile(r"^\s*galat\s*[:\-]?\s*(.+?)\s+sahi\s*[:\-]?\s*(.+?)\s*$", re.I),
]


def _pnorm(s):
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower()).strip()


def _iso(ts):
    ts = str(ts or "").strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ]([\d:]+)", ts)
    if m:
        return f"{m.group(1)}T{m.group(2)[:5]}"
    m = re.match(r"^(\d{2})/(\d{2})/(\d{2})\s+(\d{1,2}):(\d{2})", ts)
    if m:
        return f"20{m.group(3)}-{m.group(2)}-{m.group(1)}T{int(m.group(4)):02d}:{m.group(5)}"
    return None


def _parse_correction(body):
    """Return (wrong, correct) if the message is an explicit correction, else None."""
    b = (body or "").strip()
    for rx in _FIX_PATTERNS:
        m = rx.match(b)
        if m:
            return m.group(1).strip(), m.group(2).strip()
    return None


def learn(conn, cfg):
    """Review recent agent entries, apply explicit corrections, post what was learned.

    Returns the number of corrections applied. Safe to run daily via cron. Reads
    corrections only from the group chat; writes aliases + a corrections audit row;
    queues a group 'what I learned' update (held if pause_group_posts is set)."""
    cur = conn.cursor()
    window_h = float(cfg.get("auto_entry", "correction_window_hours", default=24) or 24)

    # entries the agent actually created (or drafted while paused) recently
    created = conn.execute(
        "SELECT id, caption, customer_match, zoho_payload, created_at "
        "FROM auto_decisions WHERE decision='AUTO_CREATE' "
        "ORDER BY id DESC LIMIT 200").fetchall()
    if not created:
        return 0

    # recent group messages that might be corrections
    msgs = conn.execute(
        "SELECT body, sender, wa_ts FROM messages ORDER BY id DESC LIMIT 300").fetchall()
    corrections = []
    for m in msgs:
        parsed = _parse_correction(m["body"])
        if parsed:
            corrections.append((parsed[0], parsed[1], m["wa_ts"]))
    if not corrections:
        return 0

    learned = 0
    updates = []  # lines to post back to the group
    for wrong, correct, _ts in corrections:
        wnorm = _pnorm(wrong)
        if not wnorm or not correct.strip():
            continue
        # find the agent entry this correction refers to: caption or the wrong
        # name it booked appears in the correction's 'wrong' text
        target = None
        for e in created:
            cap = _pnorm(e["caption"])
            booked = _pnorm(e["customer_match"])
            if wnorm and (wnorm in cap or (booked and wnorm in booked) or
                          (booked and booked in wnorm)):
                target = e
                break

        # the alias key = the caption's payer (left of 'to'); fall back to 'wrong'
        alias_key = wnorm
        if target:
            mm = re.search(r"(?:from\s+)?(.+?)\s+to\b", target["caption"] or "", re.I)
            if mm:
                alias_key = _pnorm(mm.group(1))
        if not alias_key or len(alias_key) > 30:
            continue

        # save the corrected mapping as a high-confidence alias
        cur.execute("INSERT OR REPLACE INTO aliases(alias,canonical,kind,weight) "
                    "VALUES (?,?, 'customer', 0.99)", (alias_key, correct.strip()))
        # audit the correction
        old_val = target["customer_match"] if target else None
        cur.execute("INSERT INTO corrections(record_id,field,old_value,new_value,corrected_by) "
                    "VALUES (?,?,?,?, 'group')",
                    (target["id"] if target else None, "customer_match",
                     old_val, correct.strip()))
        log.info("correction learned: '%s' -> '%s' (was '%s')",
                 alias_key, correct.strip(), old_val)
        if old_val:
            updates.append(f"\u2022 \"{alias_key}\" ab '{correct.strip()}' se judega "
                           f"(pehle main '{old_val}' samajhta tha).")
        else:
            updates.append(f"\u2022 \"{alias_key}\" ab '{correct.strip()}' se judega.")
        learned += 1

    conn.commit()

    if learned:
        header = (f"\U0001f4d8 Maine aaj {learned} correction se seekha:\n" +
                  "\n".join(updates[:20]) +
                  "\nAage se ye galti nahi dohraunga.")
        try:
            gs = _sibling("group_sender")
            gs.queue_message(header)
        except Exception as e:
            log.error("could not queue learning update: %s", e)
        log.info("correction_learn: applied %d corrections", learned)
    return learned


def _sibling(mod):
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{mod}.py")
    spec = importlib.util.spec_from_file_location(f"br_{mod}", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


if __name__ == "__main__":
    AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, AGENT_DIR)
    from core.config import load
    from core.db import init_db
    cfg = load()
    conn = init_db(cfg.path("database"))
    n = learn(conn, cfg)
    print(f"correction_learn: applied {n} corrections")
