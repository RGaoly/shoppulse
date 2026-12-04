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
