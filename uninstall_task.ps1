# ASCII-only on purpose: Windows PowerShell 5.1 reads .ps1 files in the system ANSI codepage.
$ErrorActionPreference = "Stop"
Unregister-ScheduledTask -TaskName "MaxDailyCompliment" -Confirm:$false
Write-Host "OK: scheduled task 'MaxDailyCompliment' removed."
