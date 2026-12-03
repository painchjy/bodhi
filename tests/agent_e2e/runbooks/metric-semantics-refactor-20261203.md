# 指标/事实字段语义重构结果（2026-12-03）

## 结论

按 Ossie 的 `Dataset / Field / Metric` 分层重构了 analytics 语义层：

```text
物理列 → fact_field（粒度键 / 维度键 / 度量 / 描述 / 筛选）
       → base_metric / derived_metric（业务定义 + 公式 + 单位 + 可加性 + 粒度）
       → field_mapping（只负责物理表/列）
```

`fact_agent_tool_call` 原数据未保留；清空事实对象后，从 6 个已有场景
通过真实 MCP `scenario_semantic_plan → scenario_semantic_apply` 一次性重提。

## Schema v1.6

新增 `sql/analytics/018_metric_semantics.sql`（幂等）：

- `base_metric`：`measure_field_id`、`measure_expression`、`filter_description`、
  `additivity_scope`、`metric_grain`、`synonyms`
- `derived_metric`：`metric_grain`、`synonyms`
- `fact_field`：`semantic_role`（grain_key/dimension_key/measure/descriptive/filter/timestamp）、
  `unit`、`synonyms`、`is_nullable`、`value_domain`
- `v_metric_catalog` 同步新列；`001` 中指标目录改为 DROP+CREATE，避免旧列序升级失败
- `init-db.sh` 顺序：`016`（v1.5）→ `018`（v1.6）

## 重提结果

```text
scenario=6  fact=1
base_metric=8  derived_metric=1
fact_field=8（measure=4, descriptive/filter/dimension_key=4）
fact_dimension=2  scenario_fact=6
analytics pages=9（6 场景 + 1 事实 + 2 维度）
```

事实页现在分区：

- 粒度键
- 基础指标（指标 / 同义词别名 / 业务定义 / 公式 / 单位 / 聚合 / 可加性 / 过滤口径 / 编码）
- 派生指标（指标 / 同义词别名 / 业务定义 / 计算逻辑 / 单位 / 编码）
- 度量字段（字段 / 同义词别名 / 编码 / 类型 / 单位 / 说明）
- 描述字段（字段 / 同义词别名 / 编码 / 类型 / 语义角色 / 单位 / 枚举 / 说明）
- 维度键（语义）

示例：

```text
工具调用次数   count(tool_call_id)    次   additive
使用工具数     count(distinct tool_code) 个  non_additive
工具成功次数   count(tool_code) FILTER tool_success=true  次
工具平均耗时   avg(duration_ms)       ms   non_additive
工具返回字符数 sum(result_chars)      字符 additive
```

`fact_field` 度量字段（`semantic_role=measure`）：
`result_chars`、`duration_ms`、`args_chars`、`result_bytes`；
其定义直接复用对应基础指标的业务定义和单位。

基础指标、派生指标、度量字段、描述字段都渲染 `同义词/别名` 列。例如：

```text
工具调用次数  → 调用次数、工具使用次数、调用量
使用工具数    → 工具使用数、不同工具数
工具返回字符数 → 返回字符数、回传字符数
工具编码      → 工具代码、工具编号
```

## 提取修复

1. `count(col)` 必须保留聚合参数列，只有 `count(*)` 才回退主表粒度键；
   修复后 `工具成功次数/失败次数` 的公式、`measure_expression` 与
   `field_mapping.source_column` 一致（均为 `tool_code`）。
2. `count_distinct` 默认 `non_additive`；当前 `使用工具数` 已正确。
3. 同名“次数”指标在多个场景分别用 `count(tool_code)`/`count(tool_call_id)`
   表达行计数时，不再误报口径冲突；`count(DISTINCT col)` 仍按列区分。
4. 中文别名可通过 `answers.metrics.code` 指定可读 code；本次重提得到
   `tool_call_count`、`tool_distinct_count`、`tool_avg_latency` 等，而非 hash。
5. `sum/avg/min/max` 的物理数值列自动登记为 `fact_field(semantic_role=measure)`，
   并回填 `base_metric.measure_field_id`。

## 验证

```text
6 个 scenario_lookup: ok=true / count=1 / facts=1
mapping_lookup: mapped，primary=diag.agent_tool_call_fact
fact_match("使用工具数"): confident / fact_agent_tool_call
scenario_semantic_plan(B3): ready_to_apply=true / missing 全空 / warnings 0
场景边: basedOnFact=6, usesMcpService=6, factUsesDimension=2
事实页: 无物理表名（diag. 0 次命中）
```

静态回归：

```text
tests/test_analytics_config.py       全绿
tests/test_analytics_semantic.py     全绿（含度量字段/count 来源/可加性）
tests/test_analytics_fact_match.py   全绿
tests/test_analytics_ontology.py     全绿
tests/test_scenario_save.py          全绿
tests/test_scenario_semantic_batch_contract.py 全绿
tests/test_tools_contract.py         全绿
tests/test_no_business_semantics.py  全绿（域词 0）
```

## 备份/复现

- 重构前 analytics 备份：`state/analytics_pre_metric_refactor.dump`
- 答案补充：`state/reextract_answers.json`
- 重提脚本：`state/reextract_semantics.py`
- 最终计划（含同义词）：`state/reextract_synonyms.log`（plan `329fe0e4...`）

注意：Kb 页面是后端投影，前端未改代码；事实页正文已通过 DB/API 校验，
页面中不出现物理表名，物理映射仍走 `mapping_lookup`/管理台。
