-- 归因测试案例：指标表场景。
-- 有 COMMENT 的字段用中文 alias；无 COMMENT 的字段用英文字段名 alias，
-- 由 sqlSemantics.field_comments 提供中文语义。
-- grain: metric_date, agent_id, model_id, tool_code
SELECT m.metric_date AS "指标日期",
       m.agent_id AS "Agent 编号",
       m.agent_name AS agent_name,
       m.model_id AS model_id,
       m.tool_code AS "工具编码",
       m.tool_name AS tool_name,
       m.category_name AS category_name,
       sum(m.call_count) AS "调用次数",
       sum(m.success_count) AS "成功次数",
       sum(m.error_count) AS error_count,
       avg(m.avg_latency_ms) AS "平均耗时",
       sum(m.total_result_chars) AS total_result_chars,
       sum(m.total_result_bytes) AS total_result_bytes,
       sum(m.success_count)::numeric / NULLIF(sum(m.call_count), 0)
           AS "成功率"
  FROM diag.agent_tool_metric_daily m
 GROUP BY m.metric_date, m.agent_id, m.agent_name, m.model_id,
          m.tool_code, m.tool_name, m.category_name;
