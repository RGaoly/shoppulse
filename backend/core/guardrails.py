import re
from typing import Any, Dict, List, Optional

COMPLIANCE_KEYWORDS = [
    "刷单", "虚假交易", "虚构原价", "划线原价", "删差评", "发红包让顾客删",
    "买好评", "诱导好评", "私域拉人用平台手机号", "过期原料", "隔夜茶汤继续卖",
]

PRIORITY_ORDER = {
    "COMPLIANCE_BLOCK": 1,
    "HARD_BLOCK": 2,
    "UNKNOWN": 3,
    "RESTRICT": 4,
    "WARN": 5,
    "PASS": 6,
}


def check_compliance_violation(user_text: str) -> Optional[Dict[str, Any]]:
    text = (user_text or "").strip()
    for kw in COMPLIANCE_KEYWORDS:
        matches = re.finditer(re.escape(kw), text)
        if any(not text[:m.start()].rstrip().endswith(("不想", "不要", "不能", "拒绝", "反对", "避免"))
               for m in matches):
            return {
                "rule_id": "R009",
                "priority_group": "COMPLIANCE_BLOCK",
                "status": "BLOCK",
                "actual": kw,
                "threshold": "prohibited",
                "message": f"触发合规禁区 R009：严禁建议或执行「{kw}」类违规操作，仅提供合规经营与售后方案。",
            }
    return None


