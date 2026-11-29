# tools 目录（服务边界）

服务目录统一为 `tools/<service>/`，目录名即服务 id：

| 目录 | 端口 | 依赖 |
|---|---:|---|
| `bodhi-mcp/` | 8765 | `ke-core`，本体/知识 MCP |
| `agent-diag/` | 8771 | `ke-core`，只读 analytics/diag SQL MCP |
| `analytics-admin/` | 8781 | `ke-core`，语义层管理台 |
| `dsdf-mcp/` | 8772 | **独立**：JayDeBeApi + JDBC，不依赖 ke-core/psql |
| `it-platform/` | 8770 | **独立**：自带 `lib/`，外部 IT 平台 MCP |
| `ke-core/` | — | bodhi/agent-diag/analytics-admin 共享 |
| `ontology-extract/` | — | bodhi-mcp 运行时依赖 |
| `diag/` | — | 运维 CLI |
| `ontology-compiler/` | — | 本体编译工具 |
| `delivery/` | — | 发布打包器与服务清单 |

规则：
- 服务代码只放在对应 `tools/<service>/`；
- `dsdf-mcp` 不得 import `ke_db`/`ke-core`，不得读取 `BODHI_*`；
- `it-platform` 不得依赖 02 包；
- 服务清单真源：`deploy/services/<service>/service.json`。
