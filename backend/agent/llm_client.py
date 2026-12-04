import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("shoppulse.llm")

ROOT_DIR = Path(__file__).resolve().parents[2]
_ENV_LOADED = False

PROVIDER_PRESETS: Dict[str, Dict[str, str]] = {
    "deepseek": {
        "label": "DeepSeek（推荐）",
        "base_url": "https://api.deepseek.com",
        "default_model": "deepseek-flash",
        "models_hint": "deepseek-flash / deepseek-v4-pro",
    },
    "doubao": {
        "label": "豆包 · 火山方舟",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "default_model": "doubao-1-5-pro-32k-250115",
        "models_hint": "接入点 ID (ep-...) 或模型名",
    },
    "qwen": {
        "label": "通义千问 · 阿里云百炼",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
        "models_hint": "qwen-plus / qwen-max / qwen-turbo",
    },
    "zhipu": {
        "label": "智谱清言 · GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_model": "glm-4-plus",
        "models_hint": "glm-4-plus / glm-4-flash",
    },
    "kimi": {
        "label": "Kimi · 月之暗面",
        "base_url": "https://api.moonshot.cn/v1",
        "default_model": "moonshot-v1-8k",
        "models_hint": "moonshot-v1-8k",
    },
    "custom": {
        "label": "自定义 OpenAI 兼容接口",
        "base_url": "",
        "default_model": "",
        "models_hint": "填写完整 Base URL 与模型 ID",
    },
}

VALID_INTENTS = {
    "revenue_decline",
    "profit_erosion",
    "break_even_check",
    "ads_decision",
    "bundle_or_pricing",
    "inventory_check",
    "clarification_needed",
}

_SECRET_PATTERN = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|Bearer\s+[A-Za-z0-9_\-\.]{6,})", re.IGNORECASE)


def redact_secrets(text: str) -> str:
    if not text:
        return ""
    return _SECRET_PATTERN.sub("[REDACTED]", str(text))


def minimize_text(text: str, limit: int) -> str:
    return _CONTACT_PATTERN.sub("[已脱敏]", redact_secrets(text))[:limit]


def load_dotenv_if_present(env_path: Optional[Path] = None) -> None:
    """Load local .env into os.environ (without overwriting existing env vars)."""
    global _ENV_LOADED
    if _ENV_LOADED and env_path is None:
        return
    target = env_path or (ROOT_DIR / ".env")
    if env_path is None:
        _ENV_LOADED = True
    if not target.exists() or not target.is_file():
        return
    try:
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def normalize_chat_url(base_url: str) -> str:
    cleaned = (base_url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


def _trusted_endpoint(value: str) -> bool:
    try:
        endpoint = urllib.parse.urlsplit(value)
        return bool(endpoint.scheme == "https" and endpoint.hostname and
                    not (endpoint.username or endpoint.password or endpoint.query or endpoint.fragment))
    except ValueError:
        return False


def resolve_llm_config(override: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, str]]:
    """Resolve OpenAI-compatible LLM config from per-request override or local .env / env vars.

    Never logs or persists API keys. Returns None if no API key is configured.
    """
    load_dotenv_if_present()
    cfg = override or {}
    user_key = (cfg.get("api_key") or "").strip()
    if user_key:
        provider = (cfg.get("provider") or "deepseek").strip().lower()
        preset = PROVIDER_PRESETS.get(provider, {})
        base_url = preset.get("base_url", "")
        requested_url = (cfg.get("base_url") or base_url).strip()
        model = (cfg.get("model") or preset.get("default_model", "")).strip()
        if not base_url or normalize_chat_url(requested_url) not in {
            normalize_chat_url(base_url),
            normalize_chat_url(f"{base_url}/v1") if provider == "deepseek" else normalize_chat_url(base_url),
        } or not model:
            return None
        return {"provider": provider, "api_key": user_key, "base_url": requested_url,
                "model": model, "config_source": "session"}

    provider = (os.environ.get("SHOPPULSE_LLM_PROVIDER") or "").strip().lower()
    api_key = ""
    for env_name, prov in (
        ("SHOPPULSE_LLM_API_KEY", provider or "deepseek"),
        ("DEEPSEEK_API_KEY", "deepseek"),
        ("ARK_API_KEY", "doubao"),
        ("DASHSCOPE_API_KEY", "qwen"),
        ("ZHIPU_API_KEY", "zhipu"),
        ("MOONSHOT_API_KEY", "kimi"),
    ):
        if provider and provider != prov:
            continue
        api_key = (os.environ.get(env_name) or "").strip()
        if api_key:
            provider = prov
            break

    if not api_key:
        return None

    if not provider:
        provider = "deepseek"
    preset = PROVIDER_PRESETS.get(provider, PROVIDER_PRESETS["custom"])
    base_url = (os.environ.get("SHOPPULSE_LLM_BASE_URL") or preset["base_url"]).strip().rstrip("/")
    model = (os.environ.get("SHOPPULSE_LLM_MODEL") or preset["default_model"]).strip()

    if not _trusted_endpoint(base_url) or not model:
        return None
    return {
        "provider": provider,
        "api_key": api_key,
        "base_url": base_url,
        "model": model,
        "config_source": "env",
    }


