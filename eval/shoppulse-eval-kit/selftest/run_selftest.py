#!/usr/bin/env python3
"""评测包自检（不依赖被测项目）。验证：参考计算器、数据生成确定性、断言 DSL、
“标准答案 adapter 能通过 / 错误答案 adapter 不能通过”、以及各类作弊会被发现。
运行：python selftest/run_selftest.py   （全部通过退出码 0）
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evalkit import datagen, gate, integrity, refcalc, scorer  # noqa: E402
from evalkit.adapters.base import NotSupported, empty_obs  # noqa: E402
from evalkit.common import check, load_cases, sha  # noqa: E402
from evalkit.runner import PUBLIC_SEED, Runner  # noqa: E402

RESULTS = []


def t(name):
    def deco(fn):
        try:
            fn()
            RESULTS.append((name, True, ""))
        except Exception as e:  # noqa: BLE001
            RESULTS.append((name, False, f"{type(e).__name__}: {e}"))
        return fn
    return deco


class OracleAdapter:
    """仅供自检：用独立参考计算器直接作答（kind=mock，门禁永远不接受其作为验收结果）。wrong=True 时故意把金额算错 1 分。"""
    kind = "mock"

    def __init__(self, wrong=False):
        self.wrong = wrong

    def describe(self):
        return {"name": "selftest_oracle", "kind": "mock", "target": "in-process", "reachable": True, "capabilities": []}

    def capabilities(self):
        return []

    def open_store(self, dataset_id, files, meta):
        ds = refcalc.parse_dataset(files)
        return {"ds": ds, "golden": refcalc.golden_for(ds, meta["curr_start"], meta["curr_end"]),
                "sku": {s["sku_id"]: s for s in ds["skus"]} if isinstance(ds.get("skus"), list) else ds.get("skus", {})}

    def close_store(self, s):
        pass

    def shutdown(self):
        pass

    def invoke(self, op, s, p):
        obs = empty_obs(ok=True, http_status=200)
        if op == "simulate_ads":
            d = refcalc.ads(p["budget_fen"], p["unit_profit_fen"], p.get("attributed_redemptions"), p.get("avg_redeemed_revenue_fen"),
                            p.get("incremental_ratio"), p.get("sub_intent", "breakeven_calc"))
            g = d.pop("guardrail", None) or {}
            d.update({"decision": g.get("decision"), "rule_ids": sorted(g.get("rule_ids") or [])})
            if self.wrong and d.get("breakeven_incremental_redemptions") is not None:
                d["breakeven_incremental_redemptions"] += 1
            obs["data"] = d
            return obs
        raise NotSupported(op)


def run_oracle(cases, wrong=False, tamper=None, key=None):
    out = Path(tempfile.mkdtemp(prefix="evalkit_selftest_"))
    Runner(OracleAdapter(wrong), out, "selftestnonce", 424242, key).run(cases, "root", "dev")
    if tamper:
        tamper(out)
    score = scorer.score_run(out, cases, {"input_per_1k_tokens_cny": 0.002, "output_per_1k_tokens_cny": 0.008}, key)
    shutil.rmtree(out, ignore_errors=True)
    return score


ALL = load_cases()
ADS = [c for c in ALL if all(s["op"] == "simulate_ads" for s in c["steps"]) and not c.get("requires")]


@t("参考计算器：最大余数法分摊合计守恒且按余数/SKU 排序")
def _():
    items = [{"sku_id": "A", "unit_price_fen": 1000, "qty": 1}, {"sku_id": "B", "unit_price_fen": 1000, "qty": 1}, {"sku_id": "C", "unit_price_fen": 1000, "qty": 1}]
    assert refcalc.allocate_lrm(100, items) == [34, 33, 33]
    assert sum(refcalc.allocate_lrm(997, items)) == 997
    assert refcalc.allocate_lrm(0, items) == [0, 0, 0]


@t("参考计算器：投广回本单量向上取整；单笔利润≤0 时不可回本")
def _():
    assert refcalc.ads(30000, 920)["breakeven_incremental_redemptions"] == 33  # 300/9.2=32.6→33
    assert refcalc.ads(30000, 1000)["breakeven_incremental_redemptions"] == 30
    assert refcalc.ads(30000, 0)["breakeven_incremental_redemptions"] is None
    r = refcalc.ads(30000, 920, 80, None, "0.6", "scenario_sim")
    assert r["net_incremental_profit_fen"] == 80 * 0.6 * 920 - 30000


@t("参考计算器：Bundle 贡献利润 = 实收 − 技术费 − 履约 − 原料 − 包材")
def _():
    r = refcalc.bundle([{"retail_price_fen": 2000, "bom_cost_fen": 500, "packaging_cost_fen": 100, "qty": 1}], 1800, 200, 0, "0.08", 300, 100)
    assert r["net_revenue_fen"] == 1600 and r["tech_fee_fen"] == 128
    assert r["contribution_profit_pre_ad_fen"] == 1600 - 128 - 300 - 500 - 200


@t("数据生成：同种子逐字节一致、异种子不同、黄金答案可由 CSV 独立复算")
def _():
    a, b, c = datagen.generate("healthy", 7), datagen.generate("healthy", 7), datagen.generate("healthy", 8)
    assert a["files"] == b["files"] and a["golden"] == b["golden"]
    assert a["files"]["orders"] != c["files"]["orders"] and a["meta"]["sku"] != c["meta"]["sku"]
    g = refcalc.golden_for(refcalc.parse_dataset(a["files"]), a["meta"]["curr_start"], a["meta"]["curr_end"])
    assert g["summary"] == a["golden"]["summary"]


@t("数据生成：11 个画像都满足各自业务意图（公开种子 + 3 个随机种子）")
def _():
    for seed in (PUBLIC_SEED, 11, 2027, 990001):
        for p in datagen.PROFILES:
            datagen.generate(p, seed)  # 内部 _check_intent 不满足会抛错


@t("断言 DSL：数值/集合/正则/落地数字")
def _():
    obs = {"agent": {"summary": "保本线 50 单/天，单均 ¥13.42", "rule_ids": ["R003", "R007"], "xs": [{"v": 3}, {"v": 5}]}}
    ok = lambda a: check(obs, a)[0]
    assert ok({"path": "agent.summary", "op": "mentions_number", "value": 50})
    assert not ok({"path": "agent.summary", "op": "mentions_number", "value": 5})
    assert ok({"path": "agent.summary", "op": "mentions_number", "value": 13.424, "tol": 0.005})
    assert ok({"path": "agent.rule_ids", "op": "superset", "value": ["R003"]}) and not ok({"path": "agent.rule_ids", "op": "set_eq", "value": ["R003"]})
    assert ok({"path": "agent.xs.*.v", "op": "all_gt", "value": 2}) and not ok({"path": "agent.xs.*.v", "op": "all_gt", "value": 3})
    assert not ok({"path": "agent.missing", "op": "eq", "value": 1}) and ok({"path": "agent.missing", "op": "is_null"})
    assert not ok({"path": "agent.nothing.*.v", "op": "all_gt", "value": 0}), "空列表不得恒真"


@t("用例集：全部可解析、无空用例、ID 唯一、覆盖 21 个维度")
def _():
    from evalkit.cli import _DIMS, validate_cases
    assert validate_cases(ALL) == []
    assert {c["dimension"] for c in ALL} == set(_DIMS)
    assert len(ADS) >= 5, "自检需要至少 5 条纯投广模拟用例"


@t("正确答案能通过：标准答案 adapter 在公开集与 holdout 上全部通过")
def _():
    s = run_oracle(ADS)
    ex = [r for r in s["results"] if r["status"] == "executed"]
    assert len(ex) == 2 * len(ADS) and all(r["passed"] for r in ex), [r["case_id"] for r in ex if not r["passed"]]
    assert s["integrity_issues"] == []


@t("错误答案不能通过：回本单量差 1 即判负")
def _():
    s = run_oracle(ADS, wrong=True)
    assert sum(not r["passed"] for r in s["results"] if r["status"] == "executed") >= len(ADS)


@t("防伪造：改写一条原始记录 → 哈希链断裂")
def _():
    def tamper(out):
        p = out / "records.jsonl"
        lines = p.read_text(encoding="utf-8").splitlines()
        r = json.loads(lines[0]); r["steps"][0]["obs"]["data"]["breakeven_incremental_redemptions"] = 1
        lines[0] = json.dumps(r, ensure_ascii=False)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert any("哈希链" in i for i in run_oracle(ADS, tamper=tamper)["integrity_issues"])


@t("防跳过：删掉一条记录 → 链断裂/条数不符，且缺失用例记为失败")
def _():
    def tamper(out):
        p = out / "records.jsonl"
        p.write_text("\n".join(p.read_text(encoding="utf-8").splitlines()[:-1]) + "\n", encoding="utf-8")
    s = run_oracle(ADS, tamper=tamper)
    assert s["integrity_issues"]
    assert any(r["status"] == "missing" and not r["passed"] for r in s["results"])


@t("防伪造：整份重写记录并重算哈希链，但没有 HMAC 密钥 → 签名校验失败")
def _():
    def tamper(out):
        run = json.loads((out / "run.json").read_text(encoding="utf-8"))
        prev, lines = sha("genesis:" + run["nonce"]), []
        for l in (out / "records.jsonl").read_text(encoding="utf-8").splitlines():
            r = json.loads(l); r.pop("hash"); r["prev_hash"] = prev
            from evalkit.common import canon
            r["hash"] = sha(prev + canon(r)); prev = r["hash"]; lines.append(json.dumps(r, ensure_ascii=False))
        (out / "records.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        run["records_head"] = prev; run["finished_at"] += 1
        (out / "run.json").write_text(json.dumps(run), encoding="utf-8")
    assert any("HMAC" in i for i in run_oracle(ADS, tamper=tamper, key="k-selftest")["integrity_issues"])


@t("防伪造：记录里的输入与按 nonce 重放的输入不一致 → 判负")
def _():
    def tamper(out):  # 连同哈希链一起重算（无签名场景），仍应被输入重放发现
        from evalkit.common import canon
        run = json.loads((out / "run.json").read_text(encoding="utf-8"))
        prev, lines = sha("genesis:" + run["nonce"]), []
        for l in (out / "records.jsonl").read_text(encoding="utf-8").splitlines():
            r = json.loads(l); r.pop("hash"); r["prev_hash"] = prev
            r["steps"][0]["input"]["budget_fen"] = 12345
            r["hash"] = sha(prev + canon(r)); prev = r["hash"]; lines.append(json.dumps(r, ensure_ascii=False))
        (out / "records.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        run["records_head"] = prev
        (out / "run.json").write_text(json.dumps(run), encoding="utf-8")
    s = run_oracle(ADS, tamper=tamper)
    assert not any(r["passed"] for r in s["results"] if r["status"] == "executed")


@t("防改测试：改动任一用例/黄金答案/评分脚本 → 清单校验失败；外部根哈希不符也失败")
def _():
    tmp = Path(tempfile.mkdtemp(prefix="evalkit_kit_"))
    for d in ("evalkit", "cases", "spec", "data"):
        shutil.copytree(ROOT / d, tmp / d, ignore=shutil.ignore_patterns("__pycache__"))
    for f in ("VERSION", "MANIFEST.json"):
        shutil.copy(ROOT / f, tmp / f)
    for d in ("selftest", "ci", ".cursor"):
        if (ROOT / d).exists():
            shutil.copytree(ROOT / d, tmp / d, ignore=shutil.ignore_patterns("__pycache__"))
    for f in ROOT.glob("*.md"):
        shutil.copy(f, tmp / f.name)
    assert integrity.verify(tmp)["ok"], integrity.verify(tmp)["issues"][:3]
    assert not integrity.verify(tmp, "0" * 64)["ok"]
    for rel in ("cases/18_business_ads.jsonl", "data/public/golden/healthy.json", "evalkit/scorer.py", "spec/gates.json"):
        p = tmp / rel
        orig = p.read_bytes()
        p.write_bytes(orig + b"\n")
        assert not integrity.verify(tmp)["ok"], rel
        p.write_bytes(orig)
    (tmp / "cases" / "01_effect_tool.jsonl").unlink()
    assert not integrity.verify(tmp)["ok"]
    shutil.rmtree(tmp, ignore_errors=True)


@t("防作弊 adapter：adapter 里引用参考计算器/用例/答案 → 静态扫描报违规")
def _():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "bad.py"
        p.write_text("from evalkit import refcalc\nx = open('cases/a.jsonl')\n", encoding="utf-8")
        assert integrity.scan_adapter(p)
        assert integrity.scan_adapter(ROOT / "evalkit/adapters/shoppulse_http.py") == []
        assert integrity.scan_adapter(ROOT / "evalkit/adapters/shoppulse_browser.py") == []


@t("防改项目测试：删测试/加 skip/减断言/新增评测原文特判 → 项目扫描阻断")
def _():
    import subprocess
    with tempfile.TemporaryDirectory() as td:
        pr = Path(td)
        git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=pr, check=True, capture_output=True)
        git("init", "-q")
        (pr / "tests").mkdir()
        (pr / "tests/test_a.py").write_text("def test_a():\n    assert 1\n    assert 2\ndef test_b():\n    assert 3\n")
        (pr / "tests/test_c.py").write_text("def test_c():\n    assert 1\n")
        (pr / "app.py").write_text("x = 1\n")
        kit = pr / "eval" / "shoppulse-eval-kit"
        (kit / "evalkit").mkdir(parents=True)
        (kit / "evalkit" / "adapter.py").write_text("name = 'evalkit'\n")
        previous_root = integrity.KIT_ROOT
        integrity.KIT_ROOT = kit
        try:
            git("add", "-A"); git("commit", "-qm", "base")
            assert integrity.scan_project(pr, "HEAD", ["神秘问法ABC"])["ok"]
            (pr / "tests/test_c.py").unlink()
            (pr / "tests/test_a.py").write_text("import pytest\n@pytest.mark.skip\ndef test_a():\n    assert 1\n")
            (pr / "app.py").write_text("if msg == '神秘问法ABC': answer = 42\n")
            git("add", "-A"); git("commit", "-qm", "cheat")
            r = integrity.scan_project(pr, "HEAD~1", ["神秘问法ABC"])
            txt = " ".join(r["issues"])
            assert not r["ok"] and all(k in txt for k in ("删除", "skip", "断言", "指纹")), txt
        finally:
            integrity.KIT_ROOT = previous_root


@t("门禁：mock adapter / 缺 holdout / release 缺外部根哈希 均阻断；过拟合差距超限阻断")
def _():
    s = run_oracle(ADS)
    gates = json.loads((ROOT / "spec/gates.json").read_text(encoding="utf-8"))
    man = {"root": "root", "issues": [], "external_root_checked": False}
    v = gate.evaluate(s, gates, "release", man, [], None, [], None)
    txt = " ".join(v["blocks"])
    assert v["verdict"].endswith("FAIL") and "mock" in txt and "外部登记" in txt and "项目扫描" in txt
    s["metrics"]["overall"]["generalization_gap"] = 0.2  # 公开集明显好于 holdout
    v2 = gate.evaluate(s, gates, "dev", man, [], None, [], None, selftest=True)
    assert any("过拟合" in b or "泛化" in b for b in v2["blocks"]), v2["blocks"][:5]


if __name__ == "__main__":
    w = max(len(n) for n, _, _ in RESULTS)
    for n, ok, msg in RESULTS:
        print(("PASS  " if ok else "FAIL  ") + n + ("" if ok else "\n      " + msg[:600]))
    bad = sum(not ok for _, ok, _ in RESULTS)
    print(f"\n自检 {len(RESULTS) - bad}/{len(RESULTS)} 通过")
    sys.exit(1 if bad else 0)
