#!/usr/bin/env python3
"""归因/溯源 · 纯函数回归（静态，不连库）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _helpers as H  # noqa: E402

KE_CORE = os.path.join(H.REPO, "tools", "ke-core")
if KE_CORE not in sys.path:
    sys.path.insert(0, KE_CORE)

import ke_trace  # noqa: E402


def main() -> int:
    count_metric = {"aggregation": "count", "measure_expression": "*",
                    "filter_expression": "", "metric_id": "bm_a"}
    sum_metric = {"aggregation": "sum", "measure_expression": "result_chars",
                  "filter_expression": "", "metric_id": "bm_b"}
    avg_metric = {"aggregation": "avg", "measure_expression": "duration_ms",
                  "filter_expression": "", "metric_id": "bm_c"}
    filtered = {"aggregation": "count", "measure_expression": "*",
                "filter_expression": "tool_success=true"}
    detail_fields = {"tool_call_id": {"field_id": "ff_t", "code": "tool_call_id"},
                     "result_chars": {"field_id": "ff_c", "code": "result_chars"},
                     "duration_ms": {"field_id": "ff_d", "code": "duration_ms"}}
    fact = {"grain": "session_id, message_id, tool_call_id"}
    checks = {
        "count(*) 明细表达式": ke_trace._base_expression(
            count_metric, "tool_call_id") == "count(*)",
        "sum 明细表达式": ke_trace._base_expression(
            sum_metric, "result_chars") == "sum(result_chars)",
        "avg 明细表达式": ke_trace._base_expression(
            avg_metric, "duration_ms") == "avg(duration_ms)",
        "filter 明细表达式": "FILTER (WHERE tool_success=true)"
                            in ke_trace._base_expression(filtered, "tool_call_id"),
        "count 明细字段回退粒度键": ke_trace._detail_field_for(
            count_metric, {}, detail_fields, fact) == "tool_call_id",
        "显式明细字段优先": ke_trace._detail_field_for(
            avg_metric, {"detail_field": "duration_ms"},
            detail_fields, fact) == "duration_ms",
        "trace_id 稳定": (
            ke_trace._trace_id("m", "r", "f", "count(*)")
            == ke_trace._trace_id("m", "r", "f", "count(*)")
            and ke_trace._trace_id("m", "r", "f", "count(*)")
            != ke_trace._trace_id("m", "r", "f", "sum(x)")),
        "join key 文本": ke_trace._s("event_date") == "event_date",
    }
    return H.report(checks, "归因/溯源纯函数")


if __name__ == "__main__":
    sys.exit(main())
