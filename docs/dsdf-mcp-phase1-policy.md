# dsdf-mcp Phase I：策略校验（简化版）

## 1. 目标

Phase I 只解决一个问题：**三个工具的授权范围必须由同一份可配置策略决定**。

- `list_tables` 只展示策略允许的表；
- `describe_table` 只能查看策略允许的表；
- `run_select` 只能查询策略允许的表（含 CTE/JOIN/子查询/UNION/视图展开后的真实表）。

策略文件是唯一授权来源。改策略 + 重启服务即可改变授权范围。

## 2. 范围

### 做

- 策略文件加载、校验、默认拒绝、deny 覆盖 allow；
- `list_tables` 按策略过滤；
- `describe_table` 按策略校验；
- `run_select` 用 `EXPLAIN (VERBOSE, FORMAT JSON)` 提取真实表引用后逐表校验；
- `run_select` 结果级行过滤（`row_filters`，Phase I 简化模式，见第 5 节「行过滤：结果级 WHERE guard」）；
- 只读、单语句、行数上限、`statement_timeout`；
- 允许/拒绝/调用结构化日志；
- 健康检查暴露 `policy_version` / `policy_file`，用于识别旧进程；
- 单元测试、打包、安装、自检、README。

### 不做（留给 Phase II+）

- API Key / 服务认证；
- Scope Ticket / “必须先 list_tables”；
- 用户、会话、角色、任务上下文；
- WeKnora 改造；
- 数据库最小权限 / RLS；
- `analytics-admin` 策略管理台；
- 列脱敏；
- 严格行级安全与多表各自的行级谓词（Phase I 只做结果级 guard，不是 DB RLS）。

## 3. 安全边界（必须明确）

Phase I **不是用户级授权，也不是服务认证**。它只保证：

> 任何能调用 dsdf-mcp 的请求，只能访问策略文件允许的表。

因此 Phase I 上线前提：

- 8772 只对 WeKnora 所在主机/容器网络开放，禁止用户浏览器或办公网直接访问；
- 策略文件 root 所有、只读，进程用户可读；
- 不同 Agent 需要不同范围时，部署多个 dsdf-mcp 实例（不同端口 + 不同策略文件），分别注册；
- 若 8772 对不可信网络开放，必须等 Phase II 的 API Key/票据。

## 4. 策略文件

运行路径：`/etc/dsdf-mcp-policy.json`（可用 `DSDF_POLICY_FILE` 覆盖）。  
仓库模板：`deploy/services/dsdf-mcp/policy.example.json`。

```json
{
  "version": 1,
  "default_schema": "diag",
  "allow": ["diag.*"],
  "deny": [],
  "row_filters": [
    {"table": "diag.tool_dimension", "where": "category_code = 'runtime_control'"},
    {"table": "diag.*", "where": "is_pending = false"}
  ],
  "limits": {
    "max_rows": 200,
    "max_rows_hard": 1000,
    "statement_timeout_ms": 15000
  },
  "sql": {
    "deny_schemas": ["pg_catalog", "information_schema", "public"],
    "deny_functions": ["pg_read_file", "pg_sleep", "set_config"],
    "allow_functions": ["jsonb_array_elements", "jsonb_each", "unnest"]
  }
}
```

规则：

