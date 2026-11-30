# Handoff：dsdf-mcp Phase I 策略生效与 WHERE 控制

日期：2026-11-29  
交接对象：`dsdf-mcp` 开发子智能体  
工作目录：`c:\Users\PHJY\source\bodhi2`（WSL：`/mnt/c/Users/PHJY/source/bodhi2`）

## 1. 上轮已完成的内容

Phase I 已实现“策略文件驱动的表范围校验”，不依赖 header/工具参数，不依赖 API Key/票据/用户上下文。核心文件：

- `tools/dsdf-mcp/policy.py`：策略加载、allow/deny、limits、deny_functions、allow_functions；
- `tools/dsdf-mcp/sql_scope.py`：从 `EXPLAIN (VERBOSE, FORMAT JSON)` 提取 relation，校验 scan/function；
- `tools/dsdf-mcp/server.py`：三个工具统一 `_active_policy()`，`run_select` 先 EXPLAIN 再校验；
- `tools/dsdf-mcp/jdbc.py`：只读事务、`SET LOCAL search_path`、`statement_timeout`、`explain()`；
- `deploy/services/dsdf-mcp/policy.example.json`：默认 `diag.*`；
- `deploy/services/dsdf-mcp/{install.sh,selfcheck.py,README.md}`；
- `docs/dsdf-mcp-phase1-policy.md`：Phase I 设计与真实 API 验证记录；
- 测试：`tests/services/dsdf_mcp/{test_policy,test_sql_scope,test_server,test_selfcheck}.py`、`tests/delivery/dsdf/test_dsdf_pack.py`。

当前单测：**75 passed**（policy/sql 31、server 25、selfcheck+delivery+layout/systemd 19）。  
当前真实 MCP API（临时实例 8773，同一 `/etc/dsdf-mcp.env` + JDBC JAR + 真实 DWS）已验证：

- DWS 支持 `EXPLAIN (VERBOSE, FORMAT JSON)`；
- `list_tables` 只返回 diag；
- `describe_table(diag.tool_dimension)` 成功，`describe_table(analytics.fact_sales)` → `TABLE_OUT_OF_SCOPE`；
- `run_select(diag.tool_dimension)` 成功；
- `run_select(pg_catalog.pg_class)` / `information_schema` / CTE 系统表 → `TABLE_OUT_OF_SCOPE`；
- `run_select(pg_sleep(1))` → `SQL_FUNCTION_NOT_ALLOWED`；
- `diag.agent_tool_call_fact` 是视图，展开到 `public.messages`、`public.custom_agents`、`diag.tool_dimension` + `pg_catalog.jsonb_array_elements`；默认 `diag.*` 下 `run_select` 返回 `TABLE_OUT_OF_SCOPE: public.custom_agents, public.messages`（预期，需配置基表或 Phase II 视图级策略）。

## 2. 当前故障（前端仍不受策略控制）

现场证据（2026-11-29 20:40 左右）：

- `/etc/systemd/system/dsdf-mcp.service` 已是新 unit：`ExecStart` 指 repo `tools/dsdf-mcp/server.py`，`DSDF_POLICY_FILE=/etc/dsdf-mcp-policy.json`，`StandardOutput=append:/var/log/dsdf-mcp.log`；
- `/etc/dsdf-mcp-policy.json` 已存在，内容为 `version=1, default_schema=diag, allow=["diag.*"], deny_schemas=[pg_catalog,information_schema,public]`，无 row filter；
- `systemctl is-active dsdf-mcp` = `active`，但 `journalctl` 显示重启计数 275+，每次 `Main process exited, code=exited, status=1/FAILURE`；
- `/var/log/dsdf-mcp.err.log` 有：
  - `policy_loaded`（新代码已加载策略）；
  - `OSError: [Errno 98] Address already in use`（监听 8772 失败）；
- `/var/log/dsdf-mcp.log` 为 **0 字节**（policy 日志走 stderr，未进 stdout 日志）；
- `curl 127.0.0.1:8772/health` 返回 `{"ok":true,"server":"dsdf-mcp","tools":3}`，**没有 policy_version** → 实际是旧进程；
- `ps` 可见两个 repo dsdf server 进程：旧 PID 约 `3344011`（长期占用 8772，旧代码），以及 systemd 不断重启的新进程（如 `3518861`，bind 失败）。

**根因：旧的手工/旧代码进程占用 8772，systemd 新代码永远无法监听；前端访问旧进程，所以策略不生效。**

注意：当前 shell 无免密 sudo，不能直接 kill 旧进程。请在代码/脚本中修好重启路径，并给用户可执行命令；临时验证用 8773 实例，不要动 8772。

## 3. 本轮必须完成的需求

