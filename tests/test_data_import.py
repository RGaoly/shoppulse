import pytest

from backend.core.db import get_connection, init_db
from backend.core.importer import (
    ImportValidationError,
    import_orders_and_items_csv,
    import_sku_master_csv,
    upsert_store_from_csv,
)


def _fresh_conn():
    c = get_connection(":memory:")
    init_db(c)
    return c


def test_pii_columns_rejected():
    c = _fresh_conn()
    bad_csv = "store_name,active_channels,phone\n测试店,offline,13800138000\n"
    with pytest.raises(ImportValidationError) as exc:
        upsert_store_from_csv(c, "m1", "merchant", bad_csv)
    assert exc.value.code == "PII_DETECTED"


def test_multi_sku_order_and_duplicate_upload_dedup():
    c = _fresh_conn()
    upsert_store_from_csv(c, "m1", "merchant", "store_name,active_channels,monthly_fixed_cost_yuan\n测试店,\"offline,meituan\",38000\n")
    import_sku_master_csv(c, "m1", "sku_id,sku_name,retail_price_yuan,bom_cost_yuan,packaging_cost_yuan\nC001,冰美式,14,2.5,1\nB001,可颂,14,3.5,0.8\n")
    orders_csv = (
        "external_order_id,biz_date,channel,order_status,consumer_paid_yuan,platform_tech_fee_yuan,merchant_fulfillment_fee_yuan\n"
        "A001,2026-11-29,meituan,completed,26,2,3\n"
    )
    items_csv = (
        "external_order_id,channel,sku_id,qty,unit_price_yuan,unit_bom_cost_yuan_at_order,unit_packaging_cost_yuan_at_order\n"
        "A001,meituan,C001,1,14,2.5,1.0\n"
        "A001,meituan,B001,1,14,3.5,0.8\n"
    )
    res1 = import_orders_and_items_csv(c, "m1", orders_csv, items_csv)
    assert res1["imported_orders"] == 1
    assert res1["imported_items"] == 2

    # Re-uploading same file must dedupe without double counting
    res2 = import_orders_and_items_csv(c, "m1", orders_csv, items_csv)
    assert res2["imported_orders"] == 0
    assert res2["deduped_orders"] == 1
    assert c.execute("SELECT COUNT(*) FROM orders_fact WHERE store_id='m1'").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM order_items_fact WHERE store_id='m1'").fetchone()[0] == 2


def test_historical_cost_snapshot_preserved_when_sku_updated():
    c = _fresh_conn()
    upsert_store_from_csv(c, "m1", "merchant", "store_name,active_channels\n测试店,offline\n")
    import_sku_master_csv(c, "m1", "sku_id,sku_name,retail_price_yuan,bom_cost_yuan,packaging_cost_yuan\nC003,拿铁,22,5.0,1.0\n")
    orders_csv = "external_order_id,biz_date,channel,order_status,consumer_paid_yuan\nO1,2026-11-15,offline,completed,22\n"
    items_csv = "external_order_id,channel,sku_id,qty,unit_price_yuan,unit_bom_cost_yuan_at_order,unit_packaging_cost_yuan_at_order\nO1,offline,C003,1,22,5.0,1.0\n"
    import_orders_and_items_csv(c, "m1", orders_csv, items_csv)

    # Milk price rises in Dec -> update sku_master to 7.0
    import_sku_master_csv(c, "m1", "sku_id,sku_name,retail_price_yuan,bom_cost_yuan,packaging_cost_yuan\nC003,拿铁,22,7.0,1.0\n")
    row = c.execute("SELECT unit_bom_cost_fen_at_order FROM order_items_fact WHERE store_id='m1'").fetchone()
    assert row["unit_bom_cost_fen_at_order"] == 500  # November historical cost untouched!
