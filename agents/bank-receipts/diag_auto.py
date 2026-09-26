r"""Show the auto-entry decisions (dry-run drafts). Writes nothing.
Run:  .\.venv\Scripts\python.exe agents\bank-receipts\diag_auto.py
"""
import os
import json
import sqlite3

AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(AGENT_DIR, "data", "bank_receipts.db")
c = sqlite3.connect(DB)
c.row_factory = sqlite3.Row

print("=== records ===")
for r in c.execute("SELECT status, COUNT(*) n FROM records GROUP BY status"):
    print(" ", r["status"], r["n"])

print("\n=== auto_entry decisions ===")
rows = c.execute("SELECT decision, COUNT(*) n FROM auto_decisions GROUP BY decision").fetchall()
for r in rows:
    print(" ", r["decision"], r["n"])
if not rows:
    print("  (none)")

print("\n=== AUTO_CREATE drafts (would create + reply AUTO DONE) ===")
for r in c.execute("SELECT caption, customer_match, confidence, zoho_payload "
                   "FROM auto_decisions WHERE decision='AUTO_CREATE' LIMIT 10"):
    route = ""
    amount = None
    try:
        pl = json.loads(r["zoho_payload"] or "{}")
        route = pl.get("route_label") or ""
        amount = pl.get("amount")
    except Exception:
        pass
    amt = ("Rs%s" % amount) if amount is not None else "amount=?"
    line = "  '%s' -> %s (%.2f)  [%s]" % (r["caption"], r["customer_match"], r["confidence"], amt)
    if route:
        line += "   [%s]" % route
    print(line)

print("\n=== ASK_GROUP drafts (would ask in group) ===")
for r in c.execute("SELECT caption, candidates, confidence FROM auto_decisions "
                   "WHERE decision='ASK_GROUP' LIMIT 10"):
    print("  '%s' (%.2f) %s" % (r["caption"], r["confidence"], r["candidates"]))
