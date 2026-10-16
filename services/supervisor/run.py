r"""services/supervisor/run.py - the Supervisor (Manager) Agent.

One sweep every sample_secs:
  1. Load the agent registry (platform/registry.json) + supervisor config.
  2. Probe each ENABLED agent (health.py).
  3. For each unhealthy agent: find/open an incident, consult the knowledge base,
     apply recovery (recovery.py), and either resolve it or escalate with a full
     explanation (which agent, what, why, what was tried, what you must do).
  4. For each agent that recovered: close its open incident + learn what worked.
  5. During working hours, re-ping open/escalated incidents every follow_up_mins
     until resolved.

Escalation + follow-up go through shared.notify.send (direct Telegram).

Run as an NSSM service: `python services\supervisor\run.py`
Dev/once:                `python services/supervisor/run.py --once`
Dry-run (no restarts/notify, just print the sweep): add `--dry`.
"""
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from shared import log, notify  # noqa: E402
# Direct imports: services/ is not a package (hyphenated siblings like wa-capture
# cannot be), so we import the supervisor modules by adding HERE to sys.path above.
import health  # noqa: E402
import recovery  # noqa: E402
import ledger  # noqa: E402

_log = log.get_logger("supervisor")

CFG_PATH = os.path.join(HERE, "config.json")
REGISTRY_PATH = os.path.join(ROOT, "platform", "registry.json")

DRY = "--dry" in sys.argv


def _load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_config():
    return _load_json(CFG_PATH)


def load_registry():
    reg = _load_json(REGISTRY_PATH)
    return {a["name"]: a for a in reg.get("agents", []) if a.get("enabled", True)}


def merged_agent_cfg(cfg, name, reg_entry):
    """Supervisor per-agent cfg overlaid on defaults, enriched from registry."""
    merged = dict(cfg.get("defaults", {}))
    merged.update(cfg.get("agents", {}).get(name, {}))
    merged.setdefault("type", reg_entry.get("type", "service"))
    if "nssm_service" not in merged and merged["type"] == "service":
        merged["nssm_service"] = merged.get("service_prefix", "agents-") + name
    return merged


def _in_working_hours(cfg):
    wh = cfg.get("working_hours", {})
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(wh.get("tz", "Asia/Kolkata")))
    except Exception:  # noqa: BLE001
        now = datetime.now()
    if now.weekday() not in wh.get("days", [0, 1, 2, 3, 4, 5]):
        return False
    start = wh.get("start", "09:30")
    end = wh.get("end", "21:30")
    cur = now.strftime("%H:%M")
    return start <= cur <= end


def _notify(text, group):
    if DRY:
        _log.info("[dry] would notify[%s]: %s", group, text.replace("\n", " | "))
        return
    try:
        notify.send(text, group=group)
    except Exception as e:  # noqa: BLE001
        _log.warning("escalation notify failed (non-fatal): %s", e)


def _escalation_text(agent, inc, plan, extra=""):
    acts = "; ".join(f"{a['action']} -> {a['result']}" for a in inc.get("actions", [])) or "none yet"
    return (
        f"[SUPERVISOR ESCALATION] agent '{agent}' needs you\n"
        f"- Problem: {inc['cause']} ({inc['severity']})\n"
        f"- What: {inc['detail']}\n"
        f"- Why / likely root cause: {plan.get('human_note', 'see log')}\n"
        f"- Tried automatically: {acts}\n"
        f"- Action required from you: {_action_required(inc['cause'])}\n"
        f"{extra}".strip()
    )


def _action_required(cause):
    m = {
        "LOGGED_OUT": "Re-scan the Baileys QR from the service's PNG after advancing wa_commands.cursor past pending adds.",
        "RATE_LIMIT": "Leave the WhatsApp account idle 48h+; do NOT re-link or retry.",
        "ADD_TIMEOUT": "Check agents-wa-capture: confirm it is linked and the drainer is not wedged. If the account is intentionally resting, keep adds paused and this can be ignored.",
        "ZOHO_AUTH": "Refresh the Zoho token (or switch Self Client -> Server-based app if writes 57).",
        "SERVICE_MISSING": "Re-register the NSSM service.",
        "SSL_CERT": "Install certifi + set SSL_CERT_FILE (machine).",
        "SPAWN_PY3": "Patch the code to spawn the venv python.exe, not python3.",
    }
    return m.get(cause, "Review the agent and confirm it is working again; this incident stays OPEN until you do.")


