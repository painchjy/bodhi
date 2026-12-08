# dsdf-mcp（DWS JDBC 只读分析服务）

`dsdf-mcp` 独立提供与 `analytics_sql` 相同的三个工具：

- `list_tables(keyword?, limit?, offset?, ticket?)`
- `describe_table(table, schema?, ticket?)`
- `run_select(sql, max_rows=200, ticket?)`

服务由**当前 MCP 端点**的 JDBC 配置决定；调用方用 WeKnora 注册的 MCP 名称/工具前缀选择服务，不需要传 `service_id`。

以及 Phase II 的票据工具：

- `request_scope_ticket(policy_id, reason?)`

工具名、入参、成功回执结构、只读 SQL 校验及最多 1000 行的限制保持兼容；`ticket` 是 Phase II 新增的可选参数，不传时行为与 Phase I 完全一致。目标数据库来自本服务自己的配置，不访问 Bodhi/WeKnora PG 的 `analytics.mcp_service`。

## Phase I 授权：策略文件

Phase I 只有**表范围校验 + 行过滤**，没有 API Key、没有票据、没有用户/会话上下文。唯一的授权来源是策略文件（默认 `/etc/dsdf-mcp-policy.json`，可用 `DSDF_POLICY_FILE` 或 `--policy` 覆盖）。仓库模板：`deploy/services/dsdf-mcp/policy.example.json`。

```json
{
  "version": 1,
  "default_schema": "diag",
  "allow": ["diag.*"],
  "deny": [],
  "row_filters": [],
  "limits": {"max_rows": 200, "max_rows_hard": 1000, "statement_timeout_ms": 15000},
  "sql": {
    "deny_schemas": ["pg_catalog", "information_schema", "public"],
    "deny_functions": ["pg_read_file", "pg_sleep", "set_config"],
    "allow_functions": ["jsonb_array_elements", "jsonb_each", "unnest"]
  }
}
```

规则：

- `allow` / `deny` 每项只能是 `schema.*` 或 `schema.table`；`schema` / `table` 必须是简单标识符，`*` 只能出现在表名位置（不支持 `diag.secret_*` 这类前缀通配）；
- `deny` 优先于 `allow`；`allow` 为空 = 全部拒绝；
- `default_schema` 必须在 `allow` 覆盖的 schema 集合内；
- `pg_catalog` / `information_schema` / `pg_*` 以及 `sql.deny_schemas` 中的 schema 始终拒绝；
- `row_filters`（可选）每项是 `{"table": "schema.*|schema.table", "where": "单条布尔谓词"}`；`table` 与 `allow` 同一套模式校验，`where` 拒绝空串、`;`、`--`、`/*`、`*/`；语义见下节（Phase II-B 起为**必需谓词校验**）；`where` 文本（可能含敏感常量）不写日志、不进 `/health`、不由 selfcheck 打印；
- `sql.deny_functions` 是危险函数黑名单（默认含 `pg_read_file` / `pg_sleep` / `set_config` 等）；它是辅助防线，不是 SQL 防火墙，**必须使用非 superuser 只读数据库账号**；
- `sql.allow_functions` 是允许的 `pg_catalog` 内置函数扫描白名单（默认含 `jsonb_array_elements` / `jsonb_each` / `unnest` 等）；自定义函数/其他 schema 同名函数仍拒绝；
- 视图按展开后的真实表判定，策略需同时允许视图引用的基表；分区表同理；若视图展开到 `public` 基表，需要把 `public` 从 `deny_schemas` 移除并精确 allow 这些基表，或等 Phase II 视图级策略；
- 策略文件缺失、JSON 非法、模式非法 ⇒ 服务拒绝启动（exit 2，fail closed）。

### Phase II-B 行过滤：必需谓词校验（不是 DB RLS）

`row_filters` 的语义在 Phase II-B 从“结果级外层 `WHERE`”改为**必需谓词校验**：命中策略表的**每个基表/别名**都必须在自己的 `WHERE` 或 `JOIN ... ON` 里满足该谓词，MCP 不再改写用户结果集。

