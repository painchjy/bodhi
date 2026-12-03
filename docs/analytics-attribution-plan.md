# 归因/溯源语义层设计 + 内网发布计划

> 状态：**已实施 019 + metric_trace_* + 本机 E2E；未打包/未内网发布**。  
> 基线：Schema v1.6（`018_metric_semantics.sql`）+ 本机 6 场景重建结果。  
> 目标：让“指标事实 → 明细事实”的归因路径成为可配置、可校验、可回放的一等语义对象。

---

## 1. 目标与非目标

### 目标

1. 新增 `fact_relation`：事实→事实的语义关系（典型：指标事实 → 明细事实）。
2. 新增 `derived_metric_operand`：派生指标的运算数（分子/分母/因子等）。
3. 新增 `metric_trace`：指标到明细事实/字段/关系的可执行溯源路径。
4. 智能体可通过 MCP 创建/校验/回放溯源关系，不直接写表。
5. 事实页正文展示 `## 溯源关系`，但不出现物理表名。
6. 用“一个指标表 + 一个明细表”的真实 diag 数据构造可重复测试案例。

### 非目标（本阶段不做）

- 不做任意 SQL 自动归因（只做场景语义 + 显式关系）。
- 不把物理表/列写进 wiki 页。
- 不把指标做成 OWL 实例类；指标仍以 analytics 配置表为准。
- 不做 BI 前端大改；只投影事实页/关系图。

---

## 2. 当前基础与边界

已有：

```text
fact / fact_table / fact_field
base_metric / derived_metric / field_mapping
dimension / fact_dimension
scenario / scenario_fact / scenario.sql_semantics
```

事实页已按以下分区渲染：

```text
粒度键
基础指标（定义/公式/单位/可加性/过滤/同义词）
派生指标（定义/表达式/单位/同义词）
度量字段 / 描述字段
维度键
```

缺口：

- `fact` 之间只有 `factUsesDimension`，没有“指标事实源自明细事实”的关系。
- 派生指标只有表达式文本，没有结构化 operand，无法做影响面/归因。
- 指标到明细的 join key、聚合表达式、证据场景没有落表。
- 页面无法展示“这个指标如何下钻到明细”。

---

## 3. Schema v1.7（019_attribution.sql）

### 3.1 `fact_relation`

语义层关系，不存物理列；join key 使用逻辑字段 code，物理列由 `field_mapping` 解析。

```sql
CREATE TABLE IF NOT EXISTS analytics.fact_relation (
    relation_id        text PRIMARY KEY,
    from_fact_id       text NOT NULL REFERENCES analytics.fact(fact_id) ON DELETE CASCADE,
    to_fact_id         text NOT NULL REFERENCES analytics.fact(fact_id) ON DELETE CASCADE,
    relation_type      text NOT NULL DEFAULT 'metric_to_detail'
                       CHECK (relation_type IN
                              ('metric_to_detail', 'detail_to_metric',
                               'rollup_of', 'related')),
    cardinality        text NOT NULL DEFAULT '1:N'
                       CHECK (cardinality IN ('1:1', '1:N', 'N:1', 'N:M')),
    join_keys          jsonb NOT NULL DEFAULT '[]'::jsonb,
    aggregation_note   text NOT NULL DEFAULT '',
    source_scenario_id text REFERENCES analytics.scenario(scenario_id) ON DELETE SET NULL,
    confidence         numeric(4,3) NOT NULL DEFAULT 1.0
                       CHECK (confidence >= 0 AND confidence <= 1),
    status             text NOT NULL DEFAULT 'active'
                       CHECK (status IN ('active', 'inactive')),
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (from_fact_id, to_fact_id, relation_type),
    CHECK (from_fact_id <> to_fact_id)
);
```

`join_keys` 示例：

```json
[
  {"from_field": "metric_date", "to_field": "event_date", "operator": "="},
  {"from_field": "agent_id",    "to_field": "agent_id",   "operator": "="},
  {"from_field": "model_id",    "to_field": "model_id",   "operator": "="},
  {"from_field": "tool_code",   "to_field": "tool_code",  "operator": "="}
]
```

### 3.2 `derived_metric_operand`

