$ErrorActionPreference = "Stop"

# Strategy 1: cmdlet parameters (may fail on older builds)
$s1 = "FAIL"
try {
    $t1 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
    $s1 = "OK"
} catch {
    $s1 = "FAIL: $($_.Exception.Message)"
}
Write-Host "Strategy 1 (cmdlet params): $s1"

# Strategy 2: embedded Repetition pattern (ISO8601 strings)
$s2 = "FAIL"
try {
    $t2 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5)
    $t2.Repetition.Interval = "PT5M"
    $t2.Repetition.Duration = "P3650D"
    $s2 = "OK"
} catch {
    $s2 = "FAIL: $($_.Exception.Message)"
}
Write-Host "Strategy 2 (embedded Repetition): $s2"

# Register temp task with the working trigger, verify, then delete
$trigger = if ($s1.StartsWith("OK")) { $t1 } else { $t2 }
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c exit"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "MaxComplimentTriggerTest" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null

$task = Get-ScheduledTask -TaskName "MaxComplimentTriggerTest"
$rep = $task.Triggers[0].Repetition
Write-Host ("Registered trigger: Interval={0} Duration={1}" -f $rep.Interval, $rep.Duration)
Write-Host ("Task state: {0}" -f $task.State)

Unregister-ScheduledTask -TaskName "MaxComplimentTriggerTest" -Confirm:$false
Write-Host "Temp task removed."