```sql
-- 策略 {"table": "schema_a.table_a", "where": "tenant_id = 10000"}
SELECT * FROM schema_a.table_a;                        -- ROW_FILTER_NOT_SATISFIED
SELECT * FROM schema_a.table_a WHERE tenant_id = 10000; -- 允许
SELECT count(*) FROM schema_a.table_a WHERE tenant_id = 10000;      -- 允许（聚合）
SELECT tenant_id, count(*) FROM schema_a.table_a
  WHERE tenant_id = 10000 GROUP BY tenant_id LIMIT 5;                   -- 允许
SELECT * FROM t a JOIN t b ON a.tenant_id = b.tenant_id
  WHERE a.tenant_id = 10000;             -- 允许：等值传播给 b
SELECT * FROM t a, t b WHERE a.tenant_id = 10000;  -- 拒绝：b 未过滤
SELECT * FROM (SELECT * FROM t) s;       -- 拒绝：子查询作用域内未过滤
WITH c AS (SELECT * FROM schema_a.table_a) SELECT * FROM c;         -- 拒绝：CTE 内未过滤
```

- 支持的作用域：多表 JOIN / 自连接（每个别名分别校验）、子查询、CTE、`UNION` 各分支；谓词可写在 `WHERE` 或 `JOIN ... ON`；
- 传播：`a.tenant_id = b.tenant_id` 可把已满足的 `tenant_id` 限制传给另一侧（同列等值才传播；`LEFT/RIGHT/FULL JOIN` 同样按此口径）；
- 支持的谓词形状：`col = literal`、`col IN (...)`、`col IS NULL`，以 `AND` 组合；`where` 可用 `:tenant_id` / `$tenant_id` 占位符，从调用的 `tenant_id` 参数取值（未提供 → `ROW_FILTER_INVALID`）；
- 拒绝（fail closed）：
  - 缺条件 → `ROW_FILTER_NOT_SATISFIED: <schema.table> [alias] requires <where>`（多条用 `; ` 连接）；
  - 谓词形状不支持（`OR`、`>`、函数等）、SQL 无法解析、作用域多表时列没写别名 → `ROW_FILTER_INVALID` / `ROW_FILTER_NOT_SATISFIED`；
  - 策略表只通过视图/计划展开到达（SQL 里找不到对应 occurrence）→ 无法校验，同样拒绝；
- 有 row filter 时 **聚合 / `GROUP BY` / `DISTINCT` / `LIMIT` 不再被拒绝**，只要谓词满足；结果集只加上外层 `LIMIT max_rows+1`，**不加**策略 `WHERE`；
- `list_tables` / `describe_table` 只做元数据范围校验，不受 row filter 影响；
- 实现：`sql_filter.py` 用 `sqlglot` 做作用域分析（`traverse_scope`），不使用正则替代；
- **这不是数据库行级安全（RLS）**：不保护绕过 MCP 的直连；`WHERE` 由调用方书写，MCP 只校验不注入。真正的行级安全请用 DB RLS。

三个工具的行为：

| 工具 | 行为 |
|---|---|
| `list_tables` | 先查 `information_schema.tables`（表清单视图），**一个 schema 一条 SQL**：精确表用 `table_name = ?` / `table_name IN (...)`（每批 100 个表名），只有 `schema.*` 才做按 schema 的分页查询；`keyword` 下推 SQL；`limit`（默认 500、最大 2000）/`offset` 分页，`schema.*` 的 offset 下推 SQL；`deny` 在同一条 SQL 内排除（`table_name NOT IN (...)`）+ 最终策略检查双重排除；不校验 row filter |
| `describe_table` | 两阶段：先查 `information_schema.columns` 拿字段名/类型/可空性（唯一权威结果，单条查询 ≤ `DSDF_METADATA_QUERY_TIMEOUT_MS`），再查注释；`schema`/`table` 统一按 DWS 小写标识符归一化，大写输入也能找到；`schema` 缺省取 `default_schema`；注释阶段**每次调用只解析一次表 OID**（`pg_class` + `pg_namespace`，`nspname=?`/`relname=?`），列注释按 200 列一批查单表 `pg_attribute` + `col_description()`，失败回退 `pg_attribute` + `pg_description`，表注释按 OID 查 `pg_description`（`objsubid=0`）；**不使用 `to_regclass()`**（内网 DWS 无此函数）；注释超时/报错只标记 `comment_incomplete`/`comment_error`，不影响字段清单；范围外统一返回 `TABLE_OUT_OF_SCOPE`；不校验 row filter |
| `run_select` | 先用 `EXPLAIN (VERBOSE, FORMAT JSON)` 取真实表引用（含 CTE/JOIN/子查询/UNION/视图展开），逐表校验；命中 `row_filters` 时再做必需谓词校验（`ROW_FILTER_NOT_SATISFIED` / `ROW_FILTER_INVALID`）；函数扫描返回 `SQL_FUNCTION_SCAN_NOT_ALLOWED`；计划缺 `Node Type` 或 Scan 无 Relation 时 fail closed |

