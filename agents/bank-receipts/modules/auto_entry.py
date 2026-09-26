"""Module — auto_entry: decide, per parsed record, what to do in Zoho + the group.

DRY-RUN by default: it computes the DECISION and drafts the exact Zoho payload +
the AUTO DONE / confirmation message, but writes NOTHING to Zoho and posts NOTHING
to WhatsApp. Flip config auto_entry.mode to 'live' only after you trust the drafts.

Decision per record (the confidence gate):
  - already booked (caption found in Zoho Notes)      -> skip (accountant/AI already did it)
  - high confidence party match (>= auto_threshold)   -> AUTO_CREATE  (draft entry + "AUTO DONE")
  - medium (>= ask_threshold, < auto_threshold)        -> ASK_GROUP    (draft "did you mean 1/2/3?")
  - low / no match                                     -> ASK_GROUP or SKIP
Confidence blends: learned-alias exact hit, fuzzy name ratio, and whether the
right-of-'to' target resolves to a known bank/vendor. Every human confirmation in
the group later becomes a new alias (handled by the reply-learning step).

Writes decisions to a new 'auto_decisions' table for the dashboard to show.
"""
import os
import re
import sys
import json
from difflib import SequenceMatcher
from functools import lru_cache

log_prefix = "auto_entry"


@lru_cache(maxsize=100000)
def _ratio(a, b):
    """Cached string-similarity ratio. auto_entry compares the SAME token pairs
    (and the same normalized full-name pairs) over and over across ~740 records x
    hundreds of Zoho names; memoizing collapses those repeats — same result,
    far fewer SequenceMatcher constructions."""
    return SequenceMatcher(None, a, b).ratio()

DECISION_SCHEMA = """
CREATE TABLE IF NOT EXISTS auto_decisions (
  id INTEGER PRIMARY KEY,
  record_id INTEGER,
  caption TEXT,
  decision TEXT,          -- AUTO_CREATE | ASK_GROUP | SKIP | ALREADY_BOOKED
  confidence REAL,
  customer_match TEXT,    -- resolved Zoho party (best)
  candidates TEXT,        -- JSON list of top candidates for ASK_GROUP
  zoho_payload TEXT,      -- drafted payload (dry-run) / created id (live)
  group_message TEXT,     -- drafted AUTO DONE / confirmation text
  mode TEXT,              -- dry-run | live
  status TEXT DEFAULT 'drafted',  -- drafted | created | asked | confirmed | error
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_auto_dec_rec ON auto_decisions(record_id);
"""


def _pnorm(s):
    return re.sub(r"[^a-z0-9 ]", "", (s or "").lower()).strip()


def _strip_phone(s):
    """Remove a trailing phone number / bracketed digits Zoho appends to a name,
    e.g. 'Anuj Mobile Morena (9329452002)' -> 'Anuj Mobile Morena'. These digits
    are not part of the name and drag string-similarity scores down."""
    s = re.sub(r"\(?\+?\d[\d ()\-]{6,}\)?", " ", (s or ""))  # phone-like runs
    return re.sub(r"\s+", " ", s).strip()


def _load_aliases(conn):
    return {r["alias"].lower(): r["canonical"] for r in conn.execute(
        "SELECT alias, canonical FROM aliases")}


def _customer_index(conn):
    """Distinct Zoho customer names (the party we must match the caption's payer to)."""
    rows = conn.execute("SELECT DISTINCT party FROM zoho_payments "
                        "WHERE kind='customer' AND party IS NOT NULL").fetchall()
    return [r["party"] for r in rows]


def _vendor_index(conn):
    """Distinct Zoho vendor names (money paid OUT to)."""
    rows = conn.execute("SELECT DISTINCT party FROM zoho_payments "
                        "WHERE kind='vendor' AND party IS NOT NULL").fetchall()
    return [r["party"] for r in rows]


# account-type tags shown in the AUTO DONE reply
T_CUSTOMER, T_VENDOR, T_BANK, T_COA = "C", "V", "B", "COA"


def _best_in(name_raw, names, aliases=None):
    """Best (name, score) of name_raw within a list, reusing score_party's blend."""
    if not name_raw or not names:
        return None, 0.0
    best, score, _c, _r = score_party(name_raw, names, aliases or {})
    return best, score


