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
- pip 可访问 JayDeBeApi 1.2.3（或内部 wheel 镜像）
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

3. 安装器会在首次运行时复制环境模板到 `/etc/dsdf-mcp.env`、复制策略模板 `policy.example.json` 到 `/etc/dsdf-mcp-policy.json`（`0644 root:root`），并退出。编辑这两个文件后再次运行安装器；安装器优先使用包内 `wheelhouse/` 离线安装 JayDeBeApi，再验证配置、策略和 JVM/JDBC 依赖，最后启用服务。策略模板缺失时安装器直接报错退出。
4. 验证服务：

   ```bash
   curl -fsS http://127.0.0.1:8772/health
   ```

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
- `row_filters`（可选）每项 `{"table": "schema.*|schema.table", "where": "单条布尔谓词"}`；`where` 拒绝空串、`;`、`--`、`/*`、`*/`；多个匹配用 `AND` 连接；`where` 文本不写日志、不进 `/health`、不由 selfcheck 打印；
- 策略缺失 / JSON 非法 / 模式非法 ⇒ 服务拒绝启动（exit 2）。

### 行过滤（Phase I 结果级 guard）

```json
"row_filters": [
  {"table": "diag.tool_dimension", "where": "category_code = 'runtime_control'"},
  {"table": "diag.*", "where": "is_pending = false"}
]
```

- `run_select` 命中 row filter 时会执行 `SELECT * FROM (<用户 SQL>) AS _dsdf_policy_q WHERE (<filter...>) LIMIT max_rows+1`；`list_tables` / `describe_table` 不受行过滤影响；
- 仅当**本次查询扫描的 relation 命中** `table` 模式时才应用；多个匹配用 `AND`；
- 为保证谓词能覆盖全部行，命中 row filter 时执行计划中出现 `Aggregate` / `Group`（含 `HashAggregate` / `GroupAggregate`）/ `WindowAgg` / `Unique` / `SetOp` / `Limit` 的查询会被拒绝（`ROW_FILTER_UNSUPPORTED_PLAN`），因此 `GROUP BY`、聚合、`DISTINCT`、`UNION`、`LIMIT` 都不能与 row filter 同时使用；
- 谓词列不在结果中/歧义 → `ROW_FILTER_NOT_APPLICABLE: ...`（只回列名提示，不含谓词常量），**不会**放行未过滤结果；
- **这是结果级 guard，不是数据库行级安全（RLS）**：不保护绕过 MCP 的直连，也不能表达多表各自的谓词语义；严格行级安全请走 Phase II/DB RLS；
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
- 若 8772 必须对不可信网络开放，必须等 Phase II 的 API Key / 票据，不能靠 Phase I 策略。

## WeKnora 注册


新增一个 `mcp_services` 服务，名称可使用 `dsdf_mcp`，URL 为：

```text
http://host.docker.internal:8772/mcp
```

若容器不能解析 `host.docker.internal`，使用宿主机 IP 并加入 WeKnora SSRF 白名单。

## 自检与排错

```bash
# 只解析策略 + 校验配置/JVM（不连库）
python3 deploy/services/dsdf-mcp/selfcheck.py \
  --env-file /etc/dsdf-mcp.env \
  --policy /etc/dsdf-mcp-policy.json \
  --python /opt/bodhi-venv/bin/python3

# 额外连库校验：精确表是否存在、当前账号是否有 SELECT 权限、schema.* 的 schema 是否存在
python3 deploy/services/dsdf-mcp/selfcheck.py \
  --env-file /etc/dsdf-mcp.env \
  --policy /etc/dsdf-mcp-policy.json --check-db
journalctl -u dsdf-mcp -n 80
```

自检默认只解析策略文件并验证配置、Jar 文件及驱动运行时，不执行 DWS 查询；`--check-db` 才会连库。策略解析失败返回非 0。自检会打印 `row_filters` 的条数与 `table` 模式（不打印 `where` 谓词），并校验 row filter 是否落在 `allow` 范围内。MCP `/health` 也不需要发起数据库连接，返回 `policy_version` 与 `policy_file`。

stdout（systemd `StandardOutput=append:/var/log/dsdf-mcp.log`）每次启动/调用输出 JSON 行：

| event | 字段 |
|---|---|
| `policy_loaded` | `policy_file` / `version` / `allowed_schemas` / `row_filters`（pattern）/ `limits` |
| `policy_decision` | `tool` / `decision` / `reason` / `tables` / `policy_version` / `row_filter_count`（命中时） |
| `tool_call` | `tool` / `is_error` / `duration_ms` / `policy_version` |

不记录 SQL 明文、工具参数、row filter 谓词及其常量、连接串或口令；启动错误仍写 `stderr`（`/var/log/dsdf-mcp.err.log`）。

```bash
grep -E 'policy_loaded|policy_decision|tool_call' /var/log/dsdf-mcp.log | tail -20
```

## 回滚


```bash
sudo systemctl disable --now dsdf-mcp
```

WeKnora 中移除或停用 `dsdf_mcp` 服务；DWS 数据库本身不会被修改。
