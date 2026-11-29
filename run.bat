@echo off
rem ---------------------------------------------------------------
rem  Dettato Studio launcher
rem  NOTE: keep this file pure ASCII. cmd.exe parses .bat files with
rem  the active OEM codepage (936/GBK on zh-CN), so UTF-8 Chinese
rem  text here would be split into garbage commands.
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto no_venv

".venv\Scripts\python.exe" "%~dp0app.py" %*
if errorlevel 1 goto failed
exit /b 0

:no_venv
echo [x] .venv not found in this folder.
echo     Run setup.bat (double-click) to create it, or:
echo         powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1
echo.
pause
exit /b 1

:failed
echo.
echo [x] Dettato Studio exited with an error. See the messages above.
pause
exit /b 1
