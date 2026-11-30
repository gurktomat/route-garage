@echo off
REM Turn on email alerts. To turn them off: email_setup.bat off
cd /d "%~dp0"
call "%~dp0_env.bat" || exit /b 1
python email_setup.py %*
echo.
pause
