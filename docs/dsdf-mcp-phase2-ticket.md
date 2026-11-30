# dsdf-mcp Phase II：动态授权 Ticket（方案 A）

日期：2026-11-29  
范围：仅 8772 dsdf-mcp；8771 agent_diag 不纳入。  
前置：Phase I 固定策略已上线（`/etc/dsdf-mcp-policy.json`，version=2）。

## 1. 目标

在固定策略之上增加动态授权：

1. 新增 MCP 工具 `request_scope_ticket(policy_id, reason?)`；
2. 该工具经 WeKnora HITL 人工审批后，签发一个绑定 `tenant/user/session`（`agent` 可选）的 ticket；
3. ticket 绑定一个预定义的动态策略；
4. `list_tables` / `describe_table` / `run_select` 接受可选 `ticket`；
5. 有有效 ticket 时，动态策略**替换**固定策略；无 ticket 时走固定策略；
6. ticket 绑定不符（其他会话/用户/租户；Agent 若上下文提供）→ 拒绝，不回退固定策略；
7. 动态策略同样受硬规则约束（系统 schema、危险函数、只读、硬上限）。

## 2. 前置：可信上下文

当前 WeKnora `ToolExecContext` 有 user/session，但未传给 MCP。Phase II 需要 WeKnora 在每次 MCP 调用上注入签名头：

```text
X-Bodhi-Context: base64url(payload) + "." + base64url(HMAC-SHA256(secret, base64url(payload)))
payload = {
  "v": 1, "aud": "dsdf-mcp",
  "iat": ..., "exp": ..., "jti": "...",
  "sub": {"tenant_id": "...", "user_id": "...", "session_id": "...", "agent_id": "..."},
  "request_id": "..."
}
```

约束：

- 上下文必须由 WeKnora 运行时在模型参数解析后注入，不能由模型/工具参数提供；
- dsdf 验签、`aud`、`exp`；`X-Bodhi-Context` 只在 `request_scope_ticket` 和带 ticket 的工具调用中强制；
- 无 ticket 的固定策略调用可暂不要求上下文，保证 Phase I 兼容；
- 独立密钥：`DSDF_CONTEXT_SECRET`（上下文）、`DSDF_TICKET_SECRET`（ticket），不要混用。

WeKnora 侧补丁（需在 WeKnora 源码/镜像构建侧落地）：

- `internal/agent/tools/mcp_tool.go`：从 `ToolExecContext` 取 user/session/request，tenant 从 `types.CallerFromContext(ctx)` 取；把签名上下文传给 `CallTool`；
- `internal/mcp/client.go`：给 `CallTool` 增加 header 参数或新增 `CallToolWithHeaders`；
- 配置 `BODHI_CONTEXT_SECRET`；
- HITL：`mcp_tool_approvals` 为 dsdf 的 `request_scope_ticket` 配置 `require_approval=true`，按高风险、每次审批（不允许会话级预授权）；审批界面显示 `policy_id + reason`。

本机当前没有 WeKnora 源码/构建目录；本轮先交付 dsdf 核心与 Go 补丁说明/契约，WeKnora E2E 需源码/镜像侧配合。

## 3. API Key

- dsdf 读取 `DSDF_API_KEY`，校验 `X-DSDF-API-Key`（常量时间）；
- `DSDF_API_KEY` 为空时保持 Phase I 兼容（不校验），但生产必须设置；
- WeKnora `mcp_services.headers` 增加 `X-DSDF-API-Key`；
- API Key 只证明调用方是 WeKnora 服务，不证明用户；用户身份来自 `X-Bodhi-Context`。

## 4. Ticket

格式：

```text
ticket = base64url(payload) + "." + base64url(HMAC-SHA256(secret, base64url(payload)))
payload = {
  "v": 1,
  "iss": "dsdf-mcp",
  "aud": "dsdf-mcp",
  "jti": "...",
  "iat": ..., "nbf": ..., "exp": ...,
  "sub": {"tenant_id": "...", "user_id": "...", "session_id": "...", "agent_id": "..."},
  "policy": {"id": "...", "version": 1, "scope_hash": "sha256:..."},
  "issued_by": "weknora_hitl",
  "reason": "..."
}
```

- `DSDF_TICKET_SECRET`；支持 `kid`（可选）；
- TTL 取动态策略 `ttl_seconds`，上限 `DSDF_TICKET_MAX_TTL`（默认 900 秒）；
- `scope_hash` 是动态策略 `policy` 对象规范化 JSON（sort_keys）的 sha256；
- 校验签名、aud、exp/nbf、subject（tenant/user/session/agent 全部匹配）、策略存在/版本/哈希/启用；
- 错误码：`TICKET_INVALID`、`TICKET_EXPIRED`、`TICKET_AUDIENCE_MISMATCH`、`TICKET_TENANT_MISMATCH`、`TICKET_USER_MISMATCH`、`TICKET_SESSION_MISMATCH`、`TICKET_AGENT_MISMATCH`、`TICKET_POLICY_NOT_FOUND`、`TICKET_POLICY_VERSION_CHANGED`、`TICKET_POLICY_DISABLED`、`TICKET_CONTEXT_REQUIRED`、`TICKET_SUBJECT_MISMATCH`。

## 5. 动态策略

运行时文件：`/etc/dsdf-mcp-dynamic-policies.json`（`DSDF_DYNAMIC_POLICIES` 可覆盖）。  
仓库模板：`deploy/services/dsdf-mcp/dynamic-policies.example.json`。

```json
{
  "policies": [
    {
      "id": "dyn_public_agents_readonly",
      "version": 1,
      "description": "临时只读访问 public.custom_agents",
      "enabled": true,
      "ttl_seconds": 600,
      "subjects": {
        "tenant_ids": ["10000"],
        "user_ids": [],
        "session_ids": [],
        "agent_ids": [],
        "roles": []
      },
      "policy": {
        "default_schema": "public",
        "allow": ["public.custom_agents"],
        "deny": [],
        "limits": {"max_rows": 200, "max_rows_hard": 1000, "statement_timeout_ms": 15000},
        "sql": {
          "deny_schemas": ["pg_catalog", "information_schema"],
          "deny_functions": ["pg_read_file", "pg_sleep", "set_config"],
          "allow_functions": ["jsonb_array_elements", "jsonb_each", "unnest"]
        },
        "row_filters": []
      }
    }
  ]
}
```

