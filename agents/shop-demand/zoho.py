"""shop-demand :: zoho — read today's invoices and current inventory stock.

Reuses the CP Auto Update agent's OAuth app (refresh-token flow) and the SAME
credentials file as zoho-cp-sync / wa-community. Stdlib only. Transient network
errors are retried with backoff (the spec's "retry automatically").

What we read:
  * invoices for a given date  -> per-item quantity sold today (from line_items)
  * all inventory items        -> current available stock + per-item sales fields
"""
import json
import os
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


def _canon(cfg):
    """Normalise differing key spellings across the two creds files.

    zoho-cp-sync uses organization_id/books_base_url/accounts_domain already, but
    be tolerant of org_id / organization alternatives.
    """
    g = cfg.get
    return {
        "client_id": g("client_id") or g("ZOHO_CLIENT_ID"),
        "client_secret": g("client_secret") or g("ZOHO_CLIENT_SECRET"),
        "refresh_token": g("refresh_token") or g("ZOHO_REFRESH_TOKEN"),
        "organization_id": (g("organization_id") or g("org_id")
                            or g("organization") or g("ZOHO_ORG_ID")),
        "accounts_domain": g("accounts_domain") or "https://accounts.zoho.com",
        "books_base_url": g("books_base_url") or "https://www.zohoapis.com/books/v3",
    }


class ZohoClient:
    def __init__(self, cfg, timeout=90, retries=4, backoff=5, logger=None):
        self.cfg = _canon(cfg)
        missing = [k for k in ("client_id", "client_secret", "refresh_token",
                               "organization_id") if not self.cfg.get(k)]
        if missing:
            raise ZohoError(f"Zoho credentials missing fields: {missing}")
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
            except urllib.error.HTTPError as e:
                # 4xx (except 429) are not retryable — surface immediately.
                body = ""
                try:
                    body = e.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                if e.code != 429 and 400 <= e.code < 500:
                    raise ZohoError(f"{what} HTTP {e.code}: {body}")
                last = e
                if attempt < self.retries:
                    wait = self.backoff * attempt
                    self._logw(f"[zoho] {what} HTTP {e.code} attempt {attempt}/{self.retries}; retry {wait}s")
                    time.sleep(wait)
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

    # --- invoices ----------------------------------------------------------
    def fetch_invoices_for_date(self, date, page_size=200):
        """All invoices whose invoice date == `date` (YYYY-MM-DD). Paginated.

        Zoho's list endpoint supports date_start/date_end; using both pins a
        single day. Line items are NOT returned by the list endpoint, so each
        invoice is then fetched in detail (fetch_invoice_detail).
        """
        out, page = [], 1
        org = self.cfg["organization_id"]
        while True:
            qs = (f"invoices?organization_id={org}&per_page={page_size}&page={page}"
                  f"&date_start={date}&date_end={date}&sort_column=date&sort_order=A")
            data = self._get(qs, "invoices")
            out.extend(data.get("invoices", []))
            if not data.get("page_context", {}).get("has_more_page"):
                break
            page += 1
            time.sleep(0.3)
        return out

    def fetch_invoice_detail(self, invoice_id):
        org = self.cfg["organization_id"]
        data = self._get(f"invoices/{invoice_id}?organization_id={org}", "invoice-detail")
        return data.get("invoice", {})

    # --- items / inventory -------------------------------------------------
    def fetch_all_items(self, page_size=200):
        """Every inventory item across all pages (carries stock fields)."""
        items, page = [], 1
        org = self.cfg["organization_id"]
        while True:
            qs = f"items?organization_id={org}&per_page={page_size}&page={page}"
            data = self._get(qs, "items")
            items.extend(data.get("items", []))
            if not data.get("page_context", {}).get("has_more_page"):
                break
            page += 1
            time.sleep(0.3)
        return items


# --- helpers over the raw payloads -----------------------------------------
def available_stock(item):
    """Current sellable stock. Zoho exposes several stock fields; prefer the
    'available for sale' figure, then on-hand, then actual-available.
    """
    for k in ("available_for_sale_stock", "available_stock",
              "actual_available_stock", "stock_on_hand", "actual_available_for_sale_stock"):
        v = item.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return None


def qty_sold_today(invoice_details):
    """Collapse a list of full invoice dicts into {item_id: {name, qty}} summing
    quantity across every line item of every invoice (duplicate protection /
    consolidation happens here).
    """
    agg = {}
    for inv in invoice_details:
        for li in inv.get("line_items", []):
            iid = li.get("item_id")
            name = (li.get("name") or li.get("item_name") or "").strip()
            if not iid and not name:
                continue
            key = iid or f"name::{name.lower()}"
            try:
                q = float(li.get("quantity") or 0)
            except (TypeError, ValueError):
                q = 0.0
            if key not in agg:
                agg[key] = {"item_id": iid, "name": name, "qty": 0.0}
            agg[key]["qty"] += q
            if not agg[key]["name"] and name:
                agg[key]["name"] = name
    return agg
