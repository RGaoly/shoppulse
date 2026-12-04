from types import SimpleNamespace
import pytest

from backend.agent.tool_registry import StoreBreakEven, _break_even


@pytest.mark.parametrize(("rates", "expected", "warning", "missing"), [
    ({"gross_margin_rate": .82, "additional_variable_fee_rate": .05}, 122294, None, None),
    ({"contribution_margin_rate": .77}, 122294, None, None),
    ({"contribution_margin_rate": 0}, None, "NONPOSITIVE_CONTRIBUTION_MARGIN", None),
    ({"gross_margin_rate": .2, "additional_variable_fee_rate": .3}, None, "NONPOSITIVE_CONTRIBUTION_MARGIN", None),
    ({"gross_margin_rate": .82}, None, None, "additional_variable_fee_rate"),
])
def test_margin_inputs(rates, expected, warning, missing):
    store = {"monthly_fixed_cost_fen": None, "planned_daily_ad_spend_fen": 0, "operating_days_per_month": 30}
    session = SimpleNamespace(model=lambda: [])
    args = StoreBreakEven(monthly_fixed_cost_yuan=28250, **rates)
    result = _break_even(store, session, args)
    assert result["data"]["daily_break_even_revenue_fen"] == expected
    if warning:
        assert warning in result["warnings"]
    if missing:
        assert missing in result["missing_fields"]


def test_unstated_scenario_rate_cannot_become_financial_evidence():
    from contextlib import closing
    from backend.agent.session import load_session
    from backend.agent.tool_registry import dispatch
    from backend.core.db import get_connection, get_store, init_db
    from backend.core.importer import upsert_store_from_csv

    with closing(get_connection(":memory:")) as db:
        init_db(db)
        upsert_store_from_csv(db, "merchant", "merchant", "store_name,active_channels\n合成门店,offline\n")
        store = get_store(db, "merchant")
        session = load_session(db, store, "owner", None)
        args = StoreBreakEven(monthly_fixed_cost_yuan=28250, operating_days_per_month=30,
                              gross_margin_rate=.82, additional_variable_fee_rate=.05)
        with pytest.raises(ValueError, match="UNSUPPORTED_SCENARIO_INPUT"):
            dispatch(db, store, session, "simulate_store_break_even", args,
                     "月固定成本28250元，营业30天，毛利率82%，额外变动费用未知。", set())
