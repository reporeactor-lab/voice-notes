@echo off
rem Double-click to open the Voice Notes dashboard in your browser (it closes itself after ~20 idle minutes).
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
    echo Run "Voice Notes.bat" first to set up.
    pause
    exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" "src\dashboard.py"
exit /b 0
