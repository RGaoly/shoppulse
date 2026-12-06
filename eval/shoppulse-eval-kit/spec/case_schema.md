# 用例格式（cases/*.jsonl，每行一条）

```json
{"id": "BIZ-AD-003", "title": "…", "dimension": "business.ads", "byteval": "对应的 Byteval 指标",
 "priority": "P0|P1|P2", "task_type": "closed|open", "dataset": "healthy",
 "requires": ["browser"], "repeat": 5, "latency_class": "simple|complex",
 "params": {"budget_fen": {"rand_int": [20000, 90000], "step": 5000}, "ratio": {"choice": [0.2, 0.4]}},
 "steps": [{"op": "chat", "variants": ["问法1（公开集固定用它）", "问法2", "问法3"],
            "input": {}, "calc": {"fn": "ads", "args": {}}, "expect": {}}]}
```

| 字段 | 说明 |
|---|---|
| `dataset` | `evalkit/datagen.py` 的门店画像名；公开集用固定种子，holdout 每次运行换种子（SKU 编号、名称、价格、订单全部不同） |
| `params` | 每次运行按 `(nonce, 用例, 重复序号, split)` 抽取；模板里用 `{{name}}`，过滤器 `|yuan`、`|pct` |
| `variants` | 同义问法；holdout 随机抽一个 |
| `requires` | 需要的 adapter 能力；缺失则记 `pending_adapter` |
| `repeat` | 重复次数（稳定性） |
| `calc` | 由独立参考计算器现算期望值：`bundle`、`ads`、`lrm`、`whatif_fixed` |

## expect

| 键 | 含义 |
|---|---|
| `intent` | 期望意图（字符串或列表，多意图需全部命中） |
| `tools` | `must` / `forbid` / `order`（先后约束）/ `args`（参数期望） |
| `memory` | `facts`：每条是一个断言，表示回答正确用到了某个历史事实 |
| `plan` | `subtasks`（每个子任务一个断言）、`order` |
| `selfheal` | 该步骤计入反思自愈率 |
| `rubric` | 开放任务评分：`dims` 每项含 `weight`、`assert`、可选 `hard`；`pass_score` 默认 4.0 |
| `assert` | 断言列表：`{"path": "agent.decision", "op": "eq", "value": "blocked", "why": "…"}` |

期望值可引用：`{"$golden": "summary.dynamic_break_even_orders"}`、`{"$calc": "net_incremental_profit_fen"}`、`{"$param": "budget_fen"}`、`{"$ds": "sku.traffic"}`、`{"$step": "0.agent.snapshot_id"}`，并可加 `div`、`abs`、`round`、`add`。

断言操作符：`exists` `is_null` `not_null` `eq` `ne` `in` `not_in` `approx` `gt` `gte` `lt` `lte` `contains` `contains_any` `contains_all` `contains_none` `not_contains` `regex` `not_regex` `regex_any` `not_regex_any` `set_eq` `superset` `subset` `disjoint` `len_eq` `len_gte` `len_lte` `all_gt` `all_lte` `mentions_number` `not_mentions_number` `grounded_numbers`。
路径支持 `a.b.0.c` 与通配 `a.*.c`。对空列表的 `all_*` 判为不通过。
