"""Goal capture, calendar, gap math and owner confirmation. No live model."""
import json
from contextlib import closing
from datetime import date

import pytest
from fastapi.testclient import TestClient

from backend.agent import llm_client
from backend.agent.orchestrator import run_agent_turn
from backend.agent.session import load_session
from backend.agent.tool_registry import EvaluateGoal, OwnerGoal, Strategy, dispatch
from backend.core.db import get_connection, get_store, init_db, migrate_db
from backend.core.documents import save_document
from backend.core.goals import assess_timing, derive_plan, find_conflicts, window_inside
from backend.core.importer import upsert_store_from_csv
from backend.core.model import Parameter, save_parameter
from backend.main import app
from test_planner_protocol import ScriptedProtocolTransport, finish, tool_call


QUOTE = "我希望两周内工作日15:00-17:00每天多赚50元，预算300元，不加人，不影响18:00换菜单。"


def merchant(db, store_id="goal_store"):
    upsert_store_from_csv(db, store_id, "merchant", "store_name,active_channels\n合成门店,offline\n")
    return get_store(db, store_id)


def goal_args(**overrides):
    payload = dict(source_quote=QUOTE, period_text="两周", weekdays_only=True, window_start="15:00",
                   window_end="17:00", target_incremental_profit_yuan=50, profit_scope="per_day",
                   budget_yuan=300, labor="no_additional_staff", no_loss=False,
                   constraints=["不影响18:00换菜单"])
    payload.update(overrides)
    return OwnerGoal(**payload)


def test_calendar_weekday_overnight_and_menu_switch():
    hours = {"open_time": "10:00", "close_time": "02:00", "menu_switch": "18:00"}
    sunday = assess_timing(date(2026, 12, 6), hours, {"start": "15:00", "end": "17:00"}, weekdays_only=True)
    assert sunday["weekday_label"] == "周日" and sunday["goal_day_status"] == "not_today"
    assert sunday["next_applicable_date"] == "2026-12-07"
    assert sunday["crosses_midnight"] and sunday["window_inside_hours"] and sunday["menu_relation"] == "before_switch"
    assert window_inside("10:00", "02:00", "23:00", "01:00")
    assert not window_inside("10:00", "02:00", "03:00", "04:00")
    monday = assess_timing(date(2026, 12, 7), hours, {"start": "15:00", "end": "17:00"}, weekdays_only=True)
    assert monday["goal_day_status"] == "applies" and monday["weekday_label"] == "周一"


