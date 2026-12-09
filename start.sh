#!/usr/bin/env bash
cd "$(dirname "$0")"
if [ ! -f .venv/.ready ]; then
  echo "Первый запуск: устанавливаю зависимости..."
  python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt && touch .venv/.ready || exit 1
fi
exec .venv/bin/python cli.py "$@"
