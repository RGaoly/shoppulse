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
│  │    • 7×5 Dynamic Intent Routing + Clarification Gate               │
│  │    • Proactive AI Bundle Recommender (batch T5 + R001-R011 filter) │
│  │    • OpenAI-compatible Function Calling + Zero-config Fallback     │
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
│  • 6 Fact/Dim Tables + Strict (store_id, data_mode, snapshot_id)      │
└───────────────────────────────────────────────────────────────────────┘
```

## 2. Core Invariants
1. **Integer Fen & High-Precision Decimal**: All monetary amounts stored as `INTEGER` (fen). Intermediate divisions/multiplications use Python `decimal.Decimal` (precision ≥ 28); terminal amounts round via `ROUND_HALF_UP`; break-even order counts use `math.ceil`.
2. **Largest Remainder Fee Allocation**: Multi-SKU order fees allocate proportionally by item price (or by `qty` if total price is 0) using floor + largest remainder sorting (tie-broken by ascending `sku_id`), guaranteeing non-negative integer allocations whose sum equals the original fee.
3. **Strict Mode Isolation & Snapshot Versioning**: Every store operates in one of `sandbox | estimate | merchant`. In `merchant` mode, missing fields return `null` and are listed in `missing_fields`—never falling back to sandbox defaults. Any mutation increments `snapshot_id`.
4. **Partial-Channel Protection**: If `imported_channels` does not cover `stores.active_channels`, `daily_operating_profit_fen` and `dynamic_break_even_orders` return `null` with warning `PARTIAL_CHANNELS_ONLY`.
5. **Security & Privacy**: All queries scope by `(store_id, data_mode)`. CSV importer rejects PII columns (`phone`, `mobile`, `customer_name`, `address`, etc.), masks financial payloads in logs, and supports one-click merchant data purge.
