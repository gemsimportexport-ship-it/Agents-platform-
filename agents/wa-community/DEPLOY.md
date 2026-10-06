# WhatsApp Community Auto-Add Agent — Deploy & Operate

Adds every **billed Zoho Books customer** to your WhatsApp Community (or, when
WhatsApp refuses the silent add, sends a personal invite link and follows up for
7 days), then reports to the **GNG AUTOMATION** Telegram group once a day.

It **reuses** the existing infrastructure — no new auth:
- **Zoho Books OAuth** → `zoho-cp-sync/config/zoho_credentials.json` (the CP Auto Update app).
- **WhatsApp session** → the Baileys `wa-capture` service's `auth/` (one session, no 2nd client).
- **Telegram** → the shared router on `:4100` (`shared/notify.py`), group `cp-auto-update`.

## Architecture (why it's split Python + Node)

```
Zoho Books ──> run.py (Python)  ── writes ──>  data/wa_commands.jsonl
                 │  SQLite state                        │
                 │  reminder logic              wa-capture (Baileys, Node)
                 │  Telegram report             attachCommandDrainer()
                 ▼                                       │  executes add/send
            router :4100 ──> Telegram          <── writes data/wa_results.jsonl
```

The Python agent NEVER opens a WhatsApp client (a 2nd client on the same session
corrupts it — a known failure). It appends command lines; the already-running
Baileys `wa-capture` process drains them on its live socket and writes results back.

## One-time setup on the VPS

1. **Fill the two required config values** in `agents/wa-community/config.json`:
   - `community.invite_link` — your Community's public join link
     (`https://chat.whatsapp.com/XXXXXXXX`). **Required** for invites/reminders.
   - `community.add_group_jid` — the `...@g.us` JID of the group inside the
     Community that new members join (the General/Announcement group). The bot's
     WhatsApp number must be an **admin** of that group for auto-add to work.
     **Leave empty** to skip auto-add and always send the invite link (safer).

   To find the group JID, with `wa-capture` running, check its startup log line
   `watching group jid ...@g.us`, or query `sock.groupFetchAllParticipating()`.

2. **Confirm `wa-capture` is the live WhatsApp engine** and is running (it already
   is, for bank-receipts). The drainer auto-attaches on connect — no restart flags
   needed beyond redeploying the updated `services/wa-capture/`:
   ```
   services/wa-capture/index.js        (edited: imports + attaches the drainer)
   services/wa-capture/wa-commands.js   (new: the add/send drainer)
   ```
   Restart the `wa-capture` NSSM service once after deploy.

3. **Zoho scope** — the existing refresh token has `ZohoBooks.fullaccess.ALL`,
   which already covers `invoices` + `contacts` reads. Nothing to change.

## Running

```bash
cd agents-platform
# DRY-RUN (default): fetches, extracts, plans, builds + SENDS the Telegram report,
# but performs NO WhatsApp add/send and writes NO 'joined'/'invited' status.
python3 agents/wa-community/run.py

# LIVE: performs adds/invites/reminders and advances the invoice high-water mark.
python3 agents/wa-community/run.py --live

# Re-send today's report only:
python3 agents/wa-community/run.py --report-only
```

Flip `run.mode` to `"live"` in config (or pass `--live`) once a dry-run looks right.
`run.emergency_stop: true` halts all WhatsApp traffic instantly but keeps fetching
+ reporting.

## Schedule (every 24h)

Registered in `platform/registry.json` as `wa-community`, cron `0 10 * * *`
(10:00 server time). On a Windows VPS it runs via the platform's NSSM/Task
Scheduler wiring like the other scheduled agents. Standalone cron equivalent:
```
0 10 * * *  cd /path/to/agents-platform && .venv/bin/python agents/wa-community/run.py --live >> logs/wa-community.cron.log 2>&1
```

## Safety valves (anti-ban)

- **Inter-send gap**: `WA_SEND_GAP_MS` (default 8s) between every add/send.
- **Hard daily cap** at the Baileys choke point: `WA_MAX_SENDS_PER_DAY` (default
  400) — independent of the agent, so no agent bug can flood WhatsApp.
- **Per-run cap**: `whatsapp.max_sends_per_run` (default 150).
- First-run invoice lookback is 1 day (`zoho.lookback_days_first_run`) so the
  very first live run does not message a huge backlog. Raise deliberately if you
  want to sweep history.

## State / data (`agents/wa-community/data/`)

- `wa_community.db` — one row per customer: id, name, mobile, number source,
  first invoice date, status (`pending|invited|joined|manual`), joined date,
  invite date, reminder count, last reminder/check dates, manual-followup flag.
  Survives restarts → reminders resume correctly, no duplicate processing.
- `wa_commands.jsonl` / `wa_results.jsonl` / `wa_commands.cursor` — the bridge.
- `logs/latest_report.txt`, `logs/report_*.txt` — report archive.

## Known limitation (be realistic)

WhatsApp does **not** reliably allow silently adding an arbitrary number to a
group/Community. Numbers with "who can add me to groups" restricted — most of
them — return a non-200 participant status; the agent treats that as Scenario 2
and sends the invite link instead. So in practice expect **most** customers to go
through the invite+reminder path, not auto-add. The daily report counts both.
