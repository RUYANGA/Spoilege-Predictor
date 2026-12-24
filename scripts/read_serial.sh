#!/usr/bin/env bash
# Read the real ESP32 over USB. The port is found automatically.
# Usage: ./scripts/read_serial.sh      no options needed: it saves to the batch used last
#        options: [--batch D --produce banana] [--quiet] [--port /dev/ttyUSB1]
set -e
cd "$(dirname "$0")/.."
# Added to the dialout group but not logged out and back in yet: run under that group for this time.
if ! id -nG | grep -qw dialout && getent group dialout | grep -qw "$USER" && command -v sg >/dev/null; then
  exec sg dialout -c "$(printf '%q ' "$0" "$@")"
fi
source venv/bin/activate
if [ -n "$1" ] && [ "${1#--}" = "$1" ]; then set -- --port "$@"; fi   # old style: port as first argument
python manage.py read_serial "$@"