- `allow` / `deny` 每项为 `schema.*` 或 `schema.table`；
- `schema` 必须是简单标识符；`*` 只能出现在表名位置；
- `deny` 优先于 `allow`；
- `allow` 为空 = 拒绝所有；
- `default_schema` 必须在允许的 schema 集合内；
- `row_filters` 每项为 `{"table": "schema.*|schema.table", "where": "单条布尔谓词"}`；`table` 与 allow/deny 同一套模式校验；`where` 拒绝空串、`;`、`--`、`/*`、`*/`；多个匹配用 `AND` 连接；`where` 文本可能含敏感常量，不写日志、不进 `/health`、不由 selfcheck 打印；
- `sql.deny_functions` 是危险函数黑名单（默认已包含 `pg_read_file` / `pg_sleep` / `set_config` 等）；它是辅助防线，不是 SQL 防火墙，**必须使用非 superuser 只读数据库账号**；
- `sql.allow_functions` 是允许的 `pg_catalog` 内置函数扫描白名单（默认含 `jsonb_array_elements` / `jsonb_each` / `unnest` 等）；自定义函数/其他 schema 的同名函数仍拒绝；
- 策略缺失/JSON 非法/模式非法/row filter 非法 → 服务启动失败（fail closed）；
- `version` 仅用于日志和排错；Phase I 不做票据版本校验；
- 策略修改后 `sudo bash deploy/dev/wsl-dsdf-up.sh up`（内部 stop → reset-failed → 清端口 → start）生效。

## 5. 工具行为

### list_tables

1. 从策略推导允许的 schema 集合；
2. 查询 `information_schema.tables`；
3. 用 `allow/deny` 逐表过滤；
4. `keyword` 只过滤展示，不改变授权范围；
5. 返回原有结构（`ok/service/tables/count`），不新增 ticket。
6. 视图按展开后的真实表判定：策略需同时允许视图引用的基表；分区表同理，策略需覆盖实际扫描的分区。例：`diag` 下的视图可能展开到 `public` 基表 + `pg_catalog` 内置函数，需把基表加入 `allow` 并把 `public` 从 `deny_schemas` 移除（或改用 Phase II 的视图级策略）。

### describe_table

1. `schema` 缺省时使用策略 `default_schema`；
2. 校验 `schema.table` 在允许范围且未被 deny；
3. 不在范围 → 统一返回 `TABLE_OUT_OF_SCOPE`（不区分“存在但无权限”和“不存在”）；
4. 在范围 → 查 `information_schema.columns`。

### run_select

1. 保留现有只读/单语句/长度/关键字预检；
2. 用 `EXPLAIN (VERBOSE, FORMAT JSON) <sql>` 获取执行计划；
3. 递归解析计划，收集 `Schema + Relation Name`；
4. 每个 relation 必须 `allow` 且未 `deny`；系统 schema 一律拒绝；
5. 出现 `Function Scan` 默认拒绝（避免函数内部绕过表校验）；
6. `max_rows` 上限取策略 `max_rows_hard`；
7. 执行时设置 `search_path`（策略 schema + `pg_catalog`）和 `statement_timeout`；
8. 收集命中 relation 的 `row_filters`：没有匹配 → `SELECT * FROM (<sql>) AS _analytics_q LIMIT max_rows+1`（原逻辑）；有匹配 → 结果级 WHERE guard（见下；Phase II-B 起改为必需谓词校验）；
9. 任一表越权 → `TABLE_OUT_OF_SCOPE`，不连库执行。

### 行过滤：结果级 WHERE guard（Phase I，已被 Phase II-B 取代）

> **已被取代（2026-11-30）**：Phase II-B 起 `row_filters` 改为**必需谓词校验**——命中策略表的每个基表/别名都要在自己的 `WHERE` / `JOIN ... ON` 中满足谓词，MCP 不再包外层 `WHERE`，聚合/`GROUP BY`/`DISTINCT`/`LIMIT` 也不再被拒；错误码改为 `ROW_FILTER_NOT_SATISFIED` / `ROW_FILTER_INVALID`。下文描述仅用于理解 Phase I 的历史行为，现行语义见 `docs/dsdf-mcp-phase2-ticket.md` §12.2 / §14 与 `deploy/services/dsdf-mcp/README.md`。

命中 `row_filters` 时：

