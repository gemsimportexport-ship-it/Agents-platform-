#!/usr/bin/env python3
"""One-shot helper: print every Telegram chat the bot currently sees via
getUpdates, as `title -> id`. Use it to find the CP AUTO UPDATE group's chat id.

Run on the VPS:
    cd C:\\agents\\agents\\cp-auto-update
    python tg_chats.py

If it prints STILL EMPTY: the bot's Telegram privacy mode hides normal group
messages. Either (a) promote the bot to admin in the CP AUTO UPDATE group and
send a message there, or (b) remove+re-add the bot (a status change emits a
my_chat_member update that privacy mode does NOT hide), then re-run this.
"""
import json
import os
import sys
import urllib.request

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from shared import config  # loads C:\agents\.env -> TELEGRAM_TOKEN

token = config.env("TELEGRAM_TOKEN")
if not token:
    print("NO TELEGRAM_TOKEN in environment / .env")
    sys.exit(1)

url = f"https://api.telegram.org/bot{token}/getUpdates"
data = json.loads(urllib.request.urlopen(url, timeout=30).read().decode())

seen = {}
for u in data.get("result", []):
    for key in ("message", "channel_post", "my_chat_member", "chat_member",
                "edited_message"):
        chat = (u.get(key) or {}).get("chat")
        if chat and chat.get("id") is not None:
            seen[chat["id"]] = chat.get("title") or chat.get("username") or "(private)"

if not seen:
    print("STILL EMPTY -- see the privacy-mode note at the top of this file.")
else:
    print(f"\n{len(seen)} chat(s) the bot can see:\n")
    for cid, title in sorted(seen.items(), key=lambda kv: str(kv[1])):
        print(f"  {title}  ->  {cid}")
    print("\nCopy the CP AUTO UPDATE group's id (looks like -100XXXXXXXXXX).")
