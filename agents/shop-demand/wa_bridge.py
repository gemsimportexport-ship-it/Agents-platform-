"""shop-demand :: wa_bridge — talk to the Baileys WhatsApp session via files.

We MUST NOT open a second WhatsApp client on the same auth session (it corrupts
the session — a hard-won lesson). So this Python agent never touches WhatsApp
directly. It appends ONE JSON command to a shared file; the long-running Baileys
service (wa-capture) drains that file against its live socket and writes a result
line back. This bridge enqueues a command and blocks until its matching result
appears (or a timeout).

The shop-demand agent only ever sends ONE message per run — the consolidated
SHOP DEMAND list — to a GROUP, so the only op it needs is `send-group`.

Command shapes (one JSON object per line in commands_file):
    {"id": "<uuid>", "op": "send-group", "group_jid": "...@g.us", "text": "..."}
    {"id": "<uuid>", "op": "list"}          # one-time, to discover the group JID

Result shapes (one per line in results_file):
    {"id": "<uuid>", "ok": true,  "op": "send-group", "detail": "sent"}
    {"id": "<uuid>", "ok": false, "op": "send-group", "detail": "..."}
    {"id": "<uuid>", "ok": true,  "op": "list", "groups": [ {jid, subject, ...}, ... ]}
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

    def send_group(self, group_jid, text):
        """Post one text message to a WhatsApp group by its JID (…@g.us)."""
        cmd = {"id": uuid.uuid4().hex, "op": "send-group",
               "group_jid": group_jid, "text": text}
        self._enqueue(cmd)
        return self._await_result(cmd["id"])

    def list_groups(self):
        """One-time discovery: dump every group the account is in (jid + subject)."""
        cmd = {"id": uuid.uuid4().hex, "op": "list"}
        self._enqueue(cmd)
        return self._await_result(cmd["id"])
