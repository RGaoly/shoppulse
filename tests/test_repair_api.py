"""PRD v1.6 regressions through the same HTTP endpoints as the workbench."""
import pytest
from fastapi.testclient import TestClient



@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "qa.sqlite3"))
    from backend.main import app
    with TestClient(app) as session:
        yield session


def five_files(channel="taobao_flash"):
    return {
        "store_profile": ("profile.csv", 'store_name,active_channels\nQA,"offline,taobao_flash"\n'),
        "sku_master": ("sku.csv", "sku_id,sku_name,retail_price_yuan,bom_cost_yuan,packaging_cost_yuan\nT,Tea,18,5,1\n"),
        "orders": ("orders.csv", "external_order_id,biz_date,channel,order_status,consumer_paid_yuan,platform_subsidy_yuan,platform_tech_fee_yuan,merchant_fulfillment_fee_yuan\n"
                   f"SAME,2026-12-03,{channel},completed,18,4,1.5,3.5\n"),
        "order_items": ("items.csv", f"external_order_id,channel,sku_id,qty,unit_price_yuan\nSAME,{channel},T,1,18\n"),
        "ops_traffic": ("ops.csv", f"biz_date,channel,stock_status\n2026-12-03,{channel},normal\n"),
    }


def test_five_file_import_rollback_dedup_isolation(client):
    def upload(files):
        return client.post("/api/import/csv", files=files)
    first = upload(five_files()).json()
    args = {k: first[k] for k in ("data_mode", "store_id", "start_date", "end_date")}
    def dashboard():
        return client.get("/api/store/dashboard", params=args).json()
    sales = dashboard()["sales"]["data"]
    assert (sales["net_revenue_fen"], sales["total_contribution_profit_fen"]) == (2200, 1100)
    assert sales["daily_operating_profit_fen"] is None and sales["dynamic_break_even_orders"] is None
    assert "PARTIAL_CHANNELS_ONLY" in sales["warnings"]
    repeat = upload(five_files()).json()
    assert repeat["orders"]["deduped_orders"] == 1 and repeat["orders"]["imported_items"] == 0
    bad = five_files("offline")
    bad["ops_traffic"] = ("ops.csv", "biz_date,channel,phone\n2026-12-03,offline,\n")
    assert upload(bad).json()["detail"]["error_code"] == "PII_DETECTED"
    state = dashboard()
    assert state["store"]["snapshot_id"] == repeat["snapshot_id"] and state["sales"]["data"]["completed_orders"] == 1
    assert upload(five_files("offline")).json()["orders"]["imported_orders"] == 1
    assert dashboard()["sales"]["data"]["completed_orders"] == 2
    from backend.main import app
    other = TestClient(app)
    assert other.get("/api/store/dashboard", params=args).status_code == 403
    assert other.delete("/api/merchant/" + args["store_id"]).status_code == 403
    assert upload({"orders": five_files()["orders"]}).status_code == 422


def test_scenario_d_and_evaluation_snapshot(client):
    def dash():
        return client.get("/api/store/dashboard").json()
    d = dash()
    sales = d["sales"]["data"]
    assert [sales[k] for k in ("daily_avg_orders","avg_contribution_profit_fen","dynamic_break_even_orders","daily_operating_profit_fen")] == [165,380,334,-63967]
    assert client.get("/api/eval/run").json()["passed_count"] == 5
    assert d["store"]["snapshot_id"] == dash()["store"]["snapshot_id"]


@pytest.mark.parametrize("budget,profit,redemptions,ratio,expected", [
    (300,9.2,80,None,(33,.4076,.4125,None,"PASS")), (300,9.2,80,.7,(33,.4076,.4125,21520,"PASS")),
    (368,9.2,80,.5,(40,.5,.5,0,"BLOCK")), (369,9.2,80,.5,(41,.5014,.5125,-100,"BLOCK")),
    (300,9.2,0,None,(33,None,None,None,"PASS")), (300,0,80,None,(None,None,None,None,"BLOCK")),
    (0,9.2,80,None,(0,0,0,None,"PASS")), (300,9.2,80,2,None), (-1,9.2,80,None,None),
    (300,9.2,80,-.01,None), (300,9.2,80,0,(33,.4076,.4125,-30000,"BLOCK")),
    (300,9.2,80,1,(33,.4076,.4125,43600,"PASS")),
])
def test_ad_boundaries(client,budget,profit,redemptions,ratio,expected):
    r=client.post("/api/simulate/ads",json={"budget_yuan":budget,"avg_contribution_profit_yuan":profit,"estimated_attributed_redemptions":redemptions,"incremental_ratio":ratio})
    if expected is None:
        assert r.status_code==422
        return
    data=r.json()
    s=data["simulation"]["data"]
    values=tuple(s[k] for k in ("breakeven_incremental_redemptions","theoretical_breakeven_incremental_ratio","integer_breakeven_order_ratio","net_incremental_profit_fen"))
    assert (*values,data["guardrail"]["final_status"])==expected
    if ratio is not None:
        sensitivity=s["sensitivity"]
        nets=[sensitivity[k+"_net_profit_fen"] for k in ("pessimistic","base","optimistic")]
        assert nets==sorted(nets)


