#!/usr/bin/env bash
# Find out why the lid switch reads open. Stop the USB reader first (Ctrl+C), then run:
#   ./scripts/lid_test.sh
set -e
cd "$(dirname "$0")/.."
if ! id -nG | grep -qw dialout && getent group dialout | grep -qw "$USER" && command -v sg >/dev/null; then
  exec sg dialout -c "$(printf '%q ' "$0" "$@")"
fi
source venv/bin/activate
python manage.py lid_test "$@"
