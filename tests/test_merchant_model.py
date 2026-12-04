from contextlib import closing

from fastapi.testclient import TestClient

from backend.core.db import get_connection, init_db, migrate_db


def test_model_revision_and_owner_isolation(tmp_path, monkeypatch):
    from backend.main import app

    monkeypatch.setenv("SHOPPULSE_DB_PATH", str(tmp_path / "merchant.sqlite3"))
    with TestClient(app) as owner, TestClient(app) as stranger:
        store = owner.post("/api/merchant").json()["store_id"]
        path = f"/api/merchant/{store}/model"
        param = {"key": "hourly.offline.1600.guests", "value": 6, "source": "user_stated",
                 "valid_from": "2026-06-01", "valid_through": "2026-06-01", "evidence": "6 guests"}
        first = owner.post(path, json=param)
        assert first.status_code == 200
        second = owner.post(path, json={**param, "value": 7, "confirmation": "confirmed"})
        assert second.status_code == 200
        assert [p["value"] for p in owner.get(path).json()["parameters"]] == [7]
        assert [p["value"] for p in owner.get(path, params={"history": True}).json()["parameters"]] == [7, 6]
        assert stranger.get(path).status_code == 403


def test_model_migration_can_roll_back_on_an_empty_copy():
    with closing(get_connection(":memory:")) as conn:
        init_db(conn)
        assert 3 in {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        migrate_db(conn, target=0)
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='merchant_model_revisions'").fetchone() is None
        assert conn.execute("SELECT COUNT(*) FROM stores").fetchone()[0] == 0
        migrate_db(conn)
        assert conn.execute("SELECT COUNT(*) FROM merchant_model_revisions").fetchone()[0] == 0
