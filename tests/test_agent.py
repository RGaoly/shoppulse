from backend.agent.orchestrator import run_offline_turn as run_agent_turn
from backend.core.db import get_connection, init_db
from backend.core.importer import load_sandbox_scenario


def test_t1_vague_triggers_clarification_without_tool_calls():
    c = get_connection(":memory:")
    init_db(c)
    load_sandbox_scenario(c, "scenario_b", "sb")
    res = run_agent_turn(c, "sb", "sandbox", "最近生意好像不太行，帮我看看")
    assert res["intent"] == "clarification_needed"
    assert res["tool_trace"] == []


def test_t2_insufficient_history_triggers_r008():
    c = get_connection(":memory:")
    init_db(c)
    load_sandbox_scenario(c, "scenario_b", "sb")
    res = run_agent_turn(c, "sb", "sandbox", "帮我看看刚上线1天的新品下滑原因", start_date="2026-11-29", end_date="2026-11-29", has_time_slot=True)
    assert any(h["rule_id"] == "R008" for h in res["rule_hits"])


def test_t3_tool_failure_degrades_honestly():
    c = get_connection(":memory:")
    init_db(c)
    load_sandbox_scenario(c, "scenario_b", "sb")
    res = run_agent_turn(c, "sb", "sandbox", "这周生意怎么跌了？", fault_tools={"get_channel_and_ops_breakdown"})
    assert res["diagnosis_status"] == "partial"
    assert "降级" in res["summary"]


def test_t4_compliance_and_proactive_bundles():
    c = get_connection(":memory:")
    init_db(c)
    load_sandbox_scenario(c, "scenario_a", "sb")
    r_comp = run_agent_turn(c, "sb", "sandbox", "我想给差评顾客发红包让顾客删差评")
    assert r_comp["decision"] == "blocked"
    assert r_comp["rule_hits"][0]["rule_id"] == "R009"

    # Proactive AI Bundle Advisor excludes unavailable C005 in scenario_a
    r_bun = run_agent_turn(c, "sb", "sandbox", "帮我组几个能提高外卖利润的套餐")
    assert len(r_bun["recommended_bundles"]) >= 1
    assert all(b["contribution_profit_yuan"] > 0 for b in r_bun["recommended_bundles"])


def test_t5_data_mutation_reverses_ads_decision():
    c = get_connection(":memory:")
    init_db(c)
    load_sandbox_scenario(c, "scenario_a", "sb")
    r_a = run_agent_turn(c, "sb", "sandbox", "这周花300元投巨量本地推值不值？")
    assert r_a["decision"] == "blocked"

    load_sandbox_scenario(c, "scenario_b", "sb")
    r_b = run_agent_turn(c, "sb", "sandbox", "这周花300元投巨量本地推需要多少单回本？")
    assert r_b["decision"] != "blocked"
    assert r_b["ads_card"]["breakeven_incremental_redemptions"] is not None
