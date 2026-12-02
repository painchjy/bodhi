# dsdf-mcp 独立服务部署

`dsdf-mcp` 使用自己的只读 JDBC 连接，不依赖 Bodhi `ke-core`、WeKnora PG 或 `psql`。默认监听 `0.0.0.0:8772`。

## WSL 本机启动

在 WSL 中准备 `/etc/dsdf-mcp.env` 和 JDBC JAR 后，可单独启动 DSDF，不重启其它 MCP 服务：

```bash
sudo bash /mnt/c/Users/PHJY/source/bodhi2/deploy/dev/wsl-dsdf-up.sh up
```

`up` 会依次：`systemctl stop dsdf-mcp` → `systemctl reset-failed dsdf-mcp` → 清理仍占用 8772 的旧监听（`fuser -k 8772/tcp`，不可用时按 `ss` PID / repo `server.py` 命令行匹配）→ `systemctl start dsdf-mcp` → 等待 `/health` 并校验其中含 `policy_version` 与 `policy_file`。若缺少这两个字段，脚本会明确报“旧进程仍占用 8772”并打印 `systemctl status` / `journalctl -n 30`，请勿直接用 `systemctl restart` 掩盖问题。`status` 子命令只读检查当前监听进程是否为新代码。

DSDF 不再挂到 `wsl-up.sh`；请使用独立的 `deploy/dev/wsl-dsdf-up.sh`。它通过 systemd 运行 `dsdf-mcp.service`，启动后执行一次只读 JDBC 探测。数据库口令只从 `/etc/dsdf-mcp.env` 读取，不应写入命令行或日志。

## 依赖

- Bodhi 服务 Python 环境 `/opt/bodhi-venv/bin/python3`
- Java/JVM
- pip 可访问 JayDeBeApi 1.2.3 与 sqlglot 30.35.0（或内部 wheel 镜像 / 包内 `wheelhouse/`）
- 现场提供的 PostgreSQL JDBC 42.5.1 JAR
- `rsync`、`curl`、systemd

JAR、DWS 凭据和私有连接信息不随交付包发布。

## 安装

1. 将包解压到临时目录，编辑 `deploy/services/dsdf-mcp/dsdf-mcp.env.example`，填写 `DSDF_DB_*`，设置正确的 JDBC JAR 路径。默认路径 `/opt/dsdf-mcp/lib/postgresql-42.5.1.jar`；把现场 JAR 安装到该位置并设为 `root:dsdf-mcp`、权限 `0640`。
2. 以 root 执行：

   ```bash
   # 仓库内：sudo bash deploy/services/dsdf-mcp/install.sh
   # 交付包内：sudo bash install.sh
   ```

3. 安装器会在首次运行时复制环境模板到 `/etc/dsdf-mcp.env`、复制策略模板 `policy.example.json` 到 `/etc/dsdf-mcp-policy.json`（`0644 root:root`），并退出。编辑这两个文件后再次运行安装器；安装器优先使用包内 `wheelhouse/` 离线安装 JayDeBeApi 与 sqlglot（Phase II-B 作用域分析），再验证配置、策略和 JVM/JDBC 依赖，最后启用服务。策略模板缺失时安装器直接报错退出。
4. 验证服务：

   ```bash
   curl -fsS http://127.0.0.1:8772/health
   ```

## 工具元数据行为

