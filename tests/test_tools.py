from backend.core.attribution import compute_channel_delta_shares
from backend.core.db import get_connection, init_db
from backend.core.importer import load_sandbox_scenario
from backend.core.tools import (
    tool_get_channel_and_ops_breakdown,
    tool_get_douyin_local_funnel,
    tool_get_store_sales_overview,
    tool_simulate_pricing_and_ads_plan,
)


def test_tools_t1_to_t5_on_scenario_b():
    c = get_connection(":memory:")
    init_db(c)
    store = load_sandbox_scenario(c, "scenario_b", "sb_b")

    t1 = tool_get_store_sales_overview(c, "sb_b", store["snapshot_id"], "sandbox", "2026-11-23", "2026-11-29")
    assert t1["status"] == "ok"
    assert t1["data"]["completed_orders"] > 0

    t2 = tool_get_channel_and_ops_breakdown(c, "sb_b", store["snapshot_id"], "sandbox", "2026-11-23", "2026-11-29")
    assert t2["status"] == "ok"
    assert t2["data"]["ops_inventory"]["avg_prep_minutes"] < 4.0

    t3 = tool_get_douyin_local_funnel(c, "sb_b", store["snapshot_id"], "sandbox", "2026-11-23", "2026-11-29")
    assert t3["status"] == "ok"
    assert t3["data"]["impressions_delta_pct"] <= -0.50

    t5 = tool_simulate_pricing_and_ads_plan(
        c, "sb_b", store["snapshot_id"], "sandbox",
        mode="ads_breakeven", channel="douyin", sub_intent="breakeven_calc",
        budget_fen=30000, estimated_attributed_redemptions=80, avg_contribution_profit_pre_ad_fen=920,
    )
    assert t5["status"] == "ok"
    assert t5["data"]["breakeven_incremental_redemptions"] == 33


def test_attribution_offsetting_channels_zero_net():
    shares = compute_channel_delta_shares({"offline": 100, "taobao_flash": 100, "meituan": -100, "douyin": -100})
    assert shares["douyin"]["net_delta_share"] is None
    assert shares["douyin"]["negative_delta_share"] == 0.5
    assert shares["offline"]["positive_delta_share"] == 0.5


def test_requested_tool_filters():
    with get_connection(":memory:") as conn:
        init_db(conn)
        store = load_sandbox_scenario(conn, "scenario_a")
        args = (conn, store["store_id"], store["snapshot_id"], "sandbox", "2026-11-29", "2026-11-29")
        adjacent = tool_get_store_sales_overview(*args)["data"]["compare_period"]
        same_weekday = tool_get_store_sales_overview(*args, compare_to="last_week_same_days")["data"]["compare_period"]
        assert adjacent["start_date"] == adjacent["end_date"] == "2026-11-28"
        assert same_weekday["start_date"] == same_weekday["end_date"] == "2026-11-22"
        overall = tool_get_channel_and_ops_breakdown(*args)["data"]
        for dimension, value in overall.items():
            assert tool_get_channel_and_ops_breakdown(*args, dimension=dimension)["data"] == {dimension: value}
        sku = conn.execute("""
            SELECT i.sku_id FROM order_items_fact i JOIN orders_fact o USING(order_uid)
            WHERE o.store_id=? AND o.channel='douyin' AND o.biz_date=? AND o.order_status='completed' LIMIT 1
        """, (store["store_id"], args[-1])).fetchone()[0]
        result = tool_get_douyin_local_funnel(*args, sku_id=sku)
        assert result["data"]["completed_orders"] > 0
        assert result["data"]["order_scope"] == "orders_containing_sku"
        assert result["missing_fields"] == ["sku_level_funnel"]
        assert "impressions" not in result["data"]
        assert tool_get_douyin_local_funnel(*args, sku_id="unknown")["error_code"] == "SKU_MAPPING_CONFLICT"


def test_snapshot_expired_and_fault_timeout():
    c = get_connection(":memory:")
    init_db(c)
    store = load_sandbox_scenario(c, "scenario_a", "sb_a")

    err_snap = tool_get_store_sales_overview(c, "sb_a", "wrong_snap", "sandbox", "2026-11-23", "2026-11-29")
    assert err_snap["error_code"] == "SNAPSHOT_EXPIRED"

    err_to = tool_get_channel_and_ops_breakdown(
        c, "sb_a", store["snapshot_id"], "sandbox", "2026-11-23", "2026-11-29",
        fault_tools={"get_channel_and_ops_breakdown"},
    )
    assert err_to["error_code"] == "DATA_SOURCE_TIMEOUT"
