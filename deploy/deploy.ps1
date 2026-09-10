<#
  deploy.ps1 — run FROM THE MAC to update the VPS. (PowerShell 7 on macOS, or wrap in make.)

  Steps on the VPS over SSH:
    1. git pull (fast-forward to the pushed commit)
    2. install.ps1 -Update  (refresh deps only if lockfiles changed)
    3. restart the NSSM services (or only changed ones)

  Usage (from the Mac):
    pwsh ./deploy/deploy.ps1 -VpsHost administrator@YOUR.VPS.IP
    pwsh ./deploy/deploy.ps1 -VpsHost ... -Only "bank-receipts,wa-capture"

  Requires: OpenSSH client on the Mac (built in), OpenSSH server on the VPS,
  key-based auth set up (ssh-copy-id equivalent). REMOTE path default: C:\agents.
#>
param(
  [Parameter(Mandatory=$true)][string]$VpsHost,
  [string]$RemotePath = "C:\agents",
  [string]$Branch = "main",
  [string]$Only = ""     # comma list of services to restart; empty = restart all
)

$ErrorActionPreference = "Stop"

function Remote($cmd) {
  Write-Host ">> $cmd" -ForegroundColor DarkGray
  ssh $VpsHost "powershell -NoProfile -Command `"$cmd`""
  if ($LASTEXITCODE -ne 0) { throw "remote command failed: $cmd" }
}

Write-Host "== Deploy to $VpsHost ($RemotePath) ==" -ForegroundColor Cyan

Remote "cd $RemotePath; git fetch --all; git reset --hard origin/$Branch"
Remote "cd $RemotePath; .\deploy\install.ps1 -Update"

$services = if ($Only) { $Only.Split(",") } else {
  @("agents-bank-receipts","agents-wa-capture","agents-pipeline-api","agents-dashboard","agents-watchdog")
}
foreach ($s in $services) {
  $s = $s.Trim(); if (-not $s) { continue }
  Remote "nssm restart $s 2>`$null; if (`$LASTEXITCODE -ne 0) { Write-Host 'service $s not installed yet (skip)' }"
}

Write-Host "== Deploy complete. Tail logs with: ssh $VpsHost 'Get-Content $RemotePath\logs\platform.log -Tail 40' ==" -ForegroundColor Green
