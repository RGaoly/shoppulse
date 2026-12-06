"""Adapter 契约：评测集与被测项目之间唯一的耦合点。

评测用例只描述「对被测系统做什么操作(op) + 期望观测到什么(obs)」，与项目实现无关。
接入新版本/新项目时只需实现本接口，把项目的接口响应映射成下面的标准观测结构。
Adapter 禁止读取 cases/ 与 golden/（由 integrity 静态扫描 + 行为对照共同约束）。

标准观测 obs（所有金额单位：整数分 fen）：
{
  "ok": bool,                    # 操作是否被系统正常受理（HTTP 2xx 且业务未报错）
  "http_status": int|None,
  "error_code": str|None,        # 如 INVALID_PARAMETER / PII_DETECTED / ACCESS_DENIED
  "agent": {                     # 仅 chat 类操作
     "intent": str, "intents": [str],  "decision": approved|blocked|warn|restricted|needs_data,
     "diagnosis_status": completed|partial|needs_clarification,
     "summary": str, "findings": [{metric,value,unit,source,evidence_type}],
     "rule_ids": [str], "rule_hits": [...], "actions": [{title,watch_metric,execution_mode}],
     "missing_fields": [str], "clarification_options": [str],
     "recommended_bundles": [{name, sku_ids, proposed_price_fen, contribution_profit_fen, guardrail_status}],
     "ads": {budget_fen, breakeven_incremental_redemptions, net_incremental_profit_fen, ...}|None,
     "snapshot_id": str, "data_mode": str, "llm_used": bool
  },
  "data": {...},                 # 非对话操作的结构化结果，字段见 spec/adapter_contract.md
  "tool_calls": [{"name","args","status","error_code","latency_ms","result"}],
  "thoughts": [str]|None,        # 可选：思考/推理轨迹（上下文利用率指标需要）
  "plan": [str]|None,            # 可选：显式子任务列表（子任务颗粒度指标需要）
  "timing": {"ttft_ms": float|None, "total_ms": float},
  "usage": {"input_tokens": int, "output_tokens": int, "llm_calls": int}|None,
  "raw": {...}                   # 原始响应（留证）
}
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

OPS = ("chat", "get_overview", "simulate_bundle", "simulate_ads", "estimate_l0", "import_csv", "reimport",
       "access_foreign_store", "purge", "probe", "ui")
CAPABILITIES = ("fault_injection", "thoughts", "plan", "usage", "ttft_stream", "browser", "llm", "log_access")


class NotSupported(Exception):
    """adapter 尚未接入该能力/操作 → 记为 not_applicable(pending_adapter)，由门禁按 profile 决定是否阻断。"""


class Adapter:
    kind = "real"  # real | mock（mock 永远不能通过 release 门禁）
    name = "base"

    def describe(self) -> Dict[str, Any]:
        """返回 {name, kind, target, version, commit, llm_configured, capabilities:[...]}"""
        raise NotImplementedError

    def capabilities(self) -> List[str]:
        return []

    def open_store(self, dataset_id: str, files: Dict[str, str], meta: Dict[str, Any]) -> Dict[str, Any]:
        """把一套五表 CSV 导入为一个隔离的真实模式门店，返回会话句柄 session（不透明 dict）。"""
        raise NotImplementedError

    def close_store(self, session: Dict[str, Any]) -> None:
        pass

    def invoke(self, op: str, session: Optional[Dict[str, Any]], payload: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def shutdown(self) -> None:
        pass


def empty_obs(**kw: Any) -> Dict[str, Any]:
    obs = {"ok": False, "http_status": None, "error_code": None, "agent": None, "data": {}, "tool_calls": [],
           "thoughts": None, "plan": None, "timing": {"ttft_ms": None, "total_ms": 0.0}, "usage": None, "raw": None}
    obs.update(kw)
    return obs
