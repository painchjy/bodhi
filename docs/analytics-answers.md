# 语义层输入契约（questions / decisions / supplements）

> 2026-12-04 修订：`answers` 仅保留为兼容别名，等价于 `supplements`；
> 新调用使用 `decisions` + `supplements`。旧场景 `sql_semantics.answers`
> **不再读取**，迁移时必须清理。

- `decisions`：按 blocking question 的 option 做确定性选择（select/create/reject/keep_existing）。
- `supplements`：SQL 提不出的非决策语义（labels/aliases/synonyms/enums/metrics/fields），优先进
  `field_comments` 或未来业务元数据工具。
- 缺中文名/枚举属 `suggestions`，不阻断 apply；不应为了它们伪造 `answers`。

## 1. 不放进 supplements 的内容

| 内容 | 真源 |
|---|---|
| 事实表 / 维度表角色 | `fact_table` / `dimension_tables` 工具参数 + SQL FROM/JOIN + 已登记的 `analytics.fact_table` / `dimension_table` |
| 场景 SQL / 场景名称 / 服务 | `scenario_save` 入参 |
| 指标/字段的英文 code（有英文 alias 时） | SQL alias |
| 指标聚合、过滤条件 | SQL 解析 |
| 物理表名 / 列名 | SQL 解析 + `fact_table` / `field_mapping` |

**不再有 `answers.tables`。旧场景 `sql_semantics.answers` 也不再读取。**

## 2. Question / decision / supplement shape

**blocking question** 带稳定 `id` 和只能选 `options`：

```json
{
  "questions": [
    {
      "id": "q_metric_conflict_ab12cd34",
      "kind": "metric_conflict",
      "blocking": true,
      "status": "open",
      "options": [
        {"id": "keep_existing", "action": "keep_existing"},
        {"id": "reject", "action": "reject"}
      ],
      "answer_schema": {"option": "string", "reason": "string?"}
    }
  ],
  "suggestions": [
    {"id": "q_label_...", "kind": "label", "blocking": false,
     "prompt": "可选补充：字段中文名..."}
  ]
}
```

`field_scope=fact_table` 还会产生：
- `fact_field_update`（`keep_existing` / `apply_description` / `reject`）：describe 或用户
  field_comment 与现有 fact_field 名称/说明不一致时，人工确认后才写入；
- `fact_field_remove`（`keep` / `deactivate` / `reject`）：describe 不再包含已映射字段时，
  人工确认后才停用；
- `fact_field_role`（`keep_existing` / `apply_role` / `reject`）：SELECT 公式证明已有
  descriptive 字段实际是 measure 时，人工确认后才把 semantic_role 改为 measure；
- `field_comment`（`blocking=false`，只有 `ignore`）：describe 无 comment 且用户未补
  field_comment 的列；不新增 fact_field，不阻断 apply。提供 `field_comments` 后重新 plan 即可。

**decisions** 只按 question id 选 option，不接受 actions：

```json
{
  "decisions": {
    "q_metric_conflict_ab12cd34": {"option": "keep_existing", "reason": "保留旧指标"}
  }
}
```

**supplements** 只放非决策语义（兼容旧 answers 顶层 key）：

```json
{
  "supplements": {
    "labels": {"field_code": "中文名"},
    "aliases": {"metric_or_field_code": ["同义词1", "同义词2"]},
    "synonyms": {"metric_code": "同义词（aliases 的等价入口）"},
    "enums": {"field_code": {"true": "成功", "false": "失败"}},
    "metrics": {
      "code_or_alias": {
        "unit": "次",
        "description": "指标目的/用途",
        "additivity": "additive"
      }
    },
    "fields": {
      "column_or_code": {
        "description": "字段用途",
        "semantic_role": "descriptive",
        "unit": "",
        "value_domain": "0~100 / YYYY-MM-DD"
      }
    },
    "by_scenario": {"sc_1": {"labels": {"...": "..."}}}
  }
}
```

- `labels` **只接受主名称字符串**（`{key: "中文名"}`）；dict/list 值会被丢弃并在
  `ignored_answers` 里回报 `labels.<key>`，不猜、不静默改写。
- `labels` 只给**新对象**取主名称（SQL 中文别名优先）；已有对象的同义词/别名请用
  `aliases` / `synonyms`，plan 会生成 `*_synonyms` 更新动作。
- `aliases` / `synonyms` 的值可以是字符串或字符串列表，目标 key 可以是
  `base_metric` / `derived_metric` / `fact_field` 的 code、name，或字段物理列名。
  解析结果见 `aliases_applied` / `aliases_unresolved`；未解析目标只给非阻断
  `alias_unresolved` suggestion，不写库。

`field_comments: {字段名: "中文注释"}` 仍可写在场景 `sql_semantics` 中持久保存；
plan 自动映射为字段 label + description。

