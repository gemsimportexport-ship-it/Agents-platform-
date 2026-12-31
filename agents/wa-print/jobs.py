"""wa-print :: jobs -- the job queue logic (no file or network access here).

A job moves through these statuses:
  Waiting                -> files are still arriving (grouping window open)
  Awaiting Poll          -> a poll was asked for, waiting for the first valid vote
  Awaiting Confirmation  -> all choices made; waiting for the S1 popup "Confirm"
  Processing / Printing / Completed / Failed / Cancelled

Rules:
  * Messages of the same kind (image / pdf / text) from the same sender that arrive
    within group_window_sec of the previous one join the same job.
  * Each poll accepts only the FIRST vote that picks a valid option. Changed votes,
    other people's votes and late votes are logged and ignored.
  * A poll with no valid vote after poll_timeout_min cancels the job.
"""
import re
import time

WAITING = "Waiting"
AWAITING_POLL = "Awaiting Poll"
AWAITING_CONFIRM = "Awaiting Confirmation"
PROCESSING = "Processing"
PRINTING = "Printing"
COMPLETED = "Completed"
FAILED = "Failed"
CANCELLED = "Cancelled"
OPEN_STATUSES = {WAITING, AWAITING_POLL, AWAITING_CONFIRM, PROCESSING, PRINTING}

PAPER_Q = "Select Paper Size"
TYPE_Q = "How should this be printed?"

# A model number / product code: one word, has at least one letter and one digit,
# 3-25 characters, only letters, digits and - / . _ (e.g. A12-PRO, SM-G991B, 4520X).
_MODEL_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9][A-Za-z0-9\-/._]{2,24}$")


def clean_item(p):
    """Make one line printable: no WhatsApp bold/italic marks, no emoji or other symbols the
    printing font cannot draw, no bullets, no stray dots."""
    p = re.sub(r"[*_~`]", "", p)                                    # *bold*  _italic_  ~strike~
    p = re.sub(r"[^\x20-\x7E\u00A0-\u00FF]", "", p)                 # emoji, arrows, fancy symbols
    p = re.sub(r"^\s*(?:\d+[.)]\s+|[-\u2022\u00B7>]+\s*)", "", p)   # '1. ' / '- ' bullets
    p = re.sub(r"\s+", " ", p).strip()
    return p.rstrip(".:").strip()


def split_items(text):
    """Split a message into list items (lines, commas or semicolons). Commas inside brackets,
    like 'A13(5G, 4G)', do not split."""
    parts = re.split(r"[\n;]+|,(?![^(]*\))", text or "")
    return [i for i in (clean_item(p) for p in parts) if i]


# Words that show a line is a sentence, not a product name.
_STOP = {"please", "pls", "plz", "the", "and", "at", "to", "is", "are", "for", "send", "call", "me", "you", "ok", "okay",
         "thanks", "thank", "tomorrow", "today", "tonight", "when", "what", "how", "why", "will", "can", "could",
         "hello", "hi", "hey", "bhai", "kal", "aaj", "karo", "kar", "do", "hai", "hain", "nahi", "ko", "ka", "ki",
         "from", "with", "this", "that", "have", "has", "need", "want", "give", "meeting", "meet", "time"}
_TOKEN = re.compile(r"[A-Za-z0-9]+")


def _tokens(item):
    return _TOKEN.findall(item)


def _is_heading(item):
    """A one-word section title such as APPLE or SAMSUNG."""
    t = _tokens(item)
    return len(t) == 1 and t[0].isalpha() and 3 <= len(t[0]) <= 15


def _looks_like_model(item):
    """'AB123', 'Redmi 13C', 'Mi 15', 'Iphone 13 Pro', '13 pro max', '15 plus - 5' count as models.
    A model line is short, has a number in it, and does not read like a sentence."""
    t = _tokens(item)
    if not t or len(t) > 7 or len(item) > 60:
        return False
    if any(w.lower() in _STOP for w in t):
        return False
    return any(any(c.isdigit() for c in w) for w in t)


def classify_text(text):
    """Return ('models', [items]) when the message is mostly model names, else ('notes', [])."""
    items = split_items(text)
    if not items:
        return "notes", []
    body = [i for i in items if not _is_heading(i)]
    models = [i for i in body if _looks_like_model(i)]
    if not models:
        return "notes", []
    if len(models) >= 0.6 * len(body) and (len(body) >= 2 or len(models) == 1 and len(items) == 1 and _MODEL_RE.match(models[0].split()[0])):
        return "models", items
    return "notes", []


def new_job_id(jobs, now):
    day = time.strftime("%Y%m%d", time.localtime(now))
    n = sum(1 for j in jobs if j["job_id"].startswith(f"P{day}-")) + 1
    return f"P{day}-{n:03d}"


