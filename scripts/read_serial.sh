#!/usr/bin/env bash
# Read the real ESP32 over USB. The port is found automatically.
# Usage: ./scripts/read_serial.sh [--verbose] [--batch C --produce tomato] [--port /dev/ttyUSB1]
set -e
cd "$(dirname "$0")/.."
source venv/bin/activate
if [ -n "$1" ] && [ "${1#--}" = "$1" ]; then set -- --port "$@"; fi   # old style: port as first argument
python manage.py read_serial "$@"
