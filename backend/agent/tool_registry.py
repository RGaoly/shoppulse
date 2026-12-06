import re
import uuid
from datetime import date, datetime
from decimal import Decimal, ROUND_CEILING
from zoneinfo import ZoneInfo
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.agent.llm_client import minimize_text
from backend.core.documents import search_documents
from backend.core.experiments import Strategy, list_strategies, make_strategy, validate_evidence
from backend.core.finance import compute_dynamic_break_even, yuan_to_fen
from backend.core.goals import assess_timing, current_goals, find_conflicts, observation_dates
from backend.core.guardrails import evaluate_guardrails
from backend.core.model import Parameter, parameters
from backend.core.tools import (
    tool_get_campus_and_market_context,
    tool_get_channel_and_ops_breakdown,
    tool_get_douyin_local_funnel,
    tool_get_store_sales_overview,
    tool_simulate_pricing_and_ads_plan,
)

Money = Annotated[float, Field(ge=0, le=1e9, allow_inf_nan=False)]
SignedMoney = Annotated[float, Field(ge=-1e9, le=1e9, allow_inf_nan=False)]
Ratio = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0, le=100_000_000)]
Channel = Literal["offline", "meituan", "taobao_flash", "douyin"]
ALLOWED_FIELDS = {
    "rent_monthly_yuan", "monthly_fixed_cost_yuan", "monthly_labor_cost_yuan",
    "operating_days_per_month", "planned_daily_ad_spend_yuan",
    "avg_contribution_profit_yuan", "daily_orders", "incremental_ratio",
}


class ParameterSourceError(ValueError):
    def __init__(self, code, index, field):
        super().__init__(code)
        self.field = ["entries", index, field]


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Dates(Args):
    start_date: str
    end_date: str


class Sales(Dates):
    channel: Literal["all", "offline", "meituan", "taobao_flash", "douyin"] = Field("all", description="offline 表示线下到店和堂食，all 是所有渠道合计；续问同一渠道时沿用此前渠道。")
    compare_to: Literal["previous_period", "last_week_same_days"] = "previous_period"


class Ops(Dates):
    dimension: Literal["all", "channel_funnel", "sku_matrix", "ops_inventory"] = "all"


class Funnel(Dates):
    sku: Annotated[str, Field(pattern=r"^(all|sku_\d+)$")] = "all"


class Catalog(Args):
    pass


class ReviewQuery(Args):
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=20)] = 8


class ModelQuery(Args):
    key_prefix: Annotated[str, Field(pattern=r"^[a-z0-9_.]+$", max_length=96)] | None = None
    on_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=40)] = 40


class DocumentSearch(Args):
    terms: Annotated[list[Annotated[str, Field(min_length=1, max_length=60)]], Field(max_length=8)] = Field(default_factory=list)
    document_id: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None
    offset: Annotated[int, Field(ge=0)] = 0


class ObservationComparison(Args):
    first_window: Annotated[str, Field(pattern=r"^hourly\.[a-z0-9_.]{1,90}$")]
    second_window: Annotated[str, Field(pattern=r"^hourly\.[a-z0-9_.]{1,90}$")]


class BundleItem(Args):
    sku: Annotated[str, Field(pattern=r"^sku_\d+$")]
    qty: Annotated[int, Field(ge=1, le=100)] = 1


class Bundle(Args):
    channel: Channel
    items: Annotated[list[BundleItem], Field(min_length=1, max_length=10)]
    price_yuan: Money
    merchant_discount_yuan: Money = 0
    platform_subsidy_yuan: Money = 0
    platform_tech_fee_rate: Ratio
    fulfillment_fee_yuan: Money
    order_packaging_yuan: Money


class Ads(Dates):
    budget_yuan: Money
    goal: Literal["breakeven_calc", "scenario_sim", "go_no_go"] = "breakeven_calc"
    attributed_redemptions: Count | None = None
    incremental_ratio: Ratio | None = None


class StoreBreakEven(Args):
    contribution_margin_rate: Annotated[float, Field(ge=-1, le=1, allow_inf_nan=False)] | None = Field(None, description="已扣全部变动成本及费用的综合贡献利润率，不与毛利及费用率重复使用")
    gross_margin_rate: Ratio | None = Field(None, description="扣商品变动成本后毛利率，尚未扣额外变动费用")
    additional_variable_fee_rate: Ratio | None = Field(None, description="未计入商品成本的变动费用占营业额比例")
    avg_contribution_profit_yuan: SignedMoney | None = None
    monthly_fixed_cost_yuan: Money | None = None
    operating_days_per_month: Annotated[int, Field(ge=1, le=31)] | None = None
    planned_daily_ad_spend_yuan: Money | None = None


class OwnerGoal(Args):
    source_quote: Annotated[str, Field(min_length=1, max_length=500)]
    period_text: Annotated[str, Field(min_length=1, max_length=40)]
    weekdays_only: bool = False
    window_start: Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")] | None = None
    window_end: Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")] | None = None
    target_orders: Annotated[int, Field(ge=1, le=1_000_000)] | None = None
    target_order_scope: Literal["period", "per_day"] | None = None
    target_incremental_profit_yuan: SignedMoney | None = None
    profit_scope: Literal["per_day", "period"] | None = None
    no_loss: bool = False
    budget_yuan: Money | None = None
    labor: Literal["unspecified", "no_additional_staff"] = "unspecified"
    constraints: Annotated[list[Annotated[str, Field(min_length=1, max_length=80)]], Field(max_length=4)] = Field(default_factory=list)


