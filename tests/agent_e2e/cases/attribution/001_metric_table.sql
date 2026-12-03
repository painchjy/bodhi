-- 归因测试案例：从现有 diag 明细视图构造一张“指标表”。
-- 明细表：diag.agent_tool_call_fact（不复制）
-- 指标表：diag.agent_tool_metric_daily
--
-- 设计约定：只有 6 个字段写 COMMENT；其余 7 个字段由场景 sqlSemantics.field_comments 补充。
DROP TABLE IF EXISTS diag.agent_tool_metric_daily;
DROP TYPE IF EXISTS diag.agent_tool_metric_daily CASCADE;

CREATE TABLE diag.agent_tool_metric_daily AS
SELECT f.event_date                         AS metric_date,
       f.agent_id,
       f.agent_name,
       f.model_id,
       f.tool_code,
       COALESCE(d.tool_name, f.tool_name)   AS tool_name,
       d.category_name,
       count(*)::bigint                      AS call_count,
       count(*) FILTER (WHERE f.tool_success)::bigint
                                             AS success_count,
       count(*) FILTER (WHERE NOT f.tool_success)::bigint
                                             AS error_count,
       avg(f.duration_ms)::numeric(18,2)     AS avg_latency_ms,
       sum(f.result_chars)::bigint           AS total_result_chars,
       sum(f.result_bytes)::bigint           AS total_result_bytes
  FROM diag.agent_tool_call_fact f
  LEFT JOIN diag.tool_dimension_all d
    ON d.tool_code = f.tool_code
 WHERE f.event_date IS NOT NULL
   AND f.agent_id IS NOT NULL
   AND f.model_id IS NOT NULL
   AND f.tool_code <> ''
 GROUP BY f.event_date, f.agent_id, f.agent_name, f.model_id,
          f.tool_code, COALESCE(d.tool_name, f.tool_name), d.category_name;

ALTER TABLE diag.agent_tool_metric_daily
    ADD PRIMARY KEY (metric_date, agent_id, model_id, tool_code);

COMMENT ON TABLE diag.agent_tool_metric_daily IS
    'Agent 工具日指标：日/Agent/模型/工具一行；由 diag.agent_tool_call_fact 聚合。';

-- 只有一半字段有中文 COMMENT
COMMENT ON COLUMN diag.agent_tool_metric_daily.metric_date IS '指标日期';
COMMENT ON COLUMN diag.agent_tool_metric_daily.agent_id IS 'Agent ID';
COMMENT ON COLUMN diag.agent_tool_metric_daily.tool_code IS '工具编码';
COMMENT ON COLUMN diag.agent_tool_metric_daily.call_count IS '调用次数';
COMMENT ON COLUMN diag.agent_tool_metric_daily.success_count IS '成功次数';
COMMENT ON COLUMN diag.agent_tool_metric_daily.avg_latency_ms IS '平均耗时(ms)';

-- 以下字段故意不写 COMMENT，由场景 sqlSemantics.field_comments 补充：
-- agent_name, model_id, tool_name, category_name,
-- error_count, total_result_chars, total_result_bytes

ANALYZE diag.agent_tool_metric_daily;
