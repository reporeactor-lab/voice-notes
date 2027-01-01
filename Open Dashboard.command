#!/bin/bash
# macOS: double-click to open the Voice Notes dashboard in your browser (it closes itself after ~20 idle minutes).
cd "$(dirname "$0")" || exit 1
if [ ! -f .venv-mac/ready ]; then
    echo 'Run "Voice Notes.command" first to set up.'
    exit 1
fi
nohup .venv-mac/bin/python src/dashboard.py >/dev/null 2>&1 &
echo "The dashboard is opening in your browser. You can close this window."
