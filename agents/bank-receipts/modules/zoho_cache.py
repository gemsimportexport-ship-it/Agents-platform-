"""Module 4a — Zoho cache (READ-ONLY). Mirrors customer + vendor payments and
bank/transfer accounts into the local DB, and seeds 'aliases' from the REAL
vendor / account names so caption classification is learned, not hardcoded.
Reuses the proven refresh-token auth from the existing sync project.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load
from core.db import init_db
from core.log import get_logger

log = get_logger("zoho")

HTTP_TIMEOUT = 90
RETRIES = 4
BACKOFF = 5


def _open(req, what):
    last = None
    for a in range(1, RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return json.loads(r.read().decode())
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
            last = e
            if a < RETRIES:
                time.sleep(BACKOFF * a)
    raise RuntimeError(f"{what} failed after {RETRIES} attempts: {last}")


def zoho_creds(cfg):
    # Prefer platform env vars (populated from .env on the VPS); fall back to a file.
    if os.environ.get("ZOHO_CLIENT_ID"):
        return {
            "client_id": os.environ["ZOHO_CLIENT_ID"],
            "client_secret": os.environ.get("ZOHO_CLIENT_SECRET", ""),
            "refresh_token": os.environ.get("ZOHO_REFRESH_TOKEN", ""),
            "organization_id": os.environ.get("ZOHO_ORG_ID", ""),
            "accounts_domain": os.environ.get("ZOHO_ACCOUNTS_DOMAIN", "https://accounts.zoho.com"),
            "books_base_url": os.environ.get("ZOHO_BOOKS_BASE_URL", "https://www.zohoapis.com/books/v3"),
        }
    with open(cfg.path("zoho_credentials")) as f:
        return json.load(f)


def get_token(zc):
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": zc["refresh_token"],
        "client_id": zc["client_id"],
        "client_secret": zc["client_secret"],
    }).encode()
    r = _open(urllib.request.Request(f"{zc['accounts_domain']}/oauth/v2/token",
                                     data=body, method="POST"), "token")
    if "access_token" not in r:
        raise RuntimeError(f"token refresh failed: {r}")
    return r["access_token"]


def _get(url, tok):
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Zoho-oauthtoken {tok}")
    return _open(req, "get")


def pull(base, org, tok, endpoint, key, pages):
    rows = []
    for page in range(1, pages + 1):
        d = _get(f"{base}/{endpoint}?organization_id={org}"
                 f"&sort_column=date&sort_order=D&per_page=200&page={page}", tok)
        rows.extend(d.get(key, []))
        if not d.get("page_context", {}).get("has_more_page"):
            break
        time.sleep(0.3)
    return rows


def _cache_stamp_path(cfg):
    return os.path.join(os.path.dirname(cfg.path("database")), ".zoho_cache_ts")


def _cache_is_fresh(conn, cfg):
    """True if the local zoho_payments cache was refreshed within the TTL window
    AND actually holds rows. Avoids re-downloading ~7.7k payments (~2 min) every run."""
    ttl_hours = cfg.get("thresholds", "zoho_cache_ttl_hours", default=6)
    if not ttl_hours or ttl_hours <= 0:
        return False
    if os.environ.get("BR_FORCE_ZOHO_CACHE"):
        return False
    stamp = _cache_stamp_path(cfg)
    if not os.path.isfile(stamp):
        return False
    try:
        age_h = (time.time() - os.path.getmtime(stamp)) / 3600.0
    except OSError:
        return False
    if age_h >= ttl_hours:
        return False
    try:
        n = conn.execute("SELECT COUNT(*) FROM zoho_payments").fetchone()[0]
    except Exception:
        return False
    return n > 0


def cache_payments(conn, cfg, pages=20):
    if _cache_is_fresh(conn, cfg):
        n = conn.execute("SELECT COUNT(*) FROM zoho_payments").fetchone()[0]
        log.info("Zoho cache fresh (%d payments, TTL not elapsed) - skipping re-download", n)
        return n, 0
    zc = zoho_creds(cfg)
    base = zc["books_base_url"]
    org = zc["organization_id"]
    tok = get_token(zc)
    log.info("Zoho auth OK, org %s", org)

    cps = pull(base, org, tok, "customerpayments", "customerpayments", pages)
    vps = pull(base, org, tok, "vendorpayments", "vendorpayments", pages)

    cur = conn.cursor()
    cur.execute("DELETE FROM zoho_payments")

    def ins(p, kind, who):
        cur.execute(
            "INSERT OR REPLACE INTO zoho_payments(payment_id,kind,payment_number,date,"
            "amount,party,account_name,reference_number,notes,created_time)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (p.get("payment_id"), kind, p.get("payment_number"), p.get("date"),
             p.get("amount"), p.get(who), p.get("account_name"),
             p.get("reference_number"), p.get("description"), p.get("created_time")))

    for p in cps:
        ins(p, "customer", "customer_name")
    for p in vps:
        ins(p, "vendor", "vendor_name")
    conn.commit()
    log.info("Cached %d customer + %d vendor payments", len(cps), len(vps))

    seed_aliases(conn, cfg, cps, vps)
    try:
        with open(_cache_stamp_path(cfg), "w") as f:
            f.write(str(time.time()))
    except OSError as e:
        log.warning("could not write zoho cache stamp: %s", e)
    return len(cps), len(vps)


def seed_aliases(conn, cfg, cps, vps):
    """Learn target aliases from AUTHORITATIVE sources, not coincidental matches:
      (a) captioned customer payment -> its own account_name (where it truly landed)
      (b) BANK JOURNAL passthroughs -> the paired vendor (unique amount+date)
    """
    import re
    cur = conn.cursor()
    cur.execute("DELETE FROM aliases WHERE weight >= 0.9")  # rebuild learned high-conf set
    passthrough = set(n.upper() for n in (cfg.get("passthrough_accounts", "names") or []))
    added = 0
    for c in cps:
        note = (c.get("description") or "").strip()
        acct = c.get("account_name")
        if not note or not acct:
            continue
        m = re.search(r"\bto[h]?\b\s+([a-zA-Z][a-zA-Z0-9 /]{1,20})$", note, re.I)
        if not m:
            continue
        word = m.group(1).strip().lower()
        if not word or word.isdigit():
            continue
        if acct.upper() in passthrough:
            # passthrough: the caption target is the VENDOR we paid — find unique pair
            cands = [v for v in vps if v.get("amount") == c.get("amount")
                     and v.get("date") == c.get("date") and v.get("vendor_name")]
            uniq = {v["vendor_name"] for v in cands}
            if len(uniq) == 1:
                cur.execute("INSERT OR REPLACE INTO aliases(alias,canonical,kind,weight)"
                            " VALUES (?,?, 'vendor', 0.95)", (word, cands[0]["vendor_name"]))
                added += 1
        else:
            # bank or named-transfer: the caption target IS the deposit account
            cur.execute("INSERT OR REPLACE INTO aliases(alias,canonical,kind,weight)"
                        " VALUES (?,?, 'account', 0.9)", (word, acct))
            added += 1
    conn.commit()
    log.info("Seeded %d high-confidence aliases (account/vendor)", added)
    conn.commit()
    log.info("Seeded %d vendor aliases", added)


def _tokens(name):
    import re
    stop = {"the", "and", "a/c", "transfer", "mumbai", "delhi", "glass", "mobile",
            "ji", "shop", "pvt", "ltd", "llp"}
    return [w.lower() for w in re.split(r"[^A-Za-z0-9]+", name)
            if len(w) >= 3 and w.lower() not in stop]


if __name__ == "__main__":
    cfg = load()
    conn = init_db(cfg.path("database"))
    nc, nv = cache_payments(conn, cfg)
    print(f"cached customer={nc} vendor={nv}")
    na = conn.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]
    print("aliases learned:", na)
    print("\nsample high-confidence aliases:")
    for r in conn.execute("SELECT alias, canonical FROM aliases WHERE weight>=0.9 LIMIT 12"):
        print("   %-16s -> %s" % (r["alias"], r["canonical"]))
