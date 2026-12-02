#!/usr/bin/env python3
"""daily-sales :: run -- Sales Person-wise sales report, Zoho Books -> WhatsApp.

Flow: resolve report date (default yesterday, IST) -> fetch invoices from Zoho
-> drop draft/void -> group by sales person -> /100 for display -> post ONE
message to the existing WhatsApp group through the Baileys wa-capture bridge
(no new WhatsApp client) -> write run log + status.

Modes:
    python run.py                  # dry-run: build and print, NO WhatsApp send
    python run.py --live           # also send to the WhatsApp group
    python run.py --date 2026-12-01   # report a specific day
    python run.py --discover-group # list group JIDs and exit
    python run.py --live --force   # send even if this date was already sent

Exit codes: 0 ok | 2 Zoho/report failed after retries | 3 no group JID
            4 WhatsApp send failed | 5 config error
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from shared import log as shared_log          # noqa: E402
from shared import notify                     # noqa: E402

import period                                 # noqa: E402
import reports                                # noqa: E402
import zoho_client                            # noqa: E402
from wa_bridge import WaBridge                # noqa: E402

log = shared_log.get_logger("daily-sales")

DATA_DIR = os.path.join(HERE, "data")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
RUNS_FILE = os.path.join(DATA_DIR, "runs.jsonl")


# ----------------------------------------------------------------- helpers
def load_cfg():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8-sig") as f:
        return json.load(f)


def _p(rel):
    return rel if os.path.isabs(rel) else os.path.join(HERE, rel)


def _load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"sent": {}}


def _save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def record_run(entry):
    """Execution log: one JSON line per run (status, date, totals, error)."""
    os.makedirs(DATA_DIR, exist_ok=True)
    entry["at"] = datetime.now().isoformat(timespec="seconds")
    with open(RUNS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def alert_admin(cfg, text):
    """Admin alert through the existing notification system (Telegram)."""
    try:
        notify.send(text, group=cfg.get("notifications", {}).get("group"))
    except Exception as e:
        log.warning("admin alert failed: %s", e)


def make_bridge(cfg):
    wc = cfg["whatsapp"]
    return WaBridge(_p(wc["commands_file"]), _p(wc["results_file"]),
                    wait_secs=wc.get("result_wait_secs", 120), logger=log)


def discover_group(cfg):
    res = make_bridge(cfg).list_groups()
    if not res.get("ok"):
        print("FAILED:", res.get("detail"))
        return 1
    want = (cfg["whatsapp"].get("target_group_name") or "").strip().lower()
    groups = res.get("groups", [])
    print(f"\n{len(groups)} groups:\n")
    for g in sorted(groups, key=lambda x: (x.get("subject") or "")):
        mark = "  <== target" if (g.get("subject") or "").strip().lower() == want else ""
        print(f"  {g.get('jid'):36}  {g.get('subject')}{mark}")
    print("\nCopy the JID into config.json -> whatsapp.target_group_jid\n")
    return 0


def resolve_jid(cfg, bridge):
    wc = cfg["whatsapp"]
    jid = (wc.get("target_group_jid") or "").strip()
    if jid:
        return jid
    name = (wc.get("target_group_name") or "").strip().lower()
    if not name:
        return None
    res = bridge.list_groups()
    if not res.get("ok"):
        log.warning("could not list groups: %s", res.get("detail"))
        return None
    for g in res.get("groups", []):
        if (g.get("subject") or "").strip().lower() == name:
            return g.get("jid")
    return None


def build_report(cfg, start, end):
    """Fetch + aggregate with automatic retry of the whole step."""
    rcfg = cfg["run"]
    attempts = max(1, int(rcfg.get("report_retries", 3)))
    gap = int(rcfg.get("report_retry_gap_secs", 60))
    report = reports.get(cfg["report"]["name"])
    last = None
    for i in range(1, attempts + 1):
        try:
            z = cfg["zoho"]
            creds = zoho_client.load_credentials(
                os.environ.get("ZOHO_CREDENTIALS", z.get("credentials_path")), os.environ.get)
            client = zoho_client.ZohoClient(
                creds, org_override=z.get("organization_id") or None,
                timeout=z.get("http_timeout_secs", 90), retries=z.get("http_retries", 4),
                backoff=z.get("http_backoff_secs", 5), logger=log)
            client.refresh_token()
            data = report.collect(client, cfg, start, end)
            return report, data
        except Exception as e:
            last = e
            log.error("report attempt %d/%d failed: %s", i, attempts, e, exc_info=True)
            if i < attempts:
                time.sleep(gap)
    raise RuntimeError(f"report failed after {attempts} attempts: {last}")


# -------------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(description="Daily sales report agent")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD (overrides offset)")
    ap.add_argument("--force", action="store_true", help="send even if already sent for this date")
    ap.add_argument("--discover-group", action="store_true")
    args, _ = ap.parse_known_args(argv)   # tolerate run_agent's extra argv

    try:
        cfg = load_cfg()
    except Exception as e:
        log.error("config error: %s", e)
        sys.exit(5)

    if args.discover_group:
        sys.exit(discover_group(cfg))

    mode = cfg["run"].get("mode", "dry-run")
    if args.live:
        mode = "live"
    if args.dry_run:
        mode = "dry-run"
    if cfg["run"].get("emergency_stop"):
        log.warning("emergency_stop ON; aborting")
        return 0

    sched = cfg["schedule"]
    start, end = period.resolve(
        cfg["report"].get("period", "daily"), sched["timezone"],
        sched.get("report_date_offset_days", 1), args.date)
    key = f"{cfg['report']['name']}:{start.isoformat()}"
    log.info("=== daily-sales run: mode=%s report=%s period=%s..%s ===",
             mode, cfg["report"]["name"], start, end)

    state = _load_state()
    if mode == "live" and not args.force and key in state["sent"]:
        log.info("already sent for %s at %s; skipping (use --force)", key, state["sent"][key])
        record_run({"status": "skipped_already_sent", "key": key, "mode": mode})
        return 0

    # 1. build ----------------------------------------------------------
    try:
        report, data = build_report(cfg, start, end)
    except Exception as e:
        log.error("%s", e)
        record_run({"status": "report_failed", "key": key, "mode": mode, "error": str(e)})
        alert_admin(cfg, f"[ALERT] Daily Sales report FAILED for {start}: {e}")
        sys.exit(2)

    log.info("zoho returned %s invoices, statuses=%s, used=%s, skipped=%s",
             data.get("fetched"), data.get("status_counts"),
             data["invoice_count"], data["skipped"])
    if data.get("sample"):
        log.info("first invoice: %s", data["sample"])
    text = report.render(data, cfg)
    print("\n" + "=" * 50 + "\n" + text + "\n" + "=" * 50 + "\n")
    summary = {"key": key, "mode": mode, "invoices": data["invoice_count"],
               "skipped": data["skipped"], "people": len(data["rows"]),
               "grand_total": str(data["grand_total"])}

    if mode != "live":
        log.info("dry-run: NOT sending to WhatsApp")
        record_run({"status": "dry_run_ok", **summary})
        return 0

    if not data["rows"] and not cfg["run"].get("send_when_empty", True):
        log.info("no sales and send_when_empty=false; nothing sent")
        record_run({"status": "no_sales_not_sent", **summary})
        return 0

    # 2. send -----------------------------------------------------------
    bridge = make_bridge(cfg)
    jid = resolve_jid(cfg, bridge)
    if not jid:
        msg = "could not resolve WhatsApp group JID (set whatsapp.target_group_jid)"
        log.error(msg)
        record_run({"status": "no_group", **summary, "error": msg})
        alert_admin(cfg, f"[ALERT] Daily Sales: {msg}. Report for {start} NOT sent.")
        sys.exit(3)

    wc = cfg["whatsapp"]
    attempts = max(1, int(wc.get("send_retries", 3)))
    gap = int(wc.get("send_retry_gap_secs", 30))
    res = {}
    for i in range(1, attempts + 1):
        res = bridge.send_group(jid, text)
        if res.get("ok"):
            break
        if res.get("timeout"):
            # The command may still be queued in the drainer; resending could
            # post a duplicate. Stop and alert instead.
            log.error("WhatsApp result timeout; not resending to avoid duplicate")
            break
        log.warning("send attempt %d/%d failed: %s", i, attempts, res.get("detail"))
        if i < attempts:
            time.sleep(gap)

    if not res.get("ok"):
        err = res.get("detail")
        record_run({"status": "send_failed", **summary, "error": err})
        alert_admin(cfg, f"[ALERT] Daily Sales: WhatsApp send FAILED for {start}: {err}")
        sys.exit(4)

    state["sent"][key] = datetime.now().isoformat(timespec="seconds")
    _save_state(state)
    record_run({"status": "sent", **summary})
    log.info("sent to %s", jid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