`run_select` 的有效行数上限 = `min(请求值, limits.max_rows_hard, 1000)`，未传 `max_rows` 时先用 `limits.max_rows`；1000 是代码里的硬上限，任何策略（固定或动态）都不能放大。执行时在当前只读事务内 `SET LOCAL search_path`（策略 schema）与 `SET LOCAL statement_timeout`。返回体固定包含 `row_filter_count`（本次命中的 row filter 数量，0 表示未启用行过滤）。

### 元数据超时与分批（P0）

三个预算值都是启动参数（正整数；解析失败=拒绝启动，越界=截断到边界并在启动日志 `budget_configured.adjustments` 里说明）：

| 环境变量 | 默认值 | 允许范围 | 说明 |
|---|---|---|---|
| `DSDF_METADATA_QUERY_TIMEOUT_MS` | `10000` | `500`–`300000` | `list_tables`/`describe_table` 的**每一条**目录/注释查询上限，`SET LOCAL statement_timeout` 下发，**不沿用策略里的 `statement_timeout_ms`**（策略配 150 s 也只是 `run_select` 的上限） |
| `DSDF_REQUEST_DEADLINE_MS` | `30000` | `1000`–`600000` | 一次工具调用 = 一个 HTTP 请求，所有元数据查询共享这个预算；预算用尽就不再发起新查询，直接返回已完成部分 |
| `DSDF_HTTP_SOCKET_TIMEOUT_MS` | `30000` | `1000`–`600000` | `Handler.timeout`（`HTTP_SOCKET_TIMEOUT_SECONDS = ms/1000`），由 `StreamRequestHandler.setup` 作用到已接收的连接：请求行、请求体读取、响应写入每次阻塞最多该值；空闲 keep-alive 连接到期关闭，半开连接/不读响应的客户端不再长期占用线程 |

两条不变量由启动代码强制，不留给运维自己配：

- **metadata ≤ request**：`DSDF_METADATA_QUERY_TIMEOUT_MS` 大于 `DSDF_REQUEST_DEADLINE_MS` 时按 request 截断（`/health` 不会再出现 100000/30000 这种自相矛盾的值）；
- **socket ≥ request**：`DSDF_HTTP_SOCKET_TIMEOUT_MS` 小于 request 时提升到 request，避免一个「慢但正常」的响应在写入时被提前截断。

`/health` 的 `metadata_timeout_ms` / `request_deadline_ms` / `http_socket_timeout_ms` 就是**实际生效值**。其余机制：

| 约束 | 值 | 说明 |
|---|---|---|
| 客户端兜底 | JDBC `socketTimeout` | 连接串追加 `?socketTimeout=<剩余预算+3s>`；服务端已取消、socket 卡住时驱动自己放弃，不会在 HTTP 响应返回后继续占线程 |
| 精确表分批 | `LIST_TABLE_BATCH = 100` | 每批 100 个表名；某批超时就二分（100→50→…→1），单表仍超时则记录 `timeouts`，其余表照常返回 |
| 通配 schema 降级 | 表名前缀分桶 | `schema.*` 单条分页查询超时后，按 `["","a")…["z","{")` 分桶继续查，已拿到的部分照常返回 |
| 注释分批 | `COMMENT_COLUMN_BATCH = 200` | `describe_table` 的列注释每 200 列一批 `IN (...)`，批次超时只影响注释 |

