#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

echo "==> [ShopPulse] 检查 Python 环境（需要 Python 3.10+，Apple Silicon macOS 原生支持）"
PYTHON_BIN="${PYTHON_BIN:-}"
if [ -z "$PYTHON_BIN" ]; then
  for candidate in python3.12 python3.11 python3.13 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
      if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
        PYTHON_BIN="$candidate"
        break
      fi
    fi
  done
fi

if [ -z "$PYTHON_BIN" ]; then
  echo "错误：未找到 Python 3.10+。在 macOS 上可通过 Homebrew 安装：brew install python@3.12"
  exit 1
fi

echo "    使用 Python: $($PYTHON_BIN --version) ($(command -v "$PYTHON_BIN"))"

if [ ! -d ".venv" ]; then
  echo "==> 创建虚拟环境 .venv"
  "$PYTHON_BIN" -m venv .venv
fi

echo "==> 升级 pip 并安装依赖"
.venv/bin/python -m pip install --upgrade pip >/dev/null
if [ -f "requirements-lock.txt" ]; then
  if ! .venv/bin/python -m pip install -r requirements-lock.txt; then
    echo "    锁定清单与当前 Python 小版本存在差异，自动回退按 requirements.txt 安装兼容版本..."
    .venv/bin/python -m pip install -r requirements.txt
  fi
else
  .venv/bin/python -m pip install -r requirements.txt
fi

if [ "${INSTALL_DEV:-0}" = "1" ] && [ -f "requirements-test.txt" ]; then
  echo "==> 安装测试依赖 (requirements-test.txt)"
  .venv/bin/python -m pip install -r requirements-test.txt
fi

if [ ! -f ".env" ] && [ -f ".env.example" ]; then
  cp .env.example .env
  echo "==> 已从 .env.example 生成本地 .env（如需启用 DeepSeek，请填入 DEEPSEEK_API_KEY）"
fi

echo "==> 初始化本地 SQLite 演示数据"
PYTHONPATH=. .venv/bin/python scripts/init_demo.py --scenario scenario_d

echo ""
echo "初始化完成！运行以下命令启动 ShopPulse："
echo "  ./start.sh"