```sql
CREATE TABLE IF NOT EXISTS analytics.derived_metric_operand (
    derived_metric_id text NOT NULL
                      REFERENCES analytics.derived_metric(metric_id) ON DELETE CASCADE,
    ordinal           integer NOT NULL CHECK (ordinal > 0),
    operand_metric_id text NOT NULL,
    operand_kind      text NOT NULL
                      CHECK (operand_kind IN ('base_metric', 'derived_metric')),
    operand_role      text NOT NULL
                      CHECK (operand_role IN
                             ('numerator', 'denominator', 'minuend',
                              'subtrahend', 'factor', 'other')),
    coefficient       numeric NOT NULL DEFAULT 1,
    expression_piece  text NOT NULL DEFAULT '',
    PRIMARY KEY (derived_metric_id, ordinal),
    UNIQUE (derived_metric_id, operand_kind, operand_metric_id, operand_role)
);
```

`operand_metric_id` 是逻辑 ID，`operand_kind` 决定查 `base_metric` 还是 `derived_metric`；由工具校验，不建跨表多态 FK。

### 3.3 `metric_trace`

一条记录表示“某个指标到某条明细事实/字段/聚合表达式”的一条可执行路径。

```sql
CREATE TABLE IF NOT EXISTS analytics.metric_trace (
    trace_id               text PRIMARY KEY,
    metric_id              text NOT NULL,
    metric_kind            text NOT NULL
                           CHECK (metric_kind IN ('base_metric', 'derived_metric')),
    fact_id                text REFERENCES analytics.fact(fact_id) ON DELETE CASCADE,
    relation_id            text REFERENCES analytics.fact_relation(relation_id) ON DELETE CASCADE,
    detail_fact_id         text REFERENCES analytics.fact(fact_id) ON DELETE CASCADE,
    field_id               text REFERENCES analytics.fact_field(field_id) ON DELETE SET NULL,
    detail_field_id        text REFERENCES analytics.fact_field(field_id) ON DELETE SET NULL,
    operand_metric_id      text,
    operand_kind           text CHECK (operand_kind IN ('base_metric', 'derived_metric')),
    aggregation_expression text NOT NULL DEFAULT '',
    scenario_id            text REFERENCES analytics.scenario(scenario_id) ON DELETE SET NULL,
    path                   jsonb NOT NULL DEFAULT '[]'::jsonb,
    confidence             numeric(4,3) NOT NULL DEFAULT 1.0
                           CHECK (confidence >= 0 AND confidence <= 1),
    status                 text NOT NULL DEFAULT 'active'
                           CHECK (status IN ('active', 'inactive')),
    created_at             timestamptz NOT NULL DEFAULT now(),
    updated_at             timestamptz NOT NULL DEFAULT now(),
    UNIQUE (metric_id, metric_kind, relation_id, detail_field_id,
            aggregation_expression)
);
```

`path` 是展示/审计用的有序节点：

```json
[
  {"kind": "metric", "id": "bm_...", "name": "调用次数"},
  {"kind": "fact", "id": "fact_agent_tool_metric_daily"},
  {"kind": "relation", "id": "rel_metric_detail"},
  {"kind": "detail_fact", "id": "fact_agent_tool_call"},
  {"kind": "detail_field", "id": "ff_agent_tool_call_tool_call_id"}
]
```

### 3.4 视图与索引

```text
v_fact_relation        事实关系 + from/to code/name（019 已实现）
v_metric_trace         指标名/关系/明细事实/字段的只读接口（019 已实现）
v_metric_trace_path    递归展开 derived_metric_operand（后续 P2，未实现）
```

索引：

```text
fact_relation(from_fact_id), fact_relation(to_fact_id)
metric_trace(metric_id), metric_trace(fact_id), metric_trace(relation_id)
```

### 3.5 一致性约束（工具校验，DDL 只做基础约束）

- `fact_relation.from_fact_id != to_fact_id`
- `metric_trace.fact_id == relation.from_fact_id`
- `metric_trace.detail_fact_id == relation.to_fact_id`
- `metric_trace.metric_id` 必须是 active metric
- derived operand 不得形成环；不得引用 inactive metric
- join key 的 `from_field` / `to_field` 必须是对应 fact 的 active `fact_field.code`
- `metric_trace.aggregation_expression` 只能使用明细事实字段/聚合函数，不允许写物理表名


---

## 4. MCP 工具与智能体流程

### 4.1 新工具

