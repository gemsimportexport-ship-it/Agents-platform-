# reapply-extra-ops.ps1 - run this after any git update that replaces wa-commands.js.
# It adds a 3-line hook so wa-commands.js calls the ops in wa-extra-ops.js. Safe to run twice.
$dir = 'C:\agents\services\wa-capture'
$wc = "$dir\wa-commands.js"
if (-not (Test-Path "$dir\wa-extra-ops.js")) { 'ABORT: wa-extra-ops.js is missing'; return }
$s = Get-Content $wc -Raw
if ($s.Contains('wa-extra-ops')) { 'HOOK ALREADY PRESENT - nothing changed'; return }
$aImp = "import { fileURLToPath } from 'url';"
$aUnk = "else result = { ok: false, op: cmd.op, detail: 'unknown op' };"
$okImp = $s.Contains($aImp)
$okUnk = $s.Contains($aUnk)
$okSend = ($s -match 'const isSend = [^;]+;')
if (-not ($okImp -and $okUnk -and $okSend)) { "ABORT: wa-commands.js layout changed (import=$okImp unknown-op=$okUnk isSend=$okSend). Send this line to the assistant."; return }
Copy-Item $wc "$wc.bak-hook" -Force
$s = $s.Replace($aImp, $aImp + "`nimport { extraOps } from './wa-extra-ops.js';")
$s = $s.Replace($aUnk, "else if (extraOps[cmd.op]) result = await extraOps[cmd.op](sock, cmd);`n          " + $aUnk)
$s = [regex]::Replace($s, '(const isSend = [^;]+)(;)', '${1} || Boolean(extraOps[cmd.op])${2}', 1)
[System.IO.File]::WriteAllText($wc, $s, (New-Object System.Text.UTF8Encoding($false)))
node --check $wc
if ($?) {
  Restart-Service agents-wa-capture
  Start-Sleep 28
  'HOOK ADDED + wa-capture restarted'
} else {
  'SYNTAX ERROR - restoring'
  Copy-Item "$wc.bak-hook" $wc -Force
}