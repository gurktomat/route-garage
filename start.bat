@echo off
REM Route Garage server launcher.
cd /d "%~dp0"
call "%~dp0_env.bat" || exit /b 1

echo.
echo Route Garage running at http://127.0.0.1:8000  (Ctrl+C to stop)
echo   /health    login status
echo   /car       live vehicle state
echo   /charging  charging history
echo   /alerts    alert status
echo   /docs      API docs
echo.
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
