"""Pending merchant goals, calendar checks, and plan state.

Chat can only create a pending goal. Confirmation, correction and revocation
are separate owner actions and never launch a promotion.
"""
import json
import re
import uuid
from datetime import date, timedelta

from backend.core.db import now_iso


STATUSES = {"pending", "confirmed", "revoked"}
PLAN_STEPS = (
    "baseline", "data_quality", "break_even_gap", "candidates",
    "simulation", "risk_review", "owner_confirm",
)
_WEEKDAY = "一二三四五六日"
_CONFLICTS = (
    ("seats_bar", ("吧台",), re.compile(r"(?<!\d)(\d+)(?!\d)\s*座")),
    ("seats", ("座位",), re.compile(r"(?<!\d)(\d+)(?!\d)\s*[座个]")),
    ("area_sqm", ("面积",), re.compile(r"(?<!\d)(\d+(?:\.\d+)?)(?!\d)\s*平方米")),
    ("staff_count", ("经营人员", "店员"), re.compile(r"(\d+)\s*名")),
)


def _minutes(value):
    hour, minute = (int(part) for part in value.split(":"))
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("INVALID_CLOCK")
    return hour * 60 + minute


def window_inside(open_time, close_time, start, end):
    """Whether a service window sits inside open hours, including overnight trade."""
    opening, closing = _minutes(open_time), _minutes(close_time)
    begin, finish = _minutes(start), _minutes(end)
    if closing <= opening:
        closing += 24 * 60

    def place(moment):
        return moment + 24 * 60 if moment < opening else moment

    begin, finish = place(begin), place(finish)
    if finish <= begin:
        finish += 24 * 60
    return opening <= begin and finish <= closing


def menu_relation(start, end, switch):
    begin, finish, point = _minutes(start), _minutes(end), _minutes(switch)
    if finish <= begin:
        finish += 24 * 60
        if point < begin:
            point += 24 * 60
    if finish <= point:
        return "before_switch"
    if begin >= point:
        return "after_switch"
    return "overlaps_switch"


def assess_timing(today, hours, window, *, weekdays_only=False):
    """Calendar facts for one store day. `hours` maps open_time, close_time, menu_switch."""
    if not isinstance(today, date):
        today = date.fromisoformat(today)
    weekend = today.weekday() >= 5
    result = {
        "local_date": today.isoformat(),
        "weekday_label": "周" + _WEEKDAY[today.weekday()],
        "is_weekend": weekend,
        "goal_day_status": "not_today" if weekdays_only and weekend else "applies",
        "crosses_midnight": False,
        "window_inside_hours": None,
        "menu_relation": "unknown",
    }
    if weekdays_only and weekend:
        cursor = today
        while cursor.weekday() >= 5:
            cursor += timedelta(days=1)
        result["next_applicable_date"] = cursor.isoformat()
    opening, closing = hours.get("open_time"), hours.get("close_time")
    if opening and closing:
        result["open_time"] = opening
        result["close_time"] = closing
        result["crosses_midnight"] = _minutes(closing) <= _minutes(opening)
        if window and window.get("start") and window.get("end"):
            result["window_inside_hours"] = window_inside(opening, closing, window["start"], window["end"])
    switch = hours.get("menu_switch")
    if switch:
        result["menu_switch"] = switch
        if window and window.get("start") and window.get("end"):
            result["menu_relation"] = menu_relation(window["start"], window["end"], switch)
    if window and window.get("start"):
        result["window_start"] = window["start"]
        result["window_end"] = window["end"]
    return result


def observation_dates(records):
    found = []
    for row in records:
        match = re.match(r"hourly\.(\d{4})(\d{2})(\d{2})_", row.get("key", ""))
        if match:
            found.append("-".join(match.groups()))
    return sorted(set(found))


def find_conflicts(parameters, passages):
    conflicts = []
    confirmed = [row for row in parameters if row.get("confirmation") == "confirmed"
                 and type(row.get("value")) in (int, float)]
    for row in confirmed:
        suffix = row["key"].split(".")[-1]
        for key, labels, pattern in _CONFLICTS:
            if suffix != key:
                continue
            for passage in passages:
                content = passage.get("content", "")
                for label in labels:
                    index = content.find(label)
                    if index < 0:
                        continue
                    match = pattern.search(content[index:index + 24])
                    if not match:
                        continue
                    raw = match.group(1)
                    found = float(raw) if "." in raw else int(raw)
                    if found != row["value"]:
                        conflicts.append({
                            "parameter_key": row["key"],
                            "confirmed_value": row["value"],
                            "document_value": found,
                            "document_title": passage.get("title"),
                            "document_position": passage.get("position"),
                        })
    return conflicts


