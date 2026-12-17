#!/usr/bin/env bash
set -e
PORT="${PORT:-8000}"
cd "$(dirname "$0")/.."
[ -d venv ] || { echo "Run ./scripts/run.sh first."; exit 1; }
source venv/bin/activate
python manage.py simulate_device --interval 5 --url "http://127.0.0.1:$PORT/api/readings/"