- 复用 Phase I `Policy.from_mapping()` 解析 `policy` 对象；
- `DynamicPolicy` 额外保存 id/version/description/enabled/ttl/subjects；
- `subjects` 为空 = 不允许任何主体申请；必须显式配置；当前 WeKnora `ToolExecContext` 没有 AgentID，Phase II 的动态策略应优先使用 `tenant_ids` / `user_ids` / `session_ids`，不要依赖 `agent_ids`；
- 动态策略文件缺失/非法：固定策略仍可用，但 `request_scope_ticket` 返回 `DYNAMIC_POLICY_NOT_CONFIGURED`；
- 策略版本/内容变化 → 旧 ticket 的 scope_hash 失效；
- 动态策略只能由管理员预定义，agent 不能运行时自定义 allow/where。

## 6. 工具契约

新增第 4 个工具：

```text
request_scope_ticket(policy_id, reason?)
  -> {ok, ticket, policy_id, policy_version, expires_at, scope_summary}
```

现有三个工具增加可选 ticket：

```text
list_tables(service_id?, keyword?, limit?, offset?, ticket?)
describe_table(table, schema?, service_id?, ticket?)
run_select(sql, max_rows?, service_id?, ticket?)
```

行为：

| 场景 | 生效策略 |
|---|---|
| 无 ticket | 固定策略 |
| 有效 ticket | ticket 绑定的动态策略（替换固定策略） |
| ticket 无效/过期/绑定不符 | 拒绝，不回退 |
| ticket 策略版本/哈希变化 | 拒绝，要求重新申请 |

`request_scope_ticket` 必须：

- 校验 API Key；
- 强制校验 `X-Bodhi-Context`；
- 校验动态策略存在/启用/未过期；
- 校验 subject 在 `subjects` 白名单内；
- 不接受模型传入任意 allow/where；
- 签发后审计 `ticket_issued`；
- 返回 `scope_summary`（description/allow patterns/row_filter_count/limits），不返回 where 值。

## 7. 有效策略解析

```text
if ticket:
    context = verify_context(X-Bodhi-Context)   # 必须
    claims  = verify_ticket(ticket, context)
    dynamic = registry.require(claims.policy.id, claims.policy.version, claims.policy.scope_hash)
    effective = dynamic.policy
    source = "ticket"
else:
    effective = fixed_policy
    source = "fixed"
```

- 硬规则始终在代码层追加（系统 schema、危险函数、只读、单语句、硬上限），动态策略不能覆盖；
- `list_tables` 使用 effective policy 的 allowed_schemas/allow/deny；
- `describe_table` 使用 effective policy 的 default_schema/allow/deny；
- `run_select` 使用 effective policy 的 limits/sql/row_filters；
- 有 ticket 时，`policy_decision` 日志增加 `policy_source="ticket"`、`ticket_jti`、`policy_id`；无 ticket 为 `"fixed"`；
- 不记录 ticket 原文/where 常量/密钥。

## 8. 代码组织

新增：

- `tools/dsdf-mcp/context.py`：`ContextError`、`ContextSubject`、`ContextVerifier`、`sign()` / `verify()`（HMAC 签名/验签）；
- `tools/dsdf-mcp/ticket.py`：`TicketError`、`TicketSubject`、`TicketClaims`、`TicketSigner`、`issue()` / `verify()`；
- `tools/dsdf-mcp/dynamic_policy.py`：`DynamicPolicy`、`DynamicSubjects`、`DynamicPolicyRegistry`、`scope_hash()`；
- `deploy/services/dsdf-mcp/dynamic-policies.example.json`；
- `tests/services/dsdf_mcp/test_context.py`、`test_ticket.py`、`test_dynamic_policy.py`。

修改：

- `tools/dsdf-mcp/server.py`：
  - `do_POST` 读取 `X-DSDF-API-Key`、`X-Bodhi-Context`；
  - `handle_rpc(req, context=None)` → `call_tool(name,args,context)`；
  - 四个工具；
  - `request_scope_ticket`；
  - effective policy resolution/audit；
  - `/health` 增加 `api_key_required`（布尔）、`dynamic_policy_count`、`ticket_enabled`（不泄露密钥）；
- `tools/dsdf-mcp/policy.py`：暴露 canonical JSON/scope hash 所需的稳定序列化（不要改变 Phase I 语义）；
- `deploy/services/dsdf-mcp/dsdf-mcp.env.example`：`DSDF_API_KEY`、`DSDF_CONTEXT_SECRET`、`DSDF_TICKET_SECRET`、`DSDF_DYNAMIC_POLICIES`、`DSDF_TICKET_MAX_TTL`；
- `deploy/services/dsdf-mcp/selfcheck.py`：检查 API key/context/ticket 配置（不打印密钥）、动态策略解析；
- `tools/delivery/pack_dsdf.py`：打包新增模块/模板；
- README/install/unit：新增配置说明；
- `tests/services/dsdf_mcp/test_server.py`：契约测试允许第 4 个工具；新增 API key/context/ticket 场景；`test_dsdf_pack.py` 断言新文件。

## 9. 验收

### 单测

1. context 签名/验签/过期/篡改/aud；
2. ticket 签发/验签/过期/aud/tenant/user/session/agent mismatch/策略版本/哈希；
3. 动态策略解析/主体白名单/scope hash/disabled/missing；
4. `request_scope_ticket`：无 context/无 API key/策略不存在/主体不允许/成功签发；
5. 三工具：无票固定策略；有效票动态策略；错票拒绝；过期拒绝；无票不回退；
6. 硬规则不可覆盖；
7. API key 缺失/错误拒绝；
8. 日志字段/无密钥/SQL 明文。

### 真实 MCP API（临时实例）

- 用测试脚本生成签名 `X-Bodhi-Context`（模拟 WeKnora 补丁）；
- 请求 `request_scope_ticket` → 得到一个绑定 user/session 的 ticket；
- 用 ticket 调用 `list_tables/describe_table/run_select`，动态策略生效（例如 `public.custom_agents`）；
- 换 session/user 使用 ticket → mismatch；
- 无 ticket → 固定策略；
- 过期/篡改 → 拒绝；
- 记录审计日志。

### WeKnora E2E（前置）

- WeKnora 源码/镜像应用 `mcp_tool.go`/`client.go` 上下文补丁；
- `mcp_tool_approvals` 配置 `request_scope_ticket` HITL；
- 新会话申请→审批→三工具使用；另一会话失败。

## 10. WeKnora 补丁说明（参考实现，本机未验证）

