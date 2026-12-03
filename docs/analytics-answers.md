# 语义层 `answers` 契约（2026-12-02 修订）

`answers` 只回答 **SQL 里提不出来、但生成/解释 SQL 必需的语义**。  
SQL 中文别名、表名、已登记配置能给出的内容，不再要求 `answers` 重复。

## 1. 不放进 answers 的内容

| 内容 | 真源 |
|---|---|
| 事实表 / 维度表角色 | `fact_table` / `dimension_tables` 工具参数 + SQL FROM/JOIN + 已登记的 `analytics.fact_table` / `dimension_table` |
| 场景 SQL / 场景名称 / 服务 | `scenario_save` 入参 |
| 指标/字段的英文 code（有英文 alias 时） | SQL alias |
| 指标聚合、过滤条件 | SQL 解析 |
| 物理表名 / 列名 | SQL 解析 + `fact_table` / `field_mapping` |

**不再有 `answers.tables`。**

## 2. 最终 shape

> 新增快捷入口：`field_comments: {字段名: "中文注释"}`。设计人员可从 Excel 两列
> （字段名 / 中文注释）直接粘贴；plan 会自动映射为字段 label + description。
> 也可放在场景 `sql_semantics.field_comments`（顶层），不要求写完整 answers。

```json
{
  "labels": {
    "metric_code_or_alias_or_label": "中文名",
    "field_code": "中文名"
  },
  "enums": {
    "field_code": {"true": "成功", "false": "失败"}
  },
  "metrics": {
    "code_or_alias": {
      "code": "可选：显式英文 code",
      "unit": "次",
      "data_type": "integer",
      "aggregation": "sum",
      "additivity": "additive",
      "measure_expression": "result_chars",
      "filter_description": "仅统计 tool_success=true 的记录",
      "additivity_scope": {"reason": "distinct/avg 跨分组不可直接相加"},
      "metric_grain": "session_id + message_id + tool_call_id",
      "synonyms": ["调用次数", "工具使用次数"],
      "description": "指标目的/用途/口径说明"
    }
  },
  "fields": {
    "column_or_code": {
      "data_type": "text",
      "role": "display",
      "semantic_role": "descriptive",
      "unit": "",
      "synonyms": ["字段别名"],
      "is_enum": false,
      "description": "字段用途"
    }
  },
  "fact": {
    "create": true,
    "fact_id": "可选",
    "code": "可选",
    "name": "中文事实名",
    "grain": "session_id + message_id",
    "description": "事实用途/口径"
  },
  "by_scenario": {
    "sc_1": {
      "labels": {"...": "..."},
      "metrics": {"...": {}}
    }
  }
}
```

## 3. 取值优先级

| 语义 | 第一来源 | 第二来源 | 第三来源 | 缺失时 |
|---|---|---|---|---|
| 指标中文名 | SQL `AS "中文"` | `answers.by_scenario[scenario_id].labels` | `answers.labels` | 问一次 |
| 指标 code | 英文 alias | `answers.metrics.code` | label hash 自动生成 | 不阻断 |
| 单位/类型/可加性 | `answers.metrics` | 按聚合/列名推断 | — | 可空；缺省给 warning |
| 度量表达式 | SQL 聚合参数 `arg` | `answers.metrics.measure_expression` | source column | 自动 |
| 指标粒度/过滤说明 | `answers.metrics` | 事实粒度/过滤表达式 | — | 自动兜底 |
| 字段语义角色/单位 | `answers.fields` | `role`/列名推断 | — | 可空 |
| 字段中文名 | SQL alias | `answers.by_scenario` / `answers.labels` | 列名 | 问一次 |
| 枚举 | SQL alias 里的 `true=成功` | `answers.enums` | — | 问一次 |
| 事实名称 | `answers.fact.name` | 场景名称 | 表名 | 不阻断 |
| 事实粒度 | `answers.fact.grain` | `-- grain:` | GROUP BY 事实列 | `row` + warning |

## 4. 批量合并

- `scenario_semantic_plan` / `scenario_semantic_apply` 支持 `scenario_ids=[...]`：只加载一次配置、
  合并分析（指标/字段/维度/事实表），**一个 `plan_id`、一次 apply 事务**；`scenario_id` 单场景用法保持兼容。
