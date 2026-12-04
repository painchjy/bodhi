# 空 analytics KB · 独立 E2E runbook（task_0004）

> 目标：在**独立克隆**的 WeKnora 库里，从零跑通
> `scenario_save → scenario_semantic_validate/plan/apply` 的 6 个标准取数场景，
> 再与**修复后 bodhi KB 的只读语义基线**比对，区分 expected / regression。
>
> **never mutate production**：生产库 `WeKnora`、生产 KB `bodhi运行监控分析`、
> 生产 MCP（8765）与生产 analytics-admin（8781）永不写入；本 runbook 的所有写操作
> 只发生在 `WeKnora_e2e` 克隆库和 `analytics-E2E` 空知识库。

当前状态（2026-12-03，task_0007 live 已通过）：在克隆库 `WeKnora_e2e` + 空 `analytics-E2E` KB 上
跑通 **6/6 场景 apply、batch `scenario_ids` plan+apply、后建 2 层维度 re-plan/apply、基线 diff、清理**；
官方命令 `BODHI_RUN_ANALYTICS_E2E=1 pytest -q tests/agent_e2e/test_analytics_empty_kb_e2e.py`
结果 **24 passed / 2 skipped**（skipped 为克隆智能体会话 + 生产基线只读模式），
pytest 退出码 0、systemd `Result=success`。证据见
`analytics-empty-kb-e2e-result-20261203.md`。

第一次 live 曾抓出 2 个代码缺陷（已修复并回归）：

1. `ke_semantic._score_base_metric` 的 0.80 保底分 == `_match_existing` 阈值：
   同聚合、无 filter 的新指标会被静默判为 covered → B2 的
   `工具参数字符数` / `工具返回字节数` 缺失。task_0008 已加来源列/表达式覆盖护栏。
2. `agent-diag.run_select` 按首个 token 判只读，SQL 首行是 `-- grain:` 注释时会拒绝；
   fixture 已把 grain 声明放到 `SELECT` 后的独立行绕过。


---

## 0. 隔离模型（先看懂再动手）

| 对象 | 生产 | E2E | 说明 |
|---|---|---|---|
| Postgres | `WeKnora` | `WeKnora_e2e` | 克隆库；`analytics` schema 清空后重建 |
| 知识库 | `bodhi运行监控分析` | `analytics-E2E` | 空库；只预置任务页 |
| 智能体 | `智能问数（智能体运行状态监控）` | `智能问数-E2E` | 克隆行 + 改 prompt 库范围 |
| bodhi MCP | `:8765` | `:8865` | 独立进程，`BODHI_DB_NAME=WeKnora_e2e` |
| analytics-sql MCP | `:8771`（`agent_diag`） | `:8871` | 独立进程，同一克隆库 |
| analytics-admin | `:8781` | `:8881` | 建维度走它的 `/api/row` |

守卫（代码里已强制）：
`analytics_e2e.require_isolated_db()` 要求 `BODHI_DB_NAME` 命中
`(?i)(e2e|_test|test_|staging)`；`require_e2e_kb()` 要求 KB 名命中 `(?i)e2e`；
MCP/admin URL 必须显式给且不得使用生产端口。

---

## 1. 克隆数据库（一次性）

容器名按部署实际；下面以 `WeKnora-postgres` / 库 `WeKnora` 为例。

```bash
# 1.1 生产库只读 dump（不写生产）
docker exec WeKnora-postgres pg_dump -U postgres -d WeKnora -Fc -f /tmp/weknora.dump
docker cp WeKnora-postgres:/tmp/weknora.dump ./state/weknora.dump

# 1.2 建克隆库并 restore
docker exec WeKnora-postgres createdb -U postgres -T template0 WeKnora_e2e
docker exec -i WeKnora-postgres pg_restore -U postgres -d WeKnora_e2e --no-owner < ./state/weknora.dump

# 1.3 清空 analytics 配置（得到“空 analytics KB”）
docker exec WeKnora-postgres psql -U postgres -d WeKnora_e2e \
  -c 'DROP SCHEMA IF EXISTS analytics CASCADE;'

# 1.4 建 v1.5 schema（001 是新装真源；016/017 幂等迁移）
docker exec -i WeKnora-postgres psql -U postgres -d WeKnora_e2e \
  < sql/analytics/001_schema.sql
docker exec -i WeKnora-postgres psql -U postgres -d WeKnora_e2e \
  < sql/analytics/017_scenario_sql_semantics.sql
docker exec -i WeKnora-postgres psql -U postgres -d WeKnora_e2e \
  < sql/analytics/016_analytics_v15.sql
```

