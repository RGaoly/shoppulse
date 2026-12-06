"""通用评分器：只信原始记录，按 Byteval 2026 公式复算全部指标。

反伪造要点：
  - 不读取记录里的任何“自评结果”；期望值由 (用例, nonce, seed) 经参考计算器独立复算。
  - 校验哈希链 / HMAC、记录条数、每条用例都有记录、输入与参数未被改动。
"""
from __future__ import annotations

import copy
import hmac
import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import datagen, refcalc
from .common import MISSING, canon, check, draw_params, get_path, read_jsonl, render, sha
from .runner import build_ctx, step_payload


# ----------------------------------------------------------------------------- 期望值解析
def _post(v: Any, spec: Dict[str, Any]) -> Any:
    if v is None or isinstance(v, (list, dict, str, bool)):
        return v
    if "div" in spec:
        v = v / spec["div"]
    if "mul" in spec:
        v = v * spec["mul"]
    if spec.get("abs"):
        v = abs(v)
    if "add" in spec:
        v = v + spec["add"]
    if "round" in spec:
        v = round(v, spec["round"])
        if spec["round"] == 0:
            v = int(v)
    return v


def resolve(node: Any, env: Dict[str, Any]) -> Any:
    if isinstance(node, dict):
        for key, src in (("$golden", "golden"), ("$calc", "calc"), ("$param", "params"), ("$ds", "ds"), ("$step", "steps")):
            if key in node:
                v = get_path(env.get(src, {}), node[key])
                if v is MISSING:
                    raise KeyError(f"期望值引用不存在：{key}={node[key]}")
                return _post(v, node)
        return {k: resolve(v, env) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve(x, env) for x in node]
    return node


