"""services/supervisor/health.py - probe each agent and classify its state.

A probe returns a dict:
  {agent, kind, healthy: bool, cause: str|None, severity: str, detail: str}

kind = 'service' | 'scheduled'. cause is None when healthy, else a label from
config log_patterns (LOGGED_OUT, DRAIN_WEDGE, ...) or a synthetic one
(SERVICE_DOWN, SCHED_MISSED).

NSSM/service control is Windows-only; on Mac (dev) it degrades to a no-op probe
so the module imports and the loop can be unit-tested. sys.platform is used
throughout - NEVER platform.system() (that resolves to the project 'platform/'
package on this repo).
"""
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
LOGS = os.path.join(ROOT, "logs")

IS_WIN = sys.platform.startswith("win")


def _run(args, timeout=20):
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except Exception as e:  # noqa: BLE001 - probing must never raise
        class _R:
            returncode = -1
            stdout = ""
            stderr = str(e)
        return _R()


# ---------------- NSSM service status ----------------

def service_status(nssm_service):
    """Return 'RUNNING' | 'STOPPED' | 'MISSING' | 'UNKNOWN'.

    Uses `nssm status <svc>`; falls back to `sc query`. On non-Windows returns
    'DEV' so the caller knows probing is inert here.
    """
    if not IS_WIN:
        return "DEV"
    r = _run(["nssm", "status", nssm_service])
    out = (r.stdout + r.stderr).upper()
    if "SERVICE_RUNNING" in out or out.strip() == "SERVICE_RUNNING":
        return "RUNNING"
    if "SERVICE_STOPPED" in out or "SERVICE_PAUSED" in out:
        return "STOPPED"
    if "CAN'T OPEN SERVICE" in out or "DOES NOT EXIST" in out or r.returncode != 0:
        # confirm with sc query before declaring missing
        r2 = _run(["sc", "query", nssm_service])
        o2 = (r2.stdout + r2.stderr).upper()
        if "RUNNING" in o2:
            return "RUNNING"
        if "STOPPED" in o2:
            return "STOPPED"
        if "FAILED 1060" in o2 or "DOES NOT EXIST" in o2:
            return "MISSING"
    if "SERVICE_RUNNING" in out:
        return "RUNNING"
    return "UNKNOWN"


# ---------------- log scanning ----------------

def _log_path(agent):
    p = os.path.join(LOGS, f"{agent}.log")
    return p if os.path.exists(p) else None