class EvaluateGoal(StoreBreakEven):
    goal_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9]{1,40}$")]


class RememberFact(Args):
    field: str
    value: SignedMoney
    basis: Literal["merchant_stated", "assumption"]
    source_quote: Annotated[str, Field(min_length=1, max_length=160)]


class ModelUpdate(Args):
    return_receipt: bool = Field(False, description="纯录入请求且本批覆盖全部资料时选 true。校验后直接提交待确认记录并返回服务端回执。还需计算、解释或规划时选 false。")
    entries: Annotated[list[Parameter], Field(min_length=1, max_length=16)]


class Action(Args):
    kind: Literal["investigate", "promotion", "advertising", "prohibited"]
    text: Annotated[str, Field(min_length=1, max_length=240)]
    evidence: Annotated[list[str], Field(max_length=8)] = Field(default_factory=list)


class Finish(Args):
    intent: Literal["revenue_decline", "profit_erosion", "break_even_check", "ads_decision",
                    "bundle_or_pricing", "inventory_check", "clarification_needed", "business_advice"]
    status: Literal["completed", "partial", "needs_clarification"]
    compliance: Literal["allowed", "prohibited"]
    summary: Annotated[str, Field(min_length=1, max_length=2400)]
    presentation: Literal["narrative", "receipt"] = Field("narrative", description="纯录入可选 receipt，读取及解释必须选 narrative，服务端生成回执。建议、策略及解释须选 narrative。")
    result_refs: Annotated[list[str], Field(max_length=16)] = Field(default_factory=list,
        description="选择回答所需的 number_refs 键，服务端会附上实际字段和数值。summary 可只写简短定性说明。")
    actions: Annotated[list[Action], Field(max_length=4)] = Field(default_factory=list)


CONTRACTS = {
    "get_store_sales_overview": (Sales, "计算指定期间、渠道的销售、贡献利润、相邻等长对比和保本。"),
    "get_channel_and_ops_breakdown": (Ops, "查询渠道订单变化、商品表现、出杯、准时率和库存。"),
    "get_douyin_local_funnel": (Funnel, "查询抖音漏斗，或查询包含指定 SKU 的订单经济指标；商品级曝光等不可用。"),
    "get_campus_and_market_context": (Dates, "只读取门店已导入的天气和商圈数据，不查询实时天气。"),
    "list_catalog": (Catalog, "取得当前门店的商品名、短期 SKU 引用、售价、成本与可售状态。"),
    "search_store_documents": (DocumentSearch, "查本店已授权文档。terms 填多个短关键词，匹配越多越靠前。也可指定 document_id、不填词按顺序阅读正文，next_offset 用于继续。返回文档名、段落和原文。"),
    "compare_attention_rates": (ObservationComparison, "按两段已保存的现场计数计算看向店内人次/路过人次和百分点差。先读取 hourly 记录，窗口参数填去掉指标后缀的共同键前缀。只解释汇总，不推算逐人转化。"),
    "get_business_model": (ModelQuery, "读取本店事实与假设；可按 key_prefix 或生效日期 on_date 筛选。有 next_offset 时继续翻页。"),
    "record_merchant_parameters": (ModelUpdate, "记录有来源和适用周期的档案、SKU、小时观察、成本、渠道或待验证假设。同一观察窗口的汇总计数用 hourly. 前缀和独立字段存储，时段写在键或证据中；假设用 hypothesis.。用户陈述的 evidence 必须是本轮原文，不能自称已确认或实际账本。"),
    "simulate_strategy": (Strategy, "根据同等时段的基线与预测总订单、扣优惠后收入、变动成本和额外预算（分）算增量利润并保存候选。须引用本店已保存的参数 record_id；预测是假设。单个观测窗口不能代表全天；阐明限制。不能确认、执行或录入实际值。"),
    "review_experiments": (ReviewQuery, "读取本店手工实验和已经录入的实际反馈、利润误差及成本/支出偏差，不能修改实验。"),
    "simulate_bundle": (Bundle, "按给定 SKU、渠道费率、包材和优惠计算假设促销方案，不执行。"),
    "simulate_ads": (Ads, "以该店抖音核销贡献利润和指定预算算保本或假设广告场景，不执行。"),
    "simulate_store_break_even": (StoreBreakEven, "从已知经营模型或显式假设推算日保本线，不写入账本。"),
    "register_owner_goal": (OwnerGoal, "把店主本轮原话整理成待确认目标。source_quote 必须是本轮原文，每个数字、时段和约束都要出现在引文里。只保存为 pending，不能确认，也不能执行。"),
    "evaluate_owner_goal": (EvaluateGoal, "按已保存的待确认目标计算时段、数据缺口、保本和目标缺口。缺销售流水、固定成本或单均贡献时保持未知。假设必须在本轮原话里角色相符；不要沿用上一轮没再说的费率，不要把预算或目标利润当成成本。"),
    "remember_business_fact": (RememberFact, "只记录本轮店主明确陈述的数值或假设，source_quote 必须原文，金额默认元；incremental_ratio 为小数。"),
    "finish_turn": (Finish, "提交结论。每个数值必须用 [[e1.metric]] 形式引用实际提供的证据键，禁止手写数字。推广或投广动作必须引用方案证据 ID。"),
}


def tool_definitions():
    return [
        {"type": "function", "function": {"name": name, "description": description,
                                         "parameters": model.model_json_schema()}}
        for name, (model, description) in CONTRACTS.items()
    ]


def _dates(args):
    start, end = date.fromisoformat(args.start_date), date.fromisoformat(args.end_date)
    if start.isoformat() != args.start_date or end.isoformat() != args.end_date or not 0 <= (end - start).days <= 365:
        raise ValueError("INVALID_DATE_RANGE")
    return start.isoformat(), end.isoformat()


def _catalog(conn, store):
    rows = conn.execute(
        """SELECT sku_id, sku_name, retail_price_fen, current_bom_cost_fen,
                  current_packaging_cost_fen, availability_status
           FROM sku_master WHERE store_id=? ORDER BY sku_id LIMIT 100""",
        (store["store_id"],),
    )
    return {f"sku_{i}": dict(row) for i, row in enumerate(rows, 1)}


def _result(data, *, missing=(), warnings=()):
    return {"status": "partial" if missing else "ok", "error_code": None, "data": data,
            "missing_fields": list(missing), "warnings": list(warnings)}


def outbound_parameters(records, *, include_ids=False):
    excluded = {"evidence", "snapshot_id", "recorded_at"}
    if not include_ids:
        excluded.add("record_id")
    public = []
    for record in records:
        if set(record["key"].split(".")) & {"contact", "phone", "mobile", "email", "address"}:
            continue
        filtered = {k: v for k, v in record.items() if k not in excluded}
        value = filtered.get("value")
        if isinstance(value, str):
            filtered["value"] = minimize_text(value, 120)
        elif type(value) in (int, float) and value == int(value):
            if minimize_text(str(int(value)), 120) != str(int(value)):
                filtered["value"] = "[已脱敏]"
                filtered["estimate_range"] = None
        public.append(filtered)
    return public


def observation_window_label(prefix):
    compact = re.fullmatch(r"hourly\.(\d{8})_([01]\d|2[0-3])([01]\d|2[0-3])", prefix)
    if compact:
        day, start, end = compact.groups()
        return f"{day[:4]}-{day[4:6]}-{day[6:]} {start}:00–{end}:00"
    return prefix.removeprefix("hourly.")


def compare_attention_rates(records, first, second):
    if first == second:
        raise ValueError("DISTINCT_WINDOWS_REQUIRED")
    windows = []
    for prefix in (first, second):
        counts = {}
        dates = set()
        for row in records:
            if not row["key"].startswith((prefix + "_", prefix + ".")):
                continue
            suffix = row["key"][len(prefix) + 1:]
            if suffix in {"look_in", "signboard_viewers", "attention", "noticed"}:
                field = "attention"
            elif suffix in {"footfall", "passersby", "passers_by", "passers"}:
                field = "footfall"
            else:
                continue
            if field in counts:
                raise ValueError("AMBIGUOUS_OBSERVATION_WINDOW")
            counts[field] = row["value"]
            dates.add((row.get("valid_from"), row.get("valid_through")))
        if set(counts) != {"attention", "footfall"} or len(dates) != 1:
            raise ValueError("INCOMPLETE_OBSERVATION_WINDOW")
        if (any(type(v) not in (int, float) for v in counts.values())
                or counts["footfall"] <= 0 or not 0 <= counts["attention"] <= counts["footfall"]):
            raise ValueError("INVALID_OBSERVATION_COUNTS")
        windows.append({"window": prefix, **counts, "attention_rate": counts["attention"] / counts["footfall"]})
    difference = windows[1]["attention_rate"] - windows[0]["attention_rate"]
    lines = [f"{observation_window_label(w['window'])} 看向店内 {w['attention']:g} 人次，"
             f"门外客流 {w['footfall']:g} 人次，关注率 {w['attention_rate']:.2%}" for w in windows]
    comparison = "；".join(lines) + "。"
    if difference:
        higher = second if difference > 0 else first
        comparison += f"{observation_window_label(higher)} 较高，相差 {abs(difference) * 100:.2f} 个百分点。"
    else:
        comparison += "两个窗口关注率相同，相差 0.00 个百分点。"
    comparison += "驻足后购买的概率无法从汇总人次推算。要估计它，需记录同一批驻足者中有多少人随后购买。"
    return {"comparison": comparison, "first": windows[0], "second": windows[1], "absolute_gap_points": abs(difference) * 100,
            "higher_window": second if difference > 0 else first if difference < 0 else "equal",
            "basis": "时段汇总人次，无法据此计算驻足者后续购买的概率"}


_ROLE_MARK = {
    "monthly_fixed_cost_yuan": ("固定", "房租", "租金"),
    "gross_margin_rate": ("毛利",),
    "additional_variable_fee_rate": ("费用", "费率", "扣点"),
    "contribution_margin_rate": ("贡献率", "贡献利润率"),
    "avg_contribution_profit_yuan": ("单均", "每单", "每杯贡献", "客单"),
    "planned_daily_ad_spend_yuan": ("广告", "投广", "推广费"),
}


def _quoted_forms(field, value):
    number = Decimal(str(value))
    if field.endswith("_rate"):
        percent = (number * 100).quantize(Decimal("0.01"))
        shown = str(int(percent)) if percent == percent.to_integral_value() else format(percent.normalize(), "f")
        return (
            re.compile(rf"(?<!\d){re.escape(shown)}(?:\.0+)?\s*[%％]"),
            re.compile(rf"(?<!\d){re.escape(format(number.normalize(), 'f'))}(?!\d)"),
        )
    if number == number.to_integral_value():
        return (re.compile(rf"(?<!\d){re.escape(str(int(number)))}(?!\d)"),)
    return (re.compile(rf"(?<!\d){re.escape(format(number.normalize(), 'f'))}(?!\d)"),)


def _scenario_quote_supports(field, value, text):
    """A scenario input is allowed only when this turn's wording gives it that role."""
    for pattern in _quoted_forms(field, value):
        for match in pattern.finditer(text):
            if field == "operating_days_per_month":
                before = text[max(0, match.start() - 8):match.start()]
                follows_day = text[match.end():match.end() + 2].startswith("天")
                if follows_day or ("营业" in before and "营业额" not in before):
                    return True
                continue
            window = text[max(0, match.start() - 16):match.end() + 16]
            if any(mark in window for mark in _ROLE_MARK.get(field, ())):
                return True
    return False


def _quoted_numbers(quote):
    values = set()
    for match in re.finditer(r"-?\d+(?:,\d{3})*(?:\.\d+)?\s*(?:万|%)?", quote):
        raw = match.group().strip().replace(",", "")
        scale = 10000 if raw.endswith("万") else Decimal("0.01") if raw.endswith("%") else 1
        values.add(Decimal(raw.rstrip("万%").strip()) * scale)
    digits = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
    for match in re.finditer(r"(?<![零一二两三四五六七八九十百千万亿])([零一二两三四五六七八九])(?=名|人|座|位|杯|批|单)", quote):
        values.add(Decimal(digits[match[1]]))
    return values


def _remember(session, args, user_text):
    quote = args.source_quote.strip()
    values = _quoted_numbers(quote)
    if args.field not in ALLOWED_FIELDS or not quote or quote not in user_text or Decimal(str(args.value)) not in values:
        raise ValueError("FACT_NOT_EXPLICIT_IN_CURRENT_MESSAGE")
    if args.field == "operating_days_per_month" and not (1 <= args.value <= 31 and args.value.is_integer()):
        raise ValueError("INVALID_BUSINESS_VALUE")
    if args.field == "incremental_ratio" and not 0 <= args.value <= 1:
        raise ValueError("INVALID_BUSINESS_VALUE")
    if args.field != "avg_contribution_profit_yuan" and args.value < 0:
        raise ValueError("INVALID_BUSINESS_VALUE")
    session.changes[args.field, args.basis] = {"value": args.value, "snapshot": session.snapshot_id}
    return _result({"field": args.field, "basis": args.basis, "value": args.value})


_LABOR_PHRASES = ("不加人", "不加员工", "不增加人", "不要加人", "不招人", "人手不增加", "不增加人手")


def _accept_scenario(conn, store, args, user_text):
    supplied = args.model_dump(exclude_none=True)
    supplied.pop("goal_id", None)
    stored_basis = {}
    current_date = date.today().isoformat()
    confirmed = [p for p in parameters(conn, store["store_id"]) if p["confirmation"] == "confirmed"
                 and p["snapshot_id"] == store["snapshot_id"] and type(p["value"]) in (int, float)
                 and (not p["valid_from"] or p["valid_from"] <= current_date)
                 and (not p["valid_through"] or p["valid_through"] >= current_date)]
    scenario_fields = set(_ROLE_MARK) | {"operating_days_per_month"}
    for field, value in supplied.items():
        if field not in scenario_fields:
            continue
        if _scenario_quote_supports(field, value, user_text):
            continue
        matches = [p for p in confirmed if p["key"].split(".")[-1] == field]
        if len(matches) == 1 and value == matches[0]["value"]:
            stored_basis[field] = matches[0]["source"]
            continue
        if field == "planned_daily_ad_spend_yuan" and value == 0 and store["planned_daily_ad_spend_fen"] == 0:
            args = args.model_copy(update={field: None})
            continue
        raise ValueError("UNSUPPORTED_SCENARIO_INPUT")
    return args, stored_basis


def _goal_payload(args, user_text):
    quote = args.source_quote.strip()
    if not quote or quote not in user_text or args.period_text not in quote:
        raise ValueError("GOAL_QUOTE_MISMATCH")
    if (args.window_start is None) != (args.window_end is None):
        raise ValueError("INVALID_GOAL_WINDOW")
    for clock in (args.window_start, args.window_end):
        if clock and clock not in quote:
            raise ValueError("GOAL_QUOTE_MISMATCH")
    if args.weekdays_only and "工作日" not in quote:
        raise ValueError("GOAL_QUOTE_MISMATCH")
    if args.no_loss and "不亏" not in quote:
        raise ValueError("GOAL_QUOTE_MISMATCH")
    if args.labor == "no_additional_staff" and not any(phrase in quote for phrase in _LABOR_PHRASES):
        raise ValueError("GOAL_QUOTE_MISMATCH")
    for constraint in args.constraints:
        if constraint not in quote:
            raise ValueError("GOAL_QUOTE_MISMATCH")
    if (args.target_orders is None) != (args.target_order_scope is None):
        raise ValueError("GOAL_SCOPE_REQUIRED")
    if (args.target_incremental_profit_yuan is None) != (args.profit_scope is None):
        raise ValueError("GOAL_SCOPE_REQUIRED")
    if args.target_orders is None and args.target_incremental_profit_yuan is None and not args.no_loss and args.budget_yuan is None:
        raise ValueError("GOAL_TARGET_REQUIRED")
    for field in ("target_orders", "target_incremental_profit_yuan", "budget_yuan"):
        value = getattr(args, field)
        if value is not None and Decimal(str(value)) not in _quoted_numbers(quote):
            raise ValueError("GOAL_QUOTE_MISMATCH")
    payload = args.model_dump()
    payload["source_quote"] = quote
    payload["execution"] = "awaiting_owner"
    return payload


def _active_goal(session, conn, store, goal_id):
    for goal in session.goals:
        if goal["goal_id"] == goal_id:
            return goal
    for goal in current_goals(conn, store["store_id"]):
        if goal["goal_id"] == goal_id:
            return goal
    raise ValueError("UNKNOWN_GOAL")


def goal_budget_fen(session, conn, store):
    goals = [goal for goal in [*session.goals, *current_goals(conn, store["store_id"])]
             if goal.get("budget_yuan") is not None and goal.get("status", "pending") != "revoked"]
    if not goals:
        return None
    return min(yuan_to_fen(goal["budget_yuan"]) for goal in goals)


def _evaluate_goal(conn, store, session, args, user_text):
    if store["data_mode"] != "merchant":
        raise ValueError("MERCHANT_MODE_REQUIRED")
    goal = _active_goal(session, conn, store, args.goal_id)
    args, stored_basis = _accept_scenario(conn, store, args, user_text)
    result = _break_even(store, session, args)
    data = result["data"]
    data["input_basis"].update(stored_basis)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    records = parameters(conn, store["store_id"])
    hours = {row["key"].split(".")[-1]: row["value"] for row in records
             if row["key"] in {"hours.open_time", "hours.close_time", "hours.menu_switch"}
             and isinstance(row["value"], str)}
    timing = assess_timing(today, hours, {"start": goal.get("window_start"), "end": goal.get("window_end")},
                           weekdays_only=bool(goal.get("weekdays_only")))
    sales = conn.execute("SELECT COUNT(*) FROM orders_fact WHERE store_id=?", (store["store_id"],)).fetchone()[0]
    passages = [dict(row) for row in conn.execute(
        """SELECT d.title AS title, p.position AS position, p.content AS content
           FROM merchant_documents d JOIN merchant_document_passages p ON p.document_id = d.id
           WHERE d.store_id=? ORDER BY p.position LIMIT 40""",
        (store["store_id"],),
    )]
    missing = list(result["missing_fields"])
    blocked = []
    if not sales:
        missing.append("sales_history")
        blocked.append("order_gap")
    contribution = (data.get("scenario_inputs") or {}).get("avg_contribution_profit_yuan")
    if goal.get("target_incremental_profit_yuan") is not None and not contribution:
        blocked.append("orders_from_profit")
        if "avg_contribution_profit_yuan" not in missing:
            missing.append("avg_contribution_profit_yuan")
    if data.get("daily_break_even_revenue_fen") is None and "monthly_fixed_cost_yuan" not in missing and not contribution:
        missing.append("break_even_inputs")
    inputs = dict(data.get("scenario_inputs") or {})
    input_basis = dict(data.get("input_basis") or {})
    if inputs.get("planned_daily_ad_spend_yuan") == 0 and input_basis.get("planned_daily_ad_spend_yuan") == "store_profile":
        inputs.pop("planned_daily_ad_spend_yuan", None)
        input_basis.pop("planned_daily_ad_spend_yuan", None)
    note = ("保本额只在本轮写明的假设下成立，换费率或毛利率都会变。"
            if data.get("daily_break_even_revenue_fen") is not None else
            "费用率、固定成本或单均贡献本轮没有给出，保本额不能确定，也不沿用其他轮次的数字。")
    if input_basis.get("operating_days_per_month") == "store_profile":
        note += "营业天数来自门店建档，不是本轮确认的实测天数。"
    dates = observation_dates(records)
    orders_needed = None
    if goal.get("target_incremental_profit_yuan") and contribution:
        orders_needed = int((Decimal(str(goal["target_incremental_profit_yuan"])) / Decimal(str(contribution))
                             ).to_integral_value(rounding=ROUND_CEILING))
    payload = {
        **timing,
        "sales_orders": sales,
        "latest_observation_date": dates[-1] if dates else None,
        "target_orders": goal.get("target_orders"),
        "target_incremental_profit_yuan": goal.get("target_incremental_profit_yuan"),
        "budget_yuan": goal.get("budget_yuan"),
        "daily_break_even_revenue_fen": data.get("daily_break_even_revenue_fen"),
        "break_even_orders": data.get("break_even_orders"),
        "order_gap": None,
        "orders_needed_for_profit": orders_needed,
        "conflicts": find_conflicts(records, passages),
        "conclusions_blocked": blocked,
        "missing_fields": sorted(set(missing)),
        "sensitivity_note": note,
        "input_basis": input_basis,
        "scenario_inputs": inputs,
        "field_basis": {
            "local_date": "calendar", "next_applicable_date": "calendar",
            "window_start": "owner_stated_plan", "window_end": "owner_stated_plan",
            "open_time": "user_stated", "close_time": "user_stated", "menu_switch": "user_stated",
            "daily_break_even_revenue_fen": "calculated", "break_even_orders": "calculated",
            "orders_needed_for_profit": "simulation_assumption", "sales_orders": "observed",
            "latest_observation_date": "observed", "target_orders": "owner_stated_plan",
            "target_incremental_profit_yuan": "owner_stated_plan", "budget_yuan": "owner_stated_plan",
        },
    }
    return _result(payload, missing=sorted(set(missing)), warnings=result["warnings"])


