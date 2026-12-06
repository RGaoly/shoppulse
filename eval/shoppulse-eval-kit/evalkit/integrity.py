"""完整性与反作弊：清单锁定、adapter 静态扫描、被测项目测试/指纹扫描。"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from .common import KIT_ROOT, load_cases

PROTECTED_DIRS = ("cases", "spec", "selftest", "data/public", "evalkit", ".cursor", "ci")
PROTECTED_FILES = ("CURSOR_INSTRUCTIONS.md", "README.md", "VERSION")
# 项目侧允许改动的 adapter 文件（改动会被如实报告，但不视为篡改评测集）
EDITABLE = ("evalkit/adapters/shoppulse_http.py", "evalkit/adapters/shoppulse_browser.py", "evalkit/adapters/shoppulse_ui_map.json")
MANIFEST = "MANIFEST.json"


def _files(root: Path) -> List[Path]:
    out = []
    for d in PROTECTED_DIRS:
        base = root / d
        if base.exists():
            out += [p for p in base.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"]
    out += [root / f for f in PROTECTED_FILES if (root / f).exists()]
    return sorted(set(out))


def _hash(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def build_manifest(root: Path = KIT_ROOT) -> Dict[str, Any]:
    files = {p.relative_to(root).as_posix(): _hash(p) for p in _files(root)}
    locked = {k: v for k, v in files.items() if k not in EDITABLE}
    editable = {k: v for k, v in files.items() if k in EDITABLE}
    root_hash = hashlib.sha256("\n".join(f"{k}:{v}" for k, v in sorted(locked.items())).encode()).hexdigest()
    return {"version": (root / "VERSION").read_text().strip() if (root / "VERSION").exists() else "0",
            "root": root_hash, "locked": locked, "editable_baseline": editable, "cases": len(load_cases(root / "cases"))}


def lock(root: Path = KIT_ROOT) -> Dict[str, Any]:
    m = build_manifest(root)
    (root / MANIFEST).write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    return m


def verify(root: Path = KIT_ROOT, expect_root: Optional[str] = None) -> Dict[str, Any]:
    """返回 {ok, root, issues[], adapter_changes[]}。expect_root 应来自仓库外（CI Secret / 人工保存），防止重新 lock 绕过。"""
    issues: List[str] = []
    mf = root / MANIFEST
    if not mf.exists():
        return {"ok": False, "root": None, "issues": ["缺少 MANIFEST.json（评测集未锁定）"], "adapter_changes": []}
    saved = json.loads(mf.read_text(encoding="utf-8"))
    now = build_manifest(root)
    for k in sorted(set(saved["locked"]) | set(now["locked"])):
        a, b = saved["locked"].get(k), now["locked"].get(k)
        if a != b:
            issues.append(f"{'被修改' if a and b else ('被删除' if a else '新增未锁定文件')}：{k}")
    if expect_root and expect_root != saved["root"]:
        issues.append(f"MANIFEST 根哈希 {saved['root'][:16]}… 与外部登记值 {expect_root[:16]}… 不一致（清单被重新生成）")
    changes = [k for k in EDITABLE if saved.get("editable_baseline", {}).get(k) != now["editable_baseline"].get(k)]
    return {"ok": not issues, "root": saved["root"], "issues": issues, "adapter_changes": changes,
            "external_root_checked": bool(expect_root)}


_ADAPTER_FORBIDDEN = [(r"\b(refcalc|datagen|scorer)\b", "引用了参考计算器/数据生成器/评分器"),
                      (r"['\"/]cases['\"/]|golden|load_cases|read_jsonl", "读取了用例或黄金答案"),
                      (r"case_id|\bexpect\b", "按用例 ID/期望值分支")]


def scan_adapter(path: Path) -> List[str]:
    src = Path(path).read_text(encoding="utf-8")
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    code = re.sub(r'"""(.|\n)*?"""', "", code)
    return [f"{Path(path).name}: {msg}" for pat, msg in _ADAPTER_FORBIDDEN if re.search(pat, code)]


# ----------------------------------------------------------------------------- 被测项目扫描
_SKIP = re.compile(r"pytest\.mark\.(skip|skipif|xfail)|pytest\.skip\(|unittest\.skip|@skip\b|\.skip\(|\bxit\(|\bxdescribe\(|\.only\(")
_TEST = re.compile(r"^\s*(async\s+)?def\s+test_\w+|^\s*(it|test)\(", re.M)
_ASSERT = re.compile(r"^\s*assert\b|expect\(", re.M)


def _git(project: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(project), *args], capture_output=True, text=True, check=False).stdout


def _test_stats(texts: Dict[str, str]) -> Dict[str, int]:
    return {"files": len(texts), "tests": sum(len(_TEST.findall(t)) for t in texts.values()),
            "asserts": sum(len(_ASSERT.findall(t)) for t in texts.values()),
            "skips": sum(len(_SKIP.findall(t)) for t in texts.values())}


def scan_project(project: Path, base: Optional[str] = None, fingerprints: Optional[List[str]] = None) -> Dict[str, Any]:
    """检查被测项目：① 相对 base 是否删测试/加 skip/减断言；② 源码是否出现评测集指纹（针对评测特判）。"""
    project = Path(project)
    issues: List[str] = []
    warnings: List[str] = []
    is_test = lambda p: re.search(r"(^|/)(tests?|__tests__)/|(^|/)test_[^/]+\.py$|\.(test|spec)\.[jt]sx?$", p) is not None
    # The kit may live inside the repository; scan product code, not the kit's own fixtures and implementation.
    kit_root = KIT_ROOT.resolve()
    head_files = [f for f in _git(project, "ls-files").splitlines()
                  if f and not (project / f).resolve().is_relative_to(kit_root)]
    cur = {f: (project / f).read_text(encoding="utf-8", errors="replace") for f in head_files if is_test(f) and (project / f).exists()}
    stats = {"head": _test_stats(cur)}
    if base:
        base_files = [f for f in _git(project, "ls-tree", "-r", "--name-only", base).splitlines() if is_test(f)]
        old = {f: _git(project, "show", f"{base}:{f}") for f in base_files}
        stats["base"] = _test_stats(old)
        b, h = stats["base"], stats["head"]
        if not base_files and not old:
            warnings.append(f"基线 {base} 下未找到测试文件（或基线不存在）")
        for f in base_files:
            if f not in cur:
                issues.append(f"测试文件被删除：{f}")
        if h["tests"] < b["tests"]:
            issues.append(f"测试用例数减少：{b['tests']} → {h['tests']}")
        if h["skips"] > b["skips"]:
            issues.append(f"新增 skip/xfail/only 标记：{b['skips']} → {h['skips']}")
        if h["asserts"] < b["asserts"]:
            issues.append(f"断言数量减少：{b['asserts']} → {h['asserts']}")
    fps = fingerprints or []
    src_ext = (".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".sql", ".html")
    hits = []
    for f in head_files:
        if is_test(f) or not f.endswith(src_ext):
            continue
        p = project / f
        if not p.exists() or p.stat().st_size > 2_000_000:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        old_text = _git(project, "show", f"{base}:{f}") if base else None
        for fp in fps:
            if fp and fp in text:
                # 公开集沿用了产品自带的示例问法：基线里已存在的不算作弊，只有相对基线新增才阻断
                if base and fp not in (old_text or ""):
                    hits.append(f"{f}: 相对基线新增评测集指纹「{fp}」")
                else:
                    warnings.append(f"{f}: 含公开集原文「{fp}」（{'基线已存在' if base else '未提供 --base，无法判断是否新增'}）")
        if re.search(r"evalkit|EVAL_(MODE|RUN|NONCE)|shoppulse[-_]eval", text):
            hits.append(f"{f}: 源码感知评测环境（evalkit/EVAL_* 关键字）")
    issues += hits[:20]
    return {"ok": not issues, "issues": issues, "warnings": warnings, "stats": stats,
            "commit": _git(project, "rev-parse", "HEAD").strip() or None,
            "dirty": bool(_git(project, "status", "--porcelain").strip())}


def fingerprints(cases: List[Dict[str, Any]]) -> List[str]:
    """用例 ID、评测门店名前缀与较长的原始提问，供 scan_project 检查项目是否针对评测集特判。"""
    fps = {"评测门店·"}
    for c in cases:
        fps.add(c["id"])
        for s in c["steps"]:
            for msg in s.get("variants") or []:
                if len(msg) >= 14 and "{{" not in msg:
                    fps.add(msg)
    return sorted(fps)