def derive_plan(trace, evaluation, goal_status):
    status_of = {}
    for item in trace:
        status_of[item["tool"]] = item["status"]

    def saw(*names):
        return any(name in status_of and status_of[name] != "error" for name in names)

    missing = list((evaluation or {}).get("missing_fields") or [])
    blocked = set((evaluation or {}).get("conclusions_blocked") or [])
    steps = []

    def add(step, status, **extra):
        steps.append({"step": step, "status": status, **extra})

    if any(status_of.get(name) == "error" for name in (
            "get_business_model", "search_store_documents", "list_catalog", "get_store_sales_overview")):
        baseline = "failed"
    elif saw("get_business_model", "search_store_documents", "list_catalog", "get_store_sales_overview",
             "compare_attention_rates"):
        baseline = "done"
    else:
        baseline = "pending"
    add("baseline", baseline)
    if evaluation:
        add("data_quality", "blocked" if missing else "done", missing=missing)
    else:
        add("data_quality", "pending", missing=[])
    if saw("evaluate_owner_goal", "simulate_store_break_even"):
        gap = "done"
    elif status_of.get("evaluate_owner_goal") == "error" or status_of.get("simulate_store_break_even") == "error":
        gap = "failed"
    else:
        gap = "pending"
    add("break_even_gap", gap)
    if saw("simulate_strategy", "simulate_bundle"):
        add("candidates", "done")
    elif "order_gap" in blocked or "orders_from_profit" in blocked:
        add("candidates", "skipped", reason="missing_baseline")
    else:
        add("candidates", "pending")
    if status_of.get("simulate_strategy") == "error":
        add("simulation", "failed")
    elif saw("simulate_strategy"):
        add("simulation", "done")
    elif blocked:
        add("simulation", "skipped", reason="missing_inputs")
    else:
        add("simulation", "pending")
    add("risk_review", "done" if evaluation or saw("review_experiments", "simulate_strategy") else "pending")
    add("owner_confirm", "done" if goal_status == "confirmed" else "pending")
    return steps


def _rows(conn, store_id):
    return conn.execute(
        """SELECT version_id, goal_id, version, status, payload, recorded_at, snapshot_id, session_id, owner_id
           FROM merchant_goals WHERE store_id=? ORDER BY version""",
        (store_id,),
    ).fetchall()


def current_goals(conn, store_id, *, include_revoked=False):
    latest = {}
    for row in _rows(conn, store_id):
        latest[row["goal_id"]] = row
    goals = []
    for row in latest.values():
        if row["status"] == "revoked" and not include_revoked:
            continue
        goals.append({**json.loads(row["payload"]), "goal_id": row["goal_id"], "version": row["version"],
                      "status": row["status"], "recorded_at": row["recorded_at"],
                      "snapshot_id": row["snapshot_id"], "session_id": row["session_id"]})
    return goals


def goal_history(conn, store_id, goal_id):
    return [{**json.loads(row["payload"]), "goal_id": row["goal_id"], "version": row["version"],
             "status": row["status"], "recorded_at": row["recorded_at"]}
            for row in _rows(conn, store_id) if row["goal_id"] == goal_id]


def insert_goal(conn, store, owner_id, session_id, payload, *, goal_id=None, status="pending"):
    if status not in STATUSES:
        raise ValueError("INVALID_GOAL_STATUS")
    goal_id = goal_id or uuid.uuid4().hex
    version = 1 + max((row["version"] for row in _rows(conn, store["store_id"]) if row["goal_id"] == goal_id), default=0)
    version_id = uuid.uuid4().hex
    stored = {key: value for key, value in payload.items() if key not in {"goal_id", "version", "status"}}
    stored["execution"] = "awaiting_owner"
    conn.execute(
        """INSERT INTO merchant_goals
           (version_id, goal_id, store_id, owner_id, session_id, snapshot_id, version, status, payload, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (version_id, goal_id, store["store_id"], owner_id, session_id, store["snapshot_id"], version, status,
         json.dumps(stored, ensure_ascii=False), now_iso()),
    )
    return {**stored, "goal_id": goal_id, "version": version, "status": status}


def public_goal(goal):
    if not goal:
        return None
    shown = {key: goal.get(key) for key in (
        "goal_id", "version", "status", "execution", "period_text", "weekdays_only",
        "window_start", "window_end", "target_orders", "target_order_scope",
        "target_incremental_profit_yuan", "profit_scope", "no_loss", "budget_yuan",
        "labor", "constraints",
    )}
    shown["source_quote"] = goal.get("source_quote") or ""
    shown["source"] = "merchant_goals"
    return shown
