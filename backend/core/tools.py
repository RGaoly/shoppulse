from datetime import date, timedelta
from decimal import Decimal
import sqlite3
import time
from typing import Any, Dict, List, Optional

from .attribution import compute_channel_delta_shares
from .db import get_store
from .finance import (
    compute_daily_operating_profit,
    compute_dynamic_break_even,
    compute_order_profit,
    round_half_up_int,
    simulate_ads_breakeven,
    simulate_bundle_economics,
)


def _envelope(
    status: str,
    store: Optional[dict],
    data: Any = None,
    error_code: Optional[str] = None,
    missing_fields: Optional[List[str]] = None,
    warnings: Optional[List[str]] = None,
    t0: float = 0.0,
) -> Dict[str, Any]:
    return {
        "status": status,
        "error_code": error_code,
        "snapshot_id": store["snapshot_id"] if store else None,
        "data_mode": store["data_mode"] if store else None,
        "data_quality": "complete" if status == "ok" and not missing_fields else ("partial" if status == "partial" else "error"),
        "missing_fields": missing_fields or [],
        "warnings": warnings or [],
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2) if t0 else 0.0,
        "data": data,
    }


def _validate_ctx(
    conn: sqlite3.Connection, store_id: str, snapshot_id: str, data_mode: str, t0: float
):
    store = get_store(conn, store_id, data_mode)
    if not store:
        return None, _envelope("error", None, error_code="ACCESS_DENIED", warnings=["STORE_OR_MODE_MISMATCH"], t0=t0)
    if snapshot_id and store["snapshot_id"] != snapshot_id:
        return None, _envelope("error", store, error_code="SNAPSHOT_EXPIRED", warnings=["SNAPSHOT_MISMATCH"], t0=t0)
    return store, None


def _load_orders_with_items(
    conn: sqlite3.Connection, store_id: str, start_date: str, end_date: str, channel: str = "all",
    sku_id: str = "all",
) -> List[Dict[str, Any]]:
    if channel == "all":
        orders = conn.execute(
            "SELECT * FROM orders_fact WHERE store_id = ? AND biz_date BETWEEN ? AND ?",
            (store_id, start_date, end_date),
        ).fetchall()
    else:
        orders = conn.execute(
            "SELECT * FROM orders_fact WHERE store_id = ? AND channel = ? AND biz_date BETWEEN ? AND ?",
            (store_id, channel, start_date, end_date),
        ).fetchall()

    if not orders:
        return []
    query = """
        SELECT i.* FROM order_items_fact i
        JOIN orders_fact o ON o.order_uid = i.order_uid
        WHERE o.store_id = ? AND o.biz_date BETWEEN ? AND ?
    """
    params = [store_id, start_date, end_date]
    if channel != "all":
        query += " AND o.channel = ?"
        params.append(channel)
    items = conn.execute(query, params).fetchall()
    by_order: Dict[str, List[Dict[str, Any]]] = {}
    for it in items:
        by_order.setdefault(it["order_uid"], []).append(dict(it))

    out = []
    for o in orders:
        od = dict(o)
        od["items"] = by_order.get(od["order_uid"], [])
        if sku_id == "all" or any(item["sku_id"] == sku_id for item in od["items"]):
            out.append(od)
    return out


