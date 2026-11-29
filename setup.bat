@echo off
rem ---------------------------------------------------------------
rem  Dettato Studio - one-click setup
rem  Prerequisite: uv must already be installed (see README).
rem  Keep this file pure ASCII: cmd.exe reads .bat with the OEM
rem  codepage, so UTF-8 Chinese here would turn into garbage.
rem ---------------------------------------------------------------
setlocal
cd /d "%~dp0"

rem Do NOT chcp 65001 here: the PowerShell script and the python child both
rem default to the system code page, and forcing 65001 makes their Chinese
rem output interleave as garbage. PowerShell renders its own strings as
rem Unicode regardless of the code page.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\bootstrap.ps1" %*
set "rc=%ERRORLEVEL%"

if not "%rc%"=="0" (
  echo.
  echo [x] Setup exited with code %rc%.
  echo     If uv is missing, install it first:
  echo         winget install --id=astral-sh.uv -e
  echo.
  pause
)
exit /b %rc%
