# Registers a daily Windows Scheduled Task for the daily-sales agent at 11:59 AM IST.
# Works even if the VPS clock is not in IST: the IST time is converted to local time.
# Run once in an elevated PowerShell:  .\install_daily_sales_task.ps1
param(
    [string]$Root = "C:\agents",
    [string]$Python = "python",
    [string]$TaskName = "agents-daily-sales",
    [string]$IstTime = "11:59"
)

$ist = [TimeZoneInfo]::FindSystemTimeZoneById("India Standard Time")
$parts = $IstTime.Split(":")
$todayIst = [TimeZoneInfo]::ConvertTime([DateTime]::UtcNow, $ist).Date
$istRun = $todayIst.AddHours([int]$parts[0]).AddMinutes([int]$parts[1])
$utcRun = [TimeZoneInfo]::ConvertTimeToUtc($istRun, $ist)
$localRun = [TimeZoneInfo]::ConvertTimeFromUtc($utcRun, [TimeZoneInfo]::Local)
Write-Host ("IST {0} = local {1}" -f $IstTime, $localRun.ToString("HH:mm"))

$script = Join-Path $Root "agents\daily-sales\run.py"
$action = New-ScheduledTaskAction -Execute $Python -Argument ("`"{0}`" --live" -f $script) -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Daily -At $localRun
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings `
    -Description "Daily sales person-wise report to WhatsApp" -Force | Out-Null
Write-Host "Task '$TaskName' registered. Test now with: Start-ScheduledTask -TaskName $TaskName"
