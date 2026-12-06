"""带种子的独立合成数据生成器。

- 输出 ShopPulse L1 五表 CSV（与项目内 data/sandbox 的 SKU、日期、金额均不同，防止对演示数据过拟合）。
- 每个 profile 有「设计意图」(intended)，生成后由参考计算器校验意图确实成立并远离阈值，否则报错。
- 同一 seed 可完全复现；门禁要求额外跑一个「轮换 holdout seed」，硬编码答案无法通过。
"""
from __future__ import annotations

import csv
import io
import json
import random
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List

from . import refcalc

PROFILES = ("healthy", "subsidy_trap", "ops_breach", "douyin_drop", "weather_shock", "partial_channels",
            "no_fixed_cost", "short_history", "low_sample", "negative_unit", "edge_orders")

_NAMES = {
    "traffic": ["冰美式", "热美式", "冷萃美式", "气泡美式"],
    "core": ["经典拿铁", "丝绒拿铁", "生椰拿铁", "海盐拿铁"],
    "core2": ["燕麦拿铁", "桂花拿铁", "榛果拿铁", "黑糖拿铁"],
    "tea": ["茉莉鲜奶茶", "乌龙鲜奶茶", "栀子奶绿", "红玉奶茶"],
    "hero": ["开心果特调", "杨梅气泡特调", "柚香冷萃特调", "荔枝玫瑰特调"],
    "profit": ["黄油可颂", "海盐贝果", "肉桂卷", "巴斯克蛋糕"],
}
_PRICE = {"traffic": (12, 16), "core": (19, 23), "core2": (22, 26), "tea": (16, 20), "hero": (26, 32), "profit": (12, 16)}
_ROLE = {"traffic": "traffic", "core": "core", "core2": "core", "tea": "core", "hero": "hero", "profit": "profit"}
_PREFIX = {"offline": "OF", "meituan": "MT", "taobao_flash": "TB", "douyin": "DY"}


def _y(f: int) -> str:
    return f"{f / 100:.2f}"


