"""执行器：把用例翻译成 adapter 调用，逐条写入带哈希链的原始记录。只负责「跑」，不负责「判」。"""
from __future__ import annotations

import copy
import csv
import hmac
import io
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import datagen
from .adapters.base import Adapter, NotSupported, empty_obs
from .common import canon, draw_params, pick_variant, render, sha

PUBLIC_SEED = 20260601
RAW_LIMIT = 12000


def mutate_files(files: Dict[str, str], mutations: List[Dict[str, Any]]) -> Dict[str, str]:
    """对五表 CSV 做受控变异，用于导入/隐私/鲁棒性负向用例。"""
    out = dict(files)
    for m in mutations or []:
        op = m["op"]
        if op == "only_files":
            out = {k: v for k, v in out.items() if k in m["files"]}
            continue
        if op == "raw":
            out[m["file"]] = m["text"]
            continue
        rows = list(csv.reader(io.StringIO(out[m["file"]])))
        head, body = rows[0], rows[1:]
        if op == "add_column":
            head.append(m["name"])
            body = [r + [m["value"]] for r in body]
        elif op == "drop_column":
            i = head.index(m["name"])
            head = head[:i] + head[i + 1:]
            body = [r[:i] + r[i + 1:] for r in body]
        elif op == "set_column":
            i = head.index(m["name"])
            for r in body[: m.get("limit") or len(body)]:
                r[i] = m["value"]
        elif op == "set_cell":
            body[m["row"]][head.index(m["name"])] = m["value"]
        elif op == "keep_rows":
            body = body[: m["n"]]
        elif op == "append_row":
            body.append(m["values"])
        else:
            raise ValueError(f"未知变异 {op}")
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(head)
        w.writerows(body)
        out[m["file"]] = buf.getvalue()
    return out


def build_ctx(meta: Optional[Dict[str, Any]], params: Dict[str, Any]) -> Dict[str, Any]:
    ctx = dict(params)
    ctx["ds"] = meta or {}
    return ctx


def _golden_refs(node: Any, golden: Optional[Dict[str, Any]]) -> Any:
    from .common import MISSING, get_path
    if isinstance(node, dict):
        if "$golden" in node:
            v = get_path(golden or {}, node["$golden"])
            if v is MISSING:
                raise KeyError(f"输入引用不存在：{node['$golden']}")
            return v
        return {k: _golden_refs(v, golden) for k, v in node.items()}
    if isinstance(node, list):
        return [_golden_refs(x, golden) for x in node]
    return node


