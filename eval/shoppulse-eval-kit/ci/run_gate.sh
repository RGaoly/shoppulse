#!/usr/bin/env bash
# CI release 门禁：EVAL_MANIFEST_ROOT 必须来自仓库外登记，EVAL_HMAC_KEY 放 CI Secret。
set -euo pipefail
KIT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$KIT_ROOT"
: "${EVAL_MANIFEST_ROOT:?需在 CI Secret 中登记 MANIFEST 根哈希}"
PROJECT="${PROJECT:-$(cd "$KIT_ROOT/../.." && pwd)}"
PYTHON="${PYTHON:-$PROJECT/.venv/bin/python}"
"$PYTHON" selftest/run_selftest.py
"$PYTHON" -m evalkit verify --expect-root "$EVAL_MANIFEST_ROOT"
"$PYTHON" -m evalkit gate --adapter "${ADAPTER:-shoppulse_browser}" --profile release \
  --project "$PROJECT" --base "${BASE:-origin/main}" --expect-root "$EVAL_MANIFEST_ROOT"