- `list_tables` 先查 `information_schema.tables`（不是 pg_class），**一个 schema 一条 SQL**：精确表用 `table_name = ?`/`table_name IN (...)`（100 个/批），只有 `schema.*` 才做按 schema 的分页查询，避免为 3 个精确表扫描整个大 schema。支持 `limit`（默认 500、最大 2000）/`offset`（`schema.*` 的 offset 下推 SQL）、`keyword` SQL 下推，返回 `truncated` 和 `next_offset`。大 schema 请用分页或 keyword，不要一次拉全量。
- `describe_table` 分两阶段：先查 `information_schema.columns` 返回字段名/类型/可空性，再**每次调用只解析一次表 OID**（`pg_class` + `pg_namespace`），按 200 列/批查单表 `pg_attribute` + `col_description()` 补列注释（失败回退 `pg_attribute` + `pg_description`），表注释按 OID 查 `pg_description`（`objsubid=0`）。**不使用 `to_regclass()`**（内网 DWS 没有这个函数，旧版会返回 `comment_error: function to_regclass(character varying) does not exist`）；`schema`/`table` 统一按 DWS 小写标识符查找，因此前端传大写也能命中。无注释时返回空字符串。
- **元数据超时**（全部由环境变量控制，正整数，启动时校验/截断）：单条元数据查询 `DSDF_METADATA_QUERY_TIMEOUT_MS`（默认 10000，不沿用策略里的 `statement_timeout_ms`），整个请求 `DSDF_REQUEST_DEADLINE_MS`（默认 30000），HTTP socket 单次读写 `DSDF_HTTP_SOCKET_TIMEOUT_MS`（默认 30000，`Handler.timeout`）。启动时强制 `metadata <= request <= socket`：`metadata` 超过 `request` 会被截断到 `request`，`socket` 小于 `request` 会被提升到 `request`，每次调整都写启动日志 `budget_configured.adjustments`，因此 `/health` 不会出现 100000/30000 这种自相矛盾的值。同时用 JDBC `socketTimeout` 做客户端兜底，HTTP 响应返回后不会再有查询占着连接；空闲 keep-alive 连接到期关闭，慢客户端或半开连接不会无限占用线程。
- **部分结果**：超时时不抛整体错误，返回 `completed`/`incomplete`/`timeouts`（含 `stage`、`schema`、`table_range`、`columns`、`reason`）与 `next_offset`；`describe_table` 的注释/OID 超时只置 `comment_incomplete`/`comment_error`，字段清单照常返回。`/health` 会报告实际生效的 `metadata_timeout_ms` / `request_deadline_ms` / `http_socket_timeout_ms`。
- 修改策略或动态策略后必须重启；`list_tables` 的 `limit/offset` 是可选参数，旧调用仍可用但默认最多返回 500 条。

### 预算环境变量（`/etc/dsdf-mcp.env`）

| 变量 | 默认 | 范围 | 说明 |
|---|---|---|---|
| `DSDF_METADATA_QUERY_TIMEOUT_MS` | `10000` | `500`–`300000` | 单条元数据查询上限（`SET LOCAL statement_timeout`）；大于 request 时被截断到 request |
| `DSDF_REQUEST_DEADLINE_MS` | `30000` | `1000`–`600000` | 单次工具调用 / HTTP 请求总预算；`run_select` 的策略 `statement_timeout_ms` 仍按策略，但由该预算封顶 |
| `DSDF_HTTP_SOCKET_TIMEOUT_MS` | `30000` | `1000`–`600000` | HTTP socket 单次读写阻塞上限（`Handler.timeout`）；小于 request 时被提升到 request |

- 三项都必须是正整数：非数字/≤0 → **启动失败（exit 2）**，不会带着错误预算上线；
- 越界值截断到边界，`metadata > request` 截断到 `request`，`socket < request` 提升到 `request`，每次调整写入启动日志 `{"event":"budget_configured",...,"adjustments":[...]}`；
- 改完必须重启（`sudo bash deploy/dev/wsl-dsdf-up.sh up`），`/health` 的 `metadata_timeout_ms` / `request_deadline_ms` / `http_socket_timeout_ms` 显示实际生效值。

## Phase I 策略（授权范围）

Phase I 没有 API Key / 票据，**策略文件就是唯一授权来源**：