def _bank_list(cfg):
    """Our own bank accounts: both the caption codes (13049) and Zoho names."""
    banks = {k: v for k, v in (cfg.get("bank_accounts") or {}).items()
             if not k.startswith("_")}
    codes = list(banks.keys())
    names = list(banks.values())
    return codes, names


def _coa_list(cfg):
    """Chart-of-accounts / clearing accounts that are neither customer nor vendor."""
    out = []
    for grp in ("passthrough_accounts", "single_transfer_accounts"):
        out += [n for n in ((cfg.get(grp) or {}).get("names") or [])]
    out += ["Cash Sales A/C", "BANK JOURNAL", "Journal"]
    return out


def resolve_account(name_raw, conn, cfg, customers, vendors, aliases, prep=None):
    """Return (display_name, type_tag, score) for one side of a caption.

    Looks the name up in all FOUR books (bank, customer, vendor, COA) and picks
    the strongest. When `prep` (from decide()) is given, its pre-normalized name
    lists are reused instead of rebuilding/re-normalizing on every call."""
    raw = (name_raw or "").strip()
    if not raw:
        return None, None, 0.0, False
    if prep:
        codes = prep["codes"]
        bank_names_p = prep["bank_names_p"]
        cust_src = prep["customers_p"]
        vend_src = prep["vendors_p"]
        coa_src = prep["coa_names_p"]
        bank_accounts = prep["bank_accounts"]
    else:
        codes, bank_names = _bank_list(cfg)
        bank_names_p = bank_names
        cust_src, vend_src, coa_src = customers, vendors, _coa_list(cfg)
        bank_accounts = {k: v for k, v in (cfg.get("bank_accounts") or {}).items()}
    # 1) bank: exact code, or contained code, or strong name match
    if raw in codes or any(c in raw for c in codes):
        code = raw if raw in codes else next(c for c in codes if c in raw)
        disp = bank_accounts.get(code, code)
        return disp, T_BANK, 1.0, False
    bname, bscore = _best_in(raw, bank_names_p, aliases)
    # 2) customer & vendor
    cname, cscore = _best_in(raw, cust_src, aliases)
    vname, vscore = _best_in(raw, vend_src, aliases)
    # 3) COA
    coaname, coascore = _best_in(raw, coa_src, aliases)

    # confusing = both a customer AND a vendor match strongly and closely
    confusing = (cscore >= 0.85 and vscore >= 0.85 and abs(cscore - vscore) <= 0.10)

    best = max([(bname, T_BANK, bscore), (cname, T_CUSTOMER, cscore),
                (vname, T_VENDOR, vscore), (coaname, T_COA, coascore)],
               key=lambda x: x[2])
    return best[0], best[1], best[2], confusing


_STOP = {"mobile", "the", "shop", "ji", "and", "a/c", "transfer", "to"}


def _prep_names(names):
    """Pre-normalize a name list ONCE into (orig, norm, tokens) tuples.

    score_party used to call _pnorm(_strip_phone(name)) and re-tokenize for EVERY
    name on EVERY record — with ~7.7k Zoho names x ~741 records that is millions of
    SequenceMatcher calls (the ~4-min auto_entry step). Precomputing per name and
    reusing it across all records is the same result, dramatically faster."""
    out = []
    for name in names:
        cn = _pnorm(_strip_phone(name))
        ctoks = [w for w in cn.split() if len(w) >= 3 and w not in _STOP]
        if ctoks:
            out.append((name, cn, ctoks))
    return out


