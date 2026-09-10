"""Link receipts to their caption cluster (via attachment filename in messages),
then attach OCR amount/utr/date onto the matching record so the verifier and
dashboard can show image + caption + Zoho match together.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load
from core.db import init_db
from core.log import get_logger

log = get_logger("link")


def link(conn):
    cur = conn.cursor()
    # for each cluster, find its attachment files and the best receipt row
    rows = conn.execute(
        "SELECT cluster_id, attachment_file FROM messages "
        "WHERE attachment_file IS NOT NULL AND cluster_id IS NOT NULL").fetchall()
    updated = 0
    for r in rows:
        rec = conn.execute("SELECT id FROM records WHERE cluster_id=?",
                           (r["cluster_id"],)).fetchone()
        if not rec:
            continue
        rc = conn.execute("SELECT amount, utr, rcpt_date FROM receipts WHERE file=?",
                          (r["attachment_file"],)).fetchone()
        if not rc:
            continue
        # only fill blanks (don't overwrite a caption-derived value)
        cur.execute(
            "UPDATE records SET amount=COALESCE(amount, ?), utr=COALESCE(utr, ?), "
            "rcpt_date=COALESCE(rcpt_date, ?) WHERE id=?",
            (rc["amount"], rc["utr"], rc["rcpt_date"], rec["id"]))
        updated += cur.rowcount
    conn.commit()
    log.info("Linked OCR fields onto %d records", updated)
    return updated


if __name__ == "__main__":
    cfg = load()
    conn = init_db(cfg.path("database"))
    n = link(conn)
    print("records enriched with OCR:", n)
    filled = conn.execute("SELECT COUNT(*) FROM records WHERE utr IS NOT NULL").fetchone()[0]
    print("records now having a UTR:", filled)
