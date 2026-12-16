# DAILY AUDIT agent - deploy (VPS PowerShell)

1. Mac Terminal: commit + push (you run the push).
2. VPS PowerShell:  cd C:\agents ; git pull
3. One-time starting point (read-only, takes 10-30 min, loads 30 days of sales for price averages):
     cd C:\agents\agents\daily-audit ; C:\agents\.venv\Scripts\python.exe run.py --seed
4. Dry run (prints what it would send; saves and sends nothing):
     C:\agents\.venv\Scripts\python.exe run.py --dry-run
5. Create the two Telegram groups, add the bot, put the chat ids in C:\agents\config.json
   (notifications.telegram_chat_ids: "daily-audit", "interpol"). Until then alerts stay queued.
6. Set "run.mode" to "live" in agents\daily-audit\config.json.
7. Schedule 11:30 PM:
     schtasks /Create /TN "DailyAuditNightly" /TR "C:\agents\.venv\Scripts\python.exe C:\agents\agents\daily-audit\run.py" /SC DAILY /ST 23:30 /RU SYSTEM /F

Notes
- Punch date = date the invoice was marked Sent (read from the invoice's Zoho history; falls back to the date the agent first saw it).
- Only invoices/bills created after the seed are audited. Old invoices are never audited, but edits to invoices audited by this agent are reported to INTERPOL at any age.
- State: agents\daily-audit\data\audit.db (back it up; deleting it restarts from scratch).
