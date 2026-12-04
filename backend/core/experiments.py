import json
import uuid
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.core.db import now_iso
from backend.core.finance import round_half_up_int
from backend.core.model import Parameter, save_parameter


Nonnegative = Annotated[int, Field(ge=0, le=100_000_000)]
Window = Annotated[str, Field(pattern=r"^\d{2}:\d{2}-\d{2}:\d{2}$")]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Economics(Input):
    orders: Nonnegative
    net_revenue_fen: Annotated[int, Field(ge=-100_000_000, le=100_000_000)]
    variable_cost_fen: Nonnegative

    def contribution(self):
        return self.net_revenue_fen - self.variable_cost_fen


class Strategy(Input):
    title: str = Field(min_length=1, max_length=120)
    hypothesis: str = Field(min_length=1, max_length=240)
    conditions: str = Field(min_length=1, max_length=240)
    evidence_ids: list[str] = Field(min_length=1, max_length=12)
    baseline: Economics
    forecast: Economics
    budget_fen: Nonnegative
    baseline_sample_count: Annotated[int, Field(ge=1, le=366)] = 1


class Experiment(Input):
    start: str
    end: str
    comparable_window: Window
    stop_conditions: str = Field(min_length=1, max_length=240)
    target_incremental_profit_fen: Nonnegative

    @model_validator(mode="after")
    def validate_period(self):
        start, end = date.fromisoformat(self.start), date.fromisoformat(self.end)
        if self.start != start.isoformat() or self.end != end.isoformat() or not 0 <= (end - start).days <= 90:
            raise ValueError("INVALID_EXPERIMENT_PERIOD")
        windows = [h.split(":") for h in self.comparable_window.split("-")]
        if any(int(h) > 23 or int(m) > 59 for h, m in windows) or windows[0] >= windows[1]:
            raise ValueError("INVALID_COMPARISON_WINDOW")
        return self


class Actuals(Input):
    observed_windows: Annotated[int, Field(ge=1, le=91)] | None = None
    totals: Economics
    actual_spend_fen: Nonnegative
    feedback: str = Field(min_length=1, max_length=400)
    next_decision: Literal["iterate", "stop", "repeat", "insufficient_evidence"]


def forecast(strategy):
    incremental = strategy.forecast.contribution() - strategy.baseline.contribution() - strategy.budget_fen
    return {"baseline_contribution_fen": strategy.baseline.contribution(),
            "forecast_contribution_fen": strategy.forecast.contribution(),
            "predicted_incremental_profit_fen": incremental,
            "baseline_quality": "limited_sample" if strategy.baseline_sample_count == 1 else "owner_reported",
            "risk": "eligible_for_review" if incremental > 0 else "nonpositive_incremental_profit"}


def make_strategy(strategy):
    return {"strategy_id": uuid.uuid4().hex, **strategy.model_dump(), **forecast(strategy)}


def validate_evidence(conn, store, candidate):
    ids = candidate["evidence_ids"]
    placeholders = ",".join("?" for _ in ids)
    evidence = {r[0] for r in conn.execute(
        f"SELECT record_id FROM merchant_model_revisions WHERE store_id=? AND record_id IN ({placeholders})",
        (store["store_id"], *ids),
    )}
    if not set(candidate["evidence_ids"]) <= evidence:
        raise ValueError("UNKNOWN_MERCHANT_EVIDENCE")


def save_strategy(conn, store, candidate):
    validate_evidence(conn, store, candidate)
    conn.execute("INSERT INTO merchant_strategies VALUES (?, ?, ?, ?, ?)",
                 (candidate["strategy_id"], store["store_id"], store["snapshot_id"],
                  json.dumps(candidate, ensure_ascii=False), now_iso()))


def list_strategies(conn, store_id):
    rows = conn.execute(
        """SELECT s.payload, s.snapshot_id, e.experiment_id, e.status, e.payload AS experiment, e.actuals
           FROM merchant_strategies s LEFT JOIN merchant_experiments e USING(strategy_id)
           WHERE s.store_id=? ORDER BY s.recorded_at DESC""", (store_id,),
    )
    return [{**json.loads(r["payload"]), "snapshot_id": r["snapshot_id"],
             "experiment": ({**json.loads(r["experiment"]), "experiment_id": r["experiment_id"],
                             "status": r["status"], "evaluation": json.loads(r["actuals"]) if r["actuals"] else None}
                            if r["experiment_id"] else None)} for r in rows]


