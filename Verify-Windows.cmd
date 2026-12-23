@echo off
setlocal
pushd "%~dp0" || exit /b 1
where py.exe >nul 2>nul
if errorlevel 1 (
    python -I -B -X utf8 verify_windows.py
) else (
    py -3 -I -B -X utf8 verify_windows.py
)
set "DEVFLOW_RESULT=%errorlevel%"
popd
if not "%DEVFLOW_RESULT%"=="0" echo Verification incomplete. Check the messages above.
pause
exit /b %DEVFLOW_RESULT%
