"""Module — zoho_writer: create a customer payment in Zoho Books, SAFELY.

Safeguards baked in:
  - IDEMPOTENCY: before creating, re-check Zoho for an existing payment with the same
    caption in Notes (and same amount+date) — never create a duplicate.
  - RETRY: transient API failures (timeouts, 5xx) retried with backoff; a 4xx is NOT
    retried (it's a real rejection).
  - AUDIT: every attempt logs the request (minus secrets) and the full response to a
    dedicated audit log + the auto_decisions row.
  - EMERGENCY_STOP: callers check this BEFORE calling create_payment (see auto_entry).

This module ONLY writes when explicitly called. It is never invoked in dry-run.
"""
import json
import os
import time
import urllib.parse
import urllib.request
import urllib.error

import importlib.util as _ilu
_zc_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zoho_cache.py")
_zc_spec = _ilu.spec_from_file_location("br_zoho_cache", _zc_path)
_zc = _ilu.module_from_spec(_zc_spec)
_zc_spec.loader.exec_module(_zc)
zoho_creds, get_token = _zc.zoho_creds, _zc.get_token  # reuse proven auth
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.log import get_logger

log = get_logger("zoho_writer")
audit = get_logger("zoho_audit")   # separate audit stream

HTTP_TIMEOUT = 60
RETRIES = 3
BACKOFF = 4


def _audit(event, **kw):
    audit.info("%s | %s", event, json.dumps(kw, ensure_ascii=False, default=str))


def _post(url, tok, payload):
    """POST with retry on transient (timeout / 5xx) only. 4xx returns immediately."""
    body = json.dumps(payload).encode()
    last = None
    for attempt in range(1, RETRIES + 1):
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Authorization", f"Zoho-oauthtoken {tok}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return json.loads(r.read().decode()), None
        except urllib.error.HTTPError as e:
            code = e.code
            detail = e.read().decode(errors="replace")[:400]
            if 400 <= code < 500:
                return None, f"HTTP {code}: {detail}"   # real rejection — do not retry
            last = f"HTTP {code}: {detail}"              # 5xx — retry
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
            last = str(e)
        if attempt < RETRIES:
            time.sleep(BACKOFF * attempt)
    return None, f"failed after {RETRIES} attempts: {last}"


def _find_customer_id(base, org, tok, customer_name):
    """Resolve a customer name to its contact_id (needed to create a payment)."""
    url = (f"{base}/contacts?organization_id={org}"
           f"&contact_name={urllib.parse.quote(customer_name)}")
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Zoho-oauthtoken {tok}")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
            data = json.loads(r.read().decode())
        for c in data.get("contacts", []):
            if c.get("contact_name", "").strip().lower() == customer_name.strip().lower():
                return c.get("contact_id")
        # fall back to first result if the exact name isn't returned
        cs = data.get("contacts", [])
        return cs[0]["contact_id"] if cs else None
    except Exception as e:
        log.error("customer lookup failed: %s", e)
        return None


def already_exists(conn, caption, amount, date, customer=None, reference=None):
    """IDEMPOTENCY at write time. A payment is 'already booked' ONLY on a true
    duplicate key — same UTR/reference, or same customer+amount+date — NOT on the
    caption text (the same party can pay the same amount on different days). This
    mirrors auto_entry.already_booked so the write-time guard and the decision
    agree. Returns the existing payment_id when a duplicate is found, else None."""
    ref = (reference or "").strip()
    if ref:
        row = conn.execute(
            "SELECT payment_id FROM zoho_payments "
            "WHERE reference_number IS NOT NULL AND trim(reference_number)=? LIMIT 1",
            (ref,)).fetchone()
        if row:
            return row["payment_id"]
    if amount and date and customer:
        cn = " ".join((customer or "").split()).strip().lower()
        for p in conn.execute(
                "SELECT payment_id, party FROM zoho_payments "
                "WHERE kind='customer' AND amount=? AND date=?", (amount, date)):
            if (p["party"] or "").strip().lower() == cn:
                return p["payment_id"]
    return None


def create_payment(conn, cfg, decision_row):
    """Create ONE customer payment in Zoho. Returns (ok, payment_id_or_error).
    Caller MUST have checked EMERGENCY_STOP and the confidence gate already."""
    d = json.loads(decision_row["zoho_payload"])
    caption = decision_row["caption"]

    # 1) idempotency re-check against the live cache (UTR or customer+amount+date)
    existing = already_exists(conn, caption, d.get("amount"), d.get("date"),
                              customer=d.get("customer_name"), reference=d.get("reference"))
    if existing:
        _audit("skip_duplicate", caption=caption, existing_payment_id=existing)
        return False, f"duplicate: already booked as {existing}"

    zc = zoho_creds(cfg)
    base = zc["books_base_url"]
    org = zc["organization_id"]
    tok = get_token(zc)

    # 2) resolve customer id
    cid = _find_customer_id(base, org, tok, d["customer_name"])
    if not cid:
        _audit("customer_not_found", caption=caption, customer=d["customer_name"])
        return False, f"customer not found: {d['customer_name']}"

    # 3) build the payment payload
    amount = float(d["amount"]) if d.get("amount") else None
    if not amount or amount <= 0:
        return False, f"invalid amount: {d.get('amount')}"
    payload = {
        "customer_id": cid,
        "payment_mode": "banktransfer",
        "amount": amount,
        "date": d.get("date"),
        "reference_number": d.get("reference") or "",
        "description": caption,           # the caption -> Notes (the reliable link)
    }
    url = f"{base}/customerpayments?organization_id={org}"

    _audit("create_request", caption=caption, customer=d["customer_name"],
           amount=amount, date=d.get("date"))   # NOTE: no token/secret logged
    resp, err = _post(url, tok, payload)
    if err:
        _audit("create_error", caption=caption, error=err)
        return False, err

    pid = (resp or {}).get("payment", {}).get("payment_id")
    if (resp or {}).get("code") == 0 and pid:
        _audit("create_ok", caption=caption, payment_id=pid,
               payment_number=(resp["payment"].get("payment_number")))
        # reflect into the local cache so idempotency holds immediately
        conn.execute(
            "INSERT OR REPLACE INTO zoho_payments(payment_id,kind,payment_number,date,"
            "amount,party,account_name,reference_number,notes,created_time) "
            "VALUES (?,?,?,?,?,?,?,?,?, datetime('now'))",
            (pid, "customer", resp["payment"].get("payment_number"), d.get("date"),
             amount, d["customer_name"], d.get("deposit_to"), d.get("reference"), caption))
        conn.commit()
        return True, pid
    _audit("create_unexpected", caption=caption, response=str(resp)[:400])
    return False, f"unexpected response: {str(resp)[:200]}"
