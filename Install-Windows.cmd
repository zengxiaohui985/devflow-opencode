@echo off
setlocal
pushd "%~dp0" || exit /b 1
where py.exe >nul 2>nul
if errorlevel 1 (
    python -I -B install.py
) else (
    py -3 -I -B install.py
)
set "DEVFLOW_RESULT=%errorlevel%"
popd
if "%DEVFLOW_RESULT%"=="0" (
    echo DevFlow installed. Restart your terminal and OpenCode.
) else (
    echo Installation incomplete. Check the message above.
)
pause
exit /b %DEVFLOW_RESULT%
