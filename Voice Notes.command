#!/bin/bash
# macOS: double-click to start Voice Notes. Sets itself up on first run. Windows: use "Voice Notes.bat".
cd "$(dirname "$0")" || exit 1
VENV=.venv-mac
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"

ok() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; }

if [ ! -f "$VENV/ready" ]; then
    echo "First run: setting up, this takes about a minute..."
    PY=
    for p in python3 python3.14 python3.13 python3.12; do
        if command -v "$p" >/dev/null && ok "$p"; then PY=$p; break; fi
    done
    if [ -z "$PY" ] && command -v uv >/dev/null; then PY=$(uv python find --no-python-downloads '>=3.12' 2>/dev/null); fi
    if [ -z "$PY" ]; then
        echo "Python 3.12 or newer was not found. Install it from https://www.python.org and run this again."
        exit 1
    fi
    rm -rf "$VENV"
    if ! { "$PY" -m venv "$VENV" && "$VENV/bin/python" -m pip install -q --disable-pip-version-check -r requirements.txt; }; then
        echo "Setup failed. Check your internet connection and the message above, then run this again."
        exit 1
    fi
    touch "$VENV/ready"
fi

if [ ! -f .env ]; then
    cp .env.example .env
    chmod 600 .env
    echo "Add your GROQ_API_KEY and GEMINI_API_KEY in the file that just opened, save it, then run this again."
    open -e .env
    exit 0
fi

nohup "$VENV/bin/python" src/app.py >/dev/null 2>&1 &
echo "Voice Notes is starting. Look for the microphone in the menu bar. You can close this window."