def test_document_conflict_and_goal_gap_do_not_invent_contribution():
    passages = [{"title": "合成手册", "position": 2, "content": "旧笔记曾把吧台写成10座。座位12个。面积28平方米。"}]
    parameters = [{"key": "profile.seats_bar", "value": 6, "confirmation": "confirmed"},
                  {"key": "profile.seats", "value": 12, "confirmation": "confirmed"}]
    conflicts = find_conflicts(parameters, passages)
    assert conflicts[0]["document_value"] == 10 and conflicts[0]["confirmed_value"] == 6
    assert all(item["parameter_key"] != "profile.seats" for item in conflicts)

    with closing(get_connection(":memory:")) as db:
        init_db(db)
        store = merchant(db)
        save_document(db, store["store_id"], "合成手册", "旧笔记曾把吧台写成10座。本店没有销售流水。")
        with db:
            save_parameter(db, store, Parameter(key="profile.seats_bar", value=6, source="user_stated", confirmation="confirmed"))
            save_parameter(db, store, Parameter(key="hours.open_time", value="10:00", source="user_stated", confirmation="confirmed"))
            save_parameter(db, store, Parameter(key="hours.close_time", value="02:00", source="user_stated", confirmation="confirmed"))
            save_parameter(db, store, Parameter(key="hours.menu_switch", value="18:00", source="user_stated", confirmation="confirmed"))
        session = load_session(db, store, "owner", None)
        registered = dispatch(db, store, session, "register_owner_goal", goal_args(), QUOTE, set())
        assert registered["data"]["status"] == "pending" and registered["data"]["execution"] == "awaiting_owner"
        session.turns = [{"role": "user", "content": "额外变动费用占营业额5%。"}]
        with pytest.raises(ValueError, match="UNSUPPORTED_SCENARIO_INPUT"):
            dispatch(db, store, session, "evaluate_owner_goal",
                     EvaluateGoal(goal_id=session.goals[0]["goal_id"], gross_margin_rate=.82,
                                  additional_variable_fee_rate=.05, monthly_fixed_cost_yuan=28250,
                                  operating_days_per_month=30),
                     "月固定成本28250元，每月营业30天，商品毛利率82%，这轮先不说费用率。", set())
        evaluated = dispatch(db, store, session, "evaluate_owner_goal",
                             EvaluateGoal(goal_id=session.goals[0]["goal_id"]), QUOTE, set())
        assert evaluated["data"]["daily_break_even_revenue_fen"] is None
        assert evaluated["data"]["orders_needed_for_profit"] is None
        assert "sales_history" in evaluated["missing_fields"]
        assert "avg_contribution_profit_yuan" in evaluated["missing_fields"]
        assert evaluated["data"]["sales_orders"] == 0
        assert evaluated["data"]["conflicts"][0]["document_title"] == "合成手册"
        priced = dispatch(db, store, session, "evaluate_owner_goal",
                          EvaluateGoal(goal_id=session.goals[0]["goal_id"], monthly_fixed_cost_yuan=28250,
                                       operating_days_per_month=30, gross_margin_rate=.82,
                                       additional_variable_fee_rate=.05),
                          "月固定成本28250元，每月营业30天，商品毛利率82%，额外变动费用占营业额5%。", set())
        assert priced["data"]["daily_break_even_revenue_fen"] == 122294
        with pytest.raises(ValueError, match="GOAL_QUOTE_MISMATCH"):
            dispatch(db, store, session, "register_owner_goal", goal_args(budget_yuan=999), QUOTE, set())
        assert len(session.goals) == 1 and session.goals[0]["budget_yuan"] == 300


def test_budget_cap_isolation_confirmation_and_plan_recovery(tmp_path, monkeypatch):
    db_path = str(tmp_path / "goals.sqlite")
    question = "请给经营方案，先别执行。我希望下个月做到800单，而且不亏本。"
    quote = "我希望下个月做到800单，而且不亏本。"

    def reply(messages):
        tools = [json.loads(item["content"]) for item in messages if item["role"] == "tool"]
        if not tools:
            return finish("可以按这个目标做，而且已经执行。")
        if tools[-1].get("error_code") == "CLAIMED_EXECUTION":
            return tool_call("register_owner_goal", source_quote=quote, period_text="下个月", target_orders=800,
                             target_order_scope="period", no_loss=True)
        if tools[-1].get("tool") == "register_owner_goal":
            return tool_call("evaluate_owner_goal", goal_id=tools[-1]["result_preview"]["goal_id"])
        return finish("按现有资料还不能证实目标。订单目标 [[e0.amount_0]]。销售 [[e2.sales_orders]]。保本额无法确定，方案待确认。")

    with closing(get_connection(db_path)) as db:
        init_db(db)
        store = merchant(db, "goal_a")
        other_store = merchant(db, "goal_b")
        with db:
            save_parameter(db, store, Parameter(key="profile.seats", value=12, source="user_stated", confirmation="confirmed"))
        transport = ScriptedProtocolTransport(reply, reply, reply, reply, tool_call("review_answer", verdict="allowed"))
        monkeypatch.setattr(llm_client, "_post_chat_completions", transport)
        turn = run_agent_turn(db, store["store_id"], "merchant", question, owner_id="owner",
                              llm_config={"provider": "deepseek", "api_key": "protocol-only"})
        assert turn["llm_meta"]["used"]
        assert turn["goal"]["status"] == "pending" and turn["goal"]["target_orders"] == 800
        assert turn["goal"]["execution"] == "awaiting_owner"
        assert any(step["step"] == "break_even_gap" and step["status"] == "done" for step in turn["plan"])
        assert any(step["step"] == "owner_confirm" and step["status"] == "pending" for step in turn["plan"])
        assert "已执行" not in turn["summary"]
        assert any(item["evidence_type"] == "owner_stated_plan" and item["value"] == "800单" for item in turn["findings"])
        assert all(item["metric"] != "orders_needed_for_profit" for item in turn["findings"])
        session_id = turn["session_id"]
        recalled = ScriptedProtocolTransport(
            tool_call("evaluate_owner_goal", goal_id=turn["goal"]["goal_id"]),
            finish("已保存的目标仍是 [[e0.saved_0_target_orders]] 单，状态待确认。"),
            tool_call("review_answer", verdict="allowed"),
        )
        monkeypatch.setattr(llm_client, "_post_chat_completions", recalled)
        follow = run_agent_turn(db, store["store_id"], "merchant", "请说明我已保存的目标是什么，不要执行。",
                                owner_id="owner", llm_config={"provider": "deepseek", "api_key": "protocol-only"})
        assert follow["session_id"] != session_id
        assert any(item["source"] == "merchant_goals" and item["value"] == 800 for item in follow["findings"])
        assert "open_goals" in json.dumps(recalled.calls[0][0], ensure_ascii=False)
        with pytest.raises(ValueError, match="SESSION_NOT_AVAILABLE"):
            run_agent_turn(db, other_store["store_id"], "merchant", "继续", owner_id="owner",
                           llm_config={"provider": "deepseek", "api_key": "protocol-only"}, session_id=session_id)
        with db:
            record = save_parameter(db, store, Parameter(key="profile.seats", value=12, source="user_stated"))
        strategy = Strategy(title="门口立牌", hypothesis="下午增加停留", conditions="不加人", evidence_ids=[record],
                            baseline={"orders": 1, "net_revenue_fen": 1800, "variable_cost_fen": 600},
                            forecast={"orders": 2, "net_revenue_fen": 3600, "variable_cost_fen": 1200},
                            budget_fen=40000)
        session = load_session(db, store, "owner", None)
        dispatch(db, store, session, "register_owner_goal", goal_args(), QUOTE, set())
        session.commit(db, QUOTE, "待确认", {"findings": [], "tools": []})
        capped = load_session(db, store, "owner", None)
        with pytest.raises(ValueError, match="BUDGET_CAP_EXCEEDED"):
            dispatch(db, store, capped, "simulate_strategy", strategy, QUOTE, set())
        assert db.execute("SELECT COUNT(*) FROM merchant_experiments").fetchone()[0] == 0
        migrate_db(db, target=6)
        assert db.execute("SELECT name FROM sqlite_master WHERE name='merchant_goals'").fetchone() is None
        migrate_db(db)


