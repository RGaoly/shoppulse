"""Scripted transport tests cover the protocol, not real model behavior."""
import json
from contextlib import closing

import pytest

from backend.agent import llm_client
from backend.agent.orchestrator import run_agent_turn
from backend.core.db import get_connection, init_db
from backend.core.importer import load_sandbox_scenario, upsert_store_from_csv


def tool_call(name, **args):
    return {"tool_calls": [{"id": "call_scripted", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}]}


def finish(summary, **overrides):
    return tool_call("finish_turn", **{"intent": "business_advice", "status": "completed",
                                      "compliance": "allowed", "summary": summary, **overrides})


class ScriptedProtocolTransport:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.calls = []

    def __call__(self, cfg, messages, **kwargs):
        self.calls.append((list(messages), kwargs["tools"]))
        response = next(self.replies)
        return response(messages) if callable(response) else response


@pytest.fixture
def sandbox_db():
    with closing(get_connection(":memory:")) as conn:
        init_db(conn)
        load_sandbox_scenario(conn, "scenario_d")
        yield conn


@pytest.fixture
def configure(monkeypatch):
    def install(transport):
        monkeypatch.setattr(llm_client, "_post_chat_completions", transport)
        return {"provider": "deepseek", "api_key": "protocol-only"}
    return install


def test_owner_plan_numbers_are_citeable_and_repeated_finish_is_rejected(sandbox_db, configure):
    from backend.agent.planner import owner_statement_fields, suggested_refs, unsourced_spans

    text = "两周内工作日15:00–17:00每天多赚50元，预算300元，不影响18:00换菜单。"
    fields = owner_statement_fields(text)
    assert fields["clock_0"] == "15:00" and "17:00" in fields.values() and "18:00" in fields.values()
    assert "50元" in fields.values() and "300元" in fields.values()
    assert "2026" not in "".join(fields.values())
    template = "核心判断：15:00–17:00每天多赚50元，另写32元。"
    spans = unsourced_spans(template)
    fragments = [template[start:end] for start, end in spans]
    assert "15:00–17:00" in fragments
    assert unsourced_spans("1、先看判断。\n2.再看缺口。（3）最后确认。") == []
    assert any(fragment.startswith("50") for fragment in fragments)
    refs = {f"e0.{key}": {"value": value, "evidence_type": "owner_stated_plan"} for key, value in fields.items()}
    assert any(key.startswith("e0.clock_") for key in suggested_refs("15:00–17:00", refs))
    assert suggested_refs("32", refs) == []

    def reply(messages):
        errors = [json.loads(item["content"]) for item in messages if item["role"] == "tool"]
        if not errors:
            return finish("每天多赚50元，预算300元。")
        if errors[-1]["error_code"] == "UNSOURCED_NUMBER":
            assert errors[-1]["owner_statement_refs"]
            assert any(item["suggested_refs"] for item in errors[-1]["locations"])
            return finish("每天多赚50元，预算300元。")
        assert errors[-1]["error_code"] == "REPEATED_INVALID_CALL"
        return finish("每天多赚 [[e0.amount_0]]，预算 [[e0.amount_1]]，时段 [[e0.clock_0]]。")

    transport = ScriptedProtocolTransport(reply, reply, reply, tool_call("review_answer", verdict="allowed"))
    result = run_agent_turn(sandbox_db, "sandbox_store", "sandbox", text, llm_config=configure(transport))
    assert result["llm_meta"]["used"]
    assert "50元" in result["summary"] and "32" not in result["summary"]
    assert any(item["evidence_type"] == "owner_stated_plan" and item["value"] == "50元" for item in result["findings"])
    assert all(item["source"] != "owner_statement" or item["evidence_type"] == "owner_stated_plan" for item in result["findings"])
    outbound = json.dumps(transport.calls[0][0], ensure_ascii=False)
    assert "owner_statement_refs" in outbound and "50元" in outbound