本机没有 WeKnora 源码/构建目录（只有 `wechatopenai/weknora-app:latest` 镜像与部署配置），下面是需要源码/镜像侧落地的**准确契约**。dsdf 侧已按同一格式实现并用签名脚本完成真实 API 验收（见第 11 节）。

### 10.1 `internal/mcp/client.go`

`CallTool` 需要能带每次调用的 header（不要把 header 塞进全局 client 配置，否则会跨会话串身份）：

```go
// CallToolWithHeaders 只在本次调用上附加 header，其它逻辑与 CallTool 相同。
func (c *Client) CallToolWithHeaders(ctx context.Context, name string,
    args map[string]any, headers map[string]string) (*CallToolResult, error) {
    // 1. 与现有 CallTool 相同的 JSON-RPC 组装（tools/call）
    // 2. 在 http.NewRequestWithContext 之后：
    for k, v := range headers {
        req.Header.Set(k, v)
    }
    // 3. 其余（SSRF 校验、超时、错误处理、Session-Id）保持原样
}
```

`CallTool(ctx, name, args)` 保留为 `CallToolWithHeaders(ctx, name, args, nil)`，避免影响其它 MCP 服务。

### 10.2 `internal/agent/tools/mcp_tool.go`

在 LLM 参数解析完成、真正发出 `tools/call` 之前注入上下文（**不能**读模型参数里的 user/session）：

```go
const contextHeader = "X-Bodhi-Context"

// ToolExecFromContext 已存在于 internal/agent/tools/exec_context.go。
execMeta, _ := ToolExecFromContext(callCtx)
tenantID := types.CallerFromContext(callCtx).TenantID
agentID := "" // 当前 ToolExecContext 没有 AgentID；若你们的 fork 已加，则取之
headers := map[string]string{}
if secret := os.Getenv("BODHI_CONTEXT_SECRET"); secret != "" && execMeta != nil {
    token, err := bodhi.SignContext(secret, bodhi.ContextPayload{
        TenantID:  tenantID,
        UserID:    execMeta.UserID,
        SessionID: execMeta.SessionID,
        AgentID:   agentID,
        RequestID: execMeta.RequestID,
        TTL:       5 * time.Minute,
    })
    if err != nil {
        return nil, fmt.Errorf("sign caller context: %w", err)
    }
    headers[contextHeader] = token
}
// 在 connectAndCall 内、实际 client.CallTool(...) 之前：
result, err := client.CallToolWithHeaders(callCtx, t.mcpTool.Name, input, headers)
```

注意：

- `BODHI_CONTEXT_SECRET` 必须与 dsdf 的 `DSDF_CONTEXT_SECRET` 相同；空值时**不要**发送伪造 header，dsdf 会按“无上下文”处理（ticket 工具 fail closed）；
- 只签名 `ToolExecFromContext` + `types.CallerFromContext` 的值，模型输出的任何 `user_id`/`tenant_id` 参数都必须忽略；
- 当前 `ToolExecContext` **没有 AgentID 字段**；Phase II 先以 tenant/user/session 为准。动态策略 `subjects` 不要依赖 `agent_ids`，除非你们的 fork 额外提供了可信 agent claim；
- API Key 走 `mcp_services.headers`（静态），不要和上下文混在一起。

### 10.3 签名 helper（与 dsdf `context.py` 对齐）

```go
type ContextPayload struct {
    TenantID  string
    UserID    string
    SessionID string
    AgentID   string
    RequestID string
    TTL       time.Duration
}

func SignContext(secret string, p ContextPayload) (string, error) {
    now := time.Now().Unix()
    claims := map[string]any{
        "v": 1, "aud": "dsdf-mcp",
        "iat": now, "nbf": now, "exp": now + int64(p.TTL.Seconds()),
        "jti": uuid.NewString(),
        "sub": map[string]string{
            "tenant_id": p.TenantID, "user_id": p.UserID,
            "session_id": p.SessionID, "agent_id": p.AgentID,
        },
        "request_id": p.RequestID,
    }
    raw, err := json.Marshal(claims) // Go 的 map 序列化 key 已排序
    if err != nil {
        return "", err
    }
    body := base64.RawURLEncoding.EncodeToString(raw)
    mac := hmac.New(sha256.New, []byte(secret))
    mac.Write([]byte(body)) // HMAC 输入是 base64url 后的 ASCII 串
    return body + "." + base64.RawURLEncoding.EncodeToString(mac.Sum(nil)), nil
}
```

签名/验签**只覆盖编码后的 body**，因此换序列化库不会破坏兼容；`tenant_id`/`user_id`/`session_id` 任一为空时 dsdf 返回 `CONTEXT_INVALID`（`agent_id` 可空）。

### 10.4 HITL：`mcp_tool_approvals`

`request_scope_ticket` 会放宽范围，必须逐次人工审批（不允许会话级预授权）。表结构（WeKnora PG）：

```sql
-- service_id 用 dsdf 的 mcp_services.id；新工具默认不拦，必须显式插入
INSERT INTO mcp_tool_approvals (service_id, tool_name, require_approval)
VALUES ('<dsdf mcp_services.id>', 'request_scope_ticket', true)
ON CONFLICT (service_id, tool_name) DO UPDATE SET require_approval = true;

-- 核对：应为 1 行 true
SELECT service_id, tool_name, require_approval
FROM mcp_tool_approvals WHERE tool_name = 'request_scope_ticket';
```

审批界面展示 `policy_id`（建议同时展示 `reason`），审批通过后模型才拿到 `ticket`；ticket 由 dsdf 绑定当前 `tenant/user/session/agent`，其它会话重放一律 `TICKET_*_MISMATCH`。

### 10.5 落地顺序

1. WeKnora 源码应用 12.1–12.3（或基于本机 `wechatopenai/weknora-app` 分支重建镜像）；
2. WeKnora 与 dsdf 配置同一个 `BODHI_CONTEXT_SECRET` / `DSDF_CONTEXT_SECRET`；
3. `mcp_services.headers` 增加 `X-DSDF-API-Key`；
4. 执行 12.4 的审批配置；
5. 重启 WeKnora-app，新会话：申请 → 审批 → 三工具带 ticket → 另一会话失败。

链路验证（补丁落地后）：

```bash
# WeKnora 会话内触发工具后，dsdf 日志应出现 ticket_issued 与 policy_source=ticket
grep -E 'ticket_issued|policy_source' /var/log/dsdf-mcp.log | tail
```

