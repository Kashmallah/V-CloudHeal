@echo off
title V-CloudHeal Control Plane & NOC Dashboard
cd /d "%~dp0"
echo Starting V-CloudHeal Control Plane Orchestrator (VMware Workstation Pro Mode)...
start "" cmd /c "timeout /t 4 /nobreak >nul && start http://127.0.0.1:8080"
python run.py
pause
