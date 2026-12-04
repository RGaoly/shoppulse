from backend.core.guardrails import evaluate_guardrails


def test_r001_and_r002_exact_boundaries():
    # profit == 0 -> BLOCK (R001)
    r0 = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 0, "completed_orders": 10}, scope="historical")
    assert r0["final_status"] == "BLOCK"
    assert any(h["rule_id"] == "R001" for h in r0["rule_hits"])

    # profit == 399 -> WARN (R002)
    r399 = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 399, "completed_orders": 10}, scope="historical")
    assert r399["final_status"] == "WARN"
    assert any(h["rule_id"] == "R002" for h in r399["rule_hits"])

    # profit == 400 -> PASS
    r400 = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 400, "completed_orders": 10}, scope="historical")
    assert r400["final_status"] == "PASS"


def test_r003_and_r004_exact_boundaries_and_sample_thresholds():
    # prep == 6.0 -> PASS; prep == 6.1 (n=15) -> BLOCK; prep == 8.2 (n=9) -> UNKNOWN
    r_ok = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 25, "avg_prep_minutes": 6.0, "prep_sample_size": 25})
    assert r_ok["final_status"] == "PASS"

    r_blk = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 15, "avg_prep_minutes": 8.2, "prep_sample_size": 15, "stock_status": None})
    assert r_blk["final_status"] == "BLOCK"
    assert any(h["rule_id"] == "R003" for h in r_blk["rule_hits"])
    assert "stock_status" in r_blk["missing_fields"]

    r_unk = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 9, "avg_prep_minutes": 8.2, "prep_sample_size": 9})
    assert r_unk["final_status"] == "UNKNOWN"

    # on_time_rate == 0.98 -> PASS; 0.979 -> BLOCK
    r_ot_ok = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 30, "on_time_rate": 0.98, "on_time_sample_size": 30})
    assert r_ot_ok["final_status"] == "PASS"
    r_ot_blk = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 30, "on_time_rate": 0.979, "on_time_sample_size": 30})
    assert r_ot_blk["final_status"] == "BLOCK"


def test_simulation_zero_order_bundle_blocked():
    r = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": -50, "completed_orders": 0}, scope="simulation")
    assert r["final_status"] == "BLOCK"
    assert any(h["rule_id"] == "R001" for h in r["rule_hits"])


def test_stock_below_reorder_vs_out_of_stock():
    r_warn = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 10, "stock_status": "below_reorder"})
    assert r_warn["final_status"] == "WARN"
    assert any(h["rule_id"] == "R006" for h in r_warn["rule_hits"])

    r_blk = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 10, "stock_status": "out_of_stock"})
    assert r_blk["final_status"] == "BLOCK"
    assert any(h["rule_id"] == "R005" for h in r_blk["rule_hits"])


def test_compliance_r009_and_bad_review_r011():
    r_comp = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 10}, user_text="我想发红包让顾客删差评")
    assert r_comp["final_status"] == "BLOCK"
    assert r_comp["rule_hits"][0]["rule_id"] == "R009"

    # Bad review sample < 20 should not trigger R011
    r_small = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 10, "bad_review_rate": 0.10, "bad_review_sample_size": 10})
    assert not any(h["rule_id"] == "R011" for h in r_small["rule_hits"])

    r_big = evaluate_guardrails({"order_contribution_profit_pre_ad_fen": 900, "completed_orders": 30, "bad_review_rate": 0.10, "bad_review_sample_size": 30})
    assert any(h["rule_id"] == "R011" for h in r_big["rule_hits"])
