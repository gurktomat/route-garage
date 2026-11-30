@echo off
REM Shared setup: ensure Python 3.11+, the venv, and up-to-date dependencies.
REM (No goto labels on purpose - they misbehave in LF-only batch files.)
where python >nul 2>nul
if errorlevel 1 (
    echo Python not found. Install Python 3.11+ from python.org and tick "Add python.exe to PATH".
    pause
    exit /b 1
)
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
    echo Python 3.11 or newer is required. Install it from python.org.
    pause
    exit /b 1
)
if not exist .venv\Scripts\python.exe (
    echo Creating virtual environment...
    python -m venv .venv
    if errorlevel 1 exit /b 1
)
.venv\Scripts\python.exe -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
    echo The .venv folder was made with an older Python. Delete .venv and run again.
    pause
    exit /b 1
)
call .venv\Scripts\activate.bat
python -m pip install -q --disable-pip-version-check -r requirements.txt
if errorlevel 1 exit /b 1
exit /b 0