### A. 让策略真正生效（P0）

1. 修复 `deploy/dev/wsl-dsdf-up.sh`（或新增 restart 脚本）：
   - `systemctl stop dsdf-mcp`；
   - `systemctl reset-failed dsdf-mcp`；
   - kill 占用 8772 的旧进程（`fuser -k 8772/tcp`，不可用时 `ss` 解析 PID / `pkill -f 'tools/dsdf-mcp/server.py'`，注意只杀旧实例）；
   - `systemctl start dsdf-mcp`（不要 restart 循环）；
   - 等待 `/health`，**必须包含 `policy_version` 和 `policy_file`**；若没有，明确报“旧进程仍占用 8772”；
   - 打印 `systemctl status --no-pager`、`journalctl -u dsdf-mcp -n 30`。
   - 脚本必须 root 执行；不要尝试交互式 sudo。
2. `server.py`：
   - 三个工具继续只从策略文件取授权，不依赖 header、不依赖工具参数；默认 `/etc/dsdf-mcp-policy.json`（`DSDF_POLICY_FILE`/`--policy` 可覆盖）；
   - `/health` 增加 `policy_version`（已有）和 `policy_file`；
   - 启动日志 `policy_loaded` 保留；新增 `tool_call` 事件：每次 `tools/call` 记录 `tool`、`is_error`、`duration_ms`、`policy_version`，不记录 SQL/参数；
   - `policy_decision` 事件保留（tool/decision/reason/tables/policy_version），确保写入 **stdout**（`logging.basicConfig(stream=sys.stdout, ...)`），这样 systemd 的 `StandardOutput=append:/var/log/dsdf-mcp.log` 才能看到；错误仍走 stderr。
3. 用临时实例（8773）验证新代码 + 真实 DWS：
   - 源 `/etc/dsdf-mcp.env` 前先 `tr -d '\r'`（该文件是 CRLF）；
   - `export JAVA_HOME=/opt/temurin-21-jre`；
   - `/opt/bodhi-venv/bin/python3 tools/dsdf-mcp/server.py --host 127.0.0.1 --port 8773 --policy <tmp policy>`；
   - 用 MCP HTTP 调用验证三个工具；
   - 结束时 kill 临时进程，清理 /tmp。

### B. 新增 WHERE 条件控制（P0，按 Phase I 简化模式）

策略文件新增：

```json
"row_filters": [
  {"table": "diag.tool_dimension", "where": "category_code = 'runtime_control'"},
  {"table": "diag.*", "where": "is_pending = false"}
]
```

要求：

- `table` 支持 `schema.*` / `schema.table`（与 allow/deny 同一套模式校验）；`where` 必须是单条布尔 SQL 谓词；拒绝空串、`;`、`--`、`/*`、`*/`；
- 匹配规则：对 EXPLAIN 提取到的 relation，收集所有匹配的 row filter；多个用 `AND` 连接；没有匹配则不加；
- **Phase I 采用结果级 WHERE guard**（不做 SQL 解析/改写）：
  > 已被取代：自 2026-11-30（Phase II-B）起 `row_filters` 为**必需谓词校验**（sqlglot 作用域分析，`ROW_FILTER_NOT_SATISFIED` / `ROW_FILTER_INVALID`，不再包外层 `WHERE`、不再拒绝聚合/`LIMIT`）。下列结果级 guard 内容仅为本轮历史记录，现行语义见 `docs/dsdf-mcp-phase2-ticket.md` §12.2 / §14。
  - 若存在匹配的 row filter，执行前递归检查 EXPLAIN 计划节点类型；出现 `Aggregate`、`Group`、`WindowAgg`、`Unique`、`SetOp`、`Limit` 时拒绝，返回 `ROW_FILTER_UNSUPPORTED_PLAN`（防止聚合/limit 绕过结果级过滤）；
  - 执行 SQL：
    ```sql
    SELECT * FROM (
      <用户 SQL>
    ) AS _dsdf_policy_q
    WHERE (<filter1>) AND (<filter2>)
    LIMIT <limit+1>
    ```
  - 如果 WHERE 引用的列不在结果中/歧义，数据库报错 → 返回 `ROW_FILTER_NOT_APPLICABLE: <sanitized>`，不得放行原始结果；
  - 日志只记录 `row_filter_count` 和匹配表，不记录 where 表达式（可能含敏感常量）；
- `list_tables` / `describe_table` 不需要应用 row filter（它们是元数据/DDL 范围）；`run_select` 必须应用；
- 策略变更仍需重启（或新增 SIGHUP reload；可选，若实现需测试）；
- `policy.example.json` 加 `"row_filters": []`；
- `selfcheck.py` 打印/校验 row_filters（可只打印匹配模式与数量，不打印 where 值）；
- 文档说明：Phase I 的 WHERE 是**结果级 guard**，不是 DB 行级安全；带聚合/window/distinct/limit 的查询会被拒绝；需要严格行级/多表语义时走 Phase II/DB RLS。

