#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"
source scripts/process.sh

PID_FILE=".run/shoppulse.pid"
if [ ! -f "$PID_FILE" ]; then
  echo "ShopPulse 当前未通过 start.sh 运行（未找到 $PID_FILE）。"
  exit 0
fi

PID="$(cat "$PID_FILE" 2>/dev/null || true)"
if [ -z "$PID" ]; then
  rm -f "$PID_FILE"
  echo "PID 文件为空，已清理。"
  exit 0
fi

if is_shoppulse_process "$PID"; then
  echo "==> 正在停止 ShopPulse（PID ${PID}）..."
  kill "$PID" 2>/dev/null || true
  for _ in $(seq 1 20); do
    if ! is_shoppulse_process "$PID"; then
      break
    fi
    sleep 0.25
  done
  if is_shoppulse_process "$PID"; then
    kill -9 "$PID" 2>/dev/null || true
  fi
  echo "ShopPulse 已停止。"
else
  echo "PID 文件未指向本目录的 ShopPulse 服务，已清理记录。"
fi

rm -f "$PID_FILE"
