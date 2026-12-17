#!/usr/bin/env bash
set -e
PORT="${PORT:-8000}"
cd "$(dirname "$0")/.."

PY=python3
command -v $PY >/dev/null 2>&1 || PY=python

if [ ! -d venv ]; then
  echo "Creating virtual environment..."
  $PY -m venv venv
fi
source venv/bin/activate
pip install -q -r requirements.txt
python manage.py migrate --noinput
if [ ! -f .demo_loaded ]; then
  echo "Loading demo data..."
  python manage.py seed_demo --reset
  touch .demo_loaded
fi

echo
echo "  Dashboard:  http://127.0.0.1:$PORT"
echo "  ESP32 URL:  http://<your-laptop-ip>:$PORT/api/readings/"
echo
python manage.py runserver 0.0.0.0:$PORT
