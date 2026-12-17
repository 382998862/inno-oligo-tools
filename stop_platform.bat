@echo off
rem ============================================================
rem  Stop the Inno-MDx tool platform (process listening on 8123)
rem  ASCII-only body on purpose: cmd would garble UTF-8 text.
rem ============================================================
setlocal enabledelayedexpansion
set "PORT=8123"
set "FOUND="

for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":!PORT!" ^| findstr LISTENING') do (
  set "FOUND=%%p"
  echo Killing PID !FOUND! ...
  taskkill /F /PID !FOUND! >nul 2>&1
)

if not defined FOUND (
  echo No process is listening on port %PORT%. Platform already stopped.
) else (
  echo Platform stopped.
)
pause
endlocal
