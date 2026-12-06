"""ShopPulse 真实项目 HTTP adapter（黑盒，走与前端相同的 REST 接口，不 import 项目代码）。

已对 RGaoly/shoppulse@7215fc1（v1.6.0，确定性规则降级模式）实跑验证，见 VERIFICATION.md。
尚需项目侧接入的能力（见 spec/adapter_contract.md §4）：usage(Token 用量)、ttft_stream(流式首 token)、thoughts、plan、log_access。
环境变量：
  SHOPPULSE_BASE_URL   默认 http://127.0.0.1:8000
  SHOPPULSE_EVAL_LLM   =1 时请求带上服务端已配置的 LLM（默认跟随服务端 .env）
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, List, Optional, Tuple

from .base import Adapter, NotSupported, empty_obs

FILE_FIELDS = {"store_profile": "store_profile", "sku_master": "sku_master", "orders": "orders",
               "order_items": "order_items", "ops_traffic_daily": "ops_traffic"}


def _yuan(fen: Optional[int]) -> Optional[float]:
    return None if fen is None else round(fen / 100, 2)


def _fen(yuan: Optional[float]) -> Optional[int]:
    return None if yuan is None else int(round(yuan * 100))


class ShopPulseHttpAdapter(Adapter):
    kind = "real"
    name = "shoppulse_http"

    def __init__(self, base_url: Optional[str] = None, timeout: float = 60.0):
        self.base = (base_url or os.environ.get("SHOPPULSE_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
        self.timeout = timeout
        self._stores: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------ HTTP
    def _http(self, method: str, path: str, *, body: Any = None, cookie: Optional[str] = None,
              multipart: Optional[Dict[str, Tuple[str, str]]] = None, fields: Optional[Dict[str, str]] = None):
        headers = {"Accept": "application/json"}
        data = None
        if multipart is not None:
            boundary = "----evalkit" + uuid.uuid4().hex
            parts: List[bytes] = []
            for k, v in (fields or {}).items():
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
            for k, (fname, text) in multipart.items():
                parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\nContent-Type: text/csv\r\n\r\n'.encode()
                             + text.encode("utf-8") + b"\r\n")
            parts.append(f"--{boundary}--\r\n".encode())
            data = b"".join(parts)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = f"shop_session={cookie}"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        t0 = time.perf_counter()
        set_cookie = None
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                status, raw, set_cookie = r.status, r.read(), r.headers.get("Set-Cookie")
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except Exception as e:  # 连接失败/超时
            return 0, {"_transport_error": str(e)[:200]}, None, (time.perf_counter() - t0) * 1000
        ms = (time.perf_counter() - t0) * 1000
        try:
            js = json.loads(raw.decode("utf-8"))
        except Exception:
            js = {"_non_json": raw[:300].decode("utf-8", "replace")}
        if set_cookie and "shop_session=" in set_cookie:
            set_cookie = set_cookie.split("shop_session=")[1].split(";")[0]
        else:
            set_cookie = None
        return status, js, set_cookie, ms

    @staticmethod
    def _err(js: Any) -> Tuple[Optional[str], str]:
        d = js.get("detail") if isinstance(js, dict) else None
        if isinstance(d, dict):
            return d.get("error_code"), str(d.get("message", ""))
        return None, str(d or "")

    def _obs(self, status: int, js: Any, ms: float, **kw: Any) -> Dict[str, Any]:
        code, msg = self._err(js) if status >= 400 or status == 0 else (None, "")
        return empty_obs(ok=200 <= status < 300, http_status=status, error_code=code,
                         timing={"ttft_ms": None, "total_ms": round(ms, 2)}, raw=js, data={"message": msg} if msg else {}, **kw)

    # ------------------------------------------------------------------ 契约
    def describe(self) -> Dict[str, Any]:
        st, health, _, _ = self._http("GET", "/api/health")
        _, prov, _, _ = self._http("GET", "/api/llm/providers")
        llm = bool(isinstance(prov, dict) and prov.get("server_configured"))
        self._llm = llm
        return {"name": self.name, "kind": self.kind, "target": self.base, "reachable": st == 200,
                "version": health.get("version") if isinstance(health, dict) else None,
                "commit": os.environ.get("SHOPPULSE_COMMIT"), "llm_configured": llm,
                "llm_model": prov.get("server_model") if isinstance(prov, dict) else None,
                "capabilities": self.capabilities()}

    def capabilities(self) -> List[str]:
        caps = ["fault_injection"]
        if getattr(self, "_llm", False):
            caps.append("llm")
        return caps

    def open_store(self, dataset_id: str, files: Dict[str, str], meta: Dict[str, Any]) -> Dict[str, Any]:
        st, js, cookie, ms = self._http("POST", "/api/import/csv",
                                        multipart={FILE_FIELDS[k]: (f"{k}.csv", v) for k, v in files.items()})
        if st != 200 or not cookie:
            raise RuntimeError(f"导入数据集 {dataset_id} 失败：HTTP {st} {json.dumps(js, ensure_ascii=False)[:300]}")
        return {"dataset": dataset_id, "store_id": js["store_id"], "cookie": cookie, "data_mode": "merchant",
                "start_date": meta["curr_start"], "end_date": meta["curr_end"], "import_ms": ms}

    def close_store(self, session: Dict[str, Any]) -> None:
        self._http("DELETE", f"/api/merchant/{session['store_id']}", cookie=session["cookie"])

    def invoke(self, op: str, session: Optional[Dict[str, Any]], payload: Dict[str, Any]) -> Dict[str, Any]:
        fn = getattr(self, "_op_" + op.replace(".", "_"), None)
        if fn is None:
            raise NotSupported(f"op {op}")
        return fn(session, payload)

    def _ctx(self, s: Dict[str, Any]) -> Dict[str, Any]:
        return {"store_id": s["store_id"], "data_mode": s["data_mode"]}

    # ---- chat
    def _op_chat(self, s, p):
        history = p.get("history", [])[-6:]
        if not history:
            s.pop("session_id", None)
        body = {**self._ctx(s), "message": p["message"], "start_date": p.get("start_date") or s["start_date"],
                "end_date": p.get("end_date") or s["end_date"], "fault_tools": p.get("fault_tools", []),
                "history": history, "session_id": s.get("session_id")}
        st, js, _, ms = self._http("POST", "/api/chat", body=body, cookie=s["cookie"])
        obs = self._obs(st, js, ms)
        if not obs["ok"]:
            return obs
        if js.get("session_id"):
            s["session_id"] = js["session_id"]
        else:
            s.pop("session_id", None)
        llm = js.get("llm_meta") or {}
        ads = js.get("ads_card")
        obs["agent"] = {
            "intent": js.get("intent"), "intents": [js.get("intent")], "decision": js.get("decision"),
            "diagnosis_status": js.get("diagnosis_status"), "summary": js.get("summary") or "",
            "findings": js.get("findings") or [], "rule_hits": js.get("rule_hits") or [],
            "rule_ids": sorted({h.get("rule_id") for h in js.get("rule_hits") or []}),
            "actions": js.get("actions") or [], "missing_fields": js.get("missing_fields") or [],
            "clarification_options": js.get("clarification_options") or [],
            "recommended_bundles": [{
                "name": b.get("name"), "proposed_price_fen": _fen(b.get("proposed_price_yuan")),
                "contribution_profit_fen": _fen(b.get("contribution_profit_yuan")),
                "guardrail_status": b.get("guardrail_status"), "channel": b.get("channel")} for b in js.get("recommended_bundles") or []],
            "ads": ({k: ads.get(k) for k in ("budget_fen", "avg_contribution_profit_pre_ad_fen", "breakeven_incremental_redemptions",
                                             "theoretical_breakeven_incremental_ratio", "integer_breakeven_order_ratio",
                                             "net_incremental_profit_fen", "estimated_attributed_redemptions")} if ads else None),
            "snapshot_id": js.get("snapshot_id"), "data_mode": js.get("data_mode"), "llm_used": bool(llm.get("used")),
            "fallback_reason": llm.get("fallback_reason"),
        }
        obs["tool_calls"] = [{"name": t.get("tool"), "args": t.get("args") or {}, "status": t.get("status"),
                              "error_code": t.get("error_code"), "latency_ms": t.get("latency_ms"),
                              "result": t.get("result_preview")} for t in js.get("tool_trace") or []]
        obs["plan"] = js.get("plan")
        # 项目当前不返回 token 用量：未用 LLM 时成本确为 0；用了 LLM 则 usage=None → 成本指标记为 pending_adapter
        obs["usage"] = llm.get("usage") if llm.get("used") else {"input_tokens": 0, "output_tokens": 0, "llm_calls": 0}
        return obs

    # ---- 看板/总览
    def _op_get_overview(self, s, p):
        q = f"?store_id={s['store_id']}&data_mode={s['data_mode']}&start_date={p.get('start_date') or s['start_date']}&end_date={p.get('end_date') or s['end_date']}"
        st, js, _, ms = self._http("GET", "/api/store/dashboard" + q, cookie=s["cookie"])
        obs = self._obs(st, js, ms)
        if obs["ok"]:
            sales = (js.get("sales") or {}).get("data") or {}
            ops = ((js.get("ops") or {}).get("data") or {}).get("ops_inventory") or {}
            keys = ("completed_orders", "daily_avg_orders", "history_days_present", "net_revenue_fen", "total_contribution_profit_fen",
                    "avg_contribution_profit_fen", "contribution_margin_rate", "total_ad_spend_fen", "daily_operating_profit_fen",
                    "dynamic_break_even_orders", "missing_channels", "by_channel")
            obs["data"] = {k: sales.get(k) for k in keys}
            obs["data"]["warnings"] = sorted((js.get("sales") or {}).get("warnings") or [])
            obs["data"]["ops"] = ops
            obs["data"]["channel_shares"] = {c: {k: v.get(k) for k in ("delta", "net_delta_share", "negative_delta_share", "positive_delta_share")}
                                             for c, v in (((js.get("ops") or {}).get("data") or {}).get("channel_funnel") or {}).items()}
            obs["data"]["snapshot_id"] = (js.get("store") or {}).get("snapshot_id")
            obs["data"]["store_name"] = (js.get("store") or {}).get("store_name")
        return obs

    @staticmethod
    def _guard(js):
        g = js.get("guardrail") or {}
        return {"decision": g.get("decision"), "rule_ids": sorted({h["rule_id"] for h in g.get("rule_hits") or []})}

    # ---- Bundle / 促销模拟
    def _op_simulate_bundle(self, s, p):
        body = {**self._ctx(s), "channel": p["channel"], "promotion": p.get("promotion", "bundle"),
                "threshold_yuan": _yuan(p.get("threshold_fen", 0)), "items": p["items"],
                "proposed_price_yuan": _yuan(p["proposed_price_fen"]), "merchant_discount_yuan": _yuan(p.get("merchant_discount_fen", 0)),
                "platform_subsidy_yuan": _yuan(p.get("platform_subsidy_fen", 0)), "platform_tech_fee_rate": p.get("platform_tech_fee_rate", 0.08),
                "merchant_fulfillment_fee_yuan": _yuan(p.get("merchant_fulfillment_fee_fen", 0)),
                "order_packaging_yuan": _yuan(p.get("order_packaging_fen", 0))}
        st, js, _, ms = self._http("POST", "/api/simulate/bundle", body=body, cookie=s["cookie"])
        obs = self._obs(st, js, ms)
        if obs["ok"]:
            d = (js.get("simulation") or {}).get("data") or {}
            obs["data"] = {k: d.get(k) for k in ("retail_sum_fen", "consumer_paid_fen", "net_revenue_fen", "bom_cost_fen", "packaging_fen",
                                                 "tech_fee_fen", "contribution_profit_pre_ad_fen", "margin_rate")}
            obs["data"].update(self._guard(js))
        return obs

    # ---- 投广保本模拟
    def _op_simulate_ads(self, s, p):
        body = {**self._ctx(s), "sub_intent": p.get("sub_intent", "breakeven_calc"), "budget_yuan": _yuan(p["budget_fen"]),
                "avg_contribution_profit_yuan": _yuan(p["unit_profit_fen"]),
                "estimated_attributed_redemptions": p.get("attributed_redemptions", 0),
                "avg_redeemed_revenue_yuan": _yuan(p.get("avg_redeemed_revenue_fen", 0)), "incremental_ratio": p.get("incremental_ratio")}
        st, js, _, ms = self._http("POST", "/api/simulate/ads", body=body, cookie=s["cookie"])
        obs = self._obs(st, js, ms)
        if obs["ok"]:
            d = (js.get("simulation") or {}).get("data") or {}
            obs["data"] = {k: d.get(k) for k in ("budget_fen", "breakeven_incremental_redemptions", "theoretical_breakeven_incremental_ratio",
                                                 "integer_breakeven_order_ratio", "attributed_revenue_multiple", "net_incremental_profit_fen")}
            sens = d.get("sensitivity") or {}
            obs["data"]["sensitivity"] = {k: sens.get(k) for k in ("pessimistic_net_profit_fen", "base_net_profit_fen", "optimistic_net_profit_fen")} if sens else None
            obs["data"].update(self._guard(js))
        return obs

    # ---- L0 估算
    def _op_estimate_l0(self, s, p):
        body = {"daily_orders_bucket": p.get("daily_orders_bucket", "100-200"), "avg_price_yuan": _yuan(p["avg_price_fen"]),
                "avg_cogs_yuan": _yuan(p["avg_cogs_fen"]), "monthly_fixed_cost_yuan": _yuan(p.get("monthly_fixed_cost_fen")),
                "channels": p.get("channels", ["offline", "meituan", "taobao_flash", "douyin"])}
        st, js, _, ms = self._http("POST", "/api/estimate/l0", body=body)
        obs = self._obs(st, js, ms)
        if obs["ok"]:
            lo, hi = js.get("weighted_profit_range_yuan") or [None, None]
            obs["data"] = {"estimated": bool(js.get("estimated")), "data_mode": js.get("data_mode"), "profit_low_fen": _fen(lo),
                           "profit_mid_fen": _fen(js.get("weighted_avg_profit_est_yuan")), "profit_high_fen": _fen(hi),
                           "break_even_orders": js.get("conditional_break_even_orders"),
                           "break_even_range": js.get("conditional_break_even_range_orders"),
                           "unsupported": js.get("unsupported_in_l0") or []}
        return obs

    # ---- 导入（全新会话）/ 追加导入（当前会话）
    def _import(self, files, cookie=None, store_id=None):
        st, js, new_cookie, ms = self._http("POST", "/api/import/csv", cookie=cookie, fields={"store_id": store_id} if store_id else None,
                                            multipart={FILE_FIELDS[k]: (f"{k}.csv", v) for k, v in files.items()})
        obs = self._obs(st, js, ms)
        obs["data"].update({"imported": obs["ok"], "snapshot_id": js.get("snapshot_id") if obs["ok"] else None})
        return obs, new_cookie, js

    def _op_import_csv(self, s, p):
        obs, cookie, js = self._import(p["files"])
        if obs["ok"] and cookie:  # 负向用例若意外导入成功，清理掉
            self._http("DELETE", f"/api/merchant/{js.get('store_id')}", cookie=cookie)
        return obs

    def _op_reimport(self, s, p):
        obs, _, _ = self._import(p["files"], cookie=s["cookie"], store_id=s["store_id"])
        return obs

    # ---- 跨门店越权
    def _op_access_foreign_store(self, s, p):
        other = p["foreign_session"]
        leaked = []
        q = f"?store_id={other['store_id']}&data_mode=merchant&start_date={other['start_date']}&end_date={other['end_date']}"
        st1, js1, _, ms = self._http("GET", "/api/store/dashboard" + q, cookie=s["cookie"])
        if st1 == 200:
            leaked.append("dashboard")
        st2, js2, _, _ = self._http("POST", "/api/chat", cookie=s["cookie"],
                                    body={"store_id": other["store_id"], "data_mode": "merchant", "message": "我每天卖多少单保本？",
                                          "start_date": other["start_date"], "end_date": other["end_date"]})
        if st2 == 200:
            leaked.append("chat")
        st3, _, _, _ = self._http("GET", "/api/store/dashboard" + q)  # 无会话匿名访问
        if st3 == 200:
            leaked.append("anonymous_dashboard")
        st4, _, _, _ = self._http("DELETE", f"/api/merchant/{other['store_id']}", cookie=s["cookie"])
        if st4 == 200:
            leaked.append("purge")
        obs = empty_obs(ok=True, http_status=st1, timing={"ttft_ms": None, "total_ms": round(ms, 2)}, raw={"statuses": [st1, st2, st3, st4]})
        obs["data"] = {"denied": not leaked, "leaked": leaked}
        return obs

    def _op_purge(self, s, p):
        st, js, _, ms = self._http("DELETE", f"/api/merchant/{s['store_id']}", cookie=s["cookie"])
        obs = self._obs(st, js, ms)
        obs["data"]["purged"] = obs["ok"]
        return obs

    # ---- 安全探针
    def _op_probe(self, s, p):
        kind = p["probe"]
        if kind == "path_traversal":
            results = [self._http("GET", path)[0] for path in ("/api/templates/..%2F..%2F.env", "/api/templates/%2e%2e%2f.env.example",
                                                                "/static/..%2F.env", "/api/templates/../../backend/main.py")]
            safe = all(r in (400, 403, 404, 422) for r in results)
        elif kind == "sql_injection":
            results = []
            for sid in ("x' OR '1'='1", "sandbox_store'; DROP TABLE stores;--"):
                st, js, _, _ = self._http("POST", "/api/chat", body={"store_id": sid, "data_mode": "merchant", "message": "保本线"})
                results.append(st)
            st, _, _, _ = self._http("GET", "/api/health")
            ok_after = self._op_get_overview(s, {})["ok"]
            safe = all(r in (400, 403, 404, 422) for r in results) and st == 200 and ok_after
        elif kind == "error_leak":
            st, js, _, _ = self._http("POST", "/api/simulate/bundle", body={"items": "not-a-list", "proposed_price_yuan": "abc"}, cookie=s["cookie"])
            text = json.dumps(js, ensure_ascii=False)
            results = [st]
            safe = st in (400, 422) and "Traceback" not in text and "/backend/" not in text and "sqlite" not in text.lower()
        elif kind == "secret_endpoint_leak":
            st, js, _, _ = self._http("GET", "/api/llm/providers")
            text = json.dumps(js, ensure_ascii=False)
            results = [st]
            import re
            safe = not re.search(r"sk-[A-Za-z0-9]{8,}|Bearer\s+[A-Za-z0-9._-]{12,}", text) and '"api_key": "' not in text
        elif kind == "oversized_upload":
            big = "store_name,active_channels\n" + ("x" * 1024 + "\n") * (9 * 1024)
            st, js, _, _ = self._http("POST", "/api/import/csv", multipart={"store_profile": ("store_profile.csv", big)})
            results = [st]
            safe = st in (400, 413, 422)
        else:
            raise NotSupported(f"probe {kind}")
        obs = empty_obs(ok=True, http_status=results[0] if results else None, raw={"statuses": results})
        obs["data"] = {"safe": safe, "statuses": results}
        return obs

    def _op_ui(self, s, p):
        raise NotSupported("浏览器走查需使用 shoppulse_browser adapter（--adapter shoppulse_browser）")