- 全局 `answers` 先合并，`answers.by_scenario[scenario_id]` 覆盖局部。
- 场景 `sql_semantics.field_comments` 作为字段中文语义输入；`answers` 只作为本次 plan/apply 的工具入参，**不再写回场景**。
- 同一指标 code 在不同场景出现不同 label / 不同公式 → 返回 `questions` 冲突项，不静默选择。
- 不把 `answers` 写回 `scenario.sql_semantics`；场景页只保留 `field_comments`（字段名→中文注释）。指标名称/单位/口径由 SQL 别名、聚合表达式和配置表生成。
- 批量 apply 只同步这些场景绑定的具体服务页，不触碰其它 active 服务。

## 5. `sqlSemantics` 的定位

- 页面属性：`analytics:sqlSemantics`；DB 列：`analytics.scenario.sql_semantics`。
- 只补 SQL 无法表达的语义，例如：
  - 指标的业务目的/用途；
  - 表角色说明（哪张是主表、哪张是明细表、为什么）；
  - 口径中 SQL 看不出的业务约束；
  - 维度层级/枚举的业务含义。
- 不是第二份完整语义；不要求每个场景都填写。
- SQL 别名能提取的内容优先，`sqlSemantics` 不重复。

## 6. 示例：空库 3 场景（无需 answers）

```sql
-- A1
SELECT f.agent_name AS agent_name,
       f.model_id AS model_id,
       count(*) AS "调用次数",
       count(*) FILTER (WHERE f.tool_success) AS "成功次数"
FROM diag.agent_tool_call_fact f
GROUP BY f.agent_name, f.model_id;
```

```json
{
  "scenario_ids": ["e2e_sc_a1", "e2e_sc_a2", "e2e_sc_a3"],
  "fact_table": "diag.agent_tool_call_fact",
  "answers": {}
}
```

## 7. 示例：增量 3 场景（只补 SQL 提不出的部分）

```json
{
  "labels": {"category_name": "工具分类"},
  "enums": {"tool_success": {"true": "成功", "false": "失败"}},
  "fact": {"name": "工具调用事实", "grain": "tool_call_id"},
  "by_scenario": {
    "e2e_sc_b2": {"labels": {"category_name": "工具分类"}}
  }
}
```

`fact_table` / `dimension_tables` 仍走工具参数，不进 answers。

## 8. 工具参数与稳定 code

表角色/批量场景都走工具参数，不放进 `answers`：

| 参数 | 工具 | 含义 |
|---|---|---|
| `fact_table` | validate / plan / apply | 事实表角色覆盖：`"schema.table"`、逗号分隔、或 `[{schema,table,role,grain_keys}]`；未显式给 role 时第一张为 primary |
| `dimension_tables` | validate / plan / apply | 维度表角色覆盖；未登记 JOIN 表默认只告警，不阻断 |
| `scenario_ids` | plan / apply | 批量场景；与 `scenario_id` 二选一，一次 plan/apply |

- 未登记表：`FROM` 表按事实（`role_source=from`）；`JOIN` 表保持 unknown 并给
  `unknown_dimension_join` 告警，不阻断。
- 中文/非英文列别名没有英文 code 时，指标 code 用稳定哈希：
  基础指标 `bm_<hash(名称)>`、派生指标 `dm_<hash(名称+表达式)>`；
  不同名称得到不同 code，同一名称同一口径跨场景自动合并。
- 同名不同口径 → `questions.metric_conflict`（blocking），不覆盖已有定义。
- 事实未匹配时按 `answers.fact.name → 场景名称 → 表名` 取名，
  `answers.fact.grain → -- grain: → GROUP BY 事实列 → row` 取粒度；只回非阻断 `fact_bootstrap`。
- 缺失 `binding` 不再阻断：preflight/plan 返回 `binding_actions[].action=create`，apply 自动补齐。

## 9. 校验

- 静态：`tests/test_analytics_config.py`、`tests/test_analytics_semantic.py`。
- E2E：空库 3 场景 + 增量 3 场景，验证不传 `answers.tables` 也能创建事实、绑定 MCP、挂接维度。
- 页面：场景页正文有 `analytics:sqlStatement`；`analytics:sqlSemantics` 为空时页面仍可读，不阻断检索。