1. 先递归检查 EXPLAIN 计划节点类型；出现 `Aggregate` / `Group`（含 `HashAggregate` / `GroupAggregate`）/ `WindowAgg` / `Unique` / `SetOp` / `Limit` → `ROW_FILTER_UNSUPPORTED_PLAN`，不执行；
2. 执行 `SELECT * FROM (<用户 SQL>) AS _dsdf_policy_q WHERE (<f1>) AND (<f2>) LIMIT max_rows+1`；
3. WHERE 列缺失/歧义导致数据库报错 → `ROW_FILTER_NOT_APPLICABLE: <sanitized>`，只回列名级提示（不含谓词常量），**绝不放行未过滤结果**；
4. 日志只记录 `row_filter_count` 和命中的表，不记录 `where` 表达式；
5. `list_tables` / `describe_table` 不应用 row filter（元数据/DDL 范围）。

**明确边界**：这是结果级 guard，不是数据库行级安全。它：

- 不能保护绕过 MCP 的直连；
- 不能表达 `A` 表看自己的行、`B` 表看别的行这类多表语义（只对最终结果集过滤）；
- 与聚合/分组/去重/集合运算/`LIMIT` 冲突（已拒绝），因此报表类 SQL 需在无 row filter 的实例上运行，或等 Phase II/DB RLS。

### EXPLAIN 兼容性

- 目标 DWS 必须支持 `EXPLAIN (VERBOSE, FORMAT JSON)`；
- 内网验收第一步先验证该语法与 JSON 字段（`Schema`/`Relation Name`）；
- 计划里出现 Scan 节点但找不到 `Relation Name`/`Schema`、或缺少 `Node Type` → 拒绝（fail closed）；
- 若不支持，Phase I 暂停并要求改用解析器方案（Phase II），**不要降级为纯正则**；
- 函数黑名单只能挡常见写法；带注释/引号的绕过仍需靠非 superuser 只读账号兜底；
- `Function Scan` 只放行 `sql.allow_functions` 中且 schema 为 `pg_catalog`（或计划未标 schema）的内置函数；用户自定义函数、其他 schema 同名函数一律拒绝。

## 6. 健康检查、日志与重启

### /health

```json
{"ok":true,"server":"dsdf-mcp","tools":3,"policy_version":1,"policy_file":"/etc/dsdf-mcp-policy.json"}
```

`policy_version` / `policy_file` 是“是否命中新进程”的判据；缺任意一个就说明端口上仍是旧代码（旧进程），策略不会生效。

### 日志（stdout → /var/log/dsdf-mcp.log）

日志统一走 `logging` 的 stdout（`logging.basicConfig(stream=sys.stdout)`），由 systemd `StandardOutput=append:/var/log/dsdf-mcp.log` 收集；启动失败等致命错误仍写 stderr。

| event | 触发 | 字段 |
|---|---|---|
| `policy_loaded` | 启动 | `policy_file` / `version` / `allowed_schemas` / `row_filters`（pattern） / `limits` |
| `policy_decision` | 每次工具授权判定 | `tool` / `decision` / `reason` / `tables` / `policy_version` / `row_filter_count`（命中 row filter 时） |
| `tool_call` | 每次 `tools/call` | `tool` / `is_error` / `duration_ms` / `policy_version` |

```json
{"event":"policy_decision","tool":"run_select","decision":"deny","reason":"table_out_of_scope","tables":["analytics.fact_sales"],"policy_version":1}
{"event":"tool_call","tool":"run_select","is_error":false,"duration_ms":38,"policy_version":1}
```

不记录 SQL 明文、工具参数、row filter 谓词及其常量、数据库口令、连接串。

### 重启（root）

```bash
sudo bash deploy/dev/wsl-dsdf-up.sh up      # stop → reset-failed → 清 8772 旧监听 → start → 校验 health
sudo bash deploy/dev/wsl-dsdf-up.sh status  # 只读检查；无 policy_version 时明确提示旧进程
```

脚本必须先 `systemctl stop`、`systemctl reset-failed`、清理仍监听 8772 的旧进程，再 `systemctl start`（不要用 `restart` 叠加旧进程）；否则旧的手工进程继续持有端口，前端命中旧代码。

