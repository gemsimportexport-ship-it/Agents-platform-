"""Module 8a — Search across the whole dataset.

Searches records + receipts + zoho_payments by one query string, matching:
UTR, customer/vendor/party, amount, date, bank, payment number, account.
Returns a unified result list for the dashboard and CLI.
"""
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load


def _conn(cfg):
    c = sqlite3.connect(cfg.path("database"))
    c.row_factory = sqlite3.Row
    return c


def search(cfg, term):
    term = (term or "").strip()
    if not term:
        return []
    c = _conn(cfg)
    like = f"%{term}%"
    results = []

    # numeric term -> also match amount exactly
    amt = None
    if re.fullmatch(r"\d+(\.\d+)?", term):
        amt = float(term)

    # 1) Zoho payments (the booked truth)
    z = c.execute(
        "SELECT kind,payment_number,date,amount,party,account_name,reference_number,notes "
        "FROM zoho_payments WHERE party LIKE ? OR reference_number LIKE ? OR notes LIKE ? "
        "OR payment_number LIKE ? OR account_name LIKE ? OR amount = ? LIMIT 60",
        (like, like, like, like, like, amt if amt is not None else -1)).fetchall()
    for r in z:
        results.append({"source": "zoho", "kind": r["kind"], "ref": r["payment_number"],
                        "date": r["date"], "amount": r["amount"], "party": r["party"],
                        "account": r["account_name"], "utr": r["reference_number"],
                        "notes": r["notes"]})

    # 2) Receipts (OCR)
    rc = c.execute(
        "SELECT file,app,amount,utr,txn_id,rcpt_date,bank FROM receipts "
        "WHERE utr LIKE ? OR txn_id LIKE ? OR bank LIKE ? OR file LIKE ? "
        "OR amount = ? LIMIT 60",
        (like, like, like, like, amt if amt is not None else -1)).fetchall()
    for r in rc:
        results.append({"source": "receipt", "kind": "screenshot", "ref": r["file"],
                        "date": r["rcpt_date"], "amount": r["amount"], "party": r["app"],
                        "account": r["bank"], "utr": r["utr"] or r["txn_id"], "notes": ""})

    # 3) Records (captions)
    rec = c.execute(
        "SELECT caption_raw,party_from,target_raw,caption_type,amount,utr,rcpt_date,status "
        "FROM records WHERE caption_raw LIKE ? OR party_from LIKE ? OR target_raw LIKE ? "
        "OR utr LIKE ? OR amount = ? LIMIT 60",
        (like, like, like, like, amt if amt is not None else -1)).fetchall()
    for r in rec:
        results.append({"source": "caption", "kind": r["caption_type"], "ref": r["status"],
                        "date": r["rcpt_date"], "amount": r["amount"],
                        "party": r["party_from"], "account": r["target_raw"],
                        "utr": r["utr"], "notes": r["caption_raw"]})
    c.close()
    return results


if __name__ == "__main__":
    cfg = load()
    term = " ".join(sys.argv[1:]) or "13049"
    res = search(cfg, term)
    print(f"search '{term}': {len(res)} results")
    for r in res[:20]:
        print("  [%-8s %-10s] %s Rs%-8s %s utr=%s" %
              (r["source"], str(r["kind"])[:10], r["date"], r["amount"],
               str(r["party"])[:22], r["utr"]))
