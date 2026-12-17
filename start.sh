#!/usr/bin/env bash
# ============================================================
#  Inno-MDx 分析工具平台 launcher (Linux / macOS)
#  需要 python3 >=3.10 且已装 fastapi+uvicorn（建议用项目内 .venv）
# ============================================================
set -euo pipefail
PORT="${PORT:-8123}"
cd "$(dirname "$0")"

# ---- 依次尝试：项目内 .venv → PATH 里的 python3 ----
PY=""
if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="python3"
elif command -v python >/dev/null 2>&1; then
  PY="python"
else
  echo "[平台] 没找到可用的 Python。请先安装 Python 3.10+，或在项目目录执行："
  echo "        python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  exit 1
fi

if ! "$PY" -c "import fastapi, uvicorn" >/dev/null 2>&1; then
  echo "[平台] 缺少依赖 fastapi / uvicorn。请先安装："
  echo "  $PY -m pip install -r requirements.txt"
  exit 1
fi

echo "[平台] 启动中：http://127.0.0.1:${PORT}   （Ctrl+C 停止）"
echo "[平台] 首次启动会自动创建管理员 admin，口令见控制台与 data/_bootstrap_admin.txt"
exec "$PY" -m uvicorn server:app --host 127.0.0.1 --port "${PORT}"
