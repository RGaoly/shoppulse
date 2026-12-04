from decimal import Decimal, ROUND_HALF_UP, getcontext
import math
from typing import Any, Dict, List, Optional, Tuple

getcontext().prec = 28


def yuan_to_fen(val: Any) -> Optional[int]:
    if val is None or str(val).strip() == "":
        return None
    d = Decimal(str(val).strip()) * Decimal("100")
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def round_half_up_int(val: Decimal) -> int:
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def allocate_fee_largest_remainder(total_fee_fen: int, items: List[Dict[str, Any]]) -> List[int]:
    """Allocate order-level fee across SKU items via Largest Remainder Method.

    - Normal orders allocate proportionally to line total price (unit_price_fen * qty).
    - If total price == 0 (e.g. complimentary order), allocate proportionally to qty.
    - Guarantees non-negative integers and exact sum == total_fee_fen.
    """
    if not items or total_fee_fen <= 0:
        return [0 for _ in items]

    price_weights = [Decimal(int(it["unit_price_fen"]) * int(it["qty"])) for it in items]
    total_weight = sum(price_weights)
    if total_weight == 0:
        weights = [Decimal(int(it["qty"])) for it in items]
        total_weight = sum(weights)
    else:
        weights = price_weights

    if total_weight == 0:
        return [0 for _ in items]

    exact = [Decimal(total_fee_fen) * w / total_weight for w in weights]
    floored = [int(math.floor(e)) for e in exact]
    remainder = total_fee_fen - sum(floored)

    remainders = [
        (idx, exact[idx] - Decimal(floored[idx]), str(items[idx].get("sku_id", "")))
        for idx in range(len(items))
    ]
    # Sort descending by fractional remainder, then ascending by sku_id for determinism
    remainders.sort(key=lambda x: (-x[1], x[2], x[0]))

    result = list(floored)
    for i in range(remainder):
        result[remainders[i][0]] += 1
    return result