`list_tables` 返回体（`next_offset` 在 `truncated=true` 或 `incomplete=true` 且本页非空时出现）：

```json
{
  "ok": true, "service": {"service_id": "dsdf"},
  "tables": [{"schema_name": "diag", "table_name": "events", "table_type": "VIEW"}],
  "count": 1, "limit": 500, "offset": 0,
  "truncated": true, "next_offset": 500,
  "completed": true, "incomplete": false, "timeouts": [],
  "metadata_timeout_ms": 10000, "deadline_ms": 30000, "elapsed_ms": 137
}
```

超时降级示例（部分结果，不抛错）：

```json
{
  "ok": true, "tables": [{"schema_name": "analytics", "table_name": "fact_sales"}],
  "count": 1, "limit": 500, "offset": 0, "truncated": false,
  "completed": false, "incomplete": true,
  "timeouts": [{"stage": "table_list", "schema": "analytics",
                "reason": "statement_timeout", "timeout_ms": 10000,
                "table_range": ["a", "b"]}],
  "hint": "元数据查询超过 10000 ms 或请求预算 30000 ms 用尽，已返回部分结果；请用 keyword 缩小范围、减小 limit 或改用更小的 offset 重试"
}
```

`describe_table` 返回示例（注释为空时是空字符串，不返回 `null`）：

```json
{
  "ok": true,
  "schema": "public",
  "table": "custom_agents",
  "table_comment": "自定义智能体表",
  "columns": [
    {"column_name": "id", "data_type": "character varying",
     "is_nullable": "NO", "ordinal_position": "1", "comment": "主键"}
  ],
  "count": 1,
  "completed": true, "incomplete": false,
  "comment_completed": true, "comment_incomplete": false, "comment_error": "",
  "timeouts": [], "metadata_timeout_ms": 10000,
  "deadline_ms": 30000, "elapsed_ms": 212
}
```

注释降级示例（字段清单照常返回）：

```json
{
  "ok": true, "schema": "diag", "table": "agent_turn_fact",
  "table_comment": "", "columns": [{"column_name": "id", "comment": ""}],
  "count": 1, "completed": true, "incomplete": true,
  "comment_completed": false, "comment_incomplete": true, "comment_error": "",
  "timeouts": [{"stage": "column_comment", "schema": "diag",
                "table": "agent_turn_fact", "reason": "statement_timeout",
                "timeout_ms": 10000, "columns": ["id"]}]
}
```

补充说明：

- `timeouts[].reason`：`statement_timeout`（服务端取消）、`socket_timeout`（驱动放弃）、`metadata_budget_exhausted`（请求预算用尽）、`offset_unreachable`（降级模式下 offset 超出可扫描范围）、`offset_unverified`（前序查询不完整，无法可靠定位 offset）；
- `timeouts[].stage`：`table_list` / `table_oid`（`describe_table` 解析表 OID）/ `column_comment` / `table_comment`；
- 字段清单本身（`information_schema.columns`）超时会让 `describe_table` 返回 `METADATA_TIMEOUT`（此时没有任何可信字段信息）；注释阶段（含 OID 解析）超时/报错**不会**让工具失败，只在 `comment_incomplete`/`comment_error` 中体现，`columns[].name/data_type/is_nullable` 照常返回；
- 表注释按 OID 查 `pg_description`（`objoid=<oid>`、`objsubid=0`、`classoid='pg_class'::regclass`）；若该引擎不接受 `regclass` 转换，会自动用 `pg_class`/`pg_namespace` 子查询取 `pg_class` 的 OID 重试一次（列注释回退路径同样不带 `regclass`）；
- 38k 表的大 schema 请用 `limit/offset` 分页或 `keyword` 过滤，不要试图一次拉全量；
- 策略的 `allow/deny`、ticket、API key、只读边界都没有因为分批而变化：每个批次的 SQL 仍只查一个 schema，最终结果仍过 `policy.is_allowed`。

