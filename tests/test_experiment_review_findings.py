import json
from contextlib import closing

from fastapi.testclient import TestClient
from backend.agent.tool_registry import ReviewQuery, dispatch, _quoted_numbers
from backend.core.db import get_connection, get_store
from backend.main import app


def test_multi_window_results_remain_retrievable_without_owner_notes(tmp_path, monkeypatch):
    database = str(tmp_path / "review.sqlite")
    monkeypatch.setenv("SHOPPULSE_DB_PATH", database)
    private_note = "测试备注 owner@example.invalid"
    with TestClient(app) as owner:
        store_id = owner.post("/api/merchant").json()["store_id"]
        path = "/api/merchant/" + store_id
        param = owner.post(path + "/model", json={"key": "cost.drink", "source": "user_stated",
                                                  "value": 2, "evidence": "2元"}).json()
        candidate = {"title": private_note, "conditions": private_note, "hypothesis": private_note,
                     "evidence_ids": [param["record_id"]], "budget_fen": 200,
                     "baseline": {"orders": 1, "net_revenue_fen": 2000, "variable_cost_fen": 1000},
                     "forecast": {"orders": 2, "net_revenue_fen": 4000, "variable_cost_fen": 2000}}
        strategy = owner.post(path + "/strategies", json=candidate).json()
        plan = {"start": "2026-10-01", "end": "2026-10-04", "comparable_window": "16:00-17:00",
                "target_incremental_profit_fen": 5000, "stop_conditions": private_note}
        exp = owner.post(path + f"/strategies/{strategy['strategy_id']}/confirm", json=plan).json()
        run = path + "/experiments/" + exp["experiment_id"]
        owner.patch(run, json={"status": "running"}).raise_for_status()
        outcome = {"totals": {"orders": 4, "net_revenue_fen": 8000, "variable_cost_fen": 4000},
                   "actual_spend_fen": 300, "feedback": private_note, "next_decision": "iterate"}
        assert not owner.post(run + "/results", json=outcome).is_success
        evaluation = owner.post(run + "/results", json={**outcome, "observed_windows": 2}).json()["evaluation"]
        assert evaluation["actual_incremental_profit_fen"] == 1700
        assert evaluation["prediction_error_fen"] == 100
        assert not evaluation["target_met"]
        for _ in range(9):
            owner.post(path + "/strategies", json=candidate).raise_for_status()
        with closing(get_connection(database)) as db:
            results = dispatch(db, get_store(db, store_id), None, "review_experiments", ReviewQuery(), "", set())
            assert results["data"]["strategies"][0]["experiment"]["evaluation"]["prediction_error_fen"] == 100
            assert private_note not in json.dumps(results, ensure_ascii=False)
    assert 12000 in _quoted_numbers("月租1.2万元")
