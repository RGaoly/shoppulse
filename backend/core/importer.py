import csv
from datetime import date
from decimal import Decimal, DecimalException
from contextlib import contextmanager
import math
import io
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .db import ROOT_DIR, get_store, new_snapshot_id, now_iso
from .finance import allocate_fee_largest_remainder, yuan_to_fen

CHANNELS = {"offline", "meituan", "taobao_flash", "douyin"}

PII_FORBIDDEN_COLS = {
    "phone", "mobile", "tel", "telephone", "customer_phone", "buyer_phone", "手机号", "电话",
    "customer_name", "buyer_name", "姓名", "顾客姓名", "address", "delivery_address", "收货地址", "地址",
}


class ImportValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _check_pii_headers(headers: List[str]) -> None:
    lower_set = {h.strip().lower() for h in headers if h}
    bad = lower_set.intersection(PII_FORBIDDEN_COLS)
    if bad:
        raise ImportValidationError(
            "PII_DETECTED",
            f"检测到禁止上传的顾客隐私列：{', '.join(sorted(bad))}。请先脱敏删除后再导入。",
        )


def _parse_csv(content: str) -> Tuple[List[str], List[Tuple[int, Dict[str, str]]]]:
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff")))
    headers = reader.fieldnames or []
    _check_pii_headers(headers)
    if not headers or len(set(headers)) != len(headers):
        raise ImportValidationError("INVALID_PARAMETER", "CSV 表头缺失或重复")
    rows = []
    for row in reader:
        number = reader.line_num
        if None in row or any(value is None for value in row.values()):
            raise ImportValidationError("INVALID_PARAMETER", f"第 {number} 行列数与表头不符")
        if any(value.strip() for value in row.values()):
            rows.append((number, row))
    return headers, rows


@contextmanager
def _csv_row(filename, line_number):
    try:
        yield
    except ImportValidationError as exc:
        raise ImportValidationError(exc.code, f"{filename} 第 {line_number} 行 · {exc.message}") from exc
    except (ValueError, DecimalException, OverflowError, sqlite3.IntegrityError) as exc:
        raise ImportValidationError("INVALID_PARAMETER", f"{filename} 第 {line_number} 行 · 数字、日期或枚举值无效") from exc


def _amount(value: Any) -> Optional[int]:
    if value is not None and str(value).strip():
        amount = Decimal(str(value).strip())
        if not amount.is_finite() or not 0 <= amount <= Decimal("1000000000"):
            raise ImportValidationError("INVALID_PARAMETER", "金额须为非负有限数字，且不超过10亿元")
    return yuan_to_fen(value)


def _date(value: str) -> str:
    raw = value.strip()
    parsed = date.fromisoformat(raw)
    if parsed.isoformat() != raw:
        raise ImportValidationError("INVALID_PARAMETER", "日期须为 YYYY-MM-DD")
    return raw


def _required(row: dict, field: str) -> str:
    value = row[field].strip()
    if not value:
        raise ImportValidationError("DATA_MISSING", f"缺少字段值 {field}")
    return value


def upsert_store_from_csv(
    conn: sqlite3.Connection,
    store_id: str,
    data_mode: str,
    csv_text: str,
    baseline_break_even_orders: Optional[int] = None,
    *, commit: bool = True,
) -> Dict[str, Any]:
    headers, rows = _parse_csv(csv_text)
    if len(rows) != 1:
        raise ImportValidationError("INVALID_PARAMETER", "store_profile.csv 须包含一条门店记录")
    existing = get_store(conn, store_id)
    if existing and existing["data_mode"] != data_mode:
        raise ImportValidationError("ACCESS_DENIED", "不能通过导入改变门店的数据模式")
    line_number, r = rows[0]
    with _csv_row("store_profile.csv", line_number):
        store_name = (r.get("store_name") or "").strip()
        active_raw = (r.get("active_channels") or "").strip()
        if not store_name or not active_raw:
            raise ImportValidationError("INVALID_PARAMETER", "store_profile.csv 缺少必填列 store_name 或 active_channels")
        active_channels = [c.strip() for c in active_raw.split(",") if c.strip()]
        if not active_channels or set(active_channels) - CHANNELS or len(set(active_channels)) != len(active_channels):
            raise ImportValidationError("INVALID_PARAMETER", "active_channels 包含无效或重复渠道")
        fixed_fen = _amount(r.get("monthly_fixed_cost_yuan"))
        op_days = int(r.get("operating_days_per_month") or 30)
        if op_days not in (26, 30, 31):
            raise ImportValidationError("INVALID_PARAMETER", "经营天数须为26、30或31")
        planned_ad = _amount(r.get("planned_daily_ad_spend_yuan")) or 0
        snap = new_snapshot_id()

        conn.execute(
            """
            INSERT INTO stores (
                store_id, store_name, data_mode, snapshot_id, active_channels_json,
                monthly_fixed_cost_fen, operating_days_per_month, planned_daily_ad_spend_fen,
                baseline_break_even_orders, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(store_id) DO UPDATE SET
                store_name=excluded.store_name,
                data_mode=excluded.data_mode,
                snapshot_id=excluded.snapshot_id,
                active_channels_json=excluded.active_channels_json,
                monthly_fixed_cost_fen=excluded.monthly_fixed_cost_fen,
                operating_days_per_month=excluded.operating_days_per_month,
                planned_daily_ad_spend_fen=excluded.planned_daily_ad_spend_fen,
                baseline_break_even_orders=COALESCE(excluded.baseline_break_even_orders, stores.baseline_break_even_orders),
                updated_at=excluded.updated_at
            """,
            (
                store_id, store_name, data_mode, snap, json.dumps(active_channels),
                fixed_fen, op_days, planned_ad, baseline_break_even_orders, now_iso(),
            ),
        )
    if commit:
        conn.commit()
    return {"store_id": store_id, "snapshot_id": snap, "active_channels": active_channels}