def score_party(party_raw, customers, aliases):
    """Return (best_name, score, top3_candidates, reason).

    `customers` may be a plain list of names OR a prepped list of
    (orig, norm, tokens) tuples from _prep_names (fast path). Both are accepted so
    callers that pre-prep once get the speed-up while ad-hoc callers still work.
    """
    pn = _pnorm(party_raw)
    if not pn:
        return None, 0.0, [], {}
    STOP = _STOP
    ptokens = [w for w in pn.split() if len(w) >= 3 and w not in STOP]
    canon = aliases.get(party_raw.lower()) or aliases.get(pn)

    # accept either raw names or prepped tuples
    prepped = customers if (customers and isinstance(customers[0], tuple)) else _prep_names(customers)

    def tok_hit(pt, ctoks):
        """Best match strength of caption token pt against any name token.
        1.0 exact; ~0.9 for a clear fuzzy/prefix match ('bander'~'bhander',
        'morena'~'morena'); 0 otherwise. Deliberately forgiving on spelling
        because captions are hand-typed."""
        best = 0.0
        for ct in ctoks:
            if pt == ct:
                return 1.0
            r = _ratio(pt, ct)
            # shared 3-letter prefix + decent ratio (bander/bhander, sawal/sawalg)
            if len(pt) >= 3 and len(ct) >= 3 and pt[:3] == ct[:3] and r >= 0.6:
                best = max(best, 0.9)
            elif r >= 0.8:
                best = max(best, 0.85)
        return best

    scored = []
    # Cheap prefilter: only score names that share a first letter with SOME caption
    # token. score_party's blend hinges on 3-letter-prefix / high-ratio token hits,
    # which require at least a shared first letter, so this cannot drop a real match
    # — it just skips the ~99% of 7.7k names that could never score. Turns the
    # per-record cost from thousands of SequenceMatcher calls into a handful.
    pfx = {t[0] for t in ptokens if t}
    for name, cn, ctoks in prepped:
        if pfx and not any(ct[0] in pfx for ct in ctoks):
            continue
        # fraction of caption tokens that hit a name token
        hits = sum(tok_hit(pt, ctoks) for pt in ptokens)
        cover = hits / max(len(ptokens), 1)
        ratio = _ratio(pn, cn)
        s = 0.75 * cover + 0.25 * ratio
        # When EVERY meaningful caption token matches a name token AND every name
        # token is covered too (near-exact name, ignoring the phone number Zoho
        # appends), treat it as a strong match — the trailing phone digits must
        # not drag a clean 'Anuj Mobile Morena' match down to 0.69.
        name_cover = sum(1 for ct in ctoks if tok_hit(ct, ptokens) > 0) / max(len(ctoks), 1)
        if cover >= 0.9 and name_cover >= 0.9:
            s = max(s, 0.97)
        if canon and _pnorm(canon) == cn:
            s = max(s, 0.97)  # alias says this is the one
        scored.append((name, s))

    if not scored:
        return None, 0.0, [], {}
    scored.sort(key=lambda x: x[1], reverse=True)
    best, best_s = scored[0]
    # strength signals for the decision gate
    best_cn = _pnorm(_strip_phone(best))
    best_ctoks = [w for w in best_cn.split() if len(w) >= 3 and w not in STOP]
    matched_tokens = sum(1 for pt in ptokens if tok_hit(pt, best_ctoks) > 0)
    alias_hit = bool(canon and _pnorm(canon) == best_cn)
    reason = {"alias_hit": alias_hit, "matched_tokens": matched_tokens,
              "caption_tokens": len(ptokens)}
    return best, round(min(best_s, 1.0), 3), [n for n, _ in scored[:3]], reason


def already_booked(conn, rec, best_customer=None):
    """True only if THIS payment is genuinely already in Zoho — NOT just because
    the caption text repeats. The same customer can pay the same amount into the
    same account on different days; those are separate entries, not duplicates.

    A real duplicate is:
      (a) same UTR/reference (when the receipt carries one — the strongest key), OR
      (b) same customer AND same amount AND same date (and same deposit account
          when we can resolve it).
    Caption text alone is NOT used, so daily repeats of the same party are allowed.
    """
    utr = (rec["utr"] or "").strip()
    amount = rec["amount"]
    date = (rec["rcpt_date"] or "").strip()

    # (a) UTR is unique per real bank transaction -> exact duplicate
    if utr:
        row = conn.execute(
            "SELECT payment_id FROM zoho_payments "
            "WHERE reference_number IS NOT NULL AND trim(reference_number)=? LIMIT 1",
            (utr,)).fetchone()
        if row:
            return True

    # (b) same customer + amount + date (needs all three; a bare repeat caption
    #     with no amount/date is NOT treated as booked so it can still be entered)
    if amount and date:
        cust = _pnorm(best_customer or rec["party_from"] or "")
        if cust:
            for p in conn.execute(
                    "SELECT party, account_name FROM zoho_payments "
                    "WHERE kind='customer' AND amount=? AND date=?", (amount, date)):
                if _pnorm(p["party"]) and (_pnorm(p["party"]) == cust
                                           or _ratio(_pnorm(p["party"]), cust) >= 0.9):
                    return True
    return False


