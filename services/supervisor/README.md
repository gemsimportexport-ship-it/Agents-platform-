# Supervisor (Manager) Agent

Monitors **every Zoho agent** on the VPS, auto-recovers what it safely can, keeps a
learning incident ledger, and escalates to you on Telegram with a full explanation
when human action is genuinely required.

It runs **on the VPS** as the NSSM service `agents-supervisor` (no inbound channel
needed; it pushes escalations out via `shared.notify` -> direct Telegram).

## What it does each sweep (every `sample_secs`, default 60s)

1. Reads `platform/registry.json` — so **new agents are auto-discovered** (add one
   to the registry and the Supervisor watches it; override its health/recovery in
   `services/supervisor/config.json` under `agents.<name>`).
2. Probes each **enabled** agent (`health.py`):
   - `service`: NSSM status (RUNNING/STOPPED/MISSING) **plus** a log scan for
     in-process failures (e.g. a Baileys 401 while the Node process stays up).
   - `scheduled`: did a success marker appear in the log within `grace_mins` of its
     due time? Otherwise `SCHED_STALE`.
3. On a failure, consults the **knowledge base** and applies recovery (`recovery.py`):
   - plain service crash -> `nssm restart` (rate-limited: `max_restarts_per_hour`
     with backoff; cap reached -> escalate).
   - scheduled miss/failure -> re-run once -> else escalate.
   - **never auto-restarts** `LOGGED_OUT`, `RATE_LIMIT`, `ZOHO_AUTH`,
     `SERVICE_MISSING` — those need a human, so it escalates immediately.
4. Recovered -> closes the incident and **learns what worked**.
5. During **working hours** (`working_hours` in config), **follows up** on each open
   escalated incident every `follow_up_mins` until it is confirmed resolved.

## Continuous learning

`services/supervisor/data/` (gitignored, created at runtime):
- `incidents.jsonl` — append-only lifecycle of every incident (detected ->
  attempts -> resolved/escalated). The audit trail: *which agent, what, why, what
  was tried, what you must do*.
- `knowledge.json` — distilled per `(agent, cause)`: occurrences, what recovery
  worked, root-cause and prevention notes, resolved/escalated counts. Read **before**
  acting so the known-good fix is applied first and escalations cite prior fixes.

## Weekly improvement-suggestions digest

`digest.py` reads the incident ledger + knowledge base and sends a prioritized
report to Telegram: top repeat issues (with root cause + a concrete prompt/logic/
validation fix), recovery gaps the Supervisor cannot auto-fix yet, and currently
open incidents. It SUGGESTS only - it never edits another agent's code. The
installer registers it as a Scheduled Task `agents-supervisor-digest` (Mon 09:30).

```powershell
# run it on demand (print, no send):
.\.venv\Scripts\python services\supervisor\digest.py --print
# send now:
.\.venv\Scripts\python services\supervisor\digest.py
```

## Install on the VPS

```powershell
cd C:\agents
git pull
# (ensure .venv exists and certifi is installed: .\.venv\Scripts\python -m pip install certifi)
# run PowerShell AS ADMINISTRATOR:
powershell -ExecutionPolicy Bypass -File .\deploy\install_supervisor.ps1
Get-Content .\logs\supervisor.log -Tail 40 -Wait
```

## Test without side effects

```powershell
# one sweep, no restarts, no Telegram — just prints what it WOULD do
.\.venv\Scripts\python services\supervisor\run.py --once --dry
```

## Known failure signatures it recognizes (`config.json` log_patterns)

`LOGGED_OUT` (Baileys 401), `RATE_LIMIT`, `DRAIN_WEDGE` (busy stuck),
`SPAWN_PY3`, `SSL_CERT`, `ROUTER_DOWN`, `ZOHO_AUTH` (incl. code 57), `UNHANDLED`.
Add more by appending a `{cause, severity, pattern}` rule — no code change.

## Safety

- Restarting a service only reconnects its process; the Supervisor **never** edits
  an agent's config or EMERGENCY_STOP.
- It **never** touches MT5 (that boundary is the RAM watchdog's; the Supervisor only
  manages the `agents-*` services in the registry).
- A logged-out WhatsApp session is **never** auto-restarted (that re-drains pending
  adds and risks a ban) — it escalates for a human QR re-scan.
