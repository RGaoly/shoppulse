"""Opt-in merchant-style evaluation against the real DeepSeek service (no transport substitute)."""
import os
from contextlib import closing

import pytest

from backend.agent.orchestrator import run_agent_turn
from backend.core.db import get_connection, init_db
from backend.core.importer import load_sandbox_scenario
from backend.core.tools import tool_get_store_sales_overview


pytestmark = pytest.mark.skipif(not os.environ.get("DEEPSEEK_API_KEY", "").strip(),
                                reason="DEEPSEEK_API_KEY is not configured; no live LLM evaluation")


@pytest.mark.parametrize("scenario,question", [
    ("scenario_a", "我想弄明白线下生意最近怎么样。近七天堂食做了多少有效订单，单均留了多少钱？给我一个明天能优先核对的方向。"),
    ("scenario_b", "这阵子客流起伏怪大。先聊线下：截至今天的过去七天，卖了几单，平均单子贡献多少？不要把流水当利润。"),
    ("scenario_c", "最近总下雨，我担心凭感觉判断错了。先查近七天堂食实际成交量、单均贡献，再讲还缺什么证据。"),
    ("scenario_d", "听员工说单多了但没多赚。先核对近七天的到店有效单量和每单贡献，解释怎样比只看收银靠谱。"),
])
def test_open_merchant_followup_uses_live_tools(scenario, question):
    cfg = {"provider": "deepseek", "api_key": os.environ["DEEPSEEK_API_KEY"]}
    with closing(get_connection(":memory:")) as conn:
        init_db(conn)
        store = load_sandbox_scenario(conn, scenario)
        first = run_agent_turn(conn, "sandbox_store", "sandbox", question, llm_config=cfg, owner_id="live-eval")
        _assert_sales_evidence(conn, store, first, "2026-11-23", "2026-11-29")
        followup = run_agent_turn(
            conn, "sandbox_store", "sandbox", "换个时间口径：只算今天，同一个渠道。单量、每单贡献分别怎么样？",
            llm_config=cfg, owner_id="live-eval", session_id=first["session_id"],
        )
        assert followup.get("session_id") == first["session_id"]
        _assert_sales_evidence(conn, store, followup, "2026-11-29", "2026-11-29")


def _assert_sales_evidence(conn, store, result, start, end):
    assert result["llm_meta"]["used"], result["llm_meta"].get("fallback_reason")
    expected = tool_get_store_sales_overview(conn, "sandbox_store", store["snapshot_id"], "sandbox",
                                             start, end, channel="offline")["data"]
    sales = [event for event in result["tool_trace"] if event["tool"] == "get_store_sales_overview"
             and (event["args"]["start_date"], event["args"]["end_date"], event["args"]["channel"])
             == (start, end, "offline")]
    assert sales, result["tool_trace"]
    for metric in ("completed_orders", "avg_contribution_profit_fen"):
        assert expected[metric] is not None
        assert any(finding["evidence_id"] == f"{event['evidence_id']}.{metric}"
                   and finding["value"] == expected[metric]
                   for finding in result["findings"] for event in sales)