def import_sku_master_csv(conn: sqlite3.Connection, store_id: str, csv_text: str, *, commit: bool = True) -> Dict[str, Any]:
    headers, rows = _parse_csv(csv_text)
    required = {"sku_id", "sku_name", "retail_price_yuan", "bom_cost_yuan", "packaging_cost_yuan"}
    if not required.issubset(set(headers)):
        raise ImportValidationError("INVALID_PARAMETER", f"sku_master.csv 缺少必填列：{sorted(required - set(headers))}")

    inserted = 0
    updated = 0
    for line_number, r in rows:
        with _csv_row("sku_master.csv", line_number):
            sku_id = _required(r, "sku_id")
            exists = conn.execute("SELECT 1 FROM sku_master WHERE store_id=? AND sku_id=?", (store_id, sku_id)).fetchone()
            updated += int(exists is not None)
            bom = _amount(r.get("bom_cost_yuan"))
            pkg = _amount(r.get("packaging_cost_yuan"))
            price = _amount(r.get("retail_price_yuan"))
            if bom is None or pkg is None or price is None:
                raise ImportValidationError("DATA_MISSING", f"SKU {sku_id} 缺少价格或成本字段")
            role = (r.get("merch_role") or "core").strip()
            if role not in ("traffic", "core", "profit", "hero"):
                raise ImportValidationError("INVALID_PARAMETER", f"SKU {sku_id} 货盘角色无效")
            avail = (r.get("availability_status") or "unknown").strip()
            if avail not in ("available", "unavailable", "unknown"):
                raise ImportValidationError("INVALID_PARAMETER", f"SKU {sku_id} 可售状态无效")
            conn.execute(
                """
                INSERT INTO sku_master (
                    store_id, sku_id, sku_name, retail_price_fen,
                    current_bom_cost_fen, current_packaging_cost_fen, merch_role, availability_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(store_id, sku_id) DO UPDATE SET
                    sku_name=excluded.sku_name,
                    retail_price_fen=excluded.retail_price_fen,
                    current_bom_cost_fen=excluded.current_bom_cost_fen,
                    current_packaging_cost_fen=excluded.current_packaging_cost_fen,
                    merch_role=excluded.merch_role,
                    availability_status=excluded.availability_status
                """,
                (store_id, sku_id, _required(r, "sku_name"), price, bom, pkg, role, avail),
            )
            inserted += 1
    if commit:
        conn.commit()
    return {"imported_skus": inserted, "inserted_skus": inserted - updated, "updated_skus": updated}


