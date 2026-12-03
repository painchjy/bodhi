#!/usr/bin/env python3
"""归因测试案例设计回归（静态，不连库）。

验证案例文件本身可用：
1. 指标表 SQL 只给一半字段 COMMENT，其余字段留空；
2. 指标/明细场景 SQL 都能被受控扫描器解析；
3. field_comments 正好覆盖未 COMMENT 的字段；
4. 期望关系 4 个 join key、2 个 operand、至少 7 条 trace。
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _helpers as H  # noqa: E402

KE_CORE = os.path.join(H.REPO, "tools", "ke-core")
if KE_CORE not in sys.path:
    sys.path.insert(0, KE_CORE)

import ke_semantic_sql  # noqa: E402

CASE = Path(H.REPO) / "tests" / "agent_e2e" / "cases" / "attribution"


def _read(name: str) -> str:
    return (CASE / name).read_text(encoding="utf-8")


def main() -> int:
    metric_ddl = _read("001_metric_table.sql")
    metric_sql = _read("002_metric_scenario.sql")
    detail_sql = _read("003_detail_scenario.sql")
    comments = json.loads(_read("004_field_comments.json"))
    expected = json.loads(_read("005_trace_expected.json"))
    metric_parsed = ke_semantic_sql.parse_sql(metric_sql)
    detail_parsed = ke_semantic_sql.parse_sql(detail_sql)

    commented = {
        "metric_date", "agent_id", "tool_code",
        "call_count", "success_count", "avg_latency_ms",
    }
    uncommented = {
        "agent_name", "model_id", "tool_name", "category_name",
        "error_count", "total_result_chars", "total_result_bytes",
    }
    ddl_comment_cols = {
        line.split(".")[-1].split(" ")[0]
        for line in metric_ddl.splitlines()
        if line.strip().startswith("COMMENT ON COLUMN")
    }
    expected_comments = comments.get("field_comments") or {}

    checks = {
        "指标表存在且主键含 grain": (
            "CREATE TABLE diag.agent_tool_metric_daily" in metric_ddl
            and "PRIMARY KEY (metric_date, agent_id, model_id, tool_code)" in metric_ddl
        ),
        "只 COMMENT 一半字段": (
            ddl_comment_cols == commented
            and not (uncommented & ddl_comment_cols)
        ),
        "未 COMMENT 字段由 field_comments 覆盖": (
            set(expected_comments) == uncommented
        ),
        "指标场景可解析": metric_parsed.get("ok") is True,
        "明细场景可解析": detail_parsed.get("ok") is True,
        "指标场景有 grain 声明": "-- grain: metric_date, agent_id, model_id, tool_code"
                                 in metric_sql,
        "明细场景有 grain 声明": "-- grain: session_id, message_id, tool_call_id"
                                 in detail_sql,
        "指标场景含派生成功率": "AS \"成功率\"" in metric_sql,
        "关系 = 4 个 join key": (
            len((expected.get("relation") or {}).get("join_keys") or []) == 4
            and (expected.get("relation") or {}).get("cardinality") == "1:N"
        ),
        "operand = 2": len(expected.get("derived_operands") or []) == 2,
        "trace >= 7": len(expected.get("traces") or []) >= 7,
        "案例文档存在": (Path(H.REPO) / "docs" /
                         "analytics-attribution-plan.md").exists(),
    }
    return H.report(checks, "归因案例设计")


if __name__ == "__main__":
    sys.exit(main())
