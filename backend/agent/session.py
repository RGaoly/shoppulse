import json
import sqlite3
import uuid
from dataclasses import dataclass, field

from backend.core.db import get_store, now_iso
from backend.core.experiments import save_strategy
from backend.core.goals import insert_goal
from backend.core.model import save_parameter


class SessionUnavailable(ValueError):
    pass


@dataclass
class AgentSession:
    owner_id: str
    store_id: str
    data_source: str
    snapshot_id: str
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    version: int = 0
    turns: list = field(default_factory=list)
    facts: dict = field(default_factory=dict)
    changes: dict = field(default_factory=dict)
    parameters: list = field(default_factory=list)
    strategies: list = field(default_factory=list)
    goals: list = field(default_factory=list)

    @property
    def scope(self):
        return self.owner_id, self.store_id, self.data_source

    def model(self):
        return [
            {"field": name, "basis": basis, "value": data["value"],
             "status": "prior_revision" if data["snapshot"] != self.snapshot_id else "current"}
            for (name, basis), data in sorted((self.facts | self.changes).items())
        ]

    def commit(self, conn, user_text, summary, evidence):
        turns = (self.turns + [{"role": "user", "content": user_text},
                               {"role": "assistant", "content": summary}])[-12:]
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            store = get_store(conn, self.store_id, self.data_source)
            if not store or store["snapshot_id"] != self.snapshot_id:
                raise SessionUnavailable("SNAPSHOT_EXPIRED")
            if self.version:
                updated = conn.execute(
                    """UPDATE agent_sessions SET snapshot_id=?, turns_json=?, version=version+1
                       WHERE session_id=? AND owner_id=? AND store_id=? AND data_source=? AND version=?""",
                    (self.snapshot_id, json.dumps(turns, ensure_ascii=False),
                     self.session_id, *self.scope, self.version),
                )
                if not updated.rowcount:
                    raise SessionUnavailable("SESSION_CHANGED")
            else:
                conn.execute(
                    """INSERT INTO agent_sessions
                       (session_id, owner_id, store_id, data_source, snapshot_id, turns_json)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (self.session_id, *self.scope, self.snapshot_id, json.dumps(turns, ensure_ascii=False)),
                )
            for (name, basis), data in self.changes.items() if self.data_source == "merchant" else ():
                conn.execute(
                    """INSERT INTO agent_business_facts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(owner_id, store_id, data_source, field, basis) DO UPDATE SET
                       value_json=excluded.value_json, source_session_id=excluded.source_session_id,
                       source_snapshot_id=excluded.source_snapshot_id, updated_at=excluded.updated_at""",
                    (*self.scope, name, json.dumps(data["value"]), basis, self.session_id,
                     self.snapshot_id, now_iso()),
                )
            if self.data_source != "merchant":
                conn.execute("UPDATE agent_sessions SET model_json=? WHERE session_id=?",
                             (json.dumps(self.model()), self.session_id))
            for parameter in self.parameters:
                save_parameter(conn, store, parameter, self.session_id)
            for strategy in self.strategies:
                save_strategy(conn, store, strategy)
            for goal in self.goals if self.data_source == "merchant" else ():
                insert_goal(conn, store, self.owner_id, self.session_id,
                            {key: value for key, value in goal.items() if key not in {"goal_id", "version", "status"}},
                            goal_id=goal["goal_id"], status="pending")
            conn.execute("INSERT INTO agent_turn_evidence VALUES (?, ?, ?, ?, ?)",
                         (uuid.uuid4().hex, self.session_id, self.snapshot_id,
                          json.dumps(evidence, ensure_ascii=False), now_iso()))


def load_session(conn: sqlite3.Connection, store: dict, owner_id: str, session_id: str | None):
    session = AgentSession(owner_id, store["store_id"], store["data_mode"], store["snapshot_id"])
    if session_id:
        existing = conn.execute(
            """SELECT session_id, snapshot_id, version, turns_json, model_json FROM agent_sessions
               WHERE session_id=? AND owner_id=? AND store_id=? AND data_source=?""",
            (session_id, *session.scope),
        ).fetchone()
        if not existing:
            raise SessionUnavailable("SESSION_NOT_AVAILABLE")
        session.session_id, session.version = existing["session_id"], existing["version"]
        if existing["snapshot_id"] == session.snapshot_id:
            session.turns = json.loads(existing["turns_json"])
            session.facts = {
                (item["field"], item["basis"]): {"value": item["value"], "snapshot": session.snapshot_id}
                for item in json.loads(existing["model_json"])
            }
    if session.data_source == "merchant":
        rows = conn.execute(
            """SELECT field, basis, value_json, source_snapshot_id FROM agent_business_facts
               WHERE owner_id=? AND store_id=? AND data_source=?""",
            session.scope,
        )
        session.facts = {(row["field"], row["basis"]):
                         {"value": json.loads(row["value_json"]), "snapshot": row["source_snapshot_id"]}
                         for row in rows}
    return session
