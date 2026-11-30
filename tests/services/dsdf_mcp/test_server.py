"""DSDF MCP policy/JDBC boundary tests; no live database required."""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
APP = REPO / "tools" / "dsdf-mcp"
sys.path.insert(0, str(APP))

import context as caller_context  # noqa: E402
import jdbc  # noqa: E402
import server  # noqa: E402
import ticket as ticket_mod  # noqa: E402

SERVICE = {"service_id": "dsdf", "service_name": "DSDF DWS",
           "database_type": "postgresql", "scope": "read-only"}
BASE_POLICY = {
    "version": 3,
    "default_schema": "diag",
    "allow": ["diag.*", "analytics.fact_sales"],
    "deny": ["diag.secret"],
    "limits": {"max_rows": 200, "max_rows_hard": 500, "statement_timeout_ms": 9000},
    "sql": {"deny_schemas": ["pg_catalog", "information_schema", "public"]},
}
SEARCH_PATH = ("diag", "analytics")
CONTEXT_SECRET = "context-secret-for-tests"
TICKET_SECRET = "ticket-secret-for-tests"
API_KEY = "service-key-for-tests"
# Phase II-A: caller context and service credential travel as tool arguments.
CONTEXT_ARGUMENTS = {"api_key", "tenant_id", "user_id", "session_id", "agent_id"}
SUBJECT = caller_context.ContextSubject(tenant_id="tenant-a", user_id="user-1",
                                        session_id="session-1", agent_id="agent-1")
# Dynamic policy used by the ticket tests: reaches a table the fixed policy denies
# (public is in the fixed policy's deny_schemas) and uses different limits.
DYNAMIC_POLICY = {
    "default_schema": "public",
    "allow": ["public.custom_agents"],
    "deny": [],
    "limits": {"max_rows": 50, "max_rows_hard": 200, "statement_timeout_ms": 7000},
    "sql": {"deny_schemas": ["pg_catalog", "information_schema"],
            "deny_functions": [], "allow_functions": ["jsonb_array_elements"]},
}


def _write_policy(tmp_path, **overrides):
    data = json.loads(json.dumps(BASE_POLICY))
    data.update(overrides)
    path = tmp_path / "dsdf-mcp-policy.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _dynamic_entries(**overrides):
    entry = {"id": "dyn_public_agents", "version": 1, "description": "临时只读",
             "enabled": True, "ttl_seconds": 600,
             "subjects": {"agent_ids": ["agent-1"]},
             "policy": json.loads(json.dumps(DYNAMIC_POLICY))}
    entry.update(overrides)
    return {"policies": [entry]}


def _write_dynamic(tmp_path, entries=None, name="dynamic-policies.json"):
    path = tmp_path / name
    path.write_text(json.dumps(entries if entries is not None
                               else _dynamic_entries()), encoding="utf-8")
    return path


def _tool(name, *args, **kwargs):
    """Call one tool like a real caller: the API key is always presented.

    Phase II-A accepts ``api_key`` as a tool argument; when ``DSDF_API_KEY`` is
    unset the value is ignored, so this helper is safe for Phase I tests too.
    """
    kwargs.setdefault("api_key", API_KEY)
    return getattr(server, name)(*args, **kwargs)


def _enable_phase2(monkeypatch, tmp_path, entries=None, max_ttl=900,
                   context_secret=CONTEXT_SECRET):
    """API key + secrets + one dynamic policy file, via the real env path."""
    monkeypatch.setenv("DSDF_API_KEY", API_KEY)
    monkeypatch.setenv("DSDF_CONTEXT_SECRET", context_secret)
    monkeypatch.setenv("DSDF_TICKET_SECRET", TICKET_SECRET)
    monkeypatch.setenv("DSDF_TICKET_MAX_TTL", str(max_ttl))
    server.configure_security()
    return server.configure_dynamic_policies(_write_dynamic(tmp_path, entries))


def _issue(subject=SUBJECT, policy_id="dyn_public_agents"):
    return _tool("request_scope_ticket", policy_id, "需要临时只读", context=subject)


