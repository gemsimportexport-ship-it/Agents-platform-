"""Module 4b — Verifier. Match each parsed record to Zoho payment(s).

Match strategy (best first):
  1. NOTES EXACT   : record.caption_raw == zoho_payments.notes  (the proven link)
  2. NOTES NORMALIZED: whitespace/case-insensitive notes equality
  3. UTR           : record.utr == zoho.reference_number (needs OCR; wired for later)
  4. AMOUNT+DATE+PARTY (fuzzy)

Completeness by caption_type:
  - passthrough (BANK JOURNAL): expect BOTH a customer-IN and a vendor-OUT leg.
    Missing the OUT leg -> flag 'passthrough_missing_leg'.
  - bank / transfer: expect ONE customer payment leg.

Outcomes written to records.status: matched | pending | flagged.
Flags: not_in_zoho, passthrough_missing_leg, caption_bank_mismatch.
"""
import os
import re
import sys
from difflib import SequenceMatcher

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load
from core.db import init_db
from core.log import get_logger

log = get_logger("verify")


def _norm(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _party_norm(s):
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower()).strip()


def load_zoho(conn):
    cust = conn.execute("SELECT * FROM zoho_payments WHERE kind='customer'").fetchall()
    vend = conn.execute("SELECT * FROM zoho_payments WHERE kind='vendor'").fetchall()
    return cust, vend


def find_customer_leg(rec, cust, notes_index):
    cap = _norm(rec["caption_raw"])
    # 1 & 2: notes exact / normalized
    hit = notes_index.get(cap)
    if hit:
        return hit, "notes_exact", 1.0
    # 4: amount+date+party fuzzy (only if we have amount/date from OCR later)
    if rec["amount"] and rec["rcpt_date"]:
        best, bestscore = None, 0.0
        pnorm = _party_norm(rec["party_from"])
        for p in cust:
            if p["amount"] == rec["amount"] and p["date"] == rec["rcpt_date"]:
                s = SequenceMatcher(None, pnorm, _party_norm(p["party"])).ratio()
                if s > bestscore:
                    best, bestscore = p, s
        if best and bestscore >= 0.6:
            return best, "amount_date_party", bestscore
    return None, None, 0.0


def find_vendor_leg(cust_leg, vend):
    """For a passthrough: the paired vendor-OUT with same amount+date."""
    cands = [v for v in vend if v["amount"] == cust_leg["amount"]
             and v["date"] == cust_leg["date"]]
    if len(cands) == 1:
        return cands[0], 1.0
    if len(cands) > 1:
        return cands[0], 0.5  # ambiguous — flag for review
    return None, 0.0


def verify(conn, cfg):
    cust, vend = load_zoho(conn)
    passthrough = set(n.upper() for n in (cfg.get("passthrough_accounts", "names") or []))
    notes_index = {}
    for p in cust:
        n = _norm(p["notes"])
        if n:
            notes_index.setdefault(n, p)

    cur = conn.cursor()
    cur.execute("DELETE FROM matches")
    cur.execute("DELETE FROM flags")

    stats = {"matched": 0, "pending": 0, "flagged": 0}
    recs = conn.execute("SELECT * FROM records ORDER BY id").fetchall()

    for rec in recs:
        cust_leg, method, score = find_customer_leg(rec, cust, notes_index)
        if not cust_leg:
            cur.execute("UPDATE records SET status='pending' WHERE id=?", (rec["id"],))
            cur.execute("INSERT INTO flags(record_id,flag_type,severity,detail)"
                        " VALUES (?,?,?,?)",
                        (rec["id"], "not_in_zoho", "info",
                         "no Zoho payment matched this caption yet"))
            stats["pending"] += 1
            continue

        cur.execute("INSERT INTO matches(record_id,zoho_payment_id,leg,match_method,score)"
                    " VALUES (?,?,?,?,?)",
                    (rec["id"], cust_leg["payment_id"], "in", method, score))

        status = "matched"
        acct_up = (cust_leg["account_name"] or "").upper()

        # passthrough completeness: need the vendor OUT leg
        if rec["caption_type"] == "passthrough" or acct_up in passthrough:
            vleg, vscore = find_vendor_leg(cust_leg, vend)
            if vleg:
                cur.execute("INSERT INTO matches(record_id,zoho_payment_id,leg,match_method,score)"
                            " VALUES (?,?,?,?,?)",
                            (rec["id"], vleg["payment_id"], "out",
                             "amount_date" + ("" if vscore == 1.0 else "_ambiguous"), vscore))
                if vscore < 1.0:
                    cur.execute("INSERT INTO flags(record_id,flag_type,severity,detail)"
                                " VALUES (?,?,?,?)",
                                (rec["id"], "passthrough_ambiguous_leg", "warn",
                                 "multiple vendor payments share this amount+date"))
                    status = "flagged"
            else:
                cur.execute("INSERT INTO flags(record_id,flag_type,severity,detail)"
                            " VALUES (?,?,?,?)",
                            (rec["id"], "passthrough_missing_leg", "warn",
                             "customer-IN booked to BANK JOURNAL but no vendor-OUT leg found"))
                status = "flagged"

        # caption bank vs actual deposit mismatch (info-level, learned from Phase 1)
        target = (rec["target_raw"] or "")
        banks = {k: v for k, v in (cfg.get("bank_accounts") or {}).items()
                 if not k.startswith("_")}
        if rec["caption_type"] == "bank" and target in banks:
            expected = banks[target].upper()
            if acct_up and acct_up != expected:
                cur.execute("INSERT INTO flags(record_id,flag_type,severity,detail)"
                            " VALUES (?,?,?,?)",
                            (rec["id"], "caption_bank_mismatch", "info",
                             f"caption said {banks[target]} but booked to {cust_leg['account_name']}"))

        cur.execute("UPDATE records SET status=? WHERE id=?", (status, rec["id"]))
        stats[status] = stats.get(status, 0) + 1

    conn.commit()
    log.info("Verify done: %s", stats)
    return stats


if __name__ == "__main__":
    cfg = load()
    conn = init_db(cfg.path("database"))
    stats = verify(conn, cfg)
    print("verify stats:", stats)
    print()
    print("=== matched via notes (sample) ===")
    q = """SELECT r.caption_raw, z.party, z.amount, z.account_name, z.payment_number
           FROM matches m JOIN records r ON r.id=m.record_id
           JOIN zoho_payments z ON z.payment_id=m.zoho_payment_id
           WHERE m.leg='in' AND m.match_method='notes_exact' ORDER BY r.id DESC LIMIT 10"""
    for r in conn.execute(q):
        print("  %-34s -> %-24s Rs%-8s [%s] #%s" %
              (r["caption_raw"][:34], str(r["party"])[:24], r["amount"],
               r["account_name"], r["payment_number"]))
    print()
    print("=== flags by type ===")
    for r in conn.execute("SELECT flag_type, COUNT(*) n FROM flags GROUP BY flag_type ORDER BY n DESC"):
        print("  %4d  %s" % (r["n"], r["flag_type"]))
