#!/usr/bin/env python3
"""shop-demand :: run — daily SHOP DEMAND WhatsApp agent.

Daily process (spec):
  1. Scan ALL invoices created today; sum quantity sold per product.
  2. Pull current stock for those products; run the adaptive learning model to
     decide which genuinely need replenishment (NOT a static minimum).
  3. Build ONE clean, de-duplicated SHOP DEMAND message.
  4. Post it (ONCE) to the SHOP DEMAND WhatsApp group via the EXISTING Baileys
     wa-capture session (no second WA client).
  5. Fold today's sales into the velocity store so the model keeps learning.

Error handling: the Zoho client retries transient failures automatically; if
Zoho is still unreachable after all retries, the admin is alerted via Telegram
(shared.notify) and the run exits non-zero WITHOUT sending anything.

Run modes:
    python run.py                 # dry-run (scan + analyse + print, no WA send)
    python run.py --live          # also post to the SHOP DEMAND group
    python run.py --discover-group# print every group's JID (fill target_group_jid)
    python run.py --date 2026-10-10  # analyse a specific day (default: today)
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

# On Windows the console often prints UTF-8 text through a cp1252 codec, which
# stdout/stderr to UTF-8 so the dry-run preview is clean (the WhatsApp SEND
# uses the raw string and is unaffected).
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))     # agents-platform root
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from shared import log as shared_log               # noqa: E402
from shared import notify                          # noqa: E402

import zoho as zoho_mod                            # noqa: E402
import model as model_mod                          # noqa: E402
import message as message_mod                      # noqa: E402
from wa_bridge import WaBridge                      # noqa: E402

log = shared_log.get_logger("shop-demand")


def _cfg():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8-sig") as f:
        return json.load(f)


def _p(rel):
    return rel if os.path.isabs(rel) else os.path.join(HERE, rel)


def _env(key, default=None):
    return os.environ.get(key, default)


def _make_client(cfg):
    z = cfg["zoho"]
    cred_path = _env("ZOHO_CREDENTIALS", z.get("credentials_path"))
    creds = zoho_mod.load_credentials(cred_path, _env)
    client = zoho_mod.ZohoClient(
        creds,
        timeout=z.get("http_timeout_secs", 90),
        retries=z.get("http_retries", 4),
        backoff=z.get("http_backoff_secs", 5),
        logger=log,
    )
    client.refresh_token()
    return client


def discover_group(cfg):
    """One-time helper: list every group the WhatsApp account is in."""
    wc = cfg["whatsapp"]
    bridge = WaBridge(_p(wc["commands_file"]), _p(wc["results_file"]),
                      wait_secs=wc.get("result_wait_secs", 60), logger=log)
    log.info("Requesting group list from wa-capture…")
    res = bridge.list_groups()
    if not res.get("ok"):
        log.error("group list failed: %s", res.get("detail"))
        print("FAILED:", res.get("detail"))
        return 1
    groups = res.get("groups", [])
    want = (cfg["whatsapp"].get("target_group_name") or "").strip().lower()
    print(f"\n{len(groups)} groups:\n")
    for g in sorted(groups, key=lambda x: (x.get("subject") or "")):
        mark = "  <== matches target_group_name" if (g.get("subject") or "").strip().lower() == want else ""
        print(f"  {g.get('jid'):36}  {g.get('subject')}{mark}")
    print("\nCopy the SHOP DEMAND group's JID into config.json -> whatsapp.target_group_jid\n")
    return 0


def resolve_target_jid(cfg, bridge):
    """Return the SHOP DEMAND group JID: the configured one, else auto-resolve by
    name via a one-time list op (and remember it would be ideal, but we only
    read config here — resolution-by-name is a convenience fallback)."""
    wc = cfg["whatsapp"]
    jid = (wc.get("target_group_jid") or "").strip()
    if jid:
        return jid
    name = (wc.get("target_group_name") or "").strip().lower()
    if not name:
        return None
    log.info("target_group_jid empty; resolving '%s' by name via list op…", name)
    res = bridge.list_groups()
    if not res.get("ok"):
        log.warning("could not list groups to resolve name: %s", res.get("detail"))
        return None
    for g in res.get("groups", []):
        if (g.get("subject") or "").strip().lower() == name:
            log.info("resolved '%s' -> %s", name, g.get("jid"))
            return g.get("jid")
    log.warning("group named '%s' not found among %d groups", name, len(res.get("groups", [])))
    return None


def analyse(cfg, client, date_str):
    """Return the list of model decisions for products sold on date_str."""
    z = cfg["zoho"]
    # 1. invoices for the day (list) -> details (line items)
    heads = client.fetch_invoices_for_date(date_str, z.get("invoice_page_size", 200))
    log.info("invoices on %s: %d", date_str, len(heads))
    details = []
    for h in heads:
        inv_id = h.get("invoice_id")
        if inv_id:
            details.append(client.fetch_invoice_detail(inv_id))
    sold = zoho_mod.qty_sold_today(details)
    log.info("distinct products sold today: %d", len(sold))
    if not sold:
        return []

    # 2. current stock for every item
    items = client.fetch_all_items(z.get("item_page_size", 200))
    stock_by_id = {}
    for it in items:
        iid = it.get("item_id")
        if iid:
            stock_by_id[iid] = zoho_mod.available_stock(it)

    # 3. adaptive model + learning store
    m = cfg["model"]
    tiers = model_mod.tiers_from_config(m.get("tiers"))
    store = model_mod.VelocityStore(_p("data/velocity.json"),
                                    alpha=m.get("ewma_alpha", 0.3))

    decisions = []
    for key, rec in sold.items():
        today_qty = rec["qty"]
        iid = rec.get("item_id")
        stock = stock_by_id.get(iid) if iid else None
        d = model_mod.evaluate(
            item_key=(iid or key),
            name=rec["name"],
            today_qty=today_qty,
            stock=stock,
            store=store,
            tiers=tiers,
            min_days_remaining=m.get("min_days_remaining", 2.0),
            trend_factor=m.get("trend_factor", 1.5),
        )
        decisions.append(d)
        # learning happens below (after we know the run mode), so stash key+qty
        d["_store_key"] = (iid or key)
        d["_today_qty"] = today_qty

    decisions.sort(key=lambda x: (not x["needs"], -(x.get("velocity") or 0)))
    return decisions, store


def main():
    ap = argparse.ArgumentParser(description="SHOP DEMAND daily agent")
    ap.add_argument("--live", action="store_true", help="post to WhatsApp (overrides config mode)")
    ap.add_argument("--dry-run", action="store_true", help="force dry-run (no WhatsApp send)")
    ap.add_argument("--discover-group", action="store_true", help="list group JIDs and exit")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD (default: today)")
    args = ap.parse_args()

    cfg = _cfg()

    if args.discover_group:
        return discover_group(cfg)

    mode = cfg["run"].get("mode", "dry-run")
    if args.live:
        mode = "live"
    if args.dry_run:
        mode = "dry-run"
    date_str = args.date or datetime.now().strftime("%Y-%m-%d")
    log.info("=== shop-demand run: mode=%s date=%s ===", mode, date_str)

    if cfg["run"].get("emergency_stop"):
        log.warning("emergency_stop is ON — aborting without any WhatsApp send.")
        return 0

    # --- Zoho (with retry -> admin alert on total failure) -----------------
    try:
        client = _make_client(cfg)
        result = analyse(cfg, client, date_str)
    except zoho_mod.ZohoError as e:
        log.error("Zoho unavailable after all retries: %s", e)
        try:
            notify.send(
                f"[ALERT] SHOP DEMAND agent FAILED: Zoho Books unreachable after retries.\n{e}",
                group=cfg.get("notifications", {}).get("group"),
            )
        except Exception as ne:  # notify is non-fatal
            log.warning("admin alert also failed: %s", ne)
        return 2

    decisions, store = result if isinstance(result, tuple) else (result, None)
    needing = [d for d in decisions if d["needs"]]
    log.info("products needing replenishment: %d / %d sold", len(needing), len(decisions))

    # --- learning: fold today's sales into the velocity store --------------
    learn = (mode == "live") or cfg["run"].get("learn_in_dry_run", True)
    if store is not None and learn:
        for d in decisions:
            store.record(d["_store_key"], d["_today_qty"], date_str)
        store.save()
        log.info("velocity store updated (%s)", "live" if mode == "live" else "dry-run learning")

    # --- build the one consolidated message --------------------------------
    text = message_mod.build(decisions, cfg["message"])
    if text is None:
        log.info("nothing needs replenishment today.")
        if not cfg["run"].get("send_when_empty", False):
            print("\n[no replenishment needed today — no message sent]\n")
            return 0
        text = (f"{cfg['message'].get('header', 'SHOP DEMAND')}\n\n"
                "No products require replenishment today.")

    print("\n" + "=" * 60 + "\n" + text + "\n" + "=" * 60 + "\n")

    # Preview the per-message split exactly as it will be sent to WhatsApp
    # (each product as its OWN message). The product list is identical to the
    # consolidated preview above — only the delivery format differs.
    preview_msgs = message_mod.build_messages(decisions, cfg["message"])
    print(f"[will send as {len(preview_msgs)} separate WhatsApp messages]")
    for i, m in enumerate(preview_msgs, start=1):
        print(f"  {i:>2}. {m}")
    print()

    if mode != "live":
        log.info("dry-run: NOT sending to WhatsApp. (use --live to send)")
        return 0

    # --- send each product as its OWN message to the SHOP DEMAND group -----
    wc = cfg["whatsapp"]
    bridge = WaBridge(_p(wc["commands_file"]), _p(wc["results_file"]),
                      wait_secs=wc.get("result_wait_secs", 60), logger=log)
    jid = resolve_target_jid(cfg, bridge)
    if not jid:
        log.error("No target_group_jid resolved. Run: python run.py --discover-group")
        try:
            notify.send("[ALERT] SHOP DEMAND: could not resolve the SHOP DEMAND group JID; "
                        "message NOT sent. Run --discover-group and set target_group_jid.",
                        group=cfg.get("notifications", {}).get("group"))
        except Exception:
            pass
        return 3

    # Send each product as a SEPARATE WhatsApp message (header, intro, one line
    # per product, total, footer) for easier reading on the phone. This changes
    # ONLY the output format — the product list is the same consolidated set
    # built from `decisions`. The wa-capture drainer already paces outbound sends
    # (one per ~8s, daily cap) so this will not flood the group.
    messages = message_mod.build_messages(decisions, cfg["message"])
    if not messages:
        log.info("nothing to send (empty message list).")
        return 0

    attempts = max(1, int(wc.get("send_retries", 3)))
    gap = max(0, int(wc.get("send_retry_gap_secs", 20)))

    # Analysis is done. Hold the list until send_at (e.g. "23:00:00") so the
    # whole burst lands right at that time. Only waits if send_at is at most
    # send_at_max_wait_secs away, so a manual afternoon run is not delayed.
    send_at = (wc.get("send_at", "23:00:00") or "").strip()
    if send_at:
        try:
            hh, mm, *ss = [int(x) for x in send_at.split(":")]
            now = datetime.now()
            target = now.replace(hour=hh, minute=mm, second=(ss[0] if ss else 0), microsecond=0)
            wait = (target - now).total_seconds()
            if 0 < wait <= int(wc.get("send_at_max_wait_secs", 1800)):
                log.info("analysis done; holding %d messages until %s (%.0fs)",
                         len(messages), send_at, wait)
                time.sleep(wait)
        except Exception as e:
            log.warning("send_at ignored (%s)", e)

    # Queue ALL messages at once; the drainer sends them in order, ~5-8s apart (random).
    results = bridge.send_group_batch(jid, messages,
                                      total_wait_secs=int(wc.get("batch_wait_secs", 900)))
    tries = 1
    while tries < attempts and any(not r.get("ok") for r in results):
        failed = [i for i, r in enumerate(results) if not r.get("ok")]
        log.warning("%d/%d messages failed (%s); retry %d/%d in %ds",
                    len(failed), len(messages), results[failed[0]].get("detail"),
                    tries, attempts, gap)
        time.sleep(gap)
        tries += 1
        retry = bridge.send_group_batch(jid, [messages[i] for i in failed],
                                        total_wait_secs=int(wc.get("batch_wait_secs", 900)))
        for i, r in zip(failed, retry):
            results[i] = r
    sent = sum(1 for r in results if r.get("ok"))
    if sent < len(messages):
        first = next(i for i, r in enumerate(results) if not r.get("ok"))
        log.error("send incomplete: %d/%d sent; first failure at %d: %s",
                  sent, len(messages), first + 1, results[first].get("detail"))
        try:
            notify.send(f"[ALERT] SHOP DEMAND: only {sent}/{len(messages)} messages sent. "
                        f"First failure at message {first + 1}: {results[first].get('detail')}",
                        group=cfg.get("notifications", {}).get("group"))
        except Exception:
            pass
        return 4

    log.info("SHOP DEMAND sent to %s as %d separate messages (%d products).",
             jid, sent, len(needing))
    print(f"[sent {sent} messages to {jid}]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
