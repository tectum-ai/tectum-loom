#!/usr/bin/env bash
# Background fallback for machines without systemd or Docker (nohup; logs to /tmp).
# Loom loads .env itself, so no `set -a; source .env` is needed.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi
export PYTHONPATH="$PWD/src"
nohup "$PY" -m tectum_loom > /tmp/tectum-loom.log 2>&1 &
echo "pid=$!"
sleep 2
ss -ltn 2>/dev/null | grep -E ':(9000|9001) ' || true
tail -n 20 /tmp/tectum-loom.log || true
