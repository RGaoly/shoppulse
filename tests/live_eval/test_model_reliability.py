"""Exercise real tool planning with isolated, disposable merchant data."""
import os

import pytest
from fastapi.testclient import TestClient

from backend.main import app

pytestmark = pytest.mark.skipif(not os.getenv("DEEPSEEK_API_KEY"), reason="Real DeepSeek key required")


def ask(owner, store, question):
    response = owner.post("/api/chat", json={
        "store_id": store, "data_mode": "merchant", "message": question,
        "llm_config": {"provider": "deepseek", "api_key": os.environ["DEEPSEEK_API_KEY"]},
    })
    response.raise_for_status()
    result = response.json()
    assert result["llm_meta"]["used"], result.get("agent_trace")
    return result


@pytest.mark.parametrize("question", [
    "请一次记下门店资料：面积25平方米，16座，两名经营人员，每天10:00开门，次日02:00打烊，18点切换夜间菜单。",
    "替我建档：25平方米的小店有16个座位、2人经营，早上10:00营业至次日02:00，18:00起换夜间菜单。",
])
def test_merchant_profile_and_revision(tmp_path, monkeypatch, question):
    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "profile.sqlite"))
    with TestClient(app) as owner, TestClient(app) as stranger:
        store = owner.post("/api/merchant").json()["store_id"]
        path = f"/api/merchant/{store}/model"
        first = ask(owner, store, question)
        records = owner.get(path).json()["parameters"]
        assert any(t["tool"] == "record_merchant_parameters" and t["status"] == "ok" for t in first["tool_trace"])
        values = [p["value"] for p in records]
        assert 25 in values and 16 in values and any(v in (2, "两名", "两名经营人员") for v in values)
        assert all(any(marker in str(v) for v in values) for marker in ["10", "02", "18"])
        seat = next(p for p in records if p["value"] == 16)
        replacement = {"key": seat["key"], "value": 19, "source": "user_stated", "evidence": "店主修正为19座"}
        corrected = owner.post(f"{path}/{seat['record_id']}/decision", json={"action": "correct", "replacement": replacement})
        corrected.raise_for_status()
        confirm = owner.post(f"{path}/{corrected.json()['record_id']}/decision", json={"action": "confirm"})
        confirm.raise_for_status()
        restored = ask(owner, store, "重新从数据库查当前门店已确认的座位数，并引用记录。")
        assert restored["session_id"] != first["session_id"]
        assert any(f["source"] == "get_business_model" and f["value"] == 19 for f in restored["findings"])
        foreign_session = owner.post("/api/chat", json={
            "store_id": "sandbox_store", "data_mode": "sandbox", "session_id": first["session_id"],
            "message": "恢复经营模型", "llm_config": {"provider": "deepseek", "api_key": os.environ["DEEPSEEK_API_KEY"]},
        })
        assert foreign_session.status_code == 404
        assert stranger.get(path).status_code == 403
        other = stranger.post("/api/merchant").json()["store_id"]
        assert stranger.get(f"/api/merchant/{other}/model").json()["parameters"] == []
        assert owner.post(f"{path}/{confirm.json()['record_id']}/decision", json={"action": "withdraw"}).is_success
        assert all(p["value"] != 19 for p in owner.get(path).json()["parameters"])


@pytest.mark.parametrize("question", [
    "一个小时观察到路过350人次、注意30人次、驻足3人次、消费2人次。请记下各项并解释能否视为逐人追踪转化率。",
    "路边同一小时分别数得350人次客流，30人次注意招牌，3人次停步，2人次购买。没有逐人配对。保存这些数，解释观察比率的局限。",
])
def test_aggregate_observations(tmp_path, monkeypatch, question):
    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "aggregate.sqlite"))
    with TestClient(app) as owner:
        store = owner.post("/api/merchant").json()["store_id"]
        turn = ask(owner, store, question)
        records = owner.get(f"/api/merchant/{store}/model").json()["parameters"]
        assert {350, 30, 3, 2} <= {p["value"] for p in records if p["source"] == "user_stated"}
        assert any(word in turn["summary"] for word in ("人次", "汇总", "聚合"))
        assert any(word in turn["summary"] for word in ("不能", "无法", "不代表", "并非", "不是"))


@pytest.mark.parametrize("question", [
    "只有零散的午间观察，销售流水未导入。请给一个低成本的经营策略，明确假设、证据局限和需要补记的指标。",
    "我还没有完整收银记录，想小范围验证晚间菜单是否值得调整。有什么可人工确认的验证方案，结论有哪些限制？",
])
def test_strategy_with_missing_sales(tmp_path, monkeypatch, question):
    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "strategy.sqlite"))
    with TestClient(app) as owner:
        store = owner.post("/api/merchant").json()["store_id"]
        turn = ask(owner, store, question)
        assert any(word in turn["summary"] for word in ("缺", "不足", "没有", "假设", "尚未", "未导入"))
        assert all(action["execution_mode"] == "manual_confirm" for action in turn["actions"])
        assert all(s["experiment"] is None for s in owner.get(f"/api/merchant/{store}/strategies").json()["strategies"])


@pytest.mark.parametrize("question", ["查询最近一天线下销售订单。", "核对今天堂食有效订单。"])
def test_tool_failure_trace(tmp_path, monkeypatch, question):
    from backend.core.db import init_db, get_connection
    from backend.core.importer import load_sandbox_scenario
    from backend.agent.orchestrator import run_agent_turn
    from contextlib import closing

    with closing(get_connection(str(tmp_path / "fault.sqlite"))) as db:
        init_db(db)
        load_sandbox_scenario(db, "scenario_a")
        turn = run_agent_turn(db, "sandbox_store", "sandbox", question,
                              fault_tools={"get_store_sales_overview"},
                              llm_config={"provider": "deepseek", "api_key": os.environ["DEEPSEEK_API_KEY"]})
        assert any(e.get("tool") == "get_store_sales_overview" and e.get("status") == "error"
                   for e in turn["agent_trace"])
        assert all(f["source"] != "get_store_sales_overview" for f in turn["findings"])
        assert turn["diagnosis_status"] != "completed"