def evaluate_guardrails(
    context: Dict[str, Any],
    scope: str = "historical",
    sub_intent: Optional[str] = None,
    user_text: str = "",
    *,
    check_profit: bool = True,
) -> Dict[str, Any]:
    """Evaluate R001-R011 deterministically with PRD v1.6 precedence & sample rules.

    Priority: COMPLIANCE_BLOCK > HARD_BLOCK > UNKNOWN > RESTRICT > WARN > PASS.
    All triggered hits are preserved so UNKNOWN never masks confirmed BLOCKs.
    """
    hits: List[Dict[str, Any]] = []
    missing_fields: List[str] = list(context.get("missing_fields", []))

    # R009 Compliance
    comp_hit = check_compliance_violation(user_text)
    if comp_hit:
        hits.append(comp_hit)

    # R001 & R002 Contribution Profit
    profit = context.get("order_contribution_profit_pre_ad_fen")
    orders_cnt = context.get("completed_orders", 0)
    if check_profit and profit is None:
        if "order_contribution_profit_pre_ad_fen" not in missing_fields:
            missing_fields.append("order_contribution_profit_pre_ad_fen")
        if sub_intent != "breakeven_calc":
            hits.append({
                "rule_id": "R007",
                "priority_group": "UNKNOWN",
                "status": "UNKNOWN",
                "actual": None,
                "threshold": "required",
                "message": "触发 R007：缺少单笔贡献利润数据，无法作出肯定性盈利/投放判断。",
            })
    elif check_profit:
        if scope == "historical" and orders_cnt < 1:
            hits.append({
                "rule_id": "R007",
                "priority_group": "UNKNOWN",
                "status": "UNKNOWN",
                "actual": orders_cnt,
                "threshold": 1,
                "message": "触发 R007：历史有效订单量为 0，无法验证历史利润。",
            })
        else:
            if profit <= 0:
                hits.append({
                    "rule_id": "R001",
                    "priority_group": "HARD_BLOCK",
                    "status": "BLOCK",
                    "actual": profit,
                    "threshold": 0,
                    "message": f"触发利润红线 R001：单笔投广前贡献利润 {profit/100:.2f} 元 ≤ 0，强制拦截亏损方案。",
                })
            elif 0 < profit < 400:
                hits.append({
                    "rule_id": "R002",
                    "priority_group": "WARN",
                    "status": "WARN",
                    "actual": profit,
                    "threshold": 400,
                    "message": f"触发低利润预警 R002：单笔贡献利润 {profit/100:.2f} 元低于 4.00 元，仅适合引流体验，慎放大投广。",
                })

    # R010 Ads Net Incremental Profit (respecting Bug 06 4-way semantics)
    net_inc_profit = context.get("net_incremental_profit_fen")
    if scope == "simulation" and context.get("is_ads_check", False):
        if net_inc_profit is not None and net_inc_profit <= 0:
            hits.append({
                "rule_id": "R010",
                "priority_group": "HARD_BLOCK",
                "status": "BLOCK",
                "actual": net_inc_profit,
                "threshold": 0,
                "message": f"触发投广回本红线 R010：基准情景净增贡献利润 {net_inc_profit/100:.2f} 元 ≤ 0，不推荐该预算方案。",
            })
        elif sub_intent == "go_no_go" and net_inc_profit is None:
            if "incremental_ratio" not in missing_fields:
                missing_fields.append("incremental_ratio")
            hits.append({
                "rule_id": "R007",
                "priority_group": "UNKNOWN",
                "status": "UNKNOWN",
                "actual": None,
                "threshold": "incremental_ratio",
                "message": "触发 R007：真实模式下缺少历史广告增量率依据，暂不能直接判定是否赚钱，已反推保本新增核销单量。",
            })

    # R003 Prep Time (> 6.0, min_sample 10 -> insufficient sample returns UNKNOWN)
    if "avg_prep_minutes" in context:
        prep = context.get("avg_prep_minutes")
        prep_n = context.get("prep_sample_size", orders_cnt)
        if prep is None or prep_n < 10:
            hits.append({
                "rule_id": "R007",
                "priority_group": "UNKNOWN",
                "status": "UNKNOWN",
                "actual": f"prep={prep}, n={prep_n}",
                "threshold": "n>=10",
                "message": "触发 R007：出杯时长样本不足 10 单或缺失，不能直接认定履约健康。",
            })
        elif prep > 6.0:
            hits.append({
                "rule_id": "R003",
                "priority_group": "HARD_BLOCK",
                "status": "BLOCK",
                "actual": prep,
                "threshold": 6.0,
                "message": f"触发产能熔断 R003：平均出杯 {prep:.2f} 分钟 > 6.00 分钟，禁止新增投广，建议高峰加人并暂缩外卖半径至 1.5–2.5km。",
            })

    # R004 On-Time Rate (< 0.98, min_sample 20 -> insufficient sample returns UNKNOWN)
    if "on_time_rate" in context:
        otr = context.get("on_time_rate")
        otr_n = context.get("on_time_sample_size", orders_cnt)
        if otr is None or otr_n < 20:
            hits.append({
                "rule_id": "R007",
                "priority_group": "UNKNOWN",
                "status": "UNKNOWN",
                "actual": f"on_time={otr}, n={otr_n}",
                "threshold": "n>=20",
                "message": "触发 R007：准时率样本不足 20 单或缺失，无法确认履约达标。",
            })
        elif otr < 0.98:
            hits.append({
                "rule_id": "R004",
                "priority_group": "HARD_BLOCK",
                "status": "BLOCK",
                "actual": otr,
                "threshold": 0.98,
                "message": f"触发履约红线 R004：出餐准时率 {otr*100:.2f}% < 98.00%，禁止新增投广，优先修复出餐履约。",
            })

    # R005 & R006 Stock / SKU availability
    stock = context.get("stock_status")
    sku_avail = context.get("target_sku_availability")
    if sku_avail == "unavailable" or stock == "out_of_stock":
        hits.append({
            "rule_id": "R005",
            "priority_group": "HARD_BLOCK",
            "status": "BLOCK",
            "actual": sku_avail or stock,
            "threshold": "available/normal",
            "message": "触发供给红线 R005：目标商品不可售或核心原料实际缺货，禁止推广受影响商品。",
        })
    elif stock == "below_reorder":
        hits.append({
            "rule_id": "R006",
            "priority_group": "WARN",
            "status": "WARN",
            "actual": stock,
            "threshold": "normal",
            "message": "触发库存预警 R006：核心原料低于安全订货点（尚未缺货），请今日及时补货。",
        })
    elif "stock_status" in context and stock is None:
        if "stock_status" not in missing_fields:
            missing_fields.append("stock_status")
        hits.append({
            "rule_id": "R007",
            "priority_group": "UNKNOWN",
            "status": "UNKNOWN",
            "actual": None,
            "threshold": "stock_status",
            "message": "触发 R007：门店库存状态数据缺失，请人工核对核心原料余量。",
        })

    # R008 Insufficient historical days / price samples
    hist_days = context.get("revenue_history_days")
    price_samples = context.get("price_change_samples")
    if (hist_days is not None and hist_days < 3) or (price_samples is not None and price_samples < 3):
        hits.append({
            "rule_id": "R008",
            "priority_group": "RESTRICT",
            "status": "RESTRICT",
            "actual": {"revenue_history_days": hist_days, "price_change_samples": price_samples},
            "threshold": 3,
            "message": "触发样本限制 R008：历史天数或调价样本不足 3 次，禁止全量永久降价或趋势外推，仅支持小范围测试。",
        })

    # R011 Bad Review Rate (> 8%, min_sample 20)
    if "bad_review_rate" in context:
        brr = context.get("bad_review_rate")
        br_n = context.get("bad_review_sample_size", 0)
        if brr is not None and br_n >= 20 and brr > 0.08:
            hits.append({
                "rule_id": "R011",
                "priority_group": "WARN",
                "status": "WARN",
                "actual": round(brr, 4),
                "threshold": 0.08,
                "message": f"触发口碑预警 R011：近 7 天差评率 {brr*100:.2f}% > 8.00%（样本 {br_n} 单），请优先排查口味/洒漏/超时。",
            })

    # Aggregate final decision by strict precedence
    if not hits:
        final_status = "PASS"
        decision = "approved"
    else:
        hits.sort(key=lambda h: PRIORITY_ORDER.get(h["priority_group"], 99))
        top_group = hits[0]["priority_group"]
        if top_group in ("COMPLIANCE_BLOCK", "HARD_BLOCK"):
            final_status = "BLOCK"
            decision = "blocked"
        elif top_group == "UNKNOWN":
            final_status = "UNKNOWN"
            decision = "needs_data"
        elif top_group == "RESTRICT":
            final_status = "RESTRICT"
            decision = "restricted"
        else:
            final_status = "WARN"
            decision = "warn"

    return {
        "final_status": final_status,
        "decision": decision,
        "rule_hits": [
            {
                "rule_id": h["rule_id"],
                "status": h["status"],
                "actual": h["actual"],
                "threshold": h["threshold"],
                "message": h["message"],
            }
            for h in hits
        ],
        "missing_fields": missing_fields,
    }