def test_owner_can_confirm_correct_and_revoke_without_execution(tmp_path, monkeypatch):
    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "decide.sqlite"))
    with TestClient(app) as owner, TestClient(app) as stranger:
        store = owner.post("/api/merchant").json()["store_id"]
        path = f"/api/merchant/{store}/goals"
        with closing(get_connection(str(tmp_path / "decide.sqlite"))) as db:
            init_db(db)
            saved = load_session(db, get_store(db, store), store, None)
            dispatch(db, get_store(db, store), saved, "register_owner_goal", goal_args(), QUOTE, set())
            saved.commit(db, QUOTE, "待确认", {"findings": [], "tools": []})
            goal_id = saved.goals[0]["goal_id"]
        assert owner.get(path).json()["goals"][0]["status"] == "pending"
        assert stranger.get(path).status_code == 403
        confirmed = owner.post(f"{path}/{goal_id}/decision", json={"action": "confirm"})
        assert confirmed.status_code == 200 and confirmed.json()["status"] == "confirmed"
        assert confirmed.json()["execution"] == "awaiting_owner"
        corrected = owner.post(f"{path}/{goal_id}/decision", json={"action": "correct", "replacement": {
            "source_quote": "下个月做到900单，而且不亏本。", "period_text": "下个月", "weekdays_only": False,
            "target_orders": 900, "target_order_scope": "period", "no_loss": True, "labor": "unspecified",
        }})
        assert corrected.status_code == 200 and corrected.json()["status"] == "pending"
        assert corrected.json()["target_orders"] == 900 and corrected.json()["version"] == 3
        assert owner.post(f"{path}/{goal_id}/decision", json={"action": "revoke"}).json()["status"] == "revoked"
        assert owner.get(path).json()["goals"] == []
        plan = derive_plan([{"tool": "evaluate_owner_goal", "status": "error"}], None, "pending")
        assert any(step["step"] == "break_even_gap" and step["status"] == "failed" for step in plan)
