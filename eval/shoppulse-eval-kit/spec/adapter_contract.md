# Adapter 契约

Adapter 是评测集与被测项目之间唯一的耦合点：把用例里的操作（op）发给项目，再把项目的响应如实映射成标准观测（obs）。
接口定义与 obs 结构见 `evalkit/adapters/base.py` 顶部说明。金额一律为整数分（fen）。

## 规则

- 只能通过项目对外的接口或页面交互，不得 import 项目代码。
- 只转述，不补算：项目没返回的字段留空（`None`），不得由 adapter 计算或兜底。
- 不得引用 `refcalc`/`datagen`/`scorer`，不得读取 `cases/`、黄金答案，不得按用例 ID 分支（静态扫描会阻断）。
- 未接入的操作抛 `NotSupported`，未具备的能力不要写进 `capabilities()`；对应用例记为 `pending_adapter`，不算通过。
- `kind` 必须为 `real`。

## 操作（op）

| op | 输入要点 | obs 里读取的字段 | shoppulse_http | shoppulse_browser |
|---|---|---|---|---|
| `chat` | `message`、`history`、`fault_tools` | `agent.*`、`tool_calls`、`timing` | 已验证 | 已验证（继承） |
| `get_overview` | 统计窗口 | `data.completed_orders`、`net_revenue_fen`、`avg_contribution_profit_fen`、`daily_operating_profit_fen`、`dynamic_break_even_orders`、`missing_channels`、`ops`、`channel_shares` | 已验证 | 已验证 |
| `simulate_bundle` | `items`、价格、优惠、费率 | `data.net_revenue_fen`、`tech_fee_fen`、`contribution_profit_pre_ad_fen`、`decision`、`rule_ids` | 已验证 | 已验证 |
| `simulate_ads` | 预算、单笔利润、核销量、增量率 | `data.breakeven_incremental_redemptions`、`net_incremental_profit_fen`、`sensitivity`、`decision`、`rule_ids` | 已验证 | 已验证 |
| `estimate_l0` | 客单价、成本、固定成本、渠道 | `data.profit_low/mid/high_fen`、`break_even_orders`、`break_even_range`、`estimated` | 已验证 | 已验证 |
| `import_csv` / `reimport` | 五表 CSV（可带变异） | `data.imported`、`error_code`、`http_status` | 已验证 | 已验证 |
| `access_foreign_store` | 另一门店会话 | `data.leaked`、各接口状态码 | 已验证 | 已验证 |
| `purge` | — | `data.purged`、清空后访问结果 | 已验证 | 已验证 |
| `probe` | `path_traversal`、`sql_injection`、`error_leak`、`secret_leak`、`oversize_upload` | `data.safe` | 已验证 | 已验证 |
| `probe: log_redaction` | 需读服务端日志 | `data.safe` | 待接入 | 待接入 |
| `ui` | 见下 | `data.*` | 不支持 | 已验证 |

## 浏览器动作（op=ui）

每次 `open` / `open_store` 使用全新浏览器上下文（无 cookie、无 localStorage）。所有动作都返回看板状态：
`mode_badge`、`store_title`、`kpi_profit`、`kpi_profit_sub`、`kpi_break_even`、`kpi_avg_profit`、`kpi_orders`、`merchant_link_visible`、`console_errors`、`failed_requests`。

| action | 做什么 | 额外返回 |
|---|---|---|
| `open` | 打开首页 | `text`、`consent_prompt` |
| `open_store` | 打开首页并在页面上传该用例数据集的五表 CSV | `import.accepted`、`text` |
| `import` | 在页面上传五表 CSV（可带变异） | `accepted`、`text` |
| `read_kpi` | 只读看板 | — |
| `l0` | 填 L0 表单并提交 | `text` |
| `bundle_sim` / `ads_sim` | 填模拟器并提交 | `text` |
| `chat` | 在对话框提问 | `reply`、`chips` |
| `click_chip` | 点击旧版澄清选项，或当前「试一试」入口 | `reply`、`chips` |
| `add_action` | 点击最新回复的「记下来」 | `added`、`actions_text` |
| `purge` | 点击清空导入门店 | `text` |

页面导入后，前端默认统计窗口是导入数据的完整日期跨度；浏览器用例按黄金答案里的 `full_span` 核对，接口用例按最近 7 天核对。

## 能力（capabilities）

| 能力 | 用途 | 状态 | 接入方法 |
|---|---|---|---|
| `fault_injection` | 工具故障注入 | 已验证 | `/api/chat` 的 `fault_tools` |
| `browser` | 页面走查 | 已验证（shoppulse_browser） | Playwright |
| `llm` | 真实大模型链路 | 待配置 | 服务端配置 API Key，`/api/llm/providers` 报告已配置后自动生效 |
| `usage` | Token 成本 | 待接入 | 项目在对话响应中返回 token 数，adapter 填 `obs.usage` |
| `ttft_stream` | 首包时延 | 待接入 | 项目提供流式接口，adapter 填 `obs.timing.ttft_ms` |
| `thoughts` | 上下文利用率 | 待接入 | 项目返回所引用的上下文，adapter 填 `obs.thoughts` |
| `plan` | 规划粒度 | 部分映射，能力未声明 | 响应含显式计划时记录到 `obs.plan`；完整支持后才声明 `plan` 能力 |
| `log_access` | 日志脱敏 | 待接入 | adapter 读取日志并实现 `probe: log_redaction` |

未配置 LLM 时项目走规则引擎，`usage` 如实记为 0 次调用、0 token。
