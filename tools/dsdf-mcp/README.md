# dsdf-mcp（DWS JDBC 只读分析服务）

`dsdf-mcp` 独立提供与 `analytics_sql` 相同的三个工具：

- `list_tables(service_id?, keyword?)`
- `describe_table(table, schema?, service_id?)`
- `run_select(sql, max_rows=200, service_id?)`

工具名、入参、成功回执结构、只读 SQL 校验及最多 1000 行的限制保持兼容。目标数据库来自本服务自己的配置，不访问 Bodhi/WeKnora PG 的 `analytics.mcp_service`。

## Phase I 授权：策略文件

Phase I 只有**表范围校验 + 结果级行过滤**，没有 API Key、没有票据、没有用户/会话上下文。唯一的授权来源是策略文件（默认 `/etc/dsdf-mcp-policy.json`，可用 `DSDF_POLICY_FILE` 或 `--policy` 覆盖）。仓库模板：`deploy/services/dsdf-mcp/policy.example.json`。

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
- `row_filters`（可选）每项是 `{"table": "schema.*|schema.table", "where": "单条布尔谓词"}`；`table` 与 `allow` 同一套模式校验，`where` 拒绝空串、`;`、`--`、`/*`、`*/`；多个匹配用 `AND` 连接；`where` 文本（可能含敏感常量）不写日志、不进 `/health`、不由 selfcheck 打印；
- `sql.deny_functions` 是危险函数黑名单（默认含 `pg_read_file` / `pg_sleep` / `set_config` 等）；它是辅助防线，不是 SQL 防火墙，**必须使用非 superuser 只读数据库账号**；
- `sql.allow_functions` 是允许的 `pg_catalog` 内置函数扫描白名单（默认含 `jsonb_array_elements` / `jsonb_each` / `unnest` 等）；自定义函数/其他 schema 同名函数仍拒绝；
- 视图按展开后的真实表判定，策略需同时允许视图引用的基表；分区表同理；若视图展开到 `public` 基表，需要把 `public` 从 `deny_schemas` 移除并精确 allow 这些基表，或等 Phase II 视图级策略；
- 策略文件缺失、JSON 非法、模式非法 ⇒ 服务拒绝启动（exit 2，fail closed）。

### Phase I 行过滤：结果级 guard（不是 DB RLS）

`run_select` 命中 `row_filters` 时，实际执行：

```sql
SELECT * FROM (
  <用户 SQL>
) AS _dsdf_policy_q
WHERE (<filter1>) AND (<filter2>)
LIMIT <max_rows + 1>
```

- 这是**结果级 guard**，不是数据库行级安全（RLS），也不是 SQL 改写：它只能过滤本次结果集，无法表达多表各自的谓词语义，也不保护绕过 MCP 的直连访问；
- 为保证谓词能“看见”所有行，命中 row filter 时，执行计划里出现 `Aggregate` / `Group`（含 `HashAggregate` / `GroupAggregate`）/ `WindowAgg` / `Unique` / `SetOp` / `Limit` 会被拒绝，返回 `ROW_FILTER_UNSUPPORTED_PLAN`（`GROUP BY`、聚合、`DISTINCT`、`UNION`、`LIMIT` 都不行）；
- 谓词引用的列不在结果中或有歧义时，数据库报错 → `ROW_FILTER_NOT_APPLICABLE: ...`，只回一个不含谓词常量的提示，**不会**放行未过滤结果；
- `list_tables` / `describe_table` 只做元数据范围校验，不应用 row filter；
- 需要严格的行级安全、多表谓词或列脱敏时，走 Phase II/DB RLS。

三个工具的行为：

| 工具 | 行为 |
|---|---|
| `list_tables` | 只查 `information_schema.tables` 中策略 schema，再按 `allow/deny` 逐表过滤；`keyword` 只影响展示 |
| `describe_table` | `schema` 缺省取 `default_schema`；范围外统一返回 `TABLE_OUT_OF_SCOPE` |
| `run_select` | 先用 `EXPLAIN (VERBOSE, FORMAT JSON)` 取真实表引用（含 CTE/JOIN/子查询/UNION/视图展开），逐表校验后执行；命中 `row_filters` 时再用结果级 `WHERE` 过滤（聚合/分组/`DISTINCT`/`UNION`/`LIMIT` 计划返回 `ROW_FILTER_UNSUPPORTED_PLAN`）；函数扫描返回 `SQL_FUNCTION_SCAN_NOT_ALLOWED`；计划缺 `Node Type` 或 Scan 无 Relation 时 fail closed |

