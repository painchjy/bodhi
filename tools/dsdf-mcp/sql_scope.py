"""Table references extracted from PostgreSQL ``EXPLAIN (VERBOSE, FORMAT JSON)``.

Phase I deliberately avoids SQL parsing: the target database resolves aliases,
CTEs, sub-queries, UNIONs and view expansion for us, and the plan already names
the real relations.  Anything we cannot understand fails closed.

This module never executes SQL and never regex-parses statements.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

RELATION_KEY = "Relation Name"
SCHEMA_KEY = "Schema"


class SqlScopeError(ValueError):
    """Raised when a plan cannot be turned into a trustworthy relation set."""


class FunctionScanNotAllowed(SqlScopeError):
    """Raised when the plan contains a function scan (Phase I fails closed)."""


def _load(plan: Any) -> Any:
    if isinstance(plan, (bytes, bytearray)):
        plan = plan.decode("utf-8", errors="replace")
    if isinstance(plan, str):
        text = plan.strip()
        if not text:
            raise SqlScopeError("执行计划为空")
        try:
            return json.loads(text)
        except ValueError as exc:
            raise SqlScopeError("执行计划不是合法 JSON：%s" % str(exc)[:120]) from exc
    return plan


# These nodes do not name a base relation themselves.  Their children are
# still walked, so any base-table scan inside them is checked normally.  A
# direct scan (Seq/Index/Foreign/...) without Relation Name + Schema is an
# unknown plan shape and must fail closed.
_SCAN_EXEMPT = frozenset({
    "Values Scan", "CTE Scan", "Subquery Scan", "WorkTable Scan", "Result",
    "Function Scan",
})


def _function_info(node: dict) -> tuple[str, str]:
    """Return (function_name, schema) for a Function Scan node."""
    nested = node.get("Function Scan")
    if not isinstance(nested, dict):
        nested = {}
    name = str(node.get("Function Name") or nested.get("Function Name") or "").strip()
    schema = str(node.get("Schema") or nested.get("Schema") or "").strip()
    return name.lower(), schema.lower()


def _walk(node: Any, found: set[tuple[str, str]], state: dict[str, bool],
          allow_functions: frozenset[str], path: str) -> None:
    if isinstance(node, list):
        for index, item in enumerate(node):
            _walk(item, found, state, allow_functions, "%s[%d]" % (path, index))
        return
    if not isinstance(node, dict):
        # Scalars ("Output", "Sort Key", ...) carry no relation information.
        return
    if "Node Type" in node:
        state["valid"] = True
    node_type = str(node.get("Node Type") or "")
    nested_scan = node.get("Function Scan")
    if ("Function Name" in node or isinstance(nested_scan, dict)
            or node_type.startswith("Function Scan")):
        name, schema = _function_info(node)
        if not name:
            raise FunctionScanNotAllowed(
                "执行计划包含函数扫描但缺少函数名：%s" % path)
        if schema not in ("", "pg_catalog") or name not in allow_functions:
            label = ("%s.%s" % (schema, name)) if schema else name
            raise FunctionScanNotAllowed(
                "执行计划包含未授权的函数扫描 %s：%s" % (label, path))
    if "Scan" in node_type and node_type not in _SCAN_EXEMPT:
        state["scan"] = True

    relation = node.get(RELATION_KEY)
    if relation is not None:
        relation_name = str(relation).strip()
        schema_name = str(node.get(SCHEMA_KEY) or "").strip()
        if not relation_name:
            raise SqlScopeError("Relation Name 为空：%s" % path)
        if not schema_name:
            raise SqlScopeError("Relation Name 缺少 Schema：%s" % relation_name)
        found.add((schema_name.lower(), relation_name.lower()))
    for key, value in node.items():
        if key == RELATION_KEY:
            continue
        if isinstance(value, (dict, list)):
            _walk(value, found, state, allow_functions, "%s.%s" % (path, key))


def relations_from_plan(plan: Any,
                        allow_functions: Iterable[str] = ()) -> set[tuple[str, str]]:
    """Return every ``(schema, relation)`` pair mentioned by the plan.

    ``plan`` may be a dict, a list of plan nodes, or the raw JSON text returned
    by the database.  ``SqlScopeError`` covers unreadable input, a missing
    ``Schema``, an unknown plan shape, and function scans
    (``FunctionScanNotAllowed``).  ``allow_functions`` is the policy whitelist
    of pg_catalog built-ins; anything else fails closed.
    """
    document = _load(plan)
    if isinstance(document, dict):
        roots: list[Any] = [document]
    elif isinstance(document, list):
        roots = list(document)
    else:
        raise SqlScopeError("执行计划必须是 JSON 对象或数组")
    allowed = frozenset(str(name).strip().lower() for name in allow_functions
                        if str(name).strip())
    found: set[tuple[str, str]] = set()
    state = {"scan": False, "valid": False}
    for index, root in enumerate(roots):
        _walk(root, found, state, allowed, "root[%d]" % index)
    if not state["valid"]:
        raise SqlScopeError("执行计划缺少 Node Type，无法确认表范围")
    if state["scan"] and not found:
        # The database used a scan node but our parser did not recognise the
        # relation keys (e.g. a different DWS plan schema).  Never treat that
        # as "no tables".
        raise SqlScopeError("执行计划包含扫描节点但未找到 Relation Name/Schema")
    return found


def format_relations(relations: Iterable[tuple[str, str]]) -> str:
    return ", ".join("%s.%s" % (schema, table) for schema, table in sorted(set(relations)))


# Phase I row filters are enforced by a WHERE over the user result, so the plan
# must keep rows one-for-one: aggregates, grouping, window functions, DISTINCT
# (Unique), set operations and LIMIT would let a query see or hide rows the
# predicate cannot control.  Matching is a case-insensitive substring because
# the same concept is spelled Aggregate / HashAggregate / GroupAggregate.
ROW_FILTER_UNSUPPORTED_NODES = (
    "aggregate", "group", "windowagg", "unique", "setop", "limit",
)


def node_types_from_plan(plan: Any) -> set[str]:
    """Return every ``Node Type`` mentioned by ``plan``, recursively."""
    document = _load(plan)
    if isinstance(document, dict):
        roots: list[Any] = [document]
    elif isinstance(document, list):
        roots = list(document)
    else:
        raise SqlScopeError("执行计划必须是 JSON 对象或数组")
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        node_type = str(node.get("Node Type") or "").strip()
        if node_type:
            found.add(node_type)
        for value in node.values():
            if isinstance(value, (dict, list)):
                walk(value)

    for root in roots:
        walk(root)
    if not found:
        raise SqlScopeError("执行计划缺少 Node Type，无法确认计划形状")
    return found


def unsupported_plan_nodes(
        plan: Any,
        forbidden: Iterable[str] = ROW_FILTER_UNSUPPORTED_NODES) -> list[str]:
    """Return node types that are incompatible with a result-level row filter."""
    tokens = tuple(str(token).strip().lower() for token in forbidden
                   if str(token).strip())
    return [node_type for node_type in sorted(node_types_from_plan(plan))
            if any(token in node_type.lower() for token in tokens)]