在补丁落地前，dsdf 的 `request_scope_ticket` 没有合法 `X-Bodhi-Context` 时 fail closed；固定策略调用仍按 Phase I 工作。

## 11. 实现说明与本机验收（2026-11-29）

### 11.1 代码落点

| 模块 | 关键 API | 说明 |
|---|---|---|
| `tools/dsdf-mcp/context.py` | `ContextSubject` / `ContextError` / `sign()` / `verify()` / `ContextVerifier` | token = `base64url(payload).base64url(HMAC-SHA256(secret, base64url(payload)))`；校验签名、`v`、`aud`、`nbf`/`exp`（默认 skew 30s）、`sub` 的 tenant/user/session 非空 |
| `tools/dsdf-mcp/ticket.py` | `TicketSubject` / `TicketClaims` / `TicketError` / `issue()` / `verify()` / `TicketSigner` | payload 只带 `policy{id,version,scope_hash}`；校验签名、`iss`/`aud`、时效、subject 四字段逐一比对（对应 `TICKET_*_MISMATCH`） |
| `tools/dsdf-mcp/dynamic_policy.py` | `DynamicPolicy` / `DynamicSubjects` / `DynamicPolicyRegistry` / `scope_hash()` | 复用 `Policy.from_mapping`；`scope_hash = sha256(canonical_json(raw policy))`；`get()` 校验 id/version/hash/enabled |
| `tools/dsdf-mcp/policy.py` | `canonical_json()` | 只新增稳定序列化，Phase I 判定逻辑未改 |
| `tools/dsdf-mcp/server.py` | `configure_security()` / `configure_dynamic_policies()` / `_resolve_policy()` / `EffectivePolicy` / `request_scope_ticket()` / `api_key_ok()` / `context_from_headers()` | 4 个工具；`call_tool(..., context)`；HTTP 层校验 API key 与上下文；`policy_decision` 增加 `policy_source`/`ticket_jti`/`policy_id` |

实现约定：

- API key 是**传输层**凭证：`do_POST` 先读 body，再验 `X-DSDF-API-Key`（`hmac.compare_digest`，未配置则跳过），失败返回 `401 {"error":"API_KEY_INVALID"}`；
- `X-Bodhi-Context` 可选；存在则必须验签成功，否则整请求 `401 {"error":"CONTEXT_INVALID"|"CONTEXT_EXPIRED"|"CONTEXT_AUDIENCE_MISMATCH"}`；未配置 `DSDF_CONTEXT_SECRET` 时带 header 也 fail closed；
- `ticket` 无效/绑定不符/策略变更一律抛错，**不回退**固定策略；只有完全不带 `ticket` 才走固定策略（`policy_source="fixed"`）；
- 硬规则在代码层：`HARD_DENY_FUNCTIONS = policy.DEFAULT_DENY_FUNCTIONS` 始终与策略 `deny_functions` 取并集；系统 schema 由 `Policy.is_denied_schema` 固定拒绝；行数上限 `min(policy.max_rows_hard, HARD_MAX_ROWS=1000)`；只读/单语句/长度检查不变；
- `request_scope_ticket` 只接受 `policy_id` + `reason`；TTL = `min(policy.ttl_seconds, DSDF_TICKET_MAX_TTL)`；`scope_summary` 只含 description/allow/deny/row_filter_count/limits；
- 动态策略文件只在启动时加载（改文件需重启）；错误只影响 ticket 能力（`dynamic_policies_unavailable`），固定策略继续服务；
- 日志新增 `security_configured` / `dynamic_policies_loaded|unavailable` / `ticket_issued`；不记录 ticket/context/API key 原文、`where`、SQL。

### 11.2 单测

```bash
python3 -m pytest tests/services/dsdf_mcp tests/delivery/dsdf
# 166 passed in 102s
```

覆盖：context 签名/篡改/过期/aud/sub；ticket 签发/验签/过期/四字段 mismatch/策略版本与 hash；动态策略解析/缺失/非法/disabled/subjects/scope_hash；`request_scope_ticket` 无 context/无 key/策略不存在/主体不允许/成功；三工具无票固定、有票动态、错票拒绝、无票不回退；硬规则不可覆盖；HTTP 头（API key/context）；selfcheck 与打包。

### 11.3 真实 MCP API（临时实例 8773）

环境：`/etc/dsdf-mcp.env`（`tr -d '\r'`）+ `JAVA_HOME=/opt/temurin-21-jre` + `/opt/bodhi-venv/bin/python3`；固定策略用仓库模板 `deploy/services/dsdf-mcp/policy.example.json`（`diag.*`），动态策略用 `tests/deploy/dsdf-dynamic-policies.phase2.json`；`/etc/dsdf-mcp-policy.json` 与 8771/8772 未改动。脚本：`tests/deploy/dsdf_phase2_8773.sh`（签名上下文用 `tests/deploy/dsdf_phase2_context.py`，MCP 客户端 `tests/deploy/dsdf_phase2_smoke.py`）。

| 场景 | 结果 |
|---|---|
| `/health` | `tools=4`、`api_key_required=true`、`dynamic_policy_count=1`、`ticket_enabled=true`，无密钥 |
| 无/错 API key | HTTP 401 `API_KEY_INVALID` |
| `tools/list` | `list_tables,describe_table,run_select,request_scope_ticket` |
| 无票 `list_tables` | 6 张 `diag` 表（固定策略），不含 `public.custom_agents` |
| 无 context 申请 ticket | `TICKET_CONTEXT_REQUIRED` |
| 申请 ticket | `policy=dyn_public_agents_readonly`、`version=1`、`expires_at` 有值；`scope_summary.allow=["public.custom_agents"]`、`limits={max_rows:50,max_rows_hard:200,...}`、无 `where` |
| 带票 `list_tables` | 只有 `public.custom_agents` |
| 带票 `describe_table(public.custom_agents)` | 12 列，`default_schema=public`；返回每列 `comment` 与顶层 `table_comment`，schema/table 按小写归一化 |
| 带票 `run_select SELECT count(*) ...` | `row_count=1`、`n=28`、`max_rows=50` |
| 无票 `run_select` 同一 SQL | `TABLE_OUT_OF_SCOPE: public.custom_agents` |
| 换 session 使用同一 ticket | `TICKET_SESSION_MISMATCH` |
| 无 context 使用 ticket | `TICKET_CONTEXT_REQUIRED` |
| 篡改 ticket / 过期 ticket | `TICKET_INVALID: signature mismatch` / `TICKET_EXPIRED` |
| 非法 `X-Bodhi-Context` | HTTP 401 `CONTEXT_INVALID` |
| 日志 | `ticket_issued` 1 条、`policy_source="ticket"` + `ticket_jti`、`tool_call` 11 条；密钥/ticket/context 原文与 `SELECT count` 命中 0 |

