"""Module 3 — Parse & normalize captions into the standard internal record.

Learned caption grammar (Phase 1):  [from] <PARTY> to <TARGET>
TARGET decides the type:
  - a known bank code (13049/1704/7471/1183/1215)      -> 'bank'
  - routes via BANK JOURNAL (a passthrough target)     -> 'passthrough'
  - a named transfer account / vendor                  -> 'transfer'
  - unrecognised                                       -> 'unknown'

Tolerances (all real, from data): 'to13049' (no space), 'toh', 'bola'~'bhola',
name+ref like 'vicky ji 13/20'. Bank-feed strings are skipped upstream (ingest).
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load
from core.db import init_db
from core.log import get_logger

log = get_logger("parse")

# 'to' / 'toh' / 'to ' possibly glued to the target. Split on the LAST 'to'.
TO_RE = re.compile(r"\bto[h]?\b\s*", re.I)
TO_GLUED_RE = re.compile(r"\bto[h]?(?=\d)", re.I)  # 'to13049'

# trailing junk to strip from a target: dates, amounts, edit-markers, notes
_JUNK_PATTERNS = [
    r"<[^>]*>",                               # <This message was edited>
    r"\([^)]*\)",                             # (baba bhaiya ko karwaye)
    r"\bdate\b.*$",                           # 'date 12/8/21'
    r"\b\d{1,2}[/-]\d{1,2}([/-]\d{2,4})?\b",  # 12/8/21, 25/06/2023, 13/20
    r"\b\d+\s*k\b",                           # 20k, 50k
    r"\bentry only\b.*$",
    r"\btransfer account\b.*$",
    r"\b\d{1,2}:\d{2}\b",                     # stray times
]


def clean_target(target):
    t = target
    for pat in _JUNK_PATTERNS:
        t = re.sub(pat, " ", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" -:/")
    return t


def _bank_codes(cfg):
    return {k: v for k, v in (cfg.get("bank_accounts") or {}).items()
            if not k.startswith("_")}


def split_caption(text):
    """Return (party_from, target_raw) or (None, None) if no 'to' pivot."""
    t = re.sub(r"<attached:[^>]+>", "", text).strip()
    t = re.sub(r"\s+", " ", t)
    # normalise glued 'to13049' -> 'to 13049'
    t = TO_GLUED_RE.sub("to ", t)
    # split on the LAST occurrence of a 'to' token (captions can contain 'to' in a name)
    parts = list(TO_RE.finditer(t))
    if not parts:
        return None, None
    last = parts[-1]
    party = t[:last.start()].strip(" -:")
    target = t[last.end():].strip(" -:")
    # strip a leading 'from'
    party = re.sub(r"^from\s+", "", party, flags=re.I).strip()
    target = clean_target(target)
    if not party or not target:
        return None, None
    return party, target


def classify_target(target_raw, cfg, aliases=None):
    """Return (caption_type, resolved_account_or_vendor).

    Resolution order (learned-first):
      1. exact numeric bank code -> bank
      2. learned alias -> its canonical account/vendor, classified by that account
      3. config transfer/passthrough name word-match
      4. else unknown
    """
    banks = _bank_codes(cfg)
    passthrough = set(n.upper() for n in (cfg.get("passthrough_accounts", "names") or []))
    transfers = set(n.upper() for n in (cfg.get("single_transfer_accounts", "names") or []))
    tclean = target_raw.strip()

    # 1) pure numeric bank code
    if re.fullmatch(r"\d{3,6}", tclean) and tclean in banks:
        return "bank", banks[tclean]

    # 2) learned alias -> canonical
    canon = None
    if aliases:
        canon = aliases.get(tclean.lower())
    if canon:
        cu = canon.upper()
        if cu in passthrough:
            return "passthrough", canon
        # a vendor canonical (not an account) means this was a passthrough-paid vendor
        if "TRANSFER A/C" in cu or "TRANSFER" in cu:
            return "transfer", canon
        if cu in banks.values():
            return "bank", canon
        # canonical is a vendor name -> passthrough vendor
        return "passthrough", canon

    # 3) config name word-match (fallback for names not yet aliased)
    up = tclean.upper()
    for name in passthrough:
        if _wordmatch(up, name):
            return "passthrough", name
    for name in transfers:
        base = name.replace(" TRANSFER A/C", "").replace(" A/C", "")
        if _wordmatch(up, base) or up in name:
            return "transfer", name

    return "unknown", target_raw


def _wordmatch(a, b):
    """True if any significant word of a appears in b (both upper)."""
    aw = {w for w in re.split(r"[^A-Z0-9]+", a) if len(w) >= 3}
    bw = {w for w in re.split(r"[^A-Z0-9]+", b) if len(w) >= 3}
    return bool(aw & bw)


def load_aliases(conn):
    return {r["alias"].lower(): r["canonical"]
            for r in conn.execute("SELECT alias, canonical FROM aliases")}


def parse_clusters(conn, cfg):
    """Build one 'records' row per caption cluster."""
    aliases = load_aliases(conn)
    conn.execute("DELETE FROM records")
    caps = conn.execute(
        "SELECT cluster_id, body FROM messages WHERE is_caption=1 "
        "AND cluster_id IS NOT NULL ORDER BY id").fetchall()
    n = 0
    counts = {"bank": 0, "passthrough": 0, "transfer": 0, "unknown": 0, "no_pivot": 0}
    for row in caps:
        caption = re.sub(r"\s+", " ", row["body"].replace("\n", " ")).strip()
        party, target = split_caption(caption)
        if party is None:
            # older style: '<party> <bankcode>' with no 'to'
            mtail = re.search(r"^(.*\D)\s+(\d{3,6})$", caption)
            banks = _bank_codes(cfg)
            if mtail and mtail.group(2) in banks:
                party = mtail.group(1).strip()
                target_raw = mtail.group(2)
                ctype = "bank"
                counts["bank"] += 1
            else:
                counts["no_pivot"] += 1
                ctype, target_raw = "unknown", None
                party = caption
        else:
            ctype, _resolved = classify_target(target, cfg, aliases)
            target_raw = target
            counts[ctype] += 1
        conn.execute(
            "INSERT INTO records(cluster_id, caption_raw, party_from, target_raw, "
            "caption_type, status) VALUES (?,?,?,?,?, 'new')",
            (row["cluster_id"], caption, party, target_raw, ctype))
        n += 1
    conn.commit()
    log.info("Parsed %d caption clusters: %s", n, counts)
    return counts


if __name__ == "__main__":
    cfg = load()
    conn = init_db(cfg.path("database"))
    counts = parse_clusters(conn, cfg)
    print("records built:", sum(v for k, v in counts.items()))
    print("by type:", counts)
    print("\n=== sample parsed records ===")
    for r in conn.execute("SELECT party_from, target_raw, caption_type, caption_raw "
                          "FROM records WHERE caption_type!='unknown' "
                          "ORDER BY id DESC LIMIT 12"):
        print("  [%-11s] from=%-22s target=%-14s | %s" %
              (r["caption_type"], str(r["party_from"])[:22], str(r["target_raw"])[:14],
               r["caption_raw"][:40]))