`run_select` 的有效行数上限 = `min(请求值, limits.max_rows_hard)`，未传 `max_rows` 时先用 `limits.max_rows`；执行时在当前只读事务内 `SET LOCAL search_path`（策略 schema）与 `SET LOCAL statement_timeout`。返回体固定包含 `row_filter_count`（本次命中的 row filter 数量，0 表示未启用行过滤）。

## 健康检查与日志

```bash
curl -fsS http://127.0.0.1:8772/health
# {"ok":true,"server":"dsdf-mcp","tools":3,"policy_version":1,"policy_file":"/etc/dsdf-mcp-policy.json"}
```

`policy_version` / `policy_file` 用于识别“前端命中的是不是新进程”：若 `/health` 没有这两个字段，说明端口上还是旧代码进程，需要按 `deploy/dev/wsl-dsdf-up.sh up` 清理旧监听后重启。

stdout（systemd `StandardOutput` → `/var/log/dsdf-mcp.log`）每次启动/调用输出 JSON 行：

```json
{"event":"policy_loaded","policy_file":"/etc/dsdf-mcp-policy.json","version":1,"allowed_schemas":["diag"],"row_filters":[],"limits":{"max_rows":200,"max_rows_hard":1000,"statement_timeout_ms":15000}}
{"event":"policy_decision","tool":"run_select","decision":"allow","reason":"in_scope","tables":["diag.tool_dimension"],"policy_version":1,"row_filter_count":1}
{"event":"tool_call","tool":"run_select","is_error":false,"duration_ms":42,"policy_version":1}
```

不记录 SQL 明文、工具参数、row filter 谓词及其常量、连接串或口令；错误仍写 stderr。

## 连接边界

不复用 `tools/ke-core/ke_db.py`：它通过 `psql` 连接 Bodhi/WeKnora 数据库。`dsdf-mcp` 直接使用 JayDeBeApi 和 PostgreSQL JDBC 驱动，并在只读事务中执行查询。

配置项在 `/etc/dsdf-mcp.env`（模板见 `dsdf-mcp.env.example`）：

| 变量 | 说明 |
|---|---|
| `DSDF_DB_HOST` / `DSDF_DB_PORT` / `DSDF_DB_NAME` | DWS 地址、端口、数据库名 |
| `DSDF_DB_USER` / `DSDF_DB_PASSWORD` | DWS 账号；口令不入库 |
| `DSDF_JDBC_DRIVER` | 默认 `org.postgresql.Driver` |
| `DSDF_JDBC_JAR` | PostgreSQL JDBC JAR 的绝对路径；JAR 由现场提供，不随包发布 |
| `DSDF_POLICY_FILE` | 策略文件路径，默认 `/etc/dsdf-mcp-policy.json` |
| `DSDF_SERVICE_ID` / `DSDF_SERVICE_NAME` / `DSDF_SERVICE_SCOPE` | 兼容回执中的 service 元数据 |
| `DSDF_MCP_HOST` / `DSDF_MCP_PORT` | 监听地址，默认 `0.0.0.0:8772` |

`service_id` 参数仍保留；固定连接只接受配置中的 `DSDF_SERVICE_ID`，不用于动态选择数据库。

## 依赖与部署

需要支持 JayDeBeApi 的 Python、Java/JVM、`JayDeBeApi==1.2.3` 和现场提供的 PostgreSQL JDBC 42.5.1 JAR。交付包不含 JDBC JAR、账号或口令。依赖安装需能访问 pip 镜像/本地 wheel。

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
- 必须限制网络：只允许调用方（如 WeKnora 容器）访问，禁止用户浏览器/办公网直连；
- 不同智能体要不同范围时，部署多个实例（不同端口 + 不同 `DSDF_POLICY_FILE`），不要共用一份策略；
- 改策略后必须重启进程才生效（`sudo bash deploy/dev/wsl-dsdf-up.sh up`：先清 8772 旧监听再 start，并校验 `/health` 的 `policy_version` / `policy_file`）；
- 若端口必须对不可信网络开放，必须等 Phase II 的 API Key / 票据。
