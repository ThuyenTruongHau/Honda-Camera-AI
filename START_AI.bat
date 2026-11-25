@echo off
call "D:\hanam\Honda-Camera-AI-duc-local-backup\Honda-Camera-AI-duc-local-backup\ai_service\venv2\Scripts\activate.bat"
if errorlevel 1 goto :end
cd /d "D:\hanam\Honda-Camera-AI-duc-local-backup\Honda-Camera-AI-duc-local-backup\ai_service"
if errorlevel 1 goto :end
"%VIRTUAL_ENV%\Scripts\python.exe" -u -m uvicorn main:app --host 0.0.0.0 --port 4444 --workers 1
:end
pause