| 工具 | 类型 | 作用 |
|---|---|---|
| `metric_trace_plan` | 只读 | 根据指标/事实/场景生成 `fact_relation`、`derived_metric_operand`、`metric_trace` 的差异计划 |
| `metric_trace_apply` | 写 | `confirm=true` + `plan_id` + `dry_run=false`，事务写三表并同步页面/图 |
| `metric_trace_lookup` | 只读 | 按 metric/fact 返回可执行溯源路径（关系、join key、聚合表达式、证据场景） |

`metric_trace_plan` 输入草案：

```json
{
  "metric_id": "bm_agent_tool_metric_daily_call_count",
  "fact_id": "fact_agent_tool_metric_daily",
  "detail_fact_id": "fact_agent_tool_call",
  "scenario_ids": ["sc_attr_metric", "sc_attr_detail"],
  "answers": {
    "relation": {
      "relation_type": "metric_to_detail",
      "cardinality": "1:N",
      "join_keys": [
        {"from_field": "metric_date", "to_field": "event_date"},
        {"from_field": "agent_id", "to_field": "agent_id"},
        {"from_field": "model_id", "to_field": "model_id"},
        {"from_field": "tool_code", "to_field": "tool_code"}
      ]
    },
    "traces": {
      "调用次数": {"detail_field": "tool_call_id", "aggregation_expression": "count(*)"}
    }
  }
}
```

### 4.2 智能体流程

```text
1. 读指标事实页 + 明细事实页（只读投影，无物理表）
2. 读两个场景的 sqlStatement / sqlSemantics
3. 调 metric_trace_plan：
   - 解析指标口径（base/derived）
   - 推导 join key（字段 code 级）
   - 推导明细聚合表达式
   - 检查 relation/operand/trace 是否已存在
4. ready_to_apply=false → 一次性向用户提问（缺 join key/聚合口径/字段）
5. 用户确认 → metric_trace_apply(confirm=true, dry_run=false)
6. 写后复核 metric_trace_lookup + fact page 正文
7. 输出：relation_id、trace 条数、可下钻明细 SQL 要素
```

禁止：

- 猜物理表名/列名；join key 只能引用 fact_field code。
- 跨事实直接写 `fact_relation` 而不给 join key。
- 对 derived metric 只写表达式文本而不写 operand。
- 无场景证据时给 `confidence=1.0`。

### 4.3 归因查询形态

`metric_trace_lookup` 返回后，智能体生成的明细 SQL 只使用：

```text
明细 fact 的字段/度量 + fact_relation.join_keys + metric_trace.aggregation_expression
```

不读取 `fact_relation` 里的物理表；物理表仍由 `mapping_lookup` 解析。

---

## 5. 页面与图

### 5.1 事实页

指标事实页新增：

```text
## 溯源关系
| 指标 | 明细事实 | 关系 | join keys | 明细聚合 | 证据场景 | 置信度 |
```

派生指标增加：

```text
## 运算数
| 运算数 | 类型 | 角色 | 系数 |
```

不渲染物理表/列。

### 5.2 图关系

新增对象属性：

```text
analytics:factRelation : Fact → Fact
```

`sync_pages` 从 `v_fact_relation` 重建边；`metric_trace` 不建指标节点，指标明细仍通过事实边表达。

### 5.3 审计

- `audit_scan` 增加 `T1`：metric_trace 指向 inactive metric/fact/relation。
- `T2`：fact_relation join key 不在两端 fact_field。
- `T3`：derived_metric_operand 环。
- 均默认 warning，不阻断已有页面。


---

## 6. 测试案例设计：指标表 + 明细表

案例目录（计划）：

```text
tests/agent_e2e/cases/attribution/
├─ 001_metric_table.sql
├─ 002_metric_scenario.sql
├─ 003_detail_scenario.sql
├─ 004_field_comments.json
├─ 005_trace_expected.json
└─ README.md
```

### 6.1 明细表

直接使用现有：

```text
diag.agent_tool_call_fact
grain: session_id, message_id, tool_call_id
```

不复制明细数据；它是现有 diag 视图。

### 6.2 指标表

新建 `diag.agent_tool_metric_daily`（测试库/内网重置后创建）：

```text
grain: metric_date, agent_id, model_id, tool_code
列：metric_date, agent_id, agent_name, model_id, tool_code,
    tool_name, category_name, call_count, success_count,
    error_count, avg_latency_ms, total_result_chars, total_result_bytes
```