- 运行路径：`/etc/dsdf-mcp-policy.json`（环境变量 `DSDF_POLICY_FILE` 可覆盖，模板见包内 `policy.example.json`）；
- 结构：`version` / `default_schema` / `allow` / `deny` / `row_filters` / `limits` / `sql.deny_schemas` / `sql.deny_functions` / `sql.allow_functions`；
- `allow`、`deny` 每项只能是 `schema.*` 或 `schema.table`（简单标识符，`*` 只在表名位置，不支持前缀通配）；
- `deny` 优先于 `allow`；`allow` 为空 = 全部拒绝；`default_schema` 必须在允许的 schema 内；
- `pg_catalog` / `information_schema` / `pg_*` 与 `sql.deny_schemas` 中的 schema 始终拒绝；
- `sql.deny_functions` 默认拦截 `pg_read_file` / `pg_sleep` / `set_config` 等危险函数；它是辅助防线，不是 SQL 防火墙，**必须使用非 superuser 只读数据库账号**；
- `sql.allow_functions` 默认放行 `jsonb_array_elements` / `jsonb_each` / `unnest` 等 `pg_catalog` 内置函数扫描；自定义函数/其他 schema 同名函数仍拒绝；
- 视图按展开后的真实表判定，策略需同时允许视图引用的基表；分区表同理；`diag` 视图若展开到 `public` 基表，需把 `public` 从 `deny_schemas` 移除并精确 allow 这些基表（或等 Phase II 视图级策略）；
- `row_filters`（可选）每项 `{"table": "schema.*|schema.table", "where": "单条布尔谓词"}`；`where` 拒绝空串、`;`、`--`、`/*`、`*/`；命中同一表的多个条目要求**全部**满足（等价 `AND`）；语义见下节（Phase II-B：必需谓词校验）；`where` 文本不写日志、不进 `/health`、不由 selfcheck 打印；
- 策略缺失 / JSON 非法 / 模式非法 ⇒ 服务拒绝启动（exit 2）。

### 行过滤：必需谓词校验（Phase II-B）

```json
"row_filters": [
  {"table": "public.custom_agents", "where": "tenant_id = 10000"},
  {"table": "diag.*", "where": "is_pending = false"}
]
```

- `run_select` 命中 row filter 时**不再改写用户 SQL**：命中策略表的每个基表/别名都必须在自己的 `WHERE` 或 `JOIN ... ON` 中满足该谓词（多表 JOIN / 自连接 / 子查询 / CTE / `UNION` 各分支逐个校验）；`JOIN ... ON a.tenant_id = b.tenant_id` 可把已满足的 `tenant_id` 限制传播到另一侧；
- 支持 `col = literal`、`col IN (...)`、`col IS NULL`（`AND` 组合）；`where` 可用 `:tenant_id` / `$tenant_id` 占位符，从调用的 `tenant_id` 参数取值；
- 缺条件 → `ROW_FILTER_NOT_SATISFIED: <schema.table> [alias] requires <where>`（含表/别名/谓词，多条用 `; `）；谓词形状不支持、SQL 无法解析、多表作用域里列未加别名、策略表只经视图展开到达 → fail closed（`ROW_FILTER_INVALID` / `ROW_FILTER_NOT_SATISFIED`）；
- 有 row filter 时聚合 / `GROUP BY` / `DISTINCT` / `LIMIT` **不再被拒绝**，只要谓词满足；结果只加外层 `LIMIT max_rows+1`；
- `list_tables` / `describe_table` 不受 row filter 影响；
- 仅当**本次查询扫描的 relation 命中** `table` 模式时才要求谓词；`where` 文本不进日志/`/health`/selfcheck（错误消息按设计含 `<where>`）；
- 实现依赖 `sqlglot==30.35.0`（纯 Python，随 `wheelhouse/` 交付），作用域分析不可用时 fail closed；
- **这不是数据库行级安全（RLS）**：不保护绕过 MCP 的直连，`WHERE` 由调用方书写、MCP 只校验不注入；严格行级安全请用 DB RLS；
- 改 `row_filters` 后必须重启（`sudo bash deploy/dev/wsl-dsdf-up.sh up`），并确认 `/health` 的 `policy_version` 已更新。

改范围（例：只放行 `diag` 全部表）：

