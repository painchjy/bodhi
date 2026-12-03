# Agent E2E acceptance

这个目录只放**真实 WeKnora 智能体验收**；默认 pytest 只跑确定性单测，真实调用必须显式开启。

## 分层

- `harness.py`：WeKnora API client + 评审会话执行 + 确定性 evaluator。
- `cases/plan.json`：测试方案（只给评审智能体 case/question/输入文档引用）。
- `cases/oracle.json`：预期结果（只给评测侧，不能给评审智能体）。
- `test_review_causal.py`：plan/oracle 分离、evaluator 单测、live E2E。
- `test_analytics_mapping_flow.py`：analytics 取数步骤断言（`fact_match` 先提取指标/筛选/分组/分类字段且早于 mapping、canonical `mapping_object_id`、首次 mapping 成功、mapping 全部早于 scenario）；设置 `BODHI_RUN_ANALYTICS_E2E=1` 跑真实智能体。
- `test_analytics_semantic_extract.py`：标准取数场景 → 语义层 E2E：任务页/提示词注册、SQL 中文列别名一次性语义、真实智能体会话只读计划、删除指标/字段后补全、清空事实后按场景重建、6 个标准场景只读计划回归；测试结束恢复快照并重新同步页面。
- `test_analytics_semantic_roundtrip.py`：两个 `sql_semantics` golden 场景在**不传 answers** 时删除语义并 apply，按 `golden/*.json` 全字段比对后恢复。
- `test_analytics_semantic_agent_apply.py`：真实智能体会话只给 scenario_id，验证 validate → plan → apply(`confirm=true,dry_run=false`) 真实写回语义层，并检查场景 entity 页的 SQL/sqlSemantics/note。
- `test_analytics_empty_kb_e2e.py`：**独立 E2E**（task_0004）：空 analytics KB + 克隆“智能问数-E2E”+ 6 场景（3 空库 / 3 维度增量）+ 后建 2 层维度 + 与修复后 bodhi 基线 diff；`BODHI_RUN_ANALYTICS_E2E=1` 才跑，写操作前强制隔离库守卫。夹具 `cases/analytics_e2e/*`、基线 `golden/analytics_semantics_baseline.json`、runbook `runbooks/analytics-empty-kb-e2e.md`。

  ```bash
  BODHI_RUN_ANALYTICS_E2E=1 \
  pytest -q tests/agent_e2e/test_analytics_semantic_extract.py
  ```

  真实会话用例 `test_agent_session_semantic_extract_readonly_plan` 会创建一个标题为
  `semantic-extract-e2e` 的 WeKnora 会话（可在 UI 会话列表看到），只做 `validate → run_select →
  plan`，不 apply；断言智能体读了任务页、没调用 `fact_match`/`scenario_semantic_apply`。
  写库用例会先快照 `fact/fact_table/base_metric/derived_metric/fact_field/binding/field_mapping/enum_mapping/fact_dimension/scenario_fact`，在 `finally` 中恢复并调用 `sync_pages_affected`（批量知识写入）；中途被强杀时需按 `sql/analytics/001…015` 重新播种。

## 防抄答案

- 评审智能体只收到 `plan.json` 的 `review_query` 和输入文档，不读 `oracle.json`。
- 评测侧独立读取 `oracle.json`，对比评审报告；两边不要共用同一会话。
- 生产环境建议把 Oracle 放独立 Eval KB，并禁止评审智能体 ACL 读取。

## 跑法

默认：

```bash
pytest -q tests/agent_e2e
```

真实 E2E：

```bash
export BODHI_RUN_AGENT_E2E=1
export BODHI_WEKNORA_BASE_URL=http://localhost:8080
export BODHI_REVIEW_AGENT_ID=<review-agent-uuid>
pytest -q -m agent_e2e tests/agent_e2e
```

`run_case()` 默认读取 `plan.json` 的 `source_file`，通过 `POST /files/<doc_id>?review_no=…`
把文档上传到 `it_platform` 文档服务并绑定评审编号；`BODHI_CASE_*_DOC` 只用于覆盖已有文档。
文档服务地址取 `BODHI_IT_MCP_BASE`，未设置时回退到 `.env` 的 `IT_MCP_PUBLIC_BASE`，再回退
`http://127.0.0.1:8770`。

`BODHI_WEKNORA_TOKEN` 可显式提供；未提供时从 `auth_tokens` 读取最新未撤销 access_token。

## 第一批 mock case

