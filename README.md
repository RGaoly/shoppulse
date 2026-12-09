# ShopPulse（店掌脉）v1.7

独立咖啡 / 茶饮小店的本地经营决策 Agent。店主用自然语言提出问题或目标，Agent 读取本店已授权的账本、档案和文档，调用确定性工具算出利润、保本和缺口，再给出待确认方案。确认之前不改价、不发券、不投放。

本机运行，默认只监听 `127.0.0.1`。支持 macOS（Apple Silicon / Intel）和 Linux，不依赖公网隧道。产品版本是 **v1.7**（`/api/health` 返回 `1.7.0`）。利润、分摊和规则仍按 PRD v1.6 的财务口径计算，v1.7 增加的是原生工具编排、经营决策闭环和评测体系。

---

## 1. Agent 架构

一次店主提问由 `run_agent_turn` 接住：

1. 已配置模型时进入 `planner.run_planned_turn`。模型只能通过原生函数调用工具，不能直接交一段自由文本当结论。
2. 没有 Key 时进入标明「离线确定性模式」的规则路径。页面不会把规则结果写成模型已经判断过。
3. 模型请求失败、证据校验失败或规划超出上限时，本轮不采纳模型结论。连不上模型时告诉店主检查网络；资料还在，也没有改价、发券或投放。

规划循环有硬上限：最多 8 轮、12 次工具调用、60 秒。每一轮都是模型选择工具、读到结果、再决定下一步，最后必须调用 `finish_turn`。结论里的数字只能引用工具返回的证据键（`[[e1.字段]]`）。店主本轮原话里的目标、预算和时段只能引用 `e0.*`，类型是店主陈述，不能当成流水或已确认成本。财务事实没有对应工具结果时，校验拒绝该句，而不是把上限调大。

会话按门店、会话所有者和数据来源隔离。沙盒、估算和商户账本互不回退。服务端 Key 只发往配置好的 HTTPS 地址和模型，禁止重定向；浏览器里临时填写的 Key 留在当前标签页，不能改服务端地址。

```text
店主原话
  → orchestrator.run_agent_turn
      → 有模型：planner（原生工具循环，证据校验后才发布）
      → 无模型：离线确定性诊断（明确标注）
  → SQLite 会话 / 参数修订 / 目标版本 / 实验记录
```

## 2. 原生工具调用

工具契约在 `backend/agent/tool_registry.py`。模型看到的是 JSON Schema；真正的金额用整数分在 `backend/core/` 里计算。

| 工具 | 作用 |
|---|---|
| `get_store_sales_overview` | 指定期间和渠道的销售、贡献、对比和保本 |
| `get_channel_and_ops_breakdown` | 渠道、商品、出杯、准时率和库存 |
| `get_douyin_local_funnel` | 抖音漏斗，或含指定商品的订单经济 |
| `get_campus_and_market_context` | 只读已导入的天气和商圈，不查实时天气 |
| `list_catalog` | 本店商品、售价、成本和可售状态 |
| `search_store_documents` | 查本店已授权文档的段落和原文 |
| `get_business_model` | 读取已保存的事实与假设，可翻页 |
| `record_merchant_parameters` | 记下带来源和期间的档案或假设，不自动确认 |
| `remember_business_fact` | 只记本轮店主明确说出的数，引文必须是原文 |
| `compare_attention_rates` | 用已保存的现场计数比较注意力，不推算逐人转化 |
| `register_owner_goal` | 把本轮原话收成待确认目标 |
| `evaluate_owner_goal` | 算时段、缺口和保本；缺流水、固定成本或单均贡献时保持未知 |
| `simulate_store_break_even` | 按已知模型或显式假设推日保本，不写入账本 |
| `simulate_strategy` | 保存候选策略的增量利润，预测视为假设 |
| `simulate_bundle` | 按费率、包材和优惠试算套餐，不改价 |
| `simulate_ads` | 按贡献和预算试算投放回本，不投放 |
| `review_experiments` | 读取手工实验和已录入的实际偏差 |
| `finish_turn` | 提交带证据引用的结论 |

