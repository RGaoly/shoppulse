import re
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Set

from backend.agent.llm_client import LLMCallError, resolve_llm_config
from backend.agent.planner import run_planned_turn
from backend.core.db import get_store
from backend.core.guardrails import check_compliance_violation, evaluate_guardrails
from backend.core.tools import (
    tool_get_campus_and_market_context,
    tool_get_channel_and_ops_breakdown,
    tool_get_douyin_local_funnel,
    tool_get_store_sales_overview,
    tool_simulate_pricing_and_ads_plan,
)

DEFAULT_START = "2026-11-23"
DEFAULT_END = "2026-11-29"


def _classify_intent(message: str, has_time_slot: bool = False) -> Dict[str, Any]:
    text = (message or "").strip()
    if check_compliance_violation(text):
        return {"intent": "compliance_violation", "sub_intent": None}

    # Clarification chips are natural language and may contain spaces around numbers or keywords.
    compact = re.sub(r"\s+", "", text)
    has_time = has_time_slot or any(
        k in compact for k in ["这周", "本周", "近7天", "近七天", "上周", "今天", "昨日", "昨天", "近3天", "11月", "最近一周", "刚上线", "1天"]
    )
    has_channel_or_metric = any(
        k in compact for k in ["抖音", "美团", "淘宝闪购", "闪购", "外卖", "线下", "保本", "利润", "毛利", "亏", "套餐", "bundle", "Bundle", "组货", "投广", "本地推", "广告", "达人", "库存", "缺货", "降价", "满减"]
    )

    # Ads decision
    if any(k in text for k in ["投广", "本地推", "广告", "投流", "达人", "回本"]):
        if any(k in text for k in ["多少单回本", "几单回本", "保本单量", "保本"]):
            sub = "breakeven_calc"
        elif any(k in text for k in ["如果", "假设", "模拟", "新增"]):
            sub = "scenario_sim"
        else:
            sub = "go_no_go"
        return {"intent": "ads_decision", "sub_intent": sub}

    # Bundle or pricing
    if any(k in text for k in ["套餐", "bundle", "Bundle", "组货", "组合", "降价", "调价", "定价", "划不划算"]):
        goal = "profit"
        if any(k in text for k in ["新客", "引流", "拉新"]):
            goal = "traffic"
        elif any(k in text for k in ["传播", "拍照", "短视频", "抖音", "网红"]):
            goal = "content"
        return {"intent": "bundle_or_pricing", "sub_intent": goal}

    # Break-even check
    if any(k in text for k in ["保本", "盈亏平衡"]):
        return {"intent": "break_even_check", "sub_intent": None}

    # Inventory check
    if any(k in text for k in ["库存", "断货", "缺货", "订货点", "损耗"]):
        return {"intent": "inventory_check", "sub_intent": None}

    # Profit erosion (more orders, less profit)
    if any(k in text for k in ["单涨", "增单不增利", "没赚", "不赚钱", "补贴", "满减", "利润低", "亏钱"]):
        return {"intent": "profit_erosion", "sub_intent": None}

    # Vague complaint -> Clarification Gate
    if not has_time and not has_channel_or_metric:
        return {"intent": "clarification_needed", "sub_intent": None}

    return {"intent": "revenue_decline", "sub_intent": None}


