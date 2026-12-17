@echo off
rem ============================================================
rem  Inno-MDx 分析工具平台 launcher (Windows)
rem  需要 python >=3.10 且已装 fastapi+uvicorn（建议用项目内 .venv）
rem ============================================================
chcp 65001 >nul
setlocal
set "PORT=8123"

rem ---- 依次尝试：项目内 .venv → py 启动器 → PATH 里的 python ----
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY (
  where py >nul 2>&1 && set "PY=py -3"
)
if not defined PY (
  where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
  echo [平台] 没找到可用的 Python。请先安装 Python 3.10+，或在项目目录执行：
  echo        python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
  pause
  exit /b 1
)

cd /d "%~dp0"
%PY% -c "import fastapi, uvicorn" >nul 2>&1
if errorlevel 1 (
  echo [平台] 缺少依赖 fastapi / uvicorn。请先安装：
  echo        %PY% -m pip install -r requirements.txt
  pause
  exit /b 1
)

echo [平台] 启动中：http://127.0.0.1:%PORT%   （Ctrl+C 停止）
echo [平台] 首次启动会自动创建管理员 admin，口令见控制台与 data\_bootstrap_admin.txt
%PY% -m uvicorn server:app --host 127.0.0.1 --port %PORT%
endlocal