缺少数据时标成缺失，不用别的渠道总量代替。规则 R001–R011 仍由 `guardrails.py` 确定性执行。

## 3. 经营决策闭环

只有店主明确要一个目标或方案时才进入目标规划。问「单多了为什么没多赚」时先核对事实，不把问句当成下月目标。

1. **读本店。** 先查已确认参数、已授权文档、目录和导入流水。沙盒数字只用于沙盒。
2. **收下目标。** `register_owner_goal` 把原话存成 `pending`。每个数字、时段和约束都要出现在引文里。这一步不能确认，也不能执行。
3. **算缺口。** `evaluate_owner_goal` 给出能否证实、保本口径和订单缺口。没有费率、成本或增量率就保持未知。预算不能当成成本。订单只有按天汇总时，不把全天单量说成某一个钟点时段。
4. **给一个可试的候选。** 套餐、投放和策略都是测算。页面写明假设，不连接改价或广告平台。
5. **等店主确认。** 确认目标、记下参数、保存候选都停在待确认。执行授权要另一次明确确认。
6. **手工实验。** 店主自己开始和停止。之后录入实际订单、净收入、变动成本和额外支出。
7. **复盘。** 系统算预测偏差和预算偏差，并记下校准值。不自动改账本，也不把前后对比写成因果。

缺流水时，下一步是请店主在对话里说出最近每天大约几单、营业额大约多少，并标明这是临时说法。不要求导出后台或提交 CSV。

试用顺序和回退见 [docs/merchant_trial.md](docs/merchant_trial.md)。

## 4. 评测体系

三层评测互相不替代。

| 层 | 命令 | 证明什么 |
|---|---|---|
| 离线回归 | `PYTHONPATH=. .venv/bin/python -m pytest -q --ignore=tests/live_eval` | 财务、导入、隔离、工具参数、证据协议、目标闭环和店主文案。不访问模型。 |
| 真实模型 | `PYTHONPATH=. .venv/bin/python -m pytest -q tests/live_eval` | 沙盒 A–D、文档阅读、目标规划和商户实验是否真的调用了工具，并且数字与工具结果一致。没有 `DEEPSEEK_API_KEY` 时整组跳过，跳过不算通过。 |
| 黑盒专项 | `eval/shoppulse-eval-kit` | 241 条用例，覆盖效果、安全、效率、成本和业务。参考计算器独立重写，不 import 本项目。HTTP 与浏览器 adapter 走公开接口和真实页面。 |

黑盒包当前版本 1.1.0，用法、门禁和历史实跑见 `eval/shoppulse-eval-kit/README.md` 与 `VERIFICATION.md`。自检是 `eval/shoppulse-eval-kit/selftest/run_selftest.py`。未配置模型时，成本为 0 只说明没有调用模型。脚本里的协议替身也不算真实模型验证。

## 5. 技术栈与目录

| 层次 | 实际技术栈 | 说明 |
|---|---|---|
| 后端服务 | Python 3.10+ / FastAPI / Uvicorn / Pydantic v2 | 同源提供 REST API（`/api/*`）与静态页面（`/`、`/static/*`），无前后端跨域或额外代理依赖 |
| 前端界面 | 原生 HTML5 + CSS3 + Vanilla JavaScript | 单页双视图（店主经营模式 / ShopPulse Lab 评审模式），无需 Node.js 构建 |
| 数据存储 | SQLite（`data/shoppulse.db`） | 本地文件库，支持 `sandbox` / `estimate` / `merchant` 三模式严格隔离与快照版本控制 |
| 确定性核心 | `backend/core/`（Decimal + 整数分） | 利润核算、动态保本线、最大余数费用分摊、R001–R011、五表导入、目标与实验 |
| 大模型接入 | `backend/agent/llm_client.py` / `planner.py` | 使用 DeepSeek 等兼容模型的原生函数调用规划、选工具、读取结果并调整；财务量由工具产生，模型结论通过后验校验 |

### 核心目录结构