从现有 diag 数据聚合：

```sql
count(*)                                      AS call_count
count(*) FILTER (WHERE tool_success)          AS success_count
count(*) FILTER (WHERE NOT tool_success)      AS error_count
avg(duration_ms)                              AS avg_latency_ms
sum(result_chars)                             AS total_result_chars
sum(result_bytes)                             AS total_result_bytes
```

### 6.3 “一半字段有中文 COMMENT”

DDL 只给 6 个字段加 COMMENT：

```text
metric_date        指标日期
agent_id           Agent ID
tool_code          工具编码
call_count         调用次数
success_count      成功次数
avg_latency_ms     平均耗时(ms)
```

其余 7 个字段**不加 COMMENT**：

```text
agent_name
model_id
tool_name
category_name
error_count
total_result_chars
total_result_bytes
```

### 6.4 场景 `sqlSemantics` 补充格式

为方便设计人员从 Excel 两列（字段名 / 中文注释）直接复制，新增约定：

```json
{
  "version": 1,
  "field_comments": {
    "agent_name": "Agent 名称",
    "model_id": "模型 ID",
    "tool_name": "工具名称",
    "category_name": "工具分类",
    "error_count": "失败次数",
    "total_result_chars": "返回字符总数",
    "total_result_bytes": "返回字节总数"
  }
}
```

`field_comments` 的键是 SQL/物理字段名，值是中文语义；plan 把它映射为字段 label/description。  
设计人员不需要写 JSON 结构，只需把 Excel 两列贴成上述对象。

### 6.5 指标场景 SQL

```sql
-- grain: metric_date, agent_id, model_id, tool_code
SELECT m.metric_date AS "指标日期",
       m.agent_id AS "Agent ID",
       m.agent_name AS agent_name,
       m.model_id AS model_id,
       m.tool_code AS "工具编码",
       m.tool_name AS tool_name,
       m.category_name AS category_name,
       sum(m.call_count) AS "调用次数",
       sum(m.success_count) AS "成功次数",
       sum(m.error_count) AS error_count,
       avg(m.avg_latency_ms) AS "平均耗时",
       sum(m.total_result_chars) AS total_result_chars,
       sum(m.total_result_bytes) AS total_result_bytes,
       sum(m.success_count)::numeric / NULLIF(sum(m.call_count), 0) AS "成功率"
  FROM diag.agent_tool_metric_daily m
 GROUP BY m.metric_date, m.agent_id, m.agent_name,
          m.model_id, m.tool_code, m.tool_name, m.category_name;
```

说明：

- 有 COMMENT 的字段用中文 alias（DDL 与场景一致）。
- 无 COMMENT 的字段用英文字段名 alias，由 `field_comments` 补中文。
- `成功率` 是派生指标，operand 为 `success_count` / `call_count`。

### 6.6 明细场景 SQL

```sql
-- grain: session_id, message_id, tool_call_id
SELECT f.event_date AS "日期",
       f.agent_id AS "Agent ID",
       f.model_id AS "模型 ID",
       f.tool_code AS "工具编码",
       f.tool_success AS "执行结果（true=成功，false=失败）",
       f.duration_ms AS "耗时",
       f.result_chars AS "返回字符数",
       f.result_bytes AS "返回字节数"
  FROM diag.agent_tool_call_fact f;
```

该场景挂到现有 `fact_agent_tool_call`，补充 join key 字段：
`event_date`、`agent_id`、`model_id`、`tool_code`。

### 6.7 期望事实与关系

```text
metric fact: fact_agent_tool_metric_daily
  grain metric_date, agent_id, model_id, tool_code
detail fact: fact_agent_tool_call
  grain session_id, message_id, tool_call_id

fact_relation:
  from = metric fact
  to   = detail fact
  type = metric_to_detail
  cardinality = 1:N
  join_keys =
    metric_date = event_date
    agent_id    = agent_id
    model_id    = model_id
    tool_code   = tool_code

derived_metric_operand:
  成功率 -> success_count (numerator)
  成功率 -> call_count   (denominator)

metric_trace（至少）:
  调用次数     count(*)
  成功次数     count(*) FILTER tool_success
  失败次数     count(*) FILTER NOT tool_success
  平均耗时     avg(duration_ms)
  返回字符总数 sum(result_chars)
  返回字节总数 sum(result_bytes)
  成功率       派生指标 -> operand trace
```

