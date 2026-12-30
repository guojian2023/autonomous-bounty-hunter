param(
    [switch]$Register,
    [int]$IntervalHours = 4,
    [string]$TaskName = 'BountyHunter-Scan'
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$RunScript = Join-Path $Root 'run_scan.ps1'
$Cmd = "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$RunScript`""

if (-not $Register) {
    Write-Host "预览模式（未修改系统计划任务）。如需正式注册每 $IntervalHours 小时自动巡检，请执行："
    Write-Host "  .\install_schedule.ps1 -Register -IntervalHours $IntervalHours"
    Write-Host ""
    Write-Host "将注册的任务名：$TaskName"
    Write-Host "将执行的命令：$Cmd"
    exit 0
}

$Action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$RunScript`""
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Hours $IntervalHours)
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Description "Periodic read-only open-source bounty scanner" -Force | Out-Null
Write-Host "已注册计划任务 '$TaskName'，每 $IntervalHours 小时自动运行一次。"
