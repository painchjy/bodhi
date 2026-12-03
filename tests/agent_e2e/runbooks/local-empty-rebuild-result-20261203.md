# 本机 bodhi 运行监控分析 · 空库重建结果（2026-12-03）

## 结论

**PASS**：清空 analytics 配置与 analytics 投影页后，用真实 `智能问数-空库E2E`
（克隆自 `智能问数（智能体运行状态监控）`，保留 2 个 MCP 服务）逐步创建 6 个场景，
全部经 `scenario_save → validate → plan → apply` 写入并收敛；会话可回看，工具调用可见。

> 两个 `__pytest_scope_agent__` 是 quick-answer 测试夹具（无工具），本次未使用；
> E2E 使用独立的 `智能问数-空库E2E`（agent_id `940153b4-1dbf-459f-bf6a-0bbb62f7979d`）。

## 备份

| 对象 | 路径 |
|---|---|
| 知识库导出 | `exports/pre-rebuild-20261203-20261203-210330.zip`（27 页 / 1365 revisions / 26 图节点 / 42 边） |
| analytics schema | `state/analytics_pre_rebuild.dump` |
| 原智能问数配置 | `state/agent_before_rebuild.json` |

## 清空范围

- 删除 KB 内 20 个 analytics 投影页（6 维 / 3 事实 / 9 场景 / 1 分析案例 / 1 MCP 服务页）；
- 保留 7 页：`index`、1 个 activity、5 个任务页（含 `bpmn/task/从标准取数场景提取语义层`）；
- `TRUNCATE analytics` 配置表（scenario/fact/dimension/metrics/binding/mapping 等），
  保留 `mcp_service` 中 active `agent_diag` 与 inactive demo 行；
- 执行 `017_scenario_sql_semantics.sql`：`scenario.semantic_json` → `sql_semantics`。

## 会话回看

| 会话 ID | 内容 | 消息数 |
|---|---|---|
| `8d727393-39a9-423a-968f-65e508db19c6` | A1-A3（空库首场景 / 复用事实 / 派生指标） | 8 |
| `98aeabcb-ab3a-4547-a7b9-182697866ba3` | B1-B3（1 层维度 / 增量字段 / 2 层晚建） | 8 |
| `869b4fc7-f8a9-4802-909e-4866bb13cc17` | B3 re-plan（2 层维度已建后补 fact_dimension） | 2 |

会话中的工具调用（节选）：

```text
mcp_bodhi_ontology_scenario_save
mcp_bodhi_ontology_scenario_semantic_validate
mcp_bodhi_ontology_scenario_semantic_plan
mcp_bodhi_ontology_scenario_semantic_apply
mcp_bodhi_ontology_mapping_lookup
mcp_bodhi_ontology_scenario_lookup
```

前端路径：智能体 `智能问数-空库E2E` → 会话标题 `empty-rebuild-20261203`。

## 场景与语义层结果

| scenario_id | 名称 | 关键结果 |
|---|---|---|
| `sc_0f0723ba1fec` | E2E 工具返回体量/成功率（空库首个场景） | 空库自动建 fact/fact_table/binding；3 基础指标 |
| `sc_586967c0b662` | E2E 工具失败分布/平均耗时（复用事实） | 复用事实；+2 基础指标 +1 字段 |
| `sc_f9157ae5f3f2` | E2E 单次平均返回字符数（复用事实 + 派生指标） | +1 派生指标（`dm_42c07d27`） |
| `sc_187290ca6a07` | E2E 工具使用频次（1 层工具维度） | fact_dimension → `dim_tool_category_1level` |
| `sc_67434fd2f218` | E2E 工具参数/返回体量（1 层维度 + 增量字段） | +2 基础指标（args_chars/result_bytes）+1 字段 |
| `sc_dab635091240` | E2E 问题分类工具使用（2 层维度，后建） | +1 基础指标；晚建维度后补 fact_dimension |

最终计数：

```text
scenario=6  fact=1  dimension=2
base_metric=8  derived_metric=1  fact_dimension=2
analytics pages=9 + MCP service page=1
```

图边（Neo4j）：

```text
scenarioBasedOnFact=6
scenarioUsesMcpService=6
factUsesDimension=2
objectUsesMcpService=3
```

## 本轮发现并修复

1. **count(DISTINCT col) 映射错误**  
   B3 的 `count(DISTINCT f.tool_code)` 一度映射到主表粒度键 `tool_call_id`。
   修复 `_metric_source`：仅 `count(*)` 回退粒度键，`count(DISTINCT col)` 必须保留 arg 列；
   现场 `bm_agent_tool_call_bm_629a422f` 的 `source_column` 已修为 `tool_code`。

2. **场景页先写、事实/服务页后同步导致关系边 missing_page**  
   `_apply_canonical_pages` 改为把 `scenario` 一并交给 `sync_pages_affected` 先建场景节点，
   再写带校验/清理附注的 canonical 页；A1-A3 旧页已用管理台 `/api/sync` 补边，
   当前 6/6 场景来源事实边、6/6 场景服务边齐全。

3. **1 层维度字段映射补全**  
   早建维度最初只有 `tool_code` 映射；已补 `tool_name`、`category_name`，
   `dimension_column_unmapped` 告警消除。

## 注意

- 本机 KB 已从“27 页 + 9 场景”重建为“7 基础页 + 10 analytics 页 + 6 场景”；
- 恢复备份：`kb_import(source=<zip>)` + `pg_restore` analytics dump；
- `scenario` 表当前列为 `sql_semantics`（页面属性仍为 `analytics:sqlSemantics`）；
- 会话前端若仍显示空白，请确认打开的是上述会话 ID，而不是两个 pytest quick-answer 夹具会话。
