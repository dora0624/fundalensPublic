# FundaLens Windows タスクスケジューラ登録スクリプト
# アプリ（ブラウザ・サーバー）を閉じていても、毎朝 07:00 JST（火〜土：米国月〜金の引け後）に
# 自動で最新市場データを取得・SQLite保存・HTML再生成します。

param(
    [int]$Stage = 1,
    [string]$TriggerTime = "07:00"
)

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PythonExe = (Get-Command py -ErrorAction SilentlyContinue).Source
if (-not $PythonExe) { $PythonExe = "python" }

$ActionArgs = "`"$ProjectDir\build.py`" --stage $Stage --scheduled"
$Action = New-ScheduledTaskAction -Execute $PythonExe -Argument $ActionArgs -WorkingDirectory $ProjectDir
$Trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Tuesday,Wednesday,Thursday,Friday,Saturday -At $TriggerTime
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RunOnlyIfNetworkAvailable

Register-ScheduledTask -TaskName "FundaLens_Daily_US_Market_Update" `
    -Action $Action -Trigger $Trigger -Settings $Settings `
    -Description "米国株ファンダメンタルズ分析アプリ FundaLens の毎営業日自動更新（完全無料プラン）" -Force

Write-Host "タスク 'FundaLens_Daily_US_Market_Update' を登録しました（火〜土 $TriggerTime JST）。"
