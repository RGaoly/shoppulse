from contextlib import closing

from fastapi.testclient import TestClient

from backend.agent.planner import _retain_draft
from backend.agent.session import load_session
from backend.core.db import get_connection, get_store
from backend.core.model import Parameter
from backend.main import app


def test_owner_recovers_pending_entries_once(tmp_path, monkeypatch):
    path = str(tmp_path / "drafts.sqlite")
    monkeypatch.setenv("SHOPPULSE_DB_PATH", path)
    with TestClient(app) as owner, TestClient(app) as other:
        sid = owner.post("/api/merchant").json()["store_id"]
        url = f"/api/merchant/{sid}/model"
        trace = []
        with closing(get_connection(path)) as db:
            session = load_session(db, get_store(db, sid), sid, None)
            session.parameters.append(Parameter(key="profile.seats", value=16, source="user_stated", evidence="16座"))
            _retain_draft(db, session, trace)
        assert trace == [{"stage": "draft_saved", "count": 1}]
        assert owner.get(url).json()["parameters"] == []
        draft = owner.get(url + "/drafts").json()["drafts"][0]
        accept = url + "/drafts/" + draft["draft_id"] + "/accept"
        assert other.post(accept).status_code == 403
        assert owner.post(accept).json() == {"saved_pending": 1}
        assert owner.post(accept).status_code == 409
        assert owner.get(url).json()["parameters"][0]["confirmation"] == "pending"