def import_orders_and_items_csv(
    conn: sqlite3.Connection,
    store_id: str,
    orders_csv: str,
    items_csv: Optional[str] = None,
    *, commit: bool = True, require_items: bool = False,
) -> Dict[str, Any]:
    o_headers, o_rows = _parse_csv(orders_csv)
    req_o = {"external_order_id", "biz_date", "channel", "order_status", "consumer_paid_yuan"}
    if require_items:
        req_o.update({"platform_tech_fee_yuan", "merchant_fulfillment_fee_yuan"})
    if not req_o.issubset(set(o_headers)):
        raise ImportValidationError("INVALID_PARAMETER", f"orders.csv 缺少必填列：{sorted(req_o - set(o_headers))}")

    imported_orders = 0
    deduped_orders = 0
    order_uid_map: Dict[Tuple[str, str], str] = {}
    order_fee_map: Dict[str, int] = {}
    counted_new_orders = set()

    for line_number, r in o_rows:
        with _csv_row("orders.csv", line_number):
            ch = r["channel"].strip()
            ext_id = _required(r, "external_order_id")
            biz_date = _date(r["biz_date"])
            status = _required(r, "order_status")
            if ch not in CHANNELS or status not in {"completed", "refunded", "unredeemed_voucher"}:
                raise ImportValidationError("INVALID_PARAMETER", f"订单 {ext_id} 渠道或状态无效")
            if _amount(r.get("consumer_paid_yuan")) is None:
                raise ImportValidationError("DATA_MISSING", f"订单 {ext_id} 缺少实付金额")
            if require_items:
                for field in ("platform_tech_fee_yuan", "merchant_fulfillment_fee_yuan"):
                    _amount(_required(r, field))
            existing = conn.execute(
                "SELECT order_uid, merchant_fulfillment_fee_fen, order_level_packaging_fen FROM orders_fact WHERE store_id = ? AND channel = ? AND external_order_id = ?",
                (store_id, ch, ext_id),
            ).fetchone()
            if existing:
                deduped_orders += 1
                order_uid_map[(ch, ext_id)] = existing["order_uid"]
                order_fee_map[existing["order_uid"]] = existing["merchant_fulfillment_fee_fen"] + existing["order_level_packaging_fen"]
                continue

            uid = f"ord_{uuid.uuid4().hex[:12]}"
            paid = _amount(r.get("consumer_paid_yuan")) or 0
            psub = _amount(r.get("platform_subsidy_yuan")) or 0
            mdisc = _amount(r.get("merchant_discount_yuan")) or 0
            refund = _amount(r.get("refund_yuan")) or 0
            clawback = _amount(r.get("subsidy_clawback_yuan")) or 0
            tech = _amount(r.get("platform_tech_fee_yuan")) or 0
            fulfill = _amount(r.get("merchant_fulfillment_fee_yuan")) or 0
            order_pkg = _amount(r.get("order_packaging_yuan")) or 0
            other_var = _amount(r.get("other_var_cost_yuan")) or 0
            made = (r.get("is_made_before_refund") or "0").strip().lower()
            if made not in {"0", "false", "1", "true"}:
                raise ImportValidationError("INVALID_PARAMETER", "退款前制作标记无效")
            is_made = int(made in {"1", "true"})
            prep = float(r["prep_minutes"]) if (r.get("prep_minutes") or "").strip() != "" else None
            on_time = int(r["is_on_time"]) if (r.get("is_on_time") or "").strip() != "" else None
            if prep is not None and (not math.isfinite(prep) or prep < 0):
                raise ImportValidationError("INVALID_PARAMETER", f"订单 {ext_id} 出杯时长无效")
            sub_src = (r.get("subsidy_source") or "organic").strip()
            if sub_src not in ("organic", "platform_funded", "merchant_funded"):
                raise ImportValidationError("INVALID_PARAMETER", f"订单 {ext_id} 补贴来源无效")

            conn.execute(
                """
                INSERT INTO orders_fact (
                    order_uid, store_id, channel, external_order_id, biz_date, order_status,
                    voucher_sold_date, voucher_redeemed_date, consumer_paid_fen,
                    merchant_received_platform_subsidy_fen, merchant_discount_fen,
                    refund_fen, subsidy_clawback_fen, platform_tech_fee_fen,
                    merchant_fulfillment_fee_fen, order_level_packaging_fen,
                    other_order_var_cost_fen, is_made_before_refund, prep_minutes, is_on_time, subsidy_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid, store_id, ch, ext_id, biz_date, status,
                    (_date(r["voucher_sold_date"]) if r.get("voucher_sold_date", "").strip() else None),
                    (_date(r["voucher_redeemed_date"]) if r.get("voucher_redeemed_date", "").strip() else None),
                    paid, psub, mdisc, refund, clawback, tech, fulfill, order_pkg, other_var,
                    is_made, prep, on_time, sub_src,
                ),
            )
            order_uid_map[(ch, ext_id)] = uid
            order_fee_map[uid] = fulfill + order_pkg
            imported_orders += 1
            if status == "completed" or (status == "refunded" and is_made):
                counted_new_orders.add(uid)

    imported_items = 0
    deduped_items = 0
    estimated_cost_items = 0
    if items_csv:
        i_headers, i_rows = _parse_csv(items_csv)
        req_i = {"external_order_id", "channel", "sku_id", "qty", "unit_price_yuan"}
        if not req_i.issubset(set(i_headers)):
            raise ImportValidationError("INVALID_PARAMETER", f"order_items.csv 缺少必填列：{sorted(req_i - set(i_headers))}")

        sku_lookup = {
            row["sku_id"]: dict(row)
            for row in conn.execute("SELECT * FROM sku_master WHERE store_id = ?", (store_id,)).fetchall()
        }
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for line_number, r in i_rows:
            with _csv_row("order_items.csv", line_number):
                key = (r["channel"].strip(), r["external_order_id"].strip())
                uid = order_uid_map.get(key)
                if not uid:
                    raise ImportValidationError("SKU_MAPPING_CONFLICT", f"明细找不到对应订单 {key[1]}（{key[0]}）")
                sku_id = _required(r, "sku_id")
                bom_snap = _amount(r.get("unit_bom_cost_yuan_at_order"))
                pkg_snap = _amount(r.get("unit_packaging_cost_yuan_at_order"))
                if bom_snap is not None and pkg_snap is not None:
                    cost_basis = "historical_snapshot"
                else:
                    sku_info = sku_lookup.get(sku_id)
                    if not sku_info:
                        raise ImportValidationError("SKU_MAPPING_CONFLICT", f"明细 SKU {sku_id} 不存在于 sku_master 且未提供历史成本")
                    if bom_snap is None:
                        bom_snap = sku_info["current_bom_cost_fen"]
                    if pkg_snap is None:
                        pkg_snap = sku_info["current_packaging_cost_fen"]
                    cost_basis = "current_cost_estimated"

                qty = int(_required(r, "qty"))
                unit_price = _amount(r["unit_price_yuan"])
                if qty <= 0 or unit_price is None:
                    raise ImportValidationError("INVALID_PARAMETER", f"明细 {key[1]} 数量或价格无效")
                grouped.setdefault(uid, []).append({
                    "sku_id": sku_id,
                    "qty": qty,
                    "unit_price_fen": unit_price,
                    "unit_bom_cost_fen_at_order": bom_snap,
                    "unit_packaging_cost_fen_at_order": pkg_snap,
                    "cost_basis": cost_basis,
                })

        if require_items and counted_new_orders.difference(grouped):
            raise ImportValidationError("DATA_MISSING", "存在新增已履约订单缺少对应商品明细")
        for uid, it_list in grouped.items():
            # Skip if already imported items for deduped order
            if conn.execute("SELECT 1 FROM order_items_fact WHERE order_uid = ? LIMIT 1", (uid,)).fetchone():
                deduped_items += len(it_list)
                continue
            allocs = allocate_fee_largest_remainder(order_fee_map.get(uid, 0), it_list)
            for idx, it in enumerate(it_list):
                conn.execute(
                    """
                    INSERT INTO order_items_fact (
                        item_uid, order_uid, store_id, sku_id, qty, unit_price_fen,
                        unit_bom_cost_fen_at_order, unit_packaging_cost_fen_at_order,
                        cost_basis, allocated_order_fee_fen
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"itm_{uuid.uuid4().hex[:12]}", uid, store_id, it["sku_id"], it["qty"],
                        it["unit_price_fen"], it["unit_bom_cost_fen_at_order"],
                        it["unit_packaging_cost_fen_at_order"], it["cost_basis"], allocs[idx],
                    ),
                )
                estimated_cost_items += int(it["cost_basis"] == "current_cost_estimated")
                imported_items += 1

    if commit:
        conn.commit()
    return {
        "imported_orders": imported_orders,
        "deduped_orders": deduped_orders,
        "imported_items": imported_items,
        "deduped_items": deduped_items,
        "estimated_cost_items": estimated_cost_items,
    }


