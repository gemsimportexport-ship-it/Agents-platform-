"""Module — OCR receipts with Apple Vision, extract fields, store in `receipts`.

Runs the Swift Vision helper in SMALL BATCHES (memory-safe). For each image:
  - sha256 (duplicate-screenshot detection, even if renamed)
  - amount, utr, txn_id, date, time, bank, paid_to  (proven Phase-1 extractor)
  - app (PhonePe/GPay/Paytm/bank) and a simple confidence score
Idempotent: an image already in `receipts` is skipped unless --force.
"""
import hashlib
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load
from core.db import init_db
from core.log import get_logger

log = get_logger("ocr")
OCR_SWIFT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ocr", "ocr.swift")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_vision(paths):
    """OCR a batch via the pluggable engine (Apple Vision on macOS, Windows.Media.Ocr
    on Windows). Returns {path: ocr_text}. Engine auto-selected by platform.

    Google Vision FALLBACK: if the on-device engine reads NO amount from a receipt
    (Windows.Media.Ocr drops the right-aligned rupee amount), and ocr.vision_fallback
    is on with a valid ocr.vision_key, re-OCR that one image with Google Vision and
    APPEND its text. Cloud OCR runs only on the misses, so cost/quota stays tiny.
    """
    import os as _os
    import sys as _sys
    ocr_dir = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "ocr")
    if ocr_dir not in _sys.path:
        _sys.path.insert(0, ocr_dir)
    import importlib.util
    spec = importlib.util.spec_from_file_location("ocr_engine", _os.path.join(ocr_dir, "ocr_engine.py"))
    engine = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(engine)

    cfg = load()
    vision_fallback = bool(cfg.get("ocr", "vision_fallback", default=False))
    vision_key = cfg.get("ocr", "vision_key", default="") or ""
    # Resolve a relative key path against the bank-receipts dir.
    if vision_key and not _os.path.isabs(vision_key):
        vision_key = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), vision_key)

    blocks = {}
    for p in paths:
        try:
            lines = engine.recognize(p, engine="auto")
            text = "\n".join(lines)
        except Exception as e:
            log.error("OCR failed for %s: %s", _os.path.basename(p), e)
            text = ""
        # Fallback to Google Vision only when on-device OCR found no amount.
        if vision_fallback and vision_key and not _text_has_amount(text, cfg):
            try:
                vlines = engine.recognize(p, engine="google_vision", vision_key=vision_key)
                vtext = "\n".join(vlines)
                if vtext.strip():
                    log.info("Google Vision fallback used for %s", _os.path.basename(p))
                    # Append Vision text so a later amount parse can find the rupee amount,
                    # while keeping the on-device text (UTR/date/name already read fine).
                    text = (text + "\n" + vtext).strip() if text.strip() else vtext
            except Exception as e:
                log.error("Google Vision fallback failed for %s: %s", _os.path.basename(p), e)
        blocks[p] = text
    return blocks


def _text_has_amount(text, cfg):
    """True if the OCR text contains a plausible rupee amount (same detection the
    field parser uses, minus the ID-masking — a cheap 'did we read an amount?' gate)."""
    if not text or not text.strip():
        return False
    max_amt = cfg.get("thresholds", "max_receipt_amount", default=5000000)
    for m in re.finditer(r"(?:[\u00b7\u20b9R7*]|Rs\.?)\s?([0-9]{1,3}(?:,[0-9]{2,3})+|[0-9]{2,6})", text):
        raw = m.group(1)
        try:
            val = int(raw.replace(",", ""))
        except ValueError:
            continue
        if 0 < val <= max_amt:
            return True
    return False


def detect_app(T):
    t = T.lower()
    if "phonepe" in t or "phon.pe" in t:
        return "PhonePe"
    if "google pay" in t or "gpay" in t or "@ok" in t:
        return "GPay"
    if "paytm" in t:
        return "Paytm"
    if "bhim" in t:
        return "BHIM"
    return "bank/other"