## Phase II 动态授权（ticket）

Phase II 在固定策略之上增加**动态授权**：模型只能申请管理员预定义的策略，不能自定义 `allow` / `where`。

### 调用参数（Phase II-A）

WeKnora 侧本轮不做身份注入补丁，因此授权上下文与 API Key 由**智能体平台按每次工具调用注入**：

```text
list_tables(keyword?, limit?, offset?, ticket?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
describe_table(table, schema?, ticket?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
run_select(sql, max_rows?, ticket?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
request_scope_ticket(policy_id, reason?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
```

- `api_key`：与 `X-DSDF-API-Key` header 二选一（header 保留兼容）；`DSDF_API_KEY` 为空时不校验；常量时间比较；缺失/错误返回 HTTP `401 API_KEY_INVALID`（绕过 HTTP 直接调工具时是同名错误）；
- `tenant_id` / `user_id` / `session_id`：使用 ticket 时必填；三者齐全才构造 `ContextSubject`，只给一部分 → `CONTEXT_INVALID`（fail closed）；
- `agent_id`：可选；ticket 绑定非空 `agent_id` 后，调用时必须带同一个值，否则 `TICKET_AGENT_MISMATCH`；
- `ticket`：仅三个查询工具；不带 ticket 走固定策略（Phase I 兼容，无需任何上下文参数）；
- `X-Bodhi-Context` header 仍支持：存在时验签，并与参数上下文合并（同名字段必须一致，否则 `CONTEXT_INVALID`）；本轮验收不依赖它；
- `DSDF_CONTEXT_SECRET` 不再是 `request_scope_ticket` 的必需项：ticket 只需要 `DSDF_TICKET_SECRET`；
- **安全边界**：本轮参数上下文**没有签名**，能在工具参数里写 `tenant_id` / `user_id` / `session_id` 的调用方就能声明任意身份。平台必须自己注入并禁止模型/用户篡改；该风险由平台侧后续解决（见 `docs/dsdf-mcp-phase2-ticket.md` §12.1 与 §13）。

返回：

```text
request_scope_ticket(policy_id, reason?) -> {ok, ticket, policy_id, policy_version,
                                             expires_at, jti, scope_summary}
```

| 场景 | 生效策略 |
|---|---|
| 无 `ticket` | 固定策略（`/etc/dsdf-mcp-policy.json`，Phase I 行为） |
| 有效 `ticket` | ticket 绑定的动态策略，**替换**固定策略 |
| ticket 无效/过期/绑定不符 | 拒绝，**不回退**固定策略 |
| 动态策略版本/内容变化或 `enabled=false` | 拒绝，要求重新申请 |

- `ticket` 只携带 `policy.id` / `version` / `scope_hash`，策略正文始终来自服务自己的动态策略文件；
- ticket 绑定 `tenant_id` / `user_id` / `session_id`，`agent_id` 可空；非空时调用方必须原样带回，换会话/用户/租户/Agent 立即失败；
- 有效期 = `min(策略 ttl_seconds, DSDF_TICKET_MAX_TTL 默认 900)`；
- 动态策略同样受硬规则约束：系统 schema、危险函数（`HARD_DENY_FUNCTIONS` 始终叠加）、只读、单语句、1000 行硬上限都不能被放宽；
- `request_scope_ticket` 与带 ticket 的调用都要求调用方上下文（工具参数或合法 `X-Bodhi-Context`）；没有上下文时 `TICKET_CONTEXT_REQUIRED`；
- `scope_summary` 只含 `description` / `allow` / `deny` / `row_filter_count` / `limits`，**不含 `where`**；
- 动态策略文件缺失/非法：固定策略照常，`request_scope_ticket` 返回 `DYNAMIC_POLICY_NOT_CONFIGURED`；
- HITL：WeKnora 侧必须给 `request_scope_ticket` 配置 `mcp_tool_approvals.require_approval=true`，审批界面展示 `policy_id + reason`，不允许会话级预授权。

