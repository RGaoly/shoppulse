from contextlib import closing

import pytest

from backend.agent.session import load_session
from backend.agent.tool_registry import CONTRACTS, dispatch
from backend.core.db import get_connection, init_db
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
