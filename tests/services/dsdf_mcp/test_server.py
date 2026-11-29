"""DSDF MCP policy/JDBC boundary tests; no live database required."""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
APP = REPO / "tools" / "dsdf-mcp"
sys.path.insert(0, str(APP))

import jdbc  # noqa: E402
import server  # noqa: E402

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


def _write_policy(tmp_path, **overrides):
    data = json.loads(json.dumps(BASE_POLICY))
    data.update(overrides)
    path = tmp_path / "dsdf-mcp-policy.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def active_policy(tmp_path):
    server.configure_policy(_write_policy(tmp_path))
    yield server.POLICY
    server.set_policy(None)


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
    """名称与 inputSchema 必须与旧 analytics_sql 契约兼容（前端工具名不变）；
    description 允许不同：DSDF 已被策略驱动，不再写死 analytics/diag 口径。"""
    legacy = _legacy_tools()
    assert [t["name"] for t in server.TOOLS] == [t["name"] for t in legacy]
    assert [t["inputSchema"] for t in server.TOOLS] == [t["inputSchema"] for t in legacy]
    for tool in server.TOOLS:
        assert tool["description"].strip(), f"{tool['name']} 缺少 description"


def test_list_tables_uses_independent_service_metadata(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    calls, fake_query = _recording_query([
        {"schema_name": "analytics", "table_name": "fact_sales", "table_type": "BASE TABLE"},
        {"schema_name": "diag", "table_name": "events", "table_type": "VIEW"},
    ])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = server.list_tables(keyword="FACT", service_id="dsdf")

    assert result == {
        "ok": True,
        "service": SERVICE,
        "tables": [{"schema_name": "analytics", "table_name": "fact_sales",
                    "table_type": "BASE TABLE"}],
        "count": 1,
    }
    assert calls[0]["params"] == SEARCH_PATH
    assert "WHERE table_schema IN (?, ?)" in calls[0]["sql"]
    with pytest.raises(ValueError, match="没有可用"):
        server.list_tables(service_id="unknown")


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

    result = server.list_tables()

    assert [(row["schema_name"], row["table_name"]) for row in result["tables"]] == [
        ("analytics", "fact_sales"), ("diag", "events")]
    assert result["count"] == 2



def test_describe_table_uses_bound_parameters(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    calls = []

    def fake_query(sql, params=(), **kwargs):
        calls.append((sql, params))
        return [{"column_name": "id", "data_type": "integer",
                 "is_nullable": "NO", "ordinal_position": "1"}]

    monkeypatch.setattr(server.jdbc, "query", fake_query)
    result = server.describe_table("fact_sales", "analytics")

    assert calls[0][1] == ("analytics", "fact_sales")
    assert result["count"] == 1
    assert result["columns"][0]["column_name"] == "id"
    server.describe_table("events")
    assert calls[1][1] == ("diag", "events")
    with pytest.raises(ValueError, match="简单标识符"):
        server.describe_table("orders;drop")


def test_describe_table_rejects_out_of_scope_uniformly(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("越权时不得查询 information_schema"))

    for schema, table in (("analytics", "dim_customer"), ("public", "users"),
                          ("diag", "secret"), ("pg_catalog", "pg_class")):
        with pytest.raises(ValueError) as err:
            server.describe_table(table, schema)
        assert str(err.value) == "TABLE_OUT_OF_SCOPE"
    with pytest.raises(ValueError) as err:
        server.describe_table("secret")
    assert str(err.value) == "TABLE_OUT_OF_SCOPE"



def test_run_select_preserves_limits_and_rejects_writes(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "explain", _explain_stub({
        "fact_sales": [("analytics", "fact_sales")],
        "information_schema": [("information_schema", "tables")],
    }))
    calls, fake_query = _recording_query([{"n": str(index)} for index in range(4)])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = server.run_select("SELECT n FROM analytics.fact_sales;", max_rows=3)

    assert "LIMIT 4" in calls[0]["sql"]
    assert calls[0]["kwargs"] == {"search_path": SEARCH_PATH, "statement_timeout_ms": 9000}
    assert result["row_count"] == 3
    assert result["truncated"] is True
    assert result["max_rows"] == 3
    assert [row["n"] for row in result["rows"]] == ["0", "1", "2"]
    for sql in ("DELETE FROM analytics.fact_sales", "SELECT 1; SELECT 2",
                "SELECT * FROM information_schema.tables"):
        with pytest.raises(ValueError):
            server.run_select(sql)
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
            assert server.run_select(sql)["ok"] is True
            continue
        with pytest.raises(ValueError) as err:
            server.run_select(sql)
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
            server.run_select(sql)


def test_run_select_rejects_function_scan(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    plan = {"Plan": {"Node Type": "Function Scan",
                     "Function Scan": {"Function Name": "generate_series"},
                     "Alias": "generate_series"}}
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: plan)
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("函数扫描不得执行 SQL"))

    with pytest.raises(ValueError, match="^SQL_FUNCTION_SCAN_NOT_ALLOWED$"):
        server.run_select("SELECT * FROM generate_series(1, 10)")


def test_run_select_rejects_dangerous_functions(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    for sql in ("SELECT pg_sleep(1)",
                "SELECT pg_read_file('/etc/passwd')",
                "SELECT set_config('x', 'y', false)"):
        with pytest.raises(ValueError, match="^SQL_FUNCTION_NOT_ALLOWED"):
            server.run_select(sql)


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

    result = server.run_select(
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
        server.run_select("SELECT * FROM diag.agent_tool_call_fact")


def test_run_select_fails_closed_when_scan_has_no_relation(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: {"Plan": {"Node Type": "Seq Scan"}})
    with pytest.raises(ValueError, match="SQL_SCOPE_UNPARSABLE"):
        server.run_select("SELECT * FROM diag.events")


def test_run_select_fails_closed_when_plan_is_unreadable(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: {
        "Plan": {"Node Type": "Seq Scan", "Relation Name": "events"}})
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("计划不可读时不得执行 SQL"))

    with pytest.raises(ValueError, match="SQL_SCOPE_UNPARSABLE"):
        server.run_select("SELECT * FROM diag.events")


def test_run_select_caps_rows_by_policy_limits(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    calls, fake_query = _recording_query([{"n": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    assert server.run_select("SELECT * FROM diag.events", max_rows=100000)["max_rows"] == 500
    assert "LIMIT 501" in calls[0]["sql"]
    assert server.run_select("SELECT * FROM diag.events")["max_rows"] == 200
    assert "LIMIT 201" in calls[1]["sql"]


def test_run_select_applies_matching_row_filters_as_result_where(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "is_pending = false"},
        {"table": "diag.events", "where": "tenant_id = 7"},
    ]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    calls, fake_query = _recording_query([{"n": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = server.run_select("SELECT * FROM diag.events", max_rows=10)

    assert calls[0]["sql"] == (
        "SELECT * FROM (\nSELECT * FROM diag.events\n) AS _dsdf_policy_q\n"
        "WHERE (is_pending = false) AND (tenant_id = 7)\nLIMIT 11")
    assert result["row_filter_count"] == 2
    assert result["row_count"] == 1


def test_run_select_without_matching_row_filter_keeps_plain_wrapper(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "analytics.fact_sales", "where": "region = 'eu'"}]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    calls, fake_query = _recording_query([])
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = server.run_select("SELECT * FROM diag.events")

    assert "_dsdf_policy_q" not in calls[0]["sql"]
    assert "WHERE" not in calls[0]["sql"]
    assert calls[0]["sql"].endswith("LIMIT 201")
    assert result["row_filter_count"] == 0


@pytest.mark.parametrize("node_type", [
    "Aggregate", "HashAggregate", "GroupAggregate", "Group", "WindowAgg",
    "Unique", "SetOp", "Limit",
])
def test_run_select_rejects_plans_a_row_filter_cannot_guard(monkeypatch, tmp_path, node_type):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "is_pending = false"}]))
    plan = {"Plan": {"Node Type": node_type, "Plans": [
        {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"}]}}
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: plan)
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("该计划下不得执行 SQL"))

    with pytest.raises(ValueError) as err:
        server.run_select("SELECT count(*) FROM diag.events")
    assert str(err.value) == "ROW_FILTER_UNSUPPORTED_PLAN: %s" % node_type


def test_row_filter_db_errors_never_leak_predicates(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "tenant_code = 'secret-co'"}]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))

    def broken(sql, params=(), **kwargs):
        raise RuntimeError(
            'ERROR: invalid input syntax for type integer: "secret-co" '
            'while connecting as test-secret')

    monkeypatch.setattr(server.jdbc, "query", broken)

    with pytest.raises(ValueError) as err:
        server.run_select("SELECT * FROM diag.events")
    message = str(err.value)
    assert message == ("ROW_FILTER_NOT_APPLICABLE: row filter could not be applied "
                       "(check the predicate columns)")
    assert "secret-co" not in message
    assert "test-secret" not in message


def test_row_filter_column_errors_report_only_the_column(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "tenant_code = 'secret-co'"}]))
    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))

    def broken(sql, params=(), **kwargs):
        raise RuntimeError('ERROR: column "tenant_code" does not exist')

    monkeypatch.setattr(server.jdbc, "query", broken)

    with pytest.raises(ValueError) as err:
        server.run_select("SELECT id FROM diag.events")
    assert str(err.value) == (
        "ROW_FILTER_NOT_APPLICABLE: column tenant_code does not exist in the query result")



