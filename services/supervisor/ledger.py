"""services/supervisor/ledger.py — the Supervisor's memory.

Two JSONL-backed stores under services/supervisor/data/:

  incidents.jsonl   — append-only log of every incident the Supervisor opened,
                      with its lifecycle (detected -> recovery attempts -> resolved
                      / escalated). This is the audit trail and the raw material
                      for learning.

  knowledge.json    — the distilled, self-improving knowledge base: per (agent,
                      cause) it accumulates occurrences, what recovery worked, a
                      root-cause note and a preventive note. The Supervisor reads
                      this BEFORE acting so it applies the known-good fix first and
                      gets smarter each incident.

Stdlib only, Windows/Mac safe (utf-8 everywhere, sys.platform guards elsewhere).
File writes use a simple lock file so concurrent sweeps do not interleave.
"""
import json
import os
import time
import uuid
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
INCIDENTS = os.path.join(DATA, "incidents.jsonl")
KNOWLEDGE = os.path.join(DATA, "knowledge.json")
_LOCK = os.path.join(DATA, ".ledger.lock")


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _ensure():
    os.makedirs(DATA, exist_ok=True)


def _acquire_lock(timeout=10):
    _ensure()
    start = time.time()
    while True:
        try:
            fd = os.open(_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            # steal a stale lock (>30s) so a crash cannot wedge the ledger forever
            try:
                if time.time() - os.path.getmtime(_LOCK) > 30:
                    os.remove(_LOCK)
                    continue
            except OSError:
                pass
            if time.time() - start > timeout:
                return False
            time.sleep(0.1)


def _release_lock():
    try:
        os.remove(_LOCK)
    except OSError:
        pass


# ---------------- knowledge base ----------------

def load_knowledge():
    _ensure()
    if not os.path.exists(KNOWLEDGE):
        return {}
    try:
        with open(KNOWLEDGE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _save_knowledge(kb):
    _ensure()
    tmp = KNOWLEDGE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(kb, f, indent=2, ensure_ascii=False)
    os.replace(tmp, KNOWLEDGE)


def knowledge_for(agent, cause):
    """Return the learned record for this (agent, cause), or None."""
    kb = load_knowledge()
    return kb.get(f"{agent}::{cause}")


def learn(agent, cause, *, worked_action=None, root_cause=None, prevention=None,
          resolved=None):
    """Update the knowledge base after an incident step.

    occurrences counts every time this (agent,cause) is seen. worked_action records
    the last recovery that actually resolved it. resolved_count / escalated_count
    track the success rate so the Supervisor can prefer actions that work.
    """
    if not _acquire_lock():
        return
    try:
        kb = load_knowledge()
        key = f"{agent}::{cause}"
        rec = kb.get(key, {
            "agent": agent, "cause": cause, "occurrences": 0,
            "resolved_count": 0, "escalated_count": 0,
            "worked_action": None, "root_cause": None, "prevention": None,
            "first_seen": _now_iso(), "last_seen": None,
        })
        rec["occurrences"] += 1
        rec["last_seen"] = _now_iso()
        if worked_action:
            rec["worked_action"] = worked_action
        if root_cause:
            rec["root_cause"] = root_cause
        if prevention:
            rec["prevention"] = prevention
        if resolved is True:
            rec["resolved_count"] += 1
        elif resolved is False:
            rec["escalated_count"] += 1
        kb[key] = rec
        _save_knowledge(kb)
        return rec
    finally:
        _release_lock()


# ---------------- incidents ----------------

def open_incident(agent, cause, detail, severity="high"):
    """Create a new incident and return its record (with a stable id)."""
    inc = {
        "id": uuid.uuid4().hex[:12],
        "agent": agent,
        "cause": cause,
        "severity": severity,
        "detail": detail,
        "status": "open",            # open -> recovering -> resolved | escalated
        "opened_at": _now_iso(),
        "updated_at": _now_iso(),
        "actions": [],               # [{at, action, result}]
        "escalated_at": None,
        "last_followup_at": None,
        "resolved_at": None,
    }
    _append(inc)
    return inc


def record_action(inc, action, result):
    inc["actions"].append({"at": _now_iso(), "action": action, "result": result})
    inc["status"] = "recovering"
    inc["updated_at"] = _now_iso()
    _append(inc)
    return inc


def mark_escalated(inc):
    inc["status"] = "escalated"
    inc["escalated_at"] = _now_iso()
    inc["last_followup_at"] = _now_iso()
    inc["updated_at"] = _now_iso()
    _append(inc)
    return inc


def mark_followup(inc):
    inc["last_followup_at"] = _now_iso()
    inc["updated_at"] = _now_iso()
    _append(inc)
    return inc


def mark_resolved(inc, note=""):
    inc["status"] = "resolved"
    inc["resolved_at"] = _now_iso()
    inc["updated_at"] = _now_iso()
    if note:
        inc["actions"].append({"at": _now_iso(), "action": "resolved", "result": note})
    _append(inc)
    return inc


def _append(inc):
    """Append the current full state of an incident as a new JSONL line.

    The ledger is append-only; the LAST line for a given id is the current state.
    open_incidents() folds the log to the latest state per id.
    """
    if not _acquire_lock():
        return
    try:
        _ensure()
        with open(INCIDENTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(inc, ensure_ascii=False) + "\n")
    finally:
        _release_lock()


def _fold():
    """Return latest-state-per-id dict from the append-only log."""
    _ensure()
    if not os.path.exists(INCIDENTS):
        return {}
    latest = {}
    with open(INCIDENTS, "r", encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                continue
            latest[rec["id"]] = rec
    return latest


def open_incidents():
    """All incidents not yet resolved (open/recovering/escalated)."""
    return [r for r in _fold().values() if r.get("status") != "resolved"]


def find_open(agent, cause):
    """Return the existing open incident for this (agent,cause), or None —
    so repeated detections update one incident instead of spawning duplicates."""
    for r in open_incidents():
        if r.get("agent") == agent and r.get("cause") == cause:
            return r
    return None