**不要**在克隆库执行 `002_seed.sql`、`007_diag_metric_seed.sql` 等带生产语义的
seed；空库是 E2E 的起点。`sql/diag/001_schema.sql` 已随 dump 带过来，不要重放
（会重建视图，但不影响数据；如确需重放，只动克隆库）。

---

## 2. 克隆库内的最小登记

### 2.1 analytics 服务登记（空库唯一允许的行）

```bash
curl -sS -X POST http://127.0.0.1:8881/api/row \
  -H 'Content-Type: application/json' \
  -d '{"table":"mcp_service","values":{"service_id":"svc_postgresql","service_name":"agent_diag","database_type":"postgresql","scope":"E2E clone","capabilities":"list_tables,describe_table,run_select","description":"E2E analytics service","status":"active"}}'
```

### 2.2 平台 MCP 服务指向 E2E 进程（只改克隆库）

```sql
UPDATE mcp_services SET url='http://host.docker.internal:8865/mcp'
 WHERE name='bodhi_ontology' AND deleted_at IS NULL;
UPDATE mcp_services SET url='http://host.docker.internal:8871/mcp'
 WHERE name='agent_diag' AND deleted_at IS NULL;
```

### 2.3 空知识库 + 只预置任务页

```sql
-- 空库：复制生产 KB 的配置行，但 pages 不会跟着复制（page 按 kb_id 隔离）
INSERT INTO knowledge_bases
  (id, name, description, tenant_id, chunking_config, image_processing_config,
   embedding_model_id, summary_model_id, cos_config, vlm_config, created_at,
   updated_at, is_temporary, type, is_pinned, wiki_config, indexing_strategy,
   storage_provider_config, asr_config, auto_tag_config, faq_config,
   question_generation_config, creator_id, storage_backend_id)
SELECT uuid_generate_v4(), 'analytics-E2E', 'E2E 空 analytics 库', tenant_id,
       chunking_config, image_processing_config, embedding_model_id,
       summary_model_id, cos_config, vlm_config, now(), now(), false,
       'document', false, wiki_config, indexing_strategy,
       storage_provider_config, asr_config, auto_tag_config, faq_config,
       question_generation_config, creator_id, storage_backend_id
  FROM knowledge_bases WHERE name='bodhi运行监控分析' AND deleted_at IS NULL;

-- 只复制任务页（agent 只读任务页 skos:note；analytics 页必须为 0）
INSERT INTO wiki_pages
  (id, knowledge_base_id, slug, title, page_type, mode, content, summary,
   page_metadata, source, created_at, updated_at)
SELECT uuid_generate_v4(), (SELECT id FROM knowledge_bases WHERE name='analytics-E2E'),
       slug, title, page_type, mode, content, summary, page_metadata, source,
       now(), now()
  FROM wiki_pages
 WHERE knowledge_base_id=(SELECT id FROM knowledge_bases WHERE name='bodhi运行监控分析')
   AND deleted_at IS NULL AND slug='bpmn/task/从标准取数场景提取语义层';

SELECT id FROM knowledge_bases WHERE name='analytics-E2E';   -- 记作 $E2E_KB
```

> 如果 `wiki_pages` 有额外 NOT NULL 列（版本差异），用
> `INSERT ... SELECT` 后按报错补列；**不要**从生产库删任何页。

---

## 3. 克隆智能体 `智能问数-E2E`