def _summarize_period(conn: sqlite3.Connection, store: dict, start_date: str, end_date: str, channel: str = "all", sku_id: str = "all") -> Dict[str, Any]:
    orders = _load_orders_with_items(conn, store["store_id"], start_date, end_date, channel, sku_id)
    d1 = date.fromisoformat(start_date)
    d2 = date.fromisoformat(end_date)
    num_days = max(1, (d2 - d1).days + 1)

    completed_orders = 0
    total_rev = 0
    total_profit = 0
    by_channel: Dict[str, Dict[str, int]] = {}
    sub_mix = {"organic": 0, "platform_funded": 0, "merchant_funded": 0}
    distinct_dates = set()

    for o in orders:
        distinct_dates.add(o["biz_date"])
        calc = compute_order_profit(o, o["items"])
        if calc["counted"]:
            completed_orders += 1
            sub_mix[o.get("subsidy_source", "organic")] = sub_mix.get(o.get("subsidy_source", "organic"), 0) + 1
        total_rev += calc["net_revenue_fen"]
        total_profit += calc["order_contribution_profit_pre_ad_fen"]
        ch = o["channel"]
        bucket = by_channel.setdefault(ch, {"orders": 0, "net_revenue_fen": 0, "contribution_profit_fen": 0})
        if calc["counted"]:
            bucket["orders"] += 1
        bucket["net_revenue_fen"] += calc["net_revenue_fen"]
        bucket["contribution_profit_fen"] += calc["order_contribution_profit_pre_ad_fen"]

    # Ad spend from ops_and_traffic_daily
    ad_rows = conn.execute(
        """SELECT channel, SUM(daily_ad_spend_fen) AS ad, COUNT(*) AS days FROM ops_and_traffic_daily
           WHERE store_id = ? AND biz_date BETWEEN ? AND ? AND (? = 'all' OR channel = ?) GROUP BY channel""",
        (store["store_id"], start_date, end_date, channel, channel),
    ).fetchall()
    ad_days = {row["channel"]: row["days"] for row in ad_rows}
    expected_channels = store["active_channels"] if channel == "all" else [channel]
    missing_ad_days = store["data_mode"] == "merchant" and any(
        ad_days.get(name, 0) < num_days for name in expected_channels
    )
    total_ad_fen = sum(row["ad"] for row in ad_rows)

    avg_profit_dec = (Decimal(total_profit) / Decimal(completed_orders)) if completed_orders > 0 else None
    avg_profit_int = round_half_up_int(avg_profit_dec) if avg_profit_dec is not None else None
    margin_rate = round(float(Decimal(total_profit) / Decimal(total_rev)), 4) if total_rev > 0 else None

    imported_channels = set(by_channel.keys())
    active_channels = set(store["active_channels"])
    missing_channels = sorted(active_channels - imported_channels) if channel == "all" else []
    partial_channels = (store["data_mode"] == "merchant" and len(missing_channels) > 0 and channel == "all")

    daily_avg_orders = round(completed_orders / num_days, 2)
    daily_contrib_dec = Decimal(total_profit) / Decimal(num_days)
    daily_ad_dec = Decimal(total_ad_fen) / Decimal(num_days)

    dyn_be, be_warns = compute_dynamic_break_even(
        store["monthly_fixed_cost_fen"],
        store["operating_days_per_month"],
        store["planned_daily_ad_spend_fen"],
        avg_profit_dec,
        partial_channels=partial_channels,
    )
    daily_op_profit, op_warns = compute_daily_operating_profit(
        daily_contrib_dec,
        daily_ad_dec,
        store["monthly_fixed_cost_fen"],
        store["operating_days_per_month"],
        partial_channels=partial_channels,
    )

    warnings = sorted(set(be_warns + op_warns))
    missing_fields = []
    if missing_ad_days:
        missing_fields.append("ad_spend_coverage")
    if store["monthly_fixed_cost_fen"] is None:
        missing_fields.append("monthly_fixed_cost")
    if partial_channels:
        missing_fields.extend([f"channel:{c}" for c in missing_channels])

    channel_summary = {}
    for ch, b in by_channel.items():
        channel_summary[ch] = {
            "orders": b["orders"],
            "net_revenue_fen": b["net_revenue_fen"],
            "contribution_profit_fen": b["contribution_profit_fen"],
            "avg_contribution_profit_fen": round_half_up_int(Decimal(b["contribution_profit_fen"]) / Decimal(b["orders"])) if b["orders"] > 0 else None,
        }

    return {
        "completed_orders": completed_orders,
        "daily_avg_orders": daily_avg_orders,
        "history_days_present": len(distinct_dates),
        "net_revenue_fen": total_rev,
        "total_contribution_profit_fen": total_profit,
        "avg_contribution_profit_fen": avg_profit_int,
        "contribution_margin_rate": margin_rate,
        "total_ad_spend_fen": None if missing_ad_days else total_ad_fen,
        "order_cac_fen": None,
        "daily_operating_profit_fen": None if missing_ad_days else daily_op_profit,
        "baseline_break_even_orders": store["baseline_break_even_orders"],
        "dynamic_break_even_orders": dyn_be,
        "missing_channels": missing_channels,
        "by_channel": channel_summary,
        "order_mix_by_subsidy": sub_mix,
        "warnings": warnings,
        "missing_fields": missing_fields,
    }