```text
.
├── backend/
│   ├── main.py                # FastAPI 入口、静态资源托管、所有 REST API
│   ├── agent/
│   │   ├── llm_client.py      # 国产大模型适配器、.env 加载、脱敏日志与错误分类
│   │   ├── orchestrator.py    # 有模型走规划，无模型走标明的离线诊断
│   │   ├── planner.py         # 原生工具循环、证据引用与输出校验
│   │   ├── tool_registry.py   # 18 个工具的 schema、分发与证据出口
│   │   └── session.py         # 按门店、所有者和数据来源隔离的会话
│   └── core/
│       ├── db.py              # SQLite 初始化、迁移与快照
│       ├── finance.py         # 整数分财务核算、套餐与投放保本
│       ├── guardrails.py      # R001–R011 规则引擎
│       ├── importer.py        # L1 五表 CSV 校验、去重、隐私列拦截
│       ├── tools.py           # 确定性经营诊断工具
│       ├── attribution.py     # 营收与利润变化拆解
│       ├── model.py           # 参数来源、期间和确认状态
│       ├── documents.py       # 店主授权文档
│       ├── goals.py           # 待确认目标与版本
│       └── experiments.py     # 候选策略、手工实验和复盘
├── frontend/
│   ├── index.html             # 店主经营模式 / Lab 评审模式
│   ├── app.js                 # 对话、导入、测算和确认
│   └── merchant_text.js       # 店主可见文案，去掉内部字段和评审编号
├── eval/shoppulse-eval-kit/  # 241 条黑盒用例、独立复算和浏览器走查
├── data/
│   ├── templates/             # L1 5 份标准 CSV 模板
│   └── sandbox/               # scenario_a ~ scenario_d 四套 14 天演示数据
├── schemas/                   # SQL Schema、工具契约、规则定义、响应 Schema
├── scripts/
│   └── init_demo.py           # 本地 SQLite 演示数据初始化/重置脚本
├── tests/                     # 单元、导入、隔离、API 与回归测试套件
├── setup.sh                   # 一键环境初始化（创建 .venv、装依赖、初始化数据）
├── start.sh                   # 本地一键启动脚本（后台运行 + 健康检查）
├── stop.sh                    # 本地停止脚本
├── requirements.txt           # 顶层依赖清单
├── requirements-lock.txt      # 完整锁定依赖清单
├── requirements-test.txt      # 测试依赖清单
└── .env.example               # 环境变量模板
```

---

## 6. macOS（Apple Silicon）本地快速启动

### 第一步：拉取代码并初始化环境

```bash
git clone <你的仓库地址>
cd shoppulse
./setup.sh
```

`setup.sh` 会自动完成：
1. 检测 Python 3.10+（macOS 若未安装，执行 `brew install python@3.12`）；
2. 创建独立虚拟环境 `.venv` 并按 `requirements-lock.txt` 安装全部依赖；
3. 若不存在 `.env`，从 `.env.example` 生成一份本地 `.env`；
4. 运行 `scripts/init_demo.py` 初始化 `data/shoppulse.db`（默认载入情景 D）。

### 第二步：配置 DeepSeek API Key（可选，不配则运行确定性规则模式）

编辑本地 `.env`（该文件已被 `.gitignore` 忽略，不会提交到 Git）：

```env
SHOPPULSE_LLM_PROVIDER=deepseek
DEEPSEEK_API_KEY=sk-你的真实Key
SHOPPULSE_LLM_MODEL=deepseek-flash
SHOPPULSE_LLM_BASE_URL=https://api.deepseek.com
```

> 说明：
> - DeepSeek 官方当前正式模型 ID 为 **`deepseek-flash`**（DeepSeek-V4.1-Flash）与 **`deepseek-v4-pro`**，Base URL 为 **`https://api.deepseek.com`**。
> - 也可不改 `.env`，启动后直接在页面顶部「AI 模型设置」中临时粘贴 Key（仅存在当前浏览器标签页 `sessionStorage`，不写入后端磁盘或日志）。
> - 服务端 Key 只使用服务端配置的模型与 HTTPS Base URL，浏览器不能覆盖。浏览器自带 Key 只可发往内置服务商；自定义地址由服务端管理员配置。模型必须支持原生工具调用，普通连通测试不能证明这一能力。

