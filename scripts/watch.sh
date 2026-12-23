#!/usr/bin/env bash
# Watch the box live in this terminal (the USB reader must be running in another terminal).
# Usage: ./scripts/watch.sh          every reading, lid highlighted
#        ./scripts/watch.sh --lid    only lid open/close changes
set -e
cd "$(dirname "$0")/.."
source venv/bin/activate
python manage.py watch_sensors "$@"
