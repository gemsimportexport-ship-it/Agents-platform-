<#
  install_services.ps1 - register the PROVEN platform services with NSSM (24/7).

  Registers what actually exists and is tested:
    agents-wa-capture  : Node Baileys WhatsApp listener (triggers the pipeline itself)
    agents-dashboard   : local review dashboard on 127.0.0.1

  Each service: auto-start on boot, auto-restart on crash, log rotation, and the
  environment it needs baked in (SSL_CERT_FILE so Zoho HTTPS verifies; PATH).
  The pipeline is triggered BY wa-capture, so a separate pipeline service isn't needed.

  Run on the VPS as Administrator, AFTER install.ps1 + .env is filled + the QR login done.
    .\deploy\install_services.ps1
    .\deploy\install_services.ps1 -Remove
#>
param([switch]$Remove)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$venvPy   = Join-Path $root ".venv\Scripts\python.exe"
$node     = (Get-Command node -ErrorAction SilentlyContinue).Source
$logs     = Join-Path $root "logs"
$certFile = Join-Path $root ".venv\Lib\site-packages\certifi\cacert.pem"
New-Item -ItemType Directory -Force -Path $logs | Out-Null

$names = @("agents-wa-capture", "agents-dashboard")

if ($Remove) {
  foreach ($n in $names) { nssm stop $n 2>$null; nssm remove $n confirm 2>$null }
  Write-Host "Removed platform services." -ForegroundColor Yellow
  return
}
if (-not $node) { throw "node not found on PATH - run install.ps1 first" }

function Reg($name, $exe, $argline, $appdir) {
  nssm install $name $exe $argline 2>$null
  nssm set $name AppDirectory $appdir
  nssm set $name AppStdout (Join-Path $logs "$name.out.log")
  nssm set $name AppStderr (Join-Path $logs "$name.err.log")
  nssm set $name AppRotateFiles 1
  nssm set $name AppRotateBytes 10485760
  nssm set $name Start SERVICE_AUTO_START
  nssm set $name AppExit Default Restart
  nssm set $name AppRestartDelay 5000
  # bake in the environment each service needs (SSL cert for Zoho HTTPS)
  nssm set $name AppEnvironmentExtra "SSL_CERT_FILE=$certFile" "PYTHONUNBUFFERED=1"
  Write-Host "registered $name" -ForegroundColor Green
}

# WhatsApp capture (Node). It spawns the Python pipeline itself (PYTHON auto-resolves
# to the venv). Runs at BelowNormal via the service's priority.
Reg "agents-wa-capture" $node (Join-Path $root "services\wa-capture\index.js") (Join-Path $root "services\wa-capture")
nssm set agents-wa-capture AppPriority BELOW_NORMAL_PRIORITY_CLASS
nssm set agents-wa-capture AppEnvironmentExtra "SSL_CERT_FILE=$certFile" "AGENT_DIR=$($root)\agents\bank-receipts"

# Review dashboard (Python, 127.0.0.1)
Reg "agents-dashboard" $venvPy ("`"" + (Join-Path $root "agents\bank-receipts\web\dashboard.py") + "`"") $root
nssm set agents-dashboard AppPriority BELOW_NORMAL_PRIORITY_CLASS

Write-Host ""
Write-Host "Start them:" -ForegroundColor Cyan
Write-Host "  nssm start agents-wa-capture"
Write-Host "  nssm start agents-dashboard"
Write-Host "Check:  Get-Service agents-* | Format-Table -AutoSize"
Write-Host ""
Write-Host "NOTE: wa-capture already holds the WhatsApp login (auth/), so stop any" -ForegroundColor Yellow
Write-Host "foreground 'node index.js' first to avoid two clients on one session." -ForegroundColor Yellow
