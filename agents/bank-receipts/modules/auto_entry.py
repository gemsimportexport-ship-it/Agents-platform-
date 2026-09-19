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

log_prefix = "auto_entry"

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


def _load_aliases(conn):
    return {r["alias"].lower(): r["canonical"] for r in conn.execute(
        "SELECT alias, canonical FROM aliases")}


def _customer_index(conn):
    """Distinct Zoho customer names (the party we must match the caption's payer to)."""
    rows = conn.execute("SELECT DISTINCT party FROM zoho_payments "
                        "WHERE kind='customer' AND party IS NOT NULL").fetchall()
    return [r["party"] for r in rows]


def score_party(party_raw, customers, aliases):
    """Return (best_name, score, top3_candidates).

    Confidence blends several signals so a clearly-correct partial match
    ('Shivani bander' vs 'SHIVANI MOBILE BHANDER') scores high:
      - learned-alias exact hit (very strong)
      - token overlap (each caption word that appears, even fuzzily, in the name)
      - substring containment (caption word is a prefix of a name word: bander~bhander)
      - overall string ratio (weak signal, tie-breaker)
    """
    pn = _pnorm(party_raw)
    if not pn:
        return None, 0.0, []
    ptokens = [w for w in pn.split() if len(w) >= 3]
    canon = aliases.get(party_raw.lower()) or aliases.get(pn)
    STOP = {"mobile", "the", "shop", "ji", "and", "a/c", "transfer"}

    def tok_hit(pt, ctoks):
        for ct in ctoks:
            if pt == ct:
                return 1.0
            # prefix / near match: 'bander' vs 'bhander', 'shivani' vs 'shivani'
            if len(pt) >= 4 and (ct.startswith(pt[:4]) or pt.startswith(ct[:4])):
                if SequenceMatcher(None, pt, ct).ratio() >= 0.75:
                    return 0.85
        return 0.0

    scored = []
    for name in customers:
        cn = _pnorm(name)
        ctoks = [w for w in cn.split() if len(w) >= 3 and w not in STOP]
        if not ctoks:
            continue
        # fraction of caption tokens that hit a name token
        hits = sum(tok_hit(pt, ctoks) for pt in ptokens)
        cover = hits / max(len(ptokens), 1)
        ratio = SequenceMatcher(None, pn, cn).ratio()
        s = 0.75 * cover + 0.25 * ratio
        if canon and _pnorm(canon) == cn:
            s = max(s, 0.97)  # alias says this is the one
        scored.append((name, s))

    if not scored:
        return None, 0.0, [], {}
    scored.sort(key=lambda x: x[1], reverse=True)
    best, best_s = scored[0]
    # strength signals for the decision gate
    best_cn = _pnorm(best)
    best_ctoks = [w for w in best_cn.split() if len(w) >= 3 and w not in STOP]
    matched_tokens = sum(1 for pt in ptokens if tok_hit(pt, best_ctoks) > 0)
    alias_hit = bool(canon and _pnorm(canon) == best_cn)
    reason = {"alias_hit": alias_hit, "matched_tokens": matched_tokens,
              "caption_tokens": len(ptokens)}
    return best, round(min(best_s, 1.0), 3), [n for n, _ in scored[:3]], reason


def already_booked(conn, caption):
    n = re.sub(r"\s+", " ", (caption or "").strip().lower())
    row = conn.execute("SELECT 1 FROM zoho_payments WHERE lower(trim(notes))=? LIMIT 1",
                       (n,)).fetchone()
    return bool(row)


def decide(conn, cfg):
    conn.executescript(DECISION_SCHEMA)
    mode = cfg.get("auto_entry", "mode", default="dry-run")
    auto_thr = cfg.get("auto_entry", "auto_threshold", default=0.90)
    ask_thr = cfg.get("auto_entry", "ask_threshold", default=0.60)

    aliases = _load_aliases(conn)
    customers = _customer_index(conn)
    cur = conn.cursor()
    cur.execute("DELETE FROM auto_decisions WHERE status='drafted'")

    recs = conn.execute("SELECT * FROM records WHERE status IN ('pending','flagged','new')").fetchall()
    counts = {"AUTO_CREATE": 0, "ASK_GROUP": 0, "SKIP": 0, "ALREADY_BOOKED": 0}

    for rec in recs:
        caption = rec["caption_raw"]
        reason = {}  # default so ALREADY_BOOKED / SKIP paths never leave it unbound
        if already_booked(conn, caption):
            decision, conf, best, cands = "ALREADY_BOOKED", 1.0, None, []
        else:
            # Direction: if LEFT side is one of our own bank codes, money went OUT
            # from our account -> the party/customer is the RIGHT side (target).
            # Otherwise the payer (LEFT) is the party.
            banks = {k: v for k, v in (cfg.get("bank_accounts") or {}).items()
                     if not k.startswith("_")}
            left = (rec["party_from"] or "").strip()
            right = (rec["target_raw"] or "").strip()
            left_is_bank = left in banks or any(b in left for b in banks)
            party_to_match = right if left_is_bank and right else left
            best, conf, cands, reason = score_party(party_to_match, customers, aliases)
            # AUTO_CREATE needs a genuinely strong signal, not just a lucky score:
            # an exact learned-alias hit, OR >=2 caption tokens matched the name.
            strong = reason.get("alias_hit") or reason.get("matched_tokens", 0) >= 2
            if conf >= auto_thr and strong:
                decision = "AUTO_CREATE"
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
        "not_already_booked": not zoho_writer.already_exists(conn, row["caption"],
                                                             d.get("amount"), d.get("date")),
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
        group_sender.queue_message(f"{row['caption']}\n✅ AUTO DONE")
        cur.execute("UPDATE auto_decisions SET status='created', zoho_payload=? WHERE id=?",
                    (json.dumps({"payment_id": result}), decision_id))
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
