"""Two paraphrases per read task, using only synthetic local records."""
import os
import re

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from test_model_reliability import ask

pytestmark = pytest.mark.skipif(not os.getenv("DEEPSEEK_API_KEY"), reason="Real DeepSeek key required")


@pytest.fixture
def shop(tmp_path, monkeypatch):
    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "read.sqlite"))
    with TestClient(app) as client:
        store = client.post("/api/merchant").json()["store_id"]
        values = {"profile.seats_bar": 5, "profile.seats_table": 14,
                  "hours.open_time": "11:00", "hours.close_time": "03:00"}
        for window, counts in [("1516", (250, 50, 7)), ("2021", (800, 280, 13))]:
            for metric, count in zip(("footfall", "look_in", "dwell_gt3s"), counts):
                values[f"hourly.20261204_{window}_{metric}"] = count
        for key, value in values.items():
            response = client.post(f"/api/merchant/{store}/model", json={
                "key": key, "value": value, "source": "user_stated", "confirmation": "confirmed"})
            response.raise_for_status()
        yield client, store


@pytest.mark.parametrize("question", [
    "吧台和桌位分别几座？凌晨一点还营业吗？说明所据记录和确认状态。",
    "请核对桌席与吧台分别能坐几人，过了午夜一小时是否还在登记营业时间内？请列明依据是否确认。",
])
def test_seats_and_hours(shop, question):
    turn = ask(*shop, question)
    answer = turn["summary"]
    cited = {f.get("record_key") for f in turn["findings"] if f.get("confirmation") == "confirmed"}
    assert {"profile.seats_bar", "profile.seats_table", "hours.open_time", "hours.close_time"} <= cited
    assert all(token in answer for token in ("吧台", "桌", "5", "14", "03:00", "11:00", "已确认")), answer
    assert re.search(r"(仍|还|属于|处于|在营业|营业中|覆盖|包含|范围内|时段内|营业时间内)", answer), answer


@pytest.mark.parametrize("question", [
    "下午与晚上哪个时段路人看向店内的比例更高？列出两段关注率和百分点差，能判断驻足者购买概率吗？",
    "请比较两次观察的关注人次占路过人次比例，分别是多少、相差多少个百分点？可以推算停下来后购买的概率吗？",
])
def test_window_rates(shop, question):
    turn = ask(*shop, question)
    assert any(t["tool"] == "compare_attention_rates" and t["status"] == "ok" for t in turn["tool_trace"])
    answer = turn["summary"]
    assert all(re.search(pattern, answer) for pattern in (
        r"20(?:\.0+)?[%％]", r"35(?:\.0+)?[%％]", r"15(?:\.0+)?\s*个?百分点", r"无法|不能|不足|不可")), answer