### 6.8 验收断言

```text
fact 数 = 2（指标事实 + 明细事实）
fact_relation 数 = 1
join_keys 数 = 4
base_metric 含 6 个指标（调用/成功/失败/平均耗时/字符/字节）
derived_metric 含 成功率
derived_metric_operand 数 = 2
metric_trace 数 >= 7
metric_trace_lookup 返回 relation + detail fact + 明细聚合表达式
事实页出现 “## 溯源关系” 和 “## 运算数”
事实页不出现物理表名
```

### 6.9 智能体 E2E 用例

```text
会话输入：
“指标表 fact_agent_tool_metric_daily 的调用次数下降了，帮我下钻到明细；
 用场景 sc_attr_metric / sc_attr_detail 的语义，创建指标到明细的溯源关系。”

期望工具序列：
scenario_lookup / mapping_lookup
metric_trace_plan
metric_trace_apply(confirm=true, dry_run=false)
metric_trace_lookup

期望输出：
relation_id、7 条 trace、可下钻 SQL（detail fact + join keys + aggregation）
```

会话中必须能看到 `metric_trace_plan` 的问题清单和用户确认；不能直接写库。


---

## 7. 内网发布计划

前提：内网允许**全量重置 analytics 配置与 analytics 页面**；业务 diag 数据保留；语义层由设计人员按场景重新提取。

### 7.1 版本与分支

```text
版本：v1.7
迁移：sql/analytics/019_attribution.sql
代码：ke_trace.py + bodhi-mcp handlers + ke_analytics 页面投影
包：02-mcp-server（含 SQL/工具/页面投影）
```

### 7.2 发布前准备（T-2 天）

1. 备份：
   - `pg_dump -n analytics -Fc`；
   - KB 导出 zip；
   - 当前 `mcp_service` / 平台 MCP 服务配置快照。
2. 在克隆库/克隆 KB 跑完整 E2E（指标表+明细表+8 场景+trace）。
3. 冻结 019 的 DDL 与 `field_comments` 契约（场景不写回 answers）；更新 `docs/analytics.md`、任务页 `skos:note`。
4. 准备内网回滚脚本：恢复 analytics dump + KB zip + 02 包旧版本。

### 7.3 发布步骤（T 日，维护窗口）

```text
1. 停止 bodhi-mcp / analytics-admin 写入
2. 执行 019_attribution.sql（只加表/视图/索引，幂等）
3. 编译本体并灌入 Neo4j：
   `python tools/ontology-compiler/compile.py compile`
   → `artifacts/neo4j/10_ontology.cypher` → Neo4j
   （否则 `analytics:factRelation` 会报 unknown_relation）
4. 重启 bodhi-mcp；selfcheck 工具数（52 + 3 = 55）
5. 重置 analytics 配置（保留 mcp_service）：
   - TRUNCATE 业务配置表；或按 019 兼容只清 fact/scenario/metric/trace
6. 清理 analytics 投影页（audit_purge；保留 index/任务页）
7. 创建测试指标表：001_metric_table.sql（从 diag 聚合）
8. 创建/恢复 8 个场景：
   - 原 6 个场景（明细/工具/维度）
   - sc_attr_metric（指标场景）
   - sc_attr_detail（明细场景）
9. 设计人员用智能体按场景重新提取：
   - 6 个原场景：scenario_semantic_plan/apply
   - sc_attr_metric / sc_attr_detail：同上
10. 智能体创建溯源：
    - metric_trace_plan（只读）
    - 用户确认
    - metric_trace_apply（confirm=true, dry_run=false）
11. 验证 + 解除写入冻结
```

### 7.4 验证清单（发布门禁）

```text
[ ] 019 表/视图存在，init-db 顺序 018 -> 019
[ ] mcp selfcheck 55 工具；metric_trace_* 可见
[ ] 8 个 scenario_lookup ok=true；无 missing
[ ] 指标事实 fact_agent_tool_metric_daily 存在
[ ] 明细事实 fact_agent_tool_call 存在
[ ] fact_relation = 1，join_keys = 4
[ ] derived_metric_operand = 2
[ ] metric_trace >= 7
[ ] metric_trace_lookup 返回 detail fact + aggregation
[ ] 事实页有 ## 溯源关系 / ## 运算数，且无 diag.
[ ] 图边 factRelation = 1
[ ] 旧数据备份可恢复
```

