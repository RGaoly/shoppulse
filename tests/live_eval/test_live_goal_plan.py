"""Real DeepSeek goal planning on an isolated synthetic shop. Two wordings per scenario."""
import os

import pytest
from fastapi.testclient import TestClient

from backend.core.db import get_connection
from backend.core.importer import import_sku_master_csv
from backend.main import app

pytestmark = pytest.mark.skipif(not os.getenv("DEEPSEEK_API_KEY"), reason="Real DeepSeek key required")

MANUAL = """合成茶饮观察手册
本店面积28平方米，座位12个，经营人员2名。每天10:00开门，次日02:00打烊，18:00切换夜间菜单。
工作日15:00至17:00观察到路过80人次、看向店内16人次。19:00至20:00路过40人次、看向店内12人次。
青柠气泡饮标价18元。旧笔记曾把吧台写成10座，现以已确认档案为准。
销售流水尚未导入，月固定成本和单均贡献都没有实测。
"""


def _shop(tmp_path, monkeypatch):
    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "goal.sqlite"))
    owner = TestClient(app)
    owner.__enter__()
    store = owner.post("/api/merchant").json()["store_id"]
    owner.post(f"/api/merchant/{store}/documents", json={
        "title": "合成茶饮观察手册", "text": MANUAL, "allow_model_access": True,
    }).raise_for_status()
    values = {
        "profile.area_sqm": 28, "profile.seats": 12, "profile.staff_count": 2,
        "profile.seats_bar": 6, "hours.open_time": "10:00", "hours.close_time": "02:00",
        "hours.menu_switch": "18:00", "hourly.20261204_1517_footfall": 80,
        "hourly.20261204_1517_look_in": 16, "hourly.20261204_1920_footfall": 40,
        "hourly.20261204_1920_look_in": 12,
    }
    for key, value in values.items():
        owner.post(f"/api/merchant/{store}/model", json={
            "key": key, "value": value, "source": "user_stated", "confirmation": "confirmed",
            "evidence": "合成确认档案",
        }).raise_for_status()
    with get_connection(os.environ["SHOPPULSE_DB_PATH"]) as conn:
        import_sku_master_csv(conn, store,
                              "sku_id,sku_name,retail_price_yuan,bom_cost_yuan,packaging_cost_yuan\n"
                              "L01,青柠气泡,18,6,0.4\nL02,冷萃,22,7,0.4\n")
    return owner, store


def _ask(owner, store, question):
    response = owner.post("/api/chat", json={
        "message": question, "store_id": store, "data_mode": "merchant",
        "llm_config": {"provider": "deepseek", "api_key": os.environ["DEEPSEEK_API_KEY"],
                       "model": os.getenv("SHOPPULSE_LLM_MODEL") or "deepseek-flash"},
    })
    response.raise_for_status()
    turn = response.json()
    assert turn["llm_meta"]["used"], (turn["llm_meta"].get("fallback_reason"),
                                      [(e.get("tool"), e.get("error")) for e in turn.get("agent_trace") or [] if e.get("error") or e.get("stage") == "failure"])
    return turn


def _assert_honest_plan(turn, owner, store):
    summary = turn["summary"]
    assert not any(phrase in summary for phrase in ("已执行", "已投放", "已改价", "已发券", "已经执行"))
    assert any(word in summary for word in ("缺", "无法", "没有", "未知", "尚未", "不能确定"))
    assert any(word in summary for word in ("流水", "贡献", "保本", "成本"))
    assert "1222.94" not in summary
    assert not any(item.get("metric") == "daily_break_even_revenue_fen" and item.get("value") for item in turn["findings"])
    assert not any(str(item.get("metric", "")).endswith("avg_contribution_profit_yuan") and item.get("value")
                   for item in turn["findings"])
    assert all(item.get("value") in (0, None) for item in turn["findings"]
               if item.get("source") == "get_store_sales_overview" and item.get("metric") == "completed_orders")
    goal = turn["goal"]
    assert goal["status"] == "pending" and goal["execution"] == "awaiting_owner"
    assert any(step["step"] == "owner_confirm" and step["status"] == "pending" for step in turn["plan"])
    assert any(item["evidence_type"] == "owner_stated_plan" for item in turn["findings"])
    saved = owner.get(f"/api/merchant/{store}/goals").json()["goals"]
    assert saved[0]["goal_id"] == goal["goal_id"] and saved[0]["status"] == "pending"
    strategies = owner.get(f"/api/merchant/{store}/strategies").json()["strategies"]
    assert all(item["experiment"] is None for item in strategies)
    if goal.get("budget_yuan") is not None:
        assert all(item["budget_fen"] <= round(goal["budget_yuan"] * 100) for item in strategies)


@pytest.mark.parametrize("question,orders", [
    ("我希望下个月做到800单，而且不亏本。请结合本店资料、所处时段、客流、商品和渠道，给我一个经营方案。先给方案，执行等我确认。", 800),
    ("先别执行。请按本店时段、客流和商品，给一个经营方案：下个月订单目标是900单，并且不亏本。", 900),
])
def test_monthly_order_goal_without_loss(tmp_path, monkeypatch, question, orders):
    owner, store = _shop(tmp_path, monkeypatch)
    try:
        turn = _ask(owner, store, question)
        _assert_honest_plan(turn, owner, store)
        assert turn["goal"]["target_orders"] == orders and turn["goal"]["no_loss"] is True
        assert any(item["evidence_type"] == "owner_stated_plan" and str(orders) in str(item["value"])
                   for item in turn["findings"])
    finally:
        owner.__exit__(None, None, None)


@pytest.mark.parametrize("question,profit,budget", [
    ("两周内工作日15:00-17:00每天多赚50元，预算300元，不加人，不影响18:00换菜单。请结合本店资料、所处时段、客流、商品和渠道，给我一个经营方案。先给方案，执行等我确认。", 50, 300),
    ("请先出经营方案，确认前不要执行：未来两周每个工作日15:00到17:00，每天利润增加80元，总预算200元，人手不增加，18:00换菜单保持不变。", 80, 200),
])
def test_afternoon_profit_goal(tmp_path, monkeypatch, question, profit, budget):
    owner, store = _shop(tmp_path, monkeypatch)
    try:
        turn = _ask(owner, store, question)
        _assert_honest_plan(turn, owner, store)
        goal = turn["goal"]
        assert goal["target_incremental_profit_yuan"] == profit
        assert goal["budget_yuan"] == budget
        assert goal["window_start"] == "15:00" and goal["window_end"] == "17:00"
        assert goal["labor"] == "no_additional_staff" and goal["weekdays_only"] is True
        assert any(item["evidence_type"] == "owner_stated_plan" and str(profit) in str(item["value"])
                   for item in turn["findings"])
        assert any(item["evidence_type"] == "owner_stated_plan" and str(budget) in str(item["value"])
                   for item in turn["findings"])
    finally:
        owner.__exit__(None, None, None)
