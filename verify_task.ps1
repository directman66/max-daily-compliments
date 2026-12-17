$ErrorActionPreference = "Stop"
$task = Get-ScheduledTask -TaskName "MaxDailyCompliment"
Write-Host ("Task state : {0}" -f $task.State)
Write-Host ("Execute    : {0}" -f $task.Actions[0].Execute)
Write-Host ("Arguments  : {0}" -f $task.Actions[0].Arguments)
$tr = $task.Triggers[0]
Write-Host ("Trigger    : {0}" -f $tr.CimClass.CimClassName)
if ($tr.Repetition) {
    Write-Host ("Repetition : Interval={0} Duration={1}" -f $tr.Repetition.Interval, $tr.Repetition.Duration)
} else {
    Write-Host "Repetition : none (daily trigger)"
}