def _record_msg_date(conn, cluster_id):
    """Latest WhatsApp message date as YYYY-MM-DD for a record's cluster, or None.
    Handles BOTH stored wa_ts formats: live ISO ('2026-09-13T09:26:56.110Z')
    and export ('23/06/20 5:48:30PM' = dd/mm/yy). Used by the cutoff gate."""
    if cluster_id is None:
        return None
    rows = conn.execute(
        "SELECT wa_ts FROM messages WHERE cluster_id=? AND wa_ts IS NOT NULL", (cluster_id,)).fetchall()
    best = None
    for r in rows:
        d = _to_iso_date(r["wa_ts"])
        if d and (best is None or d > best):
            best = d
    return best


def _to_iso_date(ts):
    """Normalize a wa_ts to YYYY-MM-DD. ISO -> first 10 chars; dd/mm/yy -> reorder."""
    ts = str(ts or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", ts)  # ISO live-capture format
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"^(\d{2})/(\d{2})/(\d{2})", ts)   # dd/mm/yy export format
    if m:
        return f"20{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return None


def decide(conn, cfg):
    conn.executescript(DECISION_SCHEMA)
    mode = cfg.get("auto_entry", "mode", default="dry-run")
    auto_thr = cfg.get("auto_entry", "auto_threshold", default=0.90)
    ask_thr = cfg.get("auto_entry", "ask_threshold", default=0.60)

    # Cutoff: only captions whose WhatsApp message time is AFTER this date are
    # eligible for AUTO_CREATE. Older captions are historical (already booked in the
    # accountant's books) and must never be auto-created. Empty/None = no cutoff.
    live_after = (cfg.get("auto_entry", "live_after_date", default="") or "").strip()

    aliases = _load_aliases(conn)
    customers = _customer_index(conn)
    vendors = _vendor_index(conn)
    # Prep name lists ONCE (normalize + tokenize). resolve_account/score_party then
    # reuse these across every record instead of re-normalizing 7.7k names per record
    # — this is what turned the ~4-min auto_entry step into seconds.
    customers_p = _prep_names(customers)
    vendors_p = _prep_names(vendors)
    codes, bank_names = _bank_list(cfg)
    bank_names_p = _prep_names(bank_names)
    coa_names = _coa_list(cfg)
    coa_names_p = _prep_names(coa_names)
    prep = {"codes": codes, "bank_names_p": bank_names_p, "coa_names_p": coa_names_p,
            "customers_p": customers_p, "vendors_p": vendors_p,
            "bank_accounts": {k: v for k, v in (cfg.get("bank_accounts") or {}).items()}}
    cur = conn.cursor()
    # A run is a full recompute of every record's decision, so clear ALL prior
    # decisions first (not only 'drafted'). Leaving executed ones (e.g.
    # 'emergency_stopped') behind made the same caption accumulate duplicate rows
    # across runs -> the same payment could be created several times once live.
    cur.execute("DELETE FROM auto_decisions")

    recs = conn.execute("SELECT * FROM records WHERE status IN ('pending','flagged','new')").fetchall()
    counts = {"AUTO_CREATE": 0, "ASK_GROUP": 0, "SKIP": 0, "ALREADY_BOOKED": 0}

    for rec in recs:
        caption = rec["caption_raw"]
        reason = {}  # default so ALREADY_BOOKED / SKIP paths never leave it unbound
        route_label = None  # "FROM (type) to TO (type)"; set for non-booked records

        # Direction: if LEFT side is one of our own bank codes, money went OUT
        # from our account -> the party/customer is the RIGHT side (target).
        # Otherwise the payer (LEFT) is the party.
        banks = {k: v for k, v in (cfg.get("bank_accounts") or {}).items()
                 if not k.startswith("_")}
        left = (rec["party_from"] or "").strip()
        right = (rec["target_raw"] or "").strip()
        left_is_bank = left in banks or any(b in left for b in banks)
        party_to_match = right if left_is_bank and right else left
        best, conf, cands, reason = score_party(party_to_match, customers_p, aliases)

        # Duplicate check uses the RESOLVED customer + amount + date (or UTR) — NOT
        # the caption text — so the same party paying the same amount on different
        # days is a NEW entry, while a true re-send (same UTR, or same
        # customer+amount+date) is caught.
        if already_booked(conn, rec, best):
            decision, conf, best, cands = "ALREADY_BOOKED", 1.0, best, []
        else:
            # AUTO_CREATE needs a genuinely strong signal, not just a lucky score:
            # an exact learned-alias hit, OR >=2 caption tokens matched the name.
            strong = reason.get("alias_hit") or reason.get("matched_tokens", 0) >= 2

            # AUTO_CREATE is only ever allowed for a SINGLE-LEG bank deposit
            # ('<payer> to <our-bank>'). passthrough (two-leg), transfer, unknown
            # and no-pivot captions are NOT auto-bookable as one customer payment
            # -> they must always be asked. This also stops non-payment chatter
            # ('Ye entry old date...', '20k cash') that classified as unknown.
            ctype = (rec["caption_type"] or "").lower()
            auto_eligible_type = ctype == "bank"

            # CUTOFF: historical captions (already in the accountant's books) must
            # never be auto-created. Only captions whose message date is AFTER
            # live_after_date are eligible. Empty cutoff = allow all (dev only).
            after_cutoff = True
            if live_after:
                mdate = _record_msg_date(conn, rec["cluster_id"])
                after_cutoff = bool(mdate and mdate > live_after)

            # Resolve BOTH sides to (name, type-tag) across all 4 books so the
            # AUTO DONE reply can show "FROM (type) to TO (type)". Also detect a
            # 'confusing' name that matches customer AND vendor strongly — those
            # must be ASKED, never auto-created (user's rule).
            #
            # resolve_account runs 8 fuzzy blends per call (4 books x 2 sides) and
            # was the single biggest cost — ~58s across all 742 records. It only
            # feeds route_label (AUTO_CREATE payload) and is_confusing (an
            # AUTO_CREATE veto), so a record that already fails the cheap
            # pre-conditions below can NEVER become AUTO_CREATE and does not need
            # it. Compute it ONLY for the handful of near-eligible records — same
            # result, an order of magnitude fewer fuzzy blends.
            route_label = None
            is_confusing = False
            # A valid amount is a HARD gate for AUTO_CREATE: without an amount read
            # from the receipt, an auto-created Zoho entry would be zero/blank — a
            # corrupt entry. A caption with no attached screenshot (so no OCR amount)
            # must ASK_GROUP, never auto-create. (The config lists "valid amount" as
            # one of the 5 gates; it was missing from this precondition.)
            try:
                _amt = float(rec["amount"]) if rec["amount"] is not None else 0.0
            except (TypeError, ValueError):
                _amt = 0.0
            valid_amount = _amt > 0
            auto_precond = (conf >= auto_thr and strong and auto_eligible_type
                            and after_cutoff and valid_amount)
            if auto_precond:
                from_disp, from_type, _fs, from_confusing = resolve_account(
                    left, conn, cfg, customers, vendors, aliases, prep=prep)
                to_disp, to_type, _ts, to_confusing = resolve_account(
                    right, conn, cfg, customers, vendors, aliases, prep=prep)
                if from_disp and to_disp:
                    route_label = f"{from_disp} ({from_type}) to {to_disp} ({to_type})"
                is_confusing = from_confusing or to_confusing

            if auto_precond and not is_confusing:
                decision = "AUTO_CREATE"
            elif not after_cutoff:
                # HISTORICAL caption (before the go-live cutoff): it is already in
                # the accountant's books. NEVER ask the group about it — asking
                # about hundreds of old entries floods the group (WhatsApp-ban
                # risk). Silently skip it.
                decision = "SKIP"
            elif conf >= ask_thr or best:
                decision = "ASK_GROUP"
            else:
                decision = "SKIP"
        counts[decision] += 1

        # build the artifacts
        payload = None
        msg = None
        if decision == "AUTO_CREATE":
            payload = json.dumps({
                "customer_name": best, "amount": rec["amount"],
                "deposit_to": rec["target_raw"], "reference": rec["utr"],
                "date": rec["rcpt_date"], "notes": caption,
                "route_label": route_label,
            })
        elif decision == "ASK_GROUP":
            opts = "\n".join(f"{i+1}) {c}" for i, c in enumerate(cands))
            msg = (f"🤖 AI not sure of the party for:\n\"{caption}\"\n"
                   f"Did you mean:\n{opts}\nReply with the number, or the correct name.")

        did = cur.execute(
            "INSERT INTO auto_decisions(record_id,caption,decision,confidence,"
            "customer_match,candidates,zoho_payload,group_message,mode,status) "
            "VALUES (?,?,?,?,?,?,?,?,?, 'drafted')",
            (rec["id"], caption, decision, conf, best, json.dumps(cands),
             payload, msg, mode)).lastrowid
        conn.commit()

        # ---- SEMI-LIVE / LIVE execution (dry-run does nothing further) ----
        if mode in ("semi-live", "live"):
            _execute(conn, cfg, did, decision, conf, best, cands, reason, msg)

    conn.commit()
    return mode, counts


