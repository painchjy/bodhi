# 归因测试案例：指标表 + 明细表

## 文件

| 文件 | 用途 |
|---|---|
| `001_metric_table.sql` | 从现有 diag 数据创建 `diag.agent_tool_metric_daily`；只给 6 个字段 COMMENT |
| `002_metric_scenario.sql` | 指标表场景 SQL；无 COMMENT 字段用英文 alias |
| `003_detail_scenario.sql` | 明细场景 SQL，挂到现有 `fact_agent_tool_call` |
| `004_field_comments.json` | 场景 `sqlSemantics.field_comments`（Excel 两列粘贴） |
| `005_trace_expected.json` | 期望关系/operand/trace/验收断言 |

## 设计人员 Excel 格式

指标表字段定义表只维护两列：

| 字段名 | 中文注释 |
|---|---|
| agent_name | Agent 名称 |
| model_id | 模型 ID |
| tool_name | 工具名称 |
| category_name | 工具分类 |
| error_count | 失败次数 |
| total_result_chars | 返回字符总数 |
| total_result_bytes | 返回字节总数 |

把这两列直接转成 `004_field_comments.json` 的 `field_comments` 对象即可；
有 DDL COMMENT 的 6 个字段不用重复填写。

## 执行顺序（测试/内网重置库）

```text
1. psql -f 001_metric_table.sql
2. scenario_save(指标场景，source_sql=002_metric_scenario.sql)
3. scenario_save(明细场景，source_sql=003_detail_scenario.sql)
4. 把 004_field_comments.json 合并进指标场景的 sql_semantics
5. scenario_semantic_plan/apply（先指标、再明细；或 batch）
6. metric_trace_plan（relation/operand/trace 差异）
7. 用户确认后 metric_trace_apply(confirm=true, dry_run=false)
8. metric_trace_lookup + 事实页/图检查
```

## 关键期望

```text
指标事实：fact_agent_tool_metric_daily
明细事实：fact_agent_tool_call
关系：metric_to_detail，1:N，4 个 join key
派生指标：成功率 -> 成功次数/调用次数（2 个 operand）
metric_trace：>= 7 条
```

事实页必须出现 `## 溯源关系`、`## 运算数`，且不出现 `diag.`。

## 注意

- 指标表是测试/演示资产，放在 `diag`，不进入 analytics 配置表。
- 本案例不修改业务明细数据；`001_metric_table.sql` 只创建/重建指标表。
- `avg(avg_latency_ms)` 依赖指标表在 `metric_date,agent_id,model_id,tool_code` 粒度唯一；
  `001` 已建主键，场景 SQL 的 `-- grain` 必须一致。
