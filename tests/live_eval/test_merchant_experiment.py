"""Actual DeepSeek planning followed by explicit owner-operated REST transitions."""
import os

import pytest
from fastapi.testclient import TestClient

from backend.core.db import get_connection


@pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY", "").strip(), reason="DEEPSEEK_API_KEY is not configured")
def test_live_cafe_bar_experiment(tmp_path, monkeypatch):
    from backend.main import app

    path_db = str(tmp_path / "pilot.sqlite3")
    monkeypatch.setenv("SHOPPULSE_DB_PATH", path_db)
    with TestClient(app) as owner:
        store = owner.post("/api/merchant").json()["store_id"]
        path = f"/api/merchant/{store}"
        sid = None

        def ask(message):
            nonlocal sid
            r = owner.post("/api/chat", json={"message": message, "store_id": store, "data_mode": "merchant",
                          "session_id": sid, "llm_config": {"provider": "deepseek",
                          "api_key": os.environ["DEEPSEEK_API_KEY"]}})
            assert r.status_code == 200
            turn = r.json()
            assert turn["llm_meta"]["used"], turn["llm_meta"]
            assert sid is None or turn["session_id"] == sid
            sid = turn["session_id"]
            return turn

        captured = ask("我的店白天卖咖啡、晚上卖酒。2026-06-01 下午16—17点有6名消费者、6杯饮品、"
                       "3个消费批次，16点时段观察到0笔外卖；17—18点暂时只有1笔42元订单。财务资料还有缺项。"
                       "请分别记下带日期、时段及来源的观测值，并把‘非高峰闲置产能’记为待验证假设，不能推断全天。")
        assert any(t["tool"] == "record_merchant_parameters" and t["status"] == "ok" for t in captured["tool_trace"])
        records = owner.get(path + "/model").json()["parameters"]
        observations = [p for p in records if p["key"].startswith("hourly.") and p["source"] == "user_stated"]
        values = [p["value"] for p in observations if p["evidence"]]
        assert values.count(6) >= 2 and {0, 1, 3, 42} <= set(values)
        assert any(p["key"].startswith("hypothesis.") and p["confirmation"] == "pending" for p in records)

        ask("补充试算用的假设：下午可卖一款售价28元的咖啡，每杯变动成本暂估9元。"
            "只在同类17—18点时段比较；以那笔42元订单暂估变动成本18元为基线，再假设额外卖出2杯咖啡。"
            "额外支出最多10元；不要把估算当实际，请保存这些有用参数。")
        proposal = ask("请基于记过的观测、菜单与成本假设，提出一个可试的方案。读取本店经营模型，"
                       "用 simulate_strategy 存候选并给出有条件的增量贡献预测；基线只有一个观察窗口，不能代表全日。")
        strategies = owner.get(path + "/strategies").json()["strategies"]
        assert any(t["tool"] == "simulate_strategy" for t in proposal["tool_trace"])
        s = next(row for row in strategies if row["predicted_incremental_profit_fen"] > 0)
        assert s["baseline_quality"] == "limited_sample"
        assert s["experiment"] is None
        assert set(s["evidence_ids"]) <= {p["record_id"] for p in owner.get(path + "/model").json()["parameters"]}
        plan = {"start": "2026-06-02", "end": "2026-06-02", "comparable_window": "17:00-18:00",
                "target_incremental_profit_fen": s["predicted_incremental_profit_fen"], "stop_conditions": "超过预算停止"}
        exp = owner.post(path + f"/strategies/{s['strategy_id']}/confirm", json=plan)
        assert exp.status_code == 200
        run = path + f"/experiments/{exp.json()['experiment_id']}"
        assert owner.patch(run, json={"status": "running"}).status_code == 200
        actual = owner.post(run + "/results", json={"totals": {"orders": 5, "net_revenue_fen": 14000,
                            "variable_cost_fen": 4500}, "actual_spend_fen": 800,
                            "feedback": "人流偏低", "next_decision": "iterate"}).json()["evaluation"]
        assert actual["actual_incremental_profit_fen"] == 8700 - s["baseline_contribution_fen"]
        assert actual["prediction_error_fen"] == actual["actual_incremental_profit_fen"] - s["predicted_incremental_profit_fen"]
        recap = ask("请读取已完成的实验，结合实际支出和贡献，解释预测偏差。不要把一次实验当成因果或全天代表。")
        assert any(t["tool"] == "review_experiments" for t in recap["tool_trace"])
        assert any(f["metric"].endswith("prediction_error_fen") and f["value"] == actual["prediction_error_fen"]
                   for f in recap["findings"])
    with get_connection(path_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM orders_fact WHERE store_id=?", (store,)).fetchone()[0] == 0