错误码：`TICKET_INVALID`、`TICKET_EXPIRED`、`TICKET_AUDIENCE_MISMATCH`、`TICKET_TENANT_MISMATCH`、`TICKET_USER_MISMATCH`、`TICKET_SESSION_MISMATCH`、`TICKET_AGENT_MISMATCH`、`TICKET_POLICY_NOT_FOUND`、`TICKET_POLICY_VERSION_CHANGED`、`TICKET_POLICY_DISABLED`、`TICKET_CONTEXT_REQUIRED`、`TICKET_SUBJECT_MISMATCH`；申请侧另有 `DYNAMIC_POLICY_NOT_CONFIGURED`、`DYNAMIC_POLICY_NOT_FOUND`、`DYNAMIC_POLICY_DISABLED`、`DYNAMIC_POLICY_SUBJECT_NOT_ALLOWED`、`TICKET_DISABLED`。

### 动态策略文件

`/etc/dsdf-mcp-dynamic-policies.json`（`DSDF_DYNAMIC_POLICIES` 可覆盖，模板 `deploy/services/dsdf-mcp/dynamic-policies.example.json`）：

```json
{
  "policies": [
    {
      "id": "dyn_public_agents_readonly",
      "version": 1,
      "description": "临时只读访问 schema_a.table_a",
      "enabled": true,
      "ttl_seconds": 600,
      "subjects": {"tenant_ids": ["10000"], "user_ids": [], "session_ids": [],
                   "agent_ids": [], "roles": []},
      "policy": {
        "default_schema": "public",
        "allow": ["schema_a.table_a"],
        "deny": [],
        "limits": {"max_rows": 200, "max_rows_hard": 1000, "statement_timeout_ms": 15000},
        "sql": {"deny_schemas": ["pg_catalog", "information_schema"],
                "deny_functions": ["pg_read_file", "pg_sleep", "set_config"],
                "allow_functions": ["jsonb_array_elements", "jsonb_each", "unnest"]},
        "row_filters": []
      }
    }
  ]
}
```

- `policy` 复用 Phase I 的解析/校验（`Policy.from_mapping`），`scope_hash = sha256(canonical JSON(policy))`；
- `subjects`：`tenant_ids` / `user_ids` / `session_ids` / `agent_ids` / `roles`；**每个非空列表都必须匹配**，空列表=不限；全部为空=任何主体都不能申请；Phase II 上下文没有角色声明，`roles` 非空时一律拒绝（fail closed）；
- `enabled=false`：不能申请，已签发的 ticket 立即失效；
- 文件缺失 = 仅固定策略；JSON/结构错误 = 固定策略照常、ticket 关闭（fail closed）；
- 只有管理员能改这个文件；agent 只能传 `policy_id`。

改动态策略后需要重启（`sudo bash deploy/dev/wsl-dsdf-up.sh up`）；改内容会改变 `scope_hash`，旧 ticket 全部失效（要求重新审批申请）。

## 健康检查与日志

```bash
curl -fsS http://127.0.0.1:8772/health
# {"ok":true,"server":"dsdf-mcp","tools":4,"policy_version":1,
#  "policy_file":"/etc/dsdf-mcp-policy.json","api_key_required":true,
#  "dynamic_policy_count":1,"ticket_enabled":true,"context_header_enabled":true,
#  "metadata_timeout_ms":10000,"request_deadline_ms":30000,"http_socket_timeout_ms":30000}
```

`policy_version` / `policy_file` 用于识别“前端命中的是不是新进程”：若 `/health` 没有这两个字段，说明端口上还是旧代码进程，需要按 `deploy/dev/wsl-dsdf-up.sh up` 清理旧监听后重启。`api_key_required` / `dynamic_policy_count` / `ticket_enabled` / `context_header_enabled` 是 Phase II 的布尔/计数状态，**不泄露任何密钥**（`ticket_enabled` 只取决于 `DSDF_TICKET_SECRET`）。`metadata_timeout_ms` / `request_deadline_ms` / `http_socket_timeout_ms` 是**启动时生效**的三个预算值（见上一节）：改了环境变量必须重启才会变，且永远是 `metadata <= request <= socket`。

