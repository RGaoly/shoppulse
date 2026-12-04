"""Real model acceptance using a fresh synthetic merchant for each wording."""
import os

import pytest
from fastapi.testclient import TestClient

from backend.main import app


@pytest.mark.skipif(not os.getenv("DEEPSEEK_API_KEY"), reason="Real DeepSeek key required")
@pytest.mark.parametrize("question", [
    "只做模拟：月固定成本28250元，每月营业30天，商品毛利率82%，额外变动费用占营业额5%，无其他支出。日保本营业额多少？",
    "假设卖出商品后毛利占销售额82%，还要另扣销售额的5%作为变动费用。一个月开30天、固定花费28250元，无其他费用。每天要卖多少钱才能打平？",
])
def test_daily_revenue(tmp_path, monkeypatch, question):
    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "synthetic.db"))
    with TestClient(app) as owner:
        store = owner.post("/api/merchant").json()["store_id"]
        response = owner.post("/api/chat", json={"message": question, "store_id": store, "data_mode": "merchant",
                              "llm_config": {"provider": "deepseek", "api_key": os.environ["DEEPSEEK_API_KEY"]}})
        response.raise_for_status()
        turn = response.json()
        assert turn["llm_meta"]["used"], turn.get("agent_trace")
        assert any(f["source"] == "simulate_store_break_even" and f["metric"] == "daily_break_even_revenue_fen"
                   and f["value"] == 122294 for f in turn["findings"])
        assert "1222.94" in turn["summary"]
        records = owner.get(f"/api/merchant/{store}/model").json()["parameters"]
        assert all(p["source"] != "actual" for p in records)