def import_ops_traffic_csv(conn: sqlite3.Connection, store_id: str, csv_text: str, *, commit: bool = True) -> Dict[str, Any]:
    headers, rows = _parse_csv(csv_text)
    if not {"biz_date", "channel"}.issubset(set(headers)):
        raise ImportValidationError("INVALID_PARAMETER", "ops_traffic_daily.csv 缺少 biz_date 或 channel")

    def _opt_int(v: Any) -> Optional[int]:
        s = (v or "").strip()
        if not s:
            return None
        number = int(s)
        if number < 0:
            raise ImportValidationError("INVALID_PARAMETER", "运营计数不能为负")
        return number

    def _opt_float(v: Any) -> Optional[float]:
        s = (v or "").strip()
        if not s:
            return None
        number = float(s)
        if not math.isfinite(number) or not 0 <= number <= 1:
            raise ImportValidationError("INVALID_PARAMETER", "损耗率须在 0 到 1 之间")
        return number

    count = 0
    updated = 0
    for line_number, r in rows:
        with _csv_row("ops_traffic_daily.csv", line_number):
            if _required(r, "channel") not in CHANNELS:
                raise ImportValidationError("INVALID_PARAMETER", "运营渠道无效")
            exists = conn.execute("SELECT 1 FROM ops_and_traffic_daily WHERE store_id=? AND biz_date=? AND channel=?",
                                  (store_id, _date(r["biz_date"]), r["channel"].strip())).fetchone()
            updated += int(exists is not None)
            stock = (r.get("stock_status") or "").strip() or None
            if stock and stock not in ("normal", "below_reorder", "out_of_stock"):
                raise ImportValidationError("INVALID_PARAMETER", f"非法 stock_status: {stock}")
            conn.execute(
                """
                INSERT INTO ops_and_traffic_daily (
                    store_id, biz_date, channel, impressions, visits, vouchers_sold, vouchers_redeemed,
                    daily_ad_spend_fen, bad_reviews_count, bad_review_sample_size, stock_status,
                    waste_rate, campus_calendar, weather, pedestrian_index
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(store_id, biz_date, channel) DO UPDATE SET
                    impressions=excluded.impressions,
                    visits=excluded.visits,
                    vouchers_sold=excluded.vouchers_sold,
                    vouchers_redeemed=excluded.vouchers_redeemed,
                    daily_ad_spend_fen=excluded.daily_ad_spend_fen,
                    bad_reviews_count=excluded.bad_reviews_count,
                    bad_review_sample_size=excluded.bad_review_sample_size,
                    stock_status=excluded.stock_status,
                    waste_rate=excluded.waste_rate,
                    campus_calendar=excluded.campus_calendar,
                    weather=excluded.weather,
                    pedestrian_index=excluded.pedestrian_index
                """,
                (
                    store_id, _date(r["biz_date"]), _required(r, "channel"),
                    _opt_int(r.get("impressions")), _opt_int(r.get("visits")),
                    _opt_int(r.get("vouchers_sold")), _opt_int(r.get("vouchers_redeemed")),
                    _amount(r.get("daily_ad_spend_yuan")) or 0,
                    _opt_int(r.get("bad_reviews_count")), _opt_int(r.get("bad_review_sample_size")),
                    stock, _opt_float(r.get("waste_rate")),
                    (r.get("campus_calendar") or "").strip() or None,
                    (r.get("weather") or "").strip() or None,
                    _opt_int(r.get("pedestrian_index")),
                ),
            )
            count += 1
    if commit:
        conn.commit()
    return {"imported_ops_rows": count, "inserted_ops_rows": count - updated, "updated_ops_rows": updated}


