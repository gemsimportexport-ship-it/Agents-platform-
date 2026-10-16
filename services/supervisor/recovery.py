"""services/supervisor/recovery.py — decide and apply corrective action.

Given a failing probe, choose a recovery strategy informed by:
  - the cause-specific policy (some causes must NEVER be auto-restarted),
  - per-agent restart rate limits + backoff,
  - the learned knowledge base (apply the action that worked before first).

Returns a result dict the loop uses to update the incident and decide escalation.

SAFETY RULES baked in (from real incidents):
  * A Baileys LOGGED_OUT is NOT auto-restarted — restarting a logged-out session
    re-drains pending adds and escalates toward a WhatsApp ban. It needs a human
    QR re-scan, so we escalate.
  * RATE_LIMIT is NOT auto-restarted — the account needs to REST; restarting
    hammers it. Escalate and let it cool down.
  * bank-receipts restart NEVER touches EMERGENCY_STOP or config — a service
    restart only reconnects the process; it does not change write-gating.
"""
import os
import subprocess
import sys
import time
from collections import defaultdict

IS_WIN = sys.platform.startswith("win")

# in-memory restart history: {nssm_service: [epoch, epoch, ...]} within the last hour
_restart_hist = defaultdict(list)

# causes that must be escalated to a human, never auto-restarted
HUMAN_ONLY = {"LOGGED_OUT", "RATE_LIMIT", "ZOHO_AUTH", "SERVICE_MISSING", "ADD_TIMEOUT"}


