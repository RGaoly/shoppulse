from decimal import Decimal
import pytest

from backend.core.finance import (
    allocate_fee_largest_remainder,
    compute_daily_operating_profit,
    compute_dynamic_break_even,
    compute_order_profit,
    simulate_ads_breakeven,
    simulate_bundle_economics,
)


def test_tc_fin_001_platform_subsidy_profit():
    order = {
        "order_status": "completed",
        "consumer_paid_fen": 1800,
        "merchant_received_platform_subsidy_fen": 400,
        "refund_fen": 0,
        "subsidy_clawback_fen": 0,
        "platform_tech_fee_fen": 150,
        "merchant_fulfillment_fee_fen": 350,
        "order_level_packaging_fen": 0,
        "other_order_var_cost_fen": 0,
        "is_made_before_refund": 0,
    }
    items = [{"qty": 1, "unit_bom_cost_fen_at_order": 500, "unit_packaging_cost_fen_at_order": 100}]
    res = compute_order_profit(order, items)
    assert res["net_revenue_fen"] == 2200
    assert res["order_contribution_profit_pre_ad_fen"] == 1100


def test_unredeemed_voucher_excluded():
    order = {"order_status": "unredeemed_voucher", "consumer_paid_fen": 1990}
    res = compute_order_profit(order, [])
    assert res["counted"] is False
    assert res["net_revenue_fen"] == 0
    assert res["order_contribution_profit_pre_ad_fen"] == 0


def test_refunded_but_made_retains_cogs():
    order = {
        "order_status": "refunded",
        "consumer_paid_fen": 2200,
        "refund_fen": 2200,
        "is_made_before_refund": 1,
        "order_level_packaging_fen": 100,
    }
    items = [{"qty": 1, "unit_bom_cost_fen_at_order": 450, "unit_packaging_cost_fen_at_order": 120}]
    res = compute_order_profit(order, items)
    assert res["net_revenue_fen"] == 0
    assert res["direct_cogs_fen"] == 670
    assert res["order_contribution_profit_pre_ad_fen"] == -670


def test_tc_fin_002_largest_remainder_no_negative_and_exact_sum():
    items = [
        {"sku_id": "A", "unit_price_fen": 1000, "qty": 1},
        {"sku_id": "B", "unit_price_fen": 1000, "qty": 1},
        {"sku_id": "C", "unit_price_fen": 1000, "qty": 1},
        {"sku_id": "D", "unit_price_fen": 1000, "qty": 1},
    ]
    alloc = allocate_fee_largest_remainder(2, items)
    assert alloc == [1, 1, 0, 0]
    assert all(x >= 0 for x in alloc)
    assert sum(alloc) == 2

    # Zero-price complimentary order allocates by qty
    zero_items = [
        {"sku_id": "X", "unit_price_fen": 0, "qty": 1},
        {"sku_id": "Y", "unit_price_fen": 0, "qty": 2},
    ]
    alloc_z = allocate_fee_largest_remainder(100, zero_items)
    assert sum(alloc_z) == 100
    assert alloc_z == [33, 67]


def test_dynamic_break_even_and_scenario_d_exact_loss():
    # Healthy baseline
    be_base, w1 = compute_dynamic_break_even(3800000, 30, 0, Decimal("1083"))
    assert be_base == 117
    assert w1 == []

    # Subsidy trap (avg profit drops to ¥3.80 -> break-even jumps to 334, daily loss = -63967 fen)
    be_trap, _ = compute_dynamic_break_even(3800000, 30, 0, Decimal("380"))
    assert be_trap == 334
    loss_fen, _ = compute_daily_operating_profit(Decimal(165 * 380), Decimal(0), 3800000, 30)
    assert loss_fen == -63967

    # Partial channel guard
    be_partial, wp = compute_dynamic_break_even(3800000, 30, 0, Decimal("1000"), partial_channels=True)
    assert be_partial is None
    assert "PARTIAL_CHANNELS_ONLY" in wp


def test_ads_breakeven_dual_ratios():
    res = simulate_ads_breakeven(30000, 920, 80, 2200, incremental_ratio=None)
    assert res["breakeven_incremental_redemptions"] == 33
    assert res["theoretical_breakeven_incremental_ratio"] == 0.4076
    assert res["integer_breakeven_order_ratio"] == 0.4125
    assert res["net_incremental_profit_fen"] is None


def test_bundle_economics_calculation():
    items = [
        {"sku_id": "C001", "qty": 1, "retail_price_fen": 1600, "bom_cost_fen": 250, "packaging_cost_fen": 0},
        {"sku_id": "B001", "qty": 1, "retail_price_fen": 1200, "bom_cost_fen": 350, "packaging_cost_fen": 0},
    ]
    res = simulate_bundle_economics(
        items, proposed_price_fen=2590, merchant_discount_fen=300,
        platform_subsidy_fen=0, platform_tech_fee_rate=0.08,
        merchant_fulfillment_fee_fen=300, order_packaging_fen=120,
    )
    assert res["net_revenue_fen"] == 2290
    assert res["contribution_profit_pre_ad_fen"] == 1087