def test_bundle_promotion_threshold_and_l0(client):
    req={"items":[{"sku_id":"C001","qty":1},{"sku_id":"B001","qty":1}],"proposed_price_yuan":25.9,"merchant_discount_yuan":3}
    def bundle(**overrides):
        return client.post("/api/simulate/bundle",json={**req,**overrides})
    s=bundle().json()["simulation"]["data"]
    assert s["bom_cost_fen"]+s["item_packaging_fen"]==780 and s["order_packaging_fen"]==120
    assert bundle(merchant_discount_yuan=-3).status_code==422
    assert bundle(items=[{"sku_id":"C001","qty":0}]).status_code==422
    assert bundle(promotion="threshold",threshold_yuan=26).json()["simulation"]["data"]["net_revenue_fen"]==2590
    assert bundle(promotion="threshold",threshold_yuan=25.9).json()["simulation"]["data"]["net_revenue_fen"]==2290
    assert client.post("/api/estimate/l0",json={"avg_cogs_yuan":-6}).status_code==422
    l0=client.post("/api/estimate/l0",json={"monthly_fixed_cost_yuan":None}).json()
    assert l0["conditional_break_even_orders"] is None
    lo,hi=l0["weighted_profit_range_yuan"]
    assert lo<l0["weighted_avg_profit_est_yuan"]<hi


def test_import_error_identifies_file_line_and_keeps_original_data(client):
    initial = client.post("/api/import/csv", files=five_files()).json()
    invalid = five_files("offline")
    invalid["orders"] = ("orders.csv", invalid["orders"][1].replace(",1.5,3.5", ",,3.5"))
    result = client.post("/api/import/csv", files=invalid)
    assert result.status_code == 422
    assert "orders.csv 第 2 行" in result.json()["detail"]["message"]
    assert "platform_tech_fee_yuan" in result.json()["detail"]["message"]
    args = {k: initial[k] for k in ("data_mode", "store_id", "start_date", "end_date")}
    assert client.get("/api/store/dashboard", params=args).json()["store"]["snapshot_id"] == initial["snapshot_id"]


def test_offline_fee_assumptions_and_direct_discount(client):
    req = {"channel": "offline", "promotion":"direct", "items":[{"sku_id":"C001","qty":1}],
           "proposed_price_yuan":20, "merchant_discount_yuan":2, "platform_subsidy_yuan":1,
           "merchant_fulfillment_fee_yuan":0}
    def simulate(rate):
        result = client.post("/api/simulate/bundle",json={**req,"platform_tech_fee_rate":rate})
        return result.json()["simulation"]["data"]
    zero, eight = simulate(0), simulate(.08)
    assert zero["net_revenue_fen"] == eight["net_revenue_fen"] == 1900
    assert zero["tech_fee_fen"] == 0 and eight["tech_fee_fen"] == 152
    assert zero["contribution_profit_pre_ad_fen"] - eight["contribution_profit_pre_ad_fen"] == 152


def test_polish_four_edge_cases(client):
    from backend.core.guardrails import evaluate_guardrails
    # 1. R004 / R011 2-decimal precision
    g4 = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 800, "completed_orders": 50, "on_time_rate": 0.9799, "on_time_sample_size": 50})
    assert "97.99% < 98.00%" in g4["rule_hits"][0]["message"]
    g11 = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 800, "completed_orders": 50, "bad_review_rate": 0.0801, "bad_review_sample_size": 50})
    assert "8.01% > 8.00%" in g11["rule_hits"][0]["message"]

    # 2. L0 conditional break-even range & avg_price_yuan > 0
    assert client.post("/api/estimate/l0", json={"avg_price_yuan": 0, "avg_cogs_yuan": 6}).status_code == 422
    l0 = client.post("/api/estimate/l0", json={"avg_price_yuan": 22, "avg_cogs_yuan": 6, "monthly_fixed_cost_yuan": 38000}).json()
    be_lo, be_hi = l0["conditional_break_even_range_orders"]
    assert be_lo <= l0["conditional_break_even_orders"] <= be_hi

    # 3. Bundle merchant_discount > proposed_price rejected
    r_over = client.post("/api/simulate/bundle", json={
        "items": [{"sku_id": "C001", "qty": 1}],
        "proposed_price_yuan": 10, "merchant_discount_yuan": 12, "merchant_fulfillment_fee_yuan": 0,
    })
    assert r_over.status_code == 422

    # 4. Scenario C with missing ops data does not claim healthy ops
    client.post("/api/sandbox/load/scenario_c")
    from backend.core.db import get_connection
    with get_connection() as conn:
        conn.execute("UPDATE ops_and_traffic_daily SET stock_status = NULL WHERE store_id = 'sandbox_store'")
        conn.commit()
    res_c = client.post("/api/chat", json={"store_id": "sandbox_store", "data_mode": "sandbox", "message": "这周生意怎么跌了？"}).json()
    assert res_c["decision"] == "needs_data"
    assert "门店履约健康" not in res_c["summary"]
    assert "暂不判断门店履约是否健康" in res_c["summary"]