def _nssm(action, svc):
    if not IS_WIN:
        return (0, f"[dev] would nssm {action} {svc}")
    try:
        r = subprocess.run(["nssm", action, svc], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        return (r.returncode, (r.stdout + r.stderr).strip()[:300])
    except Exception as e:  # noqa: BLE001
        return (-1, str(e))


def _restart_count_last_hour(svc):
    now = time.time()
    _restart_hist[svc] = [t for t in _restart_hist[svc] if now - t < 3600]
    return len(_restart_hist[svc])


def _backoff(acfg, attempt):
    seq = acfg.get("restart_backoff_secs", [15, 60, 300])
    return seq[min(attempt, len(seq) - 1)]


def restart_service(agent, acfg):
    """Restart an NSSM service with rate-limiting + backoff.

    Returns (ok, message, exhausted). exhausted=True means the per-hour cap is
    spent and the caller should escalate instead of retrying.
    """
    svc = acfg.get("nssm_service", f"agents-{agent}")
    cap = acfg.get("max_restarts_per_hour", 3)
    done = _restart_count_last_hour(svc)
    if done >= cap:
        return (False, f"restart cap reached ({done}/{cap} in last hour)", True)

    wait = _backoff(acfg, done)
    time.sleep(min(wait, 10) if not IS_WIN else wait)  # keep dev fast
    rc1, o1 = _nssm("restart", svc)
    _restart_hist[svc].append(time.time())

    # verify it came back up
    time.sleep(3 if not IS_WIN else 8)
    import health
    status = health.service_status(svc)
    ok = status in ("RUNNING", "DEV")
    msg = f"nssm restart {svc} (attempt {done + 1}/{cap}, backoff {wait}s) -> rc={rc1} status={status}; {o1}"
    return (ok, msg, False)


def rerun_scheduled(agent, acfg):
    """Re-run a scheduled job once. Returns (ok, message)."""
    cmd = acfg.get("rerun_cmd")
    if not cmd:
        return (False, "no rerun_cmd configured")
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if not IS_WIN:
        return (True, f"[dev] would run: {cmd} (cwd {root})")
    try:
        # Windows: python (NOT python3). Prefer the venv interpreter if present.
        venv_py = os.path.join(root, ".venv", "Scripts", "python.exe")
        parts = cmd.split()
        if parts and parts[0] == "python" and os.path.exists(venv_py):
            parts[0] = venv_py
        r = subprocess.run(parts, cwd=root, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=900)
        ok = r.returncode == 0
        return (ok, f"rerun `{cmd}` rc={r.returncode}; {(r.stdout + r.stderr).strip()[-300:]}")
    except Exception as e:  # noqa: BLE001
        return (False, f"rerun failed: {e}")


def plan(probe, acfg, known):
    """Decide what to do for a failing probe. Returns a plan dict:
      {strategy: 'restart'|'rerun'|'escalate'|'skip', reason, human_note}

    `known` is the knowledge-base record for (agent,cause) or None — used to
    surface the previously-working action and root cause in the escalation.
    """
    cause = probe.get("cause")
    agent = probe["agent"]

    # per-agent explicit no-restart causes + global human-only set
    no_restart = set(acfg.get("no_restart_on", [])) | HUMAN_ONLY
    auto = acfg.get("auto_recover", True)

    if not auto:
        return {"strategy": "escalate", "reason": "auto_recover disabled for this agent",
                "human_note": _human_note(cause, known)}

    if cause in no_restart:
        return {"strategy": "escalate",
                "reason": f"{cause} must not be auto-recovered (needs human action)",
                "human_note": _human_note(cause, known)}

    if probe["kind"] == "scheduled":
        return {"strategy": "rerun", "reason": f"scheduled job failed/missed ({cause})",
                "human_note": _human_note(cause, known)}

    # service: restart
    return {"strategy": "restart", "reason": f"service unhealthy ({cause})",
            "human_note": _human_note(cause, known)}


_REMEDY = {
    "LOGGED_OUT": "Baileys session is logged out (401). A human must re-scan the QR from the "
                  "SERVICE's own PNG (not an interactive node run), and FIRST advance the "
                  "wa_commands.cursor past pending adds so they do not re-drain on connect.",
    "RATE_LIMIT": "WhatsApp rate-limited the account. STOP activity and let it rest 48h+; "
                  "re-linking/retrying extends the cooldown and risks a permanent ban.",
    "ZOHO_AUTH": "Zoho OAuth/token problem. Refresh the token; if a Self Client write returns "
                 "code 57, switch to a Server-based app (reads work, writes are blocked).",
    "SERVICE_MISSING": "NSSM service is not installed. Re-register it via deploy/install_services.ps1.",
    "SSL_CERT": "CERTIFICATE_VERIFY_FAILED — install certifi and set SSL_CERT_FILE machine-wide.",
    "SPAWN_PY3": "Code is calling 'python3' which does not exist on Windows. Spawn the venv "
                 "python.exe explicitly.",
    "DRAIN_WEDGE": "Drainer watchdog wedged (busy stuck). A restart clears it; if recurring, the "
                   "drain pass is exceeding the busy timeout — reduce MAX_PER_PASS.",
    "ADD_TIMEOUT": "Every WhatsApp auto-add/reminder is timing out while agents-wa-capture shows "
                   "Running — classic DEAD/WEDGED in-process Baileys drainer (an unwrapped await "
                   "holding busy=true) OR a silently logged-out session. Do NOT blindly re-run "
                   "wa-community (it just repeats timeouts and risks the account). Check wa-capture: "
                   "is it really linked? Is the drainer stuck? If the account is resting/paused, this "
                   "is expected — keep adds paused.",
    "ROUTER_DOWN": "The :4100 router is unreachable; notify falls back to direct Telegram. Usually "
                   "benign unless a report is actually missing.",
}


def _human_note(cause, known):
    base = _REMEDY.get(cause, "Unrecognized failure — inspect the agent log.")
    if known and known.get("worked_action"):
        base += f" [Last time this was fixed by: {known['worked_action']}" \
                 + (f"; root cause: {known['root_cause']}" if known.get("root_cause") else "") + "]"
    if known and known.get("occurrences"):
        base += f" (seen {known['occurrences']}x before)"
    return base
