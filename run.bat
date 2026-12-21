@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "OLLAMA_MODELS=D:\AI_Models\Ollama"

powershell -NoProfile -Command "try { Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2 | Out-Null; exit 0 } catch { exit 1 }"
if errorlevel 1 (
    echo Starting local Ollama server...
    start "" /B "C:\Users\radion\AppData\Local\Programs\Ollama\ollama.exe" serve
    timeout /t 3 /nobreak >nul
)

powershell -NoProfile -Command "if (-not (Test-NetConnection -ComputerName 127.0.0.1 -Port 10809 -InformationLevel Quiet)) { Write-Host '[WARN] Proxy 127.0.0.1:10809 is NOT reachable. Turn on Happ or Telegram bot/channels will fail to connect!' -ForegroundColor Yellow }"

echo Starting ML Job Radar...
uv run python -m job_radar.main
pause