def test_llm_providers_and_safety_fallback(client, monkeypatch):
    # 1. Providers endpoint lists Chinese LLM presets with official DeepSeek model
    prov = client.get("/api/llm/providers").json()
    assert {"deepseek", "doubao", "qwen", "zhipu", "kimi"}.issubset(set(prov["presets"].keys()))
    assert prov["presets"]["deepseek"]["default_model"] == "deepseek-flash"
    assert prov["presets"]["deepseek"]["base_url"] == "https://api.deepseek.com"
    # 2. Test endpoint without key fails gracefully with app_validation source
    t = client.post("/api/llm/test", json={}).json()
    assert t["ok"] is False
    assert t["error_source"] == "app_validation"

    from backend.agent import llm_client
    assert llm_client.normalize_chat_url("https://api.deepseek.com") == "https://api.deepseek.com/chat/completions"
    assert llm_client.normalize_chat_url("https://api.deepseek.com/v1/") == "https://api.deepseek.com/v1/chat/completions"
    assert llm_client.normalize_chat_url("https://api.deepseek.com/chat/completions") == "https://api.deepseek.com/chat/completions"
    assert "[REDACTED]" in llm_client.redact_secrets("Authorization: Bearer sk-abc123456789")
    assert "sk-abc123456789" not in llm_client.redact_secrets("key=sk-abc123456789")

    # 3. Mocked LLM response works for normal query & preserves deterministic facts
    def fake_post(cfg, messages, **kwargs):
        if "意图路由器" in messages[0]["content"]:
            return {"content": '{"intent": "profit_erosion", "sub_intent": null}', "latency_ms": 12, "model": "deepseek-flash"}
        return {"content": "当前单量涨到165单但日亏639.67元，核心是补贴压低单均贡献至3.80元。建议先关叠加满减。", "latency_ms": 45, "model": "deepseek-flash"}
    monkeypatch.setattr(llm_client, "_post_chat_completions", fake_post)
    r = client.post("/api/chat", json={
        "store_id": "sandbox_store", "data_mode": "sandbox",
        "message": "我感觉最近越卖越亏怎么回事",
        "llm_config": {"provider": "deepseek", "api_key": "sk-test-dummy"},
    }).json()
    assert r["llm_meta"]["used"] is True
    assert r["llm_meta"]["model"] == "deepseek-flash"
    assert "639.67" in r["summary"]

    # 4. Safety post-check blocks contradictory LLM health claim when ops tool fails
    def bad_llm(cfg, messages, **kwargs):
        if "意图路由器" in messages[0]["content"]:
            return {"content": '{"intent": "revenue_decline", "sub_intent": null}', "latency_ms": 10, "model": "deepseek-flash"}
        return {"content": "门店履约健康，可以直接投广。", "latency_ms": 20, "model": "deepseek-flash"}
    monkeypatch.setattr(llm_client, "_post_chat_completions", bad_llm)
    client.post("/api/sandbox/load/scenario_b")
    r_bad = client.post("/api/chat", json={
        "store_id": "sandbox_store", "data_mode": "sandbox",
        "message": "这周生意怎么跌了？",
        "fault_tools": ["get_channel_and_ops_breakdown"],
        "llm_config": {"provider": "deepseek", "api_key": "sk-test-dummy"},
    }).json()
    assert r_bad["llm_meta"]["used"] is False
    assert r_bad["llm_meta"]["fallback_reason"] == "safety_or_empty_fallback"
    assert "门店履约健康" not in r_bad["summary"]

    # 5. Upstream timeout falls back to deterministic rule engine cleanly
    def timeout_llm(cfg, messages, **kwargs):
        raise llm_client.LLMCallError("网络或超时异常：TimeoutError", error_source="proxy_or_network", request_url="https://api.deepseek.com/chat/completions")
    monkeypatch.setattr(llm_client, "_post_chat_completions", timeout_llm)
    r_to = client.post("/api/chat", json={
        "store_id": "sandbox_store", "data_mode": "sandbox",
        "message": "这周生意怎么跌了？",
        "llm_config": {"provider": "deepseek", "api_key": "sk-test-dummy"},
    }).json()
    assert r_to["llm_meta"]["used"] is False
    assert "超时" in (r_to["llm_meta"].get("fallback_reason") or "")
    assert r_to["summary"]


