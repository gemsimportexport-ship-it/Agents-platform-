# install_supervisor.ps1 - register the Supervisor (Manager) Agent as an NSSM service.
# ASCII only (em-dashes/smart quotes corrupt the PowerShell parser on the VPS).
# Run as Administrator from the repo root:  C:\agents\agents-platform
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

$Root   = (Resolve-Path "$PSScriptRoot\..").Path            # C:\agents\agents-platform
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

# remove any prior install so this is idempotent
& $Nssm status $Svc 2>$null | Out-Null
if ($LASTEXITCODE -eq 0) {
    Write-Host "Existing $Svc found - stopping and removing for a clean reinstall."
    & $Nssm stop $Svc 2>$null | Out-Null
    & $Nssm remove $Svc confirm 2>$null | Out-Null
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
& $Nssm start $Svc
Start-Sleep -Seconds 3
& $Nssm status $Svc
Write-Host ""
Write-Host "Done. Tail the log with:  Get-Content '$Log' -Tail 40 -Wait"
