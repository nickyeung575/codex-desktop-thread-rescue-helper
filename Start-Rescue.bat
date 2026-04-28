@echo off
setlocal

set "ROOT=%~dp0"
set "SCRIPT=%ROOT%tool\run_rescue_gui.ps1"

if not exist "%SCRIPT%" (
  echo Missing launcher: %SCRIPT%
  echo.
  echo Please run this file from the extracted project folder.
  pause
  exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT%"
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
  echo.
  echo Codex Thread Rescue did not start successfully. Exit code: %EXIT_CODE%
  echo Read the message above, then check README.md for troubleshooting.
  echo.
  pause
)

exit /b %EXIT_CODE%
