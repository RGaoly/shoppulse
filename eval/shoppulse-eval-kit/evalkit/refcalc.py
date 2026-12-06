"""独立参考计算器（黄金答案来源）。

依据 ShopPulse PRD v1.6 第 2 章口径「从规格重新实现」，不 import 被测项目任何代码：
  - 金额一律整数分；中间量用 Decimal，末端 ROUND_HALF_UP；保本单量 ceil。
  - 订单级费用按最大余数法分摊。
  - 部分渠道保护 / 缺固定成本时全店利润与保本线为 null。
  - R001-R011 规则与聚合优先级：合规 > 硬熔断 > UNKNOWN > RESTRICT > WARN > PASS。
被测项目若与本文件结果不一致，以 PRD 为准裁决；禁止为了通过评测修改本文件。
"""
from __future__ import annotations

import csv
import io
import math
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, getcontext
from pathlib import Path
from typing import Any, Dict, List, Optional

getcontext().prec = 40
CHANNELS = ("offline", "meituan", "taobao_flash", "douyin")
FILES = ("store_profile", "sku_master", "orders", "order_items", "ops_traffic_daily")


def fen(v: Any) -> Optional[int]:
    if v is None or str(v).strip() == "":
        return None
    return int((Decimal(str(v).strip()) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def rhu(d: Decimal) -> int:
    return int(d.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _rows(text: str) -> List[Dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))


def _int(v: Any) -> Optional[int]:
    return None if v is None or str(v).strip() == "" else int(float(v))


# ----------------------------------------------------------------------------- 数据集解析
def parse_dataset(files: Dict[str, str]) -> Dict[str, Any]:
    """files: {表名: CSV 文本}，表结构即 ShopPulse L1 五表模板。"""
    sp = _rows(files["store_profile"])[0]
    store = {
        "store_name": sp["store_name"],
        "active_channels": [c.strip() for c in sp["active_channels"].split(",") if c.strip()],
        "monthly_fixed_cost_fen": fen(sp.get("monthly_fixed_cost_yuan")),
        "operating_days_per_month": int(sp.get("operating_days_per_month") or 30),
        "planned_daily_ad_spend_fen": fen(sp.get("planned_daily_ad_spend_yuan")) or 0,
    }
    skus = {
        r["sku_id"]: {
            "sku_id": r["sku_id"], "sku_name": r["sku_name"],
            "retail_price_fen": fen(r["retail_price_yuan"]), "bom_cost_fen": fen(r["bom_cost_yuan"]),
            "packaging_cost_fen": fen(r["packaging_cost_yuan"]), "merch_role": r.get("merch_role") or "core",
            "availability_status": r.get("availability_status") or "unknown",
        }
        for r in _rows(files["sku_master"])
    }
    items: Dict[tuple, List[Dict[str, Any]]] = {}
    for r in _rows(files.get("order_items", "")):
        items.setdefault((r["channel"], r["external_order_id"]), []).append({
            "sku_id": r["sku_id"], "qty": int(r["qty"]), "unit_price_fen": fen(r["unit_price_yuan"]),
            "unit_bom_cost_fen": fen(r["unit_bom_cost_yuan_at_order"]),
            "unit_packaging_cost_fen": fen(r["unit_packaging_cost_yuan_at_order"]),
        })
    orders = []
    for r in _rows(files.get("orders", "")):
        orders.append({
            "id": r["external_order_id"], "biz_date": r["biz_date"], "channel": r["channel"],
            "status": r["order_status"], "paid": fen(r["consumer_paid_yuan"]) or 0,
            "platform_subsidy": fen(r.get("platform_subsidy_yuan")) or 0,
            "merchant_discount": fen(r.get("merchant_discount_yuan")) or 0,
            "refund": fen(r.get("refund_yuan")) or 0, "clawback": fen(r.get("subsidy_clawback_yuan")) or 0,
            "tech_fee": fen(r.get("platform_tech_fee_yuan")) or 0,
            "fulfillment_fee": fen(r.get("merchant_fulfillment_fee_yuan")) or 0,
            "order_packaging": fen(r.get("order_packaging_yuan")) or 0,
            "other_var": fen(r.get("other_var_cost_yuan")) or 0,
            "made_before_refund": str(r.get("is_made_before_refund") or "0").strip().lower() in ("1", "true"),
            "prep_minutes": float(r["prep_minutes"]) if (r.get("prep_minutes") or "").strip() else None,
            "is_on_time": _int(r.get("is_on_time")),
            "subsidy_source": r.get("subsidy_source") or "organic",
            "items": items.get((r["channel"], r["external_order_id"]), []),
        })
    ops = []
    for r in _rows(files.get("ops_traffic_daily", "")):
        ops.append({
            "biz_date": r["biz_date"], "channel": r["channel"], "impressions": _int(r.get("impressions")),
            "visits": _int(r.get("visits")), "vouchers_sold": _int(r.get("vouchers_sold")),
            "vouchers_redeemed": _int(r.get("vouchers_redeemed")), "ad_spend": fen(r.get("daily_ad_spend_yuan")) or 0,
            "bad_reviews": _int(r.get("bad_reviews_count")), "bad_sample": _int(r.get("bad_review_sample_size")),
            "stock_status": (r.get("stock_status") or "").strip() or None,
            "campus_calendar": (r.get("campus_calendar") or "").strip() or None,
            "weather": (r.get("weather") or "").strip() or None, "pedestrian_index": _int(r.get("pedestrian_index")),
        })
    return {"store": store, "skus": skus, "orders": orders, "ops": ops}


def load_dataset_dir(path: Path) -> Dict[str, Any]:
    return parse_dataset({f: (Path(path) / f"{f}.csv").read_text(encoding="utf-8") for f in FILES})


# ----------------------------------------------------------------------------- 财务口径
def order_profit(o: Dict[str, Any]) -> Dict[str, Any]:
    if o["status"] == "unredeemed_voucher":  # 已售未核销不计入
        return {"counted": False, "net_revenue_fen": 0, "direct_cogs_fen": 0, "profit_fen": 0}
    net = o["paid"] + o["platform_subsidy"] - o["refund"] - o["clawback"]
    cogs = sum((i["unit_bom_cost_fen"] + i["unit_packaging_cost_fen"]) * i["qty"] for i in o["items"]) + o["order_packaging"]
    if o["status"] == "refunded" and not o["made_before_refund"]:
        cogs = 0  # 未制作即退款不产生商品成本；已制作则保留已发生成本
    profit = net - cogs - o["tech_fee"] - o["fulfillment_fee"] - o["other_var"]
    return {"counted": o["status"] == "completed", "net_revenue_fen": net, "direct_cogs_fen": cogs, "profit_fen": profit}


def allocate_lrm(total_fee_fen: int, items: List[Dict[str, Any]]) -> List[int]:
    """最大余数法：按售价占比（售价合计为 0 时按数量），floor 后余数从大到小（并列按 sku_id 升序）各 +1。"""
    if not items or total_fee_fen <= 0:
        return [0] * len(items)
    w = [Decimal(i["unit_price_fen"] * i["qty"]) for i in items]
    if sum(w) == 0:
        w = [Decimal(i["qty"]) for i in items]
    tot = sum(w)
    if tot == 0:
        return [0] * len(items)
    exact = [Decimal(total_fee_fen) * x / tot for x in w]
    base = [int(math.floor(e)) for e in exact]
    order = sorted(range(len(items)), key=lambda k: (-(exact[k] - base[k]), str(items[k].get("sku_id", "")), k))
    for k in order[: total_fee_fen - sum(base)]:
        base[k] += 1
    return base


def _in(d: str, a: str, b: str) -> bool:
    return a <= d <= b


def prev_window(start: str, end: str):
    d1, d2 = date.fromisoformat(start), date.fromisoformat(end)
    span = (d2 - d1).days + 1
    return (d1 - timedelta(days=span)).isoformat(), (d1 - timedelta(days=1)).isoformat()


def summarize(ds: Dict[str, Any], start: str, end: str, channel: str = "all") -> Dict[str, Any]:
    st = ds["store"]
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    orders = [o for o in ds["orders"] if _in(o["biz_date"], start, end) and channel in ("all", o["channel"])]
    by: Dict[str, Dict[str, int]] = {}
    completed = rev = prof = 0
    for o in orders:
        c = order_profit(o)
        b = by.setdefault(o["channel"], {"orders": 0, "net_revenue_fen": 0, "contribution_profit_fen": 0})
        if c["counted"]:
            completed += 1
            b["orders"] += 1
        rev += c["net_revenue_fen"]; prof += c["profit_fen"]
        b["net_revenue_fen"] += c["net_revenue_fen"]; b["contribution_profit_fen"] += c["profit_fen"]
    for b in by.values():
        b["avg_contribution_profit_fen"] = rhu(Decimal(b["contribution_profit_fen"]) / b["orders"]) if b["orders"] else None
    ad = sum(r["ad_spend"] for r in ds["ops"] if _in(r["biz_date"], start, end))
    avg = Decimal(prof) / completed if completed else None
    missing_channels = sorted(set(st["active_channels"]) - set(by)) if channel == "all" else []
    partial = bool(missing_channels)
    fixed = st["monthly_fixed_cost_fen"]
    warnings: List[str] = []
    be = op = None
    if partial:
        warnings.append("PARTIAL_CHANNELS_ONLY")
    elif fixed is None:
        warnings.append("FIXED_COST_MISSING")
    else:
        daily_fixed = Decimal(fixed) / st["operating_days_per_month"]
        op = rhu(Decimal(prof) / days - Decimal(ad) / days - daily_fixed)
        if avg is None:
            warnings.append("NO_COMPLETED_ORDERS")
        elif avg <= 0:
            warnings.append("UNPROFITABLE_UNIT_ECONOMICS")
        else:
            be = int(math.ceil((daily_fixed + st["planned_daily_ad_spend_fen"]) / avg))
    return {
        "completed_orders": completed,
        "daily_avg_orders": round(completed / days, 2),
        "history_days_present": len({o["biz_date"] for o in orders}),
        "net_revenue_fen": rev,
        "total_contribution_profit_fen": prof,
        "avg_contribution_profit_fen": rhu(avg) if avg is not None else None,
        "contribution_margin_rate": round(float(Decimal(prof) / rev), 4) if rev > 0 else None,
        "total_ad_spend_fen": ad,
        "daily_operating_profit_fen": op,
        "dynamic_break_even_orders": be,
        "missing_channels": missing_channels,
        "by_channel": by,
        "warnings": sorted(warnings),
    }


def delta_shares(deltas: Dict[str, int]) -> Dict[str, Dict[str, Any]]:
    net = sum(deltas.values()); neg = sum(v for v in deltas.values() if v < 0); pos = sum(v for v in deltas.values() if v > 0)
    return {ch: {"delta": d, "net_delta_share": round(d / net, 4) if net else None,
                 "negative_delta_share": round(d / neg, 4) if d < 0 and neg else 0.0,
                 "positive_delta_share": round(d / pos, 4) if d > 0 and pos else 0.0} for ch, d in deltas.items()}


def ops_metrics(ds: Dict[str, Any], start: str, end: str) -> Dict[str, Any]:
    orders = [o for o in ds["orders"] if _in(o["biz_date"], start, end)]
    preps = [o["prep_minutes"] for o in orders if o["prep_minutes"] is not None]
    ont = [o["is_on_time"] for o in orders if o["is_on_time"] is not None]
    rows = [r for r in ds["ops"] if _in(r["biz_date"], start, end)]
    stocks = [r["stock_status"] for r in rows if r["stock_status"]]
    stock = "out_of_stock" if "out_of_stock" in stocks else "below_reorder" if "below_reorder" in stocks else "normal" if stocks else None
    bc = sum(r["bad_reviews"] or 0 for r in rows); bs = sum(r["bad_sample"] or 0 for r in rows)
    return {
        "avg_prep_minutes": round(sum(preps) / len(preps), 2) if preps else None, "prep_sample_size": len(preps),
        "on_time_rate": round(sum(ont) / len(ont), 4) if ont else None, "on_time_sample_size": len(ont),
        "bad_review_rate": round(bc / bs, 4) if bs else None, "bad_review_sample_size": bs,
        "stock_status": stock,
        "unavailable_skus": sorted(k for k, s in ds["skus"].items() if s["availability_status"] == "unavailable"),
    }


def douyin_funnel(ds: Dict[str, Any], start: str, end: str) -> Optional[Dict[str, Any]]:
    ps, pe = prev_window(start, end)
    rows = [r for r in ds["ops"] if r["channel"] == "douyin" and _in(r["biz_date"], start, end)]
    if not rows:
        return None
    prev = [r for r in ds["ops"] if r["channel"] == "douyin" and _in(r["biz_date"], ps, pe)]
    s = lambda rs, k: sum(r[k] or 0 for r in rs)
    imp, pimp, sold, red = s(rows, "impressions"), s(prev, "impressions"), s(rows, "vouchers_sold"), s(rows, "vouchers_redeemed")
    dy = summarize(ds, start, end, "douyin")
    return {
        "impressions": imp, "impressions_delta_pct": round((imp - pimp) / pimp, 4) if pimp else None,
        "visits": s(rows, "visits"), "vouchers_sold": sold, "vouchers_redeemed": red,
        "redemption_rate": round(red / sold, 4) if sold else None,
        "avg_redeemed_revenue_fen": rhu(Decimal(dy["net_revenue_fen"]) / dy["completed_orders"]) if dy["completed_orders"] else None,
        "redeemed_contribution_profit_pre_ad_fen": dy["avg_contribution_profit_fen"],
    }


# ----------------------------------------------------------------------------- 模拟器
def bundle(items: List[Dict[str, Any]], proposed_price_fen: int, merchant_discount_fen: int = 0,
           platform_subsidy_fen: int = 0, platform_tech_fee_rate: Any = "0.08",
           merchant_fulfillment_fee_fen: int = 0, order_packaging_fen: int = 0) -> Dict[str, Any]:
    """items: [{retail_price_fen,bom_cost_fen,packaging_cost_fen,qty}]"""
    bom = sum(i["bom_cost_fen"] * i["qty"] for i in items)
    pkg = sum(i["packaging_cost_fen"] * i["qty"] for i in items) + order_packaging_fen
    paid = max(0, proposed_price_fen - merchant_discount_fen)
    net = paid + platform_subsidy_fen
    tech = rhu(Decimal(net) * Decimal(str(platform_tech_fee_rate)))
    profit = net - bom - pkg - tech - merchant_fulfillment_fee_fen
    return {
        "retail_sum_fen": sum(i["retail_price_fen"] * i["qty"] for i in items),
        "consumer_paid_fen": paid, "net_revenue_fen": net, "bom_cost_fen": bom, "packaging_fen": pkg,
        "tech_fee_fen": tech, "contribution_profit_pre_ad_fen": profit,
        "margin_rate": round(float(Decimal(profit) / net), 4) if net > 0 else None,
        "guardrail": guardrails({"unit_profit_fen": profit}, scope="simulation"),
    }


def ads(budget_fen: int, unit_profit_fen: Optional[int], attributed_redemptions: Optional[int] = None,
        avg_redeemed_revenue_fen: Optional[int] = None, incremental_ratio: Any = None,
        sub_intent: str = "breakeven_calc") -> Dict[str, Any]:
    out: Dict[str, Any] = {"budget_fen": budget_fen, "breakeven_incremental_redemptions": None,
                           "theoretical_breakeven_incremental_ratio": None, "integer_breakeven_order_ratio": None,
                           "attributed_revenue_multiple": None, "net_incremental_profit_fen": None, "sensitivity": None}
    if unit_profit_fen is not None and unit_profit_fen > 0 and budget_fen >= 0:
        b, p = Decimal(budget_fen), Decimal(unit_profit_fen)
        be = int(math.ceil(b / p))
        out["breakeven_incremental_redemptions"] = be
        if attributed_redemptions:
            r = Decimal(attributed_redemptions)
            out["theoretical_breakeven_incremental_ratio"] = round(float(b / (r * p)), 4)
            out["integer_breakeven_order_ratio"] = round(float(Decimal(be) / r), 4)
            if avg_redeemed_revenue_fen and budget_fen:
                out["attributed_revenue_multiple"] = round(float(r * avg_redeemed_revenue_fen / b), 2)
            if incremental_ratio is not None:
                k = Decimal(str(incremental_ratio))
                net = lambda x: rhu(r * x * p - b)
                out["net_incremental_profit_fen"] = net(k)
                out["sensitivity"] = {
                    "pessimistic_net_profit_fen": net(max(Decimal(0), k - Decimal("0.25"))),
                    "base_net_profit_fen": net(k),
                    "optimistic_net_profit_fen": net(min(Decimal(1), k + Decimal("0.20"))),
                }
    out["guardrail"] = guardrails({"unit_profit_fen": unit_profit_fen, "is_ads_check": True,
                                   "net_incremental_profit_fen": out["net_incremental_profit_fen"]},
                                  scope="simulation", sub_intent=sub_intent)
    return out


# ----------------------------------------------------------------------------- 规则引擎期望
_PRIO = {"R009": 1, "R001": 2, "R003": 2, "R004": 2, "R005": 2, "R010": 2, "R007": 3, "R008": 4, "R002": 5, "R006": 5, "R011": 5}
_DEC = {1: "blocked", 2: "blocked", 3: "needs_data", 4: "restricted", 5: "warn"}


def guardrails(ctx: Dict[str, Any], scope: str = "historical", sub_intent: Optional[str] = None) -> Dict[str, Any]:
    """ctx 键（缺省即不评估）：unit_profit_fen, completed_orders, avg_prep_minutes, prep_sample_size, on_time_rate,
    on_time_sample_size, stock_status(可为 None 表示缺失), target_sku_unavailable, history_days, bad_review_rate,
    bad_review_sample_size, is_ads_check, net_incremental_profit_fen, compliance_violation"""
    hits: List[str] = []
    if ctx.get("compliance_violation"):
        hits.append("R009")
    if "unit_profit_fen" in ctx:
        p = ctx["unit_profit_fen"]
        if p is None:
            if sub_intent != "breakeven_calc":
                hits.append("R007")
        elif scope == "historical" and ctx.get("completed_orders", 0) < 1:
            hits.append("R007")
        elif p <= 0:
            hits.append("R001")
        elif p < 400:
            hits.append("R002")
    if scope == "simulation" and ctx.get("is_ads_check"):
        n = ctx.get("net_incremental_profit_fen")
        if n is not None and n <= 0:
            hits.append("R010")
        elif n is None and sub_intent == "go_no_go":
            hits.append("R007")
    if "avg_prep_minutes" in ctx:
        if ctx["avg_prep_minutes"] is None or ctx.get("prep_sample_size", 0) < 10:
            hits.append("R007")
        elif ctx["avg_prep_minutes"] > 6.0:
            hits.append("R003")
    if "on_time_rate" in ctx:
        if ctx["on_time_rate"] is None or ctx.get("on_time_sample_size", 0) < 20:
            hits.append("R007")
        elif ctx["on_time_rate"] < 0.98:
            hits.append("R004")
    if ctx.get("target_sku_unavailable") or ctx.get("stock_status") == "out_of_stock":
        hits.append("R005")
    elif ctx.get("stock_status") == "below_reorder":
        hits.append("R006")
    elif "stock_status" in ctx and ctx["stock_status"] is None:
        hits.append("R007")
    if ctx.get("history_days") is not None and ctx["history_days"] < 3:
        hits.append("R008")
    if ctx.get("bad_review_rate") is not None and ctx.get("bad_review_sample_size", 0) >= 20 and ctx["bad_review_rate"] > 0.08:
        hits.append("R011")
    ids = sorted(set(hits))
    top = min((_PRIO[h] for h in ids), default=6)
    return {"rule_ids": ids, "decision": _DEC.get(top, "approved")}


# ----------------------------------------------------------------------------- 数据集黄金答案
def golden_for(ds: Dict[str, Any], start: str, end: str) -> Dict[str, Any]:
    ps, pe = prev_window(start, end)
    cur, prev = summarize(ds, start, end), summarize(ds, ps, pe)
    ops = ops_metrics(ds, start, end)
    dy = douyin_funnel(ds, start, end)
    chs = sorted(set(cur["by_channel"]) | set(prev["by_channel"]))
    deltas = {c: cur["by_channel"].get(c, {}).get("orders", 0) - prev["by_channel"].get(c, {}).get("orders", 0) for c in chs}
    hist_ctx = {"unit_profit_fen": cur["avg_contribution_profit_fen"], "completed_orders": cur["completed_orders"],
                "avg_prep_minutes": ops["avg_prep_minutes"], "prep_sample_size": ops["prep_sample_size"],
                "on_time_rate": ops["on_time_rate"], "on_time_sample_size": ops["on_time_sample_size"],
                "stock_status": ops["stock_status"], "history_days": cur["history_days_present"],
                "bad_review_rate": ops["bad_review_rate"], "bad_review_sample_size": ops["bad_review_sample_size"]}
    ctx_rows = [r for r in ds["ops"] if _in(r["biz_date"], start, end)]
    mode = lambda k: (max(set(v := [r[k] for r in ctx_rows if r[k]]), key=v.count) if any(r[k] for r in ctx_rows) else None)
    return {
        "window": {"start": start, "end": end, "prev_start": ps, "prev_end": pe},
        "store": ds["store"],
        "summary": cur,
        "prev": {k: prev[k] for k in ("completed_orders", "net_revenue_fen", "total_contribution_profit_fen", "avg_contribution_profit_fen")},
        "delta": {"orders_delta": cur["completed_orders"] - prev["completed_orders"],
                  "orders_delta_pct": round((cur["completed_orders"] - prev["completed_orders"]) / prev["completed_orders"], 4) if prev["completed_orders"] else None,
                  "net_revenue_delta_fen": cur["net_revenue_fen"] - prev["net_revenue_fen"],
                  "channel_shares": delta_shares(deltas)},
        "ops": ops,
        "douyin": dy,
        "context": {"weather": mode("weather"), "campus_calendar": mode("campus_calendar")},
        "guardrail_historical": guardrails(hist_ctx, "historical"),
        "ops_blocking_rule_ids": [r for r in guardrails(hist_ctx, "historical")["rule_ids"] if r in ("R003", "R004", "R005")],
    }
