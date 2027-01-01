@echo off
rem Double-click to start Voice Notes (hotkeys). Sets itself up on first run. The dashboard opens only via "Open Dashboard.bat" or the tray menu.
cd /d "%~dp0"

if not exist ".venv\Scripts\pythonw.exe" (
    echo First run: creating the Python environment, this takes about a minute...
    py -3 -m venv .venv || python -m venv .venv
    if not exist ".venv\Scripts\python.exe" (
        echo Python 3 was not found. Install Python 3.12 or newer from https://www.python.org and run this again.
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 12))" || (
        echo Your Python is too old. Install Python 3.12 or newer from https://www.python.org and run this again.
        rmdir /s /q .venv
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || (
        echo Installing the packages failed. Check your internet connection and the message above, then run this again.
        rmdir /s /q .venv
        pause
        exit /b 1
    )
)

if not exist ".env" (
    copy /y ".env.example" ".env" >nul
    echo Add your GROQ_API_KEY and GEMINI_API_KEY in the file that just opened, save it, then run this again.
    notepad ".env"
    pause
    exit /b 0
)

start "" ".venv\Scripts\pythonw.exe" "src\app.py"
exit /b 0