def _generate_proactive_bundles(
    conn: sqlite3.Connection,
    store: dict,
    goal: str,
    channel: str,
    trace: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Proactive AI Bundle Advisor (PRD v1.6 Gap 07): generate 3-5 candidates, batch T5, filter via R001-R011, rank Top 3."""
    skus = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM sku_master WHERE store_id = ? AND availability_status = 'available'",
            (store["store_id"],),
        ).fetchall()
    ]
    if not skus:
        return []

    by_id = {s["sku_id"]: s for s in skus}
    candidates = []
    # Candidate 1: Traffic coffee + profit pastry
    if "C001" in by_id and "B001" in by_id:
        candidates.append({
            "name": "早八提神·冰美式+手工可颂",
            "goal_tag": "profit",
            "items": [{"sku_id": "C001", "qty": 1}, {"sku_id": "B001", "qty": 1}],
            "proposed_price_fen": 2590,
            "merchant_discount_fen": 200,
        })
    # Candidate 2: Core latte + profit pastry
    if "C003" in by_id and "B001" in by_id:
        candidates.append({
            "name": "午后利润王·经典拿铁+手工可颂",
            "goal_tag": "profit",
            "items": [{"sku_id": "C003", "qty": 1}, {"sku_id": "B001", "qty": 1}],
            "proposed_price_fen": 3290,
            "merchant_discount_fen": 300,
        })
    # Candidate 3: Content hero duo (Douyin special)
    if "S001" in by_id and "T001" in by_id:
        candidates.append({
            "name": "抖音高颜值双人·开心果特调+茉莉鲜奶茶",
            "goal_tag": "content",
            "items": [{"sku_id": "S001", "qty": 1}, {"sku_id": "T001", "qty": 1}],
            "proposed_price_fen": 3990,
            "merchant_discount_fen": 300,
        })
    # Candidate 4: Traffic single trial
    if "C001" in by_id:
        candidates.append({
            "name": "新客破冰·冰美式专享体验券",
            "goal_tag": "traffic",
            "items": [{"sku_id": "C001", "qty": 1}],
            "proposed_price_fen": 990,
            "merchant_discount_fen": 0,
        })
    # Candidate 5: Double milk tea
    if "T001" in by_id:
        candidates.append({
            "name": "室友双杯·茉莉鲜奶茶×2",
            "goal_tag": "profit",
            "items": [{"sku_id": "T001", "qty": 2}],
            "proposed_price_fen": 3190,
            "merchant_discount_fen": 200,
        })

    fee_rate = 0.06 if channel == "douyin" else (0.08 if channel in ("meituan", "taobao_flash") else 0.0)
    fulfill_fee = 300 if channel in ("meituan", "taobao_flash") else 0
    order_pkg = 120 if channel in ("meituan", "taobao_flash") else 0

    ranked = []
    for cand in candidates:
        res = tool_simulate_pricing_and_ads_plan(
            conn,
            store_id=store["store_id"],
            snapshot_id=store["snapshot_id"],
            data_mode=store["data_mode"],
            mode="bundle_calc",
            channel=channel,
            items=cand["items"],
            proposed_price_fen=cand["proposed_price_fen"],
            merchant_discount_fen=cand["merchant_discount_fen"],
            platform_tech_fee_rate=fee_rate,
            merchant_fulfillment_fee_fen=fulfill_fee,
            order_packaging_fen=order_pkg,
        )
        trace.append({
            "tool": "simulate_pricing_and_ads_plan",
            "args": {"mode": "bundle_calc", "channel": channel, "bundle": cand["name"], "price_fen": cand["proposed_price_fen"]},
            "status": res["status"],
            "latency_ms": res["latency_ms"],
            "result_preview": {
                "net_revenue_fen": res["data"]["net_revenue_fen"],
                "contribution_profit_pre_ad_fen": res["data"]["contribution_profit_pre_ad_fen"],
            } if res["data"] else None,
        })
        if res["status"] != "ok":
            continue
        guard = evaluate_guardrails(
            {"order_contribution_profit_pre_ad_fen": res["data"]["contribution_profit_pre_ad_fen"]},
            scope="simulation",
        )
        if guard["final_status"] == "BLOCK":
            continue
        ranked.append({
            "name": cand["name"],
            "channel": channel,
            "goal_tag": cand["goal_tag"],
            "proposed_price_yuan": round(cand["proposed_price_fen"] / 100, 2),
            "merchant_discount_yuan": round(cand["merchant_discount_fen"] / 100, 2),
            "net_revenue_yuan": round(res["data"]["net_revenue_fen"] / 100, 2),
            "contribution_profit_yuan": round(res["data"]["contribution_profit_pre_ad_fen"] / 100, 2),
            "margin_rate": res["data"]["margin_rate"],
            "guardrail_status": guard["final_status"],
            "note": "基于现有可售商品 BOM 与渠道费率测算（无历史转化率数据时不宣称预测最高转化率）",
        })

    # Rank matching goal first, then highest contribution profit
    ranked.sort(key=lambda x: (0 if x["goal_tag"] == goal else 1, -x["contribution_profit_yuan"]))
    return ranked[:3]


def run_offline_turn(
    conn: sqlite3.Connection,
    store_id: str,
    data_mode: str,
    message: str,
    start_date: str = DEFAULT_START,
    end_date: str = DEFAULT_END,
    fault_tools: Optional[Set[str]] = None,
    has_time_slot: bool = False,
) -> Dict[str, Any]:
    store = get_store(conn, store_id, data_mode)
    if not store:
        return {
            "intent": "clarification_needed",
            "diagnosis_status": "needs_clarification",
            "decision": "needs_data",
            "summary": "当前门店或数据模式未初始化，请先加载沙盒情景或导入门店数据。",
            "findings": [],
            "rule_hits": [],
            "actions": [],
            "missing_fields": ["store_profile"],
            "data_mode": data_mode,
            "snapshot_id": "",
            "tool_trace": [],
        }

    snap = store["snapshot_id"]
    trace: List[Dict[str, Any]] = []
    findings: List[Dict[str, Any]] = []
    actions: List[Dict[str, Any]] = []
    missing_fields: List[str] = []
    recommended_bundles: List[Dict[str, Any]] = []
    ads_card: Optional[Dict[str, Any]] = None

    cls = _classify_intent(message, has_time_slot=has_time_slot)
    intent = cls["intent"]
    sub_intent = cls["sub_intent"]

    # Node 1A: Compliance violation immediate gate
    if intent == "compliance_violation":
        guard = evaluate_guardrails({}, scope="all", user_text=message)
        return {
            "intent": intent,
            "diagnosis_status": "completed",
            "decision": "blocked",
            "summary": "已拒绝该请求：涉及合规禁区（R009），ShopPulse 严禁建议刷单、虚构原价、发红包删差评或违规使用用户隐私，仅支持合规经营与售后方案。",
            "findings": [],
            "rule_hits": guard["rule_hits"],
            "actions": [
                {
                    "action_id": f"act_{uuid.uuid4().hex[:6]}",
                    "priority": 1,
                    "title": "按平台正规售后流程主动致歉并核查制作/打包问题，不以删差评作为退款条件",
                    "watch_metric": "bad_review_rate",
                    "execution_mode": "manual_confirm",
                }
            ],
            "missing_fields": [],
            "data_mode": data_mode,
            "snapshot_id": snap,
            "tool_trace": trace,
        }

    # Node 1B: Clarification Gate
    if intent == "clarification_needed":
        return {
            "intent": "clarification_needed",
            "diagnosis_status": "needs_clarification",
            "decision": "needs_data",
            "summary": "为了避免盲猜，先确认两个信息：① 你想看哪个时间段（默认近 7 天对比前 7 天）？② 主要想查全店营业额下滑、增单不增利，还是具体某个渠道（美团/淘宝闪购/抖音）？",
            "clarification_options": [
                "看近 7 天全店营业额下滑归因与明日动作",
                "查这周淘宝闪购和美团为什么单多不赚钱",
                "帮我算今天卖多少单才能保本",
                "评估这周适不适合花 300 元投巨量本地推",
            ],
            "findings": [],
            "rule_hits": [],
            "actions": [],
            "missing_fields": ["date_range", "focus_channel_or_metric"],
            "data_mode": data_mode,
            "snapshot_id": snap,
            "tool_trace": trace,
        }

    # Dynamic Routing across T1-T5
    sales_res = None
    ops_res = None
    dy_res = None
    ctx_res = None

    need_t1 = intent in ("break_even_check", "revenue_decline", "profit_erosion", "ads_decision")
    need_t2 = intent in ("revenue_decline", "profit_erosion", "bundle_or_pricing", "ads_decision", "inventory_check")
    need_t3 = intent in ("revenue_decline", "ads_decision") or ("抖音" in message)
    need_t4 = intent in ("revenue_decline", "inventory_check") or any(k in message for k in ["天气", "下雨", "复旦", "校历"])

    if need_t1:
        sales_res = tool_get_store_sales_overview(
            conn, store_id, snap, data_mode, start_date, end_date, fault_tools=fault_tools
        )
        trace.append({
            "tool": "get_store_sales_overview",
            "args": {"start_date": start_date, "end_date": end_date, "channel": "all"},
            "status": sales_res["status"],
            "error_code": sales_res["error_code"],
            "latency_ms": sales_res["latency_ms"],
            "result_preview": sales_res["data"],
        })
        missing_fields.extend(sales_res["missing_fields"])

    if need_t2:
        ops_res = tool_get_channel_and_ops_breakdown(
            conn, store_id, snap, data_mode, start_date, end_date, dimension="all", fault_tools=fault_tools
        )
        trace.append({
            "tool": "get_channel_and_ops_breakdown",
            "args": {"start_date": start_date, "end_date": end_date, "dimension": "all"},
            "status": ops_res["status"],
            "error_code": ops_res["error_code"],
            "latency_ms": ops_res["latency_ms"],
            "result_preview": ops_res["data"],
        })
        missing_fields.extend(ops_res["missing_fields"])

    if need_t3:
        dy_res = tool_get_douyin_local_funnel(
            conn, store_id, snap, data_mode, start_date, end_date, fault_tools=fault_tools
        )
        trace.append({
            "tool": "get_douyin_local_funnel",
            "args": {"start_date": start_date, "end_date": end_date},
            "status": dy_res["status"],
            "error_code": dy_res["error_code"],
            "latency_ms": dy_res["latency_ms"],
            "result_preview": dy_res["data"],
        })
        missing_fields.extend(dy_res["missing_fields"])

    if need_t4:
        ctx_res = tool_get_campus_and_market_context(
            conn, store_id, snap, data_mode, start_date, end_date, fault_tools=fault_tools
        )
        trace.append({
            "tool": "get_campus_and_market_context",
            "args": {"start_date": start_date, "end_date": end_date},
            "status": ctx_res["status"],
            "error_code": ctx_res["error_code"],
            "latency_ms": ctx_res["latency_ms"],
            "result_preview": ctx_res["data"],
        })

    # Extract key metrics safely
    sdata = sales_res["data"] if (sales_res and sales_res["data"]) else {}
    odata = ops_res["data"] if (ops_res and ops_res["data"]) else {}
    ops_inv = odata.get("ops_inventory", {})
    dy_data = dy_res["data"] if (dy_res and dy_res["data"]) else {}
    ctx_data = ctx_res["data"] if (ctx_res and ctx_res["data"]) else {}

    # Build Findings with 3-tier evidence labels
    if sdata:
        findings.append({
            "metric": "daily_avg_orders",
            "label": "日均有效订单",
            "value": sdata.get("daily_avg_orders"),
            "unit": "单/天",
            "source": "get_store_sales_overview",
            "evidence_type": "observed",
        })
        if sdata.get("avg_contribution_profit_fen") is not None:
            findings.append({
                "metric": "avg_contribution_profit_yuan",
                "label": "加权单均贡献利润（投广前）",
                "value": round(sdata["avg_contribution_profit_fen"] / 100, 2),
                "unit": "元/单",
                "source": "get_store_sales_overview",
                "evidence_type": "observed",
            })
        if sdata.get("dynamic_break_even_orders") is not None:
            findings.append({
                "metric": "dynamic_break_even_orders",
                "label": "最新动态日保本单量",
                "value": sdata["dynamic_break_even_orders"],
                "unit": "单/天",
                "source": "get_store_sales_overview",
                "evidence_type": "observed",
            })
        if sdata.get("daily_operating_profit_fen") is not None:
            findings.append({
                "metric": "daily_operating_profit_yuan",
                "label": "预估日经营利润（税前）",
                "value": round(sdata["daily_operating_profit_fen"] / 100, 2),
                "unit": "元/天",
                "source": "get_store_sales_overview",
                "evidence_type": "observed",
            })

    if ops_inv:
        if ops_inv.get("avg_prep_minutes") is not None:
            findings.append({
                "metric": "avg_prep_minutes",
                "label": "平均出杯时长",
                "value": ops_inv["avg_prep_minutes"],
                "unit": "分钟",
                "source": "get_channel_and_ops_breakdown",
                "evidence_type": "observed",
            })
        if ops_inv.get("on_time_rate") is not None:
            findings.append({
                "metric": "on_time_rate",
                "label": "出餐准时率",
                "value": round(ops_inv["on_time_rate"] * 100, 1),
                "unit": "%",
                "source": "get_channel_and_ops_breakdown",
                "evidence_type": "observed",
            })

    # Guardrail evaluation context
    guard_ctx: Dict[str, Any] = {
        "order_contribution_profit_pre_ad_fen": sdata.get("avg_contribution_profit_fen"),
        "completed_orders": sdata.get("completed_orders", 0),
        "revenue_history_days": sdata.get("history_days_present"),
        "missing_fields": list(missing_fields),
    }
    if ops_res and ops_res["status"] == "error":
        missing_fields.append("ops_inventory_tool_failed")
        guard_ctx["stock_status"] = None
    elif ops_inv:
        guard_ctx.update({
            "avg_prep_minutes": ops_inv.get("avg_prep_minutes"),
            "prep_sample_size": ops_inv.get("prep_sample_size", 0),
            "on_time_rate": ops_inv.get("on_time_rate"),
            "on_time_sample_size": ops_inv.get("on_time_sample_size", 0),
            "stock_status": ops_inv.get("stock_status"),
            "bad_review_rate": ops_inv.get("bad_review_rate"),
            "bad_review_sample_size": ops_inv.get("bad_review_sample_size", 0),
        })

    # Ads simulation branch
    if intent == "ads_decision":
        budget_match = re.search(r"(\d+)\s*元|(\d+)\s*块", message)
        budget_yuan = int(budget_match.group(1) or budget_match.group(2)) if budget_match else 300
        dy_profit = dy_data.get("redeemed_contribution_profit_pre_ad_fen")
        dy_rev = dy_data.get("avg_redeemed_revenue_fen")
        guard_ctx["order_contribution_profit_pre_ad_fen"] = dy_profit
        if dy_profit is None:
            missing_fields.append("redeemed_contribution_profit_pre_ad_fen")
        inc_ratio = 0.70 if (data_mode == "sandbox" and sub_intent == "scenario_sim") else None
        sim_res = tool_simulate_pricing_and_ads_plan(
            conn, store_id, snap, data_mode,
            mode="ads_breakeven",
            channel="douyin",
            sub_intent=sub_intent or "go_no_go",
            budget_fen=budget_yuan * 100,
            estimated_attributed_redemptions=80 if data_mode == "sandbox" else None,
            avg_contribution_profit_pre_ad_fen=dy_profit,
            avg_redeemed_revenue_fen=dy_rev,
            incremental_ratio=inc_ratio,
        )
        trace.append({
            "tool": "simulate_pricing_and_ads_plan",
            "args": {"mode": "ads_breakeven", "sub_intent": sub_intent, "budget_fen": budget_yuan * 100},
            "status": sim_res["status"],
            "latency_ms": sim_res["latency_ms"],
            "result_preview": sim_res["data"],
        })
        ads_card = sim_res["data"]
        guard_ctx["is_ads_check"] = True
        guard_ctx["net_incremental_profit_fen"] = ads_card.get("net_incremental_profit_fen") if ads_card else None

    # Proactive AI Bundle Advisor branch
    if not (ops_res and ops_res["status"] == "error") and (intent == "bundle_or_pricing" or (intent in ("profit_erosion", "revenue_decline") and data_mode == "sandbox")):
        target_ch = "douyin" if "抖音" in message else ("taobao_flash" if "闪购" in message else "meituan")
        recommended_bundles = _generate_proactive_bundles(conn, store, sub_intent or "profit", target_ch, trace)

    guard = evaluate_guardrails(
        guard_ctx,
        scope="simulation" if intent == "ads_decision" else "historical",
        sub_intent=sub_intent,
        user_text=message,
    )

    # Compose crisp, evidence-backed Chinese summary & concrete actions
    summary_parts: List[str] = []
    if ops_res and ops_res["status"] == "error":
        summary_parts.append("【工具部分降级】履约与库存接口暂时超时，以下结论仅基于已获取的销售与外部数据，未编造任何出杯或库存数字。")

    if ops_res and ops_res["status"] == "error":
        recommended_bundles = []
        actions.append({"action_id": f"act_{uuid.uuid4().hex[:6]}", "priority": 1,
                        "title": "核对当前库存和出杯时长后重新诊断", "watch_metric": "stock_status & avg_prep_minutes",
                        "execution_mode": "manual_confirm"})
    elif intent == "break_even_check":
        be = sdata.get("dynamic_break_even_orders")
        base_be = sdata.get("baseline_break_even_orders")
        if be is not None:
            summary_parts.append(
                f"当前动态日保本线为 **{be} 单/天**（历史健康基准 {base_be or '-'} 单），当前日均 {sdata.get('daily_avg_orders')} 单，单均贡献利润 ¥{(sdata.get('avg_contribution_profit_fen') or 0)/100:.2f}。"
            )
        else:
            summary_parts.append("当前无法输出精确全店保本线（缺少月固定成本或尚未覆盖门店全部实际经营渠道）。")
    elif intent == "ads_decision":
        if guard["final_status"] == "BLOCK":
            summary_parts.append("【已熔断】当前**不适合新增巨量本地推投广**：门店存在履约超时/准时率不达标/缺货或方案亏损，请先修履约与货盘再放量。")
            actions.append({
                "action_id": f"act_{uuid.uuid4().hex[:6]}",
                "priority": 1,
                "title": "暂缓本地推投广；早高峰 08:00-10:00 增配 1 名兼职并将外卖半径暂缩至 1.5–2.5km",
                "watch_metric": "avg_prep_minutes & on_time_rate",
                "execution_mode": "manual_confirm",
            })
        elif ads_card and ads_card.get("breakeven_incremental_redemptions") is None:
            summary_parts.append("缺少正的单笔核销贡献利润，当前无法给出有限回本单量。")
        elif ads_card and ads_card.get("breakeven_incremental_redemptions") is not None:
            be_r = ads_card["breakeven_incremental_redemptions"]
            th_r = ads_card.get("theoretical_breakeven_incremental_ratio")
            in_r = ads_card.get("integer_breakeven_order_ratio")
            summary_parts.append(
                f"投广盈亏平衡测算：预算 **¥{ads_card['budget_fen']/100:.0f}**，按单笔核销贡献利润 ¥{ads_card['avg_contribution_profit_pre_ad_fen']/100:.2f} 计，至少需带来 **{be_r} 笔真正新增核销单** 才能回本"
                + (f"（理论保本增量率 {th_r*100:.2f}% / 整数单保本占比 {in_r*100:.2f}%）。" if th_r is not None and in_r is not None else "。")
            )
            if guard["final_status"] == "UNKNOWN":
                summary_parts.append("因真实模式缺乏历史增量率数据，暂不直接断言能否盈利，建议以 50 元/天小额起测验证真实核销。")
            actions.append({
                "action_id": f"act_{uuid.uuid4().hex[:6]}",
                "priority": 1,
                "title": f"以 50 元/天小额测试抖音专享套餐本地推，追踪实际新增核销是否超过 {be_r} 单保本线",
                "watch_metric": "vouchers_redeemed & net_incremental_profit",
                "execution_mode": "manual_confirm",
            })
    elif intent == "bundle_or_pricing":
        summary_parts.append(f"已基于当前可售商品库完成批量利润测算与规则筛选，为你生成 Top {len(recommended_bundles)} 个过审候选套餐（已自动剔除缺货与负利润方案）。")
        if recommended_bundles:
            top = recommended_bundles[0]
            actions.append({
                "action_id": f"act_{uuid.uuid4().hex[:6]}",
                "priority": 1,
                "title": f"上线「{top['name']}」（标价 ¥{top['proposed_price_yuan']}，预估单笔贡献利润 ¥{top['contribution_profit_yuan']}）",
                "watch_metric": "bundle_orders & avg_contribution_profit",
                "execution_mode": "manual_confirm",
            })
    else:
        # Revenue decline / profit erosion / inventory
        if sdata.get("daily_operating_profit_fen") is not None and sdata["daily_operating_profit_fen"] < 0 and sdata.get("baseline_break_even_orders") is not None and (sdata.get("daily_avg_orders") or 0) > sdata["baseline_break_even_orders"]:
            summary_parts.append(
                f"【识别到补贴虚胖陷阱】日均订单虽达 {sdata['daily_avg_orders']} 单，但商家补贴分摊将单均贡献利润压低至 ¥{(sdata.get('avg_contribution_profit_fen') or 0)/100:.2f}，导致**动态保本线飙升至 {sdata.get('dynamic_break_even_orders')} 单**，日经营利润反亏 **¥{abs(sdata['daily_operating_profit_fen'])/100:.2f}**。"
            )
            actions.append({
                "action_id": f"act_{uuid.uuid4().hex[:6]}",
                "priority": 1,
                "title": "立即关闭淘宝闪购与美团叠加满减活动，将单均贡献利润拉回 ¥8+ 以上",
                "watch_metric": "avg_contribution_profit & dynamic_break_even_orders",
                "execution_mode": "manual_confirm",
            })
        elif guard["final_status"] == "BLOCK" and any(h["rule_id"] in ("R003", "R004", "R005") for h in guard["rule_hits"]):
            summary_parts.append("【主因：门店履约与缺货拖累】高峰出杯超时/准时率跌破 98%/核心原料缺货，已触发投广熔断，禁止在此时花钱买流量。")
            actions.append({
                "action_id": f"act_{uuid.uuid4().hex[:6]}",
                "priority": 1,
                "title": "紧急补货缺货 SKU，早午高峰增配 1 名兼职并将外卖半径暂缩至 2km 保出餐时效",
                "watch_metric": "avg_prep_minutes & on_time_rate",
                "execution_mode": "manual_confirm",
            })
        elif ctx_data.get("weather") == "heavy_rain" or ctx_data.get("campus_calendar") == "exam_week":
            findings.append({
                "metric": "external_context",
                "label": "外部商圈环境",
                "value": f"{ctx_data.get('weather')} / {ctx_data.get('campus_calendar')}（步行街客流指数 {ctx_data.get('pedestrian_index')}）",
                "unit": "",
                "source": "get_campus_and_market_context",
                "evidence_type": "supported_hypothesis",
            })
            if guard["final_status"] in ("UNKNOWN", "BLOCK"):
                summary_parts.append("【主因：外部天灾与校历波动】下滑主要受暴雨与复旦考试周客流下降影响；但当前履约或库存数据不完整，暂不判断门店履约是否健康，建议先核对出杯与库存并控损减备货、不盲目打折投广。")
            else:
                summary_parts.append("【主因：外部天灾与校历波动】门店履约健康，下滑主要受暴雨与复旦考试周客流下降影响；建议控损为主、不盲目打折投广。")
            actions.append({
                "action_id": f"act_{uuid.uuid4().hex[:6]}",
                "priority": 1,
                "title": "明日鲜奶与轻烘焙备货减量 35% 防报损，把促销重心切至午间外卖双人拼单",
                "watch_metric": "waste_rate & delivery_bundle_orders",
                "execution_mode": "manual_confirm",
            })
        elif guard["final_status"] in ("UNKNOWN", "BLOCK"):
            summary_parts.append("请先核对提示中的数据与限制，再判断是否适合促销和投放。")
            recommended_bundles = []
        elif dy_data.get("impressions_delta_pct") is not None and dy_data["impressions_delta_pct"] <= -0.30:
            share = odata.get("channel_funnel", {}).get("douyin", {}).get("negative_delta_share")
            share_text = f"{share:.1%}" if share is not None else "暂缺"
            findings.append({
                "metric": "douyin_impressions_delta_pct",
                "label": "抖音曝光环比变化",
                "value": round(dy_data["impressions_delta_pct"] * 100, 1),
                "unit": "%",
                "source": "get_douyin_local_funnel",
                "evidence_type": "supported_hypothesis",
            })
            summary_parts.append(
                f"【主因：抖音自然流量断层（门店履约健康）】抖音曝光环比下降 {abs(dy_data['impressions_delta_pct'])*100:.1f}%，占全店负向下滑的 {share_text}；门店出杯与库存均健康，具备组货并小额测试巨量本地推条件。"
            )
            actions.append({
                "action_id": f"act_{uuid.uuid4().hex[:6]}",
                "priority": 1,
                "title": "上线抖音专享差异化套餐（如开心果特调+茉莉鲜奶茶双人券），用 50 元/天小额测试巨量本地推",
                "watch_metric": "douyin_impressions & vouchers_redeemed",
                "execution_mode": "manual_confirm",
            })
        else:
            summary_parts.append("以下为当前查询期的全店经营数字。" if sdata else "已完成当前门店数据核验，请结合右侧仪表盘与规则提示执行下一步动作。")

    if intent == "revenue_decline" and sdata.get("daily_avg_orders") is not None:
        existing_summary = " ".join(summary_parts)
        period_parts = []
        if "日均" not in existing_summary:
            period_parts.append(f"全店日均 {sdata['daily_avg_orders']} 单")
        if "净收入" not in existing_summary and sdata.get("net_revenue_fen") is not None:
            period_parts.append(f"净收入 **¥{sdata['net_revenue_fen']/100:.2f}**")
        if "单均贡献利润" not in existing_summary and sdata.get("avg_contribution_profit_fen") is not None:
            period_parts.append(f"单均贡献利润 **¥{sdata['avg_contribution_profit_fen']/100:.2f}**")
        if "日经营利润" not in existing_summary and sdata.get("daily_operating_profit_fen") is not None:
            profit = sdata["daily_operating_profit_fen"]
            period_parts.append(f"日经营利润 **−¥{abs(profit)/100:.2f}**" if profit < 0 else f"日经营利润 **¥{profit/100:.2f}**")
        if period_parts:
            summary_parts.append("当前查询期" + "，".join(period_parts) + "。以上数字来自本店订单与成本记录。")

    if sdata.get("history_days_present") is not None and sdata["history_days_present"] < 3:
        summary_parts.append(f"【样本不足提示】当前仅有 {sdata['history_days_present']} 天数据（不足 3 天对比门槛），已触发 R008，禁止做长期趋势外推。")

    diag_status = "partial" if (missing_fields or (ops_res and ops_res["status"] == "error")) else "completed"
    return {
        "intent": intent,
        "diagnosis_status": diag_status,
        "decision": guard["decision"],
        "summary": " ".join(summary_parts),
        "findings": findings,
        "rule_hits": guard["rule_hits"],
        "recommended_bundles": recommended_bundles,
        "ads_card": ads_card,
        "actions": actions,
        "missing_fields": sorted(set(missing_fields + guard["missing_fields"])),
        "data_mode": data_mode,
        "snapshot_id": snap,
        "tool_trace": trace,
    }


def run_agent_turn(
    conn: sqlite3.Connection,
    store_id: str,
    data_mode: str,
    message: str,
    start_date: str = DEFAULT_START,
    end_date: str = DEFAULT_END,
    fault_tools: Optional[Set[str]] = None,
    has_time_slot: bool = False,
    llm_config: Optional[Dict[str, Any]] = None,
    owner_id: str = "",
    session_id: Optional[str] = None,
    allow_server_key: bool = True,
) -> Dict[str, Any]:
    cfg = resolve_llm_config(llm_config, allow_server_key=allow_server_key)
    store = get_store(conn, store_id, data_mode)
    if cfg and store:
        agent_trace = []
        try:
            return run_planned_turn(
                conn, store, message, cfg, start_date=start_date, end_date=end_date,
                owner_id=owner_id, session_id=session_id, faults=fault_tools, agent_trace=agent_trace,
            )
        except LLMCallError as exc:
            failure = exc.error_source
        except ValueError as exc:
            if str(exc) == "SESSION_NOT_AVAILABLE":
                raise
            failure = str(exc) if str(exc) in {"AGENT_PLAN_LIMIT", "AGENT_TIME_LIMIT", "TOOL_LIMIT"} else "plan_or_validation_failed"
        except (TypeError, AttributeError, KeyError, IndexError):
            failure = "invalid_model_response"
        staged = any(e["stage"] == "draft_saved" for e in agent_trace)
        connection_failed = failure in {
            "proxy_or_network", "upstream_timeout", "upstream_disconnected", "upstream_connection",
        }
        summary = (
            "现在连不上模型服务，请检查网络连接后重试。已保存的资料还在，没有改价、发券或投放。"
            if connection_failed else
            "这轮没能核对完。没有改价、发券或投放。可以再问一次，或先看右侧本店已有的数。"
        )
        fallback = {
            "intent": "clarification_needed", "diagnosis_status": "partial", "decision": "needs_data",
            "summary": summary + ("已记下的参数还在草稿里，等你确认。" if staged else ""),
            "findings": [], "rule_hits": [], "actions": [], "missing_fields": [],
            "tool_trace": [], "agent_trace": agent_trace + [{"stage": "failure", "reason": failure}],
            "data_mode": data_mode, "snapshot_id": store["snapshot_id"],
            "recommended_bundles": [], "ads_card": None,
        }
    else:
        failure = "llm_not_configured" if not cfg else "store_not_available"
        fallback = run_offline_turn(conn, store_id, data_mode, message, start_date, end_date, fault_tools, has_time_slot)
        fallback["summary"] = "【离线确定性模式】" + fallback["summary"]
    fallback["llm_meta"] = {"used": False, "mode": "degraded", "fallback_reason": failure}
    return fallback