### C. 验收（必须真实 MCP API）

1. 8772 旧进程被清理，systemd 新进程稳定；`/health` 有 `policy_version` 和 `policy_file`；不再 `Address already in use`；
2. `list_tables`/`describe_table`/`run_select` 均按 `/etc/dsdf-mcp-policy.json`；
3. 修改策略 allow/deny（例如只允许 `diag.tool_dimension`，不允许 `diag.*`）→ 重启 → list/describe/run 行为随之变化；
4. 加 row filter（例如 `diag.tool_dimension` 的 `category_code = 'runtime_control'`）→ `run_select SELECT * FROM diag.tool_dimension` 行数/内容被过滤；改 where → 重启 → 结果变化；
5. `run_select` 带 `GROUP BY`/聚合/`LIMIT` 且策略有 row filter → 明确拒绝；
6. 日志：`/var/log/dsdf-mcp.log`（或明确的 policy 日志文件）能看到 `policy_loaded`、`tool_call`、`policy_decision`；不含 SQL 明文/口令；
7. 单测覆盖：row_filters 解析/非法 where/匹配、结果级 WHERE、聚合/limit 拒绝、DB 错误不泄露；全绿；
8. 不提交/不 push；不修改 `.clinerules/**`；不修改系统 8772 旧进程（只提供 root 重启脚本/命令）。

## 4. 临时实例验证配方（可复用）

```bash
# 在 WSL 中
cd /mnt/c/Users/PHJY/source/bodhi2
tr -d '\r' < /etc/dsdf-mcp.env > /tmp/dsdf.env
set -a; . /tmp/dsdf.env; set +a
export JAVA_HOME=/opt/temurin-21-jre
export PATH="$JAVA_HOME/bin:$PATH"
cp deploy/services/dsdf-mcp/policy.example.json /tmp/policy.json
/opt/bodhi-venv/bin/python3 tools/dsdf-mcp/server.py \
  --host 127.0.0.1 --port 8773 --policy /tmp/policy.json >/tmp/dsdf.log 2>&1 &
# 用 curl POST /mcp 调 list_tables/describe_table/run_select
# 结束：kill %1；rm -f /tmp/dsdf.env /tmp/policy.json /tmp/dsdf.log
```

可用真实表：`diag.tool_dimension`（BASE TABLE，已验证 `run_select` 成功）。  
`diag.agent_tool_call_fact`/`agent_turn_fact` 是视图，默认 `diag.*` 会被 `public` 基表拒绝；不要为了测试 WHERE 强行把 public 全部放开，优先用 base table 验证 row filter。

## 5. 约束

- Phase I 不引入 API Key/票据/用户上下文/WeKnora 改造/DB 最小权限；
- 不新增第三方 Python 依赖（不要 sqlglot/pglast）；
- 只读；不写 DWS 数据；
- 不改 `.clinerules/**`；不 commit/push；
- 代码中的策略只引用通用的 schema/table/where 概念，不硬编码业务领域名词；示例数据放 `deploy/services/dsdf-mcp/policy.example.json`/文档；
- 完成后汇报：改动文件、测试命令与结果、真实 API 结果、root 重启命令、仍未覆盖项。

## 6. 最终拓扑（2026-11-29 恢复后）

| 服务 | 端口 | 用途 | WeKnora MCP 服务行 | 挂载 Agent |
|---|---:|---|---|---|
| agent_diag | 8771 | 本机 analytics/diag 自助查询（智能体运行状态监控） | `agent_diag` / `a7c1f0d2-1b2e-4f3a-9c4d-b0d100000003` | `智能问数（智能体运行状态监控）` (`e7976876...`) |
| dsdf-mcp | 8772 | 内网 DWS 只读查询 + 策略文件 | `dsdf_mcp` / `871cc94a-9271-48ae-bc97-6143a543ce20` | 内置 `builtin-smart-reasoning`（智能推理）+ `it_platform` |

- 8771 dev unit：`deploy/dev/bodhi2-agent-diag.service`，代码 `tools/agent-diag/server.py`；旧 8771 孤儿进程（`tools/domain-mcp/analytics_sql/server.py`）已清理。
- 8772 unit：`dsdf-mcp.service`，策略 `/etc/dsdf-mcp-policy.json`（version=2，allow diag.* + public.*）。
- 不要把 `agent_diag` 的 URL 指向 8772；两个服务是不同数据源/不同 Agent 用途。
