#!/usr/bin/env bash
REPO="CarMezz/DarkChat-CLI"   # замени на свои
python3 -m pip install -q --upgrade "https://github.com/$REPO/archive/refs/heads/main.zip" || exit 1
exec python3 -c "import cli; cli.main()"