收尾：临时进程已 kill、`/tmp/dsdf-phase2` 已清理、8773 无监听；8770/8771/8772 仍在运行且 8772 仍是旧进程（`tools=3`，未重启）。

### 11.4 未覆盖

- WeKnora E2E（`mcp_tool.go`/`client.go` 注入、`BODHI_CONTEXT_SECRET`、HITL 审批、新会话链路）需源码/镜像构建侧配合，本机无源码，未验证；
- 动态策略热加载（当前需重启）、多副本 ticket 吊销、DB 级 RLS 不在本轮范围。

## 12. 约束

- 不修改 8771 agent_diag；
- 不新增第三方依赖（HMAC/base64/json 均为标准库）；
- 不记录 ticket/context/API key 原文；
- 不 commit/push，验收后由主智能体提交；
- 不改 `.clinerules/**`；
- 动态策略只允许预定义；agent 不能自定义范围。

## 12. 2026-11-29 验收口径调整（优先于前文冲突）

用户确认：**暂不做 WeKnora 的身份注入补丁**，先由智能体平台把授权上下文作为**工具调用参数**传入，验证功能可行性；平台伪造/挪用风险由后续平台侧解决。因此 Phase II 本轮验收按以下口径：

### 12.1 调用参数（优先）

四个工具（三个查询工具 + `request_scope_ticket`）增加参数：

```text
api_key, tenant_id, user_id, session_id, agent_id(可选), ticket(仅三工具)
```

- `request_scope_ticket` 用这些参数签发 ticket，ticket subject 绑定 tenant/user/session（agent 可选）；
- 三个工具带 ticket 时用同一组参数校验绑定；不匹配 → `TICKET_*_MISMATCH`；
- `api_key` 参数与 `X-DSDF-API-Key` header 二选一（header 保留兼容）；`DSDF_API_KEY` 为空时不校验；
- `X-Bodhi-Context` header 仍保留为未来 WeKnora 补丁路径，但**不是本轮验收前置**；
- `DSDF_CONTEXT_SECRET` 不再作为 `request_scope_ticket` 的必需项；ticket 只需 `DSDF_TICKET_SECRET`；
- 智能体平台接入时自行注入这些参数；WeKnora 本轮不要求源码/镜像改造。

### 12.2 WHERE 条件控制（run_select）

策略 `row_filters` 语义从“结果级外层 WHERE”升级为**必需谓词校验**：

- 策略示例：`{"table": "public.custom_agents", "where": "tenant_id = 10000"}`；
- 用户 SQL 中，**每一个匹配该策略表的基表/别名**都必须在其 WHERE 或 JOIN ON 中满足该谓词；
- 覆盖范围：
  - 多表 JOIN：每个别名都要满足；
  - 子查询：子查询内每个表都要满足；
  - CTE：CTE 内每个表都要满足；
  - 自连接/重复表：每个别名分别校验；
  - JOIN ON 中通过 `a.tenant_id = b.tenant_id` 关联到已过滤别名，可视为 b 满足（等值传播）；
  - 未筛选 → `ROW_FILTER_NOT_SATISFIED: <schema.table> [alias] requires <where>`；
- `list_tables` / `describe_table` 不做行过滤校验；
- 有 row_filter 时，聚合/GROUP BY/DISTINCT/LIMIT **不再一律拒绝**；只要每个匹配表在自身作用域内满足谓词，允许执行；
- 需要 SQL 作用域分析：引入 `sqlglot==30.35.0`（纯 Python，wheel 随 dsdf 包交付）；
- 无法解析/不支持的谓词 → fail closed，返回明确 `ROW_FILTER_INVALID` / `ROW_FILTER_NOT_SATISFIED`。

### 12.3 本轮功能验收（至少 2 项）

1. **allow/deny schemas**：策略允许 `diag.*`，拒绝 `public.*` 或指定表；`list_tables`/`describe_table`/`run_select` 同步生效；
2. **WHERE 控制**：
   - 无 WHERE → `ROW_FILTER_NOT_SATISFIED`，提示哪个表/别名缺少哪个 where；
   - 有 WHERE → 正常执行；
   - 多表 JOIN、子查询、CTE 中任一相关表未筛选 → 拒绝；
   - 所有相关表（或 JOIN tenant_id 等值传播）满足 → 允许；
   - `list_tables`/`describe_table` 不受 row filter 影响。

验收用真实 8773 + 真实 DWS；调用参数直接传 `api_key/tenant_id/user_id/session_id/agent_id` 与 ticket，不依赖 WeKnora 补丁。

## 13. Phase II-A 实现与验收（2026-11-30）

按 §12.1 口径落地：授权上下文与 API Key 改为**工具参数**，不再要求 WeKnora 注入 `X-Bodhi-Context`；§12.2 的 WHERE 语义升级（sqlglot）留给 Phase II-B，本轮 row filter 行为未改。

### 13.1 变更点

| 位置 | 变更 |
|---|---|
| `tools/dsdf-mcp/server.py` | 四个工具新增 `api_key` / `tenant_id` / `user_id` / `session_id` / `agent_id`（三个查询工具另有 `ticket`）；`call_tool(name, args, context=None, api_key="")` 从参数构造 `ContextSubject` 并分发；`handle_rpc(req, context=None, api_key="")`；`do_POST` 先解析 body 再从 `api_key` 参数或 `X-DSDF-API-Key` header 取凭证 |
| 新增 helper | `context_from_arguments()`（无字段→`None`，部分字段→`CONTEXT_INVALID`）、`combine_context()`（header 优先、参数补空、冲突 fail closed）、`require_api_key()`、`api_key_ok(headers, api_key)` |
| `request_scope_ticket` | 只要求 `DSDF_TICKET_SECRET`（不再要求 `DSDF_CONTEXT_SECRET`）；context 缺省 → `TICKET_CONTEXT_REQUIRED`；ticket subject 绑定 tenant/user/session（agent 可空） |
| `security_status()` / `/health` | `ticket_enabled = bool(DSDF_TICKET_SECRET)`；保留 `api_key_required`；新增布尔 `context_header_enabled`（不泄露密钥） |
| `deploy/services/dsdf-mcp/selfcheck.py` | ticket 只配 `DSDF_TICKET_SECRET` 也算启用；缺 context 密钥只提示 header 验签未配置，不再判失败 |
| `deploy/services/dsdf-mcp/dynamic-policies.example.json` | 模板 subjects 以 `tenant_ids` 为准（Phase II-A 身份来自参数）；`agent_ids` 留空 |
| `tests/deploy/dsdf_phase2_smoke.py` | 真实验收改走工具参数；header 路径只保留兼容检查（可用 `--context-secret` 关闭） |

