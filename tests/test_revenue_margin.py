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


def test_break_even_accepts_labeled_assumptions_from_this_turn_only():
    from contextlib import closing
    from backend.agent.session import load_session
    from backend.agent.tool_registry import dispatch
    from backend.core.db import get_connection, get_store, init_db
    from backend.core.importer import upsert_store_from_csv

    wording = [
        "月固定成本28250元，每月营业30天，商品毛利率82%，额外变动费用占营业额5%，无其他支出。",
        "假设卖出商品后毛利占销售额82%，还要另扣销售额的5%作为变动费用。一个月开30天、固定花费28250元，无其他费用。",
    ]
    with closing(get_connection(":memory:")) as db:
        init_db(db)
        upsert_store_from_csv(db, "merchant", "merchant", "store_name,active_channels\n合成门店,offline\n")
        store = get_store(db, "merchant")
        for text in wording:
            session = load_session(db, store, "owner", None)
            result = dispatch(db, store, session, "simulate_store_break_even",
                              StoreBreakEven(monthly_fixed_cost_yuan=28250, operating_days_per_month=30,
                                             gross_margin_rate=.82, additional_variable_fee_rate=.05),
                              text, set())
            assert result["data"]["daily_break_even_revenue_fen"] == 122294
        session = load_session(db, store, "owner", None)
        session.turns = [{"role": "user", "content": "额外变动费用占营业额5%。"}]
        with pytest.raises(ValueError, match="UNSUPPORTED_SCENARIO_INPUT"):
            dispatch(db, store, session, "simulate_store_break_even",
                     StoreBreakEven(monthly_fixed_cost_yuan=28250, operating_days_per_month=30,
                                    gross_margin_rate=.82, additional_variable_fee_rate=.05),
                     "月固定成本28250元，每月营业30天，商品毛利率82%，额外费用率这轮先不说。", set())
        with pytest.raises(ValueError, match="UNSUPPORTED_SCENARIO_INPUT"):
            dispatch(db, store, session, "simulate_store_break_even",
                     StoreBreakEven(avg_contribution_profit_yuan=50, monthly_fixed_cost_yuan=300,
                                    operating_days_per_month=14),
                     "两周内工作日每天多赚50元，预算300元。", set())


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
