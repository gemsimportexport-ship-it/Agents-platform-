"""Module 2 — Ingest WhatsApp chat export and cluster messages.

A 'cluster' = one payment: a screenshot (or several) + the caption + the DONE.
Clustering rule (learned from Phase 1, all times configurable):
  - a screenshot starts/extends a cluster
  - a caption from a payer within N sec of the last image joins that cluster
  - a DONE from an accountant closes clusters
We keep it simple and robust: group consecutive payer messages (image/caption)
into a cluster, break the cluster when an accountant DONE is seen.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.config import load
from core.db import init_db
from core.log import get_logger

log = get_logger("ingest")

# [dd/mm/yy, h:mm:ss<nbsp>AM] Sender: text   (iOS export format)
MSG_RE = re.compile(
    r"^\[(\d{2}/\d{2}/\d{2}), (\d{1,2}:\d{2}:\d{2}[\u202f ]?[AP]M)\] ([^:]+): (.*)$"
)
# [2026-09-11T09:11:18.673Z] Sender: text   (live-capture format from wa-capture)
ISO_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2}T[\d:.]+Z?)\] ([^:]+): (.*)$"
)
ATTACH_RE = re.compile(r"<attached:\s*([^>]+)>")


def parse_chat(path):
    if not os.path.isfile(path):
        log.info("no chat file at %s yet — nothing to ingest", path)
        return []
    raw = open(path, encoding="utf-8").read().replace("\u200e", "").replace("\u200f", "")
    msgs = []
    for ln in raw.split("\n"):
        m = MSG_RE.match(ln)
        if m:
            msgs.append({"ts": f"{m.group(1)} {m.group(2)}", "sender": m.group(3),
                         "body": m.group(4)})
            continue
        mi = ISO_RE.match(ln)
        if mi:
            msgs.append({"ts": mi.group(1), "sender": mi.group(2), "body": mi.group(3)})
            continue
        if msgs:
            msgs[-1]["body"] += "\n" + ln
    return msgs


SYSTEM_PREFIXES = (
    "you deleted", "this message was deleted", "messages and calls",
    "image omitted", "audio omitted", "video omitted", "sticker omitted",
    "gif omitted", "document omitted", "‎",
)
SYSTEM_SUBSTR = ("created this group", "added ", " left", "changed the subject",
                 "changed this group", "you were added", "changed to ",
                 "you're now an admin", "joined using")


def _is_system(low):
    if low.startswith(SYSTEM_PREFIXES):
        return True
    return any(s in low for s in SYSTEM_SUBSTR)


def classify(msgs, cfg):
    accountants = set(cfg.get("senders", "accountants") or [])
    done_words = [w.lower() for w in (cfg.get("done_words") or ["done"])]
    noncap = [re.compile(rx, re.I) for rx in
              (cfg.get("non_caption_patterns", "regexes") or [])]
    for m in msgs:
        body = m["body"]
        am = ATTACH_RE.search(body)
        m["attachment"] = am.group(1).strip() if am else None
        stripped = re.sub(r"<attached:[^>]+>", "", body).strip()
        low = stripped.lower()
        m["is_done"] = int(m["sender"] in accountants and low in done_words)
        is_payer = m["sender"] not in accountants
        looks_feed = any(rx.search(stripped) for rx in noncap)
        # PhonePe auto-share line alone is not a caption (the real caption follows)
        is_phonepe_share = low.startswith("paid using phonepe")
        m["is_caption"] = int(
            is_payer and len(low) >= 3 and low not in done_words
            and not looks_feed and not _is_system(low) and not is_phonepe_share
        )
    return msgs


def cluster(msgs, cfg):
    """Assign cluster ids so that each CAPTION anchors one payment.

    Payer images that arrive before a caption attach to the next caption's
    cluster. A second caption starts a new cluster. An accountant DONE closes
    the current group (the next payer activity starts fresh).
    """
    accountants = set(cfg.get("senders", "accountants") or [])
    cid = 0
    pending_images = []   # payer image msgs waiting for a caption
    current = None        # current open cluster id
    seen_caption_in_current = False

    for m in msgs:
        if m["sender"] in accountants:
            m["cluster_id"] = current
            if m["is_done"]:
                # close: next payer activity opens a new cluster
                current = None
                seen_caption_in_current = False
                pending_images = []
            continue

        # payer message
        if m["is_caption"]:
            if current is None or seen_caption_in_current:
                cid += 1
                current = cid
                seen_caption_in_current = False
                # attach any pending images to this new cluster
                for pm in pending_images:
                    pm["cluster_id"] = current
                pending_images = []
            m["cluster_id"] = current
            seen_caption_in_current = True
        elif m["attachment"]:
            if current is not None and not seen_caption_in_current:
                m["cluster_id"] = current
            else:
                # image before any caption -> hold for the upcoming caption
                m["cluster_id"] = None
                pending_images.append(m)
        else:
            m["cluster_id"] = current
    # any leftover images with no caption keep cluster_id None
    return msgs


def apply_edits(msgs):
    """Fold WhatsApp edits into the messages.

    wa-capture writes a correction as a line whose body starts with '[EDITED] '.
    An edit supersedes that SAME sender's most recent prior text caption: we
    overwrite the original's body with the corrected text and drop the marker
    line, so downstream clustering/parsing sees only the corrected caption.
    If no prior caption is found (edit arrived first / original missed), the
    corrected text is kept as a normal caption line instead of being lost.
    """
    EDIT_PREFIX = "[EDITED] "
    out = []
    for m in msgs:
        body = (m.get("body") or "").strip()
        if body.startswith(EDIT_PREFIX):
            new_text = body[len(EDIT_PREFIX):].strip()
            # find this sender's most recent prior text (non-attachment) line
            superseded = False
            for prev in reversed(out):
                if prev["sender"] == m["sender"] and not ATTACH_RE.search(prev.get("body") or ""):
                    prev["body"] = new_text
                    prev["edited"] = True
                    superseded = True
                    break
            if not superseded:
                m["body"] = new_text
                out.append(m)
            continue
        out.append(m)
    return out


def ingest(chat_path, cfg, conn):
    msgs = parse_chat(chat_path)
    msgs = apply_edits(msgs)
    msgs = classify(msgs, cfg)
    msgs = cluster(msgs, cfg)
    cur = conn.cursor()
    cur.execute("DELETE FROM messages")
    for m in msgs:
        cur.execute(
            "INSERT INTO messages(wa_ts,sender,body,attachment_file,is_caption,is_done,cluster_id)"
            " VALUES (?,?,?,?,?,?,?)",
            (m["ts"], m["sender"], m["body"], m.get("attachment"),
             m.get("is_caption", 0), m["is_done"], m.get("cluster_id")),
        )
    conn.commit()
    log.info("Ingested %d messages into %d clusters", len(msgs),
             len({m.get("cluster_id") for m in msgs if m.get("cluster_id") is not None}))
    return msgs


if __name__ == "__main__":
    cfg = load()
    conn = init_db(cfg.path("database"))
    chat = sys.argv[1] if len(sys.argv) > 1 else cfg.path("chat_txt")
    msgs = ingest(chat, cfg, conn)
    n_att = sum(1 for m in msgs if m.get("attachment"))
    n_done = sum(1 for m in msgs if m["is_done"])
    clusters = sorted({m["cluster_id"] for m in msgs if m.get("cluster_id") is not None})
    print(f"messages={len(msgs)} attachments={n_att} done={n_done} clusters={len(clusters)}")