```sql
INSERT INTO custom_agents
  (id, name, description, config, created_at, updated_at, deleted_at)
SELECT uuid_generate_v4(), '智能问数-E2E', 'E2E 独立克隆（只读计划）',
       jsonb_set(
         jsonb_set(config, '{system_prompt}',
           to_jsonb(replace(config->>'system_prompt',
             'domain_kb: bodhi运行监控分析 | work_kb: bodhi运行监控分析',
             'domain_kb: analytics-E2E | work_kb: analytics-E2E'))),
         '{knowledge_bases}',
         to_jsonb(ARRAY[(SELECT id FROM knowledge_bases WHERE name='analytics-E2E')])),
       now(), now(), NULL
  FROM custom_agents
 WHERE name='智能问数（智能体运行状态监控）' AND deleted_at IS NULL;

-- 核对 prompt 的【库范围】已经指向 analytics-E2E
SELECT name, config->>'system_prompt' FROM custom_agents WHERE name='智能问数-E2E';
```

`config.mcp_services` 保持与源智能体一致（`bodhi_ontology` / `agent_diag` 的平台 id），
平台 URL 已在 2.2 指到 E2E 进程；`allowed_tools` 是 WeKnora 内置工具，MCP 工具由
`mcp_services` 实时 `tools/list` 决定。

---

## 4. 启动 E2E 进程（另一个终端）

所有进程都必须带 `BODHI_DB_NAME=WeKnora_e2e`。**本机 2026-12-03 实测：Postgres 端口未发布到宿主**，
所以用 **空 `BODHI_DB_HOST`**，让 `ke_db` 走 `docker exec WeKnora-postgres psql`（E2E 进程同样在 WSL 里跑）；
只有端口已发布且装了 `psql` 客户端时，才用 `BODHI_DB_HOST=127.0.0.1` + `BODHI_DB_PASSWORD` 直连。

```bash
export BODHI_DB_NAME=WeKnora_e2e
export BODHI_DB_HOST=                 # 空 => docker exec（本机验证过的路径）
export BODHI_DB_CONTAINER=WeKnora-postgres
export BODHI_ANALYTICS_WRITE=1        # scenario_save / semantic apply 写开关
# BODHI_DB_PASSWORD 可不设：ke_db 会从 WeKnora/.env 的 DB_PASSWORD/POSTGRES_PASSWORD 读

# 4.1 bodhi MCP（工具面：scenario_save / scenario_semantic_*）
python3 tools/bodhi-mcp/server.py --host 127.0.0.1 --port 8865

# 4.2 analytics-sql MCP（run_select / list_tables / describe_table）
python3 tools/agent-diag/server.py --host 127.0.0.1 --port 8871

# 4.3 analytics-admin（建维度 / 同步页 / 映射校验）
python3 tools/analytics-admin/server.py --host 127.0.0.1 --port 8881
```

> `python -m pytest` 在 Windows python 和 `/opt/bodhi-venv` 上都不可用（task_0007 实测）；
> 请用 WSL `python3`（3.14.4 + pytest 9.0.2）执行，或先 `pip install pytest`。
> 三个服务也在 WSL 里起，MCP/admin URL 用 `http://127.0.0.1:<port>/...`。

> E2E WeKnora 前端/API 也必须在克隆库上：`BODHI_WEKNORA_BASE_URL` 指向它
> （例如 `http://127.0.0.1:8080`，但要求该实例的 DB 已切到 `WeKnora_e2e`）。
> 不要在同一个 8080 生产实例上跑克隆智能体。


---

## 5. 执行

### 5.1 空库检查（必须 0 行）

```bash
export BODHI_DB_NAME=WeKnora_e2e
export BODHI_DB_HOST=127.0.0.1
export BODHI_ANALYTICS_E2E_KB_ID=$E2E_KB
export BODHI_ANALYTICS_E2E_MCP_URL=http://127.0.0.1:8865/mcp
export BODHI_ANALYTICS_E2E_ADMIN_URL=http://127.0.0.1:8881

python tests/agent_e2e/analytics_e2e.py check-empty
```