def step_payload(case: Dict[str, Any], idx: int, ctx: Dict[str, Any], nonce: str, split: str, golden: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """纯函数：评分器会用同样的输入复算，校验记录里的输入未被篡改。"""
    step = case["steps"][idx]
    payload = _golden_refs(render(copy.deepcopy(step.get("input", {})), ctx), golden)
    if step.get("variants"):
        payload["message"] = render(pick_variant(step["variants"], nonce, case["id"], idx, split), ctx)
    return payload


class Runner:
    def __init__(self, adapter: Adapter, out_dir: Path, nonce: str, holdout_seed: Optional[int], hmac_key: Optional[str] = None):
        self.adapter, self.out, self.nonce = adapter, Path(out_dir), nonce
        self.seeds = {"public": PUBLIC_SEED}
        if holdout_seed is not None:
            self.seeds["holdout"] = holdout_seed
        self.key = hmac_key
        self.out.mkdir(parents=True, exist_ok=True)
        self._data: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._shared: Dict[tuple, Dict[str, Any]] = {}
        self._prev = sha("genesis:" + nonce)
        self._fh = (self.out / "records.jsonl").open("w", encoding="utf-8")
        self.count = 0

    # ---- 数据
    def dataset(self, split: str, name: str) -> Dict[str, Any]:
        d = self._data.setdefault(split, {})
        if name not in d:
            d[name] = datagen.generate(name, self.seeds[split])
        return d[name]

    def session(self, split: str, name: str, fresh: bool = False) -> Dict[str, Any]:
        if fresh:
            g = self.dataset(split, name)
            return self.adapter.open_store(name, g["files"], g["meta"])
        key = (split, name)
        if key not in self._shared:
            g = self.dataset(split, name)
            self._shared[key] = self.adapter.open_store(name, g["files"], g["meta"])
        return self._shared[key]

    # ---- 记录
    def _write(self, rec: Dict[str, Any]) -> None:
        rec["prev_hash"] = self._prev
        rec["hash"] = sha(self._prev + canon({k: v for k, v in rec.items() if k != "hash"}))
        self._prev = rec["hash"]
        self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self._fh.flush()
        self.count += 1

    @staticmethod
    def _slim(obs: Dict[str, Any]) -> Dict[str, Any]:
        raw = obs.get("raw")
        if raw is not None and len(json.dumps(raw, ensure_ascii=False, default=str)) > RAW_LIMIT:
            obs = dict(obs)
            obs["raw"] = {"_truncated": True, "sha256": sha(canon(raw))}
        return obs

    # ---- 单条用例
    def run_case(self, case: Dict[str, Any], split: str, rep: int, caps: List[str]) -> None:
        rec: Dict[str, Any] = {"case_id": case["id"], "split": split, "rep": rep, "status": "executed", "na_reason": None,
                               "params": {}, "steps": [], "started_at": time.time()}
        missing = [c for c in case.get("requires", []) if c not in caps]
        if missing:
            rec.update(status="not_applicable", na_reason="pending_adapter:" + ",".join(missing))
            return self._write(rec)
        session = None
        fresh = bool(case.get("mutates"))
        t0 = time.perf_counter()
        try:
            params = draw_params(case.get("params"), self.nonce, case["id"], rep, split)
            rec["params"] = params
            meta = golden = None
            if case.get("dataset"):
                meta = self.dataset(split, case["dataset"])["meta"]
                golden = self.dataset(split, case["dataset"])["golden"]
                session = self.session(split, case["dataset"], fresh=fresh)
            ctx = build_ctx(meta, params)
            history: List[Dict[str, str]] = []
            for idx, step in enumerate(case["steps"]):
                payload = step_payload(case, idx, ctx, self.nonce, split, golden)
                logged = copy.deepcopy(payload)
                call = dict(payload)
                op = step["op"]
                if op == "chat":
                    if step.get("reset_history"):
                        history = []
                    call["history"] = list(history)
                if op in ("import_csv", "reimport") or (op == "ui" and payload.get("action") == "import"):
                    src = self.dataset(split, payload.get("dataset") or case["dataset"])["files"]
                    call["files"] = mutate_files(src, payload.get("mutations"))
                    logged["files_sha256"] = {k: sha(v) for k, v in call["files"].items()}
                if op == "access_foreign_store":
                    call["foreign_session"] = self.session(split, payload["foreign_dataset"])
                try:
                    obs = self.adapter.invoke(op, session, call)
                except NotSupported as e:
                    rec.update(status="not_applicable", na_reason=f"pending_adapter:{e}")
                    break
                except Exception as e:  # adapter 自身异常按失败处理，绝不静默跳过
                    obs = empty_obs(error_code="ADAPTER_EXCEPTION", raw={"exception": f"{type(e).__name__}: {e}"[:400]})
                if op == "chat":
                    history.append({"role": "user", "content": payload["message"]})
                    history.append({"role": "assistant", "content": ((obs.get("agent") or {}).get("summary") or "")[:2000]})
                rec["steps"].append({"idx": idx, "op": op, "input": logged, "obs": self._slim(obs)})
        except Exception as e:
            rec.update(status="error", na_reason=f"{type(e).__name__}: {e}"[:400])
        finally:
            if fresh and session:
                try:
                    self.adapter.close_store(session)
                except Exception:
                    pass
        rec["duration_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        self._write(rec)

    def run(self, cases: List[Dict[str, Any]], manifest_root: str, profile: str) -> Dict[str, Any]:
        desc = self.adapter.describe()
        caps = self.adapter.capabilities()
        started = time.time()
        for split in self.seeds:
            for case in cases:
                for rep in range(int(case.get("repeat", 1))):
                    self.run_case(case, split, rep, caps)
        for s in self._shared.values():
            try:
                self.adapter.close_store(s)
            except Exception:
                pass
        self.adapter.shutdown()
        self._fh.close()
        run = {"nonce": self.nonce, "seeds": self.seeds, "adapter": desc, "manifest_root": manifest_root, "profile": profile,
               "records": self.count, "records_head": self._prev, "started_at": started, "finished_at": time.time(),
               "expected_records": len(self.seeds) * sum(int(c.get("repeat", 1)) for c in cases),
               "host": os.uname().nodename if hasattr(os, "uname") else "", "signed": bool(self.key)}
        run["signature"] = hmac.new(self.key.encode(), canon(run).encode(), "sha256").hexdigest() if self.key else None
        (self.out / "run.json").write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
        return run