def test_tools_refuse_to_run_without_a_policy(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    server.set_policy(None)
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("无策略时不得查询数据库"))

    for tool in (lambda: server.list_tables(),
                 lambda: server.describe_table("events"),
                 lambda: server.run_select("SELECT 1")):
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
        server.run_select("SELECT * FROM analytics.dim_customer WHERE token = 'abc'")

    records = [json.loads(record.getMessage()) for record in caplog.records
               if record.name == server.SERVER_NAME]
    assert records[-1] == {"event": "policy_decision", "tool": "run_select",
                           "decision": "deny", "reason": "table_out_of_scope",
                           "tables": ["analytics.dim_customer"], "policy_version": 3}
    assert "token" not in caplog.text


def test_row_filter_decisions_log_counts_but_not_predicates(monkeypatch, tmp_path, caplog):
    _configure(monkeypatch, tmp_path)
    server.configure_policy(_write_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "tenant_code = 'secret-co'"}]))
    caplog.set_level(logging.INFO, logger=server.SERVER_NAME)

    plan = {"Plan": {"Node Type": "Limit", "Plans": [
        {"Node Type": "Seq Scan", "Schema": "diag", "Relation Name": "events"}]}}
    monkeypatch.setattr(server.jdbc, "explain", lambda sql, **kwargs: plan)
    with pytest.raises(ValueError, match="ROW_FILTER_UNSUPPORTED_PLAN"):
        server.run_select("SELECT * FROM diag.events LIMIT 5")

    records = [json.loads(record.getMessage()) for record in caplog.records
               if record.name == server.SERVER_NAME]
    assert records[-1] == {"event": "policy_decision", "tool": "run_select",
                           "decision": "deny",
                           "reason": "row_filter_unsupported_plan",
                           "tables": ["diag.events"], "policy_version": 3,
                           "row_filter_count": 1}
    assert "tenant_code" not in caplog.text
    assert "secret-co" not in caplog.text

    monkeypatch.setattr(server.jdbc, "explain",
                        lambda sql, **kwargs: _plan(("diag", "events")))
    calls, fake_query = _recording_query([{"id": "1"}])
    monkeypatch.setattr(server.jdbc, "query", fake_query)
    assert server.run_select("SELECT * FROM diag.events")["row_filter_count"] == 1
    records = [json.loads(record.getMessage()) for record in caplog.records
               if record.name == server.SERVER_NAME]
    assert records[-1] == {"event": "policy_decision", "tool": "run_select",
                           "decision": "allow", "reason": "in_scope",
                           "tables": ["diag.events"], "policy_version": 3,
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



def test_http_mcp_health_tools_and_call(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(server.jdbc, "query", lambda sql, params=(), **kwargs: [
        {"schema_name": "analytics", "table_name": "fact_sales", "table_type": "BASE TABLE"},
    ])
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever)
    thread.start()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    try:
        with urllib.request.urlopen(base + "/health", timeout=3) as response:
            health = json.loads(response.read())
            assert health["server"] == "dsdf-mcp"
            assert health["policy_version"] == 3
            assert health["policy_file"].endswith("dsdf-mcp-policy.json")

        def post(body):
            request = urllib.request.Request(
                base + "/mcp", data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=3) as response:
                return json.loads(response.read())

        listed = post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert [tool["name"] for tool in listed["result"]["tools"]] == [
            "list_tables", "describe_table", "run_select"]

        called = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                       "params": {"name": "list_tables", "arguments": {}}})
        payload = json.loads(called["result"]["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["count"] == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)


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