工具参数契约：

```text
list_tables(service_id?, keyword?, limit?, offset?, ticket?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
describe_table(table, schema?, service_id?, ticket?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
run_select(sql, max_rows?, service_id?, ticket?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
request_scope_ticket(policy_id, reason?, api_key?, tenant_id?, user_id?, session_id?, agent_id?)
```

行为矩阵：

| 场景 | 结果 |
|---|---|
| `DSDF_API_KEY` 非空，header 与 `api_key` 参数都没有 / 都错 | HTTP `401 API_KEY_INVALID`（直接调工具为同名错误） |
| `DSDF_API_KEY` 非空，二者之一正确 | 放行（常量时间比较） |
| `DSDF_API_KEY` 为空 | 不校验（Phase I 兼容） |
| 不带 ticket、不带上下文参数 | 固定策略（Phase I 兼容） |
| 带 ticket、无上下文 | `TICKET_CONTEXT_REQUIRED`，不回退固定策略 |
| 带 ticket、上下文参数不全（如只有 tenant） | `CONTEXT_INVALID`（fail closed） |
| 带 ticket、上下文完整但与 ticket 不符 | `TICKET_TENANT_MISMATCH` / `TICKET_USER_MISMATCH` / `TICKET_SESSION_MISMATCH` / `TICKET_AGENT_MISMATCH` |
| 同时带 header 与参数上下文且不一致 | `CONTEXT_INVALID`（header 优先，参数只补空） |
| 只有 header、无参数上下文 | 与 Phase II 原实现一致（验签后使用） |
| ticket 篡改 / 过期 / 策略版本或内容变化 / `enabled=false` | `TICKET_INVALID` / `TICKET_EXPIRED` / `TICKET_POLICY_VERSION_CHANGED` / `TICKET_POLICY_DISABLED` |

### 13.2 安全边界（本轮已接受的取舍）

- 参数上下文**没有签名**：能构造工具调用的调用方就能声明任意 `tenant_id` / `user_id` / `session_id`。本轮以“验证功能可行性”为目标，平台侧必须负责注入并禁止模型/用户改写；平台伪造/挪用风险由后续平台侧方案解决；
- ticket 仍是服务端 HMAC 签名并有 TTL，只能防重放、跨会话使用与过期使用，**不能**防“平台内伪造身份”；
- API Key 只证明调用方是受信服务，不证明用户；
- `X-Bodhi-Context` 路径保留：不为本轮前置，但 header 存在时仍严格验签，且与参数冲突时 fail closed。

### 13.3 单测

本轮按文件/关键字分组执行（`test_server.py` 单文件约 36s，超过单命令 30s 限制）：

| 分组 | 结果 |
|---|---|
| `test_context.py` | 10 passed |
| `test_ticket.py` | 14 passed |
| `test_dynamic_policy.py` + `test_policy.py` | 45 passed |
| `test_sql_scope.py` + `test_selfcheck.py` | 38 passed |
| `test_server.py`（1–30 / 31–61 两段 node id） | 30 + 31 passed |
| `tests/delivery/dsdf` | 4 passed |

新增覆盖：`context_from_arguments` / `combine_context` 的严格性；仅 `DSDF_TICKET_SECRET` 时 `/health` 与签发可用；参数路径申请 ticket + 用票（`list_tables`）；跨 tenant/user/session/agent 参数 mismatch；无上下文/部分上下文的 fail closed；固定策略只需 `api_key` 参数；HTTP 层 `api_key` 参数路径 + 错误 401；header 与参数冲突。另修正 `test_dynamic_policy.py` 对模板 subjects 的断言（模板按 §12.1 使用 `tenant_ids`）。

### 13.4 真实 MCP API（临时实例 8773，真实 DWS）

环境与上一轮相同（`/etc/dsdf-mcp.env` + `/opt/bodhi-venv/bin/python3` + `JAVA_HOME=/opt/temurin-21-jre`），固定策略用仓库模板（`diag.*`），动态策略用 `tests/deploy/dsdf-dynamic-policies.phase2.json`（`subjects.tenant_ids=["10000"]`）。脚本：`tests/deploy/dsdf_phase2_8773.sh`，MCP 客户端 `tests/deploy/dsdf_phase2_smoke.py`，**业务调用全部走工具参数**（无 `X-Bodhi-Context`）。

| 场景 | 结果 |
|---|---|
| `/health` | `tools=4`、`api_key_required=true`、`dynamic_policy_count=1`、`ticket_enabled=true`、`context_header_enabled=true`，无密钥 |
| 无/错 API key（header） | HTTP 401 `API_KEY_INVALID` |
| `tools/list` | 4 个工具 |
| `api_key` 参数（无 header、无上下文） | 固定策略 6 张 `diag` 表；不含 `public.custom_agents` |
| `api_key` 参数错误（无 header） | HTTP 401 `API_KEY_INVALID` |
| 只有 `api_key` 申请 ticket | `TICKET_CONTEXT_REQUIRED` |
| `api_key` + 只有 `tenant_id` 申请 ticket | `CONTEXT_INVALID: sub is missing user_id, session_id` |
| 参数申请 ticket | `policy=dyn_public_agents_readonly`、`version=1`、`expires_at` 有值；`scope_summary.allow=["public.custom_agents"]`、`limits={max_rows:50,max_rows_hard:200,...}`、无 `where` |
| ticket + 同参数 `list_tables` | 只有 `public.custom_agents` |
| ticket + 同参数 `describe_table(public.custom_agents)` | 12 列，`schema=public` |
| ticket + 同参数 `run_select SELECT count(*) ...` | `row_count=1`、`n=28`、`max_rows=50` |
| 同参数无 ticket 的同一 SQL | `TABLE_OUT_OF_SCOPE: public.custom_agents` |
| 换 session / user / tenant / agent 参数 | `TICKET_SESSION_MISMATCH` / `TICKET_USER_MISMATCH` / `TICKET_TENANT_MISMATCH` / `TICKET_AGENT_MISMATCH` |
| 省略 `agent_id`（ticket 已绑定 agent） | `TICKET_AGENT_MISMATCH` |
| 篡改 / 过期 ticket | `TICKET_INVALID: signature mismatch` / `TICKET_EXPIRED` |
| header 兼容：仅 header 申请并使用 ticket | 均成功 |
| 非法 `X-Bodhi-Context` | HTTP 401 `CONTEXT_INVALID` |
| header 与参数身份不一致 | `CONTEXT_INVALID: header and argument context disagree` |
| 日志 | `ticket_issued` 2 条、`tool_call` 18 条、`policy_decision` 6 条（含 `policy_source="ticket"` + `ticket_jti`）；密钥/ticket/context 原文与 `SELECT count` 命中 0 |