stdout（systemd `StandardOutput` → `/var/log/dsdf-mcp.log`）每次启动/调用输出 JSON 行：

```json
{"event":"budget_configured","metadata_timeout_ms":10000,"request_deadline_ms":30000,"http_socket_timeout_ms":30000,"adjustments":[]}
{"event":"policy_loaded","policy_file":"/etc/dsdf-mcp-policy.json","version":1,"allowed_schemas":["diag"],"row_filters":[],"limits":{"max_rows":200,"max_rows_hard":1000,"statement_timeout_ms":15000}}
{"event":"security_configured","api_key_required":true,"ticket_enabled":true,"context_header_enabled":true,"ticket_max_ttl":900}
{"event":"dynamic_policies_loaded","file":"/etc/dsdf-mcp-dynamic-policies.json","count":1,"policies":[{"id":"dyn_public_agents_readonly","version":1,"enabled":true,"ttl_seconds":600,"subjects":{"tenant_ids":1,"user_ids":0,"session_ids":0,"agent_ids":0,"roles":0},"scope_hash":"sha256:…"}]}
{"event":"ticket_issued","jti":"…","tenant_id":"…","user_id":"…","session_id":"…","agent_id":"…","policy_id":"dyn_public_agents_readonly","policy_version":1,"expires_at":"2026-11-29T12:10:00Z"}
{"event":"policy_decision","tool":"run_select","decision":"allow","reason":"in_scope","tables":["schema_a.table_a"],"policy_version":1,"policy_source":"ticket","ticket_jti":"…","policy_id":"dyn_public_agents_readonly","row_filter_count":1}
{"event":"tool_call","tool":"run_select","is_error":false,"duration_ms":42,"policy_version":1}
```

不记录 SQL 明文、工具参数、ticket/context/API key 原文、row filter 谓词及其常量、连接串或口令；错误仍写 stderr。无 ticket 时 `policy_decision.policy_source="fixed"` 且没有 `ticket_jti`/`policy_id`。

## 连接边界

不复用 `tools/ke-core/ke_db.py`：它通过 `psql` 连接 Bodhi/WeKnora 数据库。`dsdf-mcp` 直接使用 JayDeBeApi 和 PostgreSQL JDBC 驱动，并在只读事务中执行查询。

配置项在 `/etc/dsdf-mcp.env`（模板见 `dsdf-mcp.env.example`）：

| 变量 | 说明 |
|---|---|
| `DSDF_DB_HOST` / `DSDF_DB_PORT` / `DSDF_DB_NAME` | DWS 地址、端口、数据库名 |
| `DSDF_DB_USER` / `DSDF_DB_PASSWORD` | DWS 账号；口令不入库 |
| `DSDF_JDBC_DRIVER` | 默认 `org.postgresql.Driver` |
| `DSDF_JDBC_JAR` | PostgreSQL JDBC JAR 的绝对路径；JAR 由现场提供，不随包发布 |
| `DSDF_POLICY_FILE` | 固定策略文件路径，默认 `/etc/dsdf-mcp-policy.json` |
| `DSDF_METADATA_QUERY_TIMEOUT_MS` | 单条元数据查询上限（毫秒），默认 `10000`，范围 `500`–`300000`；超过 `DSDF_REQUEST_DEADLINE_MS` 时按 request 截断 |
| `DSDF_REQUEST_DEADLINE_MS` | 单次工具调用的总预算（毫秒），默认 `30000`，范围 `1000`–`600000` |
| `DSDF_HTTP_SOCKET_TIMEOUT_MS` | HTTP socket 单次读写阻塞上限（毫秒），默认 `30000`，范围 `1000`–`600000`；小于 request 时提升到 request |
| `DSDF_API_KEY` | Phase II 服务凭证；非空时每个请求必须带 `X-DSDF-API-Key` header 或 `api_key` 工具参数（常量时间比较），空=Phase I 兼容 |
| `DSDF_CONTEXT_SECRET` | 可选：`X-Bodhi-Context` 验签密钥（未来 WeKnora 补丁）；空=只走工具参数路径（参数不验签） |
| `DSDF_TICKET_SECRET` | ticket HMAC 密钥；非空即启用 `request_scope_ticket`（不再需要 context 密钥） |
| `DSDF_DYNAMIC_POLICIES` | 动态策略文件，默认 `/etc/dsdf-mcp-dynamic-policies.json`；不存在=仅固定策略 |
| `DSDF_TICKET_MAX_TTL` | ticket 有效期上限（秒），默认 900 |
| `DSDF_SERVICE_ID` / `DSDF_SERVICE_NAME` / `DSDF_SERVICE_SCOPE` | 兼容回执中的 service 元数据 |
| `DSDF_MCP_HOST` / `DSDF_MCP_PORT` | 监听地址，默认 `0.0.0.0:8772` |

