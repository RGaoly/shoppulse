from contextlib import closing

import pytest

from backend.agent.session import load_session
from backend.agent.tool_registry import CONTRACTS, dispatch
from backend.core.db import get_connection, get_store, init_db
from backend.core.importer import load_sandbox_scenario


@pytest.fixture
def sandbox():
    with closing(get_connection(":memory:")) as conn:
        init_db(conn)
        yield conn, load_sandbox_scenario(conn, "scenario_d")


def call(conn, store, name, **params):
    args = CONTRACTS[name][0].model_validate(params)
    return dispatch(conn, store, load_session(conn, store, "owner", None), name, args, "", None)


def test_profitable_bundle_cannot_promote_unavailable_sku(sandbox):
    conn, store = sandbox
    with conn:
        conn.execute("UPDATE sku_master SET availability_status='unavailable' WHERE store_id=?", (store["store_id"],))
    out = call(conn, store, "simulate_bundle", channel="offline", items=[{"sku": "sku_1"}],
               price_yuan=100.0, fulfillment_fee_yuan=0.0, order_packaging_yuan=0.0, platform_tech_fee_rate=0.0)
    assert out["data"]["contribution_profit_pre_ad_fen"] > 0
    assert out["guardrail"]["decision"] == "blocked"
    assert any(hit["rule_id"] == "R005" and hit["status"] == "BLOCK" for hit in out["guardrail"]["rule_hits"])


def test_merchant_ad_spend_requires_every_requested_channel_day(sandbox):
    conn, store = sandbox
    sid = store["store_id"]
    with conn:
        conn.execute("UPDATE stores SET data_mode='merchant' WHERE store_id=?", (sid,))
        conn.execute("DELETE FROM ops_and_traffic_daily WHERE store_id=? AND biz_date='2026-11-29' AND channel='offline'", (sid,))
    store = get_store(conn, sid)
    query = {"start_date": "2026-11-28", "end_date": "2026-11-29"}
    out = call(conn, store, "get_store_sales_overview", **query)
    assert out["data"]["completed_orders"] > 0
    assert out["data"]["total_ad_spend_fen"] is None
    assert out["data"]["daily_operating_profit_fen"] is None
    assert "ad_spend_coverage" in out["missing_fields"]
    with conn:
        conn.execute("INSERT INTO ops_and_traffic_daily (store_id,biz_date,channel,daily_ad_spend_fen) VALUES (?,'2026-11-29','offline',0)", (sid,))
    complete = call(conn, store, "get_store_sales_overview", **query)
    assert complete["data"]["daily_operating_profit_fen"] is not None


def test_ads_with_observed_negative_order_contribution_trigger_r001(sandbox):
    conn, store = sandbox
    with conn:
        conn.execute("UPDATE orders_fact SET platform_tech_fee_fen=100000 WHERE store_id=? AND channel='douyin'", (store["store_id"],))
    result = call(conn, store, "simulate_ads", start_date="2026-11-23", end_date="2026-11-29", budget_yuan=100.0)
    assert result["guardrail"]["decision"] == "blocked"
    assert any(hit["rule_id"] == "R001" and hit["actual"] < 0 for hit in result["guardrail"]["rule_hits"])


def test_one_day_sales_are_restricted_for_trend_analysis(sandbox):
    from backend.agent.planner import _trace_metadata
    from backend.agent.tool_registry import Finish

    conn, store = sandbox
    result = call(conn, store, "get_store_sales_overview", start_date="2026-11-29",
                  end_date="2026-11-29", channel="offline")
    assert result["data"]["completed_orders"] > 0
    args = Finish(intent="revenue_decline", status="completed", compliance="allowed", summary="核对样本。")
    status, decision, rules, _ = _trace_metadata([result], args)
    assert (status, decision) == ("partial", "restricted")
    assert any(hit["rule_id"] == "R008" for hit in rules)


def test_model_query_can_retrieve_old_dated_observations(sandbox):
    from backend.core.model import Parameter, save_parameter

    conn, store = sandbox
    with conn:
        conn.execute("UPDATE stores SET data_mode='merchant' WHERE store_id=?", (store["store_id"],))
        store = get_store(conn, store["store_id"])
        old = save_parameter(conn, store, Parameter(key="hourly.offline.1600.guests", value=6,
                             source="user_stated", valid_from="2026-11-01", valid_through="2026-11-01"))
        for day in range(41):
            save_parameter(conn, store, Parameter(key=f"cost.input_{day}", value=day, source="user_stated"))
    first = call(conn, store, "get_business_model")["data"]
    assert first["next_offset"] == 40
    second = call(conn, store, "get_business_model", offset=first["next_offset"])["data"]
    assert second["parameters"][-1]["record_id"] == old and second["next_offset"] is None
    filtered = call(conn, store, "get_business_model", key_prefix="hourly.", on_date="2026-11-01")["data"]
    assert [record["record_id"] for record in filtered["parameters"]] == [old]
    assert call(conn, store, "get_business_model", key_prefix="hourly.", on_date="2026-11-02")["data"]["parameters"] == []


def test_attention_comparison_preserves_windows_and_denominators():
    from backend.agent.tool_registry import compare_attention_rates
    a, b = "hourly.20261204_1516", "hourly.20261204_2021"
    rows = [{"key": f"{w}_{metric}", "value": v} for w, counts in [(a, (350, 30, 3)), (b, (2000, 600, 20))]
            for metric, v in zip(("footfall", "look_in", "dwell_gt3s"), counts)]
    result = compare_attention_rates(rows, b, a)
    assert result["first"]["attention_rate"] == .3 and result["higher_window"] == b
    assert "21.43 个百分点" in result["comparison"] and "8.57%" in result["comparison"]
    rows[0]["value"] = 0
    with pytest.raises(ValueError, match="INVALID_OBSERVATION_COUNTS"):
        compare_attention_rates(rows, a, b)
    with pytest.raises(ValueError, match="INCOMPLETE_OBSERVATION_WINDOW"):
        compare_attention_rates(rows[1:], a, b)
