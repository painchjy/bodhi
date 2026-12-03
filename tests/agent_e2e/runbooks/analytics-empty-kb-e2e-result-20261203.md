# 空 analytics KB · live E2E 结果（2026-12-03）

## 结论

**PASS**：`24 passed / 2 skipped`，pytest 退出码 0，systemd `Result=success`。

- 6 个场景全部通过 `scenario_save` apply + `scenario_semantic_validate/plan/apply` 落库；
- 批量 `scenario_ids` 合并通过；
- 晚建维度 re-plan 关联通过；
- 与修复后 bodhi 基线对比无 regression；
- teardown 后克隆库配置和 E2E KB 页面均清零；
- 生产库 `WeKnora` 未被写入（scenario=9 / fact=3 与执行前一致）。

## 隔离环境

| 对象 | 值 |
|---|---|
| 克隆库 | `WeKnora_e2e`（由 `WeKnora` pg_dump/restore；仅此库写入） |
| E2E KB | `analytics-E2E`（`854c4b8c-0dc6-4ed9-8c67-83675faf3501`） |
| bodhi MCP | `127.0.0.1:8865`（`BODHI_DB_NAME=WeKnora_e2e`） |
| analytics-sql MCP | `127.0.0.1:8871`（同一克隆库） |
| analytics-admin | `127.0.0.1:8881`（同一克隆库） |
| 数据库连接 | `BODHI_DB_HOST=` 空 → `ke_db` 走 `docker exec WeKnora-postgres`，库名 `WeKnora_e2e` |

## 执行命令

```bash
cd /mnt/c/Users/PHJY/source/bodhi2
export BODHI_DB_NAME=WeKnora_e2e
export BODHI_ANALYTICS_E2E_KB_ID=854c4b8c-0dc6-4ed9-8c67-83675faf3501
export BODHI_ANALYTICS_E2E_MCP_URL=http://127.0.0.1:8865/mcp
export BODHI_ANALYTICS_E2E_ADMIN_URL=http://127.0.0.1:8881
export BODHI_RUN_ANALYTICS_E2E=1
python3 -m pytest -q tests/agent_e2e/test_analytics_empty_kb_e2e.py -p no:cacheprovider
```

## 运行中观测计数

| 对象 | 数量 |
|---|---|
| fact | 1（`e2e_fact_agent_tool_call`） |
| scenario | 6（`e2e_sc_a1/a2/a3/b1/b2/b3`） |
| dimension | 2（1 层早建 + 2 层晚建） |
| base_metric | 8 |
| derived_metric | 1 |
| fact_dimension | 2 |
| E2E analytics 页面 | 9（6 场景 + 1 事实 + 2 维度） |

## 本次修掉的真实回归

第一次 live 运行失败 2 项：

- `e2e_sc_b2` 的 `sum(args_chars) AS "工具参数字符数"`、
  `sum(result_bytes) AS "工具返回字节数"` 未生成新指标；
- 基线比对报 `expected_new_metric_missing`。

根因：`_score_base_metric` 对“同聚合 + 都不带过滤”的候选给出 0.80，
仅凭中文名称相似就误判为已有 `工具返回字符数` 已覆盖。

修复（task_0008）：

- `_score_base_metric`：有物理映射时必须同来源表/列（count 类除外）；
  无映射时名称相似度不足 `NAME_MATCH_FLOOR` 一律压到 `COVERAGE_CAP` 以下；
- `_score_derived_metric`：表达式不同不能覆盖，只有归一表达式相同才 0.99；
- 新增静态测试：同标签不同来源/不同表达式 < 阈值，同来源仍覆盖。

修复后第二次 live 运行全部通过。

## 跳过项

- `test_e2e_agent_clone_readonly_plan`：需要克隆库上的 WeKnora 前端/API 实例，未提供；
- `test_e2e_baseline_production_readonly_drift`：需要显式只读生产基线模式
  `BODHI_ANALYTICS_E2E_BASELINE_DB=1`，本次未开启。

## 清理

- `analytics_e2e.py purge` + `check-empty`：克隆库所有 `analytics` 表 0 行，
  E2E KB `analytics/%` + `agent/mcpservice/%` 页面 0；
- 停止 `analytics-e2e-bodhi/diag/admin` 隔离进程；
- 删除克隆库 `WeKnora_e2e`（证据保留在本文件与 `/tmp/e2e_live2.log`）。
