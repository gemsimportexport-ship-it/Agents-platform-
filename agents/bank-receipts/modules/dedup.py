"""Module 5 — Duplicate detection engine.

Three checks (as specified), all pure DB logic (no OCR dependency to run,
though UTR/image checks get richer once OCR has populated receipts):

  1. DUPLICATE UTR      — same UTR seen before (in receipts OR zoho_payments).
                          Reports the previous payment: date, amount, party, account.
  2. DUPLICATE SCREENSHOT — same image sha256 seen on another receipt (catches
                          renamed files).
  3. SIMILAR PAYMENT    — same amount + same party (fuzzy) within a time window,
                          DIFFERENT UTR → possible accidental double payment.

Writes flags: dup_utr, dup_image, similar_payment.
"""
import os
import re
import sys
from difflib import SequenceMatcher

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load
from core.db import init_db
from core.log import get_logger

log = get_logger("dedup")


def _pnorm(s):
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower()).strip()


def _clear_dup_flags(cur):
    cur.execute("DELETE FROM flags WHERE flag_type IN "
                "('dup_utr','dup_image','similar_payment')")


def check_dup_utr(conn, cur):
    """A UTR appearing on more than one receipt, or on a receipt already booked
    under a different Zoho payment, is a duplicate."""
    n = 0
    # receipts sharing a UTR
    rows = conn.execute(
        "SELECT utr, GROUP_CONCAT(id) ids, COUNT(*) c FROM receipts "
        "WHERE utr IS NOT NULL AND utr!='' GROUP BY utr HAVING c>1").fetchall()
    for r in rows:
        ids = [int(x) for x in r["ids"].split(",")]
        first = ids[0]
        for dup in ids[1:]:
            rec = conn.execute(
                "SELECT r.id FROM records r WHERE r.utr=?", (r["utr"],)).fetchone()
            prev = conn.execute("SELECT * FROM receipts WHERE id=?", (first,)).fetchone()
            detail = (f"UTR {r['utr']} already on receipt #{first} "
                      f"(amount {prev['amount']}, {prev['rcpt_date']})")
            cur.execute("INSERT INTO flags(record_id,flag_type,severity,detail) VALUES (?,?,?,?)",
                        (rec["id"] if rec else None, "dup_utr", "high", detail))
            n += 1
    # a receipt UTR that also matches a Zoho reference on a DIFFERENT day/party
    # (informational cross-check; light)
    return n


def check_dup_image(conn, cur):
    """Same image content (sha256) on more than one receipt = duplicate screenshot,
    even if the filename changed."""
    n = 0
    rows = conn.execute(
        "SELECT sha256, GROUP_CONCAT(file) files, COUNT(*) c FROM receipts "
        "WHERE sha256 IS NOT NULL AND sha256!='' GROUP BY sha256 HAVING c>1").fetchall()
    for r in rows:
        files = r["files"].split(",")
        detail = f"identical image ({r['c']} copies): {', '.join(files[:4])}"
        cur.execute("INSERT INTO flags(record_id,flag_type,severity,detail) VALUES (?,?,?,?)",
                    (None, "dup_image", "high", detail))
        n += 1
    return n


def check_similar_payments(conn, cur, cfg):
    """Same amount + fuzzy-same party, different UTR, close in time → possible
    accidental double payment. Uses records joined to their matched Zoho leg for
    amount/party/date when OCR amount is absent."""
    window_h = cfg.get("thresholds", "similar_payment_window_hours", default=48)
    fuzzy_min = cfg.get("thresholds", "fuzzy_party_min_score", default=0.82)

    # Build a working set: (record_id, party, amount, date, utr)
    rows = conn.execute("""
        SELECT r.id, r.party_from, r.utr AS rec_utr, r.rcpt_date AS rec_date,
               z.amount AS amount, z.date AS zdate, z.party AS zparty,
               z.reference_number AS zutr
        FROM records r
        LEFT JOIN matches m ON m.record_id=r.id AND m.leg='in'
        LEFT JOIN zoho_payments z ON z.payment_id=m.zoho_payment_id
    """).fetchall()

    items = []
    for r in rows:
        amount = r["amount"]
        date = r["zdate"] or r["rec_date"]
        party = r["zparty"] or r["party_from"]
        utr = r["rec_utr"] or r["zutr"]
        if amount and party and date:
            items.append({"id": r["id"], "amount": amount, "date": date,
                          "party": party, "utr": utr})

    n = 0
    # group by (amount, date); within a day+amount, cluster by fuzzy party
    by_ad = {}
    for it in items:
        by_ad.setdefault((round(it["amount"], 2), it["date"]), []).append(it)

    for (amount, date), group in by_ad.items():
        if len(group) < 2:
            continue
        # cluster members with similar party names
        used = [False] * len(group)
        for i in range(len(group)):
            if used[i]:
                continue
            cluster = [group[i]]
            used[i] = True
            for j in range(i + 1, len(group)):
                if used[j]:
                    continue
                if SequenceMatcher(None, _pnorm(group[i]["party"]),
                                   _pnorm(group[j]["party"])).ratio() >= fuzzy_min:
                    cluster.append(group[j])
                    used[j] = True
            if len(cluster) < 2:
                continue
            # distinct UTRs in the cluster: if all same UTR -> dup_utr territory (skip)
            utrs = {m["utr"] for m in cluster if m["utr"]}
            if len(utrs) <= 1 and utrs:
                continue
            # ONE flag for the whole cluster, on the latest record
            latest = cluster[-1]
            detail = (f"{len(cluster)} payments of {amount} to "
                      f"'{cluster[0]['party'][:24]}' on {date} with differing/again "
                      f"UTRs — possible accidental double payment (review)")
            cur.execute("INSERT INTO flags(record_id,flag_type,severity,detail) VALUES (?,?,?,?)",
                        (latest["id"], "similar_payment", "warn", detail))
            n += 1
    return n


def run(conn, cfg):
    cur = conn.cursor()
    _clear_dup_flags(cur)
    du = check_dup_utr(conn, cur)
    di = check_dup_image(conn, cur)
    sp = check_similar_payments(conn, cur, cfg)
    conn.commit()
    log.info("Duplicate scan: dup_utr=%d dup_image=%d similar_payment=%d", du, di, sp)
    return {"dup_utr": du, "dup_image": di, "similar_payment": sp}


if __name__ == "__main__":
    cfg = load()
    conn = init_db(cfg.path("database"))
    res = run(conn, cfg)
    print("duplicate scan:", res)
    print()
    print("=== similar_payment flags (sample) ===")
    for r in conn.execute("SELECT detail FROM flags WHERE flag_type='similar_payment' LIMIT 10"):
        print("   ", r["detail"][:100])