## 7. 验收

### 功能

1. 策略 `diag.*`：`list_tables` 只返回 diag 表；
2. `describe_table(diag.*)` 成功；`describe_table(analytics.fact_sales)` 拒绝；
3. `run_select` 查 diag 表成功；查 `analytics.fact_sales` 拒绝；
4. `JOIN`/CTE/子查询/`UNION` 引用范围外表均拒绝；
5. `SELECT * FROM pg_tables` 拒绝；
6. 改策略为 `["diag.*","analytics.fact_sales"]` + 重启后，list/describe/run 均放行该表；改回后立即拒绝；
7. deny 覆盖 allow：`allow: ["diag.*"]`, `deny: ["diag.secret_table"]`（Phase I 只支持精确表名，不支持前缀通配），list 不出现、describe/run 拒绝；
8. `max_rows`、`max_rows_hard`、`statement_timeout_ms` 生效；
9. 策略缺失/非法时服务启动失败；
10. `selfcheck.py --policy ...` 能解析策略；`--check-db` 校验策略表存在且有 SELECT 权限，并拒绝 superuser 账号；自检打印 row filter 条数与 pattern（不打印 where）；
11. `row_filters` 生效：`run_select SELECT * FROM <受控表>` 行数/内容被过滤；改 `where` + 重启后结果随之变化；`row_filter_count` 出现在回执与日志；
12. （Phase I 记录，Phase II-B 起不再适用）命中 row filter 时，`GROUP BY` / 聚合 / `DISTINCT` / `UNION` / `LIMIT` 一律 `ROW_FILTER_UNSUPPORTED_PLAN`；谓词列不存在 → `ROW_FILTER_NOT_APPLICABLE` 且不返回原始结果；现行语义见 `docs/dsdf-mcp-phase2-ticket.md` §14；
13. `/health` 含 `policy_version`、`policy_file`；`/var/log/dsdf-mcp.log`（stdout）含 `policy_loaded` / `tool_call` / `policy_decision`，且不含 SQL 明文、参数或 where 常量。

### 绕过用例

- 大小写/引号：`SELECT * FROM "analytics"."fact_sales"`
- 注释：`SELECT * FROM /*x*/ analytics.fact_sales`
- CTE：`WITH x AS (SELECT * FROM analytics.fact_sales) SELECT * FROM x`
- JOIN：`SELECT * FROM diag.a JOIN analytics.fact_sales b ON true`
- 子查询/UNION
- 视图展开到范围外表
- `pg_catalog.pg_tables` / 无限定 `pg_tables`
- 多语句、DML/DDL、`SET search_path`
- `generate_series` 等 Function Scan

### E2E

- WeKnora 会话：list 只看到策略表；describe/run 范围外表被拒绝；错误信息能让 Agent 理解并改查允许表。

## 8. 本机真实 MCP API 验证（2026-11-29）

用同一份 `/etc/dsdf-mcp.env` 和 JDBC JAR，在 `127.0.0.1:8773` 启动临时实例，调用真实 MCP HTTP：

- DWS 支持 `EXPLAIN (VERBOSE, FORMAT JSON)`；`SELECT 1` 正常返回；
- `list_tables` 只返回 `diag` 表；
- `describe_table(diag.tool_dimension)` 成功；`describe_table(analytics.fact_sales)` → `TABLE_OUT_OF_SCOPE`；
- `run_select(diag.tool_dimension)` 成功；
- `run_select(pg_catalog.pg_class)` / `information_schema` / CTE 引用系统表 → `TABLE_OUT_OF_SCOPE`；
- `run_select(pg_sleep(...))` → `SQL_FUNCTION_NOT_ALLOWED`；
- `diag.agent_tool_call_fact` 是视图，展开为 `public.messages`、`public.custom_agents`、`diag.tool_dimension` + `pg_catalog.jsonb_array_elements`；在 `diag.*` 策略下返回
  `TABLE_OUT_OF_SCOPE: public.custom_agents, public.messages`。这是**预期行为**：要查该视图，需把两个 `public` 基表加入 `allow` 并从 `deny_schemas` 移除 `public`；如果要求“只允许视图、不允许基表”，需要 Phase II 的视图级策略/DB 视图授权。

