# Guarded launcher for the cf-translate admin console.
#
# Why this exists:
#   Closing a console window on Windows only ends cmd.exe itself. It does NOT
#   kill the children that cmd started, so `cf-ui.exe` -> `python.exe` kept
#   running and kept holding port 8765 after the window was gone.
#
# Fix: put the server into a Job Object created with JOB_OBJECT_LIMIT_KILL_ON_-
# JOB_CLOSE (0x2000). When this supervisor process dies -- window closed,
# Ctrl+C, Task Manager kill, whatever -- the last handle to the job closes and
# Windows terminates every process inside it. No orphan can survive.
#
# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 as ANSI unless the
# file carries a BOM. This file is saved as UTF-8 WITH BOM so both PowerShell 7
# and Windows PowerShell 5.1 read the Chinese messages correctly.
# Do not strip the BOM -- the 5.1 fallback path depends on it.

param(
    [Parameter(Mandatory = $true)][string]$Python,
    [string]$WorkDir = "",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8765,
    [string]$Module = "cf_translate.ui_server"
)

$ErrorActionPreference = "Stop"

if ($WorkDir -and (Test-Path -LiteralPath $WorkDir)) {
    Set-Location -LiteralPath $WorkDir
}

# ---------------------------------------------------------------- port check
# Fail loudly and precisely instead of letting uvicorn print a stack trace.
$ownerPid = 0
try {
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($conn) { $ownerPid = [int]$conn.OwningProcess }
} catch {
    # Get-NetTCPConnection missing (old PowerShell): fall back to netstat.
    $line = netstat -ano -p tcp | Select-String -Pattern (":{0}\s" -f $Port) |
        Select-Object -First 1
    if ($line -and $line.ToString() -match '\s(\d+)\s*$') { $ownerPid = [int]$Matches[1] }
}

if ($ownerPid -ne 0) {
    $name = ""
    try { $name = (Get-Process -Id $ownerPid -ErrorAction Stop).ProcessName } catch {}
    Write-Host ""
    Write-Host "[错误] 端口 $Port 已被 PID $ownerPid（$name）占用。" -ForegroundColor Red
    Write-Host "[提示]  多半是之前的窗口关掉了，但它启动的服务进程还活着。"
    Write-Host "[提示]  用下面这条命令清掉（/T 会连同子进程一起结束）："
    Write-Host "        taskkill /PID $ownerPid /T /F"
    Write-Host ""
    exit 2
}

# --------------------------------------------------------------- job object
$nativeSource = @'
using System;
using System.Runtime.InteropServices;

public static class CfJob
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    public static extern IntPtr CreateJobObjectW(IntPtr security, string name);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool SetInformationJobObject(
        IntPtr job, int infoClass, IntPtr info, uint length);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool TerminateJobObject(IntPtr job, uint exitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    public static extern bool CloseHandle(IntPtr handle);

    [StructLayout(LayoutKind.Sequential)]
    public struct BasicLimit
    {
        public long PerProcessUserTimeLimit;
        public long PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize;
        public UIntPtr MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass;
        public uint SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct IoCounters
    {
        public ulong ReadOperationCount;
        public ulong WriteOperationCount;
        public ulong OtherOperationCount;
        public ulong ReadTransferCount;
        public ulong WriteTransferCount;
        public ulong OtherTransferCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct ExtendedLimit
    {
        public BasicLimit BasicLimitInformation;
        public IoCounters IoInfo;
        public UIntPtr ProcessMemoryLimit;
        public UIntPtr JobMemoryLimit;
        public UIntPtr PeakProcessMemoryUsed;
        public UIntPtr PeakJobMemoryUsed;
    }

    private const int ExtendedLimitClass = 9;
    private const uint KillOnJobClose = 0x2000;

    public static IntPtr CreateKillOnClose()
    {
        IntPtr job = CreateJobObjectW(IntPtr.Zero, null);
        if (job == IntPtr.Zero)
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());

        var info = new ExtendedLimit();
        info.BasicLimitInformation.LimitFlags = KillOnJobClose;

        int size = Marshal.SizeOf(typeof(ExtendedLimit));
        IntPtr buffer = Marshal.AllocHGlobal(size);
        try
        {
            Marshal.StructureToPtr(info, buffer, false);
            if (!SetInformationJobObject(job, ExtendedLimitClass, buffer, (uint)size))
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
        }
        finally
        {
            Marshal.FreeHGlobal(buffer);
        }
        return job;
    }

    public static void Assign(IntPtr job, IntPtr processHandle)
    {
        if (!AssignProcessToJobObject(job, processHandle))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
    }
}
'@

Add-Type -TypeDefinition $nativeSource -Language CSharp

$job = [CfJob]::CreateKillOnClose()
$proc = $null
$exitCode = 0

# ------------------------------------------------------------ parent watchdog
# The job object only fires when *this* process dies. But the scenario that
# actually bit us is: cmd.exe is closed, this supervisor lives on for another
# reason, and the server keeps holding the port. So also watch the process
# that started us and self-destruct once it is gone.
$parentId = 0
try {
    $parentId = (Get-CimInstance Win32_Process -Filter "ProcessId = $PID").ParentProcessId
} catch {
    $parentId = 0
}

try {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $Python
    $psi.Arguments = "-m $Module --host $BindHost --port $Port"
    $psi.WorkingDirectory = (Get-Location).Path
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $false

    $proc = [System.Diagnostics.Process]::Start($psi)
    [CfJob]::Assign($job, $proc.Handle)

    Write-Host ""
    Write-Host "[信息] 服务进程 PID $($proc.Id) 已放入「关闭即清理」的作业对象。" -ForegroundColor Green
    Write-Host "[信息] 关闭本窗口或按 Ctrl+C，整棵进程树会一起结束。" -ForegroundColor Green
    Write-Host ""

    if ($parentId -gt 0) {
        while (-not $proc.HasExited) {
            if (-not (Get-Process -Id $parentId -ErrorAction SilentlyContinue)) {
                Write-Host "[信息] 启动窗口 PID $parentId 已退出，正在清理服务进程。" -ForegroundColor Yellow
                break
            }
            Start-Sleep -Milliseconds 700
        }
    }

    if (-not $proc.HasExited) {
        # Parent vanished (or the loop broke): stop the whole group.
        [void][CfJob]::TerminateJobObject($job, [uint32]0)
        $proc.WaitForExit(5000) | Out-Null
    }
    if ($proc.HasExited) { $exitCode = $proc.ExitCode }
}
finally {
    # Normal exit, Ctrl+C, or an exception: tear the group down explicitly so
    # nothing can slip through even if the handle-close path is delayed.
    if ($job -ne [IntPtr]::Zero) {
        [void][CfJob]::TerminateJobObject($job, [uint32]0)
        [void][CfJob]::CloseHandle($job)
    }
    if ($proc -and -not $proc.HasExited) {
        try { $proc.Kill() } catch {}
    }
}

exit $exitCode