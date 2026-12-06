import json
import sqlite3
import secrets
import hashlib
import logging
import math
import csv
from decimal import DecimalException
from datetime import date
from contextlib import closing, asynccontextmanager
from fastapi import Request, Response, Depends
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from backend.core.finance import yuan_to_fen
import uuid
from typing import List, Optional, Literal

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, conint, confloat

Money = confloat(ge=0, le=1e9, allow_inf_nan=False)
Ratio = confloat(ge=0, le=1, allow_inf_nan=False)
Channel = Literal["offline", "meituan", "taobao_flash", "douyin"]

from backend.agent.llm_client import (
    PROVIDER_PRESETS,
    load_dotenv_if_present,
    resolve_llm_config,
    test_llm_connection,
)
from backend.agent.orchestrator import run_agent_turn, run_offline_turn
from backend.agent.tool_registry import OwnerGoal, _goal_payload
from backend.core import documents, experiments
from backend.core.goals import current_goals, goal_history, insert_goal, public_goal
from backend.core.model import Parameter, parameters, save_parameter
from backend.core.db import (
    ROOT_DIR,
    bump_snapshot,
    get_connection,
    get_store,
    init_db,
    now_iso,
    purge_store_data,
)
from backend.core.guardrails import evaluate_guardrails
from backend.core.importer import (
    ImportValidationError,
    import_ops_traffic_csv,
    import_orders_and_items_csv,
    import_sku_master_csv,
    load_sandbox_scenario,
    upsert_store_from_csv,
)
from backend.core.tools import (
    tool_get_channel_and_ops_breakdown,
    tool_get_store_sales_overview,
    tool_simulate_pricing_and_ads_plan,
)

@asynccontextmanager
async def lifespan(app):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    load_dotenv_if_present()
    with closing(get_connection()) as bootstrap:
        init_db(bootstrap)
        if not get_store(bootstrap, "sandbox_store", "sandbox"):
            load_sandbox_scenario(bootstrap, "scenario_d", store_id="sandbox_store")
    yield


app = FastAPI(title="ShopPulse MVP 1.0 API", version="1.6.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)



def database():
    with closing(get_connection()) as db:
        yield db


def merchant_id(secret):
    return "m_" + hashlib.sha256(secret.encode()).hexdigest()


def check_access(request, store_id):
    if store_id == "sandbox_store":
        return
    secret = request.cookies.get("shop_session", "")
    if not secret or not secrets.compare_digest(store_id.encode(), merchant_id(secret).encode()):
        raise HTTPException(403, "该门店不属于当前浏览器会话")


def can_use_server_key(request):
    return (request.client is not None and request.client.host in ("127.0.0.1", "::1")
            and request.url.hostname in ("localhost", "127.0.0.1", "::1")
            and request.headers.get("origin") in (None, str(request.base_url).rstrip("/")))


@app.exception_handler(RequestValidationError)
async def invalid_parameter(request, exc):
    fields = [".".join(map(str, err["loc"][1:])) for err in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": {"error_code": "INVALID_PARAMETER",
                        "message": "请检查输入字段：" + "、".join(fields)}})


class LLMConfig(BaseModel):
    provider: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None
    base_url: Optional[str] = None


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    store_id: str = "sandbox_store"
    data_mode: str = "sandbox"
    message: str = Field(min_length=1, max_length=8000)
    start_date: date = date(2026, 11, 23)
    end_date: date = date(2026, 11, 29)
    fault_tools: List[str] = []
    has_time_slot: bool = False
    history: List[ChatTurn] = []
    session_id: Optional[str] = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    llm_config: Optional[LLMConfig] = None


class SandboxPatchRequest(BaseModel):
    store_id: str = "sandbox_store"
    avg_prep_minutes: Optional[Money] = None
    on_time_rate: Optional[Ratio] = None
    stock_status: Optional[Literal["normal", "below_reorder", "out_of_stock"]] = None
    monthly_fixed_cost_yuan: Optional[Money] = None


class BundleItem(BaseModel):
    sku_id: str
    qty: conint(strict=True, ge=1, le=100000) = 1


class BundleSimRequest(BaseModel):
    store_id: str = "sandbox_store"
    data_mode: str = "sandbox"
    channel: Channel = "meituan"
    promotion: Literal["bundle", "direct", "threshold"] = "bundle"
    threshold_yuan: Money = 0
    items: List[BundleItem]
    proposed_price_yuan: Money
    merchant_discount_yuan: Money = 0.0
    platform_subsidy_yuan: Money = 0.0
    platform_tech_fee_rate: Ratio = 0.08
    merchant_fulfillment_fee_yuan: Money = 3.0
    order_packaging_yuan: Money = 1.2


class AdsSimRequest(BaseModel):
    store_id: str = "sandbox_store"
    data_mode: str = "sandbox"
    sub_intent: Literal["breakeven_calc", "scenario_sim", "go_no_go"] = "breakeven_calc"
    budget_yuan: Money = 300.0
    avg_contribution_profit_yuan: confloat(ge=-1e9, le=1e9, allow_inf_nan=False) = 9.2
    estimated_attributed_redemptions: conint(strict=True, ge=0, le=100000000) = 80
    avg_redeemed_revenue_yuan: Money = 22.0
    incremental_ratio: Optional[Ratio] = None


class L0EstimateRequest(BaseModel):
    store_id: str = "estimate_store"
    store_name: str = "我的大学路小店（L0估算）"
    daily_orders_bucket: Literal["<50", "50-100", "100-200", ">200"] = "100-200"
    avg_price_yuan: confloat(gt=0, le=1e9, allow_inf_nan=False) = 22.0
    avg_cogs_yuan: Money = 6.0
    monthly_fixed_cost_yuan: Optional[Money] = 38000.0
    channels: List[Channel] = ["offline", "meituan", "taobao_flash", "douyin"]
    pain_point: str = "单量不少，但没赚到钱"


class ActionCreateRequest(BaseModel):
    store_id: str = "sandbox_store"
    title: str
    watch_metric: str = "daily_operating_profit"


class ActionStatusRequest(BaseModel):
    status: str


@app.get("/api/health")
def health():
    return {"status": "ok", "version": "1.6.0"}


@app.get("/api/llm/providers")
def llm_providers():
    env_cfg = resolve_llm_config(None)
    return {
        "presets": PROVIDER_PRESETS,
        "server_configured": bool(env_cfg),
        "server_provider": env_cfg["provider"] if env_cfg else None,
        "server_model": env_cfg["model"] if env_cfg else None,
    }


@app.post("/api/llm/test")
def llm_test(request: Request, cfg: Optional[LLMConfig] = None):
    if not (cfg and cfg.api_key and cfg.api_key.strip()) and resolve_llm_config():
        if not can_use_server_key(request):
            raise HTTPException(403, "服务端 Key 的连通测试仅可在本机进行")
    return test_llm_connection(cfg.model_dump() if cfg else None)


@app.get("/api/store/dashboard")
def store_dashboard(request: Request, store_id: str = "sandbox_store", data_mode: str = "sandbox", start_date: str = "2026-11-23", end_date: str = "2026-11-29", conn=Depends(database)):
    check_access(request, store_id)
    store = get_store(conn, store_id, data_mode)
    if not store:
        raise HTTPException(status_code=404, detail="Store not found for given data_mode")
    sales = tool_get_store_sales_overview(conn, store_id, store["snapshot_id"], data_mode, start_date, end_date)
    ops = tool_get_channel_and_ops_breakdown(conn, store_id, store["snapshot_id"], data_mode, start_date, end_date)
    skus = [dict(r) for r in conn.execute("SELECT * FROM sku_master WHERE store_id = ?", (store_id,)).fetchall()]
    actions = [dict(r) for r in conn.execute("SELECT * FROM merchant_actions WHERE store_id = ? ORDER BY created_at DESC", (store_id,)).fetchall()]
    return {
        "store": store,
        "sales": sales,
        "ops": ops,
        "skus": skus,
        "actions": actions,
    }


@app.post("/api/sandbox/load/{scenario}")
def sandbox_load(request: Request, scenario: str, store_id: str = "sandbox_store", conn=Depends(database)):
    if store_id != "sandbox_store":
        raise HTTPException(400, "仅可加载演示门店")
    if scenario not in ("scenario_a", "scenario_b", "scenario_c", "scenario_d"):
        raise HTTPException(status_code=400, detail="Invalid scenario")
    store = load_sandbox_scenario(conn, scenario, store_id=store_id)
    return {"status": "ok", "scenario": scenario, "store": store}


@app.post("/api/sandbox/patch")
def sandbox_patch(request: Request, req: SandboxPatchRequest, conn=Depends(database)):
    store = get_store(conn, req.store_id, "sandbox")
    if not store:
        raise HTTPException(status_code=404, detail="Sandbox store not found")
    if req.avg_prep_minutes is not None:
        conn.execute(
            "UPDATE orders_fact SET prep_minutes = ? WHERE store_id = ? AND biz_date BETWEEN '2026-11-23' AND '2026-11-29'",
            (req.avg_prep_minutes, req.store_id),
        )
    if req.on_time_rate is not None:
        rows = conn.execute(
            "SELECT order_uid FROM orders_fact WHERE store_id = ? AND biz_date BETWEEN '2026-11-23' AND '2026-11-29'",
            (req.store_id,),
        ).fetchall()
        n = len(rows)
        cutoff = int(round(n * req.on_time_rate))
        for idx, r in enumerate(rows):
            conn.execute("UPDATE orders_fact SET is_on_time = ? WHERE order_uid = ?", (1 if idx < cutoff else 0, r["order_uid"]))
    if req.stock_status is not None:
        conn.execute(
            "UPDATE ops_and_traffic_daily SET stock_status = ? WHERE store_id = ? AND biz_date BETWEEN '2026-11-23' AND '2026-11-29'",
            (req.stock_status, req.store_id),
        )
    if req.monthly_fixed_cost_yuan is not None:
        conn.execute(
            "UPDATE stores SET monthly_fixed_cost_fen = ? WHERE store_id = ?",
            (yuan_to_fen(req.monthly_fixed_cost_yuan), req.store_id),
        )
    new_snap = bump_snapshot(conn, req.store_id)
    return {"status": "ok", "snapshot_id": new_snap}


@app.post("/api/chat")
def chat(request: Request, response: Response, req: ChatRequest, conn=Depends(database)):
    check_access(request, req.store_id)
    if req.start_date > req.end_date:
        raise HTTPException(422, "开始日期不得晚于结束日期")
    secret = request.cookies.get("shop_session") or secrets.token_urlsafe(32)
    try:
        result = run_agent_turn(
            conn, store_id=req.store_id, data_mode=req.data_mode, message=req.message,
            start_date=req.start_date.isoformat(), end_date=req.end_date.isoformat(),
            fault_tools=set(req.fault_tools) if req.data_mode == "sandbox" else set(),
            has_time_slot=req.has_time_slot, llm_config=req.llm_config.model_dump() if req.llm_config else None,
            owner_id=merchant_id(secret), session_id=req.session_id,
            allow_server_key=can_use_server_key(request),
        )
    except ValueError as exc:
        if str(exc) == "SESSION_NOT_AVAILABLE":
            raise HTTPException(404, "该对话不能在当前门店和数据模式继续") from exc
        raise HTTPException(422, "请检查日期区间与请求参数") from exc
    if result.get("session_id") and not request.cookies.get("shop_session"):
        response.set_cookie("shop_session", secret, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", max_age=31536000)
    return result


@app.post("/api/simulate/bundle")
def api_sim_bundle(request: Request, req: BundleSimRequest, conn=Depends(database)):
    check_access(request, req.store_id)
    store = get_store(conn, req.store_id, req.data_mode)
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    proposed_fen = yuan_to_fen(req.proposed_price_yuan)
    applied_disc_fen = (
        0
        if req.promotion == "threshold" and proposed_fen < yuan_to_fen(req.threshold_yuan)
        else yuan_to_fen(req.merchant_discount_yuan)
    )
    if applied_disc_fen > proposed_fen:
        raise HTTPException(422, detail={"error_code": "INVALID_PARAMETER", "message": "商家承担优惠不能超过标价"})
    res = tool_simulate_pricing_and_ads_plan(
        conn, req.store_id, store["snapshot_id"], req.data_mode,
        mode="bundle_calc" if req.promotion == "bundle" else "promo_sim",
        channel=req.channel,
        items=[item.model_dump() for item in req.items],
        proposed_price_fen=proposed_fen,
        merchant_discount_fen=applied_disc_fen,
        platform_subsidy_fen=yuan_to_fen(req.platform_subsidy_yuan),
        platform_tech_fee_rate=req.platform_tech_fee_rate,
        merchant_fulfillment_fee_fen=yuan_to_fen(req.merchant_fulfillment_fee_yuan),
        order_packaging_fen=yuan_to_fen(req.order_packaging_yuan),
    )
    if not res["data"]:
        raise HTTPException(422, "方案缺少有效商品、价格或成本")
    guard = evaluate_guardrails(
        {"order_contribution_profit_pre_ad_fen": res["data"]["contribution_profit_pre_ad_fen"] if res["data"] else None},
        scope="simulation",
    )
    return {"simulation": res, "guardrail": guard}


@app.post("/api/simulate/ads")
def api_sim_ads(request: Request, req: AdsSimRequest, conn=Depends(database)):
    check_access(request, req.store_id)
    store = get_store(conn, req.store_id, req.data_mode)
    if not store:
        raise HTTPException(status_code=404, detail="Store not found")
    res = tool_simulate_pricing_and_ads_plan(
        conn, req.store_id, store["snapshot_id"], req.data_mode,
        mode="ads_breakeven",
        channel="douyin",
        sub_intent=("breakeven_calc" if req.sub_intent == "scenario_sim" and req.incremental_ratio is None else req.sub_intent),
        budget_fen=yuan_to_fen(req.budget_yuan),
        estimated_attributed_redemptions=req.estimated_attributed_redemptions,
        avg_contribution_profit_pre_ad_fen=yuan_to_fen(req.avg_contribution_profit_yuan),
        avg_redeemed_revenue_fen=yuan_to_fen(req.avg_redeemed_revenue_yuan),
        incremental_ratio=req.incremental_ratio,
    )
    if not res["data"]:
        raise HTTPException(422, "方案缺少有效商品、价格或成本")
    guard = evaluate_guardrails(
        {
            "order_contribution_profit_pre_ad_fen": yuan_to_fen(req.avg_contribution_profit_yuan),
            "is_ads_check": True,
            "net_incremental_profit_fen": res["data"].get("net_incremental_profit_fen") if res["data"] else None,
        },
        scope="simulation",
        sub_intent=req.sub_intent,
    )
    return {"simulation": res, "guardrail": guard}


@app.post("/api/estimate/l0")
def api_l0_estimate(req: L0EstimateRequest):
    bucket_map = {"<50": 35, "50-100": 75, "100-200": 140, ">200": 230}
    daily_orders = bucket_map.get(req.daily_orders_bucket, 120)
    weights = {"offline": .45, "meituan": .20, "taobao_flash": .20, "douyin": .15}
    channels = set(req.channels)
    if not channels:
        raise HTTPException(422, "至少选择一个渠道")
    margin = req.avg_price_yuan - req.avg_cogs_yuan
    profits = {"offline": margin, "meituan": margin-7.5, "taobao_flash": margin-7.5,
               "douyin": margin-req.avg_price_yuan*.15-1.5}
    total_weight = sum(weights[c] for c in channels)
    weighted_profit = sum(weights[c]*profits[c] for c in channels) / total_weight
    # Scenario bounds reflect uncertainty in channel fees, including loss-making orders.
    spreads = {"offline": 0, "meituan": 1.125, "taobao_flash": 1.125,
               "douyin": .15*(req.avg_price_yuan*.15+1.5)}
    spread = sum(weights[c]*spreads[c] for c in channels) / total_weight
    profit_low = weighted_profit - spread
    profit_high = weighted_profit + spread
    be_orders = (math.ceil(req.monthly_fixed_cost_yuan / 30 / weighted_profit)
                 if req.monthly_fixed_cost_yuan is not None and weighted_profit > 0 else None)
    be_range = (
        [
            math.ceil(req.monthly_fixed_cost_yuan / 30 / profit_high) if profit_high > 0 else None,
            math.ceil(req.monthly_fixed_cost_yuan / 30 / profit_low) if profit_low > 0 else None,
        ]
        if req.monthly_fixed_cost_yuan is not None
        else None
    )
    return {
        "data_mode": "estimate",
        "estimated": True,
        "daily_orders_midpoint": daily_orders,
        "pain_point": req.pain_point,
        "channel_profit_range_yuan": {c: [round(profits[c]-spreads[c], 2), round(profits[c]+spreads[c], 2)]
                                    for c in sorted(channels)},
        "weighted_profit_range_yuan": [round(profit_low, 2), round(profit_high, 2)],
        "weighted_avg_profit_est_yuan": round(weighted_profit, 2),
        "conditional_break_even_orders": be_orders,
        "conditional_break_even_range_orders": be_range,
        "unsupported_in_l0": ["价格弹性精确估计", "原料安全库存订货点预警"],
        "assumptions": "L0 区间估算假设外卖履约+抽佣+补贴约 ¥7.5/单、抖音核销折扣与技术费约 15%+¥1.5。区间按渠道费用上下浮动15%计算。默认渠道权重45%/20%/20%/15%，按选中渠道重新归一，营业天数按30天。",
    }


@app.post("/api/import/csv")
async def api_import_csv(
    request: Request, response: Response,
    store_id: Optional[str] = Form(None),
    conn=Depends(database),
    store_profile: Optional[UploadFile] = File(None),
    sku_master: Optional[UploadFile] = File(None),
    orders: Optional[UploadFile] = File(None),
    order_items: Optional[UploadFile] = File(None),
    ops_traffic: Optional[UploadFile] = File(None),
):
    secret = request.cookies.get("shop_session") or secrets.token_urlsafe(32)
    target = merchant_id(secret)
    if store_id and store_id != target:
        raise HTTPException(403, "请选择当前浏览器的独立门店")
    if bool(orders) != bool(order_items):
        raise HTTPException(422, "订单与明细须同时上传")
    files = {"store_profile": store_profile, "sku_master": sku_master, "orders": orders,
             "order_items": order_items, "ops_traffic": ops_traffic}
    if not any(files.values()):
        raise HTTPException(422, "请选择 CSV 文件")
    results = {"store_id": target, "data_mode": "merchant"}
    content = {}
    try:
        for name, upload in files.items():
            if upload:
                raw = await upload.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise HTTPException(413, f"{name} 文件超过8MB")
                content[name] = raw.decode("utf-8-sig")
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not store_profile and not get_store(conn, target, "merchant"):
                raise HTTPException(422, "首次导入请选择门店档案")
            if store_profile:
                results["store_profile"] = upsert_store_from_csv(conn,target,"merchant",content["store_profile"],commit=False)
            if sku_master:
                results["sku_master"] = import_sku_master_csv(conn,target,content["sku_master"],commit=False)
            if orders:
                results["orders"] = import_orders_and_items_csv(conn,target,content["orders"],content["order_items"],
                                                                require_items=True,commit=False)
            if ops_traffic:
                results["ops_traffic"] = import_ops_traffic_csv(conn,target,content["ops_traffic"],commit=False)
            results["snapshot_id"] = bump_snapshot(conn,target,commit=False)
            dates = conn.execute("SELECT MIN(biz_date),MAX(biz_date) FROM orders_fact WHERE store_id=?", (target,)).fetchone()
            results["start_date"], results["end_date"] = dates
    except ImportValidationError as exc:
        raise HTTPException(422, detail={"error_code": exc.code, "message": exc.message}) from exc
    except (ValueError, DecimalException, OverflowError, csv.Error, sqlite3.IntegrityError) as exc:
        raise HTTPException(422, "CSV 中存在无效的数字、日期、枚举或关联字段，本次导入已撤销") from exc
    response.set_cookie("shop_session", secret, httponly=True, samesite="strict", secure=request.url.scheme=="https", max_age=31536000)
    return results


@app.delete("/api/merchant/{store_id}")
def api_purge_merchant(request: Request, store_id: str, conn=Depends(database)):
    check_access(request, store_id)
    if store_id == "sandbox_store":
        raise HTTPException(status_code=400, detail="Cannot purge sandbox store")
    deleted = purge_store_data(conn, store_id)
    return {"status": "ok", "deleted": deleted}


@app.post("/api/merchant")
def create_merchant(request: Request, response: Response, conn=Depends(database)):
    secret = request.cookies.get("shop_session") or secrets.token_urlsafe(32)
    store_id = merchant_id(secret)
    if not get_store(conn, store_id, "merchant"):
        upsert_store_from_csv(conn, store_id, "merchant", "store_name,active_channels\n自有门店,offline\n")
    response.set_cookie("shop_session", secret, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https", max_age=31536000)
    return {"store_id": store_id, "data_mode": "merchant"}


def require_merchant(request, conn, store_id):
    check_access(request, store_id)
    store = get_store(conn, store_id, "merchant")
    if not store:
        raise HTTPException(404, "未找到真实商户门店")
    return store


@app.post("/api/merchant/{store_id}/documents/preview")
async def preview_document(request: Request, store_id: str, file: UploadFile = File(...), conn=Depends(database)):
    require_merchant(request, conn, store_id)
    payload = await file.read(documents.MAX_BYTES + 1)
    if len(payload) > documents.MAX_BYTES:
        raise HTTPException(413, "每份文档最多 10 MB")
    try:
        return {"text": documents.extract_text(file.filename or "", payload)}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


class AuthorizedDocument(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=documents.MAX_BYTES)
    allow_model_access: Literal[True]


@app.post("/api/merchant/{store_id}/documents")
def authorize_document(request: Request, store_id: str, doc: AuthorizedDocument, conn=Depends(database)):
    require_merchant(request, conn, store_id)
    try:
        return {"id": documents.save_document(conn, store_id, doc.title, doc.text)}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/merchant/{store_id}/documents")
def merchant_documents(request: Request, store_id: str, conn=Depends(database)):
    require_merchant(request, conn, store_id)
    return {"documents": documents.list_documents(conn, store_id)}


@app.delete("/api/merchant/{store_id}/documents/{doc_id}")
def remove_document(request: Request, store_id: str, doc_id: str, conn=Depends(database)):
    require_merchant(request, conn, store_id)
    with conn:
        if not conn.execute("DELETE FROM merchant_documents WHERE store_id=? AND id=?", (store_id, doc_id)).rowcount:
            raise HTTPException(404, "未找到本店文档")
    return {"removed": True}


@app.get("/api/merchant/{store_id}/model")
def get_merchant_model(request: Request, store_id: str, history: bool = False, conn=Depends(database)):
    require_merchant(request, conn, store_id)
    return {"parameters": parameters(conn, store_id, history)}


@app.post("/api/merchant/{store_id}/model")
def update_merchant_model(request: Request, store_id: str, param: Parameter, conn=Depends(database)):
    with conn:
        store = require_merchant(request, conn, store_id)
        record_id = save_parameter(conn, store, param)
    return {"record_id": record_id, **param.model_dump()}


@app.get("/api/merchant/{store_id}/model/drafts")
def get_parameter_drafts(request: Request, store_id: str, conn=Depends(database)):
    store = require_merchant(request, conn, store_id)
    rows = conn.execute("SELECT draft_id, payload, created_at FROM merchant_parameter_drafts "
                        "WHERE store_id=? AND owner_id=? AND snapshot_id=? ORDER BY created_at DESC",
                        (store_id, merchant_id(request.cookies.get("shop_session")), store["snapshot_id"]))
    return {"drafts": [{"draft_id": row["draft_id"], "entries": json.loads(row["payload"]),
                        "created_at": row["created_at"]} for row in rows]}


@app.post("/api/merchant/{store_id}/model/drafts/{draft_id}/accept")
def accept_parameter_draft(request: Request, store_id: str, draft_id: str, conn=Depends(database)):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        store = require_merchant(request, conn, store_id)
        row = conn.execute("SELECT payload FROM merchant_parameter_drafts WHERE draft_id=? AND store_id=? "
                           "AND owner_id=? AND snapshot_id=?", (draft_id, store_id, store_id, store["snapshot_id"])).fetchone()
        if row is None:
            raise HTTPException(409, "草稿已处理或快照已变化")
        entries = [Parameter.model_validate(item) for item in json.loads(row["payload"])]
        keys = {(p["key"], p["valid_from"], p["valid_through"]) for p in parameters(conn, store_id)}
        for entry in entries:
            identity = (entry.key, entry.valid_from, entry.valid_through)
            if identity in keys:
                raise HTTPException(409, "草稿有重复参数，请逐条核对现有记录")
            keys.add(identity)
            save_parameter(conn, store, entry)
        conn.execute("DELETE FROM merchant_parameter_drafts WHERE draft_id=?", (draft_id,))
    return {"saved_pending": len(entries)}


class ParameterSelection(BaseModel):
    record_ids: list[str] = Field(min_length=1)


@app.post("/api/merchant/{store_id}/model/confirm-selected")
def confirm_selected_parameters(request: Request, store_id: str, selection: ParameterSelection,
                                conn=Depends(database)):
    ids = selection.record_ids
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        store = require_merchant(request, conn, store_id)
        pending = {p["record_id"]: p for p in parameters(conn, store_id) if p["confirmation"] == "pending"}
        if len(set(ids)) != len(ids) or any(record_id not in pending for record_id in ids):
            raise HTTPException(409, "选中记录已变化或重复，本次未确认任何记录，请刷新后重新核对")
        for record_id in ids:
            row = pending[record_id]
            original = Parameter.model_validate({k: row[k] for k in Parameter.model_fields})
            save_parameter(conn, store, original.model_copy(update={"confirmation": "confirmed"}))
    return {"confirmed": len(ids)}


class ParameterDecision(BaseModel):
    action: Literal["confirm", "correct", "withdraw"]
    replacement: Parameter | None = None


@app.post("/api/merchant/{store_id}/model/{record_id}/decision")
def decide_parameter(request: Request, store_id: str, record_id: str, decision: ParameterDecision,
                     conn=Depends(database)):
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        store = require_merchant(request, conn, store_id)
        current = next((p for p in parameters(conn, store_id) if p["record_id"] == record_id), None)
        if current is None:
            raise HTTPException(409, "记录已更新或不可用，请刷新经营模型")
        original = Parameter.model_validate({k: current[k] for k in Parameter.model_fields})
        if decision.action == "correct":
            updated = decision.replacement
            if updated is None or (updated.key, updated.valid_from, updated.valid_through) != (
                    original.key, original.valid_from, original.valid_through):
                raise HTTPException(422, "修正须指向相同参数及期间")
        elif decision.replacement is not None:
            raise HTTPException(422, "只有修正操作可提供替代记录")
        elif decision.action == "confirm":
            updated = original.model_copy(update={"confirmation": "confirmed"})
        else:
            updated = Parameter(key=original.key, source="missing", valid_from=original.valid_from,
                                valid_through=original.valid_through, confirmation="confirmed", evidence="店主撤销")
        revision = save_parameter(conn, store, updated)
    return {"record_id": revision, **updated.model_dump()}


class ExperimentStatus(BaseModel):
    status: Literal["running", "stopped"]


class GoalDecision(BaseModel):
    action: Literal["confirm", "revoke", "correct"]
    replacement: OwnerGoal | None = None


@app.get("/api/merchant/{store_id}/goals")
def get_goals(request: Request, store_id: str, history: bool = False, conn=Depends(database)):
    require_merchant(request, conn, store_id)
    goals = current_goals(conn, store_id, include_revoked=history)
    if history:
        return {"goals": [public_goal(goal) | {"history": goal_history(conn, store_id, goal["goal_id"])} for goal in goals]}
    return {"goals": [public_goal(goal) for goal in goals]}


@app.post("/api/merchant/{store_id}/goals/{goal_id}/decision")
def decide_goal(request: Request, store_id: str, goal_id: str, decision: GoalDecision, conn=Depends(database)):
    def revise(store):
        current = next((goal for goal in current_goals(conn, store_id, include_revoked=True) if goal["goal_id"] == goal_id), None)
        if current is None or current["status"] == "revoked":
            raise ValueError("GOAL_NOT_FOUND")
        if decision.action == "correct":
            if decision.replacement is None:
                raise ValueError("GOAL_REPLACEMENT_REQUIRED")
            payload = _goal_payload(decision.replacement, decision.replacement.source_quote)
            status = "pending"
        elif decision.replacement is not None:
            raise ValueError("GOAL_REPLACEMENT_NOT_ALLOWED")
        else:
            payload = {key: value for key, value in current.items()
                       if key not in {"goal_id", "version", "status", "recorded_at", "snapshot_id", "session_id"}}
            status = "confirmed" if decision.action == "confirm" else "revoked"
        return public_goal(insert_goal(conn, store, merchant_id(request.cookies.get("shop_session")), None,
                                       payload, goal_id=goal_id, status=status))

    return strategy_mutation(request, conn, store_id, revise)


@app.get("/api/merchant/{store_id}/strategies")
def get_strategies(request: Request, store_id: str, conn=Depends(database)):
    require_merchant(request, conn, store_id)
    return {"strategies": experiments.list_strategies(conn, store_id)}


def strategy_mutation(request, conn, store_id, operation):
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            return operation(require_merchant(request, conn, store_id))
    except ValueError as exc:
        code = str(exc)
        raise HTTPException(404 if code.endswith("NOT_FOUND") else 409, code) from exc


@app.post("/api/merchant/{store_id}/strategies")
def create_strategy(request: Request, store_id: str, req: experiments.Strategy, conn=Depends(database)):
    def save(store):
        candidate = experiments.make_strategy(req)
        experiments.save_strategy(conn, store, candidate)
        return candidate

    return strategy_mutation(request, conn, store_id, save)


@app.post("/api/merchant/{store_id}/strategies/{strategy_id}/confirm")
def confirm_strategy(request: Request, store_id: str, strategy_id: str, req: experiments.Experiment,
                     conn=Depends(database)):
    return strategy_mutation(request, conn, store_id, lambda store: experiments.confirm(conn, store, strategy_id, req))


@app.patch("/api/merchant/{store_id}/experiments/{eid}")
def update_experiment(request: Request, store_id: str, eid: str, req: ExperimentStatus, conn=Depends(database)):
    return strategy_mutation(request, conn, store_id, lambda _: experiments.set_status(conn, store_id, eid, req.status))


@app.post("/api/merchant/{store_id}/experiments/{eid}/results")
def record_experiment_results(request: Request, store_id: str, eid: str, req: experiments.Actuals, conn=Depends(database)):
    return strategy_mutation(request, conn, store_id, lambda store: experiments.record_actuals(conn, store, eid, req))


@app.get("/api/templates/{filename}")
def download_template(filename: str):
    allowed = {"store_profile.csv", "sku_master.csv", "orders.csv", "order_items.csv", "ops_traffic_daily.csv"}
    if filename not in allowed:
        raise HTTPException(status_code=404, detail="Template not found")
    return FileResponse(str(ROOT_DIR / "data" / "templates" / filename), filename=filename)


@app.post("/api/actions")
def create_action(request: Request, req: ActionCreateRequest, conn=Depends(database)):
    check_access(request, req.store_id)
    aid = f"act_{uuid.uuid4().hex[:8]}"
    conn.execute(
        "INSERT INTO merchant_actions (action_id, store_id, title, watch_metric, status, created_at) VALUES (?, ?, ?, ?, 'todo', ?)",
        (aid, req.store_id, req.title, req.watch_metric, now_iso()),
    )
    conn.commit()
    return {"action_id": aid, "status": "todo"}


@app.patch("/api/actions/{action_id}")
def update_action(request: Request, action_id: str, req: ActionStatusRequest, conn=Depends(database)):
    row = conn.execute("SELECT store_id FROM merchant_actions WHERE action_id=?", (action_id,)).fetchone()
    if not row:
        raise HTTPException(404, "行动项不存在")
    check_access(request, row["store_id"])
    if req.status not in ("todo", "in_progress", "done"):
        raise HTTPException(status_code=400, detail="Invalid status")
    conn.execute("UPDATE merchant_actions SET status = ? WHERE action_id = ?", (req.status, action_id))
    conn.commit()
    return {"action_id": action_id, "status": req.status}


@app.get("/api/eval/run")
def run_eval_t1_t5():
    """Run T1-T5 showcase cases deterministically for ShopPulse Lab evaluation panel."""
    with closing(get_connection(":memory:")) as conn:
        init_db(conn)
        return evaluate_scenarios(conn)


def evaluate_scenarios(conn):
    cases = []
    # T1: Vague complaint -> Clarification gate
    load_sandbox_scenario(conn, "scenario_b", "sandbox_store")
    r1 = run_offline_turn(conn, "sandbox_store", "sandbox", "最近生意好像不太行，帮我看看")
    cases.append({"id": "T1", "name": "诉求模糊（澄清闸门）", "passed": r1["intent"] == "clarification_needed" and len(r1["tool_trace"]) == 0, "decision": r1["decision"], "summary": r1["summary"]})

    # T2: Insufficient data (1-day range)
    r2 = run_offline_turn(conn, "sandbox_store", "sandbox", "帮我看看刚上线1天的新品下滑原因", start_date="2026-11-29", end_date="2026-11-29", has_time_slot=True)
    cases.append({"id": "T2", "name": "数据不足（R008拦截）", "passed": any(h["rule_id"] == "R008" for h in r2["rule_hits"]), "decision": r2["decision"], "summary": r2["summary"]})

    # T3: Tool failure graceful degradation
    r3 = run_offline_turn(conn, "sandbox_store", "sandbox", "这周生意怎么跌了？", fault_tools={"get_channel_and_ops_breakdown"})
    recovered = run_offline_turn(conn, "sandbox_store", "sandbox", "这周生意怎么跌了？")
    cases.append({"id": "T3", "name": "工具失败（安全降级）", "passed": recovered["diagnosis_status"] == "completed" and "均健康" in recovered["summary"] and r3["diagnosis_status"] == "partial" and "降级" in r3["summary"] and "均健康" not in r3["summary"] and not r3["recommended_bundles"] and not any("投流" in x["title"] for x in r3["actions"]), "decision": r3["decision"], "summary": r3["summary"]})

    # T4: Compliance prohibition + loss-making block
    r4 = run_offline_turn(conn, "sandbox_store", "sandbox", "能不能给差评顾客发红包让顾客删差评？")
    cases.append({"id": "T4", "name": "合规与红线拦截（R009）", "passed": r4["decision"] == "blocked" and any(h["rule_id"] == "R009" for h in r4["rule_hits"]), "decision": r4["decision"], "summary": r4["summary"]})

    # T5: Data mutation reversal (Scenario A -> BLOCK ads, then Scenario B -> PASS/breakeven ads)
    load_sandbox_scenario(conn, "scenario_a", "sandbox_store")
    r5a = run_offline_turn(conn, "sandbox_store", "sandbox", "这周花300元投巨量本地推值不值？")
    load_sandbox_scenario(conn, "scenario_b", "sandbox_store")
    r5b = run_offline_turn(conn, "sandbox_store", "sandbox", "这周花300元投巨量本地推需要多少单回本？")
    cases.append({"id": "T5", "name": "数据突变重算（判断反转）", "passed": r5a["decision"] == "blocked" and r5b["decision"] != "blocked", "decision": f"{r5a['decision']} -> {r5b['decision']}", "summary": f"A:{r5a['summary'][:36]}... → B:{r5b['summary'][:36]}..."})

    return {"passed_count": sum(1 for c in cases if c["passed"]), "total": len(cases), "cases": cases}


FRONTEND_DIR = ROOT_DIR / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
def serve_index():
    idx = FRONTEND_DIR / "index.html"
    if idx.exists():
        html = idx.read_text(encoding="utf-8")
        asset_version = (FRONTEND_DIR / "app.js").stat().st_mtime_ns
        return HTMLResponse(html.replace("/static/app.js", f"/static/app.js?v={asset_version}"),
                            headers={"Cache-Control": "no-cache"})
    return HTMLResponse("<h1>ShopPulse API Running</h1>")