def add_message(jobs, rec, now, window_sec):
    """Put one inbox record into a job. Returns (job, created, log_events)."""
    kind = rec.get("kind")
    sender = rec.get("sender") or "unknown"
    for j in reversed(jobs):
        if (j["status"] == WAITING and j["kind"] == kind and j["sender"] == sender
                and now - j["last_msg_at"] <= window_sec):
            j["messages"].append(rec)
            j["last_msg_at"] = now
            return j, False, [("message_added", {"job_id": j["job_id"], "msg_id": rec.get("msg_id")})]
    job = {
        "job_id": new_job_id(jobs, now), "sender": sender, "sender_name": rec.get("sender_name", ""),
        "kind": kind, "messages": [rec], "status": WAITING, "options": {}, "polls": [],
        "received_at": now, "last_msg_at": now, "printed_at": None, "error": None,
    }
    jobs.append(job)
    return job, True, [("job_created", {"job_id": job["job_id"], "kind": kind, "sender": sender})]


def describe(job):
    n = len(job["messages"])
    if job["kind"] == "image":
        return f"{n} image" + ("s" if n > 1 else "")
    if job["kind"] == "pdf":
        return f"{n} PDF" + ("s" if n > 1 else "")
    items = sum(len(m.get("items", [])) for m in job["messages"])
    return f"model list ({items} items)"


MIN_LEARN_VOTES = 3      # votes needed before the agent suggests a usual choice
USUAL_SHARE = 0.6        # the usual choice must be at least this share of the votes


def order_by_habit(options, counts):
    """Most-chosen option first (ties keep the configured order). Returns (options, usual or None).
    Only the order and a hint change: the poll still needs a person's vote."""
    counts = counts or {}
    total = sum(counts.get(o, 0) for o in options)
    ordered = sorted(options, key=lambda o: -counts.get(o, 0))   # sorted() is stable
    usual = None
    if total >= MIN_LEARN_VOTES and counts.get(ordered[0], 0) / total >= USUAL_SHARE:
        usual = ordered[0]
    return ordered, usual


def next_poll(job, cfg, habits=None):
    """The poll this job needs next, or None when every choice is made.
    habits: {field: {choice: count}} learned from earlier votes."""
    habits = habits or {}
    if job["kind"] == "text" and "print_type" not in job["options"]:
        field, q, opts = "print_type", TYPE_Q, list(cfg["print_types"])
    elif "paper" not in job["options"]:     # photos, PDFs and (after the print type) text lists
        field, q, opts = "paper", PAPER_Q, list(cfg["paper_sizes"])
    else:
        return None
    opts, usual = order_by_habit(opts, habits.get(field))
    hint = f"\n(usually {usual})" if usual else ""
    return {"field": field, "question": f"{job['job_id']} {describe(job)}\n{q}{hint}", "options": opts,
            "usual": usual}


def apply_defaults(job, cfg):
    """Text lists ask for the paper size like everything else. Set "text_ask_paper": false in
    config to skip that poll and use "text_default_paper" instead."""
    if job["kind"] == "text" and not cfg.get("text_ask_paper", True) and "paper" not in job["options"]:
        job["options"]["paper"] = cfg.get("text_default_paper", "A4")


def find_poll(jobs, poll_id):
    for j in jobs:
        for p in j["polls"]:
            if p.get("poll_id") == poll_id:
                return j, p
    return None, None


def apply_vote(jobs, vote):
    """First valid vote wins. Returns (job or None, accepted bool, reason)."""
    job, poll = find_poll(jobs, vote.get("poll_id"))
    if not poll:
        return None, False, "not our poll"
    if poll.get("answer") is not None:
        return job, False, f"already decided ({poll['answer']})"
    if job["status"] != AWAITING_POLL:
        return job, False, f"job is {job['status']}"
    picked = [s for s in (vote.get("selected") or []) if s in poll["options"]]
    if len(picked) != 1:
        return job, False, "no single valid option (vote removed or unknown)"
    poll["answer"] = picked[0]
    poll["voter"] = vote.get("voter")
    poll["answered_at"] = vote.get("vote_ts")
    job["options"][poll["field"]] = picked[0]
    return job, True, picked[0]


def expire_polls(jobs, now, timeout_sec):
    """Cancel jobs whose open poll got no valid vote in time. Returns the cancelled jobs."""
    out = []
    for j in jobs:
        if j["status"] != AWAITING_POLL:
            continue
        open_polls = [p for p in j["polls"] if p.get("answer") is None and p.get("sent_at")]
        if open_polls and now - open_polls[-1]["sent_at"] > timeout_sec:
            j["status"] = CANCELLED
            j["error"] = "Poll timeout: nobody voted"
            out.append(j)
    return out
