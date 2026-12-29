@echo off
setlocal
where pythonw.exe >nul 2>&1
if errorlevel 1 (
  echo Python for Windows not found. Please check PATH.
  pause
  exit /b 1
)
start "" pythonw.exe -B "%~dp0NATSLIVE.pyw" %*
