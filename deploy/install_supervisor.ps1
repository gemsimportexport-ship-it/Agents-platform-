# install_supervisor.ps1 - register the Supervisor (Manager) Agent as an NSSM service.
# ASCII only (em-dashes/smart quotes corrupt the PowerShell parser on the VPS).
# Run as Administrator from the repo root:  C:\agents
#
# What it does:
#   - registers service "agents-supervisor" running the venv python on
#     services\supervisor\run.py
#   - bakes PATH + SSL_CERT_FILE into the service env (same as other services)
#   - BelowNormal priority so it never competes with MT5
#   - AppStdout/AppStderr -> logs\supervisor.log
#
# The Supervisor controls OTHER services with nssm; it must run with privileges
# that allow 'nssm restart'. Running as LocalSystem (NSSM default) is fine.

$ErrorActionPreference = "Stop"

# --- must run elevated: nssm install/set/start all require Administrator ---
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host ""
    Write-Host "ERROR: this installer must run as Administrator." -ForegroundColor Red
    Write-Host "Close this window, right-click PowerShell -> 'Run as administrator', then:" -ForegroundColor Yellow
    Write-Host "  cd C:\agents" -ForegroundColor Yellow
    Write-Host "  powershell -ExecutionPolicy Bypass -File .\deploy\install_supervisor.ps1" -ForegroundColor Yellow
    exit 1
}

$Root   = (Resolve-Path "$PSScriptRoot\..").Path            # repo root (C:\agents on the VPS)
$Py     = Join-Path $Root ".venv\Scripts\python.exe"
$Script = Join-Path $Root "services\supervisor\run.py"
$Svc    = "agents-supervisor"
$LogDir = Join-Path $Root "logs"
$Log    = Join-Path $LogDir "supervisor.log"

if (-not (Test-Path $Py))     { throw "venv python not found at $Py - create the venv first." }
if (-not (Test-Path $Script)) { throw "supervisor run.py not found at $Script" }
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# certifi cacert path for SSL_CERT_FILE (fresh Windows Python has no root certs)
$Certifi = ""
try { $Certifi = (& $Py -c "import certifi; print(certifi.where())").Trim() } catch { }

# locate nssm
$Nssm = (Get-Command nssm -ErrorAction SilentlyContinue).Source
if (-not $Nssm) { $Nssm = "nssm" }

# remove any prior install so this is idempotent.
# Use sc.exe query for the existence check (clean exit code, no scary stderr);
# nssm status writes "Can't open service!" to stderr which, under
# ErrorActionPreference=Stop, can abort the script - so we avoid it here.
$exists = $false
cmd /c "sc query $Svc >nul 2>&1"
if ($LASTEXITCODE -eq 0) { $exists = $true }
if ($exists) {
    Write-Host "Existing $Svc found - stopping and removing for a clean reinstall."
    cmd /c "`"$Nssm`" stop $Svc >nul 2>&1"
    cmd /c "`"$Nssm`" remove $Svc confirm >nul 2>&1"
    Start-Sleep -Seconds 2
}

Write-Host "Installing $Svc ..."
& $Nssm install $Svc $Py $Script
& $Nssm set $Svc AppDirectory $Root
& $Nssm set $Svc DisplayName "Agents Supervisor (Manager)"
& $Nssm set $Svc Description "Monitors every Zoho agent, auto-recovers, keeps an incident ledger, and escalates to Telegram."
& $Nssm set $Svc Start SERVICE_AUTO_START
& $Nssm set $Svc AppPriority BELOW_NORMAL_PRIORITY_CLASS
& $Nssm set $Svc AppStdout $Log
& $Nssm set $Svc AppStderr $Log
& $Nssm set $Svc AppRotateFiles 1
& $Nssm set $Svc AppRotateBytes 5242880

# environment: PATH + SSL_CERT_FILE (NSSM AppEnvironmentExtra, one NUL-free block)
$machinePath = [Environment]::GetEnvironmentVariable("Path","Machine")
$envLines = @("PATH=$machinePath")
if ($Certifi -ne "") { $envLines += "SSL_CERT_FILE=$Certifi" }
& $Nssm set $Svc AppEnvironmentExtra ($envLines -join "`n")

Write-Host "Starting $Svc ..."
cmd /c "`"$Nssm`" start $Svc >nul 2>&1"
Start-Sleep -Seconds 3
cmd /c "sc query $Svc"
Write-Host ""
Write-Host "If STATE shows RUNNING, the Supervisor is live."
Write-Host "Tail the log with:  Get-Content '$Log' -Tail 40 -Wait"

# --- weekly improvement-suggestions digest (Scheduled Task, fire-and-exit) ---
# Runs digest.py every Monday 09:30 local time; sends the report to Telegram.
$Digest = Join-Path $Root "services\supervisor\digest.py"
$TaskName = "agents-supervisor-digest"
if (Test-Path $Digest) {
    Write-Host ""
    Write-Host "Registering weekly digest task '$TaskName' (Mon 09:30) ..."
    $action  = New-ScheduledTaskAction -Execute $Py -Argument "`"$Digest`"" -WorkingDirectory $Root
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday -At 9:30am
    $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -RunLevel Highest
    try {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
            -Principal $principal -Description "Weekly Zoho-agent improvement suggestions digest" -Force | Out-Null
        Write-Host "Digest task registered. Test it now with:"
        Write-Host "  & '$Py' '$Digest' --print"
    } catch {
        Write-Host "WARN: could not register the digest task: $_" -ForegroundColor Yellow
        Write-Host "You can still run it manually: & '$Py' '$Digest'"
    }
}
