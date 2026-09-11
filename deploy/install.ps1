<#
  install.ps1 - one-time (and re-runnable) VPS setup for the agents platform.

  Installs prerequisites via winget, creates the Python venv, installs Python + Node
  deps. Safe to re-run (idempotent). Run on the VPS as Administrator.

    .\deploy\install.ps1              # full setup
    .\deploy\install.ps1 -Update      # deps-only refresh (used by deploy.ps1)

  NOTE: does NOT touch MT5. Installs only into the platform folder + user tools.
#>
param([switch]$Update)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

function Have($cmd) { return [bool](Get-Command $cmd -ErrorAction SilentlyContinue) }

if (-not $Update) {
  Write-Host "== Installing prerequisites (winget) ==" -ForegroundColor Cyan
  if (-not (Have python))  { winget install -e --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements }
  if (-not (Have node))    { winget install -e --id OpenJS.NodeJS.LTS   --silent --accept-package-agreements --accept-source-agreements }
  if (-not (Have nssm))    { winget install -e --id NSSM.NSSM           --silent --accept-package-agreements --accept-source-agreements }
  if (-not (Have git))     { winget install -e --id Git.Git             --silent --accept-package-agreements --accept-source-agreements }
  Write-Host "Prereqs done. (Open a new shell if PATH just changed.)" -ForegroundColor Green
}

Write-Host "== Python venv + deps ==" -ForegroundColor Cyan
$venv = Join-Path $root ".venv"
if (-not (Test-Path $venv)) { python -m venv $venv }
& (Join-Path $venv "Scripts\python.exe") -m pip install --upgrade pip
$req = Join-Path $root "requirements.txt"
if (Test-Path $req) { & (Join-Path $venv "Scripts\pip.exe") install -r $req }

Write-Host "== Node deps (services) ==" -ForegroundColor Cyan
foreach ($svc in @("services\wa-capture")) {
  $p = Join-Path $root $svc
  if (Test-Path (Join-Path $p "package.json")) {
    Push-Location $p; npm ci --omit=dev 2>$null; if ($LASTEXITCODE -ne 0) { npm install --omit=dev }; Pop-Location
  }
}

# ensure .env exists (from example) but never overwrite a real one
$envFile = Join-Path $root ".env"
if (-not (Test-Path $envFile)) {
  Copy-Item (Join-Path $root ".env.example") $envFile
  Write-Host "Created .env from example - EDIT IT with real secrets before starting services." -ForegroundColor Yellow
}

Write-Host "Install/update complete." -ForegroundColor Green
