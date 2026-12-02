# daily-sales agent: deploy and runbook

Every day at 11:59 AM IST it reads **yesterday's invoices** from Zoho Books, groups them by
sales person, divides every amount by 100 for display, and posts one message to a WhatsApp
group through the **existing** Baileys `wa-capture` session. No new WhatsApp client.

## Files
- `run.py`: orchestrator (build, retry, send, log, alert)
- `zoho_client.py`: read-only Zoho Books client (same credentials as the other agents)
- `reports/`: one module per report. `salesperson_sales.py` is the first.
- `period.py`: resolves the date range (daily today; weekly/monthly go here)
- `formatting.py`: /100, 2 decimals, rupee sign, Indian commas
- `wa_bridge.py`: file bridge to the wa-capture drainer (`send-group`, `list`)
- `config.json`: group, time, time zone, organization, date offset, statuses
- `data/runs.jsonl`: execution log (one line per run, with status)
- `data/state.json`: dates already sent (prevents a duplicate post)

## Rules implemented
- Invoice `date` equals the report date (offset 1 = yesterday, computed in Asia/Kolkata).
- Statuses `draft` and `void` are dropped (`report.exclude_statuses`).
- Amount used is the invoice `total`; shown amount = total / 100, always 2 decimals.
- Sorted highest first. People with no sales do not appear.
- Invoices with no sales person are grouped as `NO SALES PERSON`, so the grand total matches Zoho.

## One-time setup on the VPS
1. Copy the `daily-sales` folder to `C:\agents\agents\daily-sales`, plus
   `platform\registry.json` and `deploy\install_daily_sales_task.ps1`.
2. Check the Zoho credentials path in `config.json` (`zoho.credentials_path`).
3. Find the group JID (the WhatsApp account must be a member of the group):
   `python run.py --discover-group`
   Put the JID in `whatsapp.target_group_jid`. Also set `whatsapp.target_group_name`.
4. Dry-run (prints the message, sends nothing):
   `python run.py --date 2026-12-01`
5. Test a real send once: `python run.py --live --date 2026-12-01`
   (add `--force` to send the same date again).
6. Register the daily task (elevated PowerShell):
   `.\deploy\install_daily_sales_task.ps1`
   It converts 11:59 IST to the VPS local time. The task runs `run.py --live`.

## Errors
- Zoho/report failure: the whole step retries 3 times, 60 s apart, with the full error logged.
  After that the admin gets a Telegram alert (same group as the other agents) and nothing is sent.
- WhatsApp send failure: 3 tries. If the bridge times out the agent does not resend (the command
  may still be queued, so a resend could post twice) and alerts instead.
- Exit codes: 2 report failed, 3 no group JID, 4 send failed, 5 config error.

## Adding a future report
1. Add `reports/<name>.py` with a `Report` class: `collect(client, cfg, start, end)` and `render(data, cfg)`.
2. Register it in `reports/__init__.py`.
3. Set `report.name` in a config copy, or add a new period in `period.py` for weekly/monthly.
Zoho reads that need other endpoints (items, customers, payments) are added to `zoho_client.py`.

## Tests
`python -m unittest tests.test_report -v`
