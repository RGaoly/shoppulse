# ShopPulse（店掌脉）MVP v1.6

独立咖啡 / 茶饮小店 AI 经营诊断与利润核算助手。采用 **Local-first** 工程架构，支持在 **macOS（Apple Silicon / Intel）** 与 Linux 本地独立运行，不依赖任何临时公网隧道。

---

## 1. 技术栈与架构概览

| 层次 | 实际技术栈 | 说明 |
|---|---|---|
| 后端服务 | Python 3.10+ / FastAPI / Uvicorn / Pydantic v2 | 同源提供 REST API（`/api/*`）与静态页面（`/`、`/static/*`），无前后端跨域或额外代理依赖 |
| 前端界面 | 原生 HTML5 + CSS3 + Vanilla JavaScript | 单页双视图（店主经营模式 / ShopPulse Lab 评审模式），无需 Node.js 构建 |
| 数据存储 | SQLite（`data/shoppulse.db`） | 本地文件库，支持 `sandbox` / `estimate` / `merchant` 三模式严格隔离与快照版本控制 |
| 确定性核心 | `backend/core/`（Decimal + 整数分） | 利润核算、动态保本线、最大余数费用分摊、R001–R011 规则引擎、5 工具集、5 表 L1 导入 |
| 大模型接入 | `backend/agent/llm_client.py` / `planner.py` | 使用 DeepSeek 等兼容模型的原生函数调用规划、选工具、读取结果并调整；财务量由工具产生，模型结论通过后验校验 |

### 核心目录结构

```text
.
├── backend/
│   ├── main.py                # FastAPI 入口、静态资源托管、所有 REST API
│   ├── agent/
│   │   ├── llm_client.py      # 国产大模型适配器、.env 加载、脱敏日志与错误分类
│   │   ├── orchestrator.py    # 实时智能体与明确标识的离线确定性模式
│   │   └── planner.py         # 原生工具循环、证据引用与输出校验
│   └── core/
│       ├── db.py              # SQLite 初始化、快照递增与门店隔离
│       ├── finance.py         # 整数分财务核算、Bundle/广告保本模拟器、L0 估算
│       ├── guardrails.py      # R001–R011 规则引擎
│       ├── importer.py        # L1 五表 CSV 校验、去重、PII 拦截与原子回滚
│       ├── tools.py           # 5 个确定性经营诊断工具
│       └── attribution.py     # 营收/利润变化拆解归因
├── frontend/
│   ├── index.html             # 双视图主界面（含 AI 设置面板与 L1 上传）
│   └── app.js                 # 前端交互、状态管理、错误分类提示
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

## 2. macOS（Apple Silicon）本地快速启动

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

## 3. 运行自动化测试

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

## 4. 故障排查（macOS 本地运行）

| 现象 | 原因 | 解决方法 |
|---|---|---|
| `./setup.sh` 提示找不到 Python 3.10+ | macOS 系统自带 Python 过旧或未装 | 执行 `brew install python@3.12`，再运行 `./setup.sh` |
| `./start.sh` 提示端口 8000 被占用 | 本地已有进程监听 8000 | 运行 `lsof -i :8000` 关闭占用进程，或在 `.env` 中改 `SHOPPULSE_PORT=8010` |
| 连通测试报 `上游模型接口错误：HTTP 401` | API Key 无效、过期或余额不足 | 前往 DeepSeek 控制台核对 Key 与余额；确认 `.env` 中无多余引号/空格 |
| 连通测试报 `上游模型接口错误：HTTP 400 / Model Not Exist` | 模型名填写了已下线或错误 ID | DeepSeek 请使用 `deepseek-flash` 或 `deepseek-v4-pro`；火山方舟豆包需填 `ep-...` 接入点 ID |
| 连通测试报 `代理/网关异常（HTTP 502/503/504）` | 经由了失效公网隧道或本地代理异常 | 直接通过 `http://127.0.0.1:8000` 访问，并检查 `logs/shoppulse.log` |
| 页面仍显示「规则引擎（降级模式）」 | 未配置 `.env` 且未在页面保存 Key | 检查 `.env` 后执行 `./stop.sh && ./start.sh`，或在页面点「保存并启用 AI」 |

---

## 5. 安全说明

- `.env` 与本地数据库 `data/shoppulse.db` 均已加入 `.gitignore`，严禁提交至 GitHub。
- 配置 AI 即启用上游推理：会发送经最小化的问答与相关经营聚合、商品和模型字段，不发送原始订单流水或门店访问凭据。请勿在问答及商品名称中录入个人隐私；电话号码和邮箱的识别只覆盖常见格式。
- 默认仅监听本机。公网部署仍须补充正式鉴权、速率限制与服务端密钥托管。