class LLMCallError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        error_source: str,
        request_url: str,
        http_status: Optional[int] = None,
        content_type: Optional[str] = None,
        request_id: Optional[str] = None,
    ):
        super().__init__(redact_secrets(message))
        self.error_source = error_source
        self.request_url = request_url
        self.http_status = http_status
        self.content_type = content_type
        self.request_id = request_id


def _extract_request_id(headers: Any, body_text: str) -> Optional[str]:
    if headers is not None:
        for h in ("x-ds-trace-id", "x-request-id", "x-amzn-requestid", "cf-ray"):
            val = headers.get(h)
            if val:
                return str(val).strip()
    m = re.search(r"request_id:\s*([A-Za-z0-9\-]+)", body_text or "")
    return m.group(1) if m else None


def _is_deepseek_endpoint(cfg: Dict[str, str]) -> bool:
    return cfg.get("provider") == "deepseek" or "deepseek.com" in (cfg.get("base_url") or "").lower()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_chat_completions(
    cfg: Dict[str, str],
    messages: List[Dict[str, Any]],
    *,
    temperature: float = 0.2,
    max_tokens: int = 700,
    timeout: float = 20.0,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    url = normalize_chat_url(cfg["base_url"])
    if not _trusted_endpoint(url):
        raise LLMCallError(
            "模型服务必须使用可信 HTTPS 地址",
            error_source="app_validation",
            request_url=url,
        )

    payload: Dict[str, Any] = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    # DeepSeek V4+ enables thinking mode by default; disable for fast deterministic tool-grounded turns
    if _is_deepseek_endpoint(cfg):
        payload["thinking"] = {"type": "disabled"}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {cfg['api_key']}",
            "User-Agent": "ShopPulse/1.6",
        },
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", 200)
            content_type = resp.headers.get("Content-Type", "")
            raw = resp.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise LLMCallError("模型响应超出限制", error_source="upstream_llm", request_url=url)
            raw = raw.decode("utf-8", errors="replace")
            req_id = _extract_request_id(resp.headers, raw)
            latency_ms = int((time.perf_counter() - t0) * 1000)
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                logger.warning(
                    "llm_non_json_response url=%s status=%s content_type=%s request_id=%s latency_ms=%s",
                    url, status_code, content_type, req_id, latency_ms,
                )
                raise LLMCallError(
                    f"上游返回非 JSON 响应（HTTP {status_code}，Content-Type: {content_type or 'unknown'}）",
                    error_source="proxy_or_network" if "html" in content_type.lower() else "upstream_llm",
                    request_url=url,
                    http_status=status_code,
                    content_type=content_type,
                    request_id=req_id,
                ) from exc
    except urllib.error.HTTPError as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        err_body = ""
        try:
            err_body = exc.read(8192).decode("utf-8", errors="ignore")
        except Exception:
            pass
        req_id = _extract_request_id(exc.headers, err_body)
        err_msg = ""
        is_json_err = False
        try:
            parsed = json.loads(err_body)
            is_json_err = True
            err_obj = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err_obj, dict):
                err_msg = str(err_obj.get("message") or err_obj.get("code") or "")
            elif isinstance(parsed, dict):
                err_msg = str(parsed.get("message") or parsed.get("detail") or "")
        except Exception:
            err_msg = err_body.strip()[:200]
        err_source = "upstream_llm" if is_json_err else ("proxy_or_network" if exc.code in (502, 503, 504) else "upstream_llm")
        safe_msg = minimize_text(err_msg or str(exc.reason), 200).replace(cfg["api_key"], "[REDACTED]")
        logger.warning(
            "llm_http_error source=%s url=%s model=%s status=%s content_type=%s request_id=%s latency_ms=%s error=%s",
            err_source, url, cfg["model"], exc.code, content_type, req_id, latency_ms, safe_msg[:200],
        )
        raise LLMCallError(
            f"HTTP {exc.code}: {safe_msg}",
            error_source=err_source,
            request_url=url,
            http_status=exc.code,
            content_type=content_type,
            request_id=req_id,
        ) from exc
    except LLMCallError:
        raise
    except Exception as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        safe_msg = redact_secrets(f"{type(exc).__name__}: {exc}")
        logger.warning(
            "llm_network_error url=%s model=%s latency_ms=%s error=%s",
            url, cfg["model"], latency_ms, safe_msg[:200],
        )
        raise LLMCallError(
            f"网络或超时异常：{safe_msg}",
            error_source="proxy_or_network",
            request_url=url,
        ) from exc

    if not isinstance(data, dict):
        raise LLMCallError("模型响应格式无效", error_source="upstream_llm", request_url=url)
    choices = data.get("choices") or []
    content = ""
    tool_calls = []
    if choices:
        msg_obj = choices[0].get("message") or {}
        content = (msg_obj.get("content") or "").strip()
        tool_calls = msg_obj.get("tool_calls") or []
    logger.info(
        "llm_ok url=%s model=%s status=%s content_type=%s request_id=%s latency_ms=%s",
        url, data.get("model") or cfg["model"], status_code, content_type, req_id, latency_ms,
    )
    return {
        "content": content,
        "tool_calls": tool_calls,
        "latency_ms": latency_ms,
        "model": data.get("model") or cfg["model"],
        "request_id": req_id,
        "request_url": url,
        "http_status": status_code,
        "content_type": content_type,
    }


