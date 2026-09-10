<#
  backup.ps1 — nightly backup of agent databases + rotation. Run via Task Scheduler.

  For each agents/<agent>/data/*.db: a consistent SQLite .backup (safe while the DB
  is in use), zipped into backups/ with a timestamp. Keeps the last N days locally
  and optionally copies offsite (scp to your Mac or a cloud path). Also rotates logs.

    .\backups\backup.ps1                 # backup + rotate, keep 14 days
    .\backups\backup.ps1 -KeepDays 30 -Offsite "administrator@mac:/Users/you/backups"
#>
param(
  [int]$KeepDays = 14,
  [string]$Offsite = ""      # optional scp target; empty = local only
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$backupDir = Join-Path $root "backups"
$logs = Join-Path $root "logs"
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$staging = Join-Path $env:TEMP "agents_backup_$stamp"
New-Item -ItemType Directory -Force -Path $staging | Out-Null

# find sqlite3.exe (bundled with Python, or on PATH)
$sqlite = (Get-Command sqlite3 -ErrorAction SilentlyContinue).Source
if (-not $sqlite) { $sqlite = Join-Path $root ".venv\Scripts\sqlite3.exe" }

Write-Host "== Backing up agent databases =="
Get-ChildItem (Join-Path $root "agents") -Directory | ForEach-Object {
  $dataDir = Join-Path $_.FullName "data"
  if (-not (Test-Path $dataDir)) { return }
  Get-ChildItem $dataDir -Filter *.db -ErrorAction SilentlyContinue | ForEach-Object {
    $dest = Join-Path $staging ("{0}__{1}" -f $_.Directory.Parent.Name, $_.Name)
    if ($sqlite -and (Test-Path $sqlite)) {
      # consistent hot backup
      & $sqlite $_.FullName ".backup '$dest'"
    } else {
      Copy-Item $_.FullName $dest   # fallback (WAL mode makes a plain copy acceptable)
    }
    Write-Host "  backed up $($_.FullName)"
  }
}

# include .env (secrets) and WhatsApp auth so a restore is complete
foreach ($extra in @(".env", "services\wa-capture\auth")) {
  $p = Join-Path $root $extra
  if (Test-Path $p) { Copy-Item $p (Join-Path $staging (Split-Path $extra -Leaf)) -Recurse -Force }
}

# zip
$zip = Join-Path $backupDir "backup_$stamp.zip"
Compress-Archive -Path (Join-Path $staging "*") -DestinationPath $zip -Force
Remove-Item $staging -Recurse -Force
Write-Host "  wrote $zip"

# offsite copy (optional)
if ($Offsite) {
  Write-Host "== Copying offsite =="
  scp $zip $Offsite
}

# rotation: delete backups older than KeepDays
Get-ChildItem $backupDir -Filter "backup_*.zip" | Where-Object {
  $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepDays)
} | ForEach-Object { Remove-Item $_.FullName; Write-Host "  rotated out $($_.Name)" }

# log rotation: trim service logs older than KeepDays
Get-ChildItem $logs -Filter "*.log" -ErrorAction SilentlyContinue | Where-Object {
  $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepDays)
} | ForEach-Object { Remove-Item $_.FullName }

Write-Host "Backup complete: $zip (keeping $KeepDays days)."
