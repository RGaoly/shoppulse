import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize("stop_early, net_revenue_fen, contribution_fen", [
    (False, 7800, 4600),
    (True, 7800, 4600),
    (False, -500, -3700),
])
def test_manual_closed_loop_with_hourly_observations(tmp_path, monkeypatch, stop_early, net_revenue_fen, contribution_fen):
    from backend.main import app

    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "experiment.sqlite3"))
    with TestClient(app) as owner, TestClient(app) as stranger:
        store = owner.post("/api/merchant").json()["store_id"]
        path = f"/api/merchant/{store}"
        evidence = []
        for key, value, quote in [
            ("hourly.offline.1600.guests", 6, "16–17点观察到6位客人"),
            ("hourly.offline.1600.drinks", 6, "16–17点观察到6杯"),
            ("hourly.offline.1600.parties", 3, "16–17点有3批"),
            ("hourly.delivery.1600.orders", 0, "16–17点未观察到外卖"),
            ("hourly.offline.1700.orders", 1, "17–18点一笔订单"),
            ("hourly.offline.1700.revenue_yuan", 42, "17–18点一笔42元订单"),
        ]:
            observation = owner.post(path + "/model", json={
                "key": key, "value": value, "source": "user_stated",
                "evidence": quote, "valid_from": "2026-06-01", "valid_through": "2026-06-01",
            })
            assert observation.status_code == 200
            evidence.append(observation.json()["record_id"])
        baseline = {"orders": 1, "net_revenue_fen": 4200, "variable_cost_fen": 1600}
        candidate = {"title": "限时引导到店", "hypothesis": "待测闲置产能",
                     "conditions": "需要同类时段对照；成本暂为假设",
                     "evidence_ids": evidence, "baseline": baseline, "budget_fen": 300,
                     "forecast": {"orders": 3, "net_revenue_fen": 10400, "variable_cost_fen": 4600}}
        saved = owner.post(path + "/strategies", json=candidate)
        assert saved.status_code == 200
        strategy = saved.json()
        assert strategy["predicted_incremental_profit_fen"] == 2900
        plan = {"start": "2026-06-02", "end": "2026-06-02", "comparable_window": "17:00-18:00",
                "stop_conditions": "排队干扰日常营业时停止", "target_incremental_profit_fen": 2000}
        confirm = path + f"/strategies/{strategy['strategy_id']}/confirm"
        assert stranger.post(confirm, json=plan).status_code == 403
        exp = owner.post(confirm, json=plan).json()
        assert exp["status"] == "confirmed"
        run = path + f"/experiments/{exp['experiment_id']}"
        outcome = {"totals": {"orders": 2, "net_revenue_fen": net_revenue_fen, "variable_cost_fen": 3200},
                   "actual_spend_fen": 400, "feedback": "现场观察记录", "next_decision": "iterate"}
        assert owner.post(run + "/results", json=outcome).status_code == 409
        assert owner.patch(run, json={"status": "running"}).json()["status"] == "running"
        if stop_early:
            assert owner.patch(run, json={"status": "stopped"}).json()["status"] == "stopped"
        result = owner.post(run + "/results", json=outcome).json()
        assert result["status"] == ("stopped" if stop_early else "completed")
        assert owner.post(run + "/results", json=outcome).status_code == 409
        evaluation = result["evaluation"]
        assert evaluation["actual_incremental_profit_fen"] == contribution_fen - 3000
        assert evaluation["prediction_error_fen"] == contribution_fen - 5900
        assert evaluation["contribution_variance_fen"] - evaluation["spend_variance_fen"] == contribution_fen - 5900
        model = owner.get(path + "/model").json()["parameters"]
        assert any(p["record_id"] == evaluation["calibration_id"] and p["value"] == contribution_fen / 2 for p in model)
        assert owner.get(path + "/strategies").json()["strategies"][0]["experiment"]["evaluation"] == evaluation
