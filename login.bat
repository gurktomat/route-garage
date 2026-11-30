@echo off
REM One-time Rivian login. Re-run whenever the session expires.
cd /d "%~dp0"
call "%~dp0_env.bat" || exit /b 1
python login.py
echo.
pause
