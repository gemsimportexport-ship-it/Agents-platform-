"""Module — group_sender: queue a WhatsApp group message via the capture process.

We must NOT open a second WhatsApp connection (two clients on one session = the 440
conflict). So Python does not send directly. Instead it appends the message to an
OUTBOX file; the single Node wa-capture process (which already holds the connection)
watches that file and sends each line to the BANK RECEIPTS group.

Outbox line format (JSON per line):  {"text": "...", "ts": "..."}
"""
import json
import os
import time
from datetime import datetime

OUTBOX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "data", "outbox.jsonl")
CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "config.json")
SENTLOG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "data", "group_send_count.json")


def _cfg():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f).get("auto_entry", {})
    except Exception:
        return {}


def _posts_paused():
    """Read pause_group_posts straight from config.json so a config edit takes
    effect on the very next run with no restart. Fails safe: if the flag can't be
    read, do NOT pause (preserves prior behaviour)."""
    return bool(_cfg().get("pause_group_posts", False))


def _under_daily_cap():
    """Hard anti-flood valve: never send more than max_group_posts_per_day messages
    to the group in one day, no matter what. This is a LAST-RESORT guard so a bug
    can never flood the group and risk a WhatsApp ban. Default 20/day."""
    cap = int(_cfg().get("max_group_posts_per_day", 20) or 20)
    today = datetime.now().strftime("%Y-%m-%d")
    count = 0
    try:
        with open(SENTLOG, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("day") == today:
            count = int(data.get("count", 0))
    except Exception:
        pass
    if count >= cap:
        return False, count, cap
    try:
        with open(SENTLOG, "w", encoding="utf-8") as f:
            json.dump({"day": today, "count": count + 1}, f)
    except Exception:
        pass
    return True, count + 1, cap


def queue_message(text):
    if _posts_paused():
        return False  # group posting is paused — decision is still recorded in the DB
    ok, count, cap = _under_daily_cap()
    if not ok:
        # daily cap hit — do NOT queue; the decision is still recorded in the DB
        return False
    os.makedirs(os.path.dirname(OUTBOX), exist_ok=True)
    with open(OUTBOX, "a", encoding="utf-8") as f:
        f.write(json.dumps({"text": text, "ts": time.time()}, ensure_ascii=False) + "\n")
    return True