```bash
sudo tee /etc/dsdf-mcp-policy.json >/dev/null <<'JSON'
{
  "version": 1,
  "default_schema": "diag",
  "allow": ["diag.*"],
  "deny": [],
  "limits": {"max_rows": 200, "max_rows_hard": 1000, "statement_timeout_ms": 15000},
  "sql": {"deny_schemas": ["pg_catalog", "information_schema", "public"]}
}
JSON
sudo python3 /opt/dsdf-mcp/selfcheck.py --policy /etc/dsdf-mcp-policy.json
sudo bash deploy/dev/wsl-dsdf-up.sh up  # 改策略必须重启；脚本会清 8772 旧监听
curl -fsS http://127.0.0.1:8772/health   # 必须含 policy_version + policy_file
```

`run_select` 用 `EXPLAIN (VERBOSE, FORMAT JSON)` 取真实表引用后逐表校验，因此 CTE / JOIN / 子查询 / UNION / 视图展开都按真实表判定；函数扫描（如 `generate_series`）默认拒绝；计划缺 `Node Type` 或 Scan 节点找不到 `Relation Name`/`Schema` 时 fail closed。目标 DWS 若不支持该 EXPLAIN 语法，Phase I 必须暂停（不要降级为正则解析）。

### 安全边界（务必遵守）

- Phase I **不是用户级授权，也不是服务认证**：任何能连通 8772 的客户端都拥有策略文件允许的全部范围；
- 8772 只允许 WeKnora 所在主机/容器网络访问，禁止用户浏览器或办公网直连；
- DWS 账号必须是**非 superuser 的只读账号**；`selfcheck.py --check-db` 会拒绝 superuser；
- 策略文件由 root 所有、只读（`0644 root:root`），进程用户只读；
- 不同智能体需要不同范围时，部署**多个实例**（不同端口 + 不同 `DSDF_POLICY_FILE` + 不同 unit），分别注册，不要用一份策略承载多套权限；
- 若 8772 必须对不可信网络开放，必须启用下面的 Phase II（API Key + ticket，身份由平台注入），不能只靠 Phase I 策略。

## Phase II 动态授权（ticket）

Phase II 在固定策略之上加两层：服务凭证（API Key）与绑定时效的授权 ticket。**两层都可以留空**，留空即保持 Phase I 行为；生产建议全部启用。

**Phase II-A 变更（2026-11-30）**：调用方身份（`tenant_id` / `user_id` / `session_id` / `agent_id`）与 `api_key` 作为**工具参数**传入，WeKnora 本轮不做源码/镜像改造。`X-Bodhi-Context` header 仍支持验签，但不是本轮前置；`DSDF_CONTEXT_SECRET` 因此是可选项。

### 配置

编辑 `/etc/dsdf-mcp.env`（模板已含占位项）：

```bash
DSDF_API_KEY=<随机长字符串>              # 平台以 api_key 参数或 X-DSDF-API-Key header 传入
DSDF_CONTEXT_SECRET=<可选：X-Bodhi-Context 验签密钥；留空=只走参数路径>
DSDF_TICKET_SECRET=<另一个随机长字符串>   # ticket 只需要这个密钥
DSDF_DYNAMIC_POLICIES=/etc/dsdf-mcp-dynamic-policies.json
DSDF_TICKET_MAX_TTL=900                  # 秒；实际取 min(策略 ttl_seconds, 该值)
```

动态策略文件（只有管理员可写，`0644 root:root`）：

```bash
sudo install -m 0644 -o root -g root \
  deploy/services/dsdf-mcp/dynamic-policies.example.json \
  /etc/dsdf-mcp-dynamic-policies.json
# 按现场改动：id / description / ttl_seconds / subjects / policy(allow,limits,sql,row_filters)
```

- 文件不存在：固定策略照常，`request_scope_ticket` 不可用（不算错误）；
- JSON/结构错误：固定策略照常，ticket 关闭（`/health` 的 `dynamic_policy_count=0`，日志 `dynamic_policies_unavailable`）；
- `subjects` 全为空 = 任何主体都不能申请；`enabled=false` = 不能申请且旧 ticket 立即失效；
- 改文件后必须重启并确认 `/health`：`{"dynamic_policy_count":1,"ticket_enabled":true,"api_key_required":true}`。

### 调用方上下文：工具参数（本轮）与 header（可选）

