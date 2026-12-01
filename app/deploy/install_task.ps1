# 在 Windows 上装一个每天 20:55 自动抢座的计划任务
# 用法（PowerShell）： powershell -ExecutionPolicy Bypass -File deploy\install_task.ps1
$ErrorActionPreference = "Stop"

$projectDir = Split-Path -Parent $PSScriptRoot
$python = (Get-Command python).Source
$taskName = "JLU-SeatBot"

Write-Host "项目目录：$projectDir"
Write-Host "Python：  $python"

$action = New-ScheduledTaskAction -Execute $python `
    -Argument "`"$projectDir\book.py`" --once" -WorkingDirectory $projectDir
$trigger = New-ScheduledTaskTrigger -Daily -At 20:55
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force `
    -Description "每天 20:55 抢吉大图书馆次日座位" | Out-Null

Write-Host "`n已安装计划任务：$taskName"
Write-Host "每天 20:55 触发，程序会等到 21:00:00 提交，然后退出。"
Write-Host ""
Write-Host "查看：  Get-ScheduledTask -TaskName $taskName | Get-ScheduledTaskInfo"
Write-Host "手动跑一次：Start-ScheduledTask -TaskName $taskName"
Write-Host "卸载：  Unregister-ScheduledTask -TaskName $taskName -Confirm:`$false"
Write-Host ""
Write-Host "注意：任务以「当前用户已登录」为前提，电脑要开着、别睡眠。"