_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "june": 6,
           "jul": 7, "july": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10,
           "nov": 11, "dec": 12}


def _norm_date(day, mon, year):
    m = _MONTHS.get(mon.lower()[:4]) or _MONTHS.get(mon.lower()[:3])
    if not m:
        return None
    try:
        return "%s-%02d-%02d" % (year, m, int(day))
    except (ValueError, TypeError):
        return None


def parse_fields(fname, T, cfg):
    out = {"file": fname, "ocr_text": T}
    m = re.search(r"UTR[:\s]*([0-9]{10,14})", T, re.I)
    out["utr"] = m.group(1) if m else None
    m = re.search(r"\b(T\d{18,25})\b", T)
    out["txn_id"] = m.group(1) if m else None

    # amount: comma-grouped or <=6 digit, sign rendered as . · ₹ R 7 *
    # First mask out ID/reference lines (UPI/transaction/CRED/Ref/UPI ID/account)
    # so their long digit runs can never be read as an amount. This is what let a
    # UPI transaction ID like "697996609859" surface "996609" as a bogus amount.
    T_amt = re.sub(
        r"(?im)^.*\b(?:UPI(?:\s+transaction)?\s*ID|transaction\s*ID|CRED\s*transaction\s*ID|"
        r"txn\s*id|ref(?:erence)?\s*(?:no|number|id)?|UTR|account|a/c)\b.*$",
        " ", T)
    # Also drop any standalone run of 7+ digits (phone / account / txn id — never an amount)
    T_amt = re.sub(r"\d{7,}", " ", T_amt)

    max_amt = cfg.get("thresholds", "max_receipt_amount", default=5000000)
    cands = []
    for m in re.finditer(r"(?:[\u00b7\u20b9R7*]|Rs\.?)\s?([0-9]{1,3}(?:,[0-9]{2,3})+|[0-9]{2,6})", T_amt):
        raw = m.group(1)
        # '7' as a rupee-sign is only valid when it is NOT part of a longer digit run:
        # reject a match whose preceding char is also a digit (e.g. inside "7996609").
        if m.start() > 0 and T_amt[m.start()] == "7" and m.start() >= 1 and T_amt[m.start() - 1].isdigit():
            continue
        val = int(raw.replace(",", ""))
        if val <= 0 or val > max_amt:
            continue
        if "," in raw or val <= 999999:
            cands.append((val, "," in raw))
    # Cloud-OCR (Google Vision) fallback: the rupee glyph and the amount can land on
    # SEPARATE, non-adjacent lines, and Vision sometimes reads the ₹ sign as Devanagari
    # '५' (U+096B). When no inline amount matched AND a rupee sign is present, scan ONLY
    # the region from the FIRST rupee sign to the end of the text (the amount sits at/after
    # the sign on these layouts), after stripping date/time tokens so 2026/dd/mm/HH:MM are
    # never read as an amount. Gated on a rupee sign so it never fires on amount-less text.
    # This recovers the '10' Windows OCR dropped on 8ekvf (sign and amount lines apart).
    if not cands:
        sign = re.search(r"[\u20b9\u096b]|Rs\.?", T_amt)
        if sign:
            region = T_amt[sign.start():]
            # remove full dates (26 Sep 2026), bare years, and clock times so they can't win
            region = re.sub(r"\d{1,2}\s+[A-Za-z]{3,9}\.?\s+20\d{2}", " ", region)
            region = re.sub(r"\b20\d{2}\b", " ", region)
            region = re.sub(r"\b\d{1,2}:\d{2}\b", " ", region)
            for m in re.finditer(r"(?<![\d,:])([0-9]{1,3}(?:,[0-9]{2,3})+|[0-9]{1,6})(?![\d,:])", region):
                raw = m.group(1)
                val = int(raw.replace(",", ""))
                if val <= 0 or val > max_amt:
                    continue
                cands.append((val, "," in raw))
    if cands:
        grouped = [v for v, g in cands if g]
        pool = grouped if grouped else [v for v, _ in cands]
        from collections import Counter
        out["amount"] = Counter(pool).most_common(1)[0][0]
    else:
        out["amount"] = None

    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})", T)
    out["rcpt_date"] = _norm_date(m.group(1), m.group(2), m.group(3)) if m else None
    m = re.search(r"(\d{1,2}:\d{2})\s*(?:[ap]\.?m\.?|[AP]M)", T, re.I)
    out["rcpt_time"] = m.group(1) if m else None
    m = re.search(r"Powered by\s*\n?.*?([A-Z][A-Z ]{2,20}BANK)", T, re.I | re.S)
    bank = m.group(1).strip() if m else None
    fixes = cfg.get("ocr", "bank_name_fixes") or {}
    if bank and bank in fixes:
        bank = fixes[bank]
    out["bank"] = bank
    m = re.search(r"Paid to\s*\n(?:[A-Z]{2}\s*\n)?([A-Z][A-Za-z0-9 &.]{2,40})", T)
    out["paid_to"] = m.group(1).strip() if m else None
    out["app"] = detect_app(T)

    # confidence: fraction of key fields present
    keys = [out["amount"], out["utr"] or out["txn_id"], out["rcpt_date"]]
    out["ocr_confidence"] = round(sum(1 for k in keys if k) / len(keys), 2)
    return out


