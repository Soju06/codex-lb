@echo off
setlocal
cd /d "%~dp0dots-desktop"
if not exist "%~dp0dots-desktop\node_modules\.bin\electron.cmd" (
  echo Installing Dots desktop dependencies...
  call npm install
  if errorlevel 1 (
    echo Failed to install Dots desktop dependencies.
    exit /b 1
  )
)
start "" "%~dp0dots-desktop\node_modules\.bin\electron.cmd" .