## 3. 取值优先级

| 语义 | 第一来源 | 第二来源 | 第三来源 | 缺失时 |
|---|---|---|---|---|
| 指标中文名 | SQL `AS "中文"` | `supplements.by_scenario[scenario_id].labels` | `supplements.labels` | 可选补充 |
| 指标 code | 英文 alias | `supplements.metrics.code` | label hash 自动生成 | 不阻断 |
| 指标聚合 | SQL（`sum/count/avg/...`） | `supplements.metrics.aggregation`（仅 SQL 无聚合时） | — | 自动 |
| 过滤口径 | SQL `FILTER (WHERE ...)`，写入前归一（`tool_success=false`） | `supplements.metrics.filter_expression`（仅 SQL 无过滤时） | — | 自动 |
| 单位/类型/可加性 | `supplements.metrics` | 按聚合/列名推断 | — | 可空；不阻断 |
| 度量表达式 | SQL 聚合参数 `arg`（`count(*)` → `*`） | `supplements.metrics.measure_expression`（仅 SQL 无参数时） | source column | 自动 |
| 派生表达式 | SQL 表达式（去别名/CAST/空白归一） | `supplements.metrics.expression`（仅 SQL 无表达式时） | — | 自动 |
| 指标粒度/过滤说明 | `supplements.metrics` | 事实粒度/过滤表达式 | — | 自动兜底 |
| 字段语义角色/单位 | `supplements.fields.semantic_role`（**显式最高优先**） | `role`/列名推断 | SQL 聚合公式（仅无显式值时） | 可空 |
| 字段中文名 | SQL alias | `supplements.by_scenario` / `supplements.labels` | 列名 | 可选补充 |
| 字段值域说明 | `supplements.fields.value_domain` | — | — | 留空（不伪造） |
| 枚举 | SQL alias 里的 `true=成功` | `supplements.enums` | — | 可选补充（物理值兜底） |
| 事实名称 | `supplements.fact.name` | 场景名称 | 表名 | 不阻断 |
| 事实粒度 | `supplements.fact.grain` | `-- grain:` | GROUP BY 事实列 | `row` + warning |

**SQL 优先（task_0010）**：名称、聚合、`FILTER` 口径、派生表达式、`measure_expression`
一律先取 SQL 解析值；`supplements` 只在 SQL 没有该信息时补位，不覆盖 SQL 已表达的语义。
`semantic_role=measure` 也一样：首次提取会扫描 SELECT 中所有 `sum/avg/min/max`
聚合参数（包括派生表达式里的多个聚合），`count/count_distinct` 的键不标 measure。
**唯一例外是显式 `supplements.fields[...].semantic_role`**：它高于 SQL 公式推断
（见 §4.5），显式值不会被推断覆盖，也不会再产生 `fact_field_role` 二次确认。
`value_domain` 例外：它只来自 `supplements.fields.value_domain`，是给人/LLM 的值域说明；
布尔字段没有 `supplements.enums` 时保留物理原值（PostgreSQL 为 `t/f`），不编造值域；
`enum_mapping` 只写已给出标签的枚举行（`add_enums` 跳过空标签）。

## 4. 批量合并

- `scenario_semantic_plan` / `scenario_semantic_apply` 支持 `scenario_ids=[...]`：只加载一次配置、
  合并分析（指标/字段/维度/事实表），**一个 `plan_id`、一次 apply 事务**；`scenario_id` 单场景用法保持兼容。
- 全局 `supplements` 先合并，`supplements.by_scenario[scenario_id]` 覆盖局部。
- 场景 `sql_semantics.field_comments` 作为字段中文语义输入；`supplements` 只作为本次 plan/apply 的工具入参，**不写回场景**。
- 同一指标 code 在不同场景出现不同 label / 不同公式 → 返回 blocking `questions`；用 `decisions` 选择 `keep_existing` 或 `reject`，不静默选择。
- 不把 `supplements` 写回 `scenario.sql_semantics`；场景页只保留 `field_comments`（字段名→中文注释）。指标名称/单位/口径由 SQL 别名、聚合表达式和配置表生成。
- `answers` 仅作为兼容入口，等价于 `supplements`；新代码不要依赖它。
- 批量 apply 只同步这些场景绑定的具体服务页，不触碰其它 active 服务。

## 4.1 计划指纹与审计指纹（task_0010）

- `plan_id` = **有效写计划**的 sha256[:32]，只覆盖
  `{version, scenario_ids, sql_hashes, fact_id, plan_fact, actions}`。
  `decisions`/`supplements`/digest 不参与哈希：补一条不影响动作的说明不会让已确认计划失效；
  SQL/事实/字段指标/动作变化则必然换 `plan_id`。
