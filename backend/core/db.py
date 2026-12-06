import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

ROOT_DIR = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT_DIR / "schemas" / "database.sql"
DEFAULT_DB_PATH = ROOT_DIR / "data" / "shoppulse.db"


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or os.environ.get("SHOPPULSE_DB_PATH", str(DEFAULT_DB_PATH))
    if path != ":memory:":
        Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(sql)
    conn.commit()
    migrate_db(conn)


MIGRATIONS = {3: "003_model", 4: "004_experiments", 5: "005_drafts", 6: "006_documents", 7: "007_goals"}


def migrate_db(conn: sqlite3.Connection, target: int | None = None) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    target = max(MIGRATIONS) if target is None else target
    for version in sorted(applied - {v for v in MIGRATIONS if v <= target}, reverse=True):
        _migration(conn, version, "down")
    for version in sorted(v for v in MIGRATIONS if v <= target and v not in applied):
        _migration(conn, version, "up")


def _migration(conn, version, direction):
    sql = (SCHEMA_PATH.parent / f"{MIGRATIONS[version]}.{direction}.sql").read_text(encoding="utf-8")
    marker = (f"INSERT INTO schema_migrations VALUES ({version});" if direction == "up"
              else f"DELETE FROM schema_migrations WHERE version={version};")
    try:
        conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\n{marker}\nCOMMIT;")
    except sqlite3.Error:
        conn.rollback()
        raise


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_snapshot_id() -> str:
    return f"snap_{uuid.uuid4().hex[:10]}"


def get_store(conn: sqlite3.Connection, store_id: str, data_mode: Optional[str] = None) -> Optional[dict]:
    if data_mode is not None:
        row = conn.execute(
            "SELECT * FROM stores WHERE store_id = ? AND data_mode = ?",
            (store_id, data_mode),
        ).fetchone()
    else:
        row = conn.execute("SELECT * FROM stores WHERE store_id = ?", (store_id,)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["active_channels"] = json.loads(d["active_channels_json"])
    return d


def bump_snapshot(conn: sqlite3.Connection, store_id: str, *, commit: bool = True) -> str:
    snap = new_snapshot_id()
    conn.execute(
        "UPDATE stores SET snapshot_id = ?, updated_at = ? WHERE store_id = ?",
        (snap, now_iso(), store_id),
    )
    if commit:
        conn.commit()
    return snap


def purge_store_data(conn: sqlite3.Connection, store_id: str) -> bool:
    cur = conn.execute("DELETE FROM stores WHERE store_id = ?", (store_id,))
    conn.commit()
    return cur.rowcount > 0
