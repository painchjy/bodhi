-- 归因测试案例：明细事实场景，挂到现有 fact_agent_tool_call。
-- grain: session_id, message_id, tool_call_id
SELECT f.event_date AS "日期",
       f.tool_call_id AS "调用ID",
       f.agent_id AS "Agent 编号",
       f.model_id AS "模型 ID",
       f.tool_code AS "工具编码",
       f.tool_success AS "执行结果（true=成功，false=失败）",
       f.duration_ms AS "耗时",
       f.result_chars AS "返回字符数",
       f.result_bytes AS "返回字节数"
  FROM diag.agent_tool_call_fact f;