def load_sandbox_scenario(conn: sqlite3.Connection, scenario: str, store_id: str = "sandbox_store") -> Dict[str, Any]:
    folder = ROOT_DIR / "data" / "sandbox" / scenario
    if not folder.exists():
        raise ImportValidationError("DATA_MISSING", f"沙盒情景 {scenario} 不存在")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        store = get_store(conn, store_id)
        if store and store["data_mode"] != "sandbox":
            raise ImportValidationError("ACCESS_DENIED", "不能将非沙盒门店切换为沙盒")
        for table in ("orders_fact", "sku_master", "ops_and_traffic_daily"):
            conn.execute(f"DELETE FROM {table} WHERE store_id = ?", (store_id,))
        res_store = upsert_store_from_csv(
            conn, store_id, "sandbox", (folder / "store_profile.csv").read_text(encoding="utf-8"),
            baseline_break_even_orders=117, commit=False,
        )
        import_sku_master_csv(conn, store_id, (folder / "sku_master.csv").read_text(encoding="utf-8"), commit=False)
        import_orders_and_items_csv(
            conn, store_id, (folder / "orders.csv").read_text(encoding="utf-8"),
            (folder / "order_items.csv").read_text(encoding="utf-8"), commit=False,
        )
        import_ops_traffic_csv(conn, store_id, (folder / "ops_traffic_daily.csv").read_text(encoding="utf-8"), commit=False)
    return get_store(conn, store_id, "sandbox") or res_store