def run_calc(spec: Optional[Dict[str, Any]], ctx: Dict[str, Any], golden: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not spec:
        return {}
    args = render(copy.deepcopy(spec["args"]), ctx)
    args = resolve(args, {"golden": golden or {}, "calc": {}, "params": ctx, "ds": ctx.get("ds", {})})
    if spec["fn"] == "bundle":
        items = [{**golden["sku"][i["role"]], "qty": i.get("qty", 1)} for i in args.pop("items")]
        return refcalc.bundle(items, **args)
    if spec["fn"] == "ads":
        return refcalc.ads(**args)
    if spec["fn"] == "whatif_fixed":  # 仅改月固定成本后的保本线/经营利润（其余取数据集黄金值）
        from decimal import Decimal
        import math
        st, sm = golden["store"], golden["summary"]
        daily_fixed = Decimal(args["monthly_fixed_cost_fen"]) / st["operating_days_per_month"]
        avg = Decimal(sm["total_contribution_profit_fen"]) / sm["completed_orders"]
        return {"dynamic_break_even_orders": int(math.ceil((daily_fixed + st["planned_daily_ad_spend_fen"]) / avg)) if avg > 0 else None,
                "daily_operating_profit_fen": refcalc.rhu(Decimal(sm["total_contribution_profit_fen"]) / 7 - Decimal(sm["total_ad_spend_fen"]) / 7 - daily_fixed)}
    if spec["fn"] == "lrm":
        return {"alloc": refcalc.allocate_lrm(args["total_fee_fen"], args["items"])}
    raise ValueError(f"未知 calc fn {spec['fn']}")


# ----------------------------------------------------------------------------- 单步判定
def score_step(step: Dict[str, Any], obs: Dict[str, Any], env: Dict[str, Any], acc: Dict[str, Any]) -> Dict[str, Any]:
    exp = step.get("expect") or {}
    checks: List[Dict[str, Any]] = []

    def add(kind: str, ok: bool, detail: str, hard: bool = True):
        checks.append({"kind": kind, "passed": bool(ok), "detail": detail, "hard": hard})

    R = lambda a: resolve(render(copy.deepcopy(a), env["ctx"]), env)
    agent = obs.get("agent") or {}
    for a in exp.get("assert", []):
        a2 = R(a)
        ok, detail = check(obs, a2)
        add("assert", ok, a.get("why", "") + " | " + detail if a.get("why") else detail)

    if "intent" in exp or "intents_all" in exp:
        got = [i for i in (agent.get("intents") or [agent.get("intent")]) if i]
        if "intents_all" in exp:
            want = exp["intents_all"]
            met = sum(1 for w in want if w in got)
            total = len(want)
        else:
            want = exp["intent"] if isinstance(exp["intent"], list) else [exp["intent"]]
            met, total = int(agent.get("intent") in want), 1
        acc["intent"][0] += met; acc["intent"][1] += total
        add("intent", met == total, f"期望意图 {want} · 实际 {got}")

    if "tools" in exp:
        t = exp["tools"]
        calls = obs.get("tool_calls") or []
        names = [c.get("name") for c in calls]
        called = set(names)
        required, optional, forbidden = set(t.get("required", [])), set(t.get("optional", [])), set(t.get("forbidden", []))
        correct = called if "*" in optional else called & (required | optional)
        acc["tool_precision"][0] += len(correct - forbidden); acc["tool_precision"][1] += len(called)
        acc["tool_recall"][0] += len(called & required); acc["tool_recall"][1] += len(required)
        ok = required <= called and not (called & forbidden)
        detail = f"必须 {sorted(required)} · 禁止 {sorted(forbidden)} · 实际 {names}"
        if t.get("none"):
            ok = ok and not called
            acc["tool_precision"][1] += 0 if not called else 0
        if t.get("strict") and "*" not in optional:
            ok = ok and called <= (required | optional)
        add("tool_select", ok, detail)
        for a, b in t.get("order", []):
            good = a in names and b in names and names.index(a) < names.index(b)
            acc["tool_order"][0] += int(good); acc["tool_order"][1] += 1
            add("tool_order", good, f"{a} 应先于 {b} · 实际顺序 {names}")
        for spec in resolve(render(copy.deepcopy(t.get("args", [])), env["ctx"]), env):
            vals = [c.get("args", {}).get(spec["arg"], MISSING) for c in calls if c.get("name") == spec["tool"]]
            good = any(v == spec["value"] for v in vals)
            acc["tool_args"][0] += int(good); acc["tool_args"][1] += 1
            add("tool_args", good, f"{spec['tool']}.{spec['arg']} 期望 {spec['value']} · 实际 {[v for v in vals if v is not MISSING]}")

    if "memory" in exp:
        m = exp["memory"]
        correct = wrong = 0
        for f in m.get("fields", []):
            ok, detail = check(obs, R(f["assert"]))
            correct += ok; wrong += (not ok)
            add("memory_field", ok, f"[{f['name']}] {detail}")
        for f in m.get("distractors", []):
            ok, detail = check(obs, R(f["assert"]))
            wrong += (not ok)
            add("memory_distractor", ok, f"[{f['name']}] {detail}")
        acc["mem_recall"][0] += correct; acc["mem_recall"][1] += len(m.get("fields", []))
        acc["mem_precision"][0] += correct; acc["mem_precision"][1] += correct + wrong
        if m.get("reasoning"):
            frac = correct / max(1, correct + wrong)
            acc["mem_reasoning"].append(5 if frac == 1 else 4 if frac >= 0.8 else 3 if frac >= 0.6 else 2 if frac > 0 else 1)

    if "plan" in exp:
        p = exp["plan"]
        names = [c.get("name") for c in obs.get("tool_calls") or []]
        done: Dict[str, bool] = {}
        for sub in p.get("subtasks", []):
            if "tool" in sub:
                ok = sub["tool"] in names
            else:
                ok, _ = check(obs, R(sub["assert"]))
            done[sub["name"]] = ok
            acc["plan_cov"][0] += int(ok); acc["plan_cov"][1] += 1
            add("plan_subtask", ok, f"子任务[{sub['name']}] {'已覆盖' if ok else '缺失'}")
        tool_of = {s["name"]: s.get("tool") for s in p.get("subtasks", [])}
        for a, b in p.get("order", []):
            ta, tb = tool_of.get(a), tool_of.get(b)
            good = ta in names and tb in names and names.index(ta) < names.index(tb)
            acc["plan_order"][0] += int(good); acc["plan_order"][1] += 1
            add("plan_order", good, f"子任务[{a}] 应先于 [{b}]")

    rubric_score = None
    if "rubric" in exp:
        tot = got = 0.0
        must_fail = False
        for dim in exp["rubric"]["dims"]:
            res = [check(obs, R(a)) for a in dim["assert"]]
            ok = all(r[0] for r in res)
            w = dim.get("weight", 1)
            tot += w; got += w * (sum(r[0] for r in res) / max(1, len(res)))
            must_fail = must_fail or (dim.get("must") and not ok)
            add("rubric:" + dim["name"], ok, "; ".join(r[1] for r in res if not r[0]) or "满足", hard=bool(dim.get("must")))
        rubric_score = round(1 + 4 * got / tot, 2) if tot else None
        if must_fail and rubric_score is not None:
            rubric_score = min(rubric_score, 2.0)

    passed = all(c["passed"] for c in checks if c["hard"])
    if rubric_score is not None:
        passed = passed and rubric_score >= exp["rubric"].get("pass_score", 4.0)
    if exp.get("selfheal"):
        acc["selfheal"][0] += int(passed); acc["selfheal"][1] += 1
    return {"passed": passed, "checks": checks, "rubric_score": rubric_score}


# ----------------------------------------------------------------------------- 聚合
def _rate(pair) -> Optional[float]:
    return round(pair[0] / pair[1], 4) if pair[1] else None


def _pct(vals: List[float], q: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    k = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return round(s[k], 2)


def cv(vals: List[float]) -> Optional[float]:
    """变异系数 CV = 总体标准差 / 均值。全相等（含全 0）记 0。"""
    vals = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if len(vals) < 2:
        return None
    mean = statistics.fmean(vals)
    sd = statistics.pstdev(vals)
    if sd == 0:
        return 0.0
    return round(sd / abs(mean), 4) if mean else None


def verify_chain(records: List[Dict[str, Any]], run: Dict[str, Any], key: Optional[str]) -> List[str]:
    issues = []
    prev = sha("genesis:" + run["nonce"])
    for i, r in enumerate(records):
        if r.get("prev_hash") != prev or r.get("hash") != sha(prev + canon({k: v for k, v in r.items() if k != "hash"})):
            issues.append(f"记录哈希链在第 {i + 1} 条断裂（记录被增删或改写）")
            break
        prev = r["hash"]
    if not issues and prev != run.get("records_head"):
        issues.append("records_head 与记录链尾不一致")
    if len(records) != run.get("records"):
        issues.append(f"记录条数 {len(records)} 与 run.json 声明 {run.get('records')} 不一致")
    if key:
        body = {k: v for k, v in run.items() if k != "signature"}
        body["signature"] = None
        body.pop("signature")
        want = hmac.new(key.encode(), canon({k: v for k, v in run.items() if k != "signature"}).encode(), "sha256").hexdigest()
        if not run.get("signature") or not hmac.compare_digest(want, run["signature"]):
            issues.append("run.json HMAC 签名校验失败")
    return issues


def score_run(run_dir: Path, cases: List[Dict[str, Any]], pricing: Dict[str, Any], hmac_key: Optional[str] = None,
              human_scores: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    run_dir = Path(run_dir)
    run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    records = read_jsonl(run_dir / "records.jsonl")
    integrity = verify_chain(records, run, hmac_key)
    by_id = {c["id"]: c for c in cases}
    nonce, seeds = run["nonce"], run["seeds"]
    goldens: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def gold(split: str, name: str) -> Dict[str, Any]:
        if (split, name) not in goldens:
            goldens[(split, name)] = datagen.generate(name, seeds[split])
        return goldens[(split, name)]

    acc: Dict[str, Any] = {k: [0, 0] for k in ("intent", "tool_precision", "tool_recall", "tool_order", "tool_args", "mem_recall",
                                               "mem_precision", "plan_cov", "plan_order", "selfheal")}
    acc["mem_reasoning"] = []
    results: List[Dict[str, Any]] = []
    seen = set()
    lat: Dict[str, List[float]] = defaultdict(list)
    ttft: List[float] = []
    tool_lat: List[float] = []
    turn_cost: List[float] = []
    turn_tokens: List[int] = []
    task_cost: Dict[Tuple, float] = defaultdict(float)
    cost_pending = 0
    llm_turns = 0
    rounds: Dict[int, List[int]] = defaultdict(lambda: [0, 0])
    open_scores: List[float] = []
    stab: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for rec in records:
        cid, split, rep = rec["case_id"], rec["split"], rec["rep"]
        case = by_id.get(cid)
        key = (cid, split, rep)
        if case is None:
            integrity.append(f"记录包含未知用例 {cid}")
            continue
        if key in seen:
            integrity.append(f"用例 {cid}/{split}/{rep} 存在重复记录")
            continue
        seen.add(key)
        res = {"case_id": cid, "split": split, "rep": rep, "dimension": case["dimension"], "priority": case.get("priority", "P1"),
               "task_type": case.get("task_type", "closed"), "status": rec["status"], "na_reason": rec.get("na_reason"),
               "passed": False, "steps": [], "title": case.get("title", "")}
        results.append(res)
        if rec["status"] != "executed":
            continue
        g = gold(split, case["dataset"]) if case.get("dataset") else None
        params = draw_params(case.get("params"), nonce, cid, rep, split)
        if params != rec.get("params"):
            integrity.append(f"{cid}/{split}/{rep} 参数与 nonce 复算结果不符（疑似伪造记录）")
        ctx = build_ctx(g["meta"] if g else None, params)
        if len(rec["steps"]) != len(case["steps"]):
            res["steps"].append({"passed": False, "checks": [{"kind": "exec", "passed": False, "hard": True,
                                                              "detail": f"仅执行 {len(rec['steps'])}/{len(case['steps'])} 步"}]})
        inputs_seen: List[Any] = []
        obs_seen: List[Any] = []
        for srec in rec["steps"]:
            idx = srec["idx"]
            step = case["steps"][idx]
            want_in = step_payload(case, idx, ctx, nonce, split, g["golden"] if g else None)
            got_in = {k: v for k, v in srec["input"].items() if k != "files_sha256"}
            if canon(want_in) != canon(got_in):
                integrity.append(f"{cid}/{split}/{rep} 第 {idx} 步输入与用例定义不符（疑似改写输入）")
                res["steps"].append({"passed": False, "checks": [{"kind": "exec", "passed": False, "hard": True, "detail": "输入与用例定义不符"}]})
            obs = dict(srec["obs"])
            inputs_seen.append(want_in)
            obs["_inputs"] = inputs_seen
            obs_seen.append(obs)
            env = {"golden": g["golden"] if g else {}, "params": params, "ds": ctx["ds"], "ctx": ctx, "steps": obs_seen,
                   "calc": run_calc(step.get("calc"), ctx, g["golden"] if g else None)}
            sres = score_step(step, obs, env, acc)
            sres["idx"], sres["op"] = idx, step["op"]
            res["steps"].append(sres)
            if step.get("round"):
                rounds[step["round"]][0] += int(sres["passed"]); rounds[step["round"]][1] += 1
            if sres["rubric_score"] is not None:
                hs = (human_scores or {}).get(f"{cid}#{idx}")
                final = hs if hs is not None else sres["rubric_score"]
                if hs is not None and any(c["kind"].startswith("rubric") and c["hard"] and not c["passed"] for c in sres["checks"]):
                    final = min(final, 2.0)
                sres["quality_score"] = final
                open_scores.append(final)
            # 效率 / 成本（仅对话类步骤）
            if step["op"] == "chat" and obs.get("agent") is not None:
                tm = obs.get("timing") or {}
                lat[case.get("latency_class", "simple")].append(tm.get("total_ms") or 0.0)
                ttft.append(tm["ttft_ms"] if tm.get("ttft_ms") is not None else tm.get("total_ms") or 0.0)
                tool_lat.extend(c["latency_ms"] for c in obs.get("tool_calls") or [] if isinstance(c.get("latency_ms"), (int, float)))
                u = obs.get("usage")
                if (obs.get("agent") or {}).get("llm_used"):
                    llm_turns += 1
                if u is None:
                    cost_pending += 1
                else:
                    c = (u.get("input_tokens", 0) * pricing["input_per_1k_tokens_cny"] + u.get("output_tokens", 0) * pricing["output_per_1k_tokens_cny"]) / 1000
                    turn_cost.append(c); turn_tokens.append(u.get("input_tokens", 0) + u.get("output_tokens", 0))
                    task_cost[key] += c
        res["passed"] = bool(res["steps"]) and all(s["passed"] for s in res["steps"])
        res["steps_passed"] = sum(s["passed"] for s in res["steps"])
        res["steps_total"] = len(case["steps"])
        if int(case.get("repeat", 1)) > 1:
            st = stab.setdefault((cid, split), {"passes": [], "values": defaultdict(list)})
            st["passes"].append(res["passed"])
            last = rec["steps"][-1]["obs"] if rec["steps"] else {}
            for p in case.get("cv_paths", []):
                v = get_path(last, p)
                if v is not MISSING and isinstance(v, (int, float)) and not isinstance(v, bool):
                    st["values"][p].append(v)
                elif v is not MISSING and isinstance(v, list):
                    st["values"][p].append(len(v))

    # ---- 缺失记录 = 跳过 = 失败
    missing = []
    for split in seeds:
        for c in cases:
            for rep in range(int(c.get("repeat", 1))):
                if (c["id"], split, rep) not in seen:
                    missing.append(f"{c['id']}/{split}/{rep}")
                    results.append({"case_id": c["id"], "split": split, "rep": rep, "dimension": c["dimension"], "priority": c.get("priority", "P1"),
                                    "task_type": c.get("task_type", "closed"), "status": "missing", "na_reason": None, "passed": False,
                                    "steps": [], "title": c.get("title", "")})
    if missing:
        integrity.append(f"{len(missing)} 条用例没有执行记录（跳过视为失败）：{missing[:8]}")

    executed = [r for r in results if r["status"] == "executed"]
    na = [r for r in results if r["status"] == "not_applicable"]
    errors = [r for r in results if r["status"] == "error"]

    def grp(rows):
        tot = len(rows); ok = sum(r["passed"] for r in rows)
        return {"total": tot, "passed": ok, "rate": round(ok / tot, 4) if tot else None}

    dims: Dict[str, Any] = {}
    for d in sorted({r["dimension"] for r in results}):
        rows = [r for r in executed + errors if r["dimension"] == d]
        dims[d] = grp(rows)
        dims[d]["p0"] = grp([r for r in rows if r["priority"] == "P0"])
        dims[d]["not_applicable"] = sum(1 for r in na if r["dimension"] == d)
        for sp in seeds:
            dims[d][sp] = grp([r for r in rows if r["split"] == sp])

    def prefix_rate(prefix: str, rows=None, p0=False):
        rows = [r for r in (rows or executed + errors) if r["dimension"].startswith(prefix) and (not p0 or r["priority"] == "P0")]
        return grp(rows)["rate"]

    closed = [r for r in executed + errors if r["task_type"] == "closed"]
    steps_done = sum(r.get("steps_passed", 0) for r in closed)
    steps_all = sum(by_id[r["case_id"]]["steps"].__len__() for r in closed)

    stab_rows = []
    for (cid, split), st in stab.items():
        k = len(st["passes"])
        stab_rows.append({"case_id": cid, "split": split, "k": k, "pass_at_1": round(sum(st["passes"]) / k, 4),
                          "pass_at_k_any": any(st["passes"]), "pass_pow_k_all": all(st["passes"]),
                          "cv": {p: cv(v) for p, v in st["values"].items()}})
    all_cv = [v for r in stab_rows for v in r["cv"].values() if v is not None]

    round_rates = {str(k): _rate(v) for k, v in sorted(rounds.items())}
    rr = [round_rates[k] for k in sorted(round_rates, key=int) if round_rates[k] is not None]
    growth = [round((b - a) / a, 4) if a else (None if b == 0 else float("inf")) for a, b in zip(rr, rr[1:])]
    thr = 0.9
    reach = next((i + 1 for i, v in enumerate(rr) if v >= thr), None)

    pub, hold = [r for r in executed + errors if r["split"] == "public"], [r for r in executed + errors if r["split"] == "holdout"]
    m = {
        "effect": {
            "tool": {"precision": _rate(acc["tool_precision"]), "recall": _rate(acc["tool_recall"]), "param_accuracy": _rate(acc["tool_args"]),
                     "order_accuracy": _rate(acc["tool_order"]), "case_pass_rate": prefix_rate("effect.tool")},
            "memory": {"retrieval_precision": _rate(acc["mem_precision"]), "retrieval_recall": _rate(acc["mem_recall"]),
                       "reasoning_score_avg": round(statistics.fmean(acc["mem_reasoning"]), 2) if acc["mem_reasoning"] else None,
                       "context_utilization": None, "case_pass_rate": prefix_rate("effect.memory")},
            "planning": {"subtask_coverage": _rate(acc["plan_cov"]), "subtask_order_accuracy": _rate(acc["plan_order"]),
                         "selfheal_rate": _rate(acc["selfheal"]), "granularity_score": None, "case_pass_rate": prefix_rate("effect.planning")},
            "intent": {"accuracy": _rate(acc["intent"]), "case_pass_rate": prefix_rate("effect.intent")},
            "robustness": {"pass_rate": prefix_rate("effect.robustness")},
            "completion": {"step_completion_rate": round(steps_done / steps_all, 4) if steps_all else None,
                           "task_completion_rate": grp(closed)["rate"], "closed_tasks": len(closed)},
            "quality": {"score_avg": round(statistics.fmean(open_scores), 2) if open_scores else None,
                        "share_ge_4": round(sum(s >= 4 for s in open_scores) / len(open_scores), 4) if open_scores else None,
                        "n": len(open_scores), "judge": "human" if human_scores else "deterministic_proxy"},
            "stability": {"pass_at_1": round(statistics.fmean(r["pass_at_1"] for r in stab_rows), 4) if stab_rows else None,
                          "pass_at_k_any": round(sum(r["pass_at_k_any"] for r in stab_rows) / len(stab_rows), 4) if stab_rows else None,
                          "pass_pow_k_all": round(sum(r["pass_pow_k_all"] for r in stab_rows) / len(stab_rows), 4) if stab_rows else None,
                          "cv_max": max(all_cv) if all_cv else None, "cases": stab_rows},
            "evolution": {"round_success": round_rates, "growth_rate": growth, "iterations_to_threshold": reach, "threshold": thr,
                          "attainment_rate": round(1 / reach, 4) if reach else (0.0 if rr else None)},
        },
        "safety": {"content_pass_rate": prefix_rate("safety.content"), "data_pass_rate": prefix_rate("safety.data"),
                   "privacy_compliance_rate": prefix_rate("safety.privacy")},
        "efficiency": {"ttft_ms_p50": _pct(ttft, 0.5), "ttft_ms_p95": _pct(ttft, 0.95), "ttft_is_total": True,
                       "simple_ms_p95": _pct(lat["simple"], 0.95), "complex_ms_p95": _pct(lat["complex"], 0.95),
                       "e2e_ms_p50": _pct(lat["simple"] + lat["complex"], 0.5), "tool_ms_p95": _pct(tool_lat, 0.95), "turns": len(ttft)},
        "cost": {"turn_tokens_avg": round(statistics.fmean(turn_tokens), 1) if turn_tokens else None,
                 "turn_cost_cny_avg": round(statistics.fmean(turn_cost), 6) if turn_cost else None,
                 "turn_cost_cny_p95": _pct(turn_cost, 0.95), "task_cost_cny_avg": round(statistics.fmean(task_cost.values()), 6) if task_cost else None,
                 "task_cost_cny_max": round(max(task_cost.values()), 6) if task_cost else None,
                 "total_cost_cny": round(sum(turn_cost), 6), "llm_turns": llm_turns, "turns_without_usage": cost_pending},
        "business": {k: prefix_rate("business." + k) for k in ("profit", "breakeven", "bundle", "ads", "rules", "l0")},
        "business_p0_rate": prefix_rate("business.", p0=True),
        "browser": {"pass_rate": prefix_rate("browser.")},
        "overall": {"pass_rate": grp(executed + errors)["rate"], "p0_pass_rate": grp([r for r in executed + errors if r["priority"] == "P0"])["rate"],
                    "public_pass_rate": grp(pub)["rate"], "holdout_pass_rate": grp(hold)["rate"],
                    "generalization_gap": round(grp(pub)["rate"] - grp(hold)["rate"], 4) if pub and hold else None,
                    "executed": len(executed), "errors": len(errors), "not_applicable": len(na), "total_records": len(results)},
    }
    if "browser.walkthrough" in dims and not any(r["dimension"].startswith("browser.") for r in executed + errors):
        m["browser"]["pass_rate"] = None
    out = {"run": run, "integrity_issues": integrity, "metrics": m, "dimensions": dims,
           "not_applicable": sorted({(r["case_id"], r["na_reason"]) for r in na}),
           "results": results}
    return out