def tool_get_store_sales_overview(
    conn: sqlite3.Connection,
    store_id: str,
    snapshot_id: str,
    data_mode: str,
    start_date: str,
    end_date: str,
    compare_to: str = "previous_period",
    channel: str = "all",
    fault_tools: Optional[set] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    store, err = _validate_ctx(conn, store_id, snapshot_id, data_mode, t0)
    if err:
        return err
    if fault_tools and "get_store_sales_overview" in fault_tools:
        return _envelope("error", store, error_code="DATA_SOURCE_TIMEOUT", warnings=["SIMULATED_TIMEOUT"], t0=t0)

    curr = _summarize_period(conn, store, start_date, end_date, channel)
    d1, d2 = date.fromisoformat(start_date), date.fromisoformat(end_date)
    span = (d2 - d1).days + 1
    if compare_to == "previous_period":
        prev_start, prev_end = d1 - timedelta(days=span), d1 - timedelta(days=1)
    elif compare_to == "last_week_same_days":
        prev_start, prev_end = d1 - timedelta(days=7), d2 - timedelta(days=7)
    else:
        return _envelope("error", store, error_code="INVALID_PARAMETER", t0=t0)
    prev_start, prev_end = prev_start.isoformat(), prev_end.isoformat()
    prev = _summarize_period(conn, store, prev_start, prev_end, channel)

    delta_orders = curr["completed_orders"] - prev["completed_orders"]
    delta_orders_pct = round(delta_orders / prev["completed_orders"], 4) if prev["completed_orders"] > 0 else None
    delta_rev = curr["net_revenue_fen"] - prev["net_revenue_fen"]
    delta_rev_pct = round(delta_rev / prev["net_revenue_fen"], 4) if prev["net_revenue_fen"] > 0 else None

    data = {
        **curr,
        "compare_period": {"start_date": prev_start, "end_date": prev_end, "completed_orders": prev["completed_orders"], "net_revenue_fen": prev["net_revenue_fen"]},
        "delta_vs_compare": {
            "orders_delta": delta_orders,
            "orders_delta_pct": delta_orders_pct,
            "net_revenue_delta_fen": delta_rev,
            "net_revenue_delta_pct": delta_rev_pct,
        },
    }
    status = "partial" if curr["missing_fields"] or curr["history_days_present"] < 3 else "ok"
    return _envelope(status, store, data=data, missing_fields=curr["missing_fields"], warnings=curr["warnings"], t0=t0)


def tool_get_channel_and_ops_breakdown(
    conn: sqlite3.Connection,
    store_id: str,
    snapshot_id: str,
    data_mode: str,
    start_date: str,
    end_date: str,
    dimension: str = "all",
    fault_tools: Optional[set] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    store, err = _validate_ctx(conn, store_id, snapshot_id, data_mode, t0)
    if err:
        return err
    if fault_tools and "get_channel_and_ops_breakdown" in fault_tools:
        return _envelope("error", store, error_code="DATA_SOURCE_TIMEOUT", warnings=["OPS_API_TIMEOUT"], t0=t0)
    if dimension not in {"all", "channel_funnel", "sku_matrix", "ops_inventory"}:
        return _envelope("error", store, error_code="INVALID_PARAMETER", t0=t0)

    d1, d2 = date.fromisoformat(start_date), date.fromisoformat(end_date)
    span = (d2 - d1).days + 1
    prev_end = (d1 - timedelta(days=1)).isoformat()
    prev_start = (d1 - timedelta(days=span)).isoformat()

    curr = _summarize_period(conn, store, start_date, end_date, "all")
    prev = _summarize_period(conn, store, prev_start, prev_end, "all")

    all_chs = sorted(set(curr["by_channel"].keys()) | set(prev["by_channel"].keys()))
    deltas = {
        ch: curr["by_channel"].get(ch, {}).get("orders", 0) - prev["by_channel"].get(ch, {}).get("orders", 0)
        for ch in all_chs
    }
    shares = compute_channel_delta_shares(deltas)

    # Ops metrics from orders_fact & ops_and_traffic_daily
    orders = _load_orders_with_items(conn, store_id, start_date, end_date, "all")
    preps = [o["prep_minutes"] for o in orders if o.get("prep_minutes") is not None]
    on_times = [o["is_on_time"] for o in orders if o.get("is_on_time") is not None]

    ops_rows = conn.execute(
        "SELECT * FROM ops_and_traffic_daily WHERE store_id = ? AND biz_date BETWEEN ? AND ?",
        (store_id, start_date, end_date),
    ).fetchall()

    stock_statuses = [r["stock_status"] for r in ops_rows if r["stock_status"]]
    stock_status = (
        "out_of_stock" if "out_of_stock" in stock_statuses else
        ("below_reorder" if "below_reorder" in stock_statuses else ("normal" if stock_statuses else None))
    )
    bad_cnt = sum(r["bad_reviews_count"] or 0 for r in ops_rows)
    bad_sample = sum(r["bad_review_sample_size"] or 0 for r in ops_rows)
    bad_rate = round(bad_cnt / bad_sample, 4) if bad_sample > 0 else None

    unavail_skus = [
        r["sku_id"] for r in conn.execute(
            "SELECT sku_id FROM sku_master WHERE store_id = ? AND availability_status = 'unavailable'",
            (store_id,),
        ).fetchall()
    ]

    # Menu engineering (sales volume & contribution)
    sku_stats: Dict[str, Dict[str, int]] = {}
    for o in orders:
        if o["order_status"] != "completed":
            continue
        for it in o["items"]:
            b = sku_stats.setdefault(it["sku_id"], {"qty": 0, "gross_margin_fen": 0})
            b["qty"] += it["qty"]
            b["gross_margin_fen"] += (it["unit_price_fen"] - it["unit_bom_cost_fen_at_order"] - it["unit_packaging_cost_fen_at_order"]) * it["qty"]

    data = {
        "channel_funnel": {
            ch: {
                **(curr["by_channel"].get(ch, {"orders": 0, "net_revenue_fen": 0, "contribution_profit_fen": 0, "avg_contribution_profit_fen": None})),
                **shares[ch],
            }
            for ch in all_chs
        },
        "sku_matrix": sku_stats,
        "ops_inventory": {
            "avg_prep_minutes": round(sum(preps) / len(preps), 2) if preps else None,
            "prep_sample_size": len(preps),
            "on_time_rate": round(sum(on_times) / len(on_times), 4) if on_times else None,
            "on_time_sample_size": len(on_times),
            "bad_review_rate": bad_rate,
            "bad_review_sample_size": bad_sample,
            "stock_status": stock_status,
            "unavailable_skus": unavail_skus,
        },
    }
    if dimension != "all":
        data = {dimension: data[dimension]}
    missing = []
    if "ops_inventory" in data and data["ops_inventory"]["avg_prep_minutes"] is None:
        missing.append("avg_prep_minutes")
    if "ops_inventory" in data and data["ops_inventory"]["stock_status"] is None:
        missing.append("stock_status")
    return _envelope("partial" if missing else "ok", store, data=data, missing_fields=missing, t0=t0)


def tool_get_douyin_local_funnel(
    conn: sqlite3.Connection,
    store_id: str,
    snapshot_id: str,
    data_mode: str,
    start_date: str,
    end_date: str,
    sku_id: str = "all",
    fault_tools: Optional[set] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    store, err = _validate_ctx(conn, store_id, snapshot_id, data_mode, t0)
    if err:
        return err
    if fault_tools and "get_douyin_local_funnel" in fault_tools:
        return _envelope("error", store, error_code="DATA_SOURCE_TIMEOUT", t0=t0)

    if sku_id != "all":
        sku = conn.execute("SELECT 1 FROM sku_master WHERE store_id=? AND sku_id=?", (store_id, sku_id)).fetchone()
        if not sku:
            return _envelope("error", store, error_code="SKU_MAPPING_CONFLICT", t0=t0)
        sales = _summarize_period(conn, store, start_date, end_date, "douyin", sku_id)
        data = {
            "order_scope": "orders_containing_sku",
            "completed_orders": sales["completed_orders"],
            "avg_redeemed_revenue_fen": round_half_up_int(Decimal(sales["net_revenue_fen"]) / sales["completed_orders"])
            if sales["completed_orders"] else None,
            "redeemed_contribution_profit_pre_ad_fen": sales["avg_contribution_profit_fen"],
        }
        return _envelope("partial", store, data=data, missing_fields=["sku_level_funnel"],
                         warnings=["PLATFORM_FUNNEL_IS_CHANNEL_LEVEL"], t0=t0)

    d1, d2 = date.fromisoformat(start_date), date.fromisoformat(end_date)
    span = (d2 - d1).days + 1
    prev_end = (d1 - timedelta(days=1)).isoformat()
    prev_start = (d1 - timedelta(days=span)).isoformat()

    rows = conn.execute(
        "SELECT * FROM ops_and_traffic_daily WHERE store_id = ? AND channel = 'douyin' AND biz_date BETWEEN ? AND ?",
        (store_id, start_date, end_date),
    ).fetchall()
    prev_rows = conn.execute(
        "SELECT * FROM ops_and_traffic_daily WHERE store_id = ? AND channel = 'douyin' AND biz_date BETWEEN ? AND ?",
        (store_id, prev_start, prev_end),
    ).fetchall()

    if not rows:
        return _envelope("partial", store, data=None, missing_fields=["douyin_funnel_daily"], warnings=["NO_DOUYIN_DATA"], t0=t0)

    imp = sum(r["impressions"] or 0 for r in rows)
    prev_imp = sum(r["impressions"] or 0 for r in prev_rows)
    vis = sum(r["visits"] or 0 for r in rows)
    sold = sum(r["vouchers_sold"] or 0 for r in rows)
    red = sum(r["vouchers_redeemed"] or 0 for r in rows)

    dy_curr = _summarize_period(conn, store, start_date, end_date, "douyin")
    redemption_rate = round(red / sold, 4) if sold > 0 else None
    imp_delta_pct = round((imp - prev_imp) / prev_imp, 4) if prev_imp > 0 else None

    data = {
        "impressions": imp,
        "impressions_delta_pct": imp_delta_pct,
        "visits": vis,
        "click_rate": round(vis / imp, 4) if imp > 0 else None,
        "vouchers_sold": sold,
        "vouchers_redeemed": red,
        "redemption_rate": redemption_rate,
        "avg_redeemed_revenue_fen": round_half_up_int(Decimal(dy_curr["net_revenue_fen"]) / Decimal(dy_curr["completed_orders"])) if dy_curr["completed_orders"] > 0 else None,
        "redeemed_contribution_profit_pre_ad_fen": dy_curr["avg_contribution_profit_fen"],
        "organic_video_validated": bool(redemption_rate is not None and redemption_rate >= 0.50),
    }
    return _envelope("ok", store, data=data, t0=t0)


def tool_get_campus_and_market_context(
    conn: sqlite3.Connection,
    store_id: str,
    snapshot_id: str,
    data_mode: str,
    start_date: str,
    end_date: str,
    fault_tools: Optional[set] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    store, err = _validate_ctx(conn, store_id, snapshot_id, data_mode, t0)
    if err:
        return err
    if fault_tools and "get_campus_and_market_context" in fault_tools:
        return _envelope("error", store, error_code="DATA_SOURCE_TIMEOUT", t0=t0)

    row = conn.execute(
        "SELECT campus_calendar, weather, AVG(pedestrian_index) AS ped FROM ops_and_traffic_daily WHERE store_id = ? AND biz_date BETWEEN ? AND ? GROUP BY campus_calendar, weather LIMIT 1",
        (store_id, start_date, end_date),
    ).fetchone()
    if not row or (row["campus_calendar"] is None and row["weather"] is None):
        return _envelope("partial", store, data={"is_simulated_context": data_mode == "sandbox"}, missing_fields=["campus_context"], t0=t0)

    data = {
        "campus_calendar": row["campus_calendar"],
        "weather": row["weather"],
        "pedestrian_index": round(row["ped"]) if row["ped"] is not None else None,
        "competitor_events": ["周边 500m 连锁咖啡推 9.9 元美式券（参考信息）"] if store["data_mode"] == "sandbox" else [],
        "is_simulated_context": store["data_mode"] != "merchant",
    }
    return _envelope("ok", store, data=data, t0=t0)


def tool_simulate_pricing_and_ads_plan(
    conn: sqlite3.Connection,
    store_id: str,
    snapshot_id: str,
    data_mode: str,
    mode: str,
    channel: str,
    sub_intent: str = "breakeven_calc",
    items: Optional[List[Dict[str, Any]]] = None,
    proposed_price_fen: Optional[int] = None,
    merchant_discount_fen: int = 0,
    platform_subsidy_fen: int = 0,
    platform_tech_fee_rate: float = 0.08,
    merchant_fulfillment_fee_fen: int = 0,
    order_packaging_fen: int = 120,
    budget_fen: int = 30000,
    estimated_attributed_redemptions: Optional[int] = 80,
    avg_contribution_profit_pre_ad_fen: Optional[int] = None,
    avg_redeemed_revenue_fen: Optional[int] = None,
    incremental_ratio: Optional[float] = None,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    store, err = _validate_ctx(conn, store_id, snapshot_id, data_mode, t0)
    if err:
        return err

    if mode in ("bundle_calc", "promo_sim"):
        if not items or proposed_price_fen is None:
            return _envelope("error", store, error_code="INVALID_PARAMETER", warnings=["ITEMS_OR_PRICE_MISSING"], t0=t0)
        enriched = []
        for it in items:
            row = conn.execute(
                "SELECT * FROM sku_master WHERE store_id = ? AND sku_id = ?",
                (store_id, it["sku_id"]),
            ).fetchone()
            if row:
                enriched.append({
                    "sku_id": row["sku_id"],
                    "sku_name": row["sku_name"],
                    "qty": int(it.get("qty", 1)),
                    "retail_price_fen": row["retail_price_fen"],
                    "bom_cost_fen": row["current_bom_cost_fen"],
                    "packaging_cost_fen": row["current_packaging_cost_fen"],
                    "availability_status": row["availability_status"],
                })
            else:
                return _envelope("error", store, error_code="SKU_MAPPING_CONFLICT", warnings=["UNKNOWN_SKU"], t0=t0)
        sim = simulate_bundle_economics(
            enriched,
            proposed_price_fen=proposed_price_fen,
            merchant_discount_fen=merchant_discount_fen,
            platform_subsidy_fen=platform_subsidy_fen,
            platform_tech_fee_rate=platform_tech_fee_rate,
            merchant_fulfillment_fee_fen=merchant_fulfillment_fee_fen,
            order_packaging_fen=order_packaging_fen,
        )
        sim["items"] = enriched
        sim["channel"] = channel
        return _envelope("ok", store, data=sim, t0=t0)

    if mode == "ads_breakeven":
        # Respect Bug 04/06: merchant mode defaults incremental_ratio to None unless user explicitly supplies it
        eff_ratio = incremental_ratio
        if eff_ratio is None and data_mode == "sandbox" and sub_intent == "scenario_sim":
            eff_ratio = 0.70
        sim = simulate_ads_breakeven(
            budget_fen=budget_fen,
            avg_contribution_profit_pre_ad_fen=avg_contribution_profit_pre_ad_fen,
            estimated_attributed_redemptions=estimated_attributed_redemptions,
            avg_redeemed_revenue_fen=avg_redeemed_revenue_fen,
            incremental_ratio=eff_ratio,
        )
        sim["sub_intent"] = sub_intent
        return _envelope("ok", store, data=sim, t0=t0)

    return _envelope("error", store, error_code="INVALID_PARAMETER", warnings=["UNKNOWN_SIM_MODE"], t0=t0)
