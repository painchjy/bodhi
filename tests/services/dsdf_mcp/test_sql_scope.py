"""EXPLAIN (VERBOSE, FORMAT JSON) plan -> relation set; no live database."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
APP = REPO / "tools" / "dsdf-mcp"
sys.path.insert(0, str(APP))

import sql_scope  # noqa: E402


def _plan(*nodes):
    return [{"Plan": node} for node in nodes]


def test_simple_select():
    plan = _plan({"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"})
    assert sql_scope.relations_from_plan(plan) == {("diag", "events")}
    assert sql_scope.relations_from_plan(plan[0]) == {("diag", "events")}


def test_join_collects_every_relation():
    plan = _plan({"Node Type": "Hash Join", "Plans": [
        {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"},
        {"Node Type": "Hash", "Plans": [
            {"Node Type": "Seq Scan", "Schema": "analytics",
             "Relation Name": "dim_customer"}]},
    ]})
    assert sql_scope.relations_from_plan(plan) == {
        ("diag", "events"), ("analytics", "dim_customer")}


def test_cte_subquery_and_union():
    plan = [
        {"Plan": {"Node Type": "CTE Scan", "CTE Name": "x", "Alias": "x"}},
        {"Plan": {"Node Type": "Seq Scan", "Schema": "analytics",
                  "Relation Name": "fact_sales"}},
        {"Plan": {"Node Type": "Append", "Plans": [
            {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"},
            {"Node Type": "Subquery Scan", "Alias": "s", "Plans": [
                {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "alerts"}]},
        ]}},
        {"Plan": {"Node Type": "Result", "Plans": [
            {"Node Type": "SubPlan", "Subplan Name": "SubPlan 1", "Plans": [
                {"Node Type": "Index Scan", "Schema": "diag",
                 "Relation Name": "metrics"}]}]}},
    ]
    assert sql_scope.relations_from_plan(plan) == {
        ("analytics", "fact_sales"), ("diag", "events"),
        ("diag", "alerts"), ("diag", "metrics")}


def test_view_expansion_reports_base_tables():
    plan = _plan({"Node Type": "Subquery Scan", "Alias": "v", "Plans": [
        {"Node Type": "Hash Join", "Plans": [
            {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"},
            {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "alerts"}]}]})
    assert sql_scope.relations_from_plan(plan) == {
        ("diag", "events"), ("diag", "alerts")}


def test_json_text_input_is_lowercased():
    text = json.dumps(_plan({"Node Type": "Seq Scan", "Schema": "Diag",
                             "Relation Name": "Events"}))
    assert sql_scope.relations_from_plan(text) == {("diag", "events")}


def test_function_scan_is_rejected():
    for node in (
        {"Node Type": "Function Scan",
         "Function Scan": {"Function Name": "generate_series"}},
        {"Node Type": "Result", "Function Name": "generate_series"},
    ):
        with pytest.raises(sql_scope.FunctionScanNotAllowed):
            sql_scope.relations_from_plan(_plan(node))
    with pytest.raises(sql_scope.FunctionScanNotAllowed):
        sql_scope.relations_from_plan(_plan({"Node Type": "Function Scan"}))


def test_allowed_builtin_function_scan_is_accepted():
    plan = _plan({"Node Type": "Function Scan", "Schema": "pg_catalog",
                  "Function Name": "jsonb_array_elements"})
    assert sql_scope.relations_from_plan(
        plan, allow_functions=("jsonb_array_elements",)) == set()
    with pytest.raises(sql_scope.FunctionScanNotAllowed):
        sql_scope.relations_from_plan(plan, allow_functions=("unnest",))
    shadowed = _plan({"Node Type": "Function Scan", "Schema": "public",
                      "Function Name": "jsonb_array_elements"})
    with pytest.raises(sql_scope.FunctionScanNotAllowed):
        sql_scope.relations_from_plan(
            shadowed, allow_functions=("jsonb_array_elements",))


def test_relation_name_without_schema_is_rejected():
    with pytest.raises(sql_scope.SqlScopeError, match="缺少 Schema"):
        sql_scope.relations_from_plan(
            _plan({"Node Type": "Seq Scan", "Relation Name": "events"}))


def test_scan_without_relation_or_node_type_fails_closed():
    with pytest.raises(sql_scope.SqlScopeError, match="扫描节点"):
        sql_scope.relations_from_plan(_plan({"Node Type": "Seq Scan"}))
    with pytest.raises(sql_scope.SqlScopeError, match="缺少 Node Type"):
        sql_scope.relations_from_plan({"Plan": {}})


def test_values_scan_without_relation_is_allowed():
    assert sql_scope.relations_from_plan(_plan({"Node Type": "Values Scan"})) == set()


def test_cte_or_subquery_over_result_is_allowed():
    plan = _plan({"Node Type": "Subquery Scan", "Plans": [
        {"Node Type": "Result"}]})
    assert sql_scope.relations_from_plan(plan) == set()


def test_unreadable_plans_fail_closed():
    for plan in ("", "not json", 42, None):
        with pytest.raises(sql_scope.SqlScopeError):
            sql_scope.relations_from_plan(plan)


def test_format_relations_sorts_and_dedupes():
    assert sql_scope.format_relations({
        ("diag", "events"), ("analytics", "fact_sales"), ("diag", "events"),
    }) == "analytics.fact_sales, diag.events"
    assert sql_scope.format_relations(set()) == ""


def test_node_types_collects_nested_nodes():
    plan = _plan({"Node Type": "Hash Join", "Plans": [
        {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"},
        {"Node Type": "Subquery Scan", "Plans": [
            {"Node Type": "Limit", "Plans": [
                {"Node Type": "Index Scan", "Schema": "diag",
                 "Relation Name": "alerts"}]}]},
    ]})
    assert sql_scope.node_types_from_plan(plan) == {
        "Hash Join", "Seq Scan", "Subquery Scan", "Limit", "Index Scan"}
    assert sql_scope.node_types_from_plan(json.dumps(plan)) == {
        "Hash Join", "Seq Scan", "Subquery Scan", "Limit", "Index Scan"}


@pytest.mark.parametrize("node_type", [
    "Aggregate", "HashAggregate", "GroupAggregate", "Group", "WindowAgg",
    "Unique", "SetOp", "Limit", "Merge Append Limit",
])
def test_unsupported_plan_nodes_detects_row_count_changers(node_type):
    plan = _plan({"Node Type": node_type, "Plans": [
        {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"}]})
    assert sql_scope.unsupported_plan_nodes(plan) == [node_type]


def test_unsupported_plan_nodes_allows_row_preserving_plans():
    plan = _plan({"Node Type": "Nested Loop", "Plans": [
        {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"},
        {"Node Type": "Sort", "Plans": [
            {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "alerts"}]},
    ]})
    assert sql_scope.unsupported_plan_nodes(plan) == []
    assert sql_scope.unsupported_plan_nodes(
        plan, forbidden=("sort",)) == ["Sort"]


def test_node_types_fail_closed_without_node_type():
    with pytest.raises(sql_scope.SqlScopeError, match="缺少 Node Type"):
        sql_scope.node_types_from_plan({"Plan": {}})
    with pytest.raises(sql_scope.SqlScopeError):
        sql_scope.unsupported_plan_nodes("not json")