def test_native_tool_observations_date_validation_and_grounding(sandbox_db, configure):
    def choose_valid_range(messages):
        tool = messages[-1]
        assert tool["role"] == "tool" and tool["tool_call_id"] == "call_scripted"
        assert json.loads(tool["content"])["error_code"] == "INVALID_TOOL_ARGUMENTS"
        return tool_call("get_store_sales_overview", start_date="2026-11-29", end_date="2026-11-29", channel="offline")

    def make_grounded_reply(messages):
        prior = [json.loads(msg["content"]) for msg in messages if msg["role"] == "tool"]
        assert prior[-1]["error_code"] == "UNSOURCED_NUMBER"
        assert prior[-2]["args"]["channel"] == "offline"
        assert prior[-2]["number_refs"]["e1.completed_orders"] > 0
        return finish("堂食有效订单：[[e1.completed_orders]] 单。")

    transport = ScriptedProtocolTransport(
        tool_call("get_store_sales_overview", start_date="2026-11-29", end_date="2026-11-29", store_id="untrusted"),
        choose_valid_range,
        finish("堂食有123456单。"),
        make_grounded_reply,
        tool_call("review_answer", verdict="allowed"),
    )
    result = run_agent_turn(sandbox_db, "sandbox_store", "sandbox", "今天线下来几单？",
                            llm_config=configure(transport), owner_id="owner")
    assert result["llm_meta"]["mode"] == "agent"
    trace = result["tool_trace"][0]
    assert trace["args"]["start_date"] == trace["args"]["end_date"] == "2026-11-29"
    assert result["findings"][0]["value"] == trace["result_preview"]["completed_orders"]
    assert "123456" not in result["summary"]
    inventory = transport.calls[0][1]
    assert all("store_id" not in item["function"]["parameters"]["properties"] for item in inventory)
    outbound = json.dumps(transport.calls[0][0], ensure_ascii=False)
    assert "2026-11-29" in outbound and "sandbox_store" not in outbound


def test_semantic_compliance_and_store_scoped_incremental_facts(sandbox_db, configure):
    upsert_store_from_csv(sandbox_db, "merchant_a", "merchant", "store_name,active_channels\n店名不外传,offline\n")
    upsert_store_from_csv(sandbox_db, "merchant_b", "merchant", "store_name,active_channels\n另一店,offline\n")
    allowed = tool_call("review_answer", verdict="allowed")
    transport = ScriptedProtocolTransport(
        tool_call("remember_business_fact", field="rent_monthly_yuan", value=8600, basis="merchant_stated", source_quote="房租每月8600元"),
        finish("已记录房租 [[e1.value]] 元。"), allowed,
        tool_call("remember_business_fact", field="rent_monthly_yuan", value=6800, basis="merchant_stated", source_quote="是6800元"),
        finish("已修正为 [[e1.value]] 元。"), allowed,
        tool_call("get_business_model"),
        finish("目前房租 [[e1.facts.0.value]] 元；可通过合规服务改善复购。"), allowed,
    )
    cfg = configure(transport)
    first = run_agent_turn(sandbox_db, "merchant_a", "merchant", "房租每月8600元。", owner_id="owner", llm_config=cfg)
    sid = first["session_id"]
    second = run_agent_turn(sandbox_db, "merchant_a", "merchant", "刚才录错，是6800元。",
                            owner_id="owner", llm_config=cfg, session_id=sid)
    assert second["session_id"] == sid
    assert "房租每月8600元" in json.dumps(transport.calls[3][0], ensure_ascii=False)
    assert "店名不外传" not in str(transport.calls)
    for store, mode, owner in [("merchant_b", "merchant", "owner"), ("merchant_a", "merchant", "other"),
                               ("sandbox_store", "sandbox", "owner")]:
        with pytest.raises(ValueError, match="SESSION_NOT_AVAILABLE"):
            run_agent_turn(sandbox_db, store, mode, "继续", owner_id=owner, llm_config=cfg, session_id=sid)
    again = run_agent_turn(sandbox_db, "merchant_a", "merchant", "不想刷单，合规怎么留客？房租现在是多少？",
                           owner_id="owner", llm_config=cfg)
    assert again["session_id"] != sid
    assert again["decision"] == "approved"
    assert again["findings"][0]["value"] == 6800
    assert sandbox_db.execute("SELECT COUNT(*) FROM agent_business_facts").fetchone()[0] == 1


def test_review_rejection_prevents_advice_and_timeouts_do_not_invent_output(sandbox_db, configure):
    transport = ScriptedProtocolTransport(
        finish("可以直接投放广告和上线套餐。"),
        tool_call("review_answer", verdict="revise"),
        finish("可先检查成本与履约情况。"),
        tool_call("review_answer", verdict="allowed"),
    )
    result = run_agent_turn(sandbox_db, "sandbox_store", "sandbox", "接下来要怎么经营？",
                            llm_config=configure(transport))
    assert "上线" not in result["summary"]
    assert result["llm_meta"]["used"]

    def timeout(_):
        raise llm_client.LLMCallError("timeout", error_source="proxy_or_network",
                                     request_url="https://api.deepseek.com/chat/completions")

    result = run_agent_turn(sandbox_db, "sandbox_store", "sandbox", "接下来要怎么经营？",
                            llm_config=configure(ScriptedProtocolTransport(timeout)))
    assert result["llm_meta"] == {"used": False, "mode": "degraded", "fallback_reason": "proxy_or_network"}
    assert not result["actions"]