| case | 类型 | 预期 |
|---|---|---|
| CASE-CB-01 | Circuit Breaker 正例 | 符合 / V-CB-01 |
| CASE-CACHE-01 | Cache-Aside 正例 | 符合 / V-CA-01 |
| CASE-SCOPE-01 | 全局变量改局部变量 | 符合 / V-SCOPE-01 |
| CASE-UNCERTAIN-01 | 缺前提 | 无法判定 |
| CASE-NEG-CACHE-01 | 缓存宣称强一致 | 不符合 / I-CACHE-CONSISTENCY |
| CASE-NEG-RETRY-01 | 重试宣称解决容量 | 不符合 / I-RETRY-CAPACITY |
| CASE-NO-PATTERN-01 | 无 active pattern | 无法判定 / 人工确认 |

当前 JSON 是测试方案快照；正式环境可由 Eval KB 的 EvaluationPlan/Oracle 页面导出为同结构。

## 判定范围

oracle 可以设置 `"verdict_scope": "causal"`：`score_case` 只取报告里带“因果/专项”标题的章节判定 verdict，
避免把规则表中的单个“符合”误当成总体结论；总体结论由报告其他章节承载（例如 `总体结论：不拟通过`）。

## 多文档回归

每个 case 使用独立 WeKnora 会话和独立输入文档；一次 `test_live_review_cases` 会顺序跑完所有已配置 `BODHI_CASE_*` 的 case，互不污染。

可用 `BODHI_AGENT_E2E_CASE=CASE-CB-01` 只跑单个 case。

| case | 可上传文档 |
|---|---|
| CASE-CB-01 | `docs/cases/技术方案评审/e2e-CASE-CB-01.md` |
| CASE-CACHE-01 | `docs/cases/技术方案评审/e2e-CASE-CACHE-01.md` |
| CASE-SCOPE-01 | `docs/cases/技术方案评审/e2e-CASE-SCOPE-01.md` |
| CASE-UNCERTAIN-01 | `docs/cases/技术方案评审/e2e-CASE-UNCERTAIN-01.md` |
| CASE-NEG-CACHE-01 | `docs/cases/技术方案评审/e2e-CASE-NEG-CACHE-01.md` |
| CASE-NEG-RETRY-01 | `docs/cases/技术方案评审/e2e-CASE-NEG-RETRY-01.md` |
| CASE-NOPATTERN-01 | `docs/cases/技术方案评审/e2e-CASE-NOPATTERN-01.md` |

当前 harness 按“一个 case 一个文档 + 一个会话”执行；同一会话多附件不属于本轮范围，避免文档 ID 和轮次混淆。


## 库范围

`WeKnoraClient.from_env()` 从智能体的 `system_prompt` 解析 `【库范围】domain_kb: … | work_kb: …`，再按库名解析成 id；不再硬编码默认知识库名。


## 建模智能体：任务选择 E2E（2026-11-18）

`test_modeling_task_select.py` 验证 domain 只返回按活动分组的任务（goal / io / roles），
智能体选 1 个任务后才 page，不允许 page 全部任务。

```bash
BODHI_RUN_AGENT_E2E=1 \
BODHI_MODELING_AGENT_NAME=企业知识管理建模智能体 \
pytest -q -m agent_e2e tests/agent_e2e/test_modeling_task_select.py
```

case 输入在 `cases/modeling_task_select_plan.json`，预期任务在 oracle；两者分离。

## 空 analytics KB 独立 E2E（task_0004）

`test_analytics_empty_kb_e2e.py` 在**独立克隆库**里从零跑 6 个标准取数场景：
3 个无维表（空库建事实/事实表/binding + 指标/字段）、3 个维度增量（1 层工具维度
先建；2 层维度在 6 场景之后单独建并 re-plan），最后与修复后 bodhi KB 的
`golden/analytics_semantics_baseline.json` 比对（fact/metric/field/dimension/
binding/page；expected vs regression）。

```bash
BODHI_RUN_ANALYTICS_E2E=1 \
BODHI_ANALYTICS_E2E_KB_ID=<analytics-E2E> \
BODHI_ANALYTICS_E2E_MCP_URL=http://127.0.0.1:8865/mcp \
BODHI_ANALYTICS_E2E_ADMIN_URL=http://127.0.0.1:8881 \
pytest -q tests/agent_e2e/test_analytics_empty_kb_e2e.py
```

准备/清理步骤见 `runbooks/analytics-empty-kb-e2e.md`（含 pg_dump 克隆、016 迁移、
admin `/api/row` 建维度、`analytics_e2e.py baseline|check-empty|purge`）。
**生产库 `WeKnora` 只读**；写操作前 `require_isolated_db()` 会拒绝生产库名。