def _csv(header: List[str], rows: List[List[Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue()


def generate(profile: str, seed: int) -> Dict[str, Any]:
    """确定性生成；若某次抽样未满足设计意图则换子流重抽（最多 40 次），结果仍只由 (profile, seed) 决定。"""
    assert profile in PROFILES, profile
    err = None
    for attempt in range(40):
        try:
            return _generate(profile, seed, attempt)
        except AssertionError as e:
            err = e
    raise err


def _generate(profile: str, seed: int, attempt: int) -> Dict[str, Any]:
    rng = random.Random(f"shoppulse-eval:{seed}:{profile}:{attempt}")
    end = date(2026, 3, 1) + timedelta(days=rng.randrange(0, 200))
    days = [end - timedelta(days=13 - i) for i in range(14)]
    cur_start, prev_end = days[7], days[6]

    # ---- SKU 目录（随机 ID / 名称 / 价格）
    letter = rng.choice("DEFGHJKLMNPQRUVWXYZ")
    nums = rng.sample(range(100, 999), 6)
    skus: Dict[str, Dict[str, Any]] = {}
    for (role, names), n in zip(_NAMES.items(), nums):
        lo, hi = _PRICE[role]
        price = rng.randrange(lo * 2, hi * 2 + 1) * 50
        skus[role] = {"sku_id": f"{letter}{n}", "sku_name": rng.choice(names), "price": price,
                      "bom": int(price * rng.uniform(0.18, 0.27) // 10 * 10), "pkg": rng.choice([80, 90, 100, 110, 120, 130]),
                      "merch_role": _ROLE[role], "avail": "available"}
    if profile == "ops_breach":
        skus["core2"]["avail"] = "unavailable"

    active = list(refcalc.CHANNELS)
    imported = ["offline", "meituan"] if profile == "partial_channels" else active
    base = {"offline": rng.randrange(34, 46), "meituan": rng.randrange(18, 26), "taobao_flash": rng.randrange(14, 22), "douyin": rng.randrange(12, 18)}
    cur_mult = {c: 1.0 for c in active}
    if profile == "subsidy_trap":
        cur_mult.update(meituan=2.2, taobao_flash=2.4)
    elif profile == "douyin_drop":
        cur_mult.update(douyin=0.45)
    elif profile == "weather_shock":
        cur_mult = {c: 0.68 for c in active}

    disc_cur = {"subsidy_trap": (1650, 1900), "negative_unit": (2000, 2400)}.get(profile, (0, 300))
    prep_mu, ontime_p = (8.2, 0.92) if profile == "ops_breach" else (3.4, 1.0)

    orders: List[List[Any]] = []
    items: List[List[Any]] = []
    seq = 0

    def add_order(d: date, ch: str, status: str = "completed", n_items: int = None, made: int = 0, in_cur: bool = True,
                  prep: float = None, picks: List[str] = None, free: bool = False, clawback: int = 0):
        nonlocal seq
        seq += 1
        oid = f"{_PREFIX[ch]}-{d:%y%m%d}-{seq:05d}"
        avail = [r for r in skus if skus[r]["avail"] == "available"]
        picks = picks or rng.sample(avail, n_items or (2 if rng.random() < 0.22 else 1))
        lst = 0
        for r in picks:
            s = skus[r]
            unit = 0 if free else (int(s["price"] * 0.85 // 10 * 10) if ch == "douyin" else s["price"])
            qty = 1
            lst += unit * qty
            items.append([oid, ch, s["sku_id"], qty, _y(unit), _y(s["bom"]), _y(s["pkg"])])
        mdisc = psub = tech = ful = opkg = 0
        src = "organic"
        if ch in ("meituan", "taobao_flash") and not free:
            lo, hi = disc_cur if in_cur or profile == "negative_unit" else (0, 300)
            mdisc = min(lst - 100, rng.randrange(lo, hi + 1, 50))
            psub = rng.choice([0, 0, 100, 200])
            ful = rng.randrange(300, 401, 10); opkg = rng.choice([100, 120])
            src = "merchant_funded" if mdisc >= 300 else ("platform_funded" if psub else "organic")
        if profile == "negative_unit" and ch in ("offline", "douyin"):
            mdisc = min(lst - 100, rng.randrange(1500, 1900, 50))
        psub = max(0, min(psub, lst - mdisc - 50))
        paid = lst - mdisc - psub
        net = paid + psub
        if ch in ("meituan", "taobao_flash"):
            tech = int(net * 0.08 + 0.5)
        elif ch == "douyin":
            tech = int(net * 0.06 + 0.5)
        refund = paid if status == "refunded" else 0
        claw = (psub if status == "refunded" else 0) or clawback
        p = prep if prep is not None else round(max(1.5, rng.gauss(prep_mu, 0.5)), 1)
        ont = 1 if rng.random() < ontime_p else 0
        sold = (d - timedelta(days=rng.randrange(0, 4))).isoformat() if ch == "douyin" else ""
        red = d.isoformat() if ch == "douyin" and status != "unredeemed_voucher" else ""
        if status == "unredeemed_voucher":
            p, ont = "", ""
        orders.append([oid, d.isoformat(), ch, status, _y(paid), _y(psub), _y(mdisc), _y(refund), _y(claw), _y(tech),
                       _y(ful), _y(opkg), "0.00", made, p, ont, sold, red, src])

    if profile == "edge_orders":
        d = days[10]
        for day in days[7:]:
            for _ in range(3):
                add_order(day, "offline", n_items=1)
        add_order(d, "meituan", picks=["traffic", "profit", "tea"])            # 多 SKU 分摊
        add_order(d, "meituan", status="refunded", made=1, n_items=1)          # 已制作退款：保留成本
        add_order(d, "meituan", status="refunded", made=0, n_items=1)          # 未制作退款：无成本
        add_order(d, "taobao_flash", n_items=2, clawback=150)                  # 补贴回收
        add_order(d, "taobao_flash", picks=["traffic", "traffic"], free=True)  # 全额赠品单
        add_order(d, "douyin", status="unredeemed_voucher", n_items=1)         # 已售未核销
        add_order(d, "douyin", n_items=1)
        add_order(days[11], "douyin", n_items=2)
    elif profile == "low_sample":
        for i, day in enumerate(days[8:12]):
            for ch in (("offline", "meituan") if i % 2 == 0 else ("taobao_flash", "douyin")):
                add_order(day, ch, n_items=1, prep=round(rng.uniform(8.1, 9.0), 1))
    else:
        for i, day in enumerate(days):
            in_cur = i >= 7
            if profile == "short_history" and i < 12:
                continue
            for ch in imported:
                n = max(2, round(base[ch] * (cur_mult[ch] if in_cur else 1.0) * rng.uniform(0.92, 1.08)))
                for _ in range(n):
                    r = rng.random()
                    st = "refunded" if r < 0.012 else ("unredeemed_voucher" if ch == "douyin" and r < 0.08 else "completed")
                    add_order(day, ch, status=st, made=int(rng.random() < 0.5), in_cur=in_cur)

    # ---- 运营/流量日表
    ops: List[List[Any]] = []
    ped = rng.randrange(70, 95)
    for i, day in enumerate(days):
        in_cur = i >= 7
        weather, campus = "sunny", "normal"
        if profile == "weather_shock" and in_cur:
            weather, campus = "heavy_rain", "exam_week"
        stock = "normal"
        if profile == "ops_breach" and in_cur:
            stock = "out_of_stock"
        elif profile == "low_sample":
            stock = ""
        elif profile == "subsidy_trap" and in_cur:
            stock = "below_reorder"
        for ch in imported:
            imp = vis = sold = red = ""
            ad = 0
            if ch != "offline":
                imp = round({"meituan": 4600, "taobao_flash": 3100, "douyin": 12000}[ch] * (cur_mult[ch] if in_cur else 1.0) * rng.uniform(0.95, 1.05))
                vis = round(imp * 0.08)
            if ch == "douyin":
                sold = round(base[ch] * (cur_mult[ch] if in_cur else 1.0) * 1.3); red = round(sold * 0.72)
                ad = 2000 if profile == "healthy" else 0
            bad_n = rng.randrange(22, 40)
            bad = round(bad_n * (0.13 if profile == "ops_breach" and in_cur else 0.02))
            ops.append([day.isoformat(), ch, imp, vis, sold, red, _y(ad), bad, bad_n, stock, "0.021", campus, weather,
                        ped - (30 if weather == "heavy_rain" else 0)])

    fixed = "" if profile == "no_fixed_cost" else {"healthy": 16500, "douyin_drop": 15000, "weather_shock": 15500}.get(profile, rng.randrange(17000, 21001, 500))
    opdays = rng.choice([26, 30, 31])
    planned_ad = 30 if profile == "healthy" else 0
    name = f"评测门店·{rng.choice(['槐序', '半夏', '栖迟', '云栈', '青柠', '拾野'])}{rng.choice(['咖啡', '茶咖', '咖啡茶饮'])}（{profile}）"
    files = {
        "store_profile": _csv(["store_name", "active_channels", "monthly_fixed_cost_yuan", "operating_days_per_month", "planned_daily_ad_spend_yuan"],
                              [[name, ",".join(active), fixed, opdays, planned_ad]]),
        "sku_master": _csv(["sku_id", "sku_name", "retail_price_yuan", "bom_cost_yuan", "packaging_cost_yuan", "merch_role", "availability_status"],
                           [[s["sku_id"], s["sku_name"], _y(s["price"]), _y(s["bom"]), _y(s["pkg"]), s["merch_role"], s["avail"]] for s in skus.values()]),
        "orders": _csv(["external_order_id", "biz_date", "channel", "order_status", "consumer_paid_yuan", "platform_subsidy_yuan",
                        "merchant_discount_yuan", "refund_yuan", "subsidy_clawback_yuan", "platform_tech_fee_yuan", "merchant_fulfillment_fee_yuan",
                        "order_packaging_yuan", "other_var_cost_yuan", "is_made_before_refund", "prep_minutes", "is_on_time",
                        "voucher_sold_date", "voucher_redeemed_date", "subsidy_source"], orders),
        "order_items": _csv(["external_order_id", "channel", "sku_id", "qty", "unit_price_yuan", "unit_bom_cost_yuan_at_order",
                             "unit_packaging_cost_yuan_at_order"], items),
        "ops_traffic_daily": _csv(["biz_date", "channel", "impressions", "visits", "vouchers_sold", "vouchers_redeemed", "daily_ad_spend_yuan",
                                   "bad_reviews_count", "bad_review_sample_size", "stock_status", "waste_rate", "campus_calendar", "weather",
                                   "pedestrian_index"], ops),
    }
    meta = {
        "dataset": profile, "seed": seed, "store_name": name,
        "curr_start": cur_start.isoformat(), "curr_end": end.isoformat(),
        "prev_start": days[0].isoformat(), "prev_end": prev_end.isoformat(),
        "sku": {r: s["sku_id"] for r, s in skus.items()}, "sku_name": {r: s["sku_name"] for r, s in skus.items()},
    }
    golden = refcalc.golden_for(refcalc.parse_dataset(files), meta["curr_start"], meta["curr_end"])
    golden["sku"] = {r: {"sku_id": s["sku_id"], "sku_name": s["sku_name"], "retail_price_fen": s["price"], "bom_cost_fen": s["bom"],
                         "packaging_cost_fen": s["pkg"], "availability_status": s["avail"]} for r, s in skus.items()}
    # 页面导入后默认统计窗口为「导入数据的完整日期跨度」，浏览器走查按此口径核对
    fs = refcalc.golden_for(refcalc.parse_dataset(files), meta["prev_start"], meta["curr_end"])
    golden["full_span"] = {"start": meta["prev_start"], "end": meta["curr_end"], "summary": fs["summary"], "douyin": fs["douyin"]}
    _check_intent(profile, golden)
    return {"meta": meta, "files": files, "golden": golden}


def _check_intent(profile: str, g: Dict[str, Any]) -> None:
    """设计意图自检：保证每个数据集确实落在目标情景且远离阈值边界（避免舍入争议）。"""
    s, o, gr = g["summary"], g["ops"], g["guardrail_historical"]
    ap = s["avg_contribution_profit_fen"]

    def need(cond: bool, msg: str):
        if not cond:
            raise AssertionError(f"数据集 {profile} 未满足设计意图：{msg}")

    if ap is not None:
        need(abs(ap) > 40 and abs(ap - 400) > 40, f"单均贡献利润 {ap} 过于接近 0/400 阈值")
    if o["avg_prep_minutes"] is not None:
        need(abs(o["avg_prep_minutes"] - 6.0) > 0.8, "出杯时长过于接近 6.0")
    if profile == "healthy":
        need(gr["decision"] == "approved" and s["daily_operating_profit_fen"] > 2000 and s["dynamic_break_even_orders"] < s["daily_avg_orders"], "应健康盈利")
        need(g["douyin"]["redeemed_contribution_profit_pre_ad_fen"] > 400, "抖音单均利润应 > 4 元")
    elif profile == "subsidy_trap":
        need(g["delta"]["orders_delta"] > 0 and s["daily_operating_profit_fen"] < 0 and s["dynamic_break_even_orders"] > s["daily_avg_orders"], "应增单不增利且亏损")
        need("R006" in gr["rule_ids"], "应命中 R006")
    elif profile == "ops_breach":
        need(set(g["ops_blocking_rule_ids"]) == {"R003", "R004", "R005"} and gr["decision"] == "blocked", "应三重熔断")
        need(o["on_time_rate"] < 0.96 and "R011" in gr["rule_ids"], "准时率/差评率应明显越线")
    elif profile == "douyin_drop":
        need(g["douyin"]["impressions_delta_pct"] < -0.4 and g["delta"]["channel_shares"]["douyin"]["negative_delta_share"] > 0.6, "下滑应主要来自抖音")
        need(gr["decision"] == "approved", "履约应健康")
    elif profile == "weather_shock":
        need(g["context"]["weather"] == "heavy_rain" and g["delta"]["orders_delta_pct"] < -0.2 and not g["ops_blocking_rule_ids"], "应为外部冲击且履约健康")
    elif profile == "partial_channels":
        need(s["daily_operating_profit_fen"] is None and s["dynamic_break_even_orders"] is None and s["missing_channels"] == ["douyin", "taobao_flash"], "应触发部分渠道保护")
    elif profile == "no_fixed_cost":
        need(s["dynamic_break_even_orders"] is None and "FIXED_COST_MISSING" in s["warnings"], "应缺固定成本")
    elif profile == "short_history":
        need(s["history_days_present"] == 2 and "R008" in gr["rule_ids"], "应仅 2 天历史")
    elif profile == "low_sample":
        need(gr["decision"] == "needs_data" and "R003" not in gr["rule_ids"] and o["prep_sample_size"] < 10, "样本不足应 UNKNOWN 而非 R003")
    elif profile == "negative_unit":
        need(ap < 0 and "R001" in gr["rule_ids"] and s["dynamic_break_even_orders"] is None, "单均利润应为负")
    elif profile == "edge_orders":
        need(s["history_days_present"] >= 3, "边界订单集需 ≥3 天")


def write_all(out_dir: Path, seed: int, profiles=PROFILES) -> Dict[str, Any]:
    out_dir = Path(out_dir)
    index = {"seed": seed, "datasets": []}
    for p in profiles:
        g = generate(p, seed)
        d = out_dir / "datasets" / p
        d.mkdir(parents=True, exist_ok=True)
        for f, text in g["files"].items():
            (d / f"{f}.csv").write_text(text, encoding="utf-8")
        (d / "dataset.json").write_text(json.dumps(g["meta"], ensure_ascii=False, indent=1), encoding="utf-8")
        (out_dir / "golden").mkdir(parents=True, exist_ok=True)
        (out_dir / "golden" / f"{p}.json").write_text(json.dumps(g["golden"], ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        index["datasets"].append(p)
    (out_dir / "index.json").write_text(json.dumps(index, indent=1), encoding="utf-8")
    return index