@pytest.fixture(autouse=True)
def active_policy(tmp_path, monkeypatch):
    # Phase I defaults: no API key, no secrets, no dynamic policies.
    for key in ("DSDF_API_KEY", "DSDF_CONTEXT_SECRET", "DSDF_TICKET_SECRET",
                "DSDF_TICKET_MAX_TTL"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("DSDF_DYNAMIC_POLICIES",
                       str(tmp_path / "missing-dynamic-policies.json"))
    server.configure_policy(_write_policy(tmp_path))
    server.configure_security()
    server.configure_dynamic_policies()
    yield server.POLICY
    server.set_policy(None)
    server.configure_security({"DSDF_API_KEY": "", "DSDF_CONTEXT_SECRET": "",
                               "DSDF_TICKET_SECRET": "", "DSDF_TICKET_MAX_TTL": ""})
    server.configure_dynamic_policies("")


def _plan(*relations):
    return {"Plan": {"Node Type": "Append", "Plans": [
        {"Node Type": "Seq Scan", "Schema": schema, "Relation Name": table}
        for schema, table in relations]}}


def _explain_stub(mapping):
    """Fake jdbc.explain: SQL substring -> relations reported by the plan."""
    def fake(sql, search_path=None, statement_timeout_ms=None):
        relations = []
        for needle, found in mapping.items():
            if needle.lower() in str(sql).lower():
                relations.extend(found)
        return _plan(*relations)
    return fake


def _recording_query(rows):
    calls = []

    def fake(sql, params=(), **kwargs):
        calls.append({"sql": sql, "params": params, "kwargs": kwargs})
        return [dict(row) for row in rows]

    return calls, fake



def _configure(monkeypatch, tmp_path):
    jar = tmp_path / "postgresql-42.5.1.jar"
    jar.write_bytes(b"test jar")
    values = {
        "DSDF_DB_HOST": "dws.example",
        "DSDF_DB_PORT": "5544",
        "DSDF_DB_NAME": "warehouse",
        "DSDF_DB_USER": "reader",
        "DSDF_DB_PASSWORD": "test-secret",
        "DSDF_JDBC_DRIVER": "org.postgresql.Driver",
        "DSDF_JDBC_JAR": str(jar),
        "DSDF_SERVICE_ID": "dsdf",
        "DSDF_SERVICE_NAME": "DSDF DWS",
        "DSDF_SERVICE_SCOPE": "read-only",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return jar


def _legacy_tools():
    path = REPO / "tools" / "agent-diag" / "server.py"
    spec = importlib.util.spec_from_file_location("legacy_analytics_sql", path)
    assert spec and spec.loader
    legacy = importlib.util.module_from_spec(spec)
    core = str(REPO / "tools" / "ke-core")
    sys.path.insert(0, core)
    try:
        spec.loader.exec_module(legacy)
    finally:
        sys.path.remove(core)
    return legacy.TOOLS


def test_tool_contracts_match_analytics_sql():
    """前三个工具的名称/inputSchema 必须与旧 analytics_sql 兼容（前端工具名不变），
    只允许新增 Phase II 的可选参数；第 4 个 request_scope_ticket 是 Phase II 新增工具。
    description 允许不同：DSDF 已被策略驱动，不再写死 analytics/diag 口径。"""
    legacy = _legacy_tools()
    names = [tool["name"] for tool in server.TOOLS]
    assert names[:len(legacy)] == [tool["name"] for tool in legacy]
    assert names[len(legacy):] == ["request_scope_ticket"]
    for tool, old in zip(server.TOOLS, legacy):
        new_schema, old_schema = tool["inputSchema"], old["inputSchema"]
        assert new_schema["type"] == old_schema["type"]
        assert new_schema.get("required", []) == old_schema.get("required", [])
        for name, spec in old_schema.get("properties", {}).items():
            assert new_schema["properties"][name] == spec
        extra = set(new_schema["properties"]) - set(old_schema["properties"])
        assert extra <= CONTEXT_ARGUMENTS | {"ticket", "limit", "offset"}
    for tool in server.TOOLS:
        assert tool["description"].strip(), f"{tool['name']} 缺少 description"
        properties = set(tool["inputSchema"]["properties"])
        # Phase II-A: every tool takes the caller context as arguments.
        assert CONTEXT_ARGUMENTS <= properties, tool["name"]
        if tool["name"] == "request_scope_ticket":
            assert "ticket" not in properties
        else:
            assert "ticket" in properties


def test_list_tables_uses_independent_service_metadata(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    calls, fake_query = _recording_query([
        {"schema_name": "analytics", "table_name": "fact_sales", "table_type": "BASE TABLE"},
        {"schema_name": "diag", "table_name": "events", "table_type": "VIEW"},
    ])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = _tool("list_tables", keyword="FACT", service_id="dsdf")

    assert result["ok"] is True
    assert result["tables"] == [{"schema_name": "analytics", "table_name": "fact_sales",
                                 "table_type": "BASE TABLE"}]
    assert result["count"] == 1
    assert result["limit"] == 500
    assert result["offset"] == 0
    assert result["truncated"] is False
    assert calls[0]["params"] == ("analytics", "fact_sales", "diag", "diag", "secret",
                                  "%fact%", "%fact%", 501, 0)
    assert calls[0]["kwargs"]["statement_timeout_ms"] == 9000
    assert "table_name IN" in calls[0]["sql"]
    assert "table_schema IN" not in calls[0]["sql"]
    assert "LIMIT ? OFFSET ?" in calls[0]["sql"]
    with pytest.raises(ValueError, match="没有可用"):
        _tool("list_tables", service_id="unknown")


def test_list_tables_only_returns_policy_tables(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    _, fake_query = _recording_query([
        {"schema_name": "analytics", "table_name": "fact_sales", "table_type": "BASE TABLE"},
        {"schema_name": "analytics", "table_name": "dim_customer", "table_type": "BASE TABLE"},
        {"schema_name": "diag", "table_name": "events", "table_type": "VIEW"},
        {"schema_name": "diag", "table_name": "secret", "table_type": "BASE TABLE"},
        {"schema_name": "public", "table_name": "users", "table_type": "BASE TABLE"},
    ])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = _tool("list_tables", )

    assert [(row["schema_name"], row["table_name"]) for row in result["tables"]] == [
        ("analytics", "fact_sales"), ("diag", "events")]
    assert result["count"] == 2



def test_list_tables_paginates_and_filters_exact_tables(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    calls, fake_query = _recording_query([
        {"schema_name": "diag", "table_name": "events", "table_type": "VIEW"},
        {"schema_name": "diag", "table_name": "agent_turn_fact", "table_type": "BASE TABLE"},
        {"schema_name": "diag", "table_name": "tool_dimension", "table_type": "BASE TABLE"},
    ])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = _tool("list_tables", limit=2, offset=1)

    assert [row["table_name"] for row in result["tables"]] == [
        "events", "agent_turn_fact"]
    assert result["count"] == 2
    assert result["limit"] == 2
    assert result["offset"] == 1
    assert result["truncated"] is True
    assert result["next_offset"] == 3
    assert "table_name IN" in calls[0]["sql"]
    assert "table_schema IN" not in calls[0]["sql"]
    assert calls[0]["params"][-2:] == (3, 1)
    assert calls[0]["kwargs"]["statement_timeout_ms"] == 9000


def test_list_tables_caps_page_size(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    calls, fake_query = _recording_query([
        {"schema_name": "diag", "table_name": "events", "table_type": "VIEW"},
    ])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = _tool("list_tables", limit=99999)

    assert result["limit"] == 2000
    assert calls[0]["params"][-2:] == (2001, 0)


def test_describe_table_lowercases_names_and_returns_comments(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    calls = []

    def fake_query(sql, params=(), **kwargs):
        calls.append((sql, params, kwargs))
        if "information_schema.columns" in sql:
            return [{"column_name": "agent_id", "data_type": "character varying",
                     "is_nullable": "NO", "ordinal_position": "1",
                     "comment": "智能体标识"}]
        return [{"table_comment": "自定义智能体表"}]

    monkeypatch.setattr(server.jdbc, "query", fake_query)
    result = _tool("describe_table", "FACT_SALES", "ANALYTICS")

    assert calls[0][1] == ("analytics", "fact_sales")
    assert result["schema"] == "analytics"
    assert result["table"] == "fact_sales"
    assert result["table_comment"] == "自定义智能体表"
    assert result["columns"][0]["comment"] == "智能体标识"
    assert "pg_description" in calls[0][0]
    assert calls[0][2]["statement_timeout_ms"] == 9000


def test_describe_table_uses_bound_parameters(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    calls = []

    def fake_query(sql, params=(), **kwargs):
        calls.append((sql, params))
        return [{"column_name": "id", "data_type": "integer",
                 "is_nullable": "NO", "ordinal_position": "1"}]

    monkeypatch.setattr(server.jdbc, "query", fake_query)
    result = _tool("describe_table", "fact_sales", "analytics")

    column_calls = [call for call in calls if "information_schema.columns" in call[0]]
    assert column_calls[0][1] == ("analytics", "fact_sales")
    assert result["count"] == 1
    assert result["columns"][0]["column_name"] == "id"
    assert result["table_comment"] == ""
    _tool("describe_table", "events")
    column_calls = [call for call in calls if "information_schema.columns" in call[0]]
    assert column_calls[1][1] == ("diag", "events")
    with pytest.raises(ValueError, match="简单标识符"):
        _tool("describe_table", "orders;drop")


def test_describe_table_rejects_out_of_scope_uniformly(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("越权时不得查询 information_schema"))

    for schema, table in (("analytics", "dim_customer"), ("public", "users"),
                          ("diag", "secret"), ("pg_catalog", "pg_class")):
        with pytest.raises(ValueError) as err:
            _tool("describe_table", table, schema)
        assert str(err.value) == "TABLE_OUT_OF_SCOPE"
    with pytest.raises(ValueError) as err:
        _tool("describe_table", "secret")
    assert str(err.value) == "TABLE_OUT_OF_SCOPE"



def test_run_select_preserves_limits_and_rejects_writes(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "explain", _explain_stub({
        "fact_sales": [("analytics", "fact_sales")],
        "information_schema": [("information_schema", "tables")],
    }))
    calls, fake_query = _recording_query([{"n": str(index)} for index in range(4)])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = _tool("run_select", "SELECT n FROM analytics.fact_sales;", max_rows=3)

    assert "LIMIT 4" in calls[0]["sql"]
    assert calls[0]["kwargs"] == {"search_path": SEARCH_PATH, "statement_timeout_ms": 9000}
    assert result["row_count"] == 3
    assert result["truncated"] is True
    assert result["max_rows"] == 3
    assert [row["n"] for row in result["rows"]] == ["0", "1", "2"]
    for sql in ("DELETE FROM analytics.fact_sales", "SELECT 1; SELECT 2",
                "SELECT * FROM information_schema.tables"):
        with pytest.raises(ValueError):
            _tool("run_select", sql)
    assert len(calls) == 1



def test_run_select_checks_every_relation_in_the_plan(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    cases = {
        "SELECT * FROM diag.events a JOIN analytics.dim_customer b ON true":
            (_plan(("diag", "events"), ("analytics", "dim_customer")),
             "TABLE_OUT_OF_SCOPE: analytics.dim_customer"),
        "WITH x AS (SELECT * FROM analytics.dim_customer) SELECT * FROM x":
            (_plan(("analytics", "dim_customer")),
             "TABLE_OUT_OF_SCOPE: analytics.dim_customer"),
        "SELECT * FROM diag.events UNION ALL SELECT * FROM public.users":
            (_plan(("diag", "events"), ("public", "users")),
             "TABLE_OUT_OF_SCOPE: public.users"),
        "WITH x AS (SELECT * FROM analytics.fact_sales) SELECT * FROM x":
            (_plan(("analytics", "fact_sales")), None),
    }
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: cases[sql][0])
    executed = []
    monkeypatch.setattr(server.jdbc, "query",
                        lambda sql, params=(), **kwargs: executed.append(sql) or [{"n": "1"}])

    for sql, (_plan_value, expected) in cases.items():
        if expected is None:
            assert _tool("run_select", sql)["ok"] is True
            continue
        with pytest.raises(ValueError) as err:
            _tool("run_select", sql)
        assert str(err.value) == expected
    assert len(executed) == 1


def test_run_select_rejects_catalog_and_denied_schemas(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("越权时不得执行 SQL"))
    for sql, plan in (
        ("SELECT * FROM pg_tables", _plan(("pg_catalog", "pg_tables"))),
        ('SELECT * FROM "pg_catalog"."pg_class"', _plan(("pg_catalog", "pg_class"))),
    ):
        monkeypatch.setattr(server.jdbc, "explain", lambda text, _p=plan, **kwargs: _p)
        with pytest.raises(ValueError, match="TABLE_OUT_OF_SCOPE: pg_catalog"):
            _tool("run_select", sql)


def test_run_select_rejects_function_scan(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    plan = {"Plan": {"Node Type": "Function Scan",
                     "Function Scan": {"Function Name": "generate_series"},
                     "Alias": "generate_series"}}
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: plan)
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("函数扫描不得执行 SQL"))

    with pytest.raises(ValueError, match="^SQL_FUNCTION_SCAN_NOT_ALLOWED$"):
        _tool("run_select", "SELECT * FROM generate_series(1, 10)")


def test_run_select_rejects_dangerous_functions(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    for sql in ("SELECT pg_sleep(1)",
                "SELECT pg_read_file('/etc/passwd')",
                "SELECT set_config('x', 'y', false)"):
        with pytest.raises(ValueError, match="^SQL_FUNCTION_NOT_ALLOWED"):
            _tool("run_select", sql)


def test_run_select_allows_builtin_srf(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    plan = {"Plan": {"Node Type": "Nested Loop", "Plans": [
        {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"},
        {"Node Type": "Function Scan", "Schema": "pg_catalog",
         "Function Name": "jsonb_array_elements"},
    ]}}
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: plan)
    calls, fake_query = _recording_query([])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = _tool("run_select",
        "SELECT * FROM diag.events, jsonb_array_elements('[1]'::jsonb)")

    assert result["ok"] is True
    assert result["row_count"] == 0


def test_run_select_denies_view_base_outside_policy(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    plan = {"Plan": {"Node Type": "Nested Loop", "Plans": [
        {"Node Type": "Seq Scan", "Schema": "public", "Relation Name": "messages"},
        {"Node Type": "Function Scan", "Schema": "pg_catalog",
         "Function Name": "jsonb_array_elements"},
    ]}}
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: plan)

    with pytest.raises(ValueError, match="TABLE_OUT_OF_SCOPE: public.messages"):
        _tool("run_select", "SELECT * FROM diag.agent_tool_call_fact")


def test_run_select_fails_closed_when_scan_has_no_relation(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: {"Plan": {"Node Type": "Seq Scan"}})
    with pytest.raises(ValueError, match="SQL_SCOPE_UNPARSABLE"):
        _tool("run_select", "SELECT * FROM diag.events")


def test_run_select_fails_closed_when_plan_is_unreadable(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: {
        "Plan": {"Node Type": "Seq Scan", "Relation Name": "events"}})
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("计划不可读时不得执行 SQL"))

    with pytest.raises(ValueError, match="SQL_SCOPE_UNPARSABLE"):
        _tool("run_select", "SELECT * FROM diag.events")


def test_run_select_caps_rows_by_policy_limits(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    calls, fake_query = _recording_query([{"n": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    assert _tool("run_select", "SELECT * FROM diag.events", max_rows=100000)["max_rows"] == 500
    assert "LIMIT 501" in calls[0]["sql"]
    assert _tool("run_select", "SELECT * FROM diag.events")["max_rows"] == 200
    assert "LIMIT 201" in calls[1]["sql"]


def test_run_select_requires_the_row_filter_predicate_in_the_query(monkeypatch, tmp_path):
    """Phase II-B: row filters are required predicates, not a result WHERE."""
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "is_pending = false"},
        {"table": "diag.events", "where": "tenant_id = 7"},
    ]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("缺谓词时不得执行 SQL"))

    with pytest.raises(ValueError) as err:
        _tool("run_select", "SELECT * FROM diag.events", max_rows=10)
    message = str(err.value)
    assert message.startswith("ROW_FILTER_NOT_SATISFIED: ")
    assert "diag.events requires is_pending = false" in message
    assert "diag.events requires tenant_id = 7" in message


def test_run_select_runs_the_user_sql_once_the_predicate_is_present(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "is_pending = false"},
        {"table": "diag.events", "where": "tenant_id = 7"},
    ]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    calls, fake_query = _recording_query([{"n": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    sql = "SELECT * FROM diag.events WHERE tenant_id = 7 AND is_pending = false"
    result = _tool("run_select", sql, max_rows=10)

    # The user result is never wrapped in a policy WHERE any more.
    assert calls[0]["sql"] == "SELECT * FROM (\n%s\n) AS _analytics_q LIMIT 11" % sql
    assert "_dsdf_policy_q" not in calls[0]["sql"]
    assert result["row_filter_count"] == 2
    assert result["row_count"] == 1


def test_run_select_row_filter_allows_aggregate_group_distinct_limit(monkeypatch, tmp_path):
    """Aggregate/GROUP BY/DISTINCT/LIMIT are fine when the predicate is present."""
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "is_pending = false"}]))
    plan = {"Plan": {"Node Type": "HashAggregate", "Plans": [
        {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"}]}}
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: plan)
    calls, fake_query = _recording_query([{"n": "3"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    for sql in ("SELECT count(*) FROM diag.events WHERE is_pending = false",
                "SELECT nature_code, count(*) FROM diag.events "
                "WHERE is_pending = false GROUP BY nature_code",
                "SELECT DISTINCT nature_code FROM diag.events "
                "WHERE is_pending = false LIMIT 5"):
        assert _tool("run_select", sql)["row_count"] == 1
    assert len(calls) == 3


def test_run_select_without_matching_row_filter_keeps_plain_wrapper(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "analytics.fact_sales", "where": "region = 'eu'"}]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    calls, fake_query = _recording_query([])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = _tool("run_select", "SELECT * FROM diag.events")

    assert "_dsdf_policy_q" not in calls[0]["sql"]
    assert "WHERE" not in calls[0]["sql"]
    assert calls[0]["sql"].endswith("LIMIT 201")
    assert result["row_filter_count"] == 0


def test_run_select_checks_each_alias_and_accepts_join_propagation(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.events", "where": "tenant_id = 7"}]))
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: _plan(
        ("diag", "events"), ("diag", "alerts")))
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("缺谓词时不得执行 SQL"))

    with pytest.raises(ValueError) as err:
        _tool("run_select", "SELECT * FROM diag.events e JOIN diag.events e2 "
                            "ON e.id = e2.id WHERE e.tenant_id = 7")
    assert "[e2] requires tenant_id = 7" in str(err.value)

    calls, fake_query = _recording_query([{"id": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)
    _tool("run_select", "SELECT * FROM diag.events e JOIN diag.events e2 "
                        "ON e.id = e2.id AND e2.tenant_id = 7 "
                        "WHERE e.tenant_id = 7")
    _tool("run_select", "SELECT * FROM diag.events e JOIN diag.events e2 "
                        "ON e.tenant_id = e2.tenant_id WHERE e.tenant_id = 7")
    assert len(calls) == 2


def test_run_select_requires_filters_inside_subqueries_and_ctes(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.events", "where": "tenant_id = 7"}]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("缺谓词时不得执行 SQL"))

    for sql in ("SELECT * FROM (SELECT * FROM diag.events) s",
                "WITH c AS (SELECT * FROM diag.events) SELECT * FROM c"):
        with pytest.raises(ValueError, match="ROW_FILTER_NOT_SATISFIED"):
            _tool("run_select", sql)

    calls, fake_query = _recording_query([{"n": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)
    for sql in ("SELECT * FROM (SELECT * FROM diag.events WHERE tenant_id = 7) s",
                "WITH c AS (SELECT * FROM diag.events WHERE tenant_id = 7) "
                "SELECT count(*) FROM c"):
        _tool("run_select", sql)
    assert len(calls) == 2


def test_run_select_refuses_filters_it_cannot_verify(monkeypatch, tmp_path):
    """A filtered relation the planner reaches without a query occurrence."""
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.events", "where": "tenant_id = 7"}]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("无法校验时不得执行 SQL"))

    with pytest.raises(ValueError) as err:
        _tool("run_select", "SELECT * FROM diag.events_v")
    assert "diag.events requires tenant_id = 7" in str(err.value)


def test_run_select_rejects_unsupported_row_filter_predicates(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "amount > 10"}]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("不支持的谓词不得执行 SQL"))

    with pytest.raises(ValueError) as err:
        _tool("run_select", "SELECT * FROM diag.events WHERE amount > 10")
    assert str(err.value).startswith("ROW_FILTER_INVALID: ")


def test_run_select_resolves_the_tenant_id_placeholder_from_arguments(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.events", "where": "tenant_id = :tenant_id"}]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("缺 tenant 时不得执行 SQL"))
    subject = {"tenant_id": "7", "user_id": "u", "session_id": "s"}

    with pytest.raises(ValueError, match="ROW_FILTER_INVALID"):
        _tool("run_select", "SELECT * FROM diag.events WHERE tenant_id = 7")
    with pytest.raises(ValueError, match="requires tenant_id = :tenant_id"):
        _tool("run_select", "SELECT * FROM diag.events WHERE tenant_id = 8",
              context=subject)

    calls, fake_query = _recording_query([])
    monkeypatch.setattr(server.jdbc, "query", fake_query)
    _tool("run_select", "SELECT * FROM diag.events WHERE tenant_id = 7",
          context=subject)
    assert len(calls) == 1



def test_tools_refuse_to_run_without_a_policy(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.set_policy(None)
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("无策略时不得查询数据库"))

    for tool in (lambda: _tool("list_tables", ),
                 lambda: _tool("describe_table", "events"),
                 lambda: _tool("run_select", "SELECT 1")):
        with pytest.raises(ValueError, match="POLICY_NOT_CONFIGURED"):
            tool()


def test_policy_decision_is_logged_without_sql(monkeypatch, tmp_path, caplog):
    _configure(monkeypatch, tmp_path)
    caplog.set_level(logging.INFO, logger=server.SERVER_NAME)
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("analytics", "dim_customer")))
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("越权时不得执行 SQL"))

    with pytest.raises(ValueError):
        _tool("run_select", "SELECT * FROM analytics.dim_customer WHERE token = 'abc'")

    records = [json.loads(record.getMessage()) for record in caplog.records
               if record.name == server.SERVER_NAME]
    assert records[-1] == {"event": "policy_decision", "tool": "run_select",
                           "decision": "deny", "reason": "table_out_of_scope",
                           "tables": ["analytics.dim_customer"], "policy_version": 3,
                           "policy_source": "fixed"}
    assert "token" not in caplog.text


def test_row_filter_decisions_log_counts_but_not_predicates(monkeypatch, tmp_path, caplog):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "tenant_code = 'secret-co'"}]))
    caplog.set_level(logging.INFO, logger=server.SERVER_NAME)

    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("缺谓词时不得执行 SQL"))
    with pytest.raises(ValueError, match="ROW_FILTER_NOT_SATISFIED"):
        _tool("run_select", "SELECT * FROM diag.events")

    records = [json.loads(record.getMessage()) for record in caplog.records
               if record.name == server.SERVER_NAME]
    assert records[-1] == {"event": "policy_decision", "tool": "run_select",
                           "decision": "deny",
                           "reason": "row_filter_not_satisfied",
                           "tables": ["diag.events"], "policy_version": 3,
                           "policy_source": "fixed",
                           "row_filter_count": 1}
    assert "tenant_code" not in caplog.text
    assert "secret-co" not in caplog.text

    calls, fake_query = _recording_query([{"id": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)
    assert _tool("run_select", "SELECT * FROM diag.events "
                               "WHERE tenant_code = 'secret-co'")["row_filter_count"] == 1
    records = [json.loads(record.getMessage()) for record in caplog.records
               if record.name == server.SERVER_NAME]
    assert records[-1] == {"event": "policy_decision", "tool": "run_select",
                           "decision": "allow", "reason": "in_scope",
                           "tables": ["diag.events"], "policy_version": 3,
                           "policy_source": "fixed",
                           "row_filter_count": 1}
    assert "tenant_code" not in caplog.text
    assert "secret-co" not in caplog.text


def test_tool_call_logging_has_no_sql_or_arguments(monkeypatch, tmp_path, caplog):
    _configure(monkeypatch, tmp_path)
    caplog.set_level(logging.INFO, logger=server.SERVER_NAME)
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    monkeypatch.setattr(server.jdbc, "query", lambda sql, params=(), **kwargs: [])

    server.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "run_select",
                                  "arguments": {"sql": "SELECT token FROM diag.events"}}})
    records = [json.loads(record.getMessage()) for record in caplog.records
               if record.name == server.SERVER_NAME]
    assert records[-1]["event"] == "tool_call"
    assert records[-1]["tool"] == "run_select"
    assert records[-1]["is_error"] is False
    assert isinstance(records[-1]["duration_ms"], int)
    assert records[-1]["policy_version"] == 3

    server.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                       "params": {"name": "no_such_tool", "arguments": {}}})
    records = [json.loads(record.getMessage()) for record in caplog.records
               if record.name == server.SERVER_NAME]
    assert records[-1] == {"event": "tool_call", "tool": "no_such_tool",
                           "is_error": True, "duration_ms": records[-1]["duration_ms"],
                           "policy_version": 3}
    assert "token" not in caplog.text
    assert "SELECT" not in caplog.text



def test_jdbc_query_uses_configured_driver_and_read_only_transaction(monkeypatch, tmp_path):
    jar = _configure(monkeypatch, tmp_path)
    events = []

    class JdbcConnection:
        def setReadOnly(self, enabled):
            events.append(("read_only", enabled))

        def setAutoCommit(self, enabled):
            events.append(("auto_commit", enabled))

    class Cursor:
        description = None

        def execute(self, sql, params=()):
            events.append(("execute", sql, params))
            if sql == "SELECT item FROM t":
                self.description = [("item",)]

        def fetchall(self):
            return [(1,), (None,), (True,)]

        def close(self):
            events.append(("cursor_close",))

    class Connection:
        jconn = JdbcConnection()

        def cursor(self):
            return Cursor()

        def rollback(self):
            events.append(("rollback",))

        def close(self):
            events.append(("connection_close",))

    def connector(driver, url, credentials, jars):
        events.append(("connect", driver, url, credentials, jars))
        return Connection()

    rows = jdbc.query("SELECT item FROM t", connector=connector)

    assert events[0] == ("connect", "org.postgresql.Driver",
                         "jdbc:postgresql://dws.example:5544/warehouse",
                         ["reader", "test-secret"], [str(jar)])
    assert events[1:3] == [("read_only", True), ("auto_commit", False)]
    assert events[3] == ("execute", "SET TRANSACTION READ ONLY", ())
    assert events[4] == ("execute", "SELECT item FROM t", ())
    assert rows == [{"item": "1"}, {"item": ""}, {"item": "t"}]
    assert events[-3:] == [("cursor_close",), ("rollback",), ("connection_close",)]


def test_jdbc_connections_are_created_one_at_a_time(monkeypatch, tmp_path):
    """JPype's lazy JVM start is not thread safe; connection creation is serial."""
    _configure(monkeypatch, tmp_path)
    state = {"active": 0, "peak": 0}
    guard = threading.Lock()
    base = _connector([], [(1,)])

    def slow_connector(*args, **kwargs):
        with guard:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.05)
        with guard:
            state["active"] -= 1
        return base(*args, **kwargs)

    threads = [threading.Thread(target=jdbc.query, args=("SELECT 1",),
                                kwargs={"connector": slow_connector})
               for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert state["peak"] == 1


def test_jdbc_configuration_requires_credentials_and_jar(monkeypatch):
    monkeypatch.delenv("DSDF_DB_HOST", raising=False)
    monkeypatch.delenv("DSDF_DB_NAME", raising=False)
    monkeypatch.delenv("DSDF_DB_USER", raising=False)
    monkeypatch.delenv("DSDF_DB_PASSWORD", raising=False)
    monkeypatch.delenv("DSDF_JDBC_JAR", raising=False)
    with pytest.raises(ValueError, match="缺少 DSDF JDBC 配置"):
        jdbc.validate_config(jdbc.load_config())


def _connector(events, rows, description=("n",)):
    """Minimal JayDeBeApi stand-in that records every executed statement."""

    class Cursor:
        def __init__(self):
            self.description = None

        def execute(self, sql, params=()):
            events.append((sql, params))
            if sql.startswith(("SELECT", "EXPLAIN")):
                self.description = [description]

        def fetchall(self):
            return rows

        def close(self):
            events.append(("cursor_close",))

    class Connection:
        jconn = None

        def cursor(self):
            return Cursor()

        def rollback(self):
            events.append(("rollback",))

        def close(self):
            events.append(("connection_close",))

    return lambda *a, **k: Connection()


def test_jdbc_query_applies_search_path_and_statement_timeout(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    events = []
    rows = jdbc.query("SELECT 1", connector=_connector(events, [(1,)]),
                      search_path=("diag", 'we"ird'), statement_timeout_ms=1500)

    assert rows == [{"n": "1"}]
    executed = [entry[0] for entry in events if len(entry) == 2]
    assert executed == ["SET TRANSACTION READ ONLY",
                        'SET LOCAL search_path TO "diag", "we""ird"',
                        "SET LOCAL statement_timeout = 1500",
                        "SELECT 1"]
    assert events[-2:] == [("rollback",), ("connection_close",)]



def test_jdbc_explain_returns_parsed_plan(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    events = []
    plan = [{"Plan": {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"}}]
    parsed = jdbc.explain("SELECT * FROM diag.events", search_path=("diag",),
                          statement_timeout_ms=1000,
                          connector=_connector(events, [(json.dumps(plan),)], "QUERY PLAN"))

    assert parsed == plan
    assert events[1] == ('SET LOCAL search_path TO "diag"', ())
    assert events[3][0] == "EXPLAIN (VERBOSE, FORMAT JSON) SELECT * FROM diag.events"


def test_jdbc_explain_errors_do_not_leak_the_password(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)

    def broken(*args, **kwargs):
        raise RuntimeError("login failed for test-secret")

    with pytest.raises(ValueError) as err:
        jdbc.explain("SELECT 1", connector=broken)
    assert "test-secret" not in str(err.value)
    assert "EXPLAIN 执行失败" in str(err.value)

    events = []
    with pytest.raises(ValueError, match="不是合法 JSON"):
        jdbc.explain("SELECT 1", connector=_connector(events, [("not-json",)]))



def _serve():
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever)
    thread.start()
    return httpd, thread, "http://127.0.0.1:%d" % httpd.server_address[1]


def _post(base, body, headers=None):
    request = urllib.request.Request(
        base + "/mcp", data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    with urllib.request.urlopen(request, timeout=3) as response:
        return response.status, json.loads(response.read())


def _post_error(base, body, headers=None):
    with pytest.raises(urllib.error.HTTPError) as err:
        _post(base, body, headers)
    return err.value.code, json.loads(err.value.read())


def _stop(httpd, thread):
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=3)


def _call(base, name, arguments, headers=None):
    status, payload = _post(base, {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                   "params": {"name": name, "arguments": arguments}},
                            headers)
    assert status == 200
    return payload["result"]["isError"], json.loads(payload["result"]["content"][0]["text"])


def test_http_mcp_health_tools_and_call(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "query", lambda sql, params=(), **kwargs: [
        {"schema_name": "analytics", "table_name": "fact_sales", "table_type": "BASE TABLE"},
    ])
    httpd, thread, base = _serve()
    try:
        with urllib.request.urlopen(base + "/health", timeout=3) as response:
            health = json.loads(response.read())
            assert health["server"] == "dsdf-mcp"
            assert health["policy_version"] == 3
            assert health["policy_file"].endswith("dsdf-mcp-policy.json")
            assert health["tools"] == 4
            # No secrets are exposed; Phase I defaults keep everything optional.
            assert health["api_key_required"] is False
            assert health["dynamic_policy_count"] == 0
            assert health["ticket_enabled"] is False
            assert health["context_header_enabled"] is False
            assert not any("secret" in key for key in health)

        status, listed = _post(base, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert status == 200
        assert [tool["name"] for tool in listed["result"]["tools"]] == [
            "list_tables", "describe_table", "run_select", "request_scope_ticket"]

        err, payload = _call(base, "list_tables", {})
        assert err is False
        assert payload["ok"] is True
        assert payload["count"] == 1
    finally:
        _stop(httpd, thread)


def test_http_api_key_is_enforced_when_configured(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "query", lambda sql, params=(), **kwargs: [
        {"schema_name": "analytics", "table_name": "fact_sales", "table_type": "BASE TABLE"},
    ])
    _enable_phase2(monkeypatch, tmp_path)
    httpd, thread, base = _serve()
    try:
        code, body = _post_error(base, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert code == 401 and body["error"] == "API_KEY_INVALID"
        code, body = _post_error(base, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 {"X-DSDF-API-Key": "wrong"})
        assert code == 401 and body["error"] == "API_KEY_INVALID"

        status, listed = _post(base, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                               {"X-DSDF-API-Key": API_KEY})
        assert status == 200
        assert len(listed["result"]["tools"]) == 4
        # Phase I path still works with the key (no context header needed).
        err, payload = _call(base, "list_tables", {}, {"X-DSDF-API-Key": API_KEY})
        assert err is False and payload["ok"] is True
    finally:
        _stop(httpd, thread)


def test_http_context_header_is_verified_when_present(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "query", lambda sql, params=(), **kwargs: [
        {"schema_name": "public", "table_name": "custom_agents", "table_type": "BASE TABLE"},
    ])
    _enable_phase2(monkeypatch, tmp_path)
    token = caller_context.sign(CONTEXT_SECRET, SUBJECT, ttl_seconds=60)
    headers = {"X-DSDF-API-Key": API_KEY, "X-Bodhi-Context": token}
    httpd, thread, base = _serve()
    try:
        code, body = _post_error(base, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 {"X-DSDF-API-Key": API_KEY,
                                  "X-Bodhi-Context": token[:-3] + "abc"})
        assert code == 401 and body["error"] == "CONTEXT_INVALID"

        err, issued = _call(base, "request_scope_ticket",
                            {"policy_id": "dyn_public_agents", "reason": "需要"},
                            headers)
        assert err is False, issued
        assert issued["policy_id"] == "dyn_public_agents"
        assert issued["scope_summary"]["allow"] == ["public.custom_agents"]
        assert "where" not in json.dumps(issued["scope_summary"])

        err, listed = _call(base, "list_tables", {"ticket": issued["ticket"]}, headers)
        assert err is False
        assert [row["table_name"] for row in listed["tables"]] == ["custom_agents"]
    finally:
        _stop(httpd, thread)


def test_http_ticket_request_without_context_is_refused(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    _enable_phase2(monkeypatch, tmp_path)
    httpd, thread, base = _serve()
    try:
        err, payload = _call(base, "request_scope_ticket",
                             {"policy_id": "dyn_public_agents"},
                             {"X-DSDF-API-Key": API_KEY})
        assert err is True
        assert payload["error"].startswith("TICKET_CONTEXT_REQUIRED")
    finally:
        _stop(httpd, thread)


def test_default_listener_uses_port_8772(monkeypatch, tmp_path):
    monkeypatch.delenv("DSDF_MCP_HOST", raising=False)
    monkeypatch.delenv("DSDF_MCP_PORT", raising=False)
    monkeypatch.setenv("DSDF_POLICY_FILE", str(_write_policy(tmp_path)))
    captured = []

    class FakeHttpServer:
        def __init__(self, address, handler):
            captured.append(address)

        def serve_forever(self):
            return None

    monkeypatch.setattr(server, "ThreadingHTTPServer", FakeHttpServer)
    assert server.main([]) == 0
    assert captured == [("0.0.0.0", 8772)]
    assert server.POLICY is not None and server.POLICY.version == 3


def test_main_refuses_to_start_without_a_usable_policy(monkeypatch):
    def must_not_listen(*args, **kwargs):
        raise AssertionError("策略不可用时不得监听端口")

    monkeypatch.setattr(server, "ThreadingHTTPServer", must_not_listen)
    monkeypatch.delenv("DSDF_POLICY_FILE", raising=False)
    assert server.main(["--policy", "/nonexistent/dsdf-policy.json"]) == 2
    assert server.main(["--policy", ""]) == 2


# -- Phase II: tickets, dynamic policies, API key ---------------------------------


def test_request_scope_ticket_validates_context_policy_and_subject(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="TICKET_DISABLED"):
        _tool("request_scope_ticket", "dyn_public_agents", context=SUBJECT)

    _enable_phase2(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="TICKET_CONTEXT_REQUIRED"):
        _tool("request_scope_ticket", "dyn_public_agents")
    with pytest.raises(ValueError, match="DYNAMIC_POLICY_NOT_FOUND"):
        _tool("request_scope_ticket", "dyn_nope", context=SUBJECT)
    other_agent = caller_context.ContextSubject(
        **dict(SUBJECT.to_mapping(), agent_id="agent-2"))
    with pytest.raises(ValueError, match="DYNAMIC_POLICY_SUBJECT_NOT_ALLOWED"):
        _tool("request_scope_ticket", "dyn_public_agents", context=other_agent)
    # A disabled policy cannot be requested either.
    server.configure_dynamic_policies(_write_dynamic(
        tmp_path, _dynamic_entries(enabled=False)))
    with pytest.raises(ValueError, match="DYNAMIC_POLICY_DISABLED"):
        _issue()


def test_request_scope_ticket_issues_a_bound_ticket_with_ttl_cap(monkeypatch, tmp_path,
                                                                caplog):
    caplog.set_level(logging.INFO, logger=server.SERVER_NAME)
    _enable_phase2(monkeypatch, tmp_path, max_ttl=120)

    result = _issue()

    assert result["ok"] is True
    assert result["policy_id"] == "dyn_public_agents"
    assert result["policy_version"] == 1
    assert result["expires_at"].endswith("Z")
    assert result["scope_summary"] == {
        "description": "临时只读", "allow": ["public.custom_agents"], "deny": [],
        "row_filter_count": 0,
        "limits": {"max_rows": 50, "max_rows_hard": 200,
                   "statement_timeout_ms": 7000}}
    claims = ticket_mod.verify(TICKET_SECRET, result["ticket"], SUBJECT)
    assert claims.expires_at - claims.issued_at == 120  # min(policy 600, max 120)
    assert claims.policy_id == "dyn_public_agents"

    records = [json.loads(record.getMessage()) for record in caplog.records
               if record.name == server.SERVER_NAME]
    issued = [record for record in records if record["event"] == "ticket_issued"]
    assert issued[-1]["jti"] == claims.jti
    assert issued[-1]["policy_id"] == "dyn_public_agents"
    assert issued[-1]["session_id"] == "session-1"
    assert result["ticket"] not in caplog.text
    assert TICKET_SECRET not in caplog.text
    assert CONTEXT_SECRET not in caplog.text


def test_ticket_switches_list_tables_and_describe_to_the_dynamic_policy(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    _enable_phase2(monkeypatch, tmp_path)
    ticket = _issue()["ticket"]
    calls, fake_query = _recording_query([
        {"schema_name": "public", "table_name": "custom_agents", "table_type": "BASE TABLE"},
        {"schema_name": "diag", "table_name": "events", "table_type": "VIEW"},
    ])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    fixed = _tool("list_tables", )
    assert [row["table_name"] for row in fixed["tables"]] == ["events"]
    dynamic = _tool("list_tables", ticket=ticket, context=SUBJECT)
    assert [row["table_name"] for row in dynamic["tables"]] == ["custom_agents"]
    assert calls[0]["params"] == ("analytics", "fact_sales", "diag", "diag",
                                  "secret", 501, 0)
    assert calls[1]["params"] == ("public", "custom_agents", 501, 0)

    columns, fake_columns = _recording_query([
        {"column_name": "id", "data_type": "text", "is_nullable": "NO",
         "ordinal_position": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_columns)
    described = _tool("describe_table", "custom_agents", ticket=ticket, context=SUBJECT)
    assert described["schema"] == "public"  # dynamic default_schema, not the fixed "diag"
    assert columns[0]["params"] == ("public", "custom_agents")
    with pytest.raises(ValueError, match="TABLE_OUT_OF_SCOPE"):
        _tool("describe_table", "custom_agents", "public")


def test_ticket_switches_run_select_limits_and_scope(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=server.SERVER_NAME)
    _configure(monkeypatch, tmp_path)
    _enable_phase2(monkeypatch, tmp_path)
    ticket = _issue()["ticket"]
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("public", "custom_agents")))
    calls, fake_query = _recording_query([{"id": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = _tool("run_select", "SELECT * FROM public.custom_agents", ticket=ticket,
                               context=SUBJECT)

    assert result["ok"] is True
    assert result["max_rows"] == 50
    assert "LIMIT 51" in calls[0]["sql"]
    assert calls[0]["kwargs"] == {"search_path": ("public",),
                                  "statement_timeout_ms": 7000}
    claims = ticket_mod.verify(TICKET_SECRET, ticket, SUBJECT)
    decisions = [json.loads(record.getMessage()) for record in caplog.records
                 if record.name == server.SERVER_NAME]
    decision = [item for item in decisions if item["event"] == "policy_decision"][-1]
    assert decision == {"event": "policy_decision", "tool": "run_select",
                        "decision": "allow", "reason": "in_scope",
                        "tables": ["public.custom_agents"], "policy_version": 1,
                        "policy_source": "ticket", "ticket_jti": claims.jti,
                        "policy_id": "dyn_public_agents"}
    assert ticket not in caplog.text

    with pytest.raises(ValueError, match="TABLE_OUT_OF_SCOPE: public.custom_agents"):
        _tool("run_select", "SELECT * FROM public.custom_agents")


@pytest.mark.parametrize("field, code", [
    ("tenant_id", "TICKET_TENANT_MISMATCH"),
    ("user_id", "TICKET_USER_MISMATCH"),
    ("session_id", "TICKET_SESSION_MISMATCH"),
    ("agent_id", "TICKET_AGENT_MISMATCH"),
])
def test_ticket_from_another_subject_is_rejected_without_fallback(monkeypatch, tmp_path,
                                                                 field, code):
    _configure(monkeypatch, tmp_path)
    _enable_phase2(monkeypatch, tmp_path)
    ticket = _issue()["ticket"]
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("绑定不符时不得查询数据库"))
    other = caller_context.ContextSubject(**dict(SUBJECT.to_mapping(), **{field: "other"}))

    with pytest.raises(ValueError, match=code):
        _tool("list_tables", ticket=ticket, context=other)
    with pytest.raises(ValueError, match="TICKET_CONTEXT_REQUIRED"):
        _tool("list_tables", ticket=ticket)


def test_expired_or_tampered_ticket_is_rejected(monkeypatch, tmp_path):
    _enable_phase2(monkeypatch, tmp_path)
    dynamic = server.DYNAMIC_REGISTRY.get("dyn_public_agents")
    expired, _ = ticket_mod.issue(TICKET_SECRET, SUBJECT, dynamic, 60,
                                  now=time.time() - 3600)
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("无效 ticket 不得查询数据库"))
    with pytest.raises(ValueError, match="TICKET_EXPIRED"):
        _tool("list_tables", ticket=expired, context=SUBJECT)

    ticket = _issue()["ticket"]
    with pytest.raises(ValueError, match="TICKET_INVALID"):
        _tool("list_tables", ticket=ticket[:-2] + "AA", context=SUBJECT)
    with pytest.raises(ValueError, match="TICKET_INVALID"):
        _tool("list_tables", ticket="not-a-ticket", context=SUBJECT)


def test_dynamic_policy_outer_version_is_used_for_audit(monkeypatch, tmp_path):
    _enable_phase2(monkeypatch, tmp_path, entries=_dynamic_entries(version=7))
    ticket = _issue()["ticket"]

    effective = server._resolve_policy(ticket, SUBJECT)

    assert effective.source == "ticket"
    assert effective.policy_version == 7
    assert effective.policy_id == "dyn_public_agents"


def test_policy_version_hash_and_disabled_changes_invalidate_tickets(monkeypatch, tmp_path):
    _enable_phase2(monkeypatch, tmp_path)
    first = _issue()["ticket"]
    server.configure_dynamic_policies(
        _write_dynamic(tmp_path, _dynamic_entries(version=2)))
    with pytest.raises(ValueError, match="TICKET_POLICY_VERSION_CHANGED"):
        _tool("list_tables", ticket=first, context=SUBJECT)

    server.configure_dynamic_policies(_write_dynamic(tmp_path, _dynamic_entries()))
    second = _issue()["ticket"]
    changed = json.loads(json.dumps(DYNAMIC_POLICY))
    changed["allow"] = ["public.custom_agents", "public.messages"]
    server.configure_dynamic_policies(
        _write_dynamic(tmp_path, _dynamic_entries(policy=changed)))
    with pytest.raises(ValueError, match="TICKET_POLICY_VERSION_CHANGED"):
        _tool("list_tables", ticket=second, context=SUBJECT)

    server.configure_dynamic_policies(_write_dynamic(tmp_path, _dynamic_entries()))
    third = _issue()["ticket"]
    server.configure_dynamic_policies(
        _write_dynamic(tmp_path, _dynamic_entries(enabled=False)))
    with pytest.raises(ValueError, match="TICKET_POLICY_DISABLED"):
        _tool("list_tables", ticket=third, context=SUBJECT)
    # With no ticket the fixed policy still works (Phase I compatibility).
    monkeypatch.setattr(server.jdbc, "query", lambda *a, **k: [])
    assert _tool("list_tables", )["ok"] is True


def test_missing_or_broken_dynamic_policy_keeps_the_fixed_policy(monkeypatch, tmp_path):
    monkeypatch.setenv("DSDF_CONTEXT_SECRET", CONTEXT_SECRET)
    monkeypatch.setenv("DSDF_TICKET_SECRET", TICKET_SECRET)
    server.configure_security()
    monkeypatch.setattr(server.jdbc, "query", lambda *a, **k: [
        {"schema_name": "analytics", "table_name": "fact_sales",
         "table_type": "BASE TABLE"}])

    registry = server.configure_dynamic_policies(tmp_path / "missing.json")
    assert registry.configured is False and registry.count == 0
    assert _tool("list_tables", )["count"] == 1
    with pytest.raises(ValueError, match="DYNAMIC_POLICY_NOT_CONFIGURED"):
        _issue()

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    registry = server.configure_dynamic_policies(broken)
    assert registry.configured is False
    assert "JSON" in registry.error
    assert _tool("list_tables", )["count"] == 1
    with pytest.raises(ValueError, match="DYNAMIC_POLICY_NOT_CONFIGURED"):
        _issue()


def test_hard_rules_survive_a_permissive_dynamic_policy(monkeypatch, tmp_path):
    permissive = {
        "default_schema": "public",
        "allow": ["public.*"],
        "deny": [],
        "limits": {"max_rows": 5000, "max_rows_hard": 5000,
                   "statement_timeout_ms": 9000},
        "sql": {"deny_schemas": [], "deny_functions": [], "allow_functions": []},
    }
    _enable_phase2(monkeypatch, tmp_path,
                   entries=_dynamic_entries(policy=permissive))
    ticket = _issue()["ticket"]

    for sql in ("SELECT pg_read_file('/etc/passwd')",
                "SELECT pg_sleep(1)",
                "SELECT set_config('x', 'y', false)"):
        with pytest.raises(ValueError, match="SQL_FUNCTION_NOT_ALLOWED"):
            _tool("run_select", sql, ticket=ticket, context=SUBJECT)
    for sql in ("DELETE FROM public.custom_agents", "SELECT 1; SELECT 2",
                "SET search_path TO public"):
        with pytest.raises(ValueError):
            _tool("run_select", sql, ticket=ticket, context=SUBJECT)

    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("pg_catalog", "pg_class")))
    with pytest.raises(ValueError, match="TABLE_OUT_OF_SCOPE: pg_catalog.pg_class"):
        _tool("run_select", "SELECT * FROM pg_tables", ticket=ticket, context=SUBJECT)

    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("public", "custom_agents")))
    calls, fake_query = _recording_query([])
    monkeypatch.setattr(server.jdbc, "query", fake_query)
    result = _tool("run_select", "SELECT * FROM public.custom_agents", max_rows=5000,
                   ticket=ticket, context=SUBJECT)
    assert result["max_rows"] == server.HARD_MAX_ROWS == 1000
    assert "LIMIT 1001" in calls[0]["sql"]


# -- Phase II-A: caller context / API key as tool arguments ------------------------
#
# The agent platform injects api_key + tenant_id/user_id/session_id/agent_id into
# every tool call, so no signed X-Bodhi-Context header (and no DSDF_CONTEXT_SECRET)
# is needed for the ticket flow.  The values are *not* signed in this phase: the
# platform is responsible for injecting them.


def _args(**overrides):
    """The argument payload a platform adds to every tool call."""
    data = {"api_key": API_KEY, "tenant_id": "tenant-a", "user_id": "user-1",
            "session_id": "session-1", "agent_id": "agent-1"}
    data.update(overrides)
    return data


def test_context_helpers_are_optional_and_strict():
    assert server.context_from_arguments({}) is None
    assert server.context_from_arguments({"keyword": "x"}) is None
    assert server.context_from_arguments(_args()) == SUBJECT
    with pytest.raises(ValueError, match="CONTEXT_INVALID"):
        server.context_from_arguments({"tenant_id": "tenant-a"})
    with pytest.raises(ValueError, match="CONTEXT_INVALID"):
        server.context_from_arguments({"tenant_id": "tenant-a", "user_id": "user-1"})
    # A blank agent is allowed; it only has to be a string when present.
    assert server.context_from_arguments(_args(agent_id="")).agent_id == ""
    # The signed header wins; arguments may only fill blanks or agree.
    assert server.combine_context(SUBJECT, None) == SUBJECT
    assert server.combine_context(None, SUBJECT) == SUBJECT
    assert server.combine_context(SUBJECT, _args(agent_id="")).agent_id == "agent-1"
    for field in ("tenant_id", "user_id", "session_id", "agent_id"):
        with pytest.raises(ValueError, match="CONTEXT_INVALID"):
            server.combine_context(SUBJECT, _args(**{field: "other"}))


def test_health_ticket_flag_needs_only_the_ticket_secret(monkeypatch, tmp_path):
    _enable_phase2(monkeypatch, tmp_path, context_secret="")

    status = server.security_status()
    assert status == {"api_key_required": True, "ticket_enabled": True,
                      "context_header_enabled": False}
    assert TICKET_SECRET not in json.dumps(status)


def test_ticket_request_and_use_through_tool_arguments(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=server.SERVER_NAME)
    _configure(monkeypatch, tmp_path)
    _enable_phase2(monkeypatch, tmp_path, context_secret="")
    monkeypatch.setattr(server.jdbc, "query", lambda sql, params=(), **kwargs: [
        {"schema_name": "public", "table_name": "custom_agents",
         "table_type": "BASE TABLE"},
        {"schema_name": "diag", "table_name": "events", "table_type": "VIEW"}])

    issued = server.call_tool("request_scope_ticket",
                              {"policy_id": "dyn_public_agents", "reason": "需要",
                               **_args()})
    assert issued["ok"] is True
    ticket = issued["ticket"]
    claims = ticket_mod.verify(TICKET_SECRET, ticket, SUBJECT)
    assert (claims.subject.tenant_id, claims.subject.user_id,
            claims.subject.session_id) == ("tenant-a", "user-1", "session-1")

    dynamic = server.call_tool("list_tables", {"ticket": ticket, **_args()})
    assert [row["table_name"] for row in dynamic["tables"]] == ["custom_agents"]

    for field, code in (("tenant_id", "TICKET_TENANT_MISMATCH"),
                        ("user_id", "TICKET_USER_MISMATCH"),
                        ("session_id", "TICKET_SESSION_MISMATCH"),
                        ("agent_id", "TICKET_AGENT_MISMATCH")):
        with pytest.raises(ValueError, match=code):
            server.call_tool("list_tables",
                             {"ticket": ticket, **_args(**{field: "other"})})
    # No context arguments at all: fail closed, never fall back to fixed.
    with pytest.raises(ValueError, match="TICKET_CONTEXT_REQUIRED"):
        server.call_tool("list_tables", {"ticket": ticket, "api_key": API_KEY})
    # Partial context arguments: fail closed before any policy decision.
    with pytest.raises(ValueError, match="CONTEXT_INVALID"):
        server.call_tool("list_tables", {"ticket": ticket, "api_key": API_KEY,
                                         "tenant_id": "tenant-a"})
    # Nothing but the ticket text is logged.
    assert ticket not in caplog.text
    assert API_KEY not in caplog.text


def test_fixed_policy_tool_call_needs_only_the_api_key(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    _enable_phase2(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "query", lambda sql, params=(), **kwargs: [
        {"schema_name": "diag", "table_name": "events", "table_type": "VIEW"}])

    fixed = server.call_tool("list_tables", {"api_key": API_KEY})
    assert [row["table_name"] for row in fixed["tables"]] == ["events"]
    # A credential already checked by the HTTP layer also works.
    assert server.call_tool("list_tables", {}, api_key=API_KEY)["ok"] is True

    with pytest.raises(ValueError, match="API_KEY_INVALID"):
        server.call_tool("list_tables", {})
    with pytest.raises(ValueError, match="API_KEY_INVALID"):
        server.call_tool("list_tables", {"api_key": "wrong-key"})


def test_http_api_key_and_context_can_come_from_tool_arguments(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    _enable_phase2(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "query", lambda sql, params=(), **kwargs: [
        {"schema_name": "public", "table_name": "custom_agents",
         "table_type": "BASE TABLE"},
        {"schema_name": "diag", "table_name": "events", "table_type": "VIEW"}])
    httpd, thread, base = _serve()
    try:
        # No header at all: the arguments carry both credential and subject.
        err, fixed = _call(base, "list_tables", {"api_key": API_KEY})
        assert err is False, fixed
        assert [row["table_name"] for row in fixed["tables"]] == ["events"]

        err, issued = _call(base, "request_scope_ticket",
                            {"policy_id": "dyn_public_agents", **_args()})
        assert err is False, issued
        ticket = issued["ticket"]

        err, dynamic = _call(base, "list_tables", {"ticket": ticket, **_args()})
        assert err is False, dynamic
        assert [row["table_name"] for row in dynamic["tables"]] == ["custom_agents"]

        # Wrong credential in the arguments -> HTTP 401, same token as the header.
        code, body = _post_error(base, {"jsonrpc": "2.0", "id": 1,
                                        "method": "tools/call",
                                        "params": {"name": "list_tables",
                                                   "arguments": {"api_key": "wrong"}}})
        assert code == 401 and body["error"] == "API_KEY_INVALID"

        # Header and arguments must agree when both are supplied.
        token = caller_context.sign(CONTEXT_SECRET, SUBJECT, ttl_seconds=60)
        err, agreed = _call(base, "list_tables", {"api_key": API_KEY, **_args()},
                            {"X-Bodhi-Context": token})
        assert err is False, agreed
        status, payload = _post(base, {"jsonrpc": "2.0", "id": 1,
                                       "method": "tools/call",
                                       "params": {"name": "list_tables",
                                                  "arguments": {"api_key": API_KEY,
                                                                **_args(session_id="other")}}},
                                {"X-Bodhi-Context": token})
        assert status == 200  # a context conflict stays a tool error
        assert "CONTEXT_INVALID" in payload["result"]["content"][0]["text"]
    finally:
        _stop(httpd, thread)
