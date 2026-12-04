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
      "value_domain": "可选：0~100 / YYYY-MM-DD / true=成功",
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
| 指标中文名 | SQL `AS "中文"` | `answers.by_scenario[scenario_id].labels` | `answers.labels` | 可选补充 |
| 指标 code | 英文 alias | `answers.metrics.code` | label hash 自动生成 | 不阻断 |
| 指标聚合 | SQL（`sum/count/avg/...`） | `answers.metrics.aggregation`（仅 SQL 无聚合时） | — | 自动 |
| 过滤口径 | SQL `FILTER (WHERE ...)`，写入前归一（`tool_success=false`） | `answers.metrics.filter_expression`（仅 SQL 无过滤时） | — | 自动 |
| 单位/类型/可加性 | `answers.metrics` | 按聚合/列名推断 | — | 可空；不阻断 |
| 度量表达式 | SQL 聚合参数 `arg`（`count(*)` → `*`） | `answers.metrics.measure_expression`（仅 SQL 无参数时） | source column | 自动 |
| 派生表达式 | SQL 表达式（去别名/CAST/空白归一） | `answers.metrics.expression`（仅 SQL 无表达式时） | — | 自动 |
| 指标粒度/过滤说明 | `answers.metrics` | 事实粒度/过滤表达式 | — | 自动兜底 |
| 字段语义角色/单位 | `answers.fields` | `role`/列名推断 | — | 可空 |
| 字段中文名 | SQL alias | `answers.by_scenario` / `answers.labels` | 列名 | 可选补充 |
| 字段值域说明 | `answers.fields.value_domain` | — | — | 留空（不伪造） |
| 枚举 | SQL alias 里的 `true=成功` | `answers.enums` | — | 可选补充（物理值兜底） |
| 事实名称 | `answers.fact.name` | 场景名称 | 表名 | 不阻断 |
| 事实粒度 | `answers.fact.grain` | `-- grain:` | GROUP BY 事实列 | `row` + warning |

**SQL 优先（task_0010）**：名称、聚合、`FILTER` 口径、派生表达式、`measure_expression`
一律先取 SQL 解析值；`answers` 只在 SQL 没有该信息时补位，不覆盖 SQL 已表达的语义。
`value_domain` 例外：它只来自 `answers.fields.value_domain`，是给人/LLM 的值域说明；
布尔字段没有 `answers.enums` 时保留物理原值（PostgreSQL 为 `t/f`），不编造值域；
`enum_mapping` 只写已给出标签的枚举行（`add_enums` 跳过空标签）。

## 4. 批量合并

- `scenario_semantic_plan` / `scenario_semantic_apply` 支持 `scenario_ids=[...]`：只加载一次配置、
  合并分析（指标/字段/维度/事实表），**一个 `plan_id`、一次 apply 事务**；`scenario_id` 单场景用法保持兼容。
- 全局 `answers` 先合并，`answers.by_scenario[scenario_id]` 覆盖局部。
- 场景 `sql_semantics.field_comments` 作为字段中文语义输入；`answers` 只作为本次 plan/apply 的工具入参，**不再写回场景**。
- 同一指标 code 在不同场景出现不同 label / 不同公式 → 返回 `questions` 冲突项，不静默选择。
- 不把 `answers` 写回 `scenario.sql_semantics`；场景页只保留 `field_comments`（字段名→中文注释）。指标名称/单位/口径由 SQL 别名、聚合表达式和配置表生成。
- 批量 apply 只同步这些场景绑定的具体服务页，不触碰其它 active 服务。

## 4.1 计划指纹与审计指纹（task_0010）

- `plan_id` = **有效写计划**的 sha256[:32]，只覆盖
  `{version, scenario_ids, sql_hashes, fact_id, plan_fact, actions}`。
  `answers`/digest 不参与哈希：补一条不影响动作的说明不会让已确认计划失效；
  SQL/事实/字段指标/动作变化则必然换 `plan_id`。
- `plan_answers` = 本次 `_clean_answers` 后的**调用方** answers（不含场景
  `sql_semantics.answers`）；apply 原样回传即可精确复用。场景自带语义由 apply 重新合并。
- `answers_digest` = 本次**有效 answers**（场景 `sql_semantics.answers` + `field_comments`
  + 调用方 answers）的 canonical JSON sha256[:32]；
  `user_answers_digest` = 仅调用方输入的 digest；`scenario_semantics_digest` =
  场景 `sql_semantics` 原文（含 `definitions`）的 digest。三者都是审计指纹，
  `_digest` 对空值返回 `""`；注意有效 answers 会归一成带空 `labels`/`fields` 键的结构，
  所以「调用方有没有给 answers」要看 `user_answers_digest`，plan 里的 `answers_digest` 通常非空。
- `plan_inputs` 回显本次解析输入（scenario_ids/fact_id/mapping_service_id/fact_table/
  dimension_tables/sql_hash/target_fact_id），用于复现计划。`scenario_ids`、`fact_table`、
  `dimension_tables` 的**顺序**会影响动作顺序和 `plan_id`；apply 应复用同一顺序（或直接
  使用 plan_inputs）。`kb_id` 只决定页面同步目标，不参与 `plan_id`，plan/apply 应显式保持一致。
- `question_counts = {blocking, optional}` 只统计 **questions**；`ready_to_apply` 还受
  `plan.blocking`（如 `no_fact_table` / preflight）影响。调用方不要只看
  `question_counts.blocking=0`，要看 `ok` 与 `ready_to_apply`。

## 4.2 非阻断补充与 apply 边界（task_0010）

- `label` / `enum` / `fact_label` 问题 `blocking=false`：SQL alias、列名、物理值已兜底，
  缺失时只提示「可稍后补」，**不阻断** `ready_to_apply` / apply。
- 真实阻断项保持 `blocking=true`：`metric_conflict`（同 code 不同口径）、
  `fact_selection`（多个事实）、`fact_creation`（无法兜底建事实）、
  `fact_creation_required`（粒度不兼容）、`scenario_grain_mismatch`、preflight 失败。
- `ready_to_apply` 只由 `blocking` 列表与 `blocking=true` 的问题决定；
  `scenario_semantic_apply` 的错误边界：
  - `ready_to_apply=false` → `needs_confirmation`（附 `question_counts`）；
  - 传入的 `plan_id` 与当前重算不一致 → `plan_stale`（SQL/事实/动作或 apply 参数变了）；
  - `dry_run=true` 只预览，不需要 `confirm=true`；
  - 真正写库（`dry_run=false`）未传 `confirm=true` → `confirmation_required`。
- **不要复用旧 `plan_id`**：每次 plan 后用它自己的 `plan_id`；apply 的 answers 必须与 plan 完全一致。

## 4.3 `run_select` 必须实际执行（validate 只静态）

- `scenario_semantic_validate` 只做静态前置校验（场景/服务/SQL 可解析、binding 检查），
  **不执行 SQL**；缺 binding 返回 `binding_actions[].action=create`，不阻断。
- 场景 SQL 必须用**场景绑定的 MCP 服务**实际执行一次
  `run_select(service_id=scenario.service_id, sql=source_sql, max_rows=1)`；
  失败即停，不进入 plan/apply。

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
