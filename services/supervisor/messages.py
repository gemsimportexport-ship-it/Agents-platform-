"""services/supervisor/messages.py - plain-language report builder.

Turns an incident into a short, jargon-free Telegram message that answers:
  What happened? Why? What did I already do? Is it fixed? What should you do?
  What happens if ignored?

Everything here is written for a non-technical reader. ASCII only (VPS-safe).
"""

# Friendly, human names for each agent.
AGENT_NAMES = {
    "wa-capture": "WhatsApp Capture (reads payment screenshots from WhatsApp)",
    "bank-receipts": "Bank Receipts (turns payment screenshots into Zoho entries)",
    "wa-community": "WhatsApp Community (adds new customers to the WhatsApp group)",
    "zoho-cp-sync": "Zoho Cost-Price Sync (nightly price update in Zoho)",
    "daily-summary": "Daily Summary (end-of-day report to Telegram)",
    "shop-demand": "Shop Demand (daily low-stock list to the shop group)",
    "dashboard": "Dashboard (the web control panel)",
    "tg-skip": "Telegram Skip Control",
    "demo": "Demo (test agent)",
}

# For each problem: a plain 'what happened', 'why', 'what to do', and 'impact if ignored'.
CAUSE_INFO = {
    "LOGGED_OUT": {
        "what": "The WhatsApp connection logged out, so the agent can't send or read messages.",
        "why": "WhatsApp dropped the login (this usually needs a fresh QR scan to reconnect).",
        "todo": "Open the service's QR image and scan it again with the WhatsApp phone. (I will NOT auto-reconnect, because doing so can get the number banned.)",
        "impact": "Until it's reconnected, no new payments are captured and no customers are added.",
    },
    "RATE_LIMIT": {
        "what": "WhatsApp temporarily blocked the number for sending too much.",
        "why": "Too many messages/adds in a short time tripped WhatsApp's anti-spam limit.",
        "todo": "Leave the number alone for at least 2 days. Do NOT re-link or retry - that makes the block longer.",
        "impact": "Pushing it now risks a PERMANENT WhatsApp ban on the number.",
    },
    "ADD_TIMEOUT": {
        "what": "The agent tried to add customers to WhatsApp but the attempts timed out (nothing got added yet).",
        "why": "The WhatsApp connection is stuck or logged out, so the add requests didn't complete.",
        "todo": "Nothing needed for the customers - the agent keeps each one pending and automatically retries them on its next run. Only act if WhatsApp itself needs attention: check the WhatsApp Capture service is connected (or ignore this if you've paused WhatsApp on purpose).",
        "impact": "New customers won't actually join the WhatsApp group until WhatsApp is working again - but none are lost; they're queued and retried.",
    },
    "DRAIN_WEDGE": {
        "what": "The agent's task queue got stuck and stopped processing.",
        "why": "A single task hung and jammed the queue behind it.",
        "todo": "Nothing - I restarted it to clear the jam. Just confirm it's working.",
        "impact": "If it jams again repeatedly, messages/adds will keep stalling.",
    },
    "SERVICE_MISSING": {
        "what": "A background service that should be running is not installed.",
        "why": "The Windows service was removed or never registered under this name.",
        "todo": "Re-install the service (the deploy script does this).",
        "impact": "That agent cannot run at all until the service is restored.",
    },
    "SSL_CERT": {
        "what": "The agent couldn't connect securely to the internet (Zoho/Telegram).",
        "why": "The computer is missing the security certificates needed for HTTPS.",
        "todo": "Install the 'certifi' certificates (one-time setup).",
        "impact": "The agent can't talk to Zoho or Telegram until this is fixed.",
    },
    "SPAWN_PY3": {
        "what": "The agent tried to start a helper program that doesn't exist on Windows.",
        "why": "The code calls 'python3', but Windows only has 'python'.",
        "todo": "A small code fix is needed (point it at the correct Python).",
        "impact": "The affected step silently does nothing until fixed.",
    },
    "ZOHO_AUTH": {
        "what": "The agent couldn't log in to Zoho (or Zoho refused a change).",
        "why": "The Zoho access token expired, or the app type can't make changes.",
        "todo": "Refresh the Zoho login. If changes keep getting refused, the Zoho app type needs switching.",
        "impact": "Zoho entries/updates won't go through until the login is fixed.",
    },
    "ROUTER_DOWN": {
        "what": "A messaging helper was unreachable, but messages still went out the backup way.",
        "why": "An optional local router wasn't running.",
        "todo": "Usually nothing - delivery fell back automatically.",
        "impact": "Low - only matters if a message actually went missing.",
    },
    "SCHED_STALE": {
        "what": "A scheduled job didn't run (or didn't finish) on time today.",
        "why": "The scheduler may not have started it, or it failed partway.",
        "todo": "I tried to run it again. If it still fails, the schedule/setup needs a look.",
        "impact": "Today's report/sync for that job may be missing.",
    },
    "SERVICE_DOWN": {
        "what": "A background service stopped unexpectedly.",
        "why": "The service crashed or was stopped.",
        "todo": "Nothing - I restarted it. Just confirm it's running.",
        "impact": "While it's down, that agent isn't doing its job.",
    },
    "UNHANDLED": {
        "what": "The agent hit an unexpected error.",
        "why": "An error occurred that the code didn't handle.",
        "todo": "Check the details; a code fix may be needed.",
        "impact": "The agent may stop doing its job until fixed.",
    },
}

_DEFAULT = {
    "what": "An agent reported a problem.",
    "why": "Cause not classified - see details.",
    "todo": "Review the agent and confirm it's working again.",
    "impact": "That agent may not be doing its job correctly.",
}


def agent_name(agent):
    return AGENT_NAMES.get(agent, agent)


def _info(cause):
    return CAUSE_INFO.get(cause, _DEFAULT)


def alert(agent, inc, auto_actions, resolved, headline=None):
    """Build a plain-language alert answering the 6 questions.

    auto_actions: list of human strings describing what the Supervisor already did.
    resolved: True/False.
    """
    info = _info(inc.get("cause"))
    did = "; ".join(auto_actions) if auto_actions else "Nothing yet - this one needs a person."
    icon = "[OK]" if resolved else "[ACTION NEEDED]"
    head = headline or ("Fixed automatically" if resolved else "A problem needs your attention")

    lines = [
        f"{icon} {head}",
        f"Agent: {agent_name(agent)}",
        "",
        f"What happened: {info['what']}",
        f"Why: {info['why']}",
        f"What I already did: {did}",
        f"Is it fixed? {'YES - back to normal.' if resolved else 'NO - still open.'}",
    ]
    if not resolved:
        lines.append(f"What you need to do: {info['todo']}")
        lines.append(f"If ignored: {info['impact']}")
    return "\n".join(lines)


def followup(agent, inc):
    info = _info(inc.get("cause"))
    return "\n".join([
        "[REMINDER] A problem is still open",
        f"Agent: {agent_name(agent)}",
        "",
        f"What happened: {info['what']}",
        f"What you need to do: {info['todo']}",
        f"If ignored: {info['impact']}",
        "",
        "I'll keep reminding you during working hours until it's working again.",
    ])


def hold_notice(agent):
    return "\n".join([
        "[PAUSED] Monitoring paused by you",
        f"Agent: {agent_name(agent)}",
        "I will not watch or alert on this one until you turn it back on.",
    ])
