#!/usr/bin/env python3
"""wa-community :: run — daily WhatsApp Community auto-add agent.

Daily process (spec):
  1. Fetch invoices created since the previous run (high-water mark in DB).
  2. Identify unique billed customers; extract each WhatsApp number.
  3. For each not already 'joined':
       - try auto-add to the Community (Scenario 1) if enabled + add_group_jid set;
       - on success -> status 'joined';
       - on failure (privacy/invite-only) -> send personal invite link, status 'invited'.
  4. For 'invited' customers who still haven't joined: send one reminder/day,
     up to 7. After the 7th with no join -> flag 'manual', alert Telegram.
  5. Send the daily progress report to the GNG AUTOMATION Telegram group.

Run modes: dry-run (default; plans + reports, no WA sends/adds, no status writes
from live actions) and live. Reuses zoho-cp-sync Zoho creds, the Baileys WA
session (via wa_bridge files), and the Telegram router (shared.notify).

Usage:
    python run.py                 # dry-run
    python run.py --live          # live
    python run.py --report-only   # just rebuild + resend today's report
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))     # agents-platform root
# Both must be importable: ROOT for 'shared.*', HERE for sibling modules
# (db, zoho, wa_bridge) when the platform runner loads this file by path.
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from shared import config as shared_config          # noqa: E402
from shared import log as shared_log                # noqa: E402
from shared import notify                           # noqa: E402

import db as cdb                                     # noqa: E402
import zoho as zoho_mod                              # noqa: E402
from wa_bridge import WaBridge                       # noqa: E402

log = shared_log.get_logger("wa-community")


def _cfg():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


def _p(rel):
    """Resolve a config-relative path under the agent dir."""
    return rel if os.path.isabs(rel) else os.path.join(HERE, rel)


def _today_str():
    return datetime.now().strftime("%d-%b-%Y")


def _now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _hours_since(iso_ts):
    if not iso_ts:
        return 1e9
    try:
        then = datetime.fromisoformat(iso_ts)
    except ValueError:
        return 1e9
    now = datetime.now(then.tzinfo) if then.tzinfo else datetime.now()
    return (now - then).total_seconds() / 3600.0


def build_report(stats, mode):
    lines = [
        "📊 WhatsApp Community Daily Report",
        "",
        f"Date: {_today_str()}" + ("  [DRY-RUN]" if mode == "dry-run" else ""),
        "",
        f"Invoices Checked:\n{stats['invoices']}",
        "",
        f"Unique Customers:\n{stats['unique_customers']}",
        "",
        f"Already in Community:\n{stats['already_in']}",
        "",
        f"Newly Joined (detected via link/roster — follow-ups stopped):\n{stats.get('joined_detected', 0)}",
    ]
    jd = stats.get("joined_detected_names") or []
    if jd:
        lines.append("")
        # Heading reflects whether welcomes actually went out this run (a backfill
        # run marks them joined but sends no welcome).
        heading = "Customers who joined (welcomed):" if stats.get("welcomes", 0) \
            else "Customers who joined (follow-ups stopped):"
        lines.append(heading)
        for item in jd:
            lines.append(f"- {item}")
    lines += [
        "",
        f"Welcome Messages Sent:\n{stats.get('welcomes', 0)}",
        "",
        f"New Members Added:\n{stats['added']}",
        "",
        f"Invitation Messages Sent:\n{stats['invites']}",
        "",
    ]
    for n in range(1, 8):
        lines.append(f"Reminder {n} Sent:\n{stats['reminders'].get(n, 0)}")
        lines.append("")
    lines += [
        f"Manual Follow-up Required:\n{stats['manual']}",
        "",
        f"No WhatsApp Number:\n{stats['no_number']}",
    ]
    nn = stats.get("no_number_list") or []
    if nn:
        lines.append("")
        lines.append("Customers missing a WhatsApp number (chase manually):")
        for item in nn:
            lines.append(f"- {item}")
    lines += [
        "",
        f"Errors:\n{stats['errors']}",
        "",
        "Completed Successfully ✅" if stats['errors'] == 0 else "Completed With Errors ⚠",
    ]
    return "\n".join(lines)


def manual_alert_text(name, phone):
    return (
        "⚠️ Manual Follow-up Required\n\n"
        f"Customer:\n{name}\n\n"
        f"Phone:\n{phone}\n\n"
        "Status:\nNot joined after 7 reminders.\n\n"
        "Please contact the customer manually."
    )


def _fetch_member_set(bridge, add_group, live, logger):
    """Fetch the Community's live member numbers ONCE per run.

    Returns a set of normalized number strings, or None if the roster could not
    be read (no group configured, Baileys timeout, or error). None means
    "membership unknown this run" — callers must NOT treat that as "not a
    member" (so a real member is never wrongly re-contacted or flagged manual on
    a transient failure). An empty set means the group was read and is empty.
    """
    if not add_group:
        logger.warning("no add_group_jid configured — cannot verify group membership this run")
        return None
    try:
        res = bridge.fetch_group_members(add_group)
    except Exception as e:
        logger.warning("group-members fetch raised: %s — membership unknown this run", e)
        return None
    if not res.get("ok"):
        logger.warning("group-members fetch failed (%s) — membership unknown this run",
                       res.get("detail"))
        return None
    members = set()
    for raw in res.get("numbers", []):
        norm = zoho_mod.normalize_mobile(raw)
        members.add(norm if norm else "".join(ch for ch in str(raw) if ch.isdigit()))
    logger.info("live roster: %d phone members (+%d lid-only, unmatchable)",
                len(members), res.get("lid_count", 0))
    return members


def _is_member(member_set, number):
    """True only if the roster was read AND this number is in it. Unknown roster
    (None) or no number -> False (caller then falls back to normal flow)."""
    if member_set is None or not number:
        return False
    return number in member_set


def _mark_joined_detected(conn, cfg, bridge, cid, name, number, stats, logger,
                          live=False, sends_this_run=0, max_sends=10 ** 9,
                          skip_welcome=False):
    """A customer found in the live roster (joined, possibly via invite link):
    mark joined, stop every future follow-up, and never flag manual.

    On the FIRST run this join is detected (status was not yet 'joined'), also:
      - record the name in stats['joined_detected_names'] so the daily report
        lists exactly who was newly detected as joined, and
      - send a one-time thank-you / welcome WhatsApp message (live mode only),
        guarded so it is sent once and never repeats on later runs.

    Returns the (possibly incremented) sends_this_run counter.
    """
    row = cdb.get_customer(conn, cid)
    already_joined = bool(row and row["community_status"] == "joined")
    welcome_pending = bool(row and (row["notes"] or "").find("welcome pending") >= 0)

    if already_joined and not welcome_pending:
        # already known joined AND already welcomed (or backfilled) on a prior
        # run — nothing to do.
        stats["already_in"] += 1
        return sends_this_run

    # Backfill mode: catching up members who joined days/weeks ago — a "welcome"
    # makes no sense. Mark joined + stop all follow-ups WITHOUT sending anything
    # and WITHOUT a "welcome pending" note, so no later run welcomes them either.
    # Checked FIRST so it also clears a stale pending-welcome without re-sending.
    if skip_welcome:
        if not (already_joined and welcome_pending):
            stats["joined_detected"] += 1
            stats.setdefault("joined_detected_names", []).append(name)
        cdb.set_status(conn, cid, "joined", joined_date=_now_iso(),
                       manual_followup=False, notes="joined via roster (backfill, no welcome)")
        logger.info("backfill: marked joined, no welcome: %s (%s)", name, number)
        return sends_this_run

    if already_joined and welcome_pending:
        # joined on a prior run but the welcome never got out (timeout/fail) —
        # retry the welcome only; do NOT re-count as a newly-detected join.
        logger.info("retrying pending welcome for %s (%s)", name, number)
    else:
        # First time we see this customer in the roster -> newly detected join.
        stats["joined_detected"] += 1
        stats.setdefault("joined_detected_names", []).append(name)
        logger.info("detected joined via roster: %s (%s) — follow-ups stopped", name, number)

    welcome_tpl = cfg.get("messages", {}).get("welcome")
    welcomed = False
    if welcome_tpl and number and live and sends_this_run < max_sends:
        try:
            msg = welcome_tpl.format(name=name)
            res = bridge.send_text(number, msg)
            sends_this_run += 1
            if res.get("ok"):
                welcomed = True
                stats["welcomes"] = stats.get("welcomes", 0) + 1
                logger.info("welcome message sent to %s (%s)", name, number)
            elif res.get("timeout"):
                # Unknown delivery — still mark joined (follow-ups MUST stop), but
                # record not-welcomed so a future run can retry the welcome once.
                logger.warning("welcome TIMEOUT for %s (%s) — joined anyway, welcome will retry",
                               name, number)
            else:
                logger.warning("welcome send failed %s: %s", number, res.get("detail"))
        except Exception as e:
            logger.warning("welcome send raised for %s: %s", number, e)
    elif welcome_tpl and not live:
        logger.info("[dry-run] would send welcome to %s (%s)", name, number)

    # Status note records whether the welcome went out, so a timed-out/failed
    # welcome can be retried on a later run (status stays 'joined' either way —
    # membership detection must never be undone by a welcome-send hiccup).
    note = "joined (welcomed)" if welcomed else "joined via roster (welcome pending)"
    cdb.set_status(conn, cid, "joined", joined_date=_now_iso(),
                   manual_followup=False, notes=note)
    return sends_this_run


def _process_customer(conn, cfg, bridge, cid, name, number, src, first_date,
                      live, attempt_add, add_group, link, stats,
                      sends_this_run, max_sends, member_set, skip_welcome=False):
    """Add-or-invite ONE customer. Shared by the pending-retry pass and the
    new-invoice pass so both behave identically. Returns the updated
    sends_this_run counter.

    A customer still in 'pending' after this (no number, or a timed-out
    add/invite) is left pending on purpose -- the next day's run retries it.
    """
    cdb.upsert_customer(conn, cid, name, number, src, first_date)
    row = cdb.get_customer(conn, cid)

    # A customer the owner approved for skip is permanently out of the loop:
    # never add/invite it AND never list it as "chase manually" in the report.
    if row["community_status"] == "skipped":
        return sends_this_run

    # LIVE MEMBERSHIP CHECK — the fix. BEFORE any add/invite/reminder decision,
    # if this number is in the group's live roster the customer has joined
    # (directly OR via the invite link). Mark joined, stop all follow-ups, clear
    # any manual flag, and send nothing — regardless of the stored status. This
    # catches customers who were stuck in 'invited'/'manual' only because the
    # old code never checked the real roster.
    if _is_member(member_set, number):
        sends_this_run = _mark_joined_detected(
            conn, cfg, bridge, cid, name, number, stats, log,
            live=live, sends_this_run=sends_this_run, max_sends=max_sends,
            skip_welcome=skip_welcome)
        return sends_this_run

    if row["community_status"] == "joined":
        stats["already_in"] += 1
        return sends_this_run

    if not number:
        # A no-number customer is seen in BOTH the pending-retry pass and the
        # new-invoice pass in the same run, so guard against double-counting:
        # record the name (and increment the count) only once per run.
        if name not in stats["no_number_list"]:
            stats["no_number"] += 1
            stats["no_number_list"].append(name)
        cdb.set_status(conn, cid, row["community_status"], notes="no WhatsApp number")
        return sends_this_run

    # only 'pending' customers get first-contact (add/invite) here; 'invited'
    # customers are handled by the reminder pass.
    if row["community_status"] != "pending":
        return sends_this_run

    added = False
    res = {}
    if attempt_add:
        if live and sends_this_run < max_sends:
            res = bridge.add_to_community(number, add_group)
            sends_this_run += 1
            # A Baileys timeout is UNKNOWN, not a refusal: leave pending so the
            # next run re-attempts and gets a clean 200/409.
            if res.get("timeout"):
                log.warning("auto-add TIMEOUT for %s (%s) — left pending, will retry next run",
                            name, number)
                return sends_this_run
            added = bool(res.get("ok"))
            if not added:
                log.info("auto-add refused for %s (%s): %s", name, number, res.get("detail"))
        elif not live:
            log.info("[dry-run] would attempt auto-add %s (%s)", name, number)

    if added:
        if res.get("code") == 409:
            stats["already_in"] += 1
            cdb.set_status(conn, cid, "joined", joined_date=_now_iso(),
                           notes="already in community")
        else:
            stats["added"] += 1
            cdb.set_status(conn, cid, "joined", joined_date=_now_iso(),
                           notes="auto-added")
    else:
        # Scenario 2: send personal invite link
        msg = cfg["messages"]["invite"].format(name=name, link=link)
        if live and sends_this_run < max_sends:
            res = bridge.send_text(number, msg)
            sends_this_run += 1
            if res.get("timeout"):
                log.warning("invite TIMEOUT for %s (%s) — left pending, will retry next run",
                            name, number)
                return sends_this_run
            if res.get("ok"):
                stats["invites"] += 1
                cdb.set_status(conn, cid, "invited", invite_sent_date=_now_iso(),
                               reminder_count=0, notes="invite sent")
            else:
                stats["errors"] += 1
                log.warning("invite send failed %s: %s", number, res.get("detail"))
        elif not live:
            stats["invites"] += 1
            log.info("[dry-run] would send invite to %s (%s)", name, number)

    return sends_this_run


def _resolve_number(client, conn, cid, fallback_name, cc):
    """Resolve a customer's WhatsApp number, preferring a stored one, else a
    fresh Zoho contact fetch. Returns (number, source, name)."""
    existing = cdb.get_customer(conn, cid)
    if existing and existing["mobile"]:
        return existing["mobile"], existing["number_source"], (existing["customer_name"] or fallback_name)
    contact = client.fetch_customer(cid)
    dn = contact.get("contact_name") or fallback_name or ""
    name = contact.get("contact_name") or fallback_name or dn
    number, src = zoho_mod.extract_number(dn, contact.get("phone"), contact.get("mobile"), cc)
    return number, src, name


def run(mode):
    cfg = _cfg()
    emergency = bool(cfg["run"].get("emergency_stop"))
    live = (mode == "live") and not emergency
    # One-off backfill switch: mark already-present members joined + stop their
    # follow-ups, but DON'T send a welcome (they joined days/weeks ago). Normal
    # runs omit the flag, so genuinely-new joins still get welcomed.
    skip_welcome = "--skip-welcome" in sys.argv
    cc = cfg["whatsapp"].get("country_code", "91")
    link = cfg["community"].get("invite_link", "")
    add_group = cfg["community"].get("add_group_jid", "")
    attempt_add = bool(cfg["community"].get("attempt_auto_add")) and bool(add_group)

    conn = cdb.connect(_p(os.path.join("data", cdb.DB_FILENAME)))
    bridge = WaBridge(
        _p(cfg["whatsapp"]["commands_file"]),
        _p(cfg["whatsapp"]["results_file"]),
        wait_secs=cfg["whatsapp"].get("result_wait_secs", 120),
        logger=log,
    )

    stats = {"invoices": 0, "unique_customers": 0, "already_in": 0, "added": 0,
             "invites": 0, "reminders": {}, "manual": 0, "no_number": 0,
             "no_number_list": [], "errors": 0, "joined_detected": 0,
             "joined_detected_names": [], "welcomes": 0}
    sends_this_run = 0
    max_sends = cfg["whatsapp"].get("max_sends_per_run", 150)

    # ---- fetch the LIVE Community roster ONCE per run ----
    # The single source of truth for "is this customer in the group". It is read
    # from WhatsApp fresh every run (READ-ONLY — sends nothing), so a customer who
    # joined via the invite link since the last run is detected and their
    # follow-ups stop immediately. Membership is checked against THIS set in the
    # pending pass, the new-invoice pass, the reminder pass AND before any manual
    # flag — so a member is never re-invited, re-reminded, or wrongly flagged.
    # member_set is None (not empty) when the roster could not be fetched, so we
    # can tell "definitely not a member" from "unknown this run" and never mark a
    # real member as manual on a transient failure.
    member_set = _fetch_member_set(bridge, add_group, live, log)

    # ---- 1. Zoho: fetch invoices since high-water mark ----
    try:
        creds = zoho_mod.load_credentials(
            os.environ.get("ZOHO_CREDENTIALS", cfg["zoho"]["credentials_path"]),
            shared_config.env,
        )
        client = zoho_mod.ZohoClient(
            creds,
            timeout=cfg["zoho"].get("http_timeout_secs", 90),
            retries=cfg["zoho"].get("http_retries", 4),
            backoff=cfg["zoho"].get("http_backoff_secs", 5),
            logger=log,
        )
        client.refresh_token()
    except Exception as e:
        log.error("Zoho init failed: %s", e)
        notify.send(f"⚠️ WhatsApp Community agent: Zoho connection FAILED.\n{e}",
                    group=cfg["notifications"]["group"])
        return {"error": str(e)}

    last_date = cdb.get_meta(conn, "last_invoice_date")
    if not last_date:
        lb = cfg["zoho"].get("lookback_days_first_run", 1)
        last_date = (datetime.now() - timedelta(days=lb)).strftime("%Y-%m-%d")

    try:
        invoices = client.fetch_invoices_since(last_date, cfg["zoho"].get("invoice_page_size", 200))
    except Exception as e:
        log.error("invoice fetch failed: %s", e)
        notify.send(f"⚠️ WhatsApp Community agent: invoice fetch FAILED.\n{e}",
                    group=cfg["notifications"]["group"])
        return {"error": str(e)}

    stats["invoices"] = len(invoices)
    unique = zoho_mod.unique_billed_customers(invoices)
    stats["unique_customers"] = len(unique)
    log.info("fetched %d invoices since %s -> %d unique customers",
             len(invoices), last_date, len(unique))

    newest_date = last_date
    for cid, meta in unique.items():
        if meta["first_date"] and meta["first_date"] > newest_date:
            newest_date = meta["first_date"]

    # ---- 2. PENDING RETRY PASS (from prior runs) ----
    # Customers seen on an earlier day but still 'pending' (no number back then,
    # or a timed-out add/invite). Re-check each: if a number is now in Zoho they
    # get added/invited; if still none they stay pending for tomorrow. This is
    # what guarantees no billed customer is ever permanently skipped.
    pending_rows = cdb.customers_pending(conn)
    if pending_rows:
        log.info("pending-retry pass: %d customer(s) carried over from prior runs",
                 len(pending_rows))
    retried = 0
    for prow in pending_rows:
        pcid = prow["customer_id"]
        try:
            # always re-fetch from Zoho in case a number was added since
            number, src, name = _resolve_number(client, conn, pcid,
                                                 prow["customer_name"], cc)
            # if we had NO number before and Zoho still has none, skip the
            # (already-counted) churn but keep it pending.
            before = sends_this_run
            sends_this_run = _process_customer(
                conn, cfg, bridge, pcid, name, number, src,
                prow["first_invoice_date"], live, attempt_add, add_group,
                link, stats, sends_this_run, max_sends, member_set,
                skip_welcome=skip_welcome)
            if sends_this_run > before:
                retried += 1
        except Exception as e:
            stats["errors"] += 1
            log.exception("pending retry for %s failed: %s", pcid, e)
    if pending_rows:
        log.info("pending-retry pass done: %d acted on this run", retried)

    # ---- 3. process each newly-billed customer ----
    for cid, meta in unique.items():
        try:
            number, src, name = _resolve_number(client, conn, cid,
                                                 meta["customer_name"], cc)
            sends_this_run = _process_customer(
                conn, cfg, bridge, cid, name, number, src,
                meta["first_date"], live, attempt_add, add_group,
                link, stats, sends_this_run, max_sends, member_set,
                skip_welcome=skip_welcome)
        except Exception as e:
            stats["errors"] += 1
            log.exception("customer %s failed: %s", cid, e)

    # ---- 4. reminder pass for 'invited' customers ----
    rem_cfg = cfg["reminders"]
    min_gap = rem_cfg.get("min_hours_between", 20)
    max_rem = rem_cfg.get("max_reminders", 7)
    for row in cdb.customers_awaiting_reminder(conn):
        try:
            # LIVE MEMBERSHIP CHECK before EACH reminder — if the customer joined
            # (directly or via the invite link) since the last run, stop now:
            # mark joined, no reminder, never flag manual.
            if _is_member(member_set, row["mobile"]):
                sends_this_run = _mark_joined_detected(
                    conn, cfg, bridge, row["customer_id"], row["customer_name"],
                    row["mobile"], stats, log,
                    live=live, sends_this_run=sends_this_run, max_sends=max_sends,
                    skip_welcome=skip_welcome)
                continue
            # spacing: don't double-send within the day
            if _hours_since(row["last_reminder_date"] or row["invite_sent_date"]) < min_gap:
                continue
            next_n = (row["reminder_count"] or 0) + 1
            if next_n > max_rem:
                # already past limit without flag — flag now (only after confirming
                # above that they are NOT in the roster)
                sends_this_run = _flag_manual(
                    conn, cfg, row, live, stats, member_set,
                    bridge=bridge, sends_this_run=sends_this_run, max_sends=max_sends,
                    skip_welcome=skip_welcome)
                continue

            msg = cfg["messages"]["reminder"].format(
                name=row["customer_name"], n=next_n, link=link)
            if live and sends_this_run < max_sends:
                res = bridge.send_text(row["mobile"], msg)
                sends_this_run += 1
                if res.get("timeout"):
                    # Unknown — don't advance reminder_count, retry next run.
                    log.warning("reminder %d TIMEOUT for %s — will retry next run",
                                next_n, row["mobile"])
                    continue
                if res.get("ok"):
                    cdb.set_status(conn, row["customer_id"], "invited",
                                   reminder_count=next_n, last_reminder_date=_now_iso())
                    stats["reminders"][next_n] = stats["reminders"].get(next_n, 0) + 1
                else:
                    stats["errors"] += 1
                    log.warning("reminder %d failed %s: %s", next_n, row["mobile"], res.get("detail"))
                    continue
            elif not live:
                stats["reminders"][next_n] = stats["reminders"].get(next_n, 0) + 1
                log.info("[dry-run] would send reminder %d to %s", next_n, row["customer_name"])
                next_n = next_n  # no DB write in dry-run

            # after the LAST reminder, flag manual + alert
            if live and next_n >= max_rem:
                sends_this_run = _flag_manual(
                    conn, cfg, cdb.get_customer(conn, row["customer_id"]),
                    live, stats, member_set,
                    bridge=bridge, sends_this_run=sends_this_run, max_sends=max_sends,
                    skip_welcome=skip_welcome)
        except Exception as e:
            stats["errors"] += 1
            log.exception("reminder for %s failed: %s", row["customer_id"], e)

    # ---- advance the high-water mark ----
    if live:
        cdb.set_meta(conn, "last_invoice_date", newest_date)

    # ---- 5. daily report to Telegram ----
    report = build_report(stats, "live" if live else "dry-run")
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    cdb.record_run(conn, run_id, "live" if live else "dry-run",
                   {"stats": {**stats, "reminders": {str(k): v for k, v in stats["reminders"].items()}},
                    "last_invoice_date": newest_date})
    notify.send(report, group=cfg["notifications"]["group"])
    _persist_report(report, run_id)
    log.info("run complete (%s): %s", "live" if live else "dry-run", json.dumps(stats, default=str))
    conn.close()
    return {"stats": stats, "report": report}


def _flag_manual(conn, cfg, row, live, stats, member_set=None,
                 bridge=None, sends_this_run=0, max_sends=10 ** 9,
                 skip_welcome=False):
    if row["manual_followup"]:
        return sends_this_run
    # FINAL safety net: never flag a customer who is actually in the group. If the
    # live roster was read this run and this number is in it, they joined — mark
    # joined (+ welcome) instead of raising a false "Manual Follow-up Required".
    if _is_member(member_set, row["mobile"]):
        sends_this_run = _mark_joined_detected(
            conn, cfg, bridge, row["customer_id"], row["customer_name"],
            row["mobile"], stats, log,
            live=live, sends_this_run=sends_this_run, max_sends=max_sends,
            skip_welcome=skip_welcome)
        return sends_this_run
    cdb.set_status(conn, row["customer_id"], "manual", manual_followup=True,
                   manual_flagged_date=_now_iso(), notes="7 reminders, not joined")
    stats["manual"] += 1
    notify.send(manual_alert_text(row["customer_name"], row["mobile"]),
                group=cfg["notifications"]["group"])
    log.info("flagged manual follow-up: %s (%s)", row["customer_name"], row["mobile"])
    return sends_this_run


def _persist_report(report, run_id):
    logs = os.path.join(HERE, "logs")
    os.makedirs(logs, exist_ok=True)
    with open(os.path.join(logs, "latest_report.txt"), "w", encoding="utf-8") as f:
        f.write(report)
    with open(os.path.join(logs, f"report_{run_id}.txt"), "w", encoding="utf-8") as f:
        f.write(report)


def main():
    # Mode resolution order:
    #   1. explicit CLI flag --live / --dry-run (wins; used for manual runs)
    #   2. config.json run.mode (what the platform scheduler honors, since
    #      run_agent.py calls main() with NO argv)
    if "--live" in sys.argv:
        mode = "live"
    elif "--dry-run" in sys.argv:
        mode = "dry-run"
    else:
        mode = _cfg()["run"].get("mode", "dry-run")
    out = run(mode)
    if "--report-only" in sys.argv:
        print(out.get("report", ""))
    else:
        print(json.dumps({"mode": mode, **{k: v for k, v in out.items() if k != "report"}},
                         indent=2, default=str))


if __name__ == "__main__":
    main()
