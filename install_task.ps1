# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 files in the system ANSI codepage.
param(
    [string]$Mode = "",
    [string]$Time = "",
    [int]$EveryMinutes = 0,
    [string]$Cron = "",
    [switch]$RunWhetherLoggedOn
)

$ErrorActionPreference = "Stop"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$taskName = "MaxDailyCompliment"

# Defaults are read from config.json (schedule section); explicit params override them
$cfgMode = "daily"
$cfgTime = "09:00"
$cfgEvery = 60
$cfgCron = ""

$cfgPath = Join-Path $dir "config.json"
if (Test-Path $cfgPath) {
    try {
        $cfg = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($cfg.schedule) {
            if ($cfg.schedule.type) { $cfgMode = [string]$cfg.schedule.type }
            if ($cfg.schedule.time) { $cfgTime = [string]$cfg.schedule.time }
            if ($cfg.schedule.every_minutes) { $cfgEvery = [int]$cfg.schedule.every_minutes }
            if ($cfg.schedule.cron) { $cfgCron = [string]$cfg.schedule.cron }
        }
    } catch {
        Write-Host "WARN: cannot parse config.json ($($_.Exception.Message)) - using defaults"
    }
}
if ($PSBoundParameters.ContainsKey('Mode')) { $cfgMode = $Mode }
if ($PSBoundParameters.ContainsKey('Time') -and $Time) { $cfgTime = $Time }
if ($PSBoundParameters.ContainsKey('EveryMinutes') -and $EveryMinutes -gt 0) { $cfgEvery = $EveryMinutes }
if ($PSBoundParameters.ContainsKey('Cron') -and $Cron) { $cfgCron = $Cron }

# Repeating trigger with two strategies:
# 1) cmdlet parameters (works on most Windows 10/11 builds)
# 2) embedded Repetition pattern with ISO8601 strings (some PS 5.1 builds)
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

# Build the trigger according to the schedule type
$useSchtasks = $false
$trigger = $null

switch ($cfgMode.ToLower()) {
    "interval" {
        if ($cfgEvery -lt 1) { throw "every_minutes must be >= 1" }
        try {
            $trigger = New-RepetitionTrigger -StartAt (Get-Date).AddMinutes(2) -IntervalMinutes $cfgEvery
        } catch {
            $useSchtasks = $true
        }
        $desc = "every $cfgEvery minutes"
    }
    "cron" {
        if (-not $cfgCron) { throw "cron expression is empty (set schedule.cron in config.json)" }
        try {
            $trigger = New-RepetitionTrigger -StartAt (Get-Date).AddMinutes(1) -IntervalMinutes 1
        } catch {
            $useSchtasks = $true
        }
        $desc = "every minute; sender decides by cron '$cfgCron'"
    }
    default {
        if ($cfgTime -notmatch '^\d{1,2}:\d{2}$') { throw "Invalid time format: '$cfgTime' (expected HH:MM)" }
        $trigger = New-ScheduledTaskTrigger -Daily -At $cfgTime
        $desc = "daily at $cfgTime"
    }
}

# Register the task
if ($useSchtasks) {
    # Last-resort fallback: legacy schtasks.exe (works everywhere, fewer options)
    $startStamp = (Get-Date).ToString("HH:mm")
    $minutes = 1
    if ($cfgMode.ToLower() -eq "interval") { $minutes = $cfgEvery }
    schtasks /Create /F /TN $taskName /TR "`"$execute`" $argument" /SC MINUTE /MO $minutes /ST $startStamp | Out-Null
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