def read_tail(agent, max_bytes=20000):
    p = _log_path(agent)
    if not p:
        return ""
    try:
        size = os.path.getsize(p)
        with open(p, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            data = f.read()
        return data.decode("utf-8", "replace")
    except OSError:
        return ""


def log_mtime_mins(agent):
    p = _log_path(agent)
    if not p:
        return None
    try:
        return (time.time() - os.path.getmtime(p)) / 60.0
    except OSError:
        return None


def classify_log(tail, rules):
    """First matching rule wins. Returns (cause, severity, matched_line) or
    (None, None, None)."""
    if not tail:
        return (None, None, None)
    lines = tail.splitlines()
    for rule in rules:
        rx = re.compile(rule["pattern"])
        # scan newest-first so we report the most recent occurrence
        for ln in reversed(lines):
            if rx.search(ln):
                return (rule["cause"], rule.get("severity", "high"), ln.strip()[:300])
    return (None, None, None)


# ---------------- probes ----------------

def probe_service(agent, acfg, rules):
    svc = acfg.get("nssm_service", f"agents-{agent}")
    status = service_status(svc)
    if status == "DEV":
        return {"agent": agent, "kind": "service", "healthy": True,
                "cause": None, "severity": "info", "detail": "dev host; service probing inert"}
    if status == "MISSING":
        if acfg.get("optional"):
            return {"agent": agent, "kind": "service", "healthy": True, "cause": None,
                    "severity": "info", "detail": f"optional service {svc} not installed; skipped"}
        return {"agent": agent, "kind": "service", "healthy": False, "cause": "SERVICE_MISSING",
                "severity": "high", "detail": f"NSSM service {svc} does not exist"}
    if status in ("STOPPED", "UNKNOWN"):
        # a stopped service: look at the log to find WHY it stopped
        cause, sev, line = classify_log(read_tail(agent), rules)
        return {"agent": agent, "kind": "service", "healthy": False,
                "cause": cause or "SERVICE_DOWN", "severity": sev or "high",
                "detail": f"service {svc} is {status}" + (f"; log: {line}" if line else "")}
    # RUNNING: still scan the log for in-process failure signatures (e.g. a
    # Baileys 401 logout where the Node process stays up but is logged out)
    cause, sev, line = classify_log(read_tail(agent), rules)
    stale = acfg.get("stale_log_mins", 0)
    if cause:
        return {"agent": agent, "kind": "service", "healthy": False, "cause": cause,
                "severity": sev, "detail": f"service RUNNING but log shows {cause}: {line}"}
    if stale:
        m = log_mtime_mins(agent)
        if m is not None and m > stale:
            return {"agent": agent, "kind": "service", "healthy": False, "cause": "LOG_STALE",
                    "severity": "warn", "detail": f"log idle {m:.0f}m (>{stale}m) while running"}
    return {"agent": agent, "kind": "service", "healthy": True, "cause": None,
            "severity": "info", "detail": f"service {svc} RUNNING"}


def probe_scheduled(agent, acfg, rules):
    """A scheduled job is healthy if its success_marker appears in the log within
    grace_mins of its most recent due time. We approximate 'due time today' by the
    log mtime + marker presence, which is enough to catch a missed or failed run
    without a full cron parser."""
    tail = read_tail(agent)
    marker = acfg.get("success_marker")
    grace = acfg.get("grace_mins", 120)
    m = log_mtime_mins(agent)

    cause, sev, line = classify_log(tail, rules)

    # Recency check: if the success marker appears LATER in the log than the last
    # error line, the job recovered after that error -> healthy. This stops a stale
    # old error (e.g. one ADD_TIMEOUT line) from marking the agent unhealthy forever.
    if cause and marker and tail:
        lines = tail.splitlines()
        last_err = max((i for i, L in enumerate(lines) if line and line in L), default=-1)
        last_ok = max((i for i, L in enumerate(lines) if marker.lower() in L.lower()), default=-1)
        if last_ok > last_err and (m is None or m < grace):
            return {"agent": agent, "kind": "scheduled", "healthy": True, "cause": None,
                    "severity": "info",
                    "detail": f"recovered: '{marker}' logged after last {cause}"}

    # a hard-error signature that is still the most recent signal wins
    if cause:
        return {"agent": agent, "kind": "scheduled", "healthy": False, "cause": cause,
                "severity": sev, "detail": f"last run shows {cause}: {line}"}

    if marker and tail:
        # success marker present and log fresh enough -> healthy
        if marker.lower() in tail.lower() and (m is None or m < grace):
            return {"agent": agent, "kind": "scheduled", "healthy": True, "cause": None,
                    "severity": "info", "detail": f"success marker '{marker}' present ({(m or 0):.0f}m ago)"}
        if m is not None and m > grace:
            return {"agent": agent, "kind": "scheduled", "healthy": False, "cause": "SCHED_STALE",
                    "severity": "high",
                    "detail": f"no fresh run: log idle {m:.0f}m (> grace {grace}m), marker '{marker}' not fresh"}
    # no log at all / cannot tell -> report as unknown-warn, do not thrash
    return {"agent": agent, "kind": "scheduled", "healthy": True, "cause": None,
            "severity": "info", "detail": "no error signature; freshness indeterminate (treated ok)"}


def probe(agent, acfg, rules):
    kind = acfg.get("type", "service")
    try:
        if kind == "scheduled":
            return probe_scheduled(agent, acfg, rules)
        return probe_service(agent, acfg, rules)
    except Exception as e:  # noqa: BLE001 - a probe must never crash the sweep
        return {"agent": agent, "kind": kind, "healthy": True, "cause": None,
                "severity": "info", "detail": f"probe error (ignored this cycle): {e}"}
