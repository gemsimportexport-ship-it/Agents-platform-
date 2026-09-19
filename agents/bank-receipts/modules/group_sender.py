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

OUTBOX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "data", "outbox.jsonl")
CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "config.json")


def _posts_paused():
    """Read pause_group_posts straight from config.json so a config edit takes
    effect on the very next run with no restart. Fails safe: if the flag can't be
    read, do NOT pause (preserves prior behaviour)."""
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return bool(json.load(f).get("auto_entry", {}).get("pause_group_posts", False))
    except Exception:
        return False


def queue_message(text):
    if _posts_paused():
        return False  # group posting is paused — decision is still recorded in the DB
    os.makedirs(os.path.dirname(OUTBOX), exist_ok=True)
    with open(OUTBOX, "a", encoding="utf-8") as f:
        f.write(json.dumps({"text": text, "ts": time.time()}, ensure_ascii=False) + "\n")
    return True
