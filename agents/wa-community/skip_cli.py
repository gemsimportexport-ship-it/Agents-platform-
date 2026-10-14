#!/usr/bin/env python3
"""wa-community :: skip_cli — DB-side of the Telegram skip-list feature.

The Node Telegram listener (services/tg-skip) owns ONLY messaging. It never
touches the SQLite DB directly (Python is the single DB owner, to avoid a write
race). Instead it shells out to this CLI, which does all the matching and state
changes and prints a JSON result the listener relays to the group.

Usage (always JSON on stdout):
    python skip_cli.py request --names "radhey shyam, tarun" --by "<tg user>"
        -> fuzzy-match each name against PENDING customers, create one
           awaiting-approval skip_request per matched customer, and return a
           human-readable confirmation block for the group.

    python skip_cli.py approve --names "all"            # approve every pending request
    python skip_cli.py approve --names "radhey, tarun"  # approve only matching ones
    python skip_cli.py reject  --names "tarun"          # reject matching pending requests
    python skip_cli.py list                             # show pending requests + skipped
    python skip_cli.py unskip  --names "radhey"         # bring a skipped customer back

Only the Node layer enforces WHO may approve (owner Telegram id); this CLI is a
pure DB tool. Exit code is always 0 unless the DB itself is unreachable.
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import db as cdb  # noqa: E402

DB_PATH = os.path.join(HERE, "data", cdb.DB_FILENAME)


def _split_names(s):
    if not s:
        return []
    return [n.strip() for n in s.replace("\n", ",").split(",") if n.strip()]


def _norm(s):
    return " ".join((s or "").lower().split())


def _status_of_name(conn, name):
    """Return the community_status of a customer whose name matches `name`
    across ALL statuses (not just pending), so we can tell the owner WHY a
    skip request didn't take: already skipped, already joined, or unknown.
    """
    nq = _norm(name)
    if not nq:
        return None
    toks = nq.split()
    rows = conn.execute(
        "SELECT customer_name, community_status FROM customers"
    ).fetchall()
    for r in rows:
        cn = _norm(r["customer_name"])
        if not cn:
            continue
        if nq in cn or all(t in cn for t in toks):
            return r["community_status"]
    return None


def cmd_request(conn, names, by):
    """Match each name against pending customers; create skip requests."""
    created = []
    not_found = []
    already = []  # names that matched a non-pending customer (skipped/joined)
    for name in names:
        matches = cdb.search_pending_by_name(conn, name)
        if not matches:
            st = _status_of_name(conn, name)
            if st in ("skipped", "joined"):
                already.append({"name": name, "status": st})
            else:
                not_found.append(name)
            continue
        # take the single best match; ambiguity is surfaced in the reply
        cid, cname, mobile = matches[0]
        req_id, is_new = cdb.add_skip_request(conn, cid, cname, by)
        created.append({
            "req_id": req_id, "customer_id": cid, "customer_name": cname,
            "mobile": mobile, "new": is_new,
            "other_matches": [m[1] for m in matches[1:4]],  # up to 3 alternatives
        })
    return {"ok": True, "action": "request", "created": created,
            "not_found": not_found, "already": already}


def cmd_decide(conn, names, approved):
    """Approve or reject awaiting requests. names=['all'] decides every one."""
    pend = cdb.pending_skip_requests(conn)
    decided = []
    want_all = any(n.lower() == "all" for n in names)
    for req in pend:
        match = want_all
        if not match:
            cname = (req["customer_name"] or "").lower()
            for n in names:
                nl = n.lower().strip()
                if nl and (nl in cname or any(t in cname for t in nl.split())):
                    match = True
                    break
        if not match:
            continue
        cdb.decide_skip_request(conn, req["id"], approved, decided_by="owner")
        if approved:
            ok = cdb.mark_skipped(conn, req["customer_id"])
        else:
            ok = True
        decided.append({"customer_name": req["customer_name"],
                        "customer_id": req["customer_id"], "applied": ok})
    return {"ok": True, "action": "approve" if approved else "reject",
            "decided": decided, "remaining": len(cdb.pending_skip_requests(conn))}


def cmd_list(conn):
    pend = [{"customer_name": r["customer_name"], "customer_id": r["customer_id"]}
            for r in cdb.pending_skip_requests(conn)]
    skipped = [{"customer_name": r["customer_name"], "customer_id": r["customer_id"]}
               for r in cdb.list_skipped(conn)]
    return {"ok": True, "action": "list", "awaiting": pend, "skipped": skipped}


def cmd_unskip(conn, names):
    done = []
    for r in cdb.list_skipped(conn):
        cname = (r["customer_name"] or "").lower()
        for n in names:
            nl = n.lower().strip()
            if nl and (nl in cname or any(t in cname for t in nl.split())):
                if cdb.unskip(conn, r["customer_id"]):
                    done.append(r["customer_name"])
                break
    return {"ok": True, "action": "unskip", "unskipped": done}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("verb", choices=["request", "approve", "reject", "list", "unskip"])
    ap.add_argument("--names", default="")
    ap.add_argument("--by", default="unknown")
    args = ap.parse_args()

    try:
        conn = cdb.connect(DB_PATH)
    except Exception as e:
        print(json.dumps({"ok": False, "error": f"db unreachable: {e}"}))
        return

    names = _split_names(args.names)
    if args.verb == "request":
        out = cmd_request(conn, names, args.by)
    elif args.verb == "approve":
        out = cmd_decide(conn, names, approved=True)
    elif args.verb == "reject":
        out = cmd_decide(conn, names, approved=False)
    elif args.verb == "unskip":
        out = cmd_unskip(conn, names)
    else:
        out = cmd_list(conn)

    conn.close()
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
