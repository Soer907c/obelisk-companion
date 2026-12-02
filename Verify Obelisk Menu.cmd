@echo off
setlocal
cd /d "%~dp0" || goto startup_error
set "PYTHONPATH=%CD%"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -u "tools\verify-obelisk-shortcut.py"
) else (
    python.exe -u "tools\verify-obelisk-shortcut.py"
)
if not errorlevel 1 exit /b 0

:startup_error
echo.
echo The Obelisk menu verifier could not complete. See the error above.
pause
exit /b 1
