# Registers the DipRadar health agent (health_agent.py) to run every 5 minutes via Windows Task Scheduler.
# Read-only monitoring + two narrow fixes + daily DB backups; notifies on Telegram only about problems it could not fix.
# Run once from PowerShell (no admin rights required):
#   powershell -ExecutionPolicy Bypass -File setup_task_scheduler_health_agent.ps1

$ErrorActionPreference = "Stop"

$ProjectDir = $PSScriptRoot
# pythonw.exe: no console window (see setup_task_scheduler_dashboard_watchdog.ps1 for why)
$PythonExe = "C:\Users\talha\AppData\Local\Programs\Python\Python312\pythonw.exe"
$TaskName = "DipRadarHealthAgent"
$ScriptPath = Join-Path $ProjectDir "health_agent.py"

$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$ScriptPath`"" -WorkingDirectory $ProjectDir
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -DontStopOnIdleEnd -ExecutionTimeLimit (New-TimeSpan -Minutes 4) -Hidden
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "DipRadar infrastructure health agent: checks every 5 min, fixes only dashboard restart/scan dispatch, daily DB backups, Telegram only for unresolved problems" -Force

Write-Host "Task '$TaskName' registered."
Write-Host "Log: ..\dipradar_health\health_agent.log   Backups: ..\dipradar_backups"
Write-Host "Optional scan-dispatch token (fine-grained PAT, Actions:write only): ..\dipradar_health\dispatch_token.txt"
Write-Host "To remove: Unregister-ScheduledTask -TaskName '$TaskName' -Confirm:`$false"
