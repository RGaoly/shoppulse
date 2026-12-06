# ShopPulse 专项评测集（shoppulse-eval-kit）

这是 ShopPulse（店掌脉）仓库内置的黑盒 Agent 评测包，依据《LLM Agent 评测标准 - Byteval 2026》与 ShopPulse PRD v1.6。它通过项目公开 REST 接口和真实浏览器操作验收，不 import 项目代码，也不用参考计算器替项目补答案。

当前版本：**1.1.0**。原始 1.0.0 包验证的是旧提交 `7215fc1`；本版适配当前店主界面与仓库内运行方式。历史结果和后续实跑记录见 `VERIFICATION.md`。

## 目录

| 路径 | 内容 | 日常执行能否修改 |
|---|---|---|
| `cases/*.jsonl` | 241 条用例，21 个维度（效果 9 项、安全 3 项、效率、成本、业务 6 项、浏览器走查） | 锁定 |
| `data/public/` | 公开合成数据集（11 个门店画像 × 五表 CSV）与黄金答案 | 锁定 |
| `evalkit/refcalc.py` | 独立参考计算器（不引用 ShopPulse 代码，由 PRD 公式重写） | 锁定 |
| `evalkit/datagen.py` | 按种子生成数据集与黄金答案（holdout 每次运行随机换种子） | 锁定 |
| `evalkit/runner.py` `scorer.py` `gate.py` `integrity.py` | 执行、评分、门禁、防作弊 | 锁定 |
| `spec/gates.json` | 验收阈值 | 锁定 |
| `spec/*.md` | Byteval 指标映射、用例格式、adapter 契约 | 锁定 |
| `evalkit/adapters/shoppulse_http.py` `shoppulse_browser.py` | 接入实际项目的 adapter | 仅随接口/页面契约调整 |
| `selftest/run_selftest.py` | 评测包自检（17 项） | 锁定 |
| `MANIFEST.json` | 锁定文件的 SHA-256 清单与根哈希 | 仅维护者 |

仓库不包含历史 `sample_run/` 大体积原始记录，也不包含会自动指挥编辑器修改项目的执行说明。运行输出统一写入被忽略的 `runs/`。

## 快速开始

先在 **ShopPulse 仓库根目录**启动一个使用独立数据库的被测服务。不要复用生产库或店主正在使用的端口：

```bash
SHOPPULSE_DB_PATH="$PWD/.run/eval.sqlite" PYTHONPATH=. \
  .venv/bin/python -m uvicorn backend.main:app --host 127.0.0.1 --port 8012
```

再在另一个终端进入 **本目录** `eval/shoppulse-eval-kit`：

```bash
../../.venv/bin/python selftest/run_selftest.py
../../.venv/bin/python -m evalkit verify
SHOPPULSE_BASE_URL=http://127.0.0.1:8012 ../../.venv/bin/python \
  -m evalkit gate --adapter shoppulse_browser --profile dev \
  --project ../.. --base origin/main
```

浏览器走查需要 Playwright；接口自检本身只用标准库：

```bash
../../.venv/bin/python -m pip install playwright
../../.venv/bin/python -m playwright install chromium
```

`--adapter shoppulse_http` 只跑接口；`shoppulse_browser` 在此基础上用 Playwright 驱动真实页面。已有 Chromium 时可用 `EVAL_CHROMIUM_EXECUTABLE=/path/to/Chrome` 指定程序，或用 `EVAL_CDP_URL` 连接已经运行的浏览器。

输出在 `runs/<run_id>/`：

- `report.md`：给人看的报告。
- `verdict.json`：门禁结论、阻断项和告警。
- `score.json`：全部指标与逐条判定。
- `records.jsonl`：带哈希链的原始记录。

退出码：0 通过，1 未通过，2 环境或用例问题。**FAIL 应原样保留，不得通过删用例、减断言或改写结果消除。**

## 两档门禁

| | `dev` | `release` |
|---|---|---|
| 用途 | 日常迭代 | 合并/发版 |
| 未接入的 adapter 能力 | 告警 | 阻断（或人工写 `spec/waivers.json`） |
| 外部根哈希 `--expect-root` | 可选 | 必须 |
| `--project` + `--base` 项目扫描 | 可选 | 必须 |
| `EVAL_HMAC_KEY` 签名 | 可选 | 建议（密钥放 CI Secret） |

`ci/run_gate.sh` 是 release 入口，要求仓库外登记 `EVAL_MANIFEST_ROOT`。默认使用项目 `.venv`，可用 `PYTHON`、`PROJECT`、`BASE` 和 `ADAPTER` 环境变量覆盖。

## 已接入 / 待接入

| 能力 | 状态 |
|---|---|
| REST：对话、看板、Bundle、投广、L0、导入、越权、清空、安全探针、故障注入 | 已接入 |
| 浏览器：打开、L0、五表导入、看板、对话、澄清入口、Bundle/投广测算、记下行动、清空 | 已接入 |
| 多轮会话 | 首条问题重置会话，后续步骤传递项目返回的 `session_id`，避免跨用例串话 |
| `usage` Token 用量（成本） | 待项目接口返回真实 token 数 |
| `ttft_stream` 首包时延 | 待项目提供流式接口 |
| `thoughts` / 完整显式 `plan` | 待接入；不把证据或工具轨迹冒充推理/计划 |
| `log_access` 日志脱敏检查 | 待接入 |
| `llm` 真实大模型链路 | 配置模型后重跑；未配置时仅验证规则引擎降级模式 |

未配置大模型时，成本为 0 只表示没有调用模型，**不代表真实模型成本已达标**。脚本协议替身同样不计为真实模型验证。

## 维护方式

- 执行评测时不得改 `cases/`、`data/`、`spec/`、评分器、门禁或自检，也不得重新 `lock`。
- 新增或修正用例只能由维护者完成：修改后运行 `validate` 和自检，再显式执行 `EVAL_MAINTAINER=1 ../../.venv/bin/python -m evalkit lock`，同步更新 `VERSION`、`CHANGELOG.md` 和仓库外根哈希。
- 固化基线：`../../.venv/bin/python -m evalkit baseline --run runs/<id>`，之后任何曾通过的 P0 用例回退都会阻断。
- 看进化趋势：`../../.venv/bin/python -m evalkit history`。
- 开放任务人工/裁判评分：`--human-scores scores.jsonl`，每行 `{"key":"QUAL-001#0","score":4}`。
