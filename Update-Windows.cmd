@echo off
setlocal
pushd "%~dp0" || exit /b 1
where py.exe >nul 2>nul
if errorlevel 1 (
    python -I -B update.py
) else (
    py -3 -I -B update.py
)
set "DEVFLOW_RESULT=%errorlevel%"
popd
if "%DEVFLOW_RESULT%"=="0" (
    echo DevFlow updated. Restart OpenCode.
) else (
    echo Update incomplete. Check the message above.
)
pause
exit /b %DEVFLOW_RESULT%