调用方不需要传 `service_id`：端点只使用配置中的 `DSDF_SERVICE_ID` 连接，不能通过参数动态选择数据库。旧调用即使传了 `service_id` 也会被忽略（兼容期），新工具契约不再暴露该参数。

## 依赖与部署

需要支持 JayDeBeApi 的 Python、Java/JVM、`JayDeBeApi==1.2.3`、`sqlglot==30.35.0`（Phase II-B 的作用域分析，纯 Python）和现场提供的 PostgreSQL JDBC 42.5.1 JAR。交付包不含 JDBC JAR、账号或口令。依赖安装需能访问 pip 镜像/本地 wheel；离线安装用包内 `wheelhouse/`（含 JayDeBeApi、JPype1、packaging 与 sqlglot）。

打包：

```bash
python3 tools/delivery/pack_dsdf.py --version 20261127
```

安装前编辑包内 `deploy/services/dsdf-mcp/dsdf-mcp.env.example`，填写独立的 DWS 连接参数及 JAR 路径，然后按 `deploy/services/dsdf-mcp/README.md` 安装。服务的 WeKnora URL 为 `http://<host>:8772/mcp`。

本地开发启动：

```bash
python3 tools/dsdf-mcp/server.py --host 0.0.0.0 --port 8772 \
  --policy deploy/services/dsdf-mcp/policy.example.json
```

未配置策略文件时服务会直接退出（exit 2），不会以“无范围限制”状态运行。

## 安全边界

- Phase I **不是用户级授权，也不是服务认证**：能连通端口的客户端共享策略文件允许的全部范围；
- Phase II 的 API Key 只证明“调用方是受信服务”，**不证明用户**；Phase II-A 的用户身份来自工具参数 `tenant_id` / `user_id` / `session_id`，这些参数**没有签名**，任意能发起调用的客户端都能声明任意身份 —— 必须由智能体平台在调用前注入并禁止模型/用户改写，该风险由平台侧后续解决；
- Phase II-A 的 ticket 仍然有服务端签名与有效期，并绑定 tenant/user/session/agent；但 ticket 的 subject 与调用参数来自同一调用方，因此**不能**防住“平台内伪造身份”，只能防重放、跨会话使用与过期使用；
- 必须限制网络：只允许调用方（如 WeKnora 容器）访问，禁止用户浏览器/办公网直连；
- 不同智能体要不同范围时，部署多个实例（不同端口 + 不同 `DSDF_POLICY_FILE`），不要共用一份策略；ticket 只能放宽到管理员**预定义**的动态策略，agent 不能自定义 allow/where；
- 改策略/动态策略后必须重启进程才生效（`sudo bash deploy/dev/wsl-dsdf-up.sh up`：先清 8772 旧监听再 start，并校验 `/health` 的 `policy_version` / `policy_file` / `dynamic_policy_count`）；
- 若端口必须对不可信网络开放，至少启用 API Key + ticket，并在平台侧解决身份注入与完整性保护；仅靠 `X-Bodhi-Context` 也只是“谁签名谁负责”，同样需要平台不把签名能力交给模型。
