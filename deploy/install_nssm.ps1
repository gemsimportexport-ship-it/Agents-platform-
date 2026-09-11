<#
  install_nssm.ps1 - install NSSM (the service manager) by direct download.
  winget isn't available on this VPS, so we fetch the official zip and drop nssm.exe
  onto PATH. Run as Administrator.
    .\deploy\install_nssm.ps1
#>
$ErrorActionPreference = "Stop"

if (Get-Command nssm -ErrorAction SilentlyContinue) {
  Write-Host "nssm already installed: $((Get-Command nssm).Source)" -ForegroundColor Green
  return
}

$zip = "$env:TEMP\nssm.zip"
$dst = "$env:TEMP\nssm_extract"
Write-Host "Downloading NSSM..."
Invoke-WebRequest -Uri "https://nssm.cc/release/nssm-2.24.zip" -OutFile $zip
if (Test-Path $dst) { Remove-Item $dst -Recurse -Force }
Expand-Archive -Path $zip -DestinationPath $dst -Force

# 64-bit exe lives at nssm-2.24\win64\nssm.exe
$exe = Get-ChildItem $dst -Recurse -Filter nssm.exe |
       Where-Object { $_.FullName -match "win64" } | Select-Object -First 1
if (-not $exe) { throw "nssm.exe not found in the downloaded zip" }

$target = "C:\Windows\System32\nssm.exe"
Copy-Item $exe.FullName $target -Force
Write-Host "Installed nssm.exe to $target" -ForegroundColor Green

# refresh PATH for this session and verify
$env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")
nssm version
