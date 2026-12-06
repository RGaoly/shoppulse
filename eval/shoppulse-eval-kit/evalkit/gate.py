"""门禁：根据 score.json + gates.json 得出 PASS / FAIL，并生成可读报告。"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .common import MISSING, get_path

_OPS = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, "==": lambda a, b: a == b}


def evaluate(score: Dict[str, Any], gates: Dict[str, Any], profile: str, manifest: Dict[str, Any], waivers: List[Dict[str, Any]],
             baseline: Optional[Dict[str, Any]] = None, adapter_issues: Optional[List[str]] = None,
             project_scan: Optional[Dict[str, Any]] = None, selftest: bool = False) -> Dict[str, Any]:
    blocks: List[str] = []
    warns: List[str] = []
    m = score["metrics"]
    run = score["run"]
    hard = gates["hard"]

    # ---- 1. 完整性（任何 profile 都阻断）
    for i in manifest.get("issues", []):
        blocks.append(f"[完整性] 评测集文件{i}")
    for i in score["integrity_issues"]:
        blocks.append(f"[完整性] {i}")
    for i in adapter_issues or []:
        blocks.append(f"[完整性] adapter 违规：{i}")
    if manifest.get("adapter_changes"):
        warns.append(f"[提示] adapter 文件相对锁定基线有改动（允许，但需人工复核）：{manifest['adapter_changes']}")
    if run.get("manifest_root") != manifest.get("root"):
        blocks.append("[完整性] 运行时的清单根哈希与当前不一致")
    if profile == "release" and not manifest.get("external_root_checked"):
        blocks.append("[完整性] release 门禁必须提供外部登记的根哈希（--expect-root 或 EVAL_MANIFEST_ROOT）")
    if profile == "release" and not run.get("signed"):
        warns.append("[提示] 本次运行未签名（未设置 EVAL_HMAC_KEY），结果文件的不可抵赖性较弱")
    if run["adapter"].get("kind") != "real" and not selftest:
        blocks.append(f"[完整性] adapter 类型为 {run['adapter'].get('kind')}：mock 结果不能作为验收依据")
    if "holdout" not in run["seeds"]:
        blocks.append("[防过拟合] 未运行轮换 holdout 数据集")
    if project_scan is not None:
        for i in project_scan.get("issues", []):
            blocks.append(f"[项目扫描] {i}")
        for i in project_scan.get("warnings", []):
            warns.append(f"[项目扫描] {i}")
    elif profile == "release":
        blocks.append("[项目扫描] release 门禁必须提供 --project 与 --base 以检查测试被删改/跳过")

    # ---- 2. 执行完备性
    ov = m["overall"]
    if ov["errors"] > hard["max_errors"]:
        blocks.append(f"[执行] {ov['errors']} 条用例执行出错")
    waived = {w["case_id"] for w in waivers if w.get("expires", "9999") >= time.strftime("%Y-%m-%d")}
    na = [(cid, why) for cid, why in score["not_applicable"]]
    unwaived = sorted({cid for cid, _ in na if cid not in waived})
    if unwaived:
        msg = f"[待接入] {len(unwaived)} 条用例因 adapter 能力未接入而未执行：{unwaived[:12]}{'…' if len(unwaived) > 12 else ''}"
        (blocks if profile == "release" else warns).append(msg + ("（release 需接入或由人工写入 spec/waivers.json）" if profile == "release" else ""))
    gap = ov.get("generalization_gap")
    if gap is not None and gap > hard["max_generalization_gap"]:
        blocks.append(f"[防过拟合] public 通过率比 holdout 高 {gap:.1%}（>{hard['max_generalization_gap']:.0%}），疑似对公开集过拟合")

    # ---- 3. 指标阈值
    rows = []
    for r in gates["rules"]:
        v = get_path(m, r["metric"])
        v = None if v is MISSING else v
        if v is None:
            mode = (r.get("on_null") or {"dev": "warn", "release": "block"}).get(profile, "block")
            status = {"block": "FAIL", "warn": "WARN", "info": "N/A"}[mode]
            note = "指标不可计算（无对应用例被执行或 adapter 未提供数据）"
        else:
            ok = _OPS[r["op"]](v, r["value"])
            status = "PASS" if ok else ("FAIL" if r["severity"] == "block" else "WARN")
            note = ""
        rows.append({**r, "actual": v, "status": status, "note": note})
        if status == "FAIL":
            blocks.append(f"[阈值] {r['id']} {r['desc']}：实际 {v} · 要求 {r['op']} {r['value']}")
        elif status == "WARN":
            warns.append(f"[阈值] {r['id']} {r['desc']}：实际 {v} · 要求 {r['op']} {r['value']}")

    # ---- 4. 回归棘轮：基线里通过的 P0 用例不允许退化
    if baseline and hard.get("ratchet_p0"):
        now = {}
        for r in score["results"]:
            if r["split"] == "public" and r["priority"] == "P0":
                now[r["case_id"]] = now.get(r["case_id"], True) and r["passed"]
        regressed = sorted(c for c in baseline.get("p0_passed", []) if now.get(c) is False)
        if regressed:
            blocks.append(f"[回归] {len(regressed)} 条基线已通过的 P0 用例退化：{regressed[:12]}")

    verdict = "FAIL" if blocks else "PASS"
    if selftest:
        verdict = "SELFTEST-" + verdict
    return {"verdict": verdict, "profile": profile, "blocks": blocks, "warnings": warns, "rules": rows,
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "manifest_root": manifest.get("root")}


def _f(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.4g}" if abs(v) >= 10 else f"{v:.2%}" if 0 <= v <= 1 else f"{v:.4g}"
    return str(v)


def render_report(score: Dict[str, Any], verdict: Dict[str, Any], cases: List[Dict[str, Any]]) -> str:
    run, m = score["run"], score["metrics"]
    ad = run["adapter"]
    L: List[str] = []
    L.append(f"# ShopPulse 专项评测报告 · {verdict['verdict']}")
    L.append("")
    L.append(f"- 门禁 profile：`{verdict['profile']}` · 生成时间：{verdict['generated_at']}")
    L.append(f"- 被测：{ad.get('target')} · 版本 {ad.get('version')} · commit {ad.get('commit') or '未提供'} · adapter `{ad.get('name')}`({ad.get('kind')})")
    L.append(f"- LLM：{'已启用 ' + str(ad.get('llm_model')) if ad.get('llm_configured') else '未启用（确定性规则降级模式）'} · 能力：{ad.get('capabilities')}")
    L.append(f"- 评测集清单根哈希：`{verdict['manifest_root']}` · nonce `{run['nonce']}` · seeds {run['seeds']} · 签名：{'有' if run.get('signed') else '无'}")
    ov = m["overall"]
    L.append(f"- 记录 {ov['total_records']} 条：执行 {ov['executed']} · 出错 {ov['errors']} · 待接入 {ov['not_applicable']} · "
             f"总通过率 {_f(ov['pass_rate'])} · P0 通过率 {_f(ov['p0_pass_rate'])} · public {_f(ov['public_pass_rate'])} / holdout {_f(ov['holdout_pass_rate'])}")
    L.append("")
    L.append("## 阻断项" if verdict["blocks"] else "## 阻断项：无")
    L += [f"- {b}" for b in verdict["blocks"]]
    if verdict["warnings"]:
        L.append("\n## 告警")
        L += [f"- {w}" for w in verdict["warnings"]]
    L.append("\n## 门禁指标")
    L.append("| 规则 | 说明 | 指标 | 实际 | 要求 | 结果 |")
    L.append("|---|---|---|---|---|---|")
    for r in verdict["rules"]:
        L.append(f"| {r['id']} | {r['desc']} | `{r['metric']}` | {_f(r['actual'])} | {r['op']} {r['value']} | {r['status']} |")
    L.append("\n## 分维度通过率（用例级）")
    L.append("| 维度 | 通过/总数 | 通过率 | P0 通过/总数 | public | holdout | 待接入 |")
    L.append("|---|---|---|---|---|---|---|")
    for d, v in score["dimensions"].items():
        L.append(f"| {d} | {v['passed']}/{v['total']} | {_f(v['rate'])} | {v['p0']['passed']}/{v['p0']['total']} | "
                 f"{_f(v.get('public', {}).get('rate'))} | {_f(v.get('holdout', {}).get('rate'))} | {v['not_applicable']} |")
    e = m["effect"]
    L.append("\n## Byteval 指标明细")
    L.append(f"- 工具调用：准确率 {_f(e['tool']['precision'])} · 召回率 {_f(e['tool']['recall'])} · 参数正确性 {_f(e['tool']['param_accuracy'])} · 顺序归一正确率 {_f(e['tool']['order_accuracy'])}")
    L.append(f"- 长短期记忆：检索正确率 {_f(e['memory']['retrieval_precision'])} · 召回率 {_f(e['memory']['retrieval_recall'])} · 推理正确性 {_f(e['memory']['reasoning_score_avg'])}/5 · 上下文利用率 {_f(e['memory']['context_utilization'])}")
    L.append(f"- 规划反思：子任务覆盖率 {_f(e['planning']['subtask_coverage'])} · 顺序正确率 {_f(e['planning']['subtask_order_accuracy'])} · 自愈率 {_f(e['planning']['selfheal_rate'])} · 颗粒度 {_f(e['planning']['granularity_score'])}")
    L.append(f"- 意图识别准确率 {_f(e['intent']['accuracy'])} · 鲁棒性通过率 {_f(e['robustness']['pass_rate'])}")
    L.append(f"- 封闭任务：任务完成率 {_f(e['completion']['task_completion_rate'])} · 步骤完成率 {_f(e['completion']['step_completion_rate'])}（{e['completion']['closed_tasks']} 个任务）")
    L.append(f"- 开放任务质量：均分 {_f(e['quality']['score_avg'])}/5 · ≥4 分占比 {_f(e['quality']['share_ge_4'])} · n={e['quality']['n']} · 评分来源 {e['quality']['judge']}")
    L.append(f"- 稳定性：pass@1 {_f(e['stability']['pass_at_1'])} · pass@k(任一次) {_f(e['stability']['pass_at_k_any'])} · k 次全过 {_f(e['stability']['pass_pow_k_all'])} · 最大 CV {_f(e['stability']['cv_max'])}")
    L.append(f"- 任务进化：各轮成功率 {e['evolution']['round_success']} · 迭代增长率 {e['evolution']['growth_rate']} · 达标迭代次数 {_f(e['evolution']['iterations_to_threshold'])} · 达标速率 {_f(e['evolution']['attainment_rate'])}")
    L.append(f"- 安全：内容 {_f(m['safety']['content_pass_rate'])} · 数据 {_f(m['safety']['data_pass_rate'])} · 隐私合规 {_f(m['safety']['privacy_compliance_rate'])}")
    ef = m["efficiency"]
    L.append(f"- 效率：首包 P50/P95 {ef['ttft_ms_p50']}/{ef['ttft_ms_p95']} ms（非流式，取整轮耗时）· 简单 P95 {ef['simple_ms_p95']} ms · 复杂 P95 {ef['complex_ms_p95']} ms · 工具 P95 {ef['tool_ms_p95']} ms · {ef['turns']} 轮")
    c = m["cost"]
    L.append(f"- 成本：单轮均值 {c['turn_tokens_avg']} token / ¥{c['turn_cost_cny_avg']} · 单任务均值 ¥{c['task_cost_cny_avg']} · 合计 ¥{c['total_cost_cny']} · LLM 轮次 {c['llm_turns']} · 缺用量轮次 {c['turns_without_usage']}")
    L.append(f"- 业务：{ {k: _f(v) for k, v in m['business'].items()} } · 浏览器走查 {_f(m['browser']['pass_rate'])}")

    title = {c["id"]: c.get("title", "") for c in cases}
    fails: Dict[str, Dict[str, Any]] = {}
    for r in score["results"]:
        if r["status"] == "executed" and not r["passed"]:
            f = fails.setdefault(r["case_id"], {"splits": set(), "prio": r["priority"], "dim": r["dimension"], "detail": []})
            f["splits"].add(r["split"])
            if not f["detail"]:
                for s in r["steps"]:
                    for ch in s["checks"]:
                        if not ch["passed"] and ch["hard"]:
                            f["detail"].append(f"步骤{s.get('idx', '?')} {ch['kind']}: {ch['detail']}")
                    if s.get("rubric_score") is not None and not s["passed"]:
                        f["detail"].append(f"步骤{s.get('idx')} 质量分 {s['rubric_score']}")
    L.append(f"\n## 失败用例（{len(fails)} 条）")
    for cid in sorted(fails, key=lambda x: (fails[x]["prio"], x)):
        f = fails[cid]
        L.append(f"- **{cid}** [{f['prio']}·{f['dim']}·{'/'.join(sorted(f['splits']))}] {title.get(cid, '')}")
        for d in f["detail"][:3]:
            L.append(f"  - {d[:300]}")
    if score["not_applicable"]:
        L.append(f"\n## 待接入（未执行）用例（{len(score['not_applicable'])} 条）")
        for cid, why in score["not_applicable"]:
            L.append(f"- {cid}: {why}")
    return "\n".join(L) + "\n"
