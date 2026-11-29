@echo off
cd /d "%~dp0"

:: Завершаем предыдущую копию агента, если порт 8765 занят
for /f "tokens=5" %%a in ('netstat -aon ^| findstr ":8765" ^| findstr "LISTENING"') do (
    taskkill /F /PID %%a >nul 2>&1
)

timeout /t 1 /nobreak >nul

:: Открываем интерфейс в браузере и запускаем агент в фоне без окна консоли
start "" "index.html"
start "" ".venv\Scripts\pythonw.exe" agent.py