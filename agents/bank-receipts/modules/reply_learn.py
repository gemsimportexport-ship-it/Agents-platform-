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


def learn(conn, cfg):
    """Scan recent messages for replies that answer an open ASK_GROUP question."""
    cur = conn.cursor()
    # open questions: asked, not yet confirmed
    asked = conn.execute(
        "SELECT * FROM auto_decisions WHERE status='asked' ORDER BY id DESC").fetchall()
    if not asked:
        return 0

    # recent human messages (potential replies), newest first
    msgs = conn.execute(
        "SELECT body, sender FROM messages ORDER BY id DESC LIMIT 60").fetchall()
    learned = 0

    for q in asked:
        cands = json.loads(q["candidates"] or "[]")
        if not cands:
            continue
        chosen = None
        for m in msgs:
            b = (m["body"] or "").strip()
            if not b or len(b) > 40:
                continue
            # a) numeric selection "1".."6"
            if re.fullmatch(r"[1-6]", b):
                idx = int(b) - 1
                if 0 <= idx < len(cands):
                    chosen = cands[idx]
                    break
            # b) a name that fuzzy-matches exactly one candidate
            hits = [c for c in cands
                    if SequenceMatcher(None, _pnorm(b), _pnorm(c)).ratio() >= 0.7]
            if len(hits) == 1:
                chosen = hits[0]
                break
        if not chosen:
            continue

        # save the caption's party -> chosen customer as a learned alias
        caption = q["caption"] or ""
        mm = re.search(r"(?:from\s+)?(.+?)\s+to\b", caption, re.I)
        alias_key = _pnorm(mm.group(1) if mm else caption)
        if alias_key:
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