def ocr_batch(conn, cfg, image_dir, limit=30, batch=10, force=False):
    imgs = sorted(f for f in os.listdir(image_dir) if f.lower().endswith(".jpg"))
    cur = conn.cursor()
    # skip only receipts that already have GOOD OCR text; re-process empty/failed ones
    done = set()
    if not force:
        done = {r["file"] for r in conn.execute(
            "SELECT file FROM receipts WHERE ocr_text IS NOT NULL AND length(ocr_text) > 5")}
    todo = [f for f in imgs if f not in done][:limit]
    processed = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        paths = [os.path.join(image_dir, f) for f in chunk]
        blocks = run_vision(paths)
        for path, text in blocks.items():
            fname = os.path.basename(path)
            fields = parse_fields(fname, text, cfg)
            cur.execute(
                "INSERT OR REPLACE INTO receipts(file,sha256,ocr_text,amount,utr,txn_id,"
                "paid_to,bank,rcpt_date,rcpt_time,ocr_confidence,app) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (fname, sha256(path), text, fields["amount"], fields["utr"], fields["txn_id"],
                 fields["paid_to"], fields["bank"], fields["rcpt_date"], fields["rcpt_time"],
                 fields["ocr_confidence"], fields["app"]))
            processed += 1
        conn.commit()
        log.info("OCR batch %d-%d done (%d receipts)", i + 1, i + len(chunk), processed)
    return processed, len(todo)


if __name__ == "__main__":
    cfg = load()
    conn = init_db(cfg.path("database"))
    image_dir = os.path.join(os.path.dirname(cfg.path("database")), "images")
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    n, total = ocr_batch(conn, cfg, image_dir, limit=limit)
    print(f"OCR processed {n} receipts")
    lowconf = conn.execute("SELECT COUNT(*) FROM receipts WHERE ocr_confidence < ?",
                           (cfg.get("thresholds", "ocr_min_confidence", default=0.55),)).fetchone()[0]
    print("low-confidence receipts:", lowconf)
    print("\n=== sample extracted receipts ===")
    for r in conn.execute("SELECT file,app,amount,utr,rcpt_date,bank,ocr_confidence "
                          "FROM receipts ORDER BY id DESC LIMIT 10"):
        print("  %s app=%-8s Rs%-8s utr=%-13s %s conf=%s" %
              (r["file"][:22], r["app"], r["amount"], r["utr"], r["rcpt_date"], r["ocr_confidence"]))