def handle_unhealthy(cfg, agent, acfg, probe):
    cause = probe["cause"]
    known = ledger.knowledge_for(agent, cause)
    inc = ledger.find_open(agent, cause) or ledger.open_incident(
        agent, cause, probe["detail"], probe.get("severity", "high"))
    ledger.learn(agent, cause)  # bump occurrence count on every detection

    plan = recovery.plan(probe, acfg, known)
    _log.warning("[%s] unhealthy: %s | strategy=%s", agent, probe["detail"], plan["strategy"])

    if plan["strategy"] == "escalate":
        if inc.get("status") != "escalated":
            ledger.mark_escalated(inc)
            ledger.learn(agent, cause, resolved=False)
            _notify(_escalation_text(agent, inc, plan), cfg.get("escalation_group"))
        return inc

    if plan["strategy"] == "restart":
        ok, msg, exhausted = recovery.restart_service(agent, acfg)
        ledger.record_action(inc, "restart_service", msg)
        if ok:
            ledger.mark_resolved(inc, "service restarted and RUNNING")
            ledger.learn(agent, cause, worked_action="nssm restart",
                         resolved=True)
            _notify(f"[OK] Supervisor auto-recovered '{agent}': {cause} - {msg}",
                    cfg.get("escalation_group"))
        elif exhausted:
            ledger.mark_escalated(inc)
            ledger.learn(agent, cause, resolved=False)
            _notify(_escalation_text(agent, inc, plan,
                    extra="- Auto-restart cap reached - not retrying."),
                    cfg.get("escalation_group"))
        # else: not exhausted, will retry next sweep
        return inc

    if plan["strategy"] == "rerun":
        ok, msg = recovery.rerun_scheduled(agent, acfg)
        ledger.record_action(inc, "rerun_scheduled", msg)
        if ok:
            ledger.mark_resolved(inc, "scheduled job re-ran successfully")
            ledger.learn(agent, cause, worked_action="rerun job", resolved=True)
            _notify(f"[OK] Supervisor re-ran '{agent}' successfully after {cause}.",
                    cfg.get("escalation_group"))
        else:
            ledger.mark_escalated(inc)
            ledger.learn(agent, cause, resolved=False)
            _notify(_escalation_text(agent, inc, plan), cfg.get("escalation_group"))
        return inc

    return inc


def handle_healthy(agent, probe):
    """Close any open incidents for an agent that is now healthy + record the win."""
    for inc in ledger.open_incidents():
        if inc["agent"] == agent:
            ledger.mark_resolved(inc, "agent healthy again on a later sweep")
            ledger.learn(agent, inc["cause"], resolved=True)
            _log.info("[%s] incident %s auto-resolved (healthy again)", agent, inc["id"])


def follow_up(cfg):
    """During working hours, re-ping unresolved escalated incidents."""
    if not _in_working_hours(cfg):
        return
    now = time.time()
    interval = cfg.get("defaults", {}).get("follow_up_mins", 30) * 60
    for inc in ledger.open_incidents():
        if inc.get("status") != "escalated":
            continue
        last = inc.get("last_followup_at")
        try:
            last_epoch = datetime.fromisoformat(last).timestamp() if last else 0
        except Exception:  # noqa: BLE001
            last_epoch = 0
        if now - last_epoch >= interval:
            ledger.mark_followup(inc)
            _notify(
                f"[FOLLOW-UP] '{inc['agent']}' incident {inc['id']} ({inc['cause']}) is STILL OPEN "
                f"since {inc['opened_at']}.\n- {inc['detail']}\n"
                f"- Action still required: {_action_required(inc['cause'])}\n"
                f"This stays open until the agent is confirmed working.",
                cfg.get("escalation_group"))


def sweep():
    cfg = load_config()
    try:
        registry = load_registry()
    except Exception as e:  # noqa: BLE001
        _log.error("cannot read registry: %s", e)
        return
    rules = cfg.get("log_patterns", {}).get("rules", [])

    for name, reg_entry in registry.items():
        acfg = merged_agent_cfg(cfg, name, reg_entry)
        if acfg.get("hold"):
            # Agent intentionally put ON HOLD by the user: do not probe, do not
            # escalate. Close any still-open incidents so they stop nagging.
            for inc in ledger.open_incidents():
                if inc["agent"] == name:
                    ledger.mark_resolved(inc, "agent put ON HOLD by user; monitoring paused")
            _log.info("[%s] ON HOLD (%s) - monitoring paused", name,
                      acfg.get("hold_reason", "no reason given"))
            continue
        p = health.probe(name, acfg, rules)
        if p["healthy"]:
            handle_healthy(name, p)
            _log.info("[%s] ok: %s", name, p["detail"])
        else:
            handle_unhealthy(cfg, name, acfg, p)

    follow_up(cfg)


def main(loop=True):
    cfg = load_config()
    _log.info("Supervisor started: sample=%ss dry=%s hours=%s",
              cfg.get("sample_secs", 60), DRY, cfg.get("working_hours"))
    once = "--once" in sys.argv
    while True:
        try:
            sweep()
        except Exception as e:  # noqa: BLE001 - the loop must never die
            _log.exception("sweep error (continuing): %s", e)
        if once or not loop:
            return
        time.sleep(int(cfg.get("sample_secs", 60)))


if __name__ == "__main__":
    main(loop="--once" not in sys.argv)
