@echo off
setlocal
call "D:\hanam\Honda-Camera-AI-duc-local-backup\Honda-Camera-AI-duc-local-backup\ai_service\venv2\Scripts\activate.bat"
if errorlevel 1 goto :end
cd /d "D:\hanam\multiModel\ai_service"
if errorlevel 1 goto :end
set "NO_PROXY=10.250.178.142,127.0.0.1,localhost,%NO_PROXY%"
"%VIRTUAL_ENV%\Scripts\python.exe" -u -m uvicorn main:app --env-file .env --host 0.0.0.0 --port 4444 --workers 1
:end
pause