def _break_even(store, session, args):
    model = {x["field"]: x["value"] for x in session.model()
             if x["basis"] == "merchant_stated" and x["status"] == "current"}
    fields = {
        "monthly_fixed_cost_yuan": None if store["monthly_fixed_cost_fen"] is None else store["monthly_fixed_cost_fen"] / 100,
        "operating_days_per_month": store["operating_days_per_month"],
        "planned_daily_ad_spend_yuan": store["planned_daily_ad_spend_fen"] / 100,
        "avg_contribution_profit_yuan": None,
    }
    values, basis = {}, {}
    for name, default in fields.items():
        explicit = getattr(args, name)
        values[name] = explicit if explicit is not None else model.get(name, default)
        basis[name] = "scenario_input" if explicit is not None else "merchant_stated" if name in model else "store_profile"
    has_components = args.gross_margin_rate is not None or args.additional_variable_fee_rate is not None
    if has_components or args.contribution_margin_rate is not None:
        if has_components and args.contribution_margin_rate is not None:
            raise ValueError("AMBIGUOUS_CONTRIBUTION_MARGIN")
        rate_fields = ("gross_margin_rate", "additional_variable_fee_rate") if has_components else ("contribution_margin_rate",)
        for name in rate_fields:
            values[name] = getattr(args, name)
            basis[name] = "scenario_input"
        missing = [name for name, value in values.items() if value is None and name != "avg_contribution_profit_yuan"]
        result = {"scenario_inputs": values, "input_basis": basis, "daily_break_even_revenue_fen": None}
        if missing:
            return _result(result, missing=missing)
        margin = (Decimal(str(args.gross_margin_rate)) - Decimal(str(args.additional_variable_fee_rate))
                  if has_components else Decimal(str(args.contribution_margin_rate)))
        result["contribution_margin_rate"] = float(margin)
        if margin <= 0:
            return _result(result, warnings=["NONPOSITIVE_CONTRIBUTION_MARGIN"])
        costs = Decimal(str(values["monthly_fixed_cost_yuan"])) / Decimal(str(values["operating_days_per_month"]))
        costs += Decimal(str(values["planned_daily_ad_spend_yuan"]))
        result["daily_break_even_revenue_fen"] = yuan_to_fen(costs / margin)
        return _result(result)
    missing = [name for name, value in values.items() if value is None]
    be, warnings = compute_dynamic_break_even(
        yuan_to_fen(values["monthly_fixed_cost_yuan"]), int(values["operating_days_per_month"]),
        yuan_to_fen(values["planned_daily_ad_spend_yuan"]),
        yuan_to_fen(values["avg_contribution_profit_yuan"]),
    )
    return _result({"scenario_inputs": values, "input_basis": basis, "break_even_orders": be},
                   missing=missing, warnings=warnings)