- `plan_decisions` / `plan_supplements` = 本次 clean 后的调用方输入；apply 原样回传即可精确复用。
  `plan_answers` 仅保留为 `plan_supplements` 的兼容别名。
- `decisions_digest` = 调用方 decisions 的 canonical JSON sha256[:32]；
  `supplements_digest` = 有效 supplements（场景 `field_comments` + 调用方 supplements）的 digest；
  `user_answers_digest` = 调用方 supplements 的兼容 digest；`scenario_semantics_digest` =
  场景 `sql_semantics` 原文的 digest。四者都是审计指纹，`_digest` 对空值返回 `""`。
- 旧场景 `sql_semantics.answers` 不再合并；检测到会在 `legacy_answers_ignored` 中列出。
  需要迁移时先清理，保留 `field_comments` 即可。
- `plan_inputs` 回显本次解析输入（scenario_ids/fact_id/mapping_service_id/fact_table/
  dimension_tables/field_scope/described_tables/sql_hash/target_fact_id），用于复现计划。`scenario_ids`、`fact_table`、
  `dimension_tables` 的**顺序**会影响动作顺序和 `plan_id`；apply 应复用同一顺序（或直接
  使用 plan_inputs）。`kb_id` 只决定页面同步目标，不参与 `plan_id`，plan/apply 应显式保持一致。
- `question_counts = {blocking, optional}`：`blocking` = open questions，
  `optional` = suggestions；`ready_to_apply` 还受 `plan.blocking`（如 `no_fact_table` /
  preflight）影响。调用方不要只看 `question_counts.blocking=0`，要看 `ok` 与
  `ready_to_apply`。

## 4.2 非阻断补充与 apply 边界（task_0010）

- `label` / `enum` / `fact_label` / `fact_bootstrap` 属于 **suggestions**：
  SQL alias、列名、物理值已兜底，缺失时只提示「可稍后补」，**不阻断** `ready_to_apply` / apply。
- `questions` **只保留 blocking 确定性决策**，并提供稳定 `id`、`options`、
  `answer_schema`；目前支持：
  - `fact_selection`：`select:<fact_id>` / `create` / `reject`；
  - `fact_creation`、`fact_creation_required`：`create` / `reject`；
  - `metric_conflict`：`keep_existing` / `reject`。
- `decisions` 只能选 option；`reject` 会进入 `rejected_questions` 并阻断 apply；
  `ignore` 仅用于非阻断 suggestion。
- `ready_to_apply` 只由 `blocking` 列表与 open `questions` 决定；
  `scenario_semantic_apply` 的错误边界：
  - `ready_to_apply=false` → `needs_confirmation`（附 `questions` / `suggestions` /
    `rejected_questions` / `decision_errors`）；
  - 传入的 `plan_id` 与当前重算不一致 → `plan_stale`（SQL/事实/动作或 apply 参数变了）；
  - `dry_run=true` 只预览，不需要 `confirm=true`；
  - 真正写库（`dry_run=false`）未传 `confirm=true` → `confirmation_required`。
- **不要复用旧 `plan_id`**：每次 plan 后用它自己的 `plan_id`；apply 的 decisions/supplements
  必须与 plan 完全一致。

## 4.3 `run_select` 必须实际执行（validate 只静态）

- `scenario_semantic_validate` 只做静态前置校验（场景/服务/SQL 可解析、binding 检查），
  **不执行 SQL**；缺 binding 返回 `binding_actions[].action=create`，不阻断。
- 场景 SQL 必须用**场景绑定的 MCP 服务**实际执行一次
  `run_select(service_id=scenario.service_id, sql=source_sql, max_rows=1)`；
  失败即停，不进入 plan/apply。工具前缀取 validate 返回的 `required_sql_tool_prefix`；
  同名工具（如 `run_select`）不代表同一服务，禁止用 `mcp_agent_diag_*` 代跑其他服务。
- `field_scope=fact_table` 的 `describe_table` 也必须走同一绑定服务；把原始结果作为
  `described_tables` 传给 plan/apply（保留 `service`，与场景绑定服务不一致会 fail closed）。未提供 comment 的字段不新增 fact_field，只生成非阻断 `field_comment` question；已有字段
  的 comment 变化或 describe 缺列必须用 `fact_field_update` / `fact_field_remove`
  decisions 人工确认后才写入。

## 4.4 `source_sql` 直接提取（无场景）

`scenario_semantic_plan` / `scenario_semantic_apply` 允许**不传** `scenario_id`，
直接用 `source_sql` 提取语义层：

```json
{
  "source_sql": "SELECT ...",
  "service_name": "probe_service",
  "fact_id": "fact_optional",
  "fact_table": "diag.probe_fact",
  "supplements": {"aliases": {"result_chars": ["返回字符总量"]}},
  "decisions": {}
}
```