期望输出：`tables` 全 0（`mcp_service` 只 1 行 `agent_diag`），
且 `analytics_pages: 0`。非 0 时不要跑用例，先按第 7 节清理。

### 5.2 6 场景 + 后建维度 + 基线比对

```bash
BODHI_RUN_ANALYTICS_E2E=1 \
BODHI_ANALYTICS_E2E_EVIDENCE=$PWD/state/analytics_e2e/journey_evidence.json \
pytest -q tests/agent_e2e/test_analytics_empty_kb_e2e.py
```

`BODHI_ANALYTICS_E2E_EVIDENCE` 可选：设置后模块 fixture 在 teardown 前把本次 journey
（plan_id / apply 回执 / 页面 / 清理计数）落成 JSON，便于留证。

用例顺序与断言：

| 用例 | 内容 |
|---|---|
| `test_e2e_group_a_empty_kb_three_scenarios` | A1 建 fact/fact_table/binding；A1-A3 增量指标/字段 |
| `test_e2e_group_b_dimension_incremental` | 1 层维度先建；B1/B2 维度链接 + 新字段 |
| `test_e2e_late_dimension_created_and_relinked` | B3 先只告警；后建 2 层维度 → re-plan → fact_dimension |
| `test_e2e_batch_merges_three_scenarios` | batch `scenario_ids` plan（一个 plan_id、missing 为空）+ apply（已收敛时是幂等 no-op：ok=true/applied=false） |
| `test_e2e_baseline_parity_no_regression` | 与 `golden/analytics_semantics_baseline.json` 比对 |
| `test_e2e_cleanup_leaves_empty_state` | teardown 后表计数与 analytics 页都为 0 |


模块 fixture 在 `finally` 里执行 `analytics_e2e.py purge` 等价清理
（只删 `e2e_` 前缀行 + E2E KB 内 `analytics/%` 页），断言失败也会清理。

> **task_0010 契约**：fixture 的所有输出列都有中文别名、且没有布尔字段被 `SELECT`，
> 所以 `answers={}` 的 plan 不产生 label/enum 追问（`questions=[]`、
> `question_counts.optional=0`）；`_save_plan_apply` 的 `not plan["questions"]`
> 就是这条守卫。plan 与 apply 的 `answers` 必须完全一致（本套用 `row["answers"] or {}`），
> `plan_id` 只取**当次 plan** 的。`scenario_semantic_validate` 是静态校验；
> `scenario_save` 的 `verification` 已用场景绑定服务真实执行过 SQL。

### 5.3 克隆智能体只读会话（可选）

```bash
export BODHI_RUN_ANALYTICS_AGENT_E2E=1
export BODHI_ANALYTICS_E2E_AGENT_NAME='智能问数-E2E'
export BODHI_WEKNORA_BASE_URL=http://127.0.0.1:8080   # 指向克隆库实例
BODHI_RUN_ANALYTICS_E2E=1 pytest -q tests/agent_e2e/test_analytics_empty_kb_e2e.py \
  -k agent_clone_readonly_plan
```

### 5.4 修复后 bodhi 基线漂移检查（只读生产）

```bash
BODHI_DB_NAME=WeKnora BODHI_ANALYTICS_E2E_BASELINE_DB=1 \
pytest -q tests/agent_e2e/test_analytics_empty_kb_e2e.py \
  -k baseline_production_readonly_drift
```

该用例只 `SELECT` 生产库与生产 KB，不写任何行；失败时先确认是否有意改语义，
确认后再显式刷新基线。

---

## 6. 基线（v1.5 形状）

`tests/agent_e2e/golden/analytics_semantics_baseline.json` 由只读快照生成：

```bash
BODHI_DB_NAME=WeKnora BODHI_WRITE_ANALYTICS_E2E_BASELINE=1 \
python tests/agent_e2e/analytics_e2e.py baseline
```