def _dispatch(conn, store, session, name, args, user_text, faults):
    scope = (conn, store["store_id"], store["snapshot_id"], store["data_mode"])
    if isinstance(args, Dates):
        dates = _dates(args)
    if name == "get_store_sales_overview":
        if args.channel != "all" and args.channel not in store["active_channels"]:
            raise ValueError("INACTIVE_CHANNEL")
        out = tool_get_store_sales_overview(*scope, *dates, channel=args.channel, compare_to=args.compare_to, fault_tools=faults)
        if out["data"]:
            out["guardrail"] = evaluate_guardrails(
                {"revenue_history_days": out["data"]["history_days_present"]}, check_profit=False,
            )
        if out["data"] and args.channel != "all":
            for metric in ("dynamic_break_even_orders", "baseline_break_even_orders", "daily_operating_profit_fen", "total_ad_spend_fen"):
                out["data"].pop(metric, None)
        return out
    if name == "get_channel_and_ops_breakdown":
        out = tool_get_channel_and_ops_breakdown(*scope, *dates, dimension=args.dimension, fault_tools=faults)
        if out["data"]:
            aliases = {row["sku_id"]: alias for alias, row in _catalog(conn, store).items()}
            data = out["data"]
            if "sku_matrix" in data:
                data["sku_matrix"] = {aliases[k]: v for k, v in data["sku_matrix"].items() if k in aliases}
            if "ops_inventory" in data:
                ops = data["ops_inventory"]
                ops["unavailable_skus"] = [aliases[k] for k in ops["unavailable_skus"] if k in aliases]
                out["guardrail"] = evaluate_guardrails(ops, check_profit=False)
        return out
    if name == "get_douyin_local_funnel":
        sku_id = "all"
        if args.sku != "all":
            sku = _catalog(conn, store).get(args.sku)
            if not sku:
                raise ValueError("UNKNOWN_SKU_ALIAS")
            sku_id = sku["sku_id"]
        return tool_get_douyin_local_funnel(*scope, *dates, sku_id=sku_id, fault_tools=faults)
    if name == "get_campus_and_market_context":
        out = tool_get_campus_and_market_context(*scope, *dates, fault_tools=faults)
        if out["data"]:
            out["data"].pop("competitor_events", None)
        return out
    if name == "list_catalog":
        return _result({"items": {alias: {
            **{k: v for k, v in row.items() if k not in ("sku_id", "sku_name")},
            "sku_name": minimize_text(row["sku_name"], 80),
        } for alias, row in _catalog(conn, store).items()}})
    if name == "search_store_documents":
        if store["data_mode"] != "merchant":
            raise ValueError("MERCHANT_MODE_REQUIRED")
        return _result(search_documents(conn, store["store_id"], args.terms, args.document_id, args.offset))
    if name == "compare_attention_rates":
        if store["data_mode"] != "merchant":
            raise ValueError("MERCHANT_MODE_REQUIRED")
        rows = outbound_parameters(parameters(conn, store["store_id"]))
        return _result(compare_attention_rates(rows, args.first_window, args.second_window))
    if name == "get_business_model":
        if args.on_date and date.fromisoformat(args.on_date).isoformat() != args.on_date:
            raise ValueError("INVALID_DATE_RANGE")
        records = parameters(conn, store["store_id"]) if store["data_mode"] == "merchant" else []
        records[:0] = [p.model_dump(exclude={"evidence"}) for p in reversed(session.parameters)]
        filtered = outbound_parameters([
            record for record in records
            if (not args.key_prefix or record["key"].startswith(args.key_prefix))
            and (not args.on_date or (
                (not record["valid_from"] or record["valid_from"] <= args.on_date)
                and (not record["valid_through"] or args.on_date <= record["valid_through"])
            ))
        ], include_ids=True)
        end = args.offset + args.limit
        return _result({"facts": session.model(),
                        "parameters": filtered[args.offset:end],
                        "next_offset": end if end < len(filtered) else None})
    if name in ("simulate_strategy", "review_experiments"):
        if store["data_mode"] != "merchant":
            raise ValueError("MERCHANT_MODE_REQUIRED")
        if name == "review_experiments":
            completed = [s for s in list_strategies(conn, store["store_id"])
                         if s["experiment"] and s["experiment"].get("evaluation")]
            end = args.offset + args.limit
            results = []
            for strategy in completed[args.offset:end]:
                exp = strategy["experiment"]
                # Free-text owner notes remain local. Only typed result fields leave the store.
                evaluation = {k: v for k, v in exp["evaluation"].items() if type(v) in (int, float, bool)}
                results.append({"strategy_id": strategy["strategy_id"], "experiment": {
                    "experiment_id": exp["experiment_id"], "start": exp["start"], "end": exp["end"],
                    "status": exp["status"], "evaluation": evaluation}})
            return _result({"strategies": results, "next_offset": end if end < len(completed) else None})
        candidate = make_strategy(args)
        validate_evidence(conn, store, candidate)
        cap = goal_budget_fen(session, conn, store)
        if cap is not None and candidate["budget_fen"] > cap:
            raise ValueError("BUDGET_CAP_EXCEEDED")
        session.strategies.append(candidate)
        return _result(candidate)
    if name == "record_merchant_parameters":
        if store["data_mode"] != "merchant":
            raise ValueError("MERCHANT_MODE_REQUIRED")
        if len(session.parameters) + len(args.entries) > 40:
            raise ValueError("PARAMETER_LIMIT")
        for index, entry in enumerate(args.entries):
            if entry.confirmation != "pending":
                raise ParameterSourceError("OWNER_CONFIRMATION_REQUIRED", index, "confirmation")
            if entry.source == "actual":
                raise ParameterSourceError("OWNER_CONFIRMATION_REQUIRED", index, "source")
            if entry.source == "user_stated":
                if not entry.evidence or entry.evidence not in user_text:
                    raise ParameterSourceError("SOURCE_QUOTE_REQUIRED", index, "evidence")
                if type(entry.value) in (int, float):
                    values = _quoted_numbers(entry.evidence)
                    if Decimal(str(entry.value)) not in values:
                        raise ParameterSourceError("SOURCE_VALUE_REQUIRED", index, "value")
                elif isinstance(entry.value, str) and entry.value not in entry.evidence:
                    raise ParameterSourceError("SOURCE_VALUE_REQUIRED", index, "value")
        session.parameters.extend(args.entries)
        return _result({"entries": outbound_parameters([entry.model_dump() for entry in args.entries])})
    if name == "remember_business_fact":
        return _remember(session, args, user_text)
    if name == "register_owner_goal":
        if store["data_mode"] != "merchant":
            raise ValueError("MERCHANT_MODE_REQUIRED")
        payload = _goal_payload(args, user_text)
        goal = {**payload, "goal_id": uuid.uuid4().hex, "version": 1, "status": "pending"}
        session.goals = [goal]
        shown = {key: goal.get(key) for key in (
            "goal_id", "status", "version", "execution", "period_text", "weekdays_only", "window_start",
            "window_end", "target_orders", "target_incremental_profit_yuan", "budget_yuan", "no_loss", "labor",
        )}
        return _result(shown)
    if name == "evaluate_owner_goal":
        return _evaluate_goal(conn, store, session, args, user_text)
    if name == "simulate_store_break_even":
        # Only the current message can introduce a scenario rate. A previous turn's 5% does not carry over.
        args, stored_basis = _accept_scenario(conn, store, args, user_text)
        result = _break_even(store, session, args)
        result["data"]["input_basis"].update(stored_basis)
        return result
    if name == "simulate_bundle":
        catalog = _catalog(conn, store)
        if args.channel not in store["active_channels"] or args.merchant_discount_yuan > args.price_yuan:
            raise ValueError("INVALID_BUNDLE_INPUTS")
        if any(item.sku not in catalog for item in args.items):
            raise ValueError("UNKNOWN_SKU_REFERENCE")
        out = tool_simulate_pricing_and_ads_plan(
            *scope, mode="bundle_calc", channel=args.channel,
            items=[{"sku_id": catalog[it.sku]["sku_id"], "qty": it.qty} for it in args.items],
            proposed_price_fen=yuan_to_fen(args.price_yuan),
            merchant_discount_fen=yuan_to_fen(args.merchant_discount_yuan),
            platform_subsidy_fen=yuan_to_fen(args.platform_subsidy_yuan),
            platform_tech_fee_rate=args.platform_tech_fee_rate,
            merchant_fulfillment_fee_fen=yuan_to_fen(args.fulfillment_fee_yuan),
            order_packaging_fen=yuan_to_fen(args.order_packaging_yuan),
        )
        if out["data"]:
            sim = out["data"]
            avail = [it["availability_status"] for it in sim.pop("items")]
            sim.update({"assumption_inputs": args.model_dump(), "sku_availability": avail})
            out["guardrail"] = evaluate_guardrails({
                "order_contribution_profit_pre_ad_fen": sim["contribution_profit_pre_ad_fen"],
                "target_sku_availability": "unavailable" if "unavailable" in avail else None,
            }, scope="simulation")
            if "unknown" in avail:
                out["status"] = "partial"
                out["missing_fields"].append("sku_availability")
        return out
    if name == "simulate_ads":
        if "douyin" not in store["active_channels"]:
            raise ValueError("INACTIVE_CHANNEL")
        funnel = tool_get_douyin_local_funnel(*scope, *dates, fault_tools=faults)
        base = funnel["data"] or {}
        ops = tool_get_channel_and_ops_breakdown(*scope, *dates, fault_tools=faults)
        sim = tool_simulate_pricing_and_ads_plan(
            *scope, mode="ads_breakeven", channel="douyin", sub_intent="breakeven_calc",
            budget_fen=yuan_to_fen(args.budget_yuan), estimated_attributed_redemptions=args.attributed_redemptions,
            avg_contribution_profit_pre_ad_fen=base.get("redeemed_contribution_profit_pre_ad_fen"),
            avg_redeemed_revenue_fen=base.get("avg_redeemed_revenue_fen"), incremental_ratio=args.incremental_ratio,
        )
        data = sim["data"] or {}
        data["assumption_inputs"] = args.model_dump()
        signals = (ops["data"] or {}).get("ops_inventory", {})
        sim["guardrail"] = evaluate_guardrails({
            "avg_prep_minutes": None, "on_time_rate": None, "stock_status": None, **signals,
            "order_contribution_profit_pre_ad_fen": base.get("redeemed_contribution_profit_pre_ad_fen"),
            "net_incremental_profit_fen": data.get("net_incremental_profit_fen"), "is_ads_check": True,
        }, scope="simulation", sub_intent=args.goal)
        missing = set(funnel["missing_fields"]) | set(sim["guardrail"]["missing_fields"])
        if base.get("redeemed_contribution_profit_pre_ad_fen") is None:
            missing.add("redeemed_contribution_profit_pre_ad_fen")
        if args.goal != "breakeven_calc":
            if args.incremental_ratio is None:
                missing.add("incremental_ratio")
            if args.attributed_redemptions is None:
                missing.add("attributed_redemptions")
        sim["missing_fields"] = sorted(missing)
        if missing:
            sim["status"] = "partial"
        return sim
    raise ValueError("UNKNOWN_TOOL")


def dispatch(conn, store, session, name, args, user_text, faults):
    if name == "remember_business_fact":
        return _dispatch(conn, store, session, name, args, user_text, faults)
    with conn:
        conn.execute("BEGIN")
        revision = conn.execute("SELECT snapshot_id FROM stores WHERE store_id=? AND data_mode=?",
                                (store["store_id"], store["data_mode"])).fetchone()
        if not revision or revision["snapshot_id"] != store["snapshot_id"]:
            raise ValueError("SNAPSHOT_EXPIRED")
        return _dispatch(conn, store, session, name, args, user_text, faults)
