r"""services/supervisor/digest.py - weekly improvement-suggestions digest.

Reads the Supervisor's own incident ledger + knowledge base and produces a
prioritized, human-readable report of how to make the Zoho agents better:

  - repeat offenders (same (agent,cause) seen N times)  -> prevention suggestion
  - low auto-resolve rate (escalated >> resolved)       -> recovery gap
  - chronic open incidents                              -> bottleneck
  - per-cause canned improvement advice (prompt/logic/validation level)

It SUGGESTS, it does not edit any agent's code. Output goes to Telegram via
shared.notify (ASCII only). Run weekly:
    python services\supervisor\digest.py            (send)
    python services\supervisor\digest.py --print    (print only, no send)
"""
import os
import sys
from collections import Counter
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from shared import log, notify  # noqa: E402
import ledger  # noqa: E402

_log = log.get_logger("supervisor-digest")

# per-cause improvement advice, at the prompt/logic/validation level
_IMPROVE = {
    "LOGGED_OUT": "Add a liveness self-check that pings the Baileys socket and alerts BEFORE adds "
                  "start timing out; auto-advance wa_commands.cursor past pending adds on reconnect.",
    "RATE_LIMIT": "Lower the daily add cap and add a cooldown backoff after the first 408/429 so the "
                  "account is never driven into a rate-limit again.",
    "ADD_TIMEOUT": "Wrap every remote Baileys call in a hard timeout + a busy-watchdog that force-clears "
                   "the drain flag; gate adds on a real liveness probe, not onWhatsApp().",
    "DRAIN_WEDGE": "Reduce MAX_PER_PASS and ensure the drain watchdog cannot overlap passes "
                   "(single-flight guard) so one slow pass cannot wedge the loop.",
    "SPAWN_PY3": "Replace every 'python3' spawn with the explicit venv python.exe path.",
    "SSL_CERT": "Pin SSL_CERT_FILE to certifi in the NSSM service env so a fresh interpreter never "
                "fails cert verification.",
    "ZOHO_AUTH": "Add a token-refresh preflight before each Zoho batch; if writes return code 57, the "
                 "client is a Self Client - migrate to a Server-based app.",
    "ROUTER_DOWN": "The :4100 router is optional; confirm direct-Telegram fallback is the default so a "
                   "router outage never drops a notification.",
    "SCHED_STALE": "The scheduled run did not log its success marker in time - verify the scheduler "
                   "(Task Scheduler/cron) actually fires it, and that the success marker is logged.",
    "UNHANDLED": "An unhandled exception/rejection reached the top level - add a global handler that "
                 "logs the full stack and keeps the service alive.",
}


def _pct(n, d):
    return f"{(100.0 * n / d):.0f}%" if d else "n/a"


def build_report():
    kb = ledger.load_knowledge()
    open_incs = ledger.open_incidents()

    lines = []
    lines.append("[SUPERVISOR WEEKLY DIGEST] agent improvement suggestions")
    lines.append(f"generated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    lines.append("")

    if not kb and not open_incs:
        lines.append("No incidents recorded yet. Nothing to suggest - the ecosystem has been quiet.")
        return "\n".join(lines)

    # 1. repeat offenders, ranked by occurrences
    recs = sorted(kb.values(), key=lambda r: r.get("occurrences", 0), reverse=True)
    offenders = [r for r in recs if r.get("occurrences", 0) >= 2]
    if offenders:
        lines.append("TOP REPEAT ISSUES (fix the cause, not the symptom):")
        for r in offenders[:8]:
            occ = r.get("occurrences", 0)
            res = r.get("resolved_count", 0)
            esc = r.get("escalated_count", 0)
            advice = _IMPROVE.get(r["cause"], "Review this failure's root cause and add a guard.")
            lines.append(f"- {r['agent']} / {r['cause']}: seen {occ}x, "
                         f"auto-resolved {res} ({_pct(res, res + esc)}), escalated {esc}")
            if r.get("root_cause"):
                lines.append(f"    root cause: {r['root_cause']}")
            lines.append(f"    suggest: {advice}")
        lines.append("")

    # 2. recovery gaps: escalated more than resolved
    gaps = [r for r in recs if r.get("escalated_count", 0) > r.get("resolved_count", 0)
            and (r.get("escalated_count", 0) + r.get("resolved_count", 0)) >= 2]
    if gaps:
        lines.append("RECOVERY GAPS (Supervisor cannot auto-fix these yet):")
        for r in gaps[:6]:
            lines.append(f"- {r['agent']} / {r['cause']}: escalated {r['escalated_count']} vs "
                         f"resolved {r['resolved_count']} - needs a safe auto-recovery path or a code fix.")
        lines.append("")

    # 3. chronic open incidents
    if open_incs:
        by_agent = Counter(i["agent"] for i in open_incs)
        lines.append("CURRENTLY OPEN:")
        for agent, n in by_agent.most_common():
            causes = ", ".join(sorted({i["cause"] for i in open_incs if i["agent"] == agent}))
            lines.append(f"- {agent}: {n} open ({causes})")
        lines.append("")

    lines.append("Reply with which suggestions to apply; the Supervisor does not change agent code on its own.")
    return "\n".join(lines)


def main():
    report = build_report()
    if "--print" in sys.argv:
        print(report)
        return
    try:
        import json
        scfg = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
        group = scfg.get("escalation_group", "agents-manager-report")
        notify.send(report, group=group)
        _log.info("weekly digest sent to %s (%d chars)", group, len(report))
    except Exception as e:  # noqa: BLE001
        _log.warning("digest send failed (non-fatal): %s", e)
        print(report)


if __name__ == "__main__":
    main()
