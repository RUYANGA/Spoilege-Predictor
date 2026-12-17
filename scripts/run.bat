@echo off
title Spoilage Predictor - server
cd /d "%~dp0.."

where python >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install Python 3.10+ from https://www.python.org and tick "Add Python to PATH".
  pause
  exit /b 1
)

if not exist venv (
  echo Creating virtual environment...
  python -m venv venv
)
call venv\Scripts\activate.bat

echo Installing requirements...
pip install -q -r requirements.txt

python manage.py migrate --noinput
if not exist .demo_loaded (
  echo Loading demo data...
  python manage.py seed_demo --reset
  echo done> .demo_loaded
)

echo.
echo ============================================================
echo   Dashboard:  http://127.0.0.1:8000
echo   ESP32 URL:  http://YOUR-LAPTOP-IP:8000/api/readings/
echo   Stop with Ctrl+C
echo ============================================================
echo.
start "" http://127.0.0.1:8000
python manage.py runserver 0.0.0.0:8000
pause
