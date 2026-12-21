@echo off
setlocal
where pythonw.exe >nul 2>&1
if errorlevel 1 (
  echo Python for Windows not found. Please check PATH.
  pause
  exit /b 1
)
if /i "%~1"=="--preview" (
  start "" pythonw.exe -B "%~dp0NATSLIVE.pyw" --preview
) else (
  start "" pythonw.exe -B "%~dp0NATSLIVE.pyw"
)
