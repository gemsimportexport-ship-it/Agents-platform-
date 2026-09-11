<#
  job_object.ps1 - the MT5-protection keystone.

  Creates a Windows Job Object with a HARD total-memory cap and launches a process
  inside it. Windows KILLS the job (all its processes) if combined memory exceeds the
  cap - so the automation can NEVER grow into MT5's RAM.

  All agents/services are launched THROUGH this wrapper. MT5 runs OUTSIDE the job,
  untouched, at normal priority.

  Usage:
    .\job_object.ps1 -CapMB 1800 -Exe "python" -Args @("-m","platform.run_agent","--all-services")

  NSSM points each service's launch at this wrapper so the cap always applies.
  Requires: Windows (uses P/Invoke to kernel32 Job Object APIs). Read the cap from
  config.json's job_object.total_cap_mb; override with -CapMB.
#>
param(
  [int]$CapMB = 0,                       # 0 => read from config.json
  [Parameter(Mandatory=$true)][string]$Exe,
  [string[]]$Args = @(),
  [string]$Priority = "BelowNormal"      # agents run below MT5
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot   # platform root (deploy/ is under root)

if ($CapMB -le 0) {
  $cfg = Get-Content (Join-Path $root "config.json") -Raw | ConvertFrom-Json
  $CapMB = [int]$cfg.job_object.total_cap_mb
}
$capBytes = [uint64]$CapMB * 1MB
Write-Host "Job Object memory cap: $CapMB MB (all agents combined). MT5 is outside this job."

# --- P/Invoke: create job, set memory limit, assign process, wait ---
$sig = @'
using System;
using System.Runtime.InteropServices;
public static class Job {
  [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] public static extern IntPtr CreateJobObject(IntPtr a, string name);
  [DllImport("kernel32.dll")] public static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);
  [DllImport("kernel32.dll")] public static extern bool SetInformationJobObject(IntPtr job, int infoClass, ref JOBOBJECT_EXTENDED_LIMIT_INFORMATION info, int len);
  [StructLayout(LayoutKind.Sequential)] public struct IO_COUNTERS { public ulong r,w,o,rb,wb,ob; }
  [StructLayout(LayoutKind.Sequential)] public struct JOBOBJECT_BASIC_LIMIT_INFORMATION {
    public long PerProcessUserTimeLimit, PerJobUserTimeLimit; public uint LimitFlags;
    public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize; public uint ActiveProcessLimit;
    public UIntPtr Affinity; public uint PriorityClass, SchedulingClass;
  }
  [StructLayout(LayoutKind.Sequential)] public struct JOBOBJECT_EXTENDED_LIMIT_INFORMATION {
    public JOBOBJECT_BASIC_LIMIT_INFORMATION BasicLimitInformation; public IO_COUNTERS IoInfo;
    public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
  }
}
'@
Add-Type -TypeDefinition $sig

$JOB_MEM = 0x00000200          # JOB_OBJECT_LIMIT_JOB_MEMORY
$KILL_ON_CLOSE = 0x00002000    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
$ExtendedInfoClass = 9

$hJob = [Job]::CreateJobObject([IntPtr]::Zero, "AgentsPlatformJob")
if ($hJob -eq [IntPtr]::Zero) { throw "CreateJobObject failed" }

$info = New-Object Job+JOBOBJECT_EXTENDED_LIMIT_INFORMATION
$info.BasicLimitInformation.LimitFlags = $JOB_MEM -bor $KILL_ON_CLOSE
$info.JobMemoryLimit = [UIntPtr]::new($capBytes)
$len = [System.Runtime.InteropServices.Marshal]::SizeOf($info)
[void][Job]::SetInformationJobObject($hJob, $ExtendedInfoClass, [ref]$info, $len)

# launch the target process (suspended-start not needed; assign immediately after start)
$psi = Start-Process -FilePath $Exe -ArgumentList $Args -PassThru -WindowStyle Hidden -WorkingDirectory $root
try { $psi.PriorityClass = [System.Diagnostics.ProcessPriorityClass]::$Priority } catch {}
[void][Job]::AssignProcessToJobObject($hJob, $psi.Handle)
Write-Host "Launched PID $($psi.Id) in capped job at $Priority priority."

# keep this wrapper alive so KILL_ON_JOB_CLOSE holds the cap for the child's lifetime
$psi.WaitForExit()
Write-Host "Agent process exited with code $($psi.ExitCode)."
exit $psi.ExitCode
