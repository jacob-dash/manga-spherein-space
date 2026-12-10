# Registers the "SphereManga" scheduled task: MangaViewer (server.py) on 127.0.0.1:8799 for
# manga.spherein.space, run by pythonw (no console; it logs to %LOCALAPPDATA%\MangaViewer\server.log).
# Started at logon and every minute when it is not running ("IgnoreNew"), restarted a minute after a crash.
#
# manga.spherein.space is served from the k3s cluster since 2026-12-09, and this task is only the rollback
# (cutover-manga.ps1 -Rollback in sphere-server/k8s enables it). Starting it while the pods serve the site runs a
# second copy for nothing, so this script refuses unless given -Force.
param([switch]$Force)
$ErrorActionPreference = 'Stop'
if (-not $Force) {
  Write-Warning 'manga is served from k3s; this task is the rollback. Use cutover-manga.ps1 -Rollback, or pass -Force to register it anyway.'
  exit 1
}
$root = Split-Path $PSScriptRoot -Parent
$data = Join-Path $env:LOCALAPPDATA 'MangaViewer'
$py = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\pythonw.exe'
if (-not (Test-Path $py)) { $py = (Get-Command pythonw.exe -ErrorAction Stop).Source }
New-Item -ItemType Directory -Force $data | Out-Null

# Stop the running copy first (the server takes its port exclusively).
if (Get-ScheduledTask -TaskName 'SphereManga' -ErrorAction SilentlyContinue) { Stop-ScheduledTask -TaskName 'SphereManga' }
Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object { $_.CommandLine -like "*manga-spherein-space*server.py*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep -Milliseconds 500

$action = New-ScheduledTaskAction -Execute $py -Argument "`"$(Join-Path $root 'server.py')`" --port 8799 --hostname manga.spherein.space" -WorkingDirectory $root
$user = "$env:USERDOMAIN\$env:USERNAME"
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName 'SphereManga' -Action $action -Trigger @($logon, $every) -Settings $settings -Principal $principal `
  -Description 'MangaViewer: manga.spherein.space (127.0.0.1:8799). Started at logon and every minute if it is not running.' -Force | Out-Null
Start-ScheduledTask -TaskName 'SphereManga'
Start-Sleep -Seconds 3
try { (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8799/healthz).Content } catch { Write-Warning "not answering yet: $_" }
Write-Host "SphereManga installed and started."