四个工具都接受 `api_key` / `tenant_id` / `user_id` / `session_id` / `agent_id`（三个查询工具另有 `ticket`）：

```text
request_scope_ticket(policy_id, reason?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
list_tables(service_id?, keyword?, ticket?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
describe_table(table, schema?, service_id?, ticket?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
run_select(sql, max_rows?, service_id?, ticket?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
```

- 三个身份字段齐全才构造上下文；缺一个 → `CONTEXT_INVALID`；完全没有 → 使用 ticket 时 `TICKET_CONTEXT_REQUIRED`，不用 ticket 时按固定策略（Phase I 兼容）；
- `agent_id` 可选；ticket 绑定非空 agent 后必须原样带回，否则 `TICKET_AGENT_MISMATCH`；
- `api_key` 与 `X-DSDF-API-Key` header 二选一，`DSDF_API_KEY` 为空则不校验；缺失/错误为 HTTP `401 API_KEY_INVALID`；
- `X-Bodhi-Context` header 若存在则验签，并与参数上下文合并（同名字段必须一致，否则 `CONTEXT_INVALID`）；
- **安全边界（重要）**：参数上下文**没有签名**，能构造工具调用的调用方就能声明任意 `tenant_id`/`user_id`/`session_id`。智能体平台必须把这三个值作为系统注入、禁止模型或用户修改；伪造/挪用风险由平台侧后续解决。具体 Go 补丁与 `mcp_tool_approvals` SQL 仍保留在 `docs/dsdf-mcp-phase2-ticket.md` 第 10 节，供未来启用 header 路径时参考。

### HITL（人工审批）

`request_scope_ticket` 能放宽范围，必须逐次人工确认（不允许会话级预授权）：

```sql
INSERT INTO mcp_tool_approvals (service_id, tool_name, require_approval)
VALUES ('<dsdf mcp_services.id>', 'request_scope_ticket', true)
ON CONFLICT (service_id, tool_name) DO UPDATE SET require_approval = true;
```

审批界面应显示 `policy_id + reason`；`reason` 会在 `ticket_issued` 审计日志里留痕（不记录 ticket 原文）。

### 自检

```bash
sudo python3 /opt/dsdf-mcp/selfcheck.py --env-file /etc/dsdf-mcp.env \
  --policy /etc/dsdf-mcp-policy.json \
  --dynamic-policies /etc/dsdf-mcp-dynamic-policies.json
```

自检只打印“已配置/未启用”和 subjects 计数，不打印任何密钥、ticket 或 `where` 谓词；未配置 ticket 不算失败（Phase I 兼容）。只配 `DSDF_TICKET_SECRET` 是**受支持**的（Phase II-A：调用方由工具参数提供），自检会提示 header 验签未配置。

### 验证要点

- `/health` 四项：`api_key_required` / `dynamic_policy_count` / `ticket_enabled` / `context_header_enabled`；
- 不带凭证：`401 {"error":"API_KEY_INVALID"}`（配置了 key 时，header 与 `api_key` 参数都缺失/错误）；
- 没有上下文参数请求 ticket：`TICKET_CONTEXT_REQUIRED`；只有部分身份参数：`CONTEXT_INVALID`；
- 用 ticket 调 `list_tables`/`describe_table`/`run_select`：`policy_decision` 日志出现 `policy_source="ticket"`、`ticket_jti`、`policy_id`；
- 换用户/会话/租户/Agent 使用同一 ticket：`TICKET_*_MISMATCH`，且**不回退**固定策略；
- 过期/篡改 ticket：`TICKET_EXPIRED` / `TICKET_INVALID`；
- 改动态策略内容或 `version`：旧 ticket `TICKET_POLICY_VERSION_CHANGED`；`enabled=false`：`TICKET_POLICY_DISABLED`。

## WeKnora 注册

新增一个 `mcp_services` 服务，名称可使用 `dsdf_mcp`，URL 为：

```text
http://host.docker.internal:8772/mcp
```

若容器不能解析 `host.docker.internal`，使用宿主机 IP 并加入 WeKnora SSRF 白名单。