冒烟结果：**32 项全绿（失败 0）**；脚本退出后临时进程已 kill、`/tmp/dsdf-phase2` 已清理、8773 无监听，8770/8771/8772 未改动。

### 13.5 未覆盖

- WeKnora E2E（平台注入参数、HITL 审批、新会话链路）：本轮不要求 WeKnora 改造，需平台侧落地；
- 参数上下文的防篡改/签名（需平台侧方案，例如会话级签名或网关注入）；
- Phase II-B 的必需谓词校验（`ROW_FILTER_NOT_SATISFIED`、sqlglot 作用域分析）在本轮验收后已由 §14 落地；§13 的 row filter 行为描述（结果级外层 `WHERE`）自 Phase II-B 起不再适用；
- 动态策略热加载、多副本 ticket 吊销、DB 级 RLS 不在本轮范围。

## 14. Phase II-B 实现与验收（2026-11-30）

按 §12.2 落地：`row_filters` 从“结果级外层 `WHERE`”改为**必需谓词校验**（sqlglot 作用域分析），不再改写用户结果集。

### 14.1 变更点

| 位置 | 变更 |
|---|---|
| `tools/dsdf-mcp/sql_filter.py`（新增） | `compile_where()` 解析策略谓词（`col = literal` / `col IN (...)` / `col IS NULL`，`AND` 组合；`:tenant_id` / `$tenant_id` 占位符从调用参数取值）；`check()` 用 `sqlglot.optimizer.scope.traverse_scope` 遍历每个作用域的基表/别名，校验 `WHERE` 与 `JOIN ... ON` 中的等值条件，并用同列等值边做传播 |
| `tools/dsdf-mcp/server.py` | `run_select` 命中 row filter 时改为 `sql_filter.check(body, filters, relations, tenant_id=上下文 tenant_id)`；删除结果级外层 `WHERE` 包装、`ROW_FILTER_UNSUPPORTED_PLAN` 计划拦截与 `ROW_FILTER_NOT_APPLICABLE` 的数据库错误改写；查询统一按 `SELECT * FROM (<用户 SQL>) AS _analytics_q LIMIT max_rows+1` 执行 |
| `tools/dsdf-mcp/sql_scope.py` | 删除结果级行过滤专用的 `ROW_FILTER_UNSUPPORTED_NODES` / `node_types_from_plan()` / `unsupported_plan_nodes()`（旧语义遗留）；`relations_from_plan()` 不变 |
| `tools/dsdf-mcp/requirements.txt`、`deploy/services/dsdf-mcp/requirements.txt` | 增加 `sqlglot==30.35.0`（唯一新增第三方依赖，纯 Python） |
| `deploy/services/dsdf-mcp/wheelhouse/` | 加入 `sqlglot-30.35.0-py3-none-any.whl`（离线安装，`install.sh` 的 `--no-index --find-links` 路径） |
| `tools/delivery/pack_dsdf.py` | 打包列表加入 `tools/dsdf-mcp/sql_filter.py`（wheelhouse 仍自动收集） |
| `deploy/services/dsdf-mcp/selfcheck.py` | 新增 `sqlglot` 可用性检查；对固定策略与**每条动态策略**的 row filter 逐条校验谓词形状（只打印 pattern 与条件个数，不打印 `where`；失败只给静态原因） |
| `tests/services/dsdf_mcp/test_sql_filter.py`（新增） | 15 条作用域/传播/fail-closed 单测 |
| `tests/deploy/dsdf-policy.phase2b.json`、`dsdf-dynamic-policies.phase2b.json`、`dsdf_phase2b_8773.sh`、`dsdf_phase2b_smoke.py`（新增） | 本轮真实 8773 验收（allow/deny schemas + WHERE 控制 + 占位符） |

谓词语义（`run_select`）：

| 场景 | 结果 |
|---|---|
| 单表无 `WHERE` / 值不匹配 / 值集合更宽（`IN (10000,20000)`）/ `OR` | `ROW_FILTER_NOT_SATISFIED: <schema.table> [alias] requires <where>` |
| 单表在 `WHERE` 或 `JOIN ... ON` 中带等值条件 | 执行 |
| 多表 JOIN / 自连接：每个别名分别满足；`ON a.tenant_id = b.tenant_id` 且 `a` 已满足 | 执行（等值传播） |
| 子查询 / CTE / `UNION` 各分支：内部作用域逐个校验 | 缺一处即拒绝 |
| 聚合 / `GROUP BY` / `DISTINCT` / `LIMIT` | 谓词满足即执行（不再因计划形状拒绝） |
| 谓词形状不支持（`>`、`OR`、函数）、SQL 无法解析、多表作用域里列未加别名 | `ROW_FILTER_INVALID` / `ROW_FILTER_NOT_SATISFIED`（fail closed） |
| 策略表只经视图/计划展开到达（SQL 里无对应基表） | 拒绝：无法校验 |
| `list_tables` / `describe_table` | 不校验 row filter |
| 日志 | 只记录 `row_filter_count` 与命中表；谓词文本只出现在给调用方的错误消息里（按 §12.2 要求） |



### 14.2 单测

按文件/分组执行（`test_server.py` 单文件约 36s，超单命令 30s 限制）：

| 分组 | 结果 |
|---|---|
| `test_sql_filter.py` | 15 passed |
| `test_sql_scope.py` + `test_context.py` + `test_ticket.py` | 37 passed |
| `test_policy.py` + `test_dynamic_policy.py` | 45 passed |
| `test_selfcheck.py` | 16 passed |
| `test_server.py`（1–29 / 30–58 两段 node id） | 29 + 29 passed |
| `tests/delivery/dsdf` | 4 passed |