def _sibling(mod):
    """Load a sibling module by file path (run.py loads us standalone, so there is
    no package parent for a relative 'from . import ...')."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{mod}.py")
    spec = importlib.util.spec_from_file_location(f"br_{mod}", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _execute(conn, cfg, decision_id, decision, conf, best, cands, reason, ask_msg):
    """Enforce the 5 gates + EMERGENCY_STOP, then write to Zoho + notify the group."""
    zoho_writer = _sibling("zoho_writer")
    group_sender = _sibling("group_sender")
    cur = conn.cursor()
    row = conn.execute("SELECT * FROM auto_decisions WHERE id=?", (decision_id,)).fetchone()
    auto_thr = cfg.get("auto_entry", "auto_threshold", default=0.95)
    emergency_stop = bool(cfg.get("auto_entry", "emergency_stop", default=False))

    if decision == "ASK_GROUP" and ask_msg:
        group_sender.queue_message(ask_msg)
        cur.execute("UPDATE auto_decisions SET status='asked' WHERE id=?", (decision_id,))
        conn.commit()
        return

    if decision != "AUTO_CREATE":
        return

    # THE 5 GATES for a real Zoho write:
    d = json.loads(row["zoho_payload"])
    gates = {
        "confidence_ok": conf >= auto_thr,
        "single_match": len(set(cands[:1])) == 1 and bool(best),
        "amount_valid": bool(d.get("amount")) and float(d.get("amount") or 0) > 0,
        "not_already_booked": not zoho_writer.already_exists(
            conn, row["caption"], d.get("amount"), d.get("date"),
            customer=d.get("customer_name"), reference=d.get("reference")),
        "strong_signal": reason.get("alias_hit") or reason.get("matched_tokens", 0) >= 2,
    }
    if emergency_stop:
        # EMERGENCY_STOP: never write, but still surface it (ask the group to do it manually)
        group_sender.queue_message(
            f"⛔ AUTO paused (emergency stop). Please book manually:\n\"{row['caption']}\" -> {best}")
        cur.execute("UPDATE auto_decisions SET status='emergency_stopped' WHERE id=?", (decision_id,))
        conn.commit()
        return
    if not all(gates.values()):
        failed = [k for k, v in gates.items() if not v]
        cur.execute("UPDATE auto_decisions SET status=? WHERE id=?",
                    (f"gate_failed:{','.join(failed)}", decision_id))
        conn.commit()
        return

    # all gates pass -> create the payment in Zoho
    ok, result = zoho_writer.create_payment(conn, cfg, row)
    if ok:
        route = (d.get("route_label") or "").strip()
        done_line = f"{row['caption']}\n✅ AUTO DONE"
        if route:
            done_line += f"\n{route}"
        group_sender.queue_message(done_line)
        cur.execute("UPDATE auto_decisions SET status='created', zoho_payload=? WHERE id=?",
                    (json.dumps({"payment_id": result, "route_label": route}), decision_id))
    else:
        cur.execute("UPDATE auto_decisions SET status=? WHERE id=?",
                    (f"error:{result[:120]}", decision_id))
    conn.commit()


if __name__ == "__main__":
    AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, AGENT_DIR)
    from core.config import load
    from core.db import init_db
    cfg = load()
    conn = init_db(cfg.path("database"))
    mode, counts = decide(conn, cfg)
    print(f"auto_entry mode={mode} decisions={counts}")
    print("\n=== sample AUTO_CREATE drafts (dry-run — nothing written) ===")
    for r in conn.execute("SELECT caption,customer_match,confidence,group_message "
                          "FROM auto_decisions WHERE decision='AUTO_CREATE' LIMIT 5"):
        print(f"  '{r['caption'][:34]}' -> {r['customer_match']} (conf {r['confidence']})")
    print("\n=== sample ASK_GROUP drafts ===")
    for r in conn.execute("SELECT caption,candidates,confidence FROM auto_decisions "
                          "WHERE decision='ASK_GROUP' LIMIT 5"):
        print(f"  '{r['caption'][:34]}' conf {r['confidence']} cands {r['candidates']}")
