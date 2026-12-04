# ShopPulse MVP 1.0 Technical Design Document (TDD)

## 1. System Architecture
ShopPulse strictly separates **deterministic calculation & compliance rules** from **LLM reasoning & conversational orchestration**:

```
┌───────────────────────────────────────────────────────────────────────┐
│  Dual-View Web UI (Owner Mode / ShopPulse Lab Debug Mode)             │
│  • Chat + Clarification  • Dynamic Break-even  • Bundle & Ads Sim     │
│  • 4-Scenario Sandbox    • L0 Form / L1 5-CSV  • My Actions & Eval    │
└──────────────────────────────────┬────────────────────────────────────┘
                                   │ REST / JSON
┌──────────────────────────────────▼────────────────────────────────────┐
│  FastAPI Backend (backend/main.py)                                    │
│  ├── Agent Orchestrator (backend/agent/orchestrator.py)               │
│  │    • Native tool calls → validated execution → observations       │
│  │    • Evidence-rendered conclusions and independent policy review  │
│  │    • Separate labeled offline diagnostics and deterministic Lab   │
│  ├── Deterministic Guardrails (backend/core/guardrails.py)            │
│  │    • R001-R011, Priority: Compliance > BLOCK > UNKNOWN > RESTRICT  │
│  ├── 5 Deterministic Tools (backend/core/tools.py)                    │
│  │    • T1 Sales Overview  T2 Channel/Ops  T3 Douyin  T4 Context      │
│  │    • T5 Pricing/Bundle/Ads Breakeven Simulator                     │
│  └── Core Engine (backend/core/finance.py, attribution.py, importer.py)│
│       • Integer fen + Decimal + Largest Remainder Allocation          │
│       • Dynamic Break-even + Partial-Channel Guard + PII Stripping    │
└──────────────────────────────────┬────────────────────────────────────┘
                                   │
┌──────────────────────────────────▼────────────────────────────────────┐
│  SQLite Storage (schemas/database.sql)                                │
│  • Store / mode / revision checks, scoped sessions and business facts│
└───────────────────────────────────────────────────────────────────────┘
```

## 2. Core Invariants
1. **Integer Fen & High-Precision Decimal**: All monetary amounts stored as `INTEGER` (fen). Intermediate divisions/multiplications use Python `decimal.Decimal` (precision ≥ 28); terminal amounts round via `ROUND_HALF_UP`; break-even order counts use `math.ceil`.
2. **Largest Remainder Fee Allocation**: Multi-SKU order fees allocate proportionally by item price (or by `qty` if total price is 0) using floor + largest remainder sorting (tie-broken by ascending `sku_id`), guaranteeing non-negative integer allocations whose sum equals the original fee.
3. **Mode Isolation & Revision Handling**: Every store operates in one of `sandbox | estimate | merchant`. The agent injects store, source, and revision server-side; tools do not accept a model-supplied scope. Reads are consistent within each tool; changed revisions prevent saving or displaying a mixed-revision plan.
4. **Partial-Channel Protection**: If `imported_channels` does not cover `stores.active_channels`, `daily_operating_profit_fen` and `dynamic_break_even_orders` return `null` with warning `PARTIAL_CHANNELS_ONLY`.
5. **Security & Privacy**: Cookie-derived ownership and store/mode gates apply before tools; merchant purge cascades to agent memory. Server credentials are bound to centrally configured model and HTTPS endpoint, and the HTTP transport does not follow redirects. The provider receives bounded, minimized history, context, and structured aggregates, not raw order rows or store IDs.

## 3. Agent protocol

- `planner.py` requests native `tool_calls`, validates arguments using the runtime registry in `tool_registry.py`, and returns correlated tool results. The model chooses dates, tools, arguments, and follow-up operations. `finish_turn` emits a structured answer and evidence references. The server renders referenced numeric values, checks policies against computed outcomes, and runs a separate semantic review before showing an answer. Simulations are hypothetical and have no effect on pricing or ad platforms.
- `session.py` persists bounded server-accepted history keyed by owner, store, and data source. The optional `session_id` on `/api/chat` resumes the conversation; browser-supplied legacy history is not authoritative. Model facts and assumptions are separate, restricted to supported fields and explicit values from the current message. Merchant facts survive a new chat and previous-revision facts are marked stale; sandbox model state stays within its session.
- Without a key, `/api/chat` uses a labeled deterministic compatibility mode. With a key, an unvalidated plan is not published, even if the provider returned HTTP 200. The Lab continues to exercise the legacy deterministic scenarios. `tests/live_eval` verifies real DeepSeek tool use and financial evidence only when `DEEPSEEK_API_KEY` is available.

## 4. Merchant workflow and storage

- `model.py` stores append-only parameter revisions by merchant, key, effective period, source, range and confirmation. Numeric observation is separate from forecast assumptions and confirmed calibration. Approved agent turns persist tool evidence separately from bounded conversational context.
- `experiments.py` stores candidates and compares like-for-like contribution totals less incremental spend. Agent tools can propose candidates and read outcomes; only the owner's REST controls can confirm a plan, mark it running/stopped, and submit actuals. Outcome variance and measured contribution per order feed the merchant model without editing imported transactions.
- SQLite migration scripts 003 and 004 have explicit down scripts. Back up before upgrade; see [merchant trial instructions](merchant_trial.md) before rolling back.
