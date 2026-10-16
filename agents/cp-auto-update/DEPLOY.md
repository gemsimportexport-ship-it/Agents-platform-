# CP AUTO UPDATE -- VPS deploy + keep-alive

Moves the daily Replacement Cost-Price sync off the Mac onto the always-on VPS
(C:\agents). Delivery is **Telegram** (the channel that was actually working --
"cp-auto-update" -> GNG BROADCAST group, chat -5290472383), sent via the shared
`shared.notify` helper that the other VPS agents use. It sends DIRECT to Telegram
(the removed :4100 router is NOT required). WhatsApp is an optional extra, off by
default.

Repo path on VPS: `C:\agents\agents\cp-auto-update\`

Why CP stopped after ~5 Oct: it still ran on the Mac and posted to the dead
:4100 router with no fallback. The VPS agents kept working because they use
`shared.notify`, which falls back to direct Telegram. This agent uses the same
path, so it survives the router being gone.

------------------------------------------------------------------------------
## STEP 1 -- Push from the Mac (you run this)

    cd ~/.kiro/crew/workspace/agents-platform
    git add agents/cp-auto-update
    git commit -m "Add cp-auto-update VPS agent (Zoho cost-price sync + Telegram notify)"
    git push origin main

------------------------------------------------------------------------------
## STEP 2 -- Pull on the VPS (PowerShell)

    cd C:\agents
    git pull

------------------------------------------------------------------------------
## STEP 3 -- Zoho credentials on the VPS (one time)

The agent reads Zoho creds from:
    C:\agents\agents\cp-auto-update\config\zoho_credentials.json

If the VPS already has these creds (shop-demand / an earlier zoho-cp-sync copy),
just copy that file into the path above. Otherwise, on the VPS:

    New-Item -ItemType Directory -Force C:\agents\agents\cp-auto-update\config | Out-Null

Then create that zoho_credentials.json with the SAME contents as the Mac file
(`~/.kiro/crew/workspace/zoho-cp-sync/config/zoho_credentials.json`):
region, organization_id, client_id, client_secret, refresh_token,
accounts_domain, api_domain, books_base_url, redirect_uri, app_type, scope.

(Or set a machine env var ZOHO_CREDENTIALS pointing at an existing creds file.)

Telegram needs NO new setup: TELEGRAM_TOKEN is already in the platform .env
(powers shop-demand etc.), and cp-auto-update -> -5290472383 is already mapped
in C:\agents\config.json. No WhatsApp JID is needed unless you turn WhatsApp on.

------------------------------------------------------------------------------
## STEP 4 -- Test (dry-run, then one live send)

    cd C:\agents\agents\cp-auto-update
    python run.py --report          # dry-run: NO Zoho writes, NO Telegram

    python run.py --live --report   # updates Zoho AND posts to the Telegram group

Check: the GNG BROADCAST Telegram group gets the report, and stderr shows
`[tg] telegram send OK (group=cp-auto-update)`.

If it prints `[tg] shared.notify unavailable ...` the import path failed -- make
sure you run from inside C:\agents\agents\cp-auto-update (the script adds the
repo root to sys.path automatically). If it prints `direct Telegram unavailable
(token=False ...)` the .env TELEGRAM_TOKEN isn't being picked up -- confirm the
platform .env is at C:\agents\.env.

------------------------------------------------------------------------------
## STEP 5 -- Schedule daily (Windows Task Scheduler)

Run in an ADMIN PowerShell. Use the venv python if the platform uses one.

    $py  = "C:\agents\.venv\Scripts\python.exe"   # or: (Get-Command python).Source
    $dir = "C:\agents\agents\cp-auto-update"
    $act = New-ScheduledTaskAction -Execute $py -Argument "run.py --live --report" -WorkingDirectory $dir
    $trg = New-ScheduledTaskTrigger -Daily -At 10:30PM
    $set = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName "CpAutoUpdateDaily" -Action $act -Trigger $trg -Settings $set -Description "Daily Zoho Replacement cost-price sync + CP AUTO UPDATE Telegram report" -RunLevel Highest

Verify + smoke-test:

    Get-ScheduledTask -TaskName CpAutoUpdateDaily
    Start-ScheduledTask -TaskName CpAutoUpdateDaily    # fires it now

TIMEZONE: the trigger time is the VPS clock. Check `Get-TimeZone`. If the VPS is
UTC and you want 22:30 IST, set the trigger to 5:00PM (17:00 UTC = 22:30 IST).

------------------------------------------------------------------------------
## STEP 6 -- Turn OFF the old Mac job (so it stops silently failing)

On the Mac:

    launchctl bootout gui/$(id -u)/com.gng.zoho-cp-sync 2>/dev/null
    launchctl disable gui/$(id -u)/com.gng.zoho-cp-sync
    mv ~/Library/LaunchAgents/com.gng.zoho-cp-sync.plist \
       ~/Library/LaunchAgents/com.gng.zoho-cp-sync.plist.disabled

------------------------------------------------------------------------------
## OPTIONAL -- also post to the WhatsApp CP AUTO UPDATE group

1. On the VPS: `python run.py --discover-group` (needs agents-wa-capture Running).
2. Copy the CP AUTO UPDATE group's JID into config.json -> whatsapp.target_group_jid.
3. Set whatsapp.enabled = true. Next run posts to BOTH Telegram and WhatsApp.

------------------------------------------------------------------------------
## Keep-alive notes
- VPS is always on, so 22:30 no longer depends on the Mac being awake.
- Telegram delivery needs only TELEGRAM_TOKEN in .env (already there) -- no
  always-on service, no router.
- `emergency_stop: true` halts a run cleanly without unscheduling.
- Logs: C:\agents\agents\cp-auto-update\logs\ (audit.log, latest_report.txt, per-run JSON).