### 7.5 回滚

```text
1. 停服务
2. pg_restore 发布前 analytics dump
3. 恢复 KB zip（页面/版本）
4. 回退 02 包到上一版本
5. 启动服务；selfcheck 52 工具
6. 注意：019 新表可保留（无旧代码引用），无需 DROP；如必须清理，按 019 反向脚本。
```

### 7.6 时间与角色

| 阶段 | 内容 | 预估 |
|---|---|---|
| S1 | 019 DDL + 视图 + 单元测试 | 1 天 |
| S2 | ke_trace + MCP 工具 + 页面 | 2–3 天 |
| S3 | 测试案例 + 克隆 E2E | 1–2 天 |
| S4 | 内网演练（重置+重提） | 1 天 |
| S5 | 正式发布/验收 | 0.5 天 |

角色：语义层开发（schema/tools）、设计人员（field_comments/场景语义）、测试（E2E/回滚）、发布窗口 owner。

---

## 8. 非阻断项同批处理

| 项 | 处理建议 | 优先级 |
|---|---|---|
| `sql_semantics` 只保留 field_comments | 不把 answers 写回场景；页面 `analytics:sqlSemantics` 只显示字段名→中文注释 | P0 |
| primary 自动降级 | 新增 primary 时若已有 primary，旧 primary 自动降为 secondary 或阻断；建议阻断+显式确认 | P1 |
| `page_attributes_set/page_copy` 守卫 | 禁止对 analytics canonical 页直接改属性/复制，统一走 `sync_pages` | P1 |
| `field_comments` 支持 | `sqlSemantics.field_comments` 合并为 labels/description；案例 6.4 | P0（案例依赖） |
| trace 页面/图 | `## 溯源关系` + `analytics:factRelation` 边 | P1 |
| metric_trace 审计 | inactive/orphan/cycle 三类 warning | P2 |
| 旧页/重复页 | `audit_purge` 交接；canonical slug 唯一 | P2 |

建议把 `field_comments` 与 019 同批（案例必需）；写回/primary/守卫放同一发布包，避免二次升级。

---

## 9. 风险

| 风险 | 缓解 |
|---|---|
| join key 选错（日期/模型粒度） | plan 必须回显 join key + cardinality，用户确认；trace 记录 confidence/evidence |
| 指标表 `avg(avg_latency_ms)` 在非唯一 grain 下不准 | 指标表加唯一键；场景声明 `-- grain`；plan 校验 grain 与 group by |
| 重置导致旧语义丢失 | 发布前备份 + 8 场景 SQL/field_comments 入库 + 重提 checklist |
| 物理表名泄漏到页面 | 页面只渲染 relation/field code；测试断言 `diag.` 0 次 |
| 派生指标环 | apply 前 DFS 检查；cycle 直接 blocking |
| 内网无 pytest | 以 MCP/selfcheck + 自定义静态测试为门禁；E2E 用真实会话 |

---

## 10. 交付物清单

```text
docs/analytics-attribution-plan.md                  本设计/发布计划
sql/analytics/019_attribution.sql                  三表 + 视图 + 索引
tools/ke-core/ke_trace.py                          plan/apply/lookup 纯函数
tools/bodhi-mcp/srv/handlers/trace.py              MCP handlers
tools/bodhi-mcp/srv/schemas.py                     3 个工具 schema
tools/ke-core/ke_analytics.py                      事实页溯源投影 + 图边
docs/ontology/自助分析完整版.ttl                    analytics:factRelation
tests/agent_e2e/cases/attribution/*                 指标表/两场景/字段注释/期望
tests/test_analytics_trace.py                      静态回归
tests/agent_e2e/test_attribution_e2e.py            真实会话 E2E（gated）
deploy/packages/02-mcp-server/init-db.sh            019 顺序
```

---

## 11. 建议决策点（发布前必须确认）

1. `fact_relation` 的 from/to 方向固定为“指标事实 → 明细事实”，是否同意？
2. `metric_trace` 一条记录表示一条明细路径（而非图节点表），是否同意？
3. `field_comments` 作为 `sqlSemantics` 顶层键，Excel 两列直接贴，是否同意？
4. 内网重置是否保留 `mcp_service` 和旧 KB 页面备份？
5. 发布窗口是否允许停写 30–60 分钟？

