from backend.core.db import get_connection, init_db, purge_store_data
from backend.core.importer import (
    import_orders_and_items_csv,
    import_sku_master_csv,
    load_sandbox_scenario,
    upsert_store_from_csv,
)
from backend.core.tools import tool_get_store_sales_overview


def test_tc_iso_001_merchant_never_leaks_sandbox_defaults():
    c = get_connection(":memory:")
    init_db(c)
    load_sandbox_scenario(c, "scenario_d", "sandbox_store")

    # Merchant uploads only taobao_flash orders and omits monthly_fixed_cost
    st = upsert_store_from_csv(
        c, "real_shop_1", "merchant",
        "store_name,active_channels,monthly_fixed_cost_yuan\n大学路真实测试店,\"offline,meituan,taobao_flash,douyin\",\n",
    )
    import_sku_master_csv(c, "real_shop_1", "sku_id,sku_name,retail_price_yuan,bom_cost_yuan,packaging_cost_yuan\nC003,拿铁,22,4.5,1.2\n")
    import_orders_and_items_csv(
        c, "real_shop_1",
        "external_order_id,biz_date,channel,order_status,consumer_paid_yuan,platform_subsidy_yuan,platform_tech_fee_yuan,merchant_fulfillment_fee_yuan\n"
        "TB-1,2026-11-29,taobao_flash,completed,18,4,1.5,3.5\n",
        "external_order_id,channel,sku_id,qty,unit_price_yuan,unit_bom_cost_yuan_at_order,unit_packaging_cost_yuan_at_order\n"
        "TB-1,taobao_flash,C003,1,22,4.5,1.2\n",
    )

    res = tool_get_store_sales_overview(c, "real_shop_1", st["snapshot_id"], "merchant", "2026-11-23", "2026-11-29")
    assert res["status"] == "partial"
    assert res["data"]["dynamic_break_even_orders"] is None
    assert res["data"]["daily_operating_profit_fen"] is None
    assert "PARTIAL_CHANNELS_ONLY" in res["warnings"]
    assert "monthly_fixed_cost" in res["missing_fields"]

    # Cross-mode query denied
    denied = tool_get_store_sales_overview(c, "real_shop_1", st["snapshot_id"], "sandbox", "2026-11-23", "2026-11-29")
    assert denied["error_code"] == "ACCESS_DENIED"

    # One-click merchant purge removes all records cleanly
    assert purge_store_data(c, "real_shop_1") is True
    assert c.execute("SELECT COUNT(*) FROM orders_fact WHERE store_id='real_shop_1'").fetchone()[0] == 0