def test_ssl_eof_is_reported_as_model_connection_failure(sandbox_db, configure, monkeypatch):
    import ssl

    class LostOpener:
        def open(self, request, timeout):
            raise ssl.SSLEOFError("EOF occurred in violation of protocol")

    monkeypatch.setattr(llm_client.urllib.request, "build_opener", lambda *args: LostOpener())
    with pytest.raises(llm_client.LLMCallError) as caught:
        llm_client._post_chat_completions(
            {"provider": "deepseek", "api_key": "protocol-only",
             "base_url": "https://api.deepseek.com", "model": "deepseek-flash"},
            [{"role": "user", "content": "介绍一下我这家店"}],
        )
    assert caught.value.error_source == "upstream_connection"

    def disconnected(_):
        raise caught.value

    result = run_agent_turn(sandbox_db, "sandbox_store", "sandbox", "介绍一下我这家店",
                            llm_config=configure(ScriptedProtocolTransport(disconnected, disconnected)))
    assert result["llm_meta"]["fallback_reason"] == "upstream_connection"
    assert result["summary"] == "现在连不上模型服务，请检查网络连接后重试。已保存的资料还在，没有改价、发券或投放。"
    assert "这轮没能核对完" not in result["summary"]
    assert not result["actions"]


def test_server_credentials_are_bound_to_configured_provider(monkeypatch):
    monkeypatch.setenv("SHOPPULSE_LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("SHOPPULSE_LLM_API_KEY", "local-test-placeholder")
    monkeypatch.setenv("SHOPPULSE_LLM_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("SHOPPULSE_LLM_MODEL", "configured-model")
    requested = {"provider": "custom", "model": "browser-model", "base_url": "https://example.invalid"}
    cfg = llm_client.resolve_llm_config(requested)
    assert (cfg["provider"], cfg["base_url"], cfg["model"]) == ("deepseek", "https://api.deepseek.com/v1", "configured-model")
    assert llm_client.resolve_llm_config({**requested, "api_key": "user-test-placeholder"}) is None


def test_saved_contacts_stay_local_in_context_and_tool_results(sandbox_db, configure):
    from backend.core.db import get_store
    from backend.core.model import Parameter, save_parameter

    upsert_store_from_csv(sandbox_db, "contact_store", "merchant", "store_name,active_channels\nCafe,offline\n")
    store = get_store(sandbox_db, "contact_store")
    with sandbox_db:
        for key, value in [("profile.notes", "someone@example.invalid"), ("profile.phone", 13812345678),
                           ("hours.note", "Open afternoons")]:
            save_parameter(sandbox_db, store, Parameter(key=key, value=value, source="user_stated"))
    transport = ScriptedProtocolTransport(tool_call("get_business_model"), finish("下午营业。"),
                                          tool_call("review_answer", verdict="allowed"))
    result = run_agent_turn(sandbox_db, store["store_id"], "merchant", "目前有哪些营业信息？",
                            llm_config=configure(transport))
    assert result["llm_meta"]["used"]
    for messages, _ in transport.calls[:2]:
        outbound = json.dumps(messages, ensure_ascii=False)
        assert "someone@example.invalid" not in outbound and "13812345678" not in outbound
        assert "Open afternoons" in outbound


def test_goal_prompt_asks_the_owner_to_speak_missing_sales():
    from backend.agent.planner import GOAL_PLAN_PROMPT
    assert "不要要求导出" in GOAL_PLAN_PROMPT
    assert "每天大约几单" in GOAL_PLAN_PROMPT
    assert "不能当成该时段" in GOAL_PLAN_PROMPT


def test_unfinished_model_still_hands_the_owner_checked_numbers(sandbox_db, configure):
    text = "两周每天多赚50元，预算300元。先给方案，先别执行。"
    unfinished = finish("每天多赚50元，另写123456单。")
    transport = ScriptedProtocolTransport(
        tool_call("get_store_sales_overview", start_date="2026-11-29", end_date="2026-11-29", channel="offline"),
        *[unfinished] * 7,
    )
    result = run_agent_turn(sandbox_db, "sandbox_store", "sandbox", text, llm_config=configure(transport))
    assert result["llm_meta"]["mode"] == "partial_evidence"
    assert result["llm_meta"]["used"] is True
    assert result["actions"] == []
    assert "50元" in result["summary"] and "300元" in result["summary"]
    assert "123456" not in result["summary"]
    assert "没有改价、发券或投放" in result["summary"]
    assert any(item["metric"] == "completed_orders" and item["evidence_type"] == "calculated" for item in result["findings"])
    assert any(item["value"] == "50元" and item["evidence_type"] == "owner_stated_plan" for item in result["findings"])
