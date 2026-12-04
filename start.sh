#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
source scripts/process.sh

if [ ! -x ".venv/bin/python" ]; then
  echo "未检测到虚拟环境 .venv，请先运行：./setup.sh"
  exit 1
fi

# 加载本地 .env（仅在当前启动进程生效，不打印 Key）
if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  source ".env"
  set +a
fi

HOST="${SHOPPULSE_HOST:-127.0.0.1}"
PORT="${SHOPPULSE_PORT:-8000}"

mkdir -p .run logs
PID_FILE=".run/shoppulse.pid"
LOG_FILE="logs/shoppulse.log"

if [ -f "$PID_FILE" ]; then
  OLD_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if is_shoppulse_process "$OLD_PID"; then
    echo "ShopPulse 已在运行（PID ${OLD_PID}）：http://${HOST}:${PORT}"
    exit 0
  fi
  rm -f "$PID_FILE"
fi

if command -v lsof >/dev/null 2>&1; then
  if lsof -iTCP:"$PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
    echo "错误：端口 ${PORT} 已被其他进程占用。请先停止占用进程，或在 .env 中修改 SHOPPULSE_PORT。"
    exit 1
  fi
fi

echo "==> 正在启动 ShopPulse（http://${HOST}:${PORT}）..."
nohup env PYTHONPATH="$ROOT_DIR" .venv/bin/python -m uvicorn backend.main:app \
  --host "$HOST" --port "$PORT" >>"$LOG_FILE" 2>&1 &
NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"

READY=0
for _ in $(seq 1 30); do
  if ! kill -0 "$NEW_PID" 2>/dev/null; then
    echo "启动失败：进程已提前退出，请查看日志 $LOG_FILE"
    tail -n 30 "$LOG_FILE" || true
    rm -f "$PID_FILE"
    exit 1
  fi
  if curl -fsS "http://${HOST}:${PORT}/api/health" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 0.5
done

if [ "$READY" -ne 1 ]; then
  echo "启动超时：健康检查未在 15 秒内通过，请查看日志 $LOG_FILE"
  tail -n 30 "$LOG_FILE" || true
  exit 1
fi

echo "ShopPulse 启动成功！"
echo "  访问地址：http://${HOST}:${PORT}"
echo "  运行日志：${ROOT_DIR}/${LOG_FILE}"
echo "  停止服务：./stop.sh"

if [ "${1:-}" = "--open" ] && command -v open >/dev/null 2>&1; then
  open "http://${HOST}:${PORT}"
fi