店主对话以 SQLite 会话编号续接。同一门店、会话所有者和数据来源才能续聊；由店主明确陈述的事实或假设与导入账本分开保存（例如月租或营业天数的修订）。沙盒「今天」以情景最新营业日为基准，商户默认以中国本地日历当天为基准。无 Key 时显示离线确定性模式；若模型请求或校验失败，则明确标记本轮未采纳模型结果。

「商户策略与手工实验」可从空白门店开始，保存候选测算、由店主确认并手工执行，再录入实际结果复盘。操作及迁移回退见[商户试用准备](docs/merchant_trial.md)。

### 第三步：启动与停止

```bash
./start.sh --open     # 启动本地服务并在 macOS 自动打开浏览器
# 或仅启动：
./start.sh
```

浏览器访问：**`http://127.0.0.1:8000`**

停止服务：

```bash
./stop.sh
```

重置演示数据库（例如切回情景 D 初始状态）：

```bash
PYTHONPATH=. .venv/bin/python scripts/init_demo.py --scenario scenario_d
```

---

## 7. 运行自动化测试

```bash
INSTALL_DEV=1 ./setup.sh
PYTHONPATH=. .venv/bin/python -m pytest -q
```

真实 DeepSeek 评测（沙盒 A–D、开放式问题与续问）：

```bash
PYTHONPATH=. .venv/bin/python -m pytest -q tests/live_eval
```

仅在环境变量 `DEEPSEEK_API_KEY` 存在时调用真实服务（会使用配额）；否则标记为跳过。本地协议测试的脚本替身不计为真实模型验证，Lab T1–T5 保持离线回归。

仓库还内置了 241 条用例的黑盒专项评估包，覆盖独立财务复算、公开集/随机留出集、安全探针和真实浏览器走查。它使用隔离门店与独立数据库，不代替上面的离线测试，也不把规则引擎结果写成真实模型验证。使用方法见 `eval/shoppulse-eval-kit/README.md`，历史基线与实跑结果见 `eval/shoppulse-eval-kit/VERIFICATION.md`。

---

## 8. 故障排查（macOS 本地运行）

| 现象 | 原因 | 解决方法 |
|---|---|---|
| `./setup.sh` 提示找不到 Python 3.10+ | macOS 系统自带 Python 过旧或未装 | 执行 `brew install python@3.12`，再运行 `./setup.sh` |
| `./start.sh` 提示端口 8000 被占用 | 本地已有进程监听 8000 | 运行 `lsof -i :8000` 关闭占用进程，或在 `.env` 中改 `SHOPPULSE_PORT=8010` |
| 连通测试报 `上游模型接口错误：HTTP 401` | API Key 无效、过期或余额不足 | 前往 DeepSeek 控制台核对 Key 与余额；确认 `.env` 中无多余引号/空格 |
| 连通测试报 `上游模型接口错误：HTTP 400 / Model Not Exist` | 模型名填写了已下线或错误 ID | DeepSeek 请使用 `deepseek-flash` 或 `deepseek-v4-pro`；火山方舟豆包需填 `ep-...` 接入点 ID |
| 连通测试报 `代理/网关异常（HTTP 502/503/504）` | 经由了失效公网隧道或本地代理异常 | 直接通过 `http://127.0.0.1:8000` 访问，并检查 `logs/shoppulse.log` |
| 页面仍显示「规则引擎（降级模式）」 | 未配置 `.env` 且未在页面保存 Key | 检查 `.env` 后执行 `./stop.sh && ./start.sh`，或在页面点「保存并启用 AI」 |

---

## 9. 安全说明

- `.env`、`data/shoppulse.db` 和本地 `*.sqlite` 均已加入 `.gitignore`，严禁提交至 GitHub。`.env.example` 只保留空的 Key 字段。
- 配置 AI 即启用上游推理：会发送经最小化的问答与相关经营聚合、商品和模型字段，不发送原始订单流水或门店访问凭据。请勿在问答及商品名称中录入个人隐私；电话号码和邮箱的识别只覆盖常见格式。
- 默认仅监听本机。公网部署仍须补充正式鉴权、速率限制与服务端密钥托管。
