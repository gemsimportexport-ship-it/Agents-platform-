<#
  install_services.ps1 — register platform services with NSSM.

  Each service launches THROUGH platform\job_object.ps1 so the memory cap always
  applies. NSSM gives auto-start-on-boot, auto-restart-on-crash, and log redirection.
  Scheduled agents (zoho-cp-sync, daily-summary) are registered as Task Scheduler
  jobs instead (they fire and exit) — see the SCHEDULED section.

  Run on the VPS as Administrator AFTER install.ps1 and after editing .env.
    .\deploy\install_services.ps1
    .\deploy\install_services.ps1 -Remove   # unregister all
#>
param([switch]$Remove)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$venvPy = Join-Path $root ".venv\Scripts\python.exe"
$logs = Join-Path $root "logs"
$jobPs1 = Join-Path $root "platform\job_object.ps1"
$capMB = (Get-Content (Join-Path $root "config.json") -Raw | ConvertFrom-Json).job_object.total_cap_mb

# name -> launch command (all run inside the Job Object cap)
$services = @{
  "agents-bank-receipts" = @("-m","platform.run_agent","bank-receipts")
  "agents-pipeline-api"  = @("-m","services.pipeline_api.run")
  "agents-dashboard"     = @("-m","services.dashboard.run")
  "agents-watchdog"      = @("-m","services.watchdog.run")
}

if ($Remove) {
  foreach ($n in $services.Keys) { nssm stop $n 2>$null; nssm remove $n confirm 2>$null }
  Write-Host "Removed platform services." -ForegroundColor Yellow
  return
}

foreach ($name in $services.Keys) {
  $agentArgs = $services[$name] -join " "
  # NSSM runs powershell -> job_object.ps1 -> python -m ... (cap enforced)
  $ps = (Get-Command powershell).Source
  $jobArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$jobPs1`" -CapMB $capMB -Exe `"$venvPy`" -Args $agentArgs"

  nssm install $name $ps $jobArgs 2>$null
  nssm set $name AppDirectory $root
  nssm set $name AppStdout (Join-Path $logs "$name.out.log")
  nssm set $name AppStderr (Join-Path $logs "$name.err.log")
  nssm set $name AppRotateFiles 1
  nssm set $name AppRotateBytes 10485760
  nssm set $name Start SERVICE_AUTO_START
  nssm set $name AppExit Default Restart
  nssm set $name AppRestartDelay 5000
  Write-Host "registered $name" -ForegroundColor Green
}

Write-Host ""
Write-Host "== SCHEDULED agents (fire-and-exit) via Task Scheduler ==" -ForegroundColor Cyan
Write-Host "Register the nightly jobs (they also run inside the cap):"
Write-Host '  schtasks /Create /TN "agents-zoho-cp-sync" /TR "powershell -File C:\agents\platform\job_object.ps1 -Exe C:\agents\.venv\Scripts\python.exe -Args ''-m platform.run_agent zoho-cp-sync''" /SC DAILY /ST 22:30 /RL HIGHEST /F'
Write-Host '  schtasks /Create /TN "agents-daily-summary" /TR "powershell -File C:\agents\platform\job_object.ps1 -Exe C:\agents\.venv\Scripts\python.exe -Args ''-m platform.run_agent daily-summary''" /SC DAILY /ST 21:00 /RL HIGHEST /F'
Write-Host ""
Write-Host "Start services:  nssm start agents-bank-receipts   (etc.)" -ForegroundColor Green
