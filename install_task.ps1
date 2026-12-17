# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 files in the system ANSI codepage.
param(
    [switch]$RunWhetherLoggedOn
)

$ErrorActionPreference = "Stop"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$taskName = "MaxDailyCompliment"

# The task wakes the sender every minute; sender.py itself filters recipients
# by their individual schedules (daily time / interval / cron).
$everyMinutes = 1
$desc = "every minute; sender.py filters by each recipient's schedule"

# Repeating trigger with fallback strategies for different PS 5.1 builds
function New-RepetitionTrigger {
    param([DateTime]$StartAt, [int]$IntervalMinutes)
    try {
        return New-ScheduledTaskTrigger -Once -At $StartAt `
            -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
            -RepetitionDuration (New-TimeSpan -Days 3650)
    } catch { }
    $trigger = New-ScheduledTaskTrigger -Once -At $StartAt
    if ($null -ne $trigger.Repetition) {
        try {
            $trigger.Repetition.Interval = "PT$($IntervalMinutes)M"
            $trigger.Repetition.Duration = "P3650D"
            return $trigger
        } catch { }
    }
    throw "modern trigger creation failed"
}

# Prefer the official py launcher (pyw.exe = windowless) to avoid wrong "python" on PATH (e.g. Inkscape)
$execute = $null
$argument = $null

$pyw = Get-Command pyw.exe -ErrorAction SilentlyContinue
if ($pyw) {
    $execute = $pyw.Source
    $argument = "-3 `"$dir\sender.py`" send"
}

if (-not $execute) {
    $pythonw = $null
    $venvPyw = Join-Path $dir ".venv\Scripts\pythonw.exe"
    if (Test-Path $venvPyw) { $pythonw = $venvPyw }
    if (-not $pythonw) {
        $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
        if ($cmd) { $pythonw = $cmd.Source }
    }
    if (-not $pythonw) {
        $cmd = Get-Command python.exe -ErrorAction Stop
        $candidate = Join-Path (Split-Path -Parent $cmd.Source) "pythonw.exe"
        if (Test-Path $candidate) { $pythonw = $candidate } else { $pythonw = $cmd.Source }
    }
    $execute = $pythonw
    $argument = "`"$dir\sender.py`" send"
}

# Register the task
$useSchtasks = $false
$trigger = $null
try {
    $trigger = New-RepetitionTrigger -StartAt (Get-Date).AddMinutes(1) -IntervalMinutes $everyMinutes
} catch {
    $useSchtasks = $true
}

if ($useSchtasks) {
    # Last-resort fallback: legacy schtasks.exe (works everywhere, fewer options)
    $startStamp = (Get-Date).ToString("HH:mm")
    schtasks /Create /F /TN $taskName /TR "`"$execute`" $argument" /SC MINUTE /MO $everyMinutes /ST $startStamp | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "schtasks failed with code $LASTEXITCODE" }
    Write-Host "WARN: registered via legacy schtasks (StartWhenAvailable not available)"
} else {
    $action = New-ScheduledTaskAction -Execute $execute -Argument $argument -WorkingDirectory $dir
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
    if ($RunWhetherLoggedOn) {
        Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -User $env:USERNAME -LogonType S4U -Force | Out-Null
    } else {
        Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    }
}

Write-Host "OK: scheduled task '$taskName' created."
Write-Host "  Schedule : $desc"
Write-Host "  Command  : $execute $argument"
Write-Host "  Log file : $dir\sender.log"
