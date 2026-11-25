@echo off
start "" cmd.exe /k "cd /d D:\hanam\Honda-Camera\Honda\logic_service && D:\hanam\Honda-Camera\Honda\.venv\Scripts\python.exe -m uvicorn main:app --host 0.0.0.0 --port 4446"
start "" cmd.exe /k "cd /d D:\hanam\Honda-Camera\Honda\camera_cluster && D:\hanam\Honda-Camera\Honda\.venv\Scripts\python.exe -m uvicorn main:app --host 0.0.0.0 --port 4445 --workers 1"
