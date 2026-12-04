import json
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from backend.core.db import now_iso


Source = Literal["actual", "missing", "user_stated", "market_estimate", "simulation_assumption"]


class Parameter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^(profile|hours|sku|cost|channel|hourly|activity|hypothesis)\.[a-z0-9_.]{1,95}$")
    value: str | bool | FiniteFloat | None = None
    source: Source
    valid_from: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    valid_through: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    estimate_range: tuple[FiniteFloat, FiniteFloat] | None = None
    confirmation: Literal["pending", "confirmed"] = "pending"
    evidence: str | None = Field(default=None, max_length=240)

    @model_validator(mode="after")
    def check_consistency(self):
        for endpoint in (self.valid_from, self.valid_through):
            if endpoint:
                date.fromisoformat(endpoint)
        if self.valid_from and self.valid_through and self.valid_from > self.valid_through:
            raise ValueError("INVALID_PERIOD")
        if (self.value is None) != (self.source == "missing"):
            raise ValueError("INCONSISTENT_MISSING_VALUE")
        if isinstance(self.value, str) and not 1 <= len(self.value) <= 120:
            raise ValueError("INVALID_TEXT_VALUE")
        if self.estimate_range and (type(self.value) not in (int, float) or not
                                    self.estimate_range[0] <= self.value <= self.estimate_range[1]):
            raise ValueError("INVALID_ESTIMATE_RANGE")
        return self


def save_parameter(conn, store, param, session_id=None):
    record_id = uuid.uuid4().hex
    conn.execute(
        """INSERT INTO merchant_model_revisions
           (record_id, store_id, parameter_key, payload, session_id, snapshot_id, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (record_id, store["store_id"], param.key, param.model_dump_json(), session_id, store["snapshot_id"], now_iso()),
    )
    return record_id


def parameters(conn, store_id, history=False):
    rows = conn.execute(
        """SELECT record_id, payload, recorded_at, snapshot_id FROM merchant_model_revisions
           WHERE store_id=? ORDER BY revision DESC""", (store_id,),
    )
    seen = set()
    result = []
    for row in rows:
        record = json.loads(row["payload"])
        key = (record["key"], record["valid_from"], record["valid_through"])
        if not history and key in seen:
            continue
        seen.add(key)
        result.append({**record, "record_id": row["record_id"], "recorded_at": row["recorded_at"],
                       "snapshot_id": row["snapshot_id"]})
    return result
