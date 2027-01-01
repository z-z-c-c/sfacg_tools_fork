@echo off
setlocal
pushd "%~dp0" || exit /b 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "scripts\install_windows.ps1" -Mode nvidia
if errorlevel 1 goto failed
".windows-env\nvidia\Scripts\python.exe" -E -s -B -X utf8 -m sfacglib.web --open-browser %*
if errorlevel 1 goto failed
popd
exit /b 0
:failed
popd
pause
exit /b 1
