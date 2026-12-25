# Installs the desk voice client (mitauri-desk) for this Windows user and starts it at every logon.
# Run again after pulling a new version. Then pair once: `mitauri pair-desk` on the server, and the command it prints.
# Kokoro's files go to %LOCALAPPDATA%\mitauri-desk\voices\kokoro (see scripts/export-kokoro.py).
$ErrorActionPreference = "Stop"
$repo = Split-Path $PSScriptRoot -Parent
$home_dir = Join-Path $env:LOCALAPPDATA "mitauri-desk"
$venv = Join-Path $home_dir "venv"
$python = Join-Path $venv "Scripts\python.exe"

New-Item -ItemType Directory -Force $home_dir | Out-Null
if (-not (Test-Path $python)) { uv venv --python 3.13 $venv }
if ($LASTEXITCODE) { throw "uv couldn't make the environment" }  # PowerShell doesn't stop at a failed program by itself
# Only what the desk needs, not the server's Discord, Whisper and the rest.
uv pip install --python $python --reinstall-package mitauri --no-deps $repo
if ($LASTEXITCODE) { throw "uv couldn't install mitauri" }
uv pip install --python $python numpy "onnxruntime>=1.20" "sounddevice>=0.5" "openwakeword==0.6.0" "sherpa-onnx>=2.0.3,<3" `
    cryptography python-dotenv "misaki[de] @ git+https://github.com/semidark/misaki@6d252a2e02f3b030f22f56686f1a73786c16ffc8"
if ($LASTEXITCODE) { throw "uv couldn't install what mitauri needs" }

$task = "Mitauri Desk"
$action = New-ScheduledTaskAction -Execute (Join-Path $venv "Scripts\pythonw.exe") -Argument "-m mitauri.desk run"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
# Priority 7 is below normal; no time limit; restarts if it ever stops.
$settings = New-ScheduledTaskSettingsSet -Priority 7 -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 5 `
    -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
Write-Host "Installed. Logs: $home_dir\desk.log, settings: $home_dir\settings.json"
Write-Host "Start now: Start-ScheduledTask '$task'   Stop: Stop-ScheduledTask '$task'"
