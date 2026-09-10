"""Module 8b — Daily summary. Computes the day's totals and delivers to the
existing Telegram router (reused, non-fatal if the platform is down).

Metrics: total payments, total amount, duplicate UTRs, pending verifications,
OCR failures, manual corrections.
"""
import os
import sys
import json
import urllib.request
import urllib.error
import sqlite3
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load
from core.log import get_logger

log = get_logger("summary")


def _conn(cfg):
    c = sqlite3.connect(cfg.path("database"))
    c.row_factory = sqlite3.Row
    return c


def build_summary(cfg, day=None):
    """day = 'YYYY-MM-DD' filter on zoho payment date; None = whole dataset totals."""
    c = _conn(cfg)

    def one(sql, a=()):
        return c.execute(sql, a).fetchone()[0]

    where = " WHERE date = ?" if day else ""
    args = (day,) if day else ()
    total_pay = one(f"SELECT COUNT(*) FROM zoho_payments{where}", args)
    total_amt = one(f"SELECT COALESCE(SUM(amount),0) FROM zoho_payments{where}", args) or 0
    dup_utr = one("SELECT COUNT(*) FROM flags WHERE flag_type='dup_utr'")
    similar = one("SELECT COUNT(*) FROM flags WHERE flag_type='similar_payment'")
    pending = one("SELECT COUNT(*) FROM records WHERE status='pending'")
    thr = cfg.get("thresholds", "ocr_min_confidence", default=0.55)
    ocr_fail = one("SELECT COUNT(*) FROM receipts WHERE ocr_confidence < ?", (thr,))
    corrections = one("SELECT COUNT(*) FROM corrections")
    c.close()

    label = day if day else "All-time"
    lines = [
        "🧾 BANK RECEIPTS — Daily Summary",
        f"({label})",
        "",
        f"Total payments: {total_pay}",
        f"Total amount: ₹{total_amt:,.0f}",
        "",
        f"⚠ Duplicate UTRs: {dup_utr}",
        f"⚠ Similar payments: {similar}",
        f"⏳ Pending verification: {pending}",
        f"🔍 OCR low-confidence: {ocr_fail}",
        f"✏ Manual corrections: {corrections}",
        "",
        "Review: http://127.0.0.1:4200",
    ]
    return "\n".join(lines)


def deliver(cfg, text):
    router = cfg.get("notifications", "router_url", default="http://127.0.0.1:4100")
    group = cfg.get("notifications", "group", default="cp-auto-update")
    payload = json.dumps({"group": group, "message": text}).encode()
    try:
        req = urllib.request.Request(router.rstrip("/") + "/send", data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:
            log.info("summary delivered via router: %s", resp.status)
            return True, resp.status
    except urllib.error.URLError as e:
        log.warning("router unreachable (%s); summary NOT sent. Start the platform.", e)
        return False, str(e)
    except Exception as e:
        log.warning("summary delivery skipped (non-fatal): %s", e)
        return False, str(e)


if __name__ == "__main__":
    cfg = load()
    day = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] != "--send" else None
    text = build_summary(cfg, day)
    print(text)
    if "--send" in sys.argv:
        ok, info = deliver(cfg, text)
        print("\n[delivery]", "sent" if ok else f"not sent ({info})")