- 快照按 **code/语义键** 归一：facts/metrics/fields/dimensions/bindings/scenarios/
  fact_dimension + 页面语义属性；不含自动 ID、时间戳、`e2e_` 前缀。
- v1.5 已删列（`is_primary`/`table_role`/`format`/`dependencies`/`metadata_hash`/
  `physical_label`/`field_mapping.note`）不会出现在基线；`fact_table.role` 必须是
  `primary|secondary|detail`。
- 分类：`parity` 项（名称/聚合/过滤/物理列/维度链接）必须命中，否则 regression；
  `expected_new` 与中文别名 hash code 归 expected；单位/类型/可加性需
  `answers.metrics`，空库不传时差异也归 expected。
- 中文别名 → `bm_<hash>`/`dm_<hash>`（task_0003）：code 与 seed code 不同属预期，
  `compare_fact_parity` 会输出 `metric_code_generated`。

---

## 7. 清理 / 重置

```bash
# 7.1 常规清理（只删 e2e_ 前缀与 E2E KB 内 analytics 页）
BODHI_DB_NAME=WeKnora_e2e BODHI_ANALYTICS_E2E_KB_ID=$E2E_KB \
python tests/agent_e2e/analytics_e2e.py purge
BODHI_DB_NAME=WeKnora_e2e BODHI_ANALYTICS_E2E_KB_ID=$E2E_KB \
python tests/agent_e2e/analytics_e2e.py check-empty

# 7.2 彻底重置（丢弃整个克隆库；确认当前连的是 WeKnora_e2e）
docker exec WeKnora-postgres psql -U postgres -d postgres \
  -c 'drop database if exists WeKnora_e2e with (force);'
```

清理 SQL 逐条都带 `left(col,4)='e2e_'` 守卫（`purge_statements()` 有静态测试），
生产 ID 不可能被删。中途被强杀时，先 `purge` 再 `check-empty`，不要手工删生产行。

---

## 8. 已知假设 / pending

1. **live 执行 pending 的只剩 batch 透传**：`ke_semantic` 的 stable code 与
   `scenario_ids` 已落地；MCP `scenario_semantic_plan/apply` 的 `scenario_ids`
   schema/handler 透传（run_00005）未落地时 batch 用例 skip，其余 6 场景可跑。
   journey 在 A1 apply 后若发现指标 code 冲突/名称缺失会 skip 并提示
   “语义 code 生成未就绪”，避免把代码未落地误判成 regression。
2. 维度创建**没有 MCP 工具**：走 analytics-admin `/api/row`（真实管理入口）；
   1 层维度在 Group B 前建，2 层维度在 6 场景之后建并 re-plan（B3）。
3. `analytics.scenario`/`fact` 等表是**全局配置**（无 kb_id 列）；“空 analytics KB”
   指克隆库 analytics schema 为空，页面写到 `analytics-E2E` KB。
4. `fact.code` 全局唯一；克隆库空 analytics 时，`fact_agent_tool_call` 可由
   `e2e_fact_agent_tool_call` 承载（fact_id 带前缀，code 仍为 `agent_tool_call`）。
5. E2E 不传 `answers`：中文别名 + `-- grain:` + `fact_id/fact_name/grain` 由
   `scenario_save` 提供；单位/类型/可加性缺失归 expected。
6. 生产基线只读生成；若修复后 bodhi KB 后续再修语义，需显式刷新基线并 review diff。
7. 生产侧 `fact_agent_tool_call` 与 `fact_agent_tool_context` 共用
   `diag.agent_tool_call_fact`；空库 E2E 只用 `e2e_fact_agent_tool_call`（显式
   `fact_id`，避免 `fact_ambiguous`）。
8. task_0010：`ready_to_apply` 只被 blocking 问题阻断；`label`/`enum`/`fact_label`
   是非阻断可选补充（`question_counts.optional`）。golden roundtrip 的
   `filter_expression` 按 `_norm_filter` 归一后比较（`tool_success=false`），
   golden JSON 只作「删除语义后按场景配置重建」的配置回放夹具。
