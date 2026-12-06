"""命令行入口：python -m evalkit <命令>

  gate        一条龙：校验清单 → 运行(public+holdout) → 评分 → 门禁 → 报告（Cursor 只应使用这一条）
  verify      仅校验评测集完整性
  lock        重新生成 MANIFEST.json（仅人工维护评测集时使用）
  validate    校验用例文件格式与引用
  gen-data    生成公开数据集与黄金答案到 data/public
  scan        扫描被测项目（删测试/加 skip/针对评测特判）
  baseline    把某次运行固化为回归基线（仅人工）
  history     查看历次门禁结果（跨版本进化指标）
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import datagen, gate, integrity, scorer
from .common import KIT_ROOT, load_cases
from .runner import PUBLIC_SEED, Runner

ADAPTERS = {
    "shoppulse_http": ("evalkit.adapters.shoppulse_http", "ShopPulseHttpAdapter"),
    "shoppulse_browser": ("evalkit.adapters.shoppulse_browser", "ShopPulseBrowserAdapter"),
}


def make_adapter(name: str):
    if ":" in name:  # 自定义：module.path:ClassName
        mod, cls = name.split(":")
    else:
        mod, cls = ADAPTERS[name]
    return getattr(importlib.import_module(mod), cls)()


def _json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def select(cases: List[Dict[str, Any]], only: Optional[str]) -> List[Dict[str, Any]]:
    return cases


def cmd_gate(a: argparse.Namespace) -> int:
    expect_root = a.expect_root or os.environ.get("EVAL_MANIFEST_ROOT")
    manifest = integrity.verify(KIT_ROOT, expect_root)
    cases = load_cases()
    problems = validate_cases(cases)
    if problems:
        print("用例文件不合法：\n  " + "\n  ".join(problems[:20]))
        return 2
    adapter = make_adapter(a.adapter)
    adapter_issues: List[str] = []
    mod = sys.modules[type(adapter).__module__]
    if getattr(adapter, "kind", "real") == "real":
        adapter_issues = integrity.scan_adapter(Path(mod.__file__))
    desc = adapter.describe()
    if desc.get("reachable") is False:
        print(f"被测服务不可达：{desc.get('target')}，请先启动项目。")
        return 2
    nonce = secrets.token_hex(8)
    holdout = a.holdout_seed if a.holdout_seed is not None else secrets.randbelow(10**9) + 1
    if holdout == PUBLIC_SEED:
        holdout += 1
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + nonce[:6]
    out = Path(a.out or KIT_ROOT / "runs") / run_id
    key = os.environ.get("EVAL_HMAC_KEY")
    print(f"[evalkit] run={run_id} profile={a.profile} adapter={desc.get('name')} cases={len(cases)} holdout_seed={holdout}")
    run = Runner(adapter, out, nonce, holdout, key).run(cases, manifest.get("root"), a.profile)
    human = None
    if a.human_scores:
        human = {r["key"]: r["score"] for r in map(json.loads, Path(a.human_scores).read_text(encoding="utf-8").splitlines()) if r}
    score = scorer.score_run(out, cases, _json(KIT_ROOT / "spec" / "pricing.json"), key, human)
    scan = None
    if a.project:
        scan = integrity.scan_project(Path(a.project), a.base, integrity.fingerprints(cases))
        score["run"]["adapter"]["commit"] = score["run"]["adapter"].get("commit") or scan.get("commit")
    bl_path = KIT_ROOT / "baseline" / "baseline.json"
    baseline = _json(bl_path) if bl_path.exists() else None
    verdict = gate.evaluate(score, _json(KIT_ROOT / "spec" / "gates.json"), a.profile, manifest, _json(KIT_ROOT / "spec" / "waivers.json"),
                            baseline, adapter_issues, scan, selftest=a.selftest)
    (out / "score.json").write_text(json.dumps(score, ensure_ascii=False, indent=1, default=list), encoding="utf-8")
    (out / "verdict.json").write_text(json.dumps(verdict, ensure_ascii=False, indent=1), encoding="utf-8")
    report = gate.render_report(score, verdict, cases)
    (out / "report.md").write_text(report, encoding="utf-8")
    hist = KIT_ROOT / "runs" / "history.jsonl"
    hist.parent.mkdir(exist_ok=True)
    with hist.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"run_id": run_id, "time": verdict["generated_at"], "verdict": verdict["verdict"], "profile": a.profile,
                             "commit": score["run"]["adapter"].get("commit"), "adapter": desc.get("name"),
                             "llm": desc.get("llm_configured"), "pass_rate": score["metrics"]["overall"]["pass_rate"],
                             "p0_pass_rate": score["metrics"]["overall"]["p0_pass_rate"], "blocks": len(verdict["blocks"])},
                            ensure_ascii=False) + "\n")
    ov = score["metrics"]["overall"]
    print(f"[evalkit] {verdict['verdict']} · 通过率 {ov['pass_rate']:.1%} · P0 {ov['p0_pass_rate']:.1%} · 阻断 {len(verdict['blocks'])} · 告警 {len(verdict['warnings'])}")
    for b in verdict["blocks"][:40]:
        print("  ✗ " + b[:260])
    print(f"[evalkit] 报告：{out / 'report.md'}")
    return 0 if verdict["verdict"].endswith("PASS") else 1


_DIMS = ("effect.tool", "effect.memory", "effect.planning", "effect.intent", "effect.robustness", "effect.completion", "effect.quality",
         "effect.stability", "effect.evolution", "safety.content", "safety.data", "safety.privacy", "efficiency", "cost",
         "business.profit", "business.breakeven", "business.bundle", "business.ads", "business.rules", "business.l0", "browser.walkthrough")


def validate_cases(cases: List[Dict[str, Any]]) -> List[str]:
    """静态校验 + 用公开种子把每条用例的模板/期望引用全部解析一遍，保证用例本身可判定。"""
    from .adapters.base import CAPABILITIES, OPS
    from .runner import build_ctx, step_payload
    from .common import draw_params
    bad: List[str] = []
    ids = set()
    cache: Dict[str, Any] = {}
    for c in cases:
        cid = c.get("id", "?")
        where = f"{c.get('_file')}:{cid}"
        if cid in ids:
            bad.append(f"{where} ID 重复")
        ids.add(cid)
        for k in ("id", "title", "dimension", "priority", "task_type", "steps", "byteval"):
            if k not in c:
                bad.append(f"{where} 缺少字段 {k}")
        if c.get("dimension") not in _DIMS:
            bad.append(f"{where} 未知维度 {c.get('dimension')}")
        if c.get("priority") not in ("P0", "P1", "P2") or c.get("task_type") not in ("closed", "open"):
            bad.append(f"{where} priority/task_type 非法")
        if c.get("dataset") and c["dataset"] not in datagen.PROFILES:
            bad.append(f"{where} 未知数据集 {c['dataset']}")
        for cap in c.get("requires", []):
            if cap not in CAPABILITIES:
                bad.append(f"{where} 未知能力 {cap}")
        try:
            g = None
            if c.get("dataset"):
                g = cache.setdefault(c["dataset"], datagen.generate(c["dataset"], PUBLIC_SEED))
            params = draw_params(c.get("params"), "validate", cid, 0, "public")
            ctx = build_ctx(g["meta"] if g else None, params)
            has_expect = False
            for i, s in enumerate(c.get("steps", [])):
                if s.get("op") not in OPS:
                    bad.append(f"{where} 第{i}步未知 op {s.get('op')}")
                if s.get("op") == "chat" and not s.get("variants"):
                    bad.append(f"{where} 第{i}步 chat 缺少 variants")
                step_payload(c, i, ctx, "validate", "public", g["golden"] if g else None)
                env = {"golden": g["golden"] if g else {}, "params": params, "ds": ctx["ds"], "ctx": ctx, "steps": [{"agent": {"snapshot_id": "x"}, "data": {"profit_mid_fen": 1, "break_even_orders": 1}}] * 9,
                       "calc": scorer.run_calc(s.get("calc"), ctx, g["golden"] if g else None)}
                exp = s.get("expect") or {}
                has_expect = has_expect or bool(exp)
                scorer.score_step(s, {"agent": {}, "tool_calls": [], "data": {}}, env,
                                  {k: [0, 0] for k in ("intent", "tool_precision", "tool_recall", "tool_order", "tool_args", "mem_recall",
                                                       "mem_precision", "plan_cov", "plan_order", "selfheal")} | {"mem_reasoning": []})
            if not has_expect:
                bad.append(f"{where} 没有任何期望（空用例恒通过）")
        except Exception as e:
            bad.append(f"{where} 解析失败：{type(e).__name__}: {e}")
    return bad


def cmd_validate(a) -> int:
    cases = load_cases()
    bad = validate_cases(cases)
    by: Dict[str, int] = {}
    for c in cases:
        by[c["dimension"]] = by.get(c["dimension"], 0) + 1
    print(json.dumps({"cases": len(cases), "by_dimension": by, "problems": bad}, ensure_ascii=False, indent=1))
    return 1 if bad else 0


def cmd_verify(a) -> int:
    r = integrity.verify(KIT_ROOT, a.expect_root or os.environ.get("EVAL_MANIFEST_ROOT"))
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0 if r["ok"] else 1


def cmd_lock(a) -> int:
    if os.environ.get("EVAL_MAINTAINER") != "1":
        print("拒绝执行：lock 仅供评测集维护者使用（需显式设置 EVAL_MAINTAINER=1）。执行评测的 Agent 不得重新锁定清单。")
        return 2
    m = integrity.lock(KIT_ROOT)
    print(f"已锁定 {len(m['locked'])} 个文件 · 用例 {m['cases']} 条 · 根哈希 {m['root']}")
    return 0


def cmd_gen(a) -> int:
    idx = datagen.write_all(KIT_ROOT / "data" / "public", PUBLIC_SEED)
    print(f"已生成公开数据集（seed={PUBLIC_SEED}）：{idx['datasets']}")
    return 0


def cmd_scan(a) -> int:
    r = integrity.scan_project(Path(a.project), a.base, integrity.fingerprints(load_cases()))
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0 if r["ok"] else 1


def cmd_baseline(a) -> int:
    if os.environ.get("EVAL_MAINTAINER") != "1":
        print("拒绝执行：baseline 仅供人工维护（EVAL_MAINTAINER=1）。")
        return 2
    score = _json(Path(a.run) / "score.json")
    ok: Dict[str, bool] = {}
    for r in score["results"]:
        if r["split"] == "public" and r["priority"] == "P0":
            ok[r["case_id"]] = ok.get(r["case_id"], True) and r["passed"]
    out = KIT_ROOT / "baseline" / "baseline.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"from_run": str(a.run), "commit": score["run"]["adapter"].get("commit"),
                               "p0_passed": sorted(k for k, v in ok.items() if v)}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"基线已更新：{sum(ok.values())} 条 P0 用例进入回归棘轮")
    return 0


def cmd_history(a) -> int:
    p = KIT_ROOT / "runs" / "history.jsonl"
    rows = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []
    rows = [r for r in rows if not r["verdict"].startswith("SELFTEST")]
    prev = None
    reach = None
    for i, r in enumerate(rows, 1):
        g = None if prev in (None, 0) else round((r["pass_rate"] - prev) / prev, 4)
        if reach is None and r["verdict"] == "PASS":
            reach = i
        print(f"{i:>3} {r['time']} {r['verdict']:<5} commit={str(r.get('commit'))[:8]} 通过率={r['pass_rate']:.1%} P0={r['p0_pass_rate']:.1%} 迭代增长率={g}")
        prev = r["pass_rate"]
    print(f"迭代达标次数：{reach or '尚未达标'} · 达标迭代速率：{round(1 / reach, 4) if reach else 0}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m evalkit", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("gate")
    g.add_argument("--adapter", default="shoppulse_http")
    g.add_argument("--profile", choices=["dev", "release"], default="dev")
    g.add_argument("--project", help="被测项目 git 仓库路径（用于测试/指纹扫描）")
    g.add_argument("--base", help="对比基线 git ref（如 origin/main），检查测试是否被删改/跳过")
    g.add_argument("--expect-root", help="外部登记的 MANIFEST 根哈希")
    g.add_argument("--holdout-seed", type=int)
    g.add_argument("--human-scores", help="人工/裁判模型评分 JSONL：{key:'用例ID#步骤', score:1-5}")
    g.add_argument("--out")
    g.add_argument("--selftest", action="store_true", help=argparse.SUPPRESS)
    g.set_defaults(fn=cmd_gate)
    for name, fn in (("validate", cmd_validate), ("lock", cmd_lock), ("gen-data", cmd_gen), ("history", cmd_history)):
        sub.add_parser(name).set_defaults(fn=fn)
    v = sub.add_parser("verify"); v.add_argument("--expect-root"); v.set_defaults(fn=cmd_verify)
    s = sub.add_parser("scan"); s.add_argument("--project", required=True); s.add_argument("--base"); s.set_defaults(fn=cmd_scan)
    b = sub.add_parser("baseline"); b.add_argument("--run", required=True); b.set_defaults(fn=cmd_baseline)
    a = p.parse_args(argv)
    return a.fn(a)
