"""归因/溯源工具：metric_trace_plan / apply / lookup。"""
from __future__ import annotations

import ke_trace

from srv.handlers import handle


@handle("metric_trace_plan")
def metric_trace_plan_tool(args: dict) -> dict:
    return ke_trace.metric_trace_plan(
        metric_id=str(args.get("metric_id", "")),
        metric_code=str(args.get("metric_code", "")),
        fact_id=str(args.get("fact_id", "")),
        detail_fact_id=str(args.get("detail_fact_id", "")),
        scenario_ids=args.get("scenario_ids"),
        answers=args.get("answers") or {},
        relation_id=str(args.get("relation_id", "")),
    )


@handle("metric_trace_apply")
def metric_trace_apply_tool(args: dict) -> dict:
    return ke_trace.metric_trace_apply(
        kb_id=str(args.get("kb_id", "")),
        plan_id=str(args.get("plan_id", "")),
        confirm=bool(args.get("confirm", False)),
        dry_run=bool(args.get("dry_run", True)),
        metric_id=str(args.get("metric_id", "")),
        metric_code=str(args.get("metric_code", "")),
        fact_id=str(args.get("fact_id", "")),
        detail_fact_id=str(args.get("detail_fact_id", "")),
        scenario_ids=args.get("scenario_ids"),
        answers=args.get("answers") or {},
        relation_id=str(args.get("relation_id", "")),
    )


@handle("metric_trace_lookup")
def metric_trace_lookup_tool(args: dict) -> dict:
    return ke_trace.metric_trace_lookup(
        metric_id=str(args.get("metric_id", "")),
        metric_code=str(args.get("metric_code", "")),
        fact_id=str(args.get("fact_id", "")),
    )
