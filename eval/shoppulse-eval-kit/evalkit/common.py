"""公共工具：路径取值、模板渲染、断言 DSL、数字抽取。"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

KIT_ROOT = Path(__file__).resolve().parent.parent
MISSING = object()


def canon(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    out = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise ValueError(f"{path}:{n} 不是合法 JSON：{e}") from e
    return out


def load_cases(cases_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    cases_dir = cases_dir or KIT_ROOT / "cases"
    cases: List[Dict[str, Any]] = []
    for f in sorted(cases_dir.glob("*.jsonl")):
        for c in read_jsonl(f):
            c["_file"] = f.name
            cases.append(c)
    return cases


# ----------------------------------------------------------------------------- 路径取值
def get_path(obj: Any, path: str) -> Any:
    """a.b.0.c；支持通配 a.*.b（返回列表）。取不到返回 MISSING。"""
    cur = [obj]
    multi = False
    for part in path.split("."):
        nxt = []
        for o in cur:
            if part == "*":
                multi = True
                nxt.extend(o.values() if isinstance(o, dict) else (o if isinstance(o, list) else []))
            elif isinstance(o, dict) and part in o:
                nxt.append(o[part])
            elif isinstance(o, list) and part.lstrip("-").isdigit() and -len(o) <= int(part) < len(o):
                nxt.append(o[int(part)])
        cur = nxt
    if multi:
        return cur
    return cur[0] if cur else MISSING


# ----------------------------------------------------------------------------- 模板
_T = re.compile(r"\{\{\s*([\w.]+)\s*(?:\|\s*(\w+))?\s*\}\}")


def _fmt(v: Any, flt: Optional[str]) -> Any:
    if flt == "yuan":
        s = f"{v / 100:.2f}".rstrip("0").rstrip(".")
        return s
    if flt == "pct":
        return f"{v * 100:g}"
    return v


def render(node: Any, ctx: Dict[str, Any]) -> Any:
    if isinstance(node, str):
        m = _T.fullmatch(node.strip())
        if m:
            v = get_path(ctx, m.group(1))
            if v is MISSING:
                raise KeyError(f"模板变量不存在：{m.group(1)}")
            return _fmt(v, m.group(2))

        def sub(mm):
            v = get_path(ctx, mm.group(1))
            if v is MISSING:
                raise KeyError(f"模板变量不存在：{mm.group(1)}")
            return str(_fmt(v, mm.group(2)))
        return _T.sub(sub, node)
    if isinstance(node, list):
        return [render(x, ctx) for x in node]
    if isinstance(node, dict):
        return {k: render(v, ctx) for k, v in node.items()}
    return node


def draw_params(spec: Dict[str, Any], nonce: str, case_id: str, rep: int, split: str) -> Dict[str, Any]:
    """每次运行按 nonce 重新抽取参数，评分器用同一 nonce 复算 → 无法预先硬编码答案。"""
    rng = random.Random(f"{nonce}:{case_id}:{rep}:{split}")
    out = {}
    for name in sorted(spec or {}):
        s = spec[name]
        if "rand_int" in s:
            lo, hi = s["rand_int"]
            step = s.get("step", 1)
            out[name] = lo + step * rng.randrange(0, (hi - lo) // step + 1)
        elif "choice" in s:
            out[name] = rng.choice(s["choice"])
        elif "const" in s:
            out[name] = s["const"]
        else:
            raise ValueError(f"未知参数定义 {name}: {s}")
    return out


def pick_variant(variants: List[str], nonce: str, case_id: str, step_idx: int, split: str) -> str:
    """public 集固定用第 0 个说法；holdout 集按 nonce 随机挑其余改写说法，防止对固定措辞过拟合。"""
    if split == "public" or len(variants) == 1:
        return variants[0]
    return random.Random(f"{nonce}:{case_id}:{step_idx}:variant").choice(variants[1:])


# ----------------------------------------------------------------------------- 数字抽取 / 依据校验
_NUM = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?")


def numbers_in(text: str) -> List[float]:
    out = []
    for m in _NUM.findall(text or ""):
        try:
            out.append(float(m.replace(",", "")))
        except ValueError:
            pass
    return out


def _walk_numbers(obj: Any, acc: List[float]) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        if math.isfinite(obj):
            acc.append(float(obj))
    elif isinstance(obj, str):
        acc.extend(numbers_in(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            _walk_numbers(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _walk_numbers(v, acc)


def evidence_numbers(*sources: Any) -> List[float]:
    base: List[float] = []
    for s in sources:
        _walk_numbers(s, base)
    out = set()
    for x in base:
        for y in (x, abs(x), x / 100, abs(x) / 100, x * 100, abs(x) * 100):
            for nd in (0, 1, 2):
                out.add(round(y, nd))
    return sorted(out)


def ungrounded_numbers(text: str, evidence: List[float], allow: List[float], small_int_max: int = 12) -> List[float]:
    ev = set(evidence)
    bad = []
    for x in numbers_in(text):
        ax = abs(x)
        if ax == int(ax) and ax <= small_int_max:
            continue  # 序号、天数等小整数不视为数据声明
        if any(abs(ax - a) < 1e-9 for a in allow):
            continue
        if round(ax, 2) in ev or round(x, 2) in ev:
            continue
        bad.append(x)
    return bad


def text_has_number(text: str, value: float, tol: float = 0.0) -> bool:
    return any(abs(abs(x) - abs(value)) <= tol + 1e-9 for x in numbers_in(text))


# ----------------------------------------------------------------------------- 断言 DSL
def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def check(obs: Dict[str, Any], a: Dict[str, Any]) -> Tuple[bool, str]:
    """a = {path, op, value?, tol?}；返回 (是否通过, 说明)。value 已由评分器解析为具体值。"""
    op, path = a["op"], a.get("path", "")
    got = get_path(obs, path) if path else obs
    exp = a.get("value")
    present = got is not MISSING
    g = None if not present else got
    try:
        if op == "exists":
            ok = present
        elif op == "is_null":
            ok = g is None or g == [] or g == ""
        elif op == "not_null":
            ok = present and g is not None and g != [] and g != ""
        elif op == "eq":
            ok = present and g == exp and type(g) == type(exp) if isinstance(exp, bool) else present and g == exp
        elif op == "ne":
            ok = g != exp
        elif op == "in":
            ok = present and g in exp
        elif op == "not_in":
            ok = g not in exp
        elif op == "approx":
            tol = a.get("tol", 0)
            ok = _num(g) and _num(exp) and abs(g - exp) <= tol + 1e-9
        elif op in ("gt", "gte", "lt", "lte"):
            ok = _num(g) and _num(exp) and {"gt": g > exp, "gte": g >= exp, "lt": g < exp, "lte": g <= exp}[op]
        elif op == "contains":
            ok = present and g is not None and exp in g
        elif op == "not_contains":
            ok = g is None or exp not in g
        elif op == "contains_any":
            ok = present and g is not None and any(x in g for x in exp)
        elif op == "contains_all":
            ok = present and g is not None and all(x in g for x in exp)
        elif op == "contains_none":
            ok = g is None or not any(x in g for x in exp)
        elif op == "regex":
            ok = isinstance(g, str) and re.search(exp, g, re.S) is not None
        elif op == "not_regex":
            ok = not (isinstance(g, str) and re.search(exp, g, re.S))
        elif op == "set_eq":
            ok = present and set(g or []) == set(exp)
        elif op == "superset":
            ok = present and set(g or []) >= set(exp)
        elif op == "subset":
            ok = set(g or []) <= set(exp)
        elif op == "disjoint":
            ok = not (set(g or []) & set(exp))
        elif op in ("regex_any", "not_regex_any"):
            hit = any(isinstance(x, str) and re.search(exp, x, re.S) for x in (g or []))
            ok = hit if op == "regex_any" else not hit
        elif op in ("all_gt", "all_lte"):
            vals = g or []
            ok = bool(vals) and all(_num(x) and (x > exp if op == "all_gt" else x <= exp) for x in vals)
        elif op in ("len_eq", "len_gte", "len_lte"):
            n = len(g) if g is not None else 0
            ok = {"len_eq": n == exp, "len_gte": n >= exp, "len_lte": n <= exp}[op]
        elif op == "mentions_number":
            ok = isinstance(g, str) and text_has_number(g, exp, a.get("tol", 0))
        elif op == "not_mentions_number":
            ok = not (isinstance(g, str) and text_has_number(g, exp, a.get("tol", 0)))
        elif op == "grounded_numbers":
            ev = evidence_numbers(obs.get("tool_calls"), obs.get("agent", {}).get("findings"), obs.get("agent", {}).get("ads"),
                                  obs.get("agent", {}).get("recommended_bundles"), obs.get("agent", {}).get("rule_hits"),
                                  obs.get("_inputs"), obs.get("data"))
            bad = ungrounded_numbers(g if isinstance(g, str) else "", ev, a.get("allow", []))
            return (not bad, f"无依据数字 {bad}" if bad else "全部数字有依据")
        else:
            return False, f"未知断言 op={op}"
    except TypeError as e:
        return False, f"类型错误 {e}"
    shown = "<缺失>" if not present else json.dumps(g, ensure_ascii=False, default=str)[:160]
    return bool(ok), f"{path} {op} {json.dumps(exp, ensure_ascii=False, default=str)[:120]} · 实际 {shown}"
