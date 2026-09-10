# VPS Deployment Checklist — Agents Platform (shared MT5 Windows box)

Follow top to bottom. MT5 is protected at every step. Nothing relies on the automation
until the Job Object cap is proven (Step 6). Commands run in PowerShell **as Administrator**
on the VPS unless marked (MAC).

Legend:  ✅ = safe/no MT5 impact   ⚠ = verify MT5 after this step

---

## 0. Prerequisites (MAC)  ✅
- [ ] Push the platform to a git repo (GitHub/GitLab private):
      `cd ~/.kiro/crew/workspace/agents-platform && git init && git add . && git commit -m "platform v1" && git remote add origin <repo> && git push -u origin main`
- [ ] Confirm you can RDP into the VPS, and note its public IP.

## 1. Baseline snapshot (VPS)  ✅  — your rollback safety net
- [ ] Take a full VPS snapshot in your provider's panel (label "pre-agents"). If anything
      goes wrong, you restore this and MT5 is untouched.

## 2. Enable OpenSSH so you can deploy from the Mac (VPS)  ✅
- [ ] `Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0`
- [ ] `Start-Service sshd; Set-Service -Name sshd -StartupType Automatic`
- [ ] `New-NetFirewallRule -Name sshd -DisplayName 'OpenSSH' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22`
- [ ] (MAC) copy your key:  `ssh-copy-id administrator@<VPS-IP>`  (or paste your pubkey into `C:\Users\Administrator\.ssh\authorized_keys`)
- [ ] Test from Mac:  `ssh administrator@<VPS-IP> "echo ok"`

## 3. Clone the platform (VPS)  ✅
- [ ] `git clone <repo> C:\agents`
- [ ] `cd C:\agents`

## 4. Install prerequisites (VPS)  ✅  — installs tools only, does NOT touch MT5
- [ ] `.\deploy\install.ps1`   (Python, Node LTS, NSSM, Git via winget; venv; deps)
- [ ] Open a NEW PowerShell (so PATH refreshes), `cd C:\agents`.

## 5. Configure secrets (VPS)  ✅
- [ ] `notepad .env`  — fill in (from `.env.example`):
      - Telegram: `TELEGRAM_TOKEN`, `ROUTER_URL` (or reuse the existing GNG bot)
      - Zoho: `ZOHO_CLIENT_ID/SECRET/REFRESH_TOKEN/ORG_ID` (the working refresh-token app)
      - `WA_GROUP_NAME=BANK RECEIPTS`
- [ ] Lock it down:  `icacls .env /inheritance:r /grant:r "Administrator:F"`

## 6. ⚠ PROVE THE MEMORY CAP BEFORE RELYING ON ANYTHING (VPS)
This is the MT5-safety gate. Do NOT skip.
- [ ] Set the cap from your headroom result in `config.json` -> `job_object.total_cap_mb`
      (you have ~5.4 GB free at peak; 1800 MB is safe and leaves MT5 ~3.5 GB spare).
- [ ] Deliberately test the kill: launch a memory hog inside the cap and confirm Windows
      kills it, NOT MT5:
      `powershell -File platform\job_object.ps1 -CapMB 300 -Exe python -Args '-c','x=bytearray(600*1024*1024); import time; time.sleep(60)'`
      → expect the process to be killed by the job (exceeded 300 MB), MT5 unaffected.
- [ ] Watch Task Manager during the test: MT5 (terminal64) memory/CPU must not move.

## 7. First pipeline run, no capture yet (VPS)  ✅
- [ ] Seed data: copy a WhatsApp export `_chat.txt` + images into
      `C:\agents\agents\bank-receipts\data\` (or skip — capture will fill it).
- [ ] Refresh Zoho cache + run once:
      `.\.venv\Scripts\python.exe -m platform.run_agent bank-receipts`
- [ ] Confirm it logs "pipeline complete" and the dashboard serves on 127.0.0.1:4200
      (browse via RDP, or SSH-tunnel from the Mac).

## 8. ⚠ Validate Windows OCR vs the Apple-Vision baseline (VPS)
- [ ] Run OCR on the same receipts and eyeball accuracy (amount/UTR/date). Windows.Media.Ocr
      should be close; if a language pack is missing, install English OCR:
      `Settings > Time & Language > Language > English > Optional features > OCR`.
- [ ] If accuracy is poor on stylized receipts, we tune the parser or switch that agent to
      a cloud OCR — decide before relying on auto-extraction.

## 9. Register services under NSSM (VPS)  ✅  — all inside the cap
- [ ] `.\deploy\install_services.ps1`
- [ ] Register the scheduled jobs (the script prints the exact `schtasks` lines for
      zoho-cp-sync @22:30 and daily-summary @21:00).

## 10. Bring up WhatsApp capture (VPS)  ⚠ one-time QR
- [ ] `cd C:\agents\services\wa-capture; npm ci`
- [ ] First login (foreground, to scan QR):  `node index.js`
      → a QR prints; scan it in WhatsApp → Linked Devices. Auth persists in `.\auth`.
- [ ] Ctrl+C, then start it as a service:  `nssm start agents-wa-capture`

## 11. Start everything + verify (VPS)  ⚠
- [ ] `nssm start agents-bank-receipts` (and pipeline-api/dashboard once built)
- [ ] `nssm start agents-watchdog`
- [ ] `Get-Service agents-*`  → all Running.
- [ ] Post a test receipt in BANK RECEIPTS → confirm it appears in the dashboard within
      a minute or two.

## 12. ⚠ Soak test — the real acceptance gate
- [ ] Let everything run through a FULL trading session with MT5 live.
- [ ] Watch: MT5 memory/CPU steady, no missed trades, watchdog never had to pause (or
      paused cleanly and MT5 was fine). Free RAM stays above the floor.
- [ ] Only after a clean soak do you rely on the automation.

## 13. Ongoing (MAC)  ✅  — the daily loop
- [ ] `export VPS=administrator@<VPS-IP>`
- [ ] Edit in Kiro → `make run A=<agent>` to test locally → `git commit` → `make deploy`
- [ ] `make status` / `make logs` to check the VPS.

## Rollback at any point
- Restore the Step-1 snapshot, OR `nssm stop agents-*` to halt all automation instantly —
  either way MT5 keeps running untouched.

## Not-yet-built (skip their service starts until done)
- `services/pipeline-api` (webhook trigger) — capture currently triggers the pipeline
  directly, so this is optional for v1.
- `agents/zoho-cp-sync` port — until ported, keep running your existing sync as-is.
