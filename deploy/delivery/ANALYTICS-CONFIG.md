# analytics 配置手册（02 包 · diag / analytics / 语义层）

> 适用：02 包已解到 `/opt/bodhi2`；**不需要 03 包的 seed**。
> 三个常驻服务 + 一个初始化组件：
> `bodhi-mcp` 8765 · `agent_diag` 8771 · `analytics-admin` 8781 · `diag-init`（一次性脚本）。
> `dsdf-mcp` 是独立 JDBC 服务（8772）；it_platform 是外部服务（8770，04 包）。

## 1. 配置

| 文件 | 用途 |
|---|---|
| `config/common.env` | 数据库连接（三服务 + init 共用） |
| `config/mcp.env` | 本体库/概念库/Neo4j/写入开关 |
| `config/agent-diag.env` | agent_diag 端口 8771 |
| `config/analytics-admin.env` | 管理台 0.0.0.0:8781 |
| `config/diag-init.env` | 可选：单独 DDL 账号覆盖 |

首次执行 `install.sh` 会生成 `config/*.env` 并退出；改完 `config/common.env` 的 `BODHI_DB_*` 后重跑。

## 2. 初始化 diag + analytics

```bash
cd /opt/bodhi2
./init-db.sh all          # 先 diag，再 analytics
# 或分开：
./init-db.sh diag
./init-db.sh analytics
```

`init-db.sh` 使用 `psql`，不依赖 Python/`ke_db`。顺序固定：

```text
sql/diag/001_schema.sql
sql/diag/002_tool_dimension_seed.sql
sql/analytics/001_schema.sql
sql/analytics/017_scenario_sql_semantics.sql
sql/analytics/002_seed.sql
sql/analytics/005_scenario_diag_seed.sql
sql/analytics/006_diag_fact_mapping.sql
sql/analytics/007_diag_metric_seed.sql
sql/analytics/008_semantic_refactor.sql
sql/analytics/009_semantic_views.sql
sql/analytics/010_scenario_fact.sql
sql/analytics/011_mapping_interface.sql
sql/analytics/012_fact_table_join.sql
sql/analytics/013_dimension_table.sql
sql/analytics/014_semantic_test_scenarios.sql
sql/analytics/015_golden_semantic_definitions.sql
sql/analytics/016_analytics_v15.sql
sql/analytics/018_metric_semantics.sql
sql/analytics/019_attribution.sql
sql/analytics/020_drop_legacy_answers.sql
```

**012/013/016/018 不要漏**：`fact_table` 和 `dimension_table` 是语义层扫描场景 SQL 的物理依据；
`016` 是幂等 v1.5 迁移（`fact_table.role`、`mcp_service.service_name` 唯一、死字段清理），
`018` 是幂等 v1.6 指标/字段语义迁移（`measure_expression`、`semantic_role` 等），
必须在新代码启动前执行。
**已有库升级**：先单独 `psql -f sql/analytics/016_analytics_v15.sql`，再执行
`sql/analytics/017_scenario_sql_semantics.sql`（`scenario.semantic_json` → `sql_semantics`，幂等），
重放 `002..013` 后执行 `018_metric_semantics.sql`（`016` 会重建旧版指标目录，`018` 必须在其后），
再执行 `020_drop_legacy_answers.sql` 清理旧场景 `sql_semantics.answers`；
否则在未迁移的旧库上，新版 `002` seed 会先于 `016` 引用不存在的 `role` 列而失败，
`015` 也会先于 `017` 引用不存在的 `sql_semantics` 列。
初始化后应有：22 张配置表 + 10 个视图；`dimension_table` 至少 4 行（两个工具分类维度 × 2 个来源表）；`kb_projection` 记录 fact/dimension ↔ KB 的多对多关系。

## 3. 服务启动

```bash
systemctl start bodhi2-mcp        # 8765
systemctl start bodhi2-agent-diag # 8771
systemctl start bodhi2-analytics-admin # 8781
```

三个服务由包根 `bodhi2-*.service` 启动（`bodhi2-mcp` / `bodhi2-agent-diag` / `bodhi2-analytics-admin`），日志在 `/opt/bodhi2/logs/`。
管理台固定在 **0.0.0.0:8781**，当前不启用 token；必须用 nginx/VPN/ACL 限制来源。

## 4. 语义层 / mapping

- 事实/维度/指标准则仍以 `analytics` 配置表为真源；
- 业务对象映射与枚举在 `analytics-admin`（8781）维护；
- `bodhi-mcp`（8765）的 `scenario_semantic_validate/plan/apply` 负责从标准取数场景提取语义层；
  `validate` 只做静态检查（不执行 SQL），必须再用场景绑定服务的 `run_select` 实际执行；
  `decisions` 只按 blocking question 的 option 选择，`supplements` 只补非决策语义；
  旧场景 `answers` 不再读取；缺中文名/枚举属 suggestions，不阻断；`plan_id` 是有效写计划指纹，
  预览 `dry_run=true` 不需要 confirm，真正写库才要求 `confirm=true,dry_run=false`；
- 管理台“同步 wiki 页面”调用 `ke_analytics.sync_pages`，投影 Fact / Dimension / Scenario / active MCP 服务页；
  场景页用 entity：`analytics:sqlStatement` + `analytics:sqlSemantics` 为数据属性，固定筛选/关联路径进 `skos:note`；
- 管理台同步与语义 apply 都走 `sync_pages_affected` → `ke_pages.write_knowledge_batch`（与 `knowledge_save` 同一写入内核）；
- `v_mapping_interface` 是只读校验视图，不是第二套映射真源。

## 5. 本体 / 知识库

本体和知识库**不通过本包 seed 发布**：
- 交付包 `03-manual/ontology/` 带 `*完整版.ttl`；
- 由用户在目标环境导出/导入知识库，或按 TTL 重新编译/投影；
- 本包不写 `seed/`、不写 ontology 页面。

语义提取任务页 `bpmn/task/从标准取数场景提取语义层` 属于知识库页面，按同一口径由用户导出/导入。

## 6. 验收

```bash
curl -fsS http://127.0.0.1:8765/mcp -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
curl -fsS http://127.0.0.1:8771/
curl -fsS http://127.0.0.1:8781/ | head
psql "$PSQL_URL" -c "SELECT count(*) FROM analytics.dimension_table;"   # >=4
```

WeKnora 侧需要注册两个 MCP 服务：
- `bodhi_ontology` → `http://<宿主机IP>:8765/mcp`
- `agent_diag` → `http://<宿主机IP>:8771/mcp`
