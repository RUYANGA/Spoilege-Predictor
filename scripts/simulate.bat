@echo off
title Spoilage Predictor - ESP32 simulator
cd /d "%~dp0.."
if not exist venv (
  echo Run run.bat first.
  pause
  exit /b 1
)
call venv\Scripts\activate.bat
python manage.py simulate_device --interval 5
pause