新增覆盖：单表缺谓词 / 值不匹配 / 更宽集合 / `OR` 拒绝；别名分别校验与 `ON` 内谓词；`tenant_id` 等值传播（异列不传播）；多表作用域未加别名的提示；子查询 / CTE / `UNION` 分支；聚合、`GROUP BY`、`DISTINCT`、`LIMIT` 放行；`schema.*` 谓词；`:tenant_id` / `$tenant_id` 占位符（含缺失参数与引号转义）；不支持谓词与无法解析 SQL 的 fail closed；视图展开无法校验时拒绝；`run_select` 不再包外层 `WHERE`；日志含 `row_filter_not_satisfied` 且不含谓词文本；selfcheck 对固定/动态策略谓词的检查；打包含 `sql_filter.py`、`sqlglot` wheel 与 requirements 条目。

### 14.3 真实 MCP API（临时实例 8773，真实 DWS）

环境：`/etc/dsdf-mcp.env` + `/opt/bodhi-venv/bin/python3`（已从 wheelhouse 离线安装 `sqlglot==30.35.0`）+ `JAVA_HOME=/opt/temurin-21-jre`；临时实例固定策略 `tests/deploy/dsdf-policy.phase2b.json`（`allow=["diag.*","public.custom_agents"]`、`deny=["public.custom_agents"]`），动态策略 `tests/deploy/dsdf-dynamic-policies.phase2b.json`（`dyn_public_agents_tenant` 固定 `tenant_id = 10000`；`dyn_public_agents_subject_tenant` 使用 `:tenant_id` 占位符）。业务调用全部走工具参数（`api_key` / `tenant_id` / `user_id` / `session_id` / `agent_id` / `ticket`）。

| 场景 | 结果 |
|---|---|
| `/health` | `tools=4`、`api_key_required=true`、`dynamic_policy_count=2`、`ticket_enabled=true`，无密钥 |
| selfcheck（`--env-file`，固定策略 + 2 条动态策略） | 全绿：含 `sqlglot available — 30.35.0`、两条 `row filter ... predicate` 检查、`independent DWS/JDBC configuration — 172.18.0.7:5432/WeKnora` |
| A 固定策略 `list_tables` | 6 张 `diag` 表；`public` 列表为 `[]`（`allow` 含 `public.custom_agents`，被 `deny` 覆盖） |
| A `describe_table(public.custom_agents)` | `TABLE_OUT_OF_SCOPE` |
| A `run_select SELECT * FROM public.custom_agents` | `TABLE_OUT_OF_SCOPE: public.custom_agents` |
| A `run_select` 允许的 `diag` 表 | 通过：`diag.agent_tool_call_fact` / `diag.agent_turn_fact` 因视图展开到 `public` 被拒，`diag.tool_dimension` 通过 |
| B 申请 `dyn_public_agents_tenant` | `version=1`、`scope_summary.row_filter_count=1`、`allow=["public.custom_agents"]`，无 `where` / `row_filters` 字段 |
| B `list_tables` / `describe_table`（带 ticket） | 只有 `public.custom_agents`；12 列（不受 row filter 影响） |
| B 无 `WHERE` | `ROW_FILTER_NOT_SATISFIED: public.custom_agents requires tenant_id = 10000` |
| B `WHERE tenant_id = 10001` | 同上（值不匹配） |
| B `WHERE tenant_id = 10000` | 成功，`row_count=28`，返回行 `tenant_id` 全为 `10000` |
| B `count(*)` / `GROUP BY tenant_id ... LIMIT 5` | 成功（聚合/分组/`LIMIT` 不再被拒） |
| B 自连接 `a, b` 只过滤 `a` | `ROW_FILTER_NOT_SATISFIED: public.custom_agents [b] requires tenant_id = 10000` |
| B 自连接两个别名都过滤 / `ON a.tenant_id = b.tenant_id` + 只过滤 `a` | 均成功（等值传播） |
| B 子查询 / CTE 内缺谓词 | 拒绝；内部带谓词 → 成功 |
| B 不带 ticket | `TABLE_OUT_OF_SCOPE: public.custom_agents` |
| B `:tenant_id` 占位符策略 `WHERE tenant_id = 10000` | 成功（`count(*)=1` 行结果） |
| B `:tenant_id` 占位符策略无谓词 / `= 10001` | `ROW_FILTER_NOT_SATISFIED: public.custom_agents requires tenant_id = :tenant_id` |
| 日志 | `policy_decision` 24 条（含 `reason="row_filter_not_satisfied"` 且 `row_filter_count=1`）、`ticket_issued` 2 条、`tool_call` 26 条；API key / ticket / 谓词文本 / SQL 明文命中 0 |

Phase II-A 回归脚本（`tests/deploy/dsdf_phase2_8773.sh`，原策略与脚本未改）同批运行：**32/32 全绿**，参数授权 / ticket / API Key / 动态策略行为未回退。

冒烟结果：Phase II-B **31/31 全绿（失败 0）**，Phase II-A 回归 **32/32 全绿**；脚本退出后临时进程已 kill、`/tmp/dsdf-phase2b` 与 `/tmp/dsdf-phase2` 已清理、8773 无监听；8770/8771/8772 进程 PID 未变（未被触碰）。

### 14.4 未覆盖与取舍

- 视图展开：策略表若只经视图/计划展开到达，SQL 文本里没有对应基表，本轮**拒绝**（无法校验），不降级放行；同一 relation 同时被直接引用与经视图引用时，`relations_from_plan()` 的集合去重使“经视图的那一份”无法区分，属已知残留（与 Phase I 同源，需 DB RLS）；
- 仅支持 `=` / `IN` / `IS NULL` 与 `AND`；`>`、`BETWEEN`、函数、`OR` 一律 fail closed（需要时再扩展，不放松默认）；
- 多表作用域里未加别名的列不视为满足（`a JOIN b` 里的裸 `tenant_id = 10000` 被拒，并提示加别名）；
- `LEFT/RIGHT/FULL JOIN` 的等值传播按“匹配行的值相等”口径处理（null 扩展行不携带被传播表的数据），未做更细的语义区分；
- 占位符只支持 `:tenant_id` / `$tenant_id`，其值仍来自未签名的参数上下文，风险同 §13.2；
- 谓词文本按 §12.2 要求出现在 `ROW_FILTER_*` 错误消息中（不进日志 / `/health` / selfcheck），因此调用方与模型可见管理员定义的常量；
- WeKnora E2E、DB 级 RLS 仍不在本轮范围。

