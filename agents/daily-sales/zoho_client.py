"""daily-sales :: zoho_client -- read-only Zoho Books access (stdlib only).

Same OAuth refresh-token flow and credentials file as the other agents.
Transient errors retry with backoff. Only READ calls are made.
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


def load_credentials(path, env):
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8-sig") as f:
            raw = json.load(f)
    else:
        raw = {}
    g = raw.get
    creds = {
        "client_id": g("client_id") or env("ZOHO_CLIENT_ID"),
        "client_secret": g("client_secret") or env("ZOHO_CLIENT_SECRET"),
        "refresh_token": g("refresh_token") or env("ZOHO_REFRESH_TOKEN"),
        "organization_id": (g("organization_id") or g("org_id") or env("ZOHO_ORG_ID")),
        "accounts_domain": (g("accounts_domain") or env("ZOHO_ACCOUNTS_DOMAIN")
                            or "https://accounts.zoho.com"),
        "books_base_url": (g("books_base_url") or env("ZOHO_BOOKS_BASE_URL")
                           or "https://www.zohoapis.com/books/v3"),
    }
    missing = [k for k in ("client_id", "client_secret", "refresh_token",
                           "organization_id") if not creds.get(k)]
    if missing:
        raise ZohoError(f"Zoho credentials missing: {missing} (file={path!r})")
    return creds


class ZohoClient:
    def __init__(self, creds, org_override=None, timeout=90, retries=4,
                 backoff=5, logger=None):
        self.cfg = dict(creds)
        if org_override:
            self.cfg["organization_id"] = str(org_override)
        self.timeout, self.retries, self.backoff, self.log = timeout, retries, backoff, logger
        self.token = None

    def _warn(self, msg):
        (self.log.warning if self.log else sys.stderr.write)(msg if self.log else msg + "\n")

    def _open(self, req, what):
        last = None
        for attempt in range(1, self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                body = ""
                try:
                    body = e.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                if e.code != 429 and 400 <= e.code < 500:
                    raise ZohoError(f"{what} HTTP {e.code}: {body}")
                last = f"HTTP {e.code} {body}"
            except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
                last = e
            if attempt < self.retries:
                wait = self.backoff * attempt
                self._warn(f"[zoho] {what} attempt {attempt}/{self.retries} failed ({last}); retry in {wait}s")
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

    def _get(self, path_qs, what):
        req = urllib.request.Request(f"{self.cfg['books_base_url']}/{path_qs}", method="GET")
        req.add_header("Authorization", f"Zoho-oauthtoken {self.token}")
        data = self._open(req, what)
        if isinstance(data, dict) and data.get("code") not in (None, 0):
            raise ZohoError(f"{what} API error {data.get('code')}: {data.get('message')}")
        return data

    def fetch_invoices(self, start, end, page_size=200):
        """All invoices dated start..end (date objects). Paginated.
        The list endpoint already carries status, total, salesperson_name."""
        out, page = [], 1
        org = self.cfg["organization_id"]
        while True:
            qs = (f"invoices?organization_id={org}&per_page={page_size}&page={page}"
                  f"&date_start={start.isoformat()}&date_end={end.isoformat()}"
                  f"&sort_column=date&sort_order=A")
            data = self._get(qs, "invoices")
            out.extend(data.get("invoices", []))
            if not data.get("page_context", {}).get("has_more_page"):
                break
            page += 1
            time.sleep(0.3)
        return out
