#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Нужен Python 3.10+. На Ubuntu/Debian: sudo apt update && sudo apt install -y python3 python3-venv" >&2
  exit 1
fi

if [ ! -f .venv/.ready ] || [ requirements.txt -nt .venv/.ready ]; then
  echo "Устанавливаю зависимости..."
  if [ ! -x .venv/bin/python ]; then
    if ! python3 -m venv .venv; then
      echo "Не удалось создать .venv. На Ubuntu/Debian установи:" >&2
      echo "  sudo apt update && sudo apt install -y python3-venv" >&2
      exit 1
    fi
  fi
  .venv/bin/pip install -q -r requirements.txt && touch .venv/.ready || exit 1
fi

exec .venv/bin/python cli.py "$@"