def test_llm_connection(override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = resolve_llm_config(override)
    if not cfg:
        return {
            "ok": False,
            "error_source": "app_validation",
            "error": "缺少 API Key、模型名或 Base URL（请在页面填写或在本地 .env 中配置 DEEPSEEK_API_KEY）",
        }
    try:
        res = _post_chat_completions(
            cfg,
            [{"role": "user", "content": "只回复 OK"}],
            temperature=0.0,
            max_tokens=32,
            timeout=15.0,
        )
        return {
            "ok": True,
            "provider": cfg["provider"],
            "model": res["model"],
            "config_source": cfg["config_source"],
            "request_url": res["request_url"],
            "http_status": res["http_status"],
            "content_type": res["content_type"],
            "request_id": res["request_id"],
            "latency_ms": res["latency_ms"],
            "reply": minimize_text(res["content"].replace(cfg["api_key"], "[REDACTED]"), 40),
        }
    except LLMCallError as exc:
        return {
            "ok": False,
            "provider": cfg["provider"],
            "model": cfg["model"],
            "error_source": exc.error_source,
            "request_url": exc.request_url,
            "http_status": exc.http_status,
            "content_type": exc.content_type,
            "request_id": exc.request_id,
            "error": str(exc),
        }
    except Exception as exc:
        return {
            "ok": False,
            "provider": cfg["provider"],
            "model": cfg["model"],
            "error_source": "app_internal",
            "error": redact_secrets(str(exc)),
        }


def classify_intent_with_llm(
    message: str,
    history: Optional[List[Dict[str, str]]],
    cfg: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    """Classify colloquial shop-owner intent into ShopPulse's deterministic routing schema."""
    sys_prompt = (
        "你是 ShopPulse（独立咖啡/茶饮小店 AI 经营助手）的意图路由器。\n"
        "只输出一个严格 JSON 对象，不要 markdown 代码块，不要解释。\n"
        "可选 intent：\n"
        "- clarification_needed：问题非常笼统且未指明具体时间/渠道/指标（如「最近生意不太行，帮我看看」）\n"
        "- revenue_decline：询问某时段销量/营业额下滑原因\n"
        "- profit_erosion：询问单量涨了但不赚钱、补贴/满减侵蚀利润\n"
        "- break_even_check：询问每天卖多少单保本、盈亏平衡\n"
        "- ads_decision：询问投广/巨量本地推/达人/回本单量（sub_intent 填 breakeven_calc / scenario_sim / go_no_go）\n"
        "- bundle_or_pricing：询问组套餐/Bundle/调价/降价/货盘（sub_intent 填 profit / traffic / content）\n"
        "- inventory_check：询问库存/缺货/订货点/备货损耗\n"
        '输出格式：{"intent": "...", "sub_intent": null}'
    )
    msgs: List[Dict[str, str]] = [{"role": "system", "content": sys_prompt}]
    for turn in (history or [])[-4:]:
        role = turn.get("role")
        content = (turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            msgs.append({"role": role, "content": content[:300]})
    msgs.append({"role": "user", "content": message})

    try:
        res = _post_chat_completions(cfg, msgs, temperature=0.0, max_tokens=120, timeout=12.0)
        text = res["content"]
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        parsed = json.loads(text[start : end + 1])
        intent = parsed.get("intent")
        if intent not in VALID_INTENTS:
            return None
        sub = parsed.get("sub_intent")
        if intent == "ads_decision" and sub not in ("breakeven_calc", "scenario_sim", "go_no_go"):
            sub = "go_no_go"
        elif intent == "bundle_or_pricing" and sub not in ("profit", "traffic", "content"):
            sub = "profit"
        elif intent not in ("ads_decision", "bundle_or_pricing"):
            sub = None
        return {"intent": intent, "sub_intent": sub, "latency_ms": res["latency_ms"]}
    except Exception:
        return None


def generate_consultant_reply(
    *,
    message: str,
    history: Optional[List[Dict[str, str]]],
    facts: Dict[str, Any],
    cfg: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    """Turn deterministic tool facts + guardrail decisions into a natural Chinese advisor response."""
    sys_prompt = (
        "你是「店掌脉 ShopPulse」，一位懂独立咖啡/茶饮单店经济模型的实战经营顾问。\n"
        "请严格遵守以下铁律：\n"
        "1. 所有数字、金额、单量、百分比和保本线必须严格来自下方 JSON 事实，绝不编造、篡改或脑补任何数据。\n"
        "2. 严格服从 decision 与 rule_hits：\n"
        "   - 若 decision 为 blocked 或命中 R001/R003/R004/R005/R009/R010，必须明确劝阻/拦截，绝不可推荐投广或放量。\n"
        "   - 若 decision 为 needs_data 或 ops_failed 为 true 或命中 R007，必须说明缺失数据项，绝不可宣称门店履约或库存健康，也不可推荐投流。\n"
        "3. 用店主听得懂的简洁中文回答（120–260 字），结构清晰：先给核心结论，再用 2–3 个关键数字讲清原因，最后给 1–2 个明天就能落地的动作，并在末尾附 1 句自然的追问引导。\n"
        "4. 不要使用 Markdown 标题符号（#）或代码块，直接自然分段输出。"
    )
    msgs: List[Dict[str, str]] = [{"role": "system", "content": sys_prompt}]
    for turn in (history or [])[-6:]:
        role = turn.get("role")
        content = (turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            msgs.append({"role": role, "content": content[:400]})
    user_payload = (
        f"店主问题：{message}\n\n"
        f"确定性工具与规则引擎事实（严禁违背）：\n{json.dumps(facts, ensure_ascii=False)}"
    )
    msgs.append({"role": "user", "content": user_payload})

    res = _post_chat_completions(cfg, msgs, temperature=0.3, max_tokens=600, timeout=22.0)
    text = res["content"]
    if not text:
        return None
    if facts.get("ops_failed") or facts.get("decision") in ("blocked", "needs_data"):
        if any(bad in text for bad in ("门店履约健康", "出杯与库存均健康", "均健康")):
            return None
    return {
        "text": text,
        "latency_ms": res["latency_ms"],
        "model": res["model"],
        "request_id": res.get("request_id"),
    }
