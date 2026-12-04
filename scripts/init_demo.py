#!/usr/bin/env python3
"""Initialize or reset ShopPulse local SQLite database with sandbox demo data."""
import argparse
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.core.db import get_connection, init_db
from backend.core.importer import load_sandbox_scenario


def main() -> int:
    parser = argparse.ArgumentParser(description="初始化 ShopPulse 本地演示数据库")
    parser.add_argument(
        "--scenario",
        default="scenario_d",
        choices=["scenario_a", "scenario_b", "scenario_c", "scenario_d"],
        help="默认载入的演示情景（默认 scenario_d 补贴虚胖陷阱）",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="可选：指定 SQLite 文件路径（默认使用 SHOPPULSE_DB_PATH 或 data/shoppulse.db）",
    )
    args = parser.parse_args()

    with closing(get_connection(args.db)) as conn:
        init_db(conn)
        store = load_sandbox_scenario(conn, args.scenario, store_id="sandbox_store")
        order_cnt = conn.execute(
            "SELECT COUNT(*) FROM orders_fact WHERE store_id = 'sandbox_store'"
        ).fetchone()[0]
        sku_cnt = conn.execute(
            "SELECT COUNT(*) FROM sku_master WHERE store_id = 'sandbox_store'"
        ).fetchone()[0]

    print(
        f"[ShopPulse] 演示数据初始化完成：scenario={args.scenario}, "
        f"store={store['store_name']}, snapshot={store['snapshot_id']}, "
        f"skus={sku_cnt}, orders={order_cnt}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
