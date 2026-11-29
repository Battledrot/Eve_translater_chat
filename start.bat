@echo off
cd /d "%~dp0"

:: Ищем процесс, занимающий порт 8765, и завершаем его
for /f "tokens=5" %%a in ('netstat -aon ^| findstr ":8765" ^| findstr "LISTENING"') do (
    echo Закрываем предыдущую копию агента (PID %%a)...
    taskkill /F /PID %%a >nul 2>&1
)

:: Небольшая пауза, чтобы Windows освободила сокет
timeout /t 1 /nobreak >nul

start "" "index.html"
.venv\Scripts\python.exe agent.py
pause