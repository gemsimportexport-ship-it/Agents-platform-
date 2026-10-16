#!/usr/bin/env python3
"""
CP AUTO UPDATE :: Zoho Books Replacement Item Cost-Price Sync (VPS edition)
---------------------------------------------------------------------------
Finds every inventory item whose name contains "REPLACEMENT", strips that word
to find the source item, and compares/updates the Replacement item's Cost Price
(purchase_rate). Source items are NEVER modified. Then posts ONE report.

Delivery (matches the other VPS agents):
  * PRIMARY  -> Telegram, via shared.notify.send(report, group). This is the
    channel the CP report actually used ("cp-auto-update" -> GNG BROADCAST
    Telegram group). shared.notify sends DIRECT to Telegram (router is opt-in),
    so it does NOT depend on the removed :4100 router. Needs TELEGRAM_TOKEN in
    the platform .env (already present on the VPS for shop-demand etc).
  * OPTIONAL -> WhatsApp CP AUTO UPDATE group, via the existing Baileys
    wa-capture send-group bridge. Enabled only when whatsapp.enabled=true AND a
    target_group_jid is set. Off by default.

Zoho read/match/update logic is a faithful port of the original Mac
sync_replacement_cp.py.

Modes:
  python run.py                 # dry-run: read + compare only, NO writes, NO notify
  python run.py --live          # update Zoho AND send the report
  python run.py --live --report # same, and also print the report
  python run.py --discover-group# (WhatsApp only) list group JIDs and exit
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.error

# Make the platform package importable so we can reuse shared.notify, exactly
# like shop-demand/run.py does (sys.path to the repo root).
HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

try:
    from shared import notify            # direct-Telegram notifier (router opt-in)
    _HAVE_NOTIFY = True
except Exception as _e:                   # pragma: no cover
    _HAVE_NOTIFY = False
    _NOTIFY_IMPORT_ERR = _e


def _load_env_file():
    """Load C:\\agents\\.env into os.environ (setdefault), independent of whether
    shared.notify imported. Mirrors shared.config's loader so ZOHO_*/TELEGRAM_*
    are available for creds + notify even if that import failed."""
    envp = os.path.join(REPO_ROOT, ".env")
    if not os.path.isfile(envp):
        return
    with open(envp, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if (v.startswith('"') and v.endswith('"')) or \
               (v.startswith("'") and v.endswith("'")):
                v = v[1:-1]
            os.environ.setdefault(k, v)


_load_env_file()

CONFIG_PATH = os.path.join(HERE, "config.json")

HTTP_TIMEOUT = 90
HTTP_RETRIES = 4
HTTP_BACKOFF = 5  # seconds, grows each attempt


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_zoho_creds(cfg):
    """Zoho OAuth creds, same source order as the other VPS agents:
    1. ZOHO_CREDENTIALS env path, or config zoho.credentials_path (JSON file).
    2. Fallback: platform .env ZOHO_* env vars (already loaded by shared.config
       when shared.notify was imported). This is how shop-demand/wa-community
       get creds on the VPS -- there is NO zoho_credentials.json there.
    Returns a dict using the canonical key names refresh_access_token expects.
    """
    path = os.environ.get("ZOHO_CREDENTIALS") or cfg.get("zoho", {}).get("credentials_path")
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    else:
        raw = {}

    g = raw.get
    creds = {
        "client_id": g("client_id") or os.environ.get("ZOHO_CLIENT_ID"),
        "client_secret": g("client_secret") or os.environ.get("ZOHO_CLIENT_SECRET"),
        "refresh_token": g("refresh_token") or os.environ.get("ZOHO_REFRESH_TOKEN"),
        "organization_id": (g("organization_id") or g("org_id") or g("organization")
                            or os.environ.get("ZOHO_ORG_ID")),
        "accounts_domain": (g("accounts_domain")
                            or os.environ.get("ZOHO_ACCOUNTS_DOMAIN")
                            or "https://accounts.zoho.com"),
        "books_base_url": (g("books_base_url")
                           or os.environ.get("ZOHO_BOOKS_BASE_URL")
                           or "https://www.zohoapis.com/books/v3"),
    }
    missing = [k for k in ("client_id", "client_secret", "refresh_token",
                           "organization_id") if not creds.get(k)]
    if missing:
        raise RuntimeError(
            f"Zoho credentials incomplete (missing {missing}). Provide a creds "
            f"file at {path!r} or set ZOHO_* vars in C:\\agents\\.env."
        )
    return creds


# ---------------------------------------------------------------- HTTP helpers
def _urlopen_retrying(req, what="request"):
    last_err = None
    for attempt in range(1, HTTP_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return json.loads(r.read().decode())
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
            last_err = e
            if attempt < HTTP_RETRIES:
                wait = HTTP_BACKOFF * attempt
                sys.stderr.write(
                    f"[net] {what} attempt {attempt}/{HTTP_RETRIES} failed ({e}); "
                    f"retrying in {wait}s\n"
                )
                time.sleep(wait)
    raise RuntimeError(f"{what} failed after {HTTP_RETRIES} attempts: {last_err}")


def http_post(url, data):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    return _urlopen_retrying(req, "token/post")


def http_get(url, token):
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Zoho-oauthtoken {token}")
    return _urlopen_retrying(req, "item fetch")


def http_put(url, token, payload):
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, method="PUT")
    req.add_header("Authorization", f"Zoho-oauthtoken {token}")
    req.add_header("Content-Type", "application/json")
    return _urlopen_retrying(req, "item update")


def refresh_access_token(zc):
    resp = http_post(
        f"{zc['accounts_domain']}/oauth/v2/token",
        {
            "grant_type": "refresh_token",
            "refresh_token": zc["refresh_token"],
            "client_id": zc["client_id"],
            "client_secret": zc["client_secret"],
        },
    )
    if "access_token" not in resp:
        raise RuntimeError(f"Token refresh failed: {resp}")
    return resp["access_token"]


def fetch_all_items(zc, token):
    items = []
    page = 1
    while True:
        url = (
            f"{zc['books_base_url']}/items?"
            f"organization_id={zc['organization_id']}&per_page=200&page={page}"
        )
        data = http_get(url, token)
        items.extend(data.get("items", []))
        if not data.get("page_context", {}).get("has_more_page"):
            break
        page += 1
        time.sleep(0.3)
    return items


# ------------------------------------------------------------- matching logic
REPLACEMENT_RE = re.compile(r"\breplacement\b", re.IGNORECASE)


def normalize(name):
    return re.sub(r"\s+", " ", name.strip().lower())


def source_name_from_replacement(name):
    stripped = REPLACEMENT_RE.sub("", name)
    return re.sub(r"\s+", " ", stripped.strip())


def cost_of(item):
    v = item.get("purchase_rate")
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def run_sync(zc, mode):
    token = refresh_access_token(zc)
    all_items = fetch_all_items(zc, token)

    by_norm = {}
    for it in all_items:
        by_norm.setdefault(normalize(it.get("name", "")), it)

    replacements = [it for it in all_items if REPLACEMENT_RE.search(it.get("name", ""))]

    to_update, already_ok, not_found, no_source_cost = [], [], [], []

    for r in replacements:
        src_name = source_name_from_replacement(r.get("name", ""))
        src = by_norm.get(normalize(src_name))
        if not src or src.get("item_id") == r.get("item_id"):
            not_found.append(r)
            continue
        old_cost = cost_of(r)
        new_cost = cost_of(src)
        if new_cost is None:
            no_source_cost.append((r, src))
            continue
        if old_cost is not None and abs(old_cost - new_cost) < 0.005:
            already_ok.append(r)
        else:
            to_update.append((r, src, old_cost, new_cost))

    updated, errors = [], []
    if mode == "live":
        for r, src, old_cost, new_cost in to_update:
            try:
                url = (
                    f"{zc['books_base_url']}/items/{r['item_id']}?"
                    f"organization_id={zc['organization_id']}"
                )
                resp = http_put(url, token, {"purchase_rate": new_cost})
                if resp.get("code") == 0:
                    updated.append((r, old_cost, new_cost))
                else:
                    errors.append((r.get("name"), resp.get("message")))
                time.sleep(0.3)
            except Exception as e:
                errors.append((r.get("name"), str(e)))

    return {
        "mode": mode,
        "total_items": len(all_items),
        "replacements_scanned": len(replacements),
        ("would_update" if mode == "dry-run" else "updated"):
            ([{"name": r.get("name"), "old_cost": oc, "new_cost": nc}
              for (r, s, oc, nc) in to_update] if mode == "dry-run"
             else [{"name": r.get("name"), "old_cost": oc, "new_cost": nc}
                   for (r, oc, nc) in updated]),
        "already_correct": len(already_ok),
        "not_found": [r.get("name") for r in not_found],
        "source_has_no_cost": [{"replacement": r.get("name"), "source": s.get("name")}
                               for (r, s) in no_source_cost],
        "errors": [{"item": n, "error": e} for (n, e) in errors],
    }


def format_report(result):
    from datetime import datetime
    now = datetime.now().strftime("%d %b %Y\n%I:%M %p")
    changed = result.get("updated") or result.get("would_update") or []
    verb = "Would Update" if result["mode"] == "dry-run" else "Items Updated"
    lines = [
        "CP AUTO UPDATE",
        "",
        ("[DRY-RUN] " if result["mode"] == "dry-run" else "")
        + "Replacement Cost Price Synchronization Completed",
        "",
        f"Date:\n{now}",
        "",
        f"Items Scanned:\n{result['replacements_scanned']}",
        "",
        f"{verb}:\n{len(changed)}",
        "",
        f"Already Correct:\n{result['already_correct']}",
        "",
        f"Errors:\n{len(result['errors'])}",
    ]
    if changed:
        lines += ["", "Updated Items:", ""]
        for c in changed:
            lines.append(f"- {c['name']}")
            lines.append(f"  Old Cost: \u20b9{c['old_cost']}")
            lines.append(f"  New Cost: \u20b9{c['new_cost']}")
    if result["not_found"]:
        lines += ["", "Items Not Found:", ""]
        for n in result["not_found"]:
            lines.append(f"- {n}")
    if result["errors"]:
        lines += ["", "Errors:", ""]
        for e in result["errors"]:
            lines.append(f"- {e['item']}: {e['error']}")
    lines += ["", "Synchronization completed successfully."]
    return "\n".join(lines)


def persist(result, report_text):
    import datetime
    logs = os.path.join(HERE, "logs")
    os.makedirs(logs, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    with open(os.path.join(logs, f"run_{result['mode']}_{stamp}.json"), "w",
              encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    with open(os.path.join(logs, "latest_report.txt"), "w", encoding="utf-8") as f:
        f.write(report_text)
    with open(os.path.join(logs, "audit.log"), "a", encoding="utf-8") as f:
        chg = len(result.get("updated") or result.get("would_update") or [])
        f.write(f"{stamp}\tmode={result['mode']}\tscanned={result['replacements_scanned']}"
                f"\tchanged={chg}\tok={result['already_correct']}"
                f"\tnot_found={len(result['not_found'])}\terrors={len(result['errors'])}\n")


# ------------------------------------------------------- Telegram (primary)
def deliver_telegram(cfg, report):
    """Send the report to Telegram via shared.notify. Non-fatal."""
    if not _HAVE_NOTIFY:
        sys.stderr.write(f"[tg] shared.notify unavailable ({_NOTIFY_IMPORT_ERR}); "
                         "report NOT sent to Telegram.\n")
        return False
    group = cfg.get("notifications", {}).get("group", "cp-auto-update")
    try:
        ok = notify.send(report, group=group)
        sys.stderr.write(f"[tg] telegram send {'OK' if ok else 'FAILED'} (group={group}).\n")
        return bool(ok)
    except Exception as e:
        sys.stderr.write(f"[tg] delivery skipped (non-fatal): {e}\n")
        return False


# ------------------------------------------------- WhatsApp (optional, off)
def deliver_whatsapp(cfg, report):
    """Optional second channel: post to the CP AUTO UPDATE WhatsApp group via
    the wa-capture send-group bridge. Enabled only when whatsapp.enabled=true."""
    wc = cfg.get("whatsapp", {})
    if not wc.get("enabled"):
        return
    try:
        from wa_bridge import WaBridge
        bridge = WaBridge(wc["commands_file"], wc["results_file"],
                          wait_secs=int(wc.get("result_wait_secs", 90)))
        jid = (wc.get("target_group_jid") or "").strip()
        if not jid:
            sys.stderr.write("[wa] whatsapp.enabled but target_group_jid empty; "
                             "run --discover-group. WhatsApp NOT sent.\n")
            return
        res = bridge.send_group(jid, report)
        sys.stderr.write(f"[wa] whatsapp send {'OK' if res.get('ok') else 'FAILED'} "
                         f"({jid}): {res.get('detail')}\n")
    except Exception as e:
        sys.stderr.write(f"[wa] delivery skipped (non-fatal): {e}\n")


def discover_group(cfg):
    """WhatsApp-only helper: list group JIDs the wa-capture session sees."""
    wc = cfg.get("whatsapp", {})
    try:
        from wa_bridge import WaBridge
        bridge = WaBridge(wc["commands_file"], wc["results_file"],
                          wait_secs=int(wc.get("result_wait_secs", 90)))
    except Exception as e:
        sys.stderr.write(f"could not init wa bridge: {e}\n")
        return 1
    want = (wc.get("target_group_name") or "").strip().lower()
    sys.stderr.write("Requesting group list from wa-capture...\n")
    res = bridge.list_groups()
    if not res.get("ok"):
        sys.stderr.write(f"group list failed: {res.get('detail')}\n")
        return 1
    groups = res.get("groups", [])
    print(f"\n{len(groups)} groups:\n")
    for g in sorted(groups, key=lambda x: (x.get("subject") or "")):
        mark = "  <== matches target_group_name" if \
            (g.get("subject") or "").strip().lower() == want else ""
        print(f"  {g.get('subject','(no subject)')}   ->   {g.get('jid')}{mark}")
    print("\nCopy the CP AUTO UPDATE group's JID into config.json -> "
          "whatsapp.target_group_jid, and set whatsapp.enabled=true\n")
    return 0


# ----------------------------------------------------------------------- main
if __name__ == "__main__":
    cfg = load_config()

    if "--discover-group" in sys.argv:
        sys.exit(discover_group(cfg))

    if cfg.get("run", {}).get("emergency_stop"):
        sys.stderr.write("[cp] emergency_stop=true in config; aborting without run.\n")
        sys.exit(0)

    mode = "live" if "--live" in sys.argv else "dry-run"
    zc = load_zoho_creds(cfg)
    out = run_sync(zc, mode)
    report = format_report(out)
    persist(out, report)

    if mode == "live":
        changed = len(out.get("updated") or [])
        send_always = bool(cfg.get("run", {}).get("send_always", True))
        if changed > 0 or send_always:
            deliver_telegram(cfg, report)   # primary channel
            deliver_whatsapp(cfg, report)   # optional, off unless enabled
        else:
            sys.stderr.write("[notify] nothing changed and send_always=false; "
                             "report NOT sent.\n")

    if "--report" in sys.argv:
        print(report)
    else:
        print(json.dumps(out, indent=2, ensure_ascii=False))
