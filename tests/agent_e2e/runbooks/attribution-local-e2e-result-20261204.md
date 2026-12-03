# 归因/溯源本机 E2E 结果（2026-12-04）

## 结论

**PASS（后端 E2E）**：019 已应用，`metric_trace_plan/apply/lookup` 已上线；
从“指标表 + 明细表”两个场景提取语义，并由智能体工具链写入：

- `fact_relation` = 1（4 个 join key）
- `derived_metric_operand` = 2
- `metric_trace` = 7
- 事实页出现「溯源关系 / 指标溯源 / 运算数」

**未打包、未内网发布**；等待前端人工检查。

## 数据与场景

指标表：

```text
diag.agent_tool_metric_daily
rows = 881
grain = metric_date, agent_id, model_id, tool_code
```

- 13 列，其中 6 列有中文 COMMENT；
- 7 列由 `sqlSemantics.field_comments` 补齐（Excel 两列格式）；
- 明细表继续使用 `diag.agent_tool_call_fact`。

场景：

```text
sc_attr_metric  归因-指标表场景
sc_attr_detail  归因-明细场景
```

事实：

```text
fact_agent_tool_metric_daily  (指标事实)
fact_agent_tool_call          (明细事实)
```

## 语义层结果

```text
base_metric = 6
derived_metric = 1（成功率）
metric fact_field = 13
detail fact_field = 13（含 tool_call_id）
```

指标：

```text
调用次数 / 成功次数 / 失败次数 / 平均耗时 / 返回字符总数 / 返回字节总数
成功率 = 成功次数 / 调用次数
```

## 关系与 trace

```text
metric plan/apply: 800084f1...（本机首次）
detail plan/apply: 6f2f2aac...（补 tool_call_id 后）
trace plan/apply: dcab20f7...（最终 7 条 trace）
relation_id = rel_agent_tool_metric_to_detail
from_fact  = fact_agent_tool_metric_daily
to_fact    = fact_agent_tool_call
type       = metric_to_detail
cardinality= 1:N
join_keys  = metric_date=event_date, agent_id=agent_id,
             model_id=model_id, tool_code=tool_code
```

`metric_trace`：

```text
调用次数     count(*)
成功次数     count(*) FILTER (WHERE tool_success)
失败次数     count(*) FILTER (WHERE NOT tool_success)
平均耗时     avg(duration_ms)
返回字符总数 sum(result_chars)
返回字节总数 sum(result_bytes)
成功率       derived:成功次数/调用次数
```

`metric_trace_lookup(fact_id=fact_agent_tool_metric_daily)`：

```text
count = 7
relations[0].join_keys = 4
traces[].detail_field_code = tool_call_id / duration_ms / result_chars / result_bytes
```

## 工具链验证

```text
selfcheck: 55 tools（含 metric_trace_plan/apply/lookup）
scenario_semantic_plan(metric): ready_to_apply=true
scenario_semantic_apply(metric): applied=true
scenario_semantic_plan(detail): ready_to_apply=true
scenario_semantic_apply(detail): applied=true
metric_trace_plan: ready_to_apply=true, traces=7
metric_trace_apply: applied=true, operand_count=2, trace_count=7
sync edges: written=23, violations=[]
```

## 页面/图

事实页 `analytics/fact/agent_tool_metric_daily` 已同步：

```text
## 溯源关系
## 指标溯源
## 运算数
```

页面不出现 `diag.` 物理表名。

图边 `analytics:factRelation` 已通过 ontology 校验；本机需先编译 TTL 并把
`artifacts/neo4j/10_ontology.cypher` 灌入 Neo4j（本次已做）。

## 本轮两个修复

1. 管理台 `TABLES` 增加 `fact_relation` / `derived_metric_operand` / `metric_trace`；
   重启后 `/api/schema` 返回 21 张表，3 张新表可浏览/编辑。
2. `scenario_semantic_apply` 不再写回 `sql_semantics.answers`；两个归因场景已清理：
   - `sc_attr_metric`：只保留 `version + field_comments`
   - `sc_attr_detail`：只保留 `version`
   页面 `analytics:sqlSemantics` 不再含 answers。

## 尚未做

1. 前端人工检查（用户执行）。
2. 02 包打包（等前端通过后执行）。
3. 内网全量重置与手工重提（按 `docs/analytics-attribution-plan.md` §7）。
