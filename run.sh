#!/usr/bin/env sh
# Start lmstudio.config on macOS or Linux. Creates .venv on first run.
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi
exec .venv/bin/python -m lmconfig "$@"