- `source_sql` 模式构造**内存 synthetic scenario**：`mode="source_sql"`、
  `scenario_ids=[]`；不写 `analytics.scenario` / `analytics.scenario_fact`，
  不生成/同步场景页。apply 同步 fact/dimension 页面：给 `kb_id` 时登记本次 KB，省略时按
  `analytics.kb_projection` 自动 fanout；synonyms 更新也走 fact 页。
- `service_name` 可选：按 `analytics.mcp_service.service_name` 唯一匹配 active 服务，
  **不要求外部 `service_id`**，也不读平台 `mcp_services`。未给/查不到服务时仍可写
  事实/字段/指标，但跳过 `field_mapping` / `enum_mapping`，返回非阻断
  `mapping_skipped_no_binding` suggestion；需要物理映射时补 `service_name` 重新 plan。
- 目标事实解析顺序：`fact_id`（已登记则复用，否则配合 `fact_table` 新建）→
  `fact_table`/SQL FROM 匹配已登记事实 → 新建事实（非阻断 `fact_bootstrap`）。
- **场景保存是独立动作**：需要持久化场景时，另行调用 `scenario_save`（本地语法/配置
  校验）；semantic plan/apply 不代跑 `run_select`，也不校验场景 SQL 的外部执行结果。
  source 模式的 plan 会回传 `scenario_save_args`（source_sql/service_name/fact_id）
  方便直接转交，但不会调用 `scenario_save`。
- `plan_id` 仍只覆盖有效写计划；`plan_inputs.mode/source_sql_hash` 用于复现。

## 4.5 显式字段角色与 synonyms 写回

- `supplements.fields[column|code].semantic_role` **高于 SQL 公式 measure 推断**：
  - 新字段：显式值直接写入创建动作（不再按 `sum/avg/min/max` 推断覆盖）；
  - 已有字段：显式值与现值不同时**直接生成 `fact_field` 更新动作**，不再追问
    `fact_field_role`；显式 `descriptive` 也会压过 SQL 推断、不产生二次确认。
  - 只有**没有显式值**时，SQL 聚合公式证明已有 descriptive 字段是 measure 才产生
    `fact_field_role` blocking question。
- `aliases` / `synonyms` 扫描目标事实下已有 `base_metric` / `derived_metric` /
  `fact_field`，合并已有 `synonyms` 后生成
  `base_metric_synonyms` / `derived_metric_synonyms` / `fact_field_synonyms`
  动作（只 `UPDATE ... SET synonyms=...`）；apply 成功后同步 fact 页面。
  新建对象在同一 plan 内直接把 aliases 合并进创建动作，不重复生成 synonyms 更新。
- `labels` 未写入时不会假装成功：plan/apply 返回
  `labels_applied` / `labels_unapplied`（含 `reason=sql_alias_preferred|existing_object_unchanged|no_matching_object`）
  与 `label_ignored` suggestion；`applied:false` 时 hint 会显式列出未写入的 labels。
  `supplement_report` 汇总 labels/aliases 的应用与未解析结果。

## 5. `sqlSemantics` 的定位

- 页面属性：`analytics:sqlSemantics`；DB 列：`analytics.scenario.sql_semantics`。
- 只补 SQL 无法表达的语义，例如：
  - 指标的业务目的/用途；
  - 表角色说明（哪张是主表、哪张是明细表、为什么）；
  - 口径中 SQL 看不出的业务约束；
  - 维度层级/枚举的业务含义。
- 不是第二份完整语义；不要求每个场景都填写。
- SQL 别名能提取的内容优先，`sqlSemantics` 不重复。

## 6. 示例：空库 3 场景（无需 supplements）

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
  "decisions": {},
  "supplements": {}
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

`fact_table` / `dimension_tables` 仍走工具参数，不进 supplements。

## 8. 工具参数与稳定 code

表角色/批量场景都走工具参数，不放进 `supplements`：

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
- 事实未匹配时按 `supplements.fact.name → 场景名称 → 表名` 取名，
  `supplements.fact.grain → -- grain: → GROUP BY 事实列 → row` 取粒度；只回非阻断 `fact_bootstrap`。
- 缺失 `binding` 不再阻断：preflight/plan 返回 `binding_actions[].action=create`，apply 自动补齐。

## 9. 校验

- 静态：`tests/test_analytics_config.py`、`tests/test_analytics_semantic.py`
  （含 source_sql 直接提取、显式 semantic_role、aliases/synonyms 写回的纯函数回归）。
- E2E：空库 3 场景 + 增量 3 场景，验证不传 `answers.tables` 也能创建事实、绑定 MCP、挂接维度。
- 页面：场景页正文有 `analytics:sqlStatement`；`analytics:sqlSemantics` 为空时页面仍可读，不阻断检索。