启用 Phase II 时，`mcp_services.headers` 可以带服务凭证（与 `DSDF_API_KEY` 一致）：

```sql
UPDATE mcp_services
SET headers = jsonb_build_object('X-DSDF-API-Key', '<与 DSDF_API_KEY 相同的值>'),
    updated_at = now()
WHERE name = 'dsdf_mcp';
```

Phase II-A 的推荐做法是本轮不改 WeKnora：由智能体平台在工具参数里注入 `api_key` 与 `tenant_id` / `user_id` / `session_id` / `agent_id`。`X-Bodhi-Context` **不能**用 `mcp_services.headers` 配置（那是所有会话共用的静态值）；未来若启用 header 路径，必须由 WeKnora 运行时按会话签名注入（见上一节与 `docs/dsdf-mcp-phase2-ticket.md` 第 10 节）。

## 自检与排错

```bash
# 只解析策略 + 校验配置/JVM（不连库）
python3 deploy/services/dsdf-mcp/selfcheck.py \
  --env-file /etc/dsdf-mcp.env \
  --policy /etc/dsdf-mcp-policy.json \
  --dynamic-policies /etc/dsdf-mcp-dynamic-policies.json \
  --python /opt/bodhi-venv/bin/python3

# 额外连库校验：精确表是否存在、当前账号是否有 SELECT 权限、schema.* 的 schema 是否存在
python3 deploy/services/dsdf-mcp/selfcheck.py \
  --env-file /etc/dsdf-mcp.env \
  --policy /etc/dsdf-mcp-policy.json --check-db
journalctl -u dsdf-mcp -n 80
```

自检默认只解析策略文件并验证配置、Jar 文件及驱动运行时，不执行 DWS 查询；`--check-db` 才会连库。策略解析失败返回非 0。自检会打印 `row_filters` 的条数与 `table` 模式（不打印 `where` 谓词），校验 row filter 是否落在 `allow` 范围内，并用 sqlglot 逐条校验谓词形状（Phase II-B：只支持 `col = literal` / `col IN (...)` / `col IS NULL` 与 `AND`，占位符仅 `:tenant_id`/`$tenant_id`；不打印谓词原文）；同时检查 `sqlglot` 是否可用。Phase II 部分只打印“已配置/未启用”、subjects 计数与策略状态，**不打印密钥**。MCP `/health` 也不需要发起数据库连接，返回 `policy_version`、`policy_file`、`api_key_required`、`dynamic_policy_count`、`ticket_enabled`。

stdout（systemd `StandardOutput=append:/var/log/dsdf-mcp.log`）每次启动/调用输出 JSON 行：

| event | 字段 |
|---|---|
| `policy_loaded` | `policy_file` / `version` / `allowed_schemas` / `row_filters`（pattern）/ `limits` |
| `security_configured` | `api_key_required` / `ticket_enabled` / `ticket_max_ttl` |
| `dynamic_policies_loaded` / `dynamic_policies_unavailable` | `file` / `count` / `policies`（id、version、enabled、ttl、subjects 计数、scope_hash）或 `error` |
| `ticket_issued` | `jti` / `tenant_id` / `user_id` / `session_id` / `agent_id` / `policy_id` / `policy_version` / `expires_at` |
| `policy_decision` | `tool` / `decision` / `reason` / `tables` / `policy_version` / `policy_source`（fixed/ticket）/ `ticket_jti`、`policy_id`（ticket 时）/ `row_filter_count`（命中时） |
| `tool_call` | `tool` / `is_error` / `duration_ms` / `policy_version` |

不记录 SQL 明文、工具参数、ticket/context/API key 原文、row filter 谓词及其常量、连接串或口令；启动错误仍写 `stderr`（`/var/log/dsdf-mcp.err.log`）。

```bash
grep -E 'policy_loaded|security_configured|dynamic_policies|ticket_issued|policy_decision|tool_call' \
  /var/log/dsdf-mcp.log | tail -20
```

## 回滚


```bash
sudo systemctl disable --now dsdf-mcp
```

WeKnora 中移除或停用 `dsdf_mcp` 服务；DWS 数据库本身不会被修改。
