"""wa-community :: zoho — fetch newly-billed customers from Zoho Books.

Reuses the CP Auto Update agent's OAuth app (refresh-token flow). Fetches
invoices created since the last run's high-water mark, dedupes to unique
customers, and resolves each customer's WhatsApp number per the spec:

  1. PREFERRED: a number in brackets inside the Display Name  ->  "SK Bhodapur (9893333071)"
  2. FALLBACK: the customer's Phone / Mobile field.

Stdlib only (matches zoho-cp-sync). Transient network errors are retried.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


class ZohoError(RuntimeError):
    pass


def load_credentials(cfg_path, env_fallback):
    """Load Zoho creds from the shared JSON file; fall back to platform env vars."""
    if cfg_path and os.path.isfile(cfg_path):
        with open(cfg_path, encoding="utf-8") as f:
            return json.load(f)
    # Env fallback (ZOHO_* in platform .env) — lets the VPS run without the file.
    e = env_fallback
    required = ["ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN", "ZOHO_ORG_ID"]
    if not all(e(k) for k in required):
        raise ZohoError(
            f"Zoho credentials not found at {cfg_path!r} and ZOHO_* env vars are incomplete."
        )
    return {
        "client_id": e("ZOHO_CLIENT_ID"),
        "client_secret": e("ZOHO_CLIENT_SECRET"),
        "refresh_token": e("ZOHO_REFRESH_TOKEN"),
        "organization_id": e("ZOHO_ORG_ID"),
        "accounts_domain": e("ZOHO_ACCOUNTS_DOMAIN", "https://accounts.zoho.com"),
        "books_base_url": e("ZOHO_BOOKS_BASE_URL", "https://www.zohoapis.com/books/v3"),
    }


class ZohoClient:
    def __init__(self, cfg, timeout=90, retries=4, backoff=5, logger=None):
        self.cfg = cfg
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.log = logger
        self.token = None

    def _logw(self, msg):
        if self.log:
            self.log.warning(msg)
        else:
            sys.stderr.write(msg + "\n")

    def _open(self, req, what):
        last = None
        for attempt in range(1, self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode())
            except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
                last = e
                if attempt < self.retries:
                    wait = self.backoff * attempt
                    self._logw(f"[zoho] {what} attempt {attempt}/{self.retries} failed ({e}); retry {wait}s")
                    time.sleep(wait)
        raise ZohoError(f"{what} failed after {self.retries} attempts: {last}")

    def refresh_token(self):
        body = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": self.cfg["refresh_token"],
            "client_id": self.cfg["client_id"],
            "client_secret": self.cfg["client_secret"],
        }).encode()
        req = urllib.request.Request(
            f"{self.cfg['accounts_domain']}/oauth/v2/token", data=body, method="POST")
        resp = self._open(req, "token")
        if "access_token" not in resp:
            raise ZohoError(f"Token refresh failed: {resp}")
        self.token = resp["access_token"]
        return self.token

    def _get(self, path_qs, what):
        url = f"{self.cfg['books_base_url']}/{path_qs}"
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Zoho-oauthtoken {self.token}")
        return self._open(req, what)

    def fetch_invoices_since(self, date_from, page_size=200):
        """All invoices with invoice date >= date_from (YYYY-MM-DD). Paginated."""
        out, page = [], 1
        org = self.cfg["organization_id"]
        while True:
            qs = (f"invoices?organization_id={org}&per_page={page_size}&page={page}"
                  f"&date_start={date_from}&sort_column=date&sort_order=A")
            data = self._get(qs, "invoices")
            batch = data.get("invoices", [])
            out.extend(batch)
            if not data.get("page_context", {}).get("has_more_page"):
                break
            page += 1
            time.sleep(0.3)
        return out

    def fetch_customer(self, contact_id):
        org = self.cfg["organization_id"]
        data = self._get(f"contacts/{contact_id}?organization_id={org}", "contact")
        return data.get("contact", {})


# --- number extraction -----------------------------------------------------
_BRACKET_NUM_RE = re.compile(r"\(([^)]*\d[^)]*)\)")   # content of () that contains a digit
_DIGITS_RE = re.compile(r"\d+")
# a phone-like run anywhere in the name: optional +, then 10-13 digits that may
# be split by spaces/dashes (e.g. "9893505601", "+91 98933 33071", "0989-333-3071").
_NAME_NUM_RE = re.compile(r"(\+?\d[\d\s\-]{8,16}\d)")


def _digits(s):
    return "".join(_DIGITS_RE.findall(s or ""))


def normalize_mobile(raw, country_code="91"):
    """Return country-code-prefixed digit string, or None if not a plausible number.

    Handles '+91 98933 33071', '09893333071', '9893333071', '919893333071'.
    """
    d = _digits(raw)
    if not d:
        return None
    # strip a leading 0 (local trunk) before applying country code
    if len(d) > 10 and d.startswith("0"):
        d = d.lstrip("0")
    if len(d) == 10:                       # bare national number
        return country_code + d
    if len(d) == 11 and d.startswith("0"):
        return country_code + d[1:]
    if len(d) == 12 and d.startswith(country_code):
        return d
    if len(d) == 13 and d.startswith("0" + country_code):
        return d[1:]
    # already has some country code of plausible length
    if 11 <= len(d) <= 15:
        return d
    return None


def extract_number(display_name, phone_field, mobile_field, country_code="91"):
    """Spec rule: prefer number in brackets in Display Name, else Phone/Mobile field.

    Returns (normalized_number_or_None, source_tag).
    """
    m = _BRACKET_NUM_RE.search(display_name or "")
    if m:
        norm = normalize_mobile(m.group(1), country_code)
        if norm:
            return norm, "display_name"
    for raw in (mobile_field, phone_field):
        norm = normalize_mobile(raw, country_code)
        if norm:
            return norm, "phone_field"
    # last resort: a phone-like run anywhere in the display name
    # (e.g. "Vivek (Sawalgarh) 9893505601" — number typed into the name, no brackets)
    for cand in _NAME_NUM_RE.findall(display_name or ""):
        norm = normalize_mobile(cand, country_code)
        if norm:
            return norm, "display_name"
    return None, "none"


def unique_billed_customers(invoices):
    """Dedupe invoices to {customer_id: {name, first_date}} keeping earliest date."""
    seen = {}
    for inv in invoices:
        cid = inv.get("customer_id")
        if not cid:
            continue
        name = inv.get("customer_name") or ""
        date = inv.get("date") or ""
        if cid not in seen:
            seen[cid] = {"customer_id": cid, "customer_name": name, "first_date": date}
        else:
            if date and (not seen[cid]["first_date"] or date < seen[cid]["first_date"]):
                seen[cid]["first_date"] = date
    return seen
