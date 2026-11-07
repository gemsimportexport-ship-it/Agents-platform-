"""wa-community :: wa_bridge — talk to the Baileys WhatsApp session via files.

We MUST NOT open a second WhatsApp client on the same auth session (it corrupts
the session — a hard-won lesson). So the Python agent never touches WhatsApp
directly. Instead it appends JSON commands to a shared file; the long-running
Baileys service (wa-capture) drains that file against its live socket and writes
one result line back per command. This bridge enqueues a command and blocks
until its matching result appears (or a timeout).

Command shapes (one JSON object per line in commands_file):
    {"id": "<uuid>", "op": "add",  "number": "9198...", "group_jid": "...@g.us"}
    {"id": "<uuid>", "op": "send", "number": "9198...", "text": "..."}

Result shapes (one per line in results_file):
    {"id": "<uuid>", "ok": true,  "op": "add",  "detail": "added"}
    {"id": "<uuid>", "ok": false, "op": "add",  "code": 403, "detail": "privacy"}
    {"id": "<uuid>", "ok": true,  "op": "send", "detail": "sent"}
"""
import json
import os
import time
import uuid


class WaBridge:
    def __init__(self, commands_file, results_file, wait_secs=120, logger=None):
        self.commands_file = commands_file
        self.results_file = results_file
        self.wait_secs = wait_secs
        self.log = logger
        os.makedirs(os.path.dirname(commands_file), exist_ok=True)
        open(self.commands_file, "a").close()
        open(self.results_file, "a").close()

    def _enqueue(self, cmd):
        with open(self.commands_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(cmd, ensure_ascii=False) + "\n")

    def _await_result(self, cmd_id):
        """Poll results_file for the line whose id matches. Returns dict or timeout dict."""
        deadline = time.time() + self.wait_secs
        while time.time() < deadline:
            try:
                with open(self.results_file, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            r = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if r.get("id") == cmd_id:
                            return r
            except FileNotFoundError:
                pass
            time.sleep(2)
        return {"id": cmd_id, "ok": False, "timeout": True,
                "detail": "timeout waiting for Baileys result"}

    def add_to_community(self, number, group_jid):
        cmd = {"id": uuid.uuid4().hex, "op": "add", "number": number, "group_jid": group_jid}
        self._enqueue(cmd)
        return self._await_result(cmd["id"])

    def send_text(self, number, text):
        cmd = {"id": uuid.uuid4().hex, "op": "send", "number": number, "text": text}
        self._enqueue(cmd)
        return self._await_result(cmd["id"])

    def fetch_group_members(self, group_jid):
        """Read the Community group's LIVE member roster (READ-ONLY — sends
        nothing). Returns the Baileys result dict:
            {"ok": True, "op": "group-members", "numbers": ["9198..."], "lids": [...]}
        or a timeout/error dict with ok=False. Used to detect customers who
        joined via the invite link so follow-ups can stop immediately.
        """
        cmd = {"id": uuid.uuid4().hex, "op": "group-members", "group_jid": group_jid}
        self._enqueue(cmd)
        return self._await_result(cmd["id"])
