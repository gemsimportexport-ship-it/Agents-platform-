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
import messages  # noqa: E402  plain-language Telegram report builder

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
            _notify(messages.alert(agent, inc, [], resolved=False),
                    cfg.get("escalation_group"))
        return inc

    if plan["strategy"] == "restart":
        ok, msg, exhausted = recovery.restart_service(agent, acfg)
        ledger.record_action(inc, "restart_service", msg)
        if ok:
            ledger.mark_resolved(inc, "service restarted and RUNNING")
            ledger.learn(agent, cause, worked_action="nssm restart",
                         resolved=True)
            _notify(messages.alert(agent, inc, ["I restarted the service and it is running again."],
                                   resolved=True),
                    cfg.get("escalation_group"))
        elif exhausted:
            ledger.mark_escalated(inc)
            ledger.learn(agent, cause, resolved=False)
            _notify(messages.alert(agent, inc,
                    ["I tried restarting it several times but it keeps failing, so I stopped retrying."],
                    resolved=False),
                    cfg.get("escalation_group"))
        # else: not exhausted, will retry next sweep
        return inc

    if plan["strategy"] == "rerun":
        ok, msg = recovery.rerun_scheduled(agent, acfg)
        ledger.record_action(inc, "rerun_scheduled", msg)
        if ok:
            ledger.mark_resolved(inc, "scheduled job re-ran successfully")
            ledger.learn(agent, cause, worked_action="rerun job", resolved=True)
            _notify(messages.alert(agent, inc, ["I ran the job again and it finished successfully."],
                                   resolved=True),
                    cfg.get("escalation_group"))
        else:
            ledger.mark_escalated(inc)
            ledger.learn(agent, cause, resolved=False)
            _notify(messages.alert(agent, inc, ["I tried running the job again but it failed."],
                                   resolved=False),
                    cfg.get("escalation_group"))
        return inc

    return inc


def handle_healthy(agent, probe, cfg=None):
    """Close any open incidents for an agent that is now healthy + record the win."""
    for inc in ledger.open_incidents():
        if inc["agent"] == agent:
            was_escalated = inc.get("status") == "escalated"
            ledger.mark_resolved(inc, "agent healthy again on a later sweep")
            ledger.learn(agent, inc["cause"], resolved=True)
            _log.info("[%s] incident %s auto-resolved (healthy again)", agent, inc["id"])
            # If we had bothered the user about it, tell them the good news too.
            if was_escalated and cfg is not None:
                _notify(messages.alert(agent, inc,
                        ["It recovered on its own and is back to normal."],
                        resolved=True, headline="Good news - a problem cleared up"),
                        cfg.get("escalation_group"))


def follow_up(cfg):
    """During working hours, re-ping unresolved escalated incidents.

    Sends at most ONE reminder per agent per cycle: when an agent has several open
    incidents (e.g. ADD_TIMEOUT and SCHED_STALE from the same root cause), the
    highest-priority one is chosen so the user is not double-pinged.
    """
    if not _in_working_hours(cfg):
        return
    now = time.time()
    interval = cfg.get("defaults", {}).get("follow_up_mins", 30) * 60

    # Causes the owning agent retries itself every run: escalate once, then stay
    # quiet. A re-ping would add no information (e.g. wa-community ADD_TIMEOUT -
    # the customer is left 'pending' and re-attempted on the next run on its own).
    self_healing = set(cfg.get("defaults", {}).get("self_healing_causes", []))

    # severity order for choosing the one incident to report per agent
    priority = {"LOGGED_OUT": 5, "RATE_LIMIT": 5, "ZOHO_AUTH": 4, "ADD_TIMEOUT": 3,
                "SERVICE_DOWN": 3, "SERVICE_MISSING": 3, "DRAIN_WEDGE": 2,
                "SSL_CERT": 2, "SPAWN_PY3": 2, "SCHED_STALE": 1, "UNHANDLED": 1}

    # group escalated incidents by agent, excluding self-healing causes entirely
    by_agent = {}
    for inc in ledger.open_incidents():
        if inc.get("status") == "escalated" and inc.get("cause") not in self_healing:
            by_agent.setdefault(inc["agent"], []).append(inc)

    for agent, incs in by_agent.items():
        # pick the most important incident for this agent
        chosen = max(incs, key=lambda i: priority.get(i.get("cause"), 0))
        last = chosen.get("last_followup_at")
        try:
            last_epoch = datetime.fromisoformat(last).timestamp() if last else 0
        except Exception:  # noqa: BLE001
            last_epoch = 0
        if now - last_epoch >= interval:
            # mark ALL of this agent's incidents followed-up so the quieter ones
            # don't start their own timer and re-ping next cycle.
            for inc in incs:
                ledger.mark_followup(inc)
            _notify(messages.followup(agent, chosen), cfg.get("escalation_group"))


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
            handle_healthy(name, p, cfg)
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