def compute_order_profit(order: Dict[str, Any], items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Compute deterministic order-level revenue, direct COGS, and pre-ad contribution profit (fen)."""
    status = order["order_status"]
    if status == "unredeemed_voucher":
        return {
            "counted": False,
            "net_revenue_fen": 0,
            "direct_cogs_fen": 0,
            "order_contribution_profit_pre_ad_fen": 0,
        }

    net_revenue_fen = (
        int(order.get("consumer_paid_fen", 0))
        + int(order.get("merchant_received_platform_subsidy_fen", 0))
        - int(order.get("refund_fen", 0))
        - int(order.get("subsidy_clawback_fen", 0))
    )

    item_bom = sum(int(it["unit_bom_cost_fen_at_order"]) * int(it["qty"]) for it in items)
    item_pkg = sum(int(it["unit_packaging_cost_fen_at_order"]) * int(it["qty"]) for it in items)
    order_pkg = int(order.get("order_level_packaging_fen", 0))

    if status == "refunded" and not bool(order.get("is_made_before_refund", 0)):
        direct_cogs_fen = 0
    else:
        direct_cogs_fen = item_bom + item_pkg + order_pkg

    tech_fee = int(order.get("platform_tech_fee_fen", 0))
    fulfill_fee = int(order.get("merchant_fulfillment_fee_fen", 0))
    other_var = int(order.get("other_order_var_cost_fen", 0))

    contribution_profit = net_revenue_fen - direct_cogs_fen - tech_fee - fulfill_fee - other_var
    return {
        "counted": status == "completed",
        "net_revenue_fen": net_revenue_fen,
        "direct_cogs_fen": direct_cogs_fen,
        "order_contribution_profit_pre_ad_fen": contribution_profit,
    }


def compute_dynamic_break_even(
    monthly_fixed_cost_fen: Optional[int],
    operating_days_per_month: int,
    planned_daily_ad_spend_fen: int,
    avg_contribution_profit_fen: Optional[Decimal],
    partial_channels: bool = False,
) -> Tuple[Optional[int], List[str]]:
    warnings: List[str] = []
    if partial_channels:
        warnings.append("PARTIAL_CHANNELS_ONLY")
        return None, warnings
    if monthly_fixed_cost_fen is None:
        warnings.append("FIXED_COST_MISSING")
        return None, warnings
    if avg_contribution_profit_fen is None:
        warnings.append("NO_COMPLETED_ORDERS")
        return None, warnings
    if avg_contribution_profit_fen <= 0:
        warnings.append("UNPROFITABLE_UNIT_ECONOMICS")
        return None, warnings

    daily_fixed = Decimal(monthly_fixed_cost_fen) / Decimal(operating_days_per_month)
    numerator = daily_fixed + Decimal(planned_daily_ad_spend_fen)
    be_orders = int(math.ceil(numerator / avg_contribution_profit_fen))
    return be_orders, warnings


def compute_daily_operating_profit(
    daily_contribution_profit_fen: Decimal,
    daily_ad_spend_fen: Decimal,
    monthly_fixed_cost_fen: Optional[int],
    operating_days_per_month: int,
    partial_channels: bool = False,
) -> Tuple[Optional[int], List[str]]:
    warnings: List[str] = []
    if partial_channels:
        warnings.append("PARTIAL_CHANNELS_ONLY")
        return None, warnings
    if monthly_fixed_cost_fen is None:
        warnings.append("FIXED_COST_MISSING")
        return None, warnings

    daily_fixed = Decimal(monthly_fixed_cost_fen) / Decimal(operating_days_per_month)
    profit = daily_contribution_profit_fen - daily_ad_spend_fen - daily_fixed
    return round_half_up_int(profit), warnings


def simulate_bundle_economics(
    items: List[Dict[str, Any]],
    proposed_price_fen: int,
    merchant_discount_fen: int = 0,
    platform_subsidy_fen: int = 0,
    platform_tech_fee_rate: float = 0.08,
    merchant_fulfillment_fee_fen: int = 0,
    order_packaging_fen: int = 120,
) -> Dict[str, Any]:
    retail_sum_fen = sum(int(it["retail_price_fen"]) * int(it["qty"]) for it in items)
    bom_cost_fen = sum(int(it["bom_cost_fen"]) * int(it["qty"]) for it in items)
    item_pkg_fen = sum(int(it.get("packaging_cost_fen", 0)) * int(it["qty"]) for it in items)
    total_pkg_fen = item_pkg_fen + int(order_packaging_fen)

    consumer_paid_fen = max(0, int(proposed_price_fen) - int(merchant_discount_fen))
    net_revenue_fen = consumer_paid_fen + int(platform_subsidy_fen)
    tech_fee_fen = round_half_up_int(Decimal(net_revenue_fen) * Decimal(str(platform_tech_fee_rate)))
    contribution_profit_fen = (
        net_revenue_fen - bom_cost_fen - total_pkg_fen - tech_fee_fen - int(merchant_fulfillment_fee_fen)
    )
    margin_rate = (
        float(Decimal(contribution_profit_fen) / Decimal(net_revenue_fen))
        if net_revenue_fen > 0
        else None
    )
    return {
        "retail_sum_fen": retail_sum_fen,
        "consumer_paid_fen": consumer_paid_fen,
        "net_revenue_fen": net_revenue_fen,
        "bom_cost_fen": bom_cost_fen,
        "packaging_fen": total_pkg_fen,
        "order_packaging_fen": int(order_packaging_fen),
        "item_packaging_fen": item_pkg_fen,
        "tech_fee_fen": tech_fee_fen,
        "fulfillment_fee_fen": int(merchant_fulfillment_fee_fen),
        "contribution_profit_pre_ad_fen": contribution_profit_fen,
        "margin_rate": round(margin_rate, 4) if margin_rate is not None else None,
    }


def simulate_ads_breakeven(
    budget_fen: int,
    avg_contribution_profit_pre_ad_fen: Optional[int],
    estimated_attributed_redemptions: Optional[int],
    avg_redeemed_revenue_fen: Optional[int] = None,
    incremental_ratio: Optional[float] = None,
) -> Dict[str, Any]:
    """Dual-definition ads breakeven & sensitivity simulator (PRD v1.6 Bug 01 & 06 fix)."""
    if budget_fen < 0 or avg_contribution_profit_pre_ad_fen is None or avg_contribution_profit_pre_ad_fen <= 0:
        return {
            "budget_fen": budget_fen,
            "breakeven_incremental_redemptions": None,
            "theoretical_breakeven_incremental_ratio": None,
            "integer_breakeven_order_ratio": None,
            "attributed_revenue_multiple": None,
            "expected_incremental_redemptions": None,
            "net_incremental_profit_fen": None,
            "sensitivity": None,
            "note": "单笔核销贡献利润非正或缺失，无法回本",
        }

    b_dec = Decimal(budget_fen)
    p_dec = Decimal(avg_contribution_profit_pre_ad_fen)
    be_orders = int(math.ceil(b_dec / p_dec))

    theoretical_ratio = None
    integer_ratio = None
    attr_multiple = None
    if estimated_attributed_redemptions and estimated_attributed_redemptions > 0:
        r_dec = Decimal(estimated_attributed_redemptions)
        theoretical_ratio = round(float(b_dec / (r_dec * p_dec)), 4)
        integer_ratio = round(float(Decimal(be_orders) / r_dec), 4)
        if avg_redeemed_revenue_fen and b_dec:
            attr_multiple = round(float((r_dec * Decimal(avg_redeemed_revenue_fen)) / b_dec), 2)

    expected_inc = None
    net_profit = None
    sensitivity = None
    if incremental_ratio is not None and estimated_attributed_redemptions is not None:
        inc_dec = Decimal(str(incremental_ratio))
        r_dec = Decimal(estimated_attributed_redemptions)
        expected_inc = round(float(r_dec * inc_dec), 2)
        net_profit = round_half_up_int(r_dec * inc_dec * p_dec - b_dec)

        pess_ratio = max(Decimal("0"), inc_dec - Decimal("0.25"))
        opt_ratio = min(Decimal("1.0"), inc_dec + Decimal("0.20"))
        sensitivity = {
            "pessimistic_ratio": float(pess_ratio),
            "pessimistic_net_profit_fen": round_half_up_int(r_dec * pess_ratio * p_dec - b_dec),
            "base_ratio": float(inc_dec),
            "base_net_profit_fen": net_profit,
            "optimistic_ratio": float(opt_ratio),
            "optimistic_net_profit_fen": round_half_up_int(r_dec * opt_ratio * p_dec - b_dec),
        }

    return {
        "budget_fen": budget_fen,
        "avg_contribution_profit_pre_ad_fen": avg_contribution_profit_pre_ad_fen,
        "estimated_attributed_redemptions": estimated_attributed_redemptions,
        "breakeven_incremental_redemptions": be_orders,
        "theoretical_breakeven_incremental_ratio": theoretical_ratio,
        "integer_breakeven_order_ratio": integer_ratio,
        "attributed_revenue_multiple": attr_multiple,
        "expected_incremental_redemptions": expected_inc,
        "net_incremental_profit_fen": net_profit,
        "sensitivity": sensitivity,
        "note": "归因收入倍数不等同于平台官方 ROI2；真实模式默认不假设增量率，以保本新增核销单量为核心依据",
    }