def confirm(conn, store, strategy_id, experiment):
    row = conn.execute("SELECT * FROM merchant_strategies WHERE strategy_id=? AND store_id=?",
                       (strategy_id, store["store_id"])).fetchone()
    if not row:
        raise ValueError("STRATEGY_NOT_FOUND")
    if row["snapshot_id"] != store["snapshot_id"]:
        raise ValueError("STRATEGY_REVISION_EXPIRED")
    strategy = json.loads(row["payload"])
    if strategy["predicted_incremental_profit_fen"] <= 0:
        raise ValueError("STRATEGY_NOT_ELIGIBLE")
    if conn.execute("SELECT 1 FROM merchant_experiments WHERE strategy_id=?", (strategy_id,)).fetchone():
        raise ValueError("EXPERIMENT_ALREADY_EXISTS")
    eid = uuid.uuid4().hex
    conn.execute("INSERT INTO merchant_experiments VALUES (?, ?, 'confirmed', ?, NULL, ?)",
                 (eid, strategy_id, experiment.model_dump_json(), now_iso()))
    return {"experiment_id": eid, "status": "confirmed"}


def _experiment(conn, store_id, eid):
    row = conn.execute(
        """SELECT e.*, s.payload AS strategy FROM merchant_experiments e
           JOIN merchant_strategies s USING(strategy_id) WHERE e.experiment_id=? AND s.store_id=?""",
        (eid, store_id),
    ).fetchone()
    if not row:
        raise ValueError("EXPERIMENT_NOT_FOUND")
    return row


def set_status(conn, store_id, eid, state):
    row = _experiment(conn, store_id, eid)
    if (row["status"], state) not in {("confirmed", "running"), ("confirmed", "stopped"),
                                      ("running", "stopped")}:
        raise ValueError("INVALID_EXPERIMENT_TRANSITION")
    conn.execute("UPDATE merchant_experiments SET status=? WHERE experiment_id=?", (state, eid))
    return {"experiment_id": eid, "status": state}


def record_actuals(conn, store, eid, actuals):
    row = _experiment(conn, store["store_id"], eid)
    if row["status"] not in ("running", "stopped") or row["actuals"] is not None:
        raise ValueError("EXPERIMENT_NOT_RUNNING")
    strategy = json.loads(row["strategy"])
    period = json.loads(row["payload"])
    days = (date.fromisoformat(period["end"]) - date.fromisoformat(period["start"])).days + 1
    windows = actuals.observed_windows if actuals.observed_windows is not None else (1 if days == 1 else None)
    if windows is None or windows > days:
        raise ValueError("OBSERVED_WINDOW_COUNT_REQUIRED")
    budget = windows * strategy["budget_fen"]
    actual = actuals.totals.contribution() - windows * strategy["baseline_contribution_fen"] - actuals.actual_spend_fen
    predicted = windows * strategy["predicted_incremental_profit_fen"]
    result = {**actuals.model_dump(), "observed_windows": windows, "actual_incremental_profit_fen": actual,
              "predicted_incremental_profit_fen": predicted, "prediction_error_fen": actual - predicted,
              "contribution_variance_fen": actuals.totals.contribution() - windows * strategy["forecast_contribution_fen"],
              "spend_variance_fen": actuals.actual_spend_fen - budget,
              "target_met": actual >= period["target_incremental_profit_fen"], "budget_exceeded": actuals.actual_spend_fen > budget}
    if actuals.totals.orders:
        calibration_id = save_parameter(conn, store, Parameter(
            key=f"activity.{eid}.contribution_per_order_fen",
            value=round_half_up_int(Decimal(actuals.totals.contribution()) / actuals.totals.orders),
            source="actual", confirmation="confirmed", valid_from=period["start"],
            valid_through=period["end"], evidence=f"experiment:{eid}",
        ))
        result["calibration_id"] = calibration_id
    status = "stopped" if row["status"] == "stopped" else "completed"
    conn.execute("UPDATE merchant_experiments SET status=?, actuals=? WHERE experiment_id=?",
                 (status, json.dumps(result, ensure_ascii=False), eid))
    return {"experiment_id": eid, "status": status, "evaluation": result}
