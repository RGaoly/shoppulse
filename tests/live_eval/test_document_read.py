import os
import pytest
from fastapi.testclient import TestClient
from backend.main import app
from test_model_reliability import ask


@pytest.mark.skipif(not os.getenv("DEEPSEEK_API_KEY"), reason="Real DeepSeek key required")
def test_read_authorized_background_in_new_session(tmp_path,monkeypatch):
    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path/"doc.sqlite"))
    with TestClient(app) as owner:
        store=owner.post("/api/merchant").json()["store_id"]
        path=f"/api/merchant/{store}/documents"
        preview=owner.post(path+"/preview",files={"file":("手册.txt","青柚气泡饮的菜单标价为37元，销量暂无记录。".encode())})
        owner.post(path,json={"title":"试验手册","text":preview.json()["text"],"allow_model_access":True}).raise_for_status()
        turn=ask(owner,store,"请查上传的试验手册，青柚气泡饮标价多少，有销量吗？给出出处。")
        assert any(t["tool"]=="search_store_documents" and t["status"]=="ok" for t in turn["tool_trace"])
        assert "37" in turn["summary"] and "试验手册" in turn["summary"]
        assert any(word in turn["summary"] for word in ("暂无","没有","未","无","缺"))
