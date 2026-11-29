#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  echo "[x] 没有找到 .venv，请先运行: bash scripts/init.sh"
  exit 1
fi

exec .venv/bin/python "$(pwd)/app.py" "$@"
