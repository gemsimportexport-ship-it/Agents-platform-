<#
  ocr_windows.ps1 - on-device OCR via Windows.Media.Ocr (WinRT). VPS production path.
  Free, built into Windows, no cloud. Prints one recognized line per output line.
    powershell -File ocr_windows.ps1 -Image C:\path\to\receipt.jpg
#>
param([Parameter(Mandatory=$true)][string]$Image)

$ErrorActionPreference = "Stop"

# Emit UTF-8 so the Python caller (which decodes stdout as utf-8) reads the same
# bytes. Default PowerShell 5.1 console output uses the OEM/ANSI codepage, which
# mangles the rupee sign and non-ASCII names and desyncs the utf-8 decode.
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch {}

# Load WinRT types
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.StorageFile, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null

# Await helper for WinRT IAsyncOperation
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() |
  Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
                 $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $t) { $m = $asTask.MakeGenericMethod($t); $task = $m.Invoke($null, @($op)); $task.Wait(); $task.Result }

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Image)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) { Write-Error "No OCR engine available (install a language pack)"; exit 1 }
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

# Windows.Media.Ocr groups words into $result.Lines, but a value that sits far to
# the RIGHT on the same visual row (e.g. a PhonePe amount "Rs10" opposite the payee
# name) is sometimes dropped from that line's .Text or split off oddly. To avoid
# losing it, rebuild rows from individual WORDS grouped by their vertical position,
# then also emit the engine's own lines. Downstream extraction dedupes by content,
# so emitting both is safe and strictly recovers more tokens.
$words = @()
foreach ($line in $result.Lines) {
  foreach ($w in $line.Words) {
    $r = $w.BoundingRect
    $words += [pscustomobject]@{ Text = $w.Text; Y = [double]$r.Y; X = [double]$r.X }
  }
}
if ($words.Count -gt 0) {
  # cluster by Y (rows) with a tolerance, then order each row left->right by X
  $sorted = $words | Sort-Object Y, X
  $rows = @()
  $cur = @($sorted[0]); $curY = $sorted[0].Y
  foreach ($w in $sorted[1..($sorted.Count-1)]) {
    if ([math]::Abs($w.Y - $curY) -le 12) { $cur += $w }
    else { $rows += ,($cur | Sort-Object X); $cur = @($w); $curY = $w.Y }
  }
  $rows += ,($cur | Sort-Object X)
  foreach ($row in $rows) { ($row | ForEach-Object { $_.Text }) -join " " }
}

# also emit the engine's native lines (belt and suspenders)
foreach ($line in $result.Lines) { $line.Text }
