#!/usr/bin/env bash
set -e
REPO="CarMezz/DarkChat-CLI"   # замени на свои
VENV="${XDG_DATA_HOME:-$HOME/.local/share}/darkchat-cli/venv"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Нужен Python 3.10+. На Ubuntu/Debian: sudo apt update && sudo apt install -y python3 python3-venv" >&2
  exit 1
fi

if [ ! -x "$VENV/bin/python" ]; then
  mkdir -p "$(dirname "$VENV")"
  if ! python3 -m venv "$VENV"; then
    echo "Не удалось создать виртуальное окружение. На Ubuntu/Debian установи:" >&2
    echo "  sudo apt update && sudo apt install -y python3-venv" >&2
    exit 1
  fi
fi

"$VENV/bin/python" -m pip install -q --upgrade "https://github.com/$REPO/archive/refs/heads/main.zip" || exit 1

if [ -x "$VENV/bin/darkchat" ]; then
  mkdir -p "$HOME/.local/bin"
  ln -sf "$VENV/bin/darkchat" "$HOME/.local/bin/darkchat" 2>/dev/null || true
fi

if [ ! -t 0 ] && [ -r /dev/tty ]; then
  exec "$VENV/bin/python" -c "import cli; cli.main()" </dev/tty
else
  exec "$VENV/bin/python" -c "import cli; cli.main()"
fi
