@echo off
rem OpenSciDesk -- double-clickable Windows desktop launcher.
setlocal
set "OPENSCIDESK_LAUNCHER=%~dp0openscidesk.ps1"
if not exist "%OPENSCIDESK_LAUNCHER%" (
  echo.
  echo OpenSciDesk: openscidesk.ps1 is missing next to this file.
  echo Re-download the release archive and unzip the whole folder.
  echo.
  pause
  exit /b 1
)
powershell.exe -NoProfile -NoLogo -ExecutionPolicy Bypass -File "%OPENSCIDESK_LAUNCHER%" %*
exit /b %ERRORLEVEL%
