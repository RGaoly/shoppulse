#!/usr/bin/env python3
"""Continue a ShopPulse merchant-iteration turn only when the backlog is still open.

This is a cost fuse, not a success condition. loop_limit in hooks.json stops the
chain if progress stalls. The script never marks work complete.
"""
import json
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[2]
status_path = root / "docs" / "iteration" / "CONTINUE.json"


def main():
    sys.stdin.read()
    if not status_path.exists():
        print("{}")
        return
    try:
        state = json.loads(status_path.read_text())
    except json.JSONDecodeError:
        print("{}")
        return
    if not state.get("continue"):
        print("{}")
        return
    message = state.get("followup") or (
        "ShopPulse 商户迭代尚未达到 docs/iteration/ACCEPTANCE_CRITERIA.md 的终止条件。"
        "阅读 ISSUE_BACKLOG.md 与 ITERATION_LOG.md，在隔离环境继续走查和修复，不要把未验证项记为通过。"
    )
    print(json.dumps({"followup_message": message}, ensure_ascii=False))


if __name__ == "__main__":
    main()