### 8.1 策略生效、row_filters 与日志（2026-11-29 本轮）

临时实例（8773）使用真实 DWS；每轮改策略都重启并确认 `/health` 的 `policy_version` / `policy_file` 变化（下表为 Phase I 历史记录；v12/v13 的 row filter 行为已被 Phase II-B 的必需谓词校验取代）：

| 策略 | 行为 |
|---|---|
| v1，`allow=["diag.*"]`，无 row filter | `list_tables` → 6 张 diag 表；`describe_table(tool_dimension)` → 7 列；`describe_table(fact_sales, analytics)` → `TABLE_OUT_OF_SCOPE`；`run_select SELECT * FROM diag.tool_dimension` → **52 行**，`row_filter_count=0`；`run_select pg_catalog.pg_class` → `TABLE_OUT_OF_SCOPE: pg_catalog.pg_class` |
| v12，`row_filters=[{"table":"diag.tool_dimension","where":"category_code = 'runtime_control'"}]` | `run_select SELECT * FROM diag.tool_dimension` → **12 行**，全部 `category_code=runtime_control`，`row_filter_count=1`；`GROUP BY category_code` → `ROW_FILTER_UNSUPPORTED_PLAN: Aggregate`；`SELECT DISTINCT category_code` → `ROW_FILTER_UNSUPPORTED_PLAN: Aggregate`；`... LIMIT 5` → `ROW_FILTER_UNSUPPORTED_PLAN: Limit`；`SELECT tool_code FROM diag.tool_dimension`（谓词列不在结果）→ `ROW_FILTER_NOT_APPLICABLE: column category_code does not exist in the query result`；`list_tables`/`describe_table` 不受影响 |
| v13，`row_filters=[{"table":"diag.*","where":"is_pending = false"}]` | `run_select SELECT * FROM diag.tool_dimension` → **48 行**，全部 `is_pending=False`，`row_filter_count=1`；改 where + 重启后结果与 v12 不同 |
| v14，`allow=["diag.tool_dimension"]`（不允许 `diag.*`） | `list_tables` → **1 张表**（tool_dimension）；`describe_table(tool_dimension)` 成功；`describe_table(tool_dimension_all)` → `TABLE_OUT_OF_SCOPE`；`run_select` → 52 行、`row_filter_count=0` |

日志（stdout，即 systemd `/var/log/dsdf-mcp.log` 的真实来源）：

- `policy_loaded` 1 条（含 `policy_file` / `version` / `row_filters` pattern）；
- `tool_call` 3 条、`policy_decision` 3 条（2 allow + 1 deny `row_filter_unsupported_plan`，含 `row_filter_count=1`）；
- `grep -c 'is_pending'` = 0、`grep -c 'SELECT'` = 0（不记录谓词常量/SQL 明文）；
- `selfcheck.py --policy <v12>` 全绿，打印 `row_filters（1 条，仅 pattern）：["diag.tool_dimension"]`，不打印 where。

补记：并行发起两个首次 `run_select` 时出现过一次 `EXPLAIN 执行失败：JVM is already started`（JPype 懒加载 JVM 的竞态）。本轮在 `jdbc.query` 的连接创建处加了进程内锁（只串行建连，语句仍并发），并补了并发单测。

## 9. 后续（不在 Phase I）

- Phase II：API Key、Scope Ticket、可信上下文、用户/角色/任务级策略；
- Phase III：DB 最小权限/RLS、列脱敏、严格行级安全（多表行级谓词）、策略管理台。Phase I 的 `row_filters` 只是结果级 guard，不能替代 RLS。
