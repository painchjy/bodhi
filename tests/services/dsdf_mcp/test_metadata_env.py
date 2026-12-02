"""P0 metadata budget + OID-based comment lookups (dsdf-mcp 0.7.1).

Second P0 round, kept in its own file so ``test_server.py``'s large fixtures stay
untouched:

* ``DSDF_METADATA_QUERY_TIMEOUT_MS`` / ``DSDF_REQUEST_DEADLINE_MS`` /
  ``DSDF_HTTP_SOCKET_TIMEOUT_MS``: defaults, overrides, clamping, the
  ``metadata <= deadline`` and ``socket >= deadline`` invariants, and rejection of
  illegal values (``main`` refuses to start).
* ``/health`` always shows the *effective* values, never the configured ones.
* ``describe_table`` resolves one relation OID per call (``_TABLE_OID_SQL``) and
  reads comments from single-table ``pg_attribute``/``pg_description`` queries
  with the OID inlined as a validated integer literal — no ``to_regclass()``, no
  per-batch OID re-resolution.
* A failing or slow comment lookup only sets ``comment_error`` /
  ``comment_incomplete`` / ``timeouts``; name/type/nullability always come back.
* ``run_select`` and ``list_tables`` keep their previous behaviour.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
APP = REPO / "tools" / "dsdf-mcp"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

import server  # noqa: E402

POLICY = {
    "version": 7,
    "default_schema": "diag",
    "allow": ["diag.*", "analytics.fact_sales"],
    "deny": ["diag.secret"],
    "limits": {"max_rows": 200, "max_rows_hard": 500, "statement_timeout_ms": 9000},
    "sql": {"deny_schemas": ["pg_catalog", "information_schema", "public"]},
}
# A JDBC error text the server must classify as a timeout ("degrade", not "fail").
TIMEOUT_TEXT = "ERROR: canceling statement due to statement timeout"
COMMENT_COLUMNS = [{"column_name": "id", "data_type": "integer",
                    "is_nullable": "NO", "ordinal_position": "1"},
                   {"column_name": "agent_name", "data_type": "character varying",
                    "is_nullable": "YES", "ordinal_position": "2"}]


def _write_policy(tmp_path):
    path = tmp_path / "dsdf-mcp-policy.json"
    path.write_text(json.dumps(POLICY), encoding="utf-8")
    return path


def _columns(count):
    return [{"column_name": "c%03d" % index, "data_type": "text",
             "is_nullable": "YES", "ordinal_position": str(index + 1)}
            for index in range(count)]


class MetadataDB:
    """Fake ``jdbc.query`` for the 0.7.1 metadata contract.

    * ``information_schema.columns``  -> the column list (phase 1);
    * ``pg_catalog.pg_attribute``     -> column comments, the relation OID inlined
      and only the column names of the batch as parameters;
    * ``objsubid = 0``                -> the table comment row;
    * ``AS table_oid``               -> the single relation-OID lookup.

    ``fail`` maps a SQL marker to an exception/string; a marker hit raises instead
    of answering, which is how timeouts and catalog errors are simulated.
    """

    def __init__(self, *, columns=None, comments=None, table_comment="",
                 oid="16384", fail=None, tables=None, delay=None):
        self.columns = list(COMMENT_COLUMNS if columns is None else columns)
        self.comments = dict(comments or {})
        self.table_comment = table_comment
        self.oid = oid
        self.fail = dict(fail or {})
        self.tables = dict(tables or {})
        self.delay = dict(delay or {})
        self.calls = []

    # -- inspection --------------------------------------------------------
    def sql_calls(self, marker=""):
        return [call for call in self.calls if marker in call["sql"]]

    def oid_calls(self):
        return self.sql_calls("AS table_oid")

    def comment_calls(self):
        return [call for call in self.calls
                if "pg_catalog.pg_attribute" in call["sql"]
                or "objsubid = 0" in call["sql"]]

    def _maybe_fail(self, sql):
        for marker, failure in self.fail.items():
            if marker not in sql:
                continue
            if isinstance(failure, str):
                raise RuntimeError(failure)
            raise failure

    # -- jdbc.query stand-in ----------------------------------------------
    def __call__(self, sql, params=(), **kwargs):
        self.calls.append({"sql": sql, "params": tuple(params), "kwargs": kwargs})
        for marker, seconds in self.delay.items():
            if marker in sql:
                time.sleep(seconds)
        self._maybe_fail(sql)
        if "information_schema.columns" in sql:
            return [dict(row) for row in self.columns]
        if "pg_catalog.pg_attribute" in sql:
            return [{"column_name": name, "comment": self.comments.get(name, "")}
                    for name in sorted(str(item) for item in params)]
        if "objsubid = 0" in sql:
            return [{"table_comment": self.table_comment}]
        if "AS table_oid" in sql:
            return [] if self.oid in ("", 0, None) else [{"table_oid": str(self.oid)}]
        schema = str(params[0]) if params else ""
        return [{"schema_name": schema, "table_name": name,
                 "table_type": "BASE TABLE"}
                for name in self.tables.get(schema, [])]


@pytest.fixture(autouse=True)
def active_policy(tmp_path, monkeypatch):
    """Default policy, no secrets, default budgets; restored after each test.

    ``configure_limits`` writes module globals (and ``Handler.timeout``) that
    ``test_server.py`` asserts on, so every test leaves the defaults behind.
    """
    for key in ("DSDF_API_KEY", "DSDF_CONTEXT_SECRET", "DSDF_TICKET_SECRET",
                "DSDF_METADATA_QUERY_TIMEOUT_MS", "DSDF_REQUEST_DEADLINE_MS",
                "DSDF_HTTP_SOCKET_TIMEOUT_MS"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("DSDF_DYNAMIC_POLICIES", str(tmp_path / "missing-dynamic.json"))
    server.configure_limits({})
    server.configure_policy(_write_policy(tmp_path))
    server.configure_security()
    server.configure_dynamic_policies()
    yield server.POLICY
    server.configure_limits({})
    server.set_policy(None)
    server.configure_dynamic_policies("")


def run_describe(db, monkeypatch, table="fact_sales", schema="analytics"):
    """One ``describe_table`` against the fake, returning its result dict."""
    monkeypatch.setattr(server.jdbc, "query", db)
    return server.describe_table(table, schema)


def _serve():
    httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever)
    thread.start()
    return httpd, thread, "http://127.0.0.1:%d" % httpd.server_address[1]


def _stop(httpd, thread):
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=3)


def _health(base):
    with urllib.request.urlopen(base + "/health", timeout=5) as response:
        return json.loads(response.read())


def _placeholders(text):
    """Number of ``?`` placeholders inside the ``IN (...)`` of one statement."""
    start = text.index("IN (")
    return text.count("?", start, text.index(")", start))


# ---------------------------------------------------------------------------
# 1. Budget parameters: defaults, overrides, invariants, illegal values
# ---------------------------------------------------------------------------
BUDGET_ENV = ("DSDF_METADATA_QUERY_TIMEOUT_MS", "DSDF_REQUEST_DEADLINE_MS",
              "DSDF_HTTP_SOCKET_TIMEOUT_MS")


def test_budget_defaults_are_10s_30s_30s():
    limits = server.configure_limits({})

    assert limits == {"metadata_timeout_ms": 10000, "request_deadline_ms": 30000,
                      "http_socket_timeout_ms": 30000, "adjustments": []}
    assert (server.DEFAULT_METADATA_QUERY_TIMEOUT_MS,
            server.DEFAULT_REQUEST_DEADLINE_MS,
            server.DEFAULT_HTTP_SOCKET_TIMEOUT_MS) == (10000, 30000, 30000)
    assert server.METADATA_QUERY_TIMEOUT_MS == 10000
    assert server.REQUEST_DEADLINE_MS == 30000
    assert server.HTTP_SOCKET_TIMEOUT_MS == 30000
    assert server.HTTP_SOCKET_TIMEOUT_SECONDS == 30.0
    # The socket cap really reaches the handler class, not just a module global.
    assert server.Handler.timeout == 30.0


def test_budget_reads_the_process_environment(monkeypatch):
    monkeypatch.setenv("DSDF_METADATA_QUERY_TIMEOUT_MS", "6000")
    monkeypatch.setenv("DSDF_REQUEST_DEADLINE_MS", "20000")
    monkeypatch.setenv("DSDF_HTTP_SOCKET_TIMEOUT_MS", "40000")

    limits = server.configure_limits()          # no mapping: os.environ

    assert limits["metadata_timeout_ms"] == 6000
    assert limits["request_deadline_ms"] == 20000
    assert limits["http_socket_timeout_ms"] == 40000
    assert limits["adjustments"] == []


def test_budget_accepts_valid_overrides():
    limits = server.configure_limits({"DSDF_METADATA_QUERY_TIMEOUT_MS": "5000",
                                      "DSDF_REQUEST_DEADLINE_MS": "20000",
                                      "DSDF_HTTP_SOCKET_TIMEOUT_MS": "25000"})

    assert limits == {"metadata_timeout_ms": 5000, "request_deadline_ms": 20000,
                      "http_socket_timeout_ms": 25000, "adjustments": []}
    assert server.HTTP_SOCKET_TIMEOUT_SECONDS == 25.0
    assert server.Handler.timeout == 25.0


def test_metadata_timeout_is_truncated_to_the_request_deadline():
    limits = server.configure_limits({"DSDF_METADATA_QUERY_TIMEOUT_MS": "120000",
                                      "DSDF_REQUEST_DEADLINE_MS": "20000"})

    assert limits["metadata_timeout_ms"] == 20000
    assert any("截断" in note for note in limits["adjustments"])
    # The invariant is what actually runs: no query may outlive the deadline.
    assert server.RequestBudget().query_timeout_ms() <= 20000


def test_socket_timeout_is_raised_to_the_request_deadline():
    limits = server.configure_limits({"DSDF_REQUEST_DEADLINE_MS": "45000",
                                      "DSDF_HTTP_SOCKET_TIMEOUT_MS": "5000"})

    assert limits["http_socket_timeout_ms"] == 45000
    assert server.HTTP_SOCKET_TIMEOUT_SECONDS == 45.0
    assert server.Handler.timeout == 45.0
    assert any("提升" in note for note in limits["adjustments"])


def test_out_of_range_values_are_clamped_to_the_documented_bounds():
    limits = server.configure_limits({"DSDF_METADATA_QUERY_TIMEOUT_MS": "100",
                                      "DSDF_REQUEST_DEADLINE_MS": "999999",
                                      "DSDF_HTTP_SOCKET_TIMEOUT_MS": "100"})

    assert limits["metadata_timeout_ms"] == server.MIN_METADATA_QUERY_TIMEOUT_MS == 500
    assert limits["request_deadline_ms"] == server.MAX_REQUEST_DEADLINE_MS == 600000
    # Clamped up to 1000, then raised to the (larger) deadline.
    assert limits["http_socket_timeout_ms"] == 600000
    assert len(limits["adjustments"]) == 4      # 3 clamps + 1 socket promotion

    # Clamped first, then compared with the deadline: with a 600 s deadline the
    # 300 s upper bound survives; with the 30 s default it would be truncated.
    assert server.configure_limits(
        {"DSDF_METADATA_QUERY_TIMEOUT_MS": "999999",
         "DSDF_REQUEST_DEADLINE_MS": "600000"})["metadata_timeout_ms"] == 300000
    assert server.configure_limits(
        {"DSDF_METADATA_QUERY_TIMEOUT_MS": "999999"})["metadata_timeout_ms"] == 30000


@pytest.mark.parametrize("name", BUDGET_ENV)
@pytest.mark.parametrize("value", ["abc", "0", "-1", "10.5", "1e4", "0x100", "3 0"])
def test_illegal_budget_values_fail_fast(name, value):
    """A typo must stop the service instead of silently advertising a default."""
    with pytest.raises(ValueError) as err:
        server.configure_limits({name: value})

    assert name in str(err.value)
    # Nothing was half-applied: the previous (default) budget still stands.
    assert server.METADATA_QUERY_TIMEOUT_MS == 10000
    assert server.REQUEST_DEADLINE_MS == 30000
    assert server.HTTP_SOCKET_TIMEOUT_MS == 30000


def test_blank_values_mean_default():
    limits = server.configure_limits({name: "   " for name in BUDGET_ENV})

    assert limits["metadata_timeout_ms"] == 10000
    assert limits["request_deadline_ms"] == 30000
    assert limits["http_socket_timeout_ms"] == 30000
    assert limits["adjustments"] == []


def test_main_refuses_to_start_with_an_illegal_budget(monkeypatch, capsys):
    monkeypatch.setenv("DSDF_MCP_PORT", "0")
    monkeypatch.setenv("DSDF_METADATA_QUERY_TIMEOUT_MS", "soon")

    assert server.main([]) == 2
    assert "超时参数非法" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 2. /health exposes the effective values
# ---------------------------------------------------------------------------
def test_health_exposes_the_three_effective_budgets():
    server.configure_limits({"DSDF_METADATA_QUERY_TIMEOUT_MS": "7000",
                             "DSDF_REQUEST_DEADLINE_MS": "15000",
                             "DSDF_HTTP_SOCKET_TIMEOUT_MS": "20000"})
    httpd, thread, base = _serve()
    try:
        health = _health(base)
    finally:
        _stop(httpd, thread)

    assert health["ok"] is True
    assert health["metadata_timeout_ms"] == 7000
    assert health["request_deadline_ms"] == 15000
    assert health["http_socket_timeout_ms"] == 20000


def test_health_shows_the_effective_not_the_configured_values():
    """A 120 s metadata timeout is truncated, so /health must not advertise it."""
    server.configure_limits({"DSDF_METADATA_QUERY_TIMEOUT_MS": "120000",
                             "DSDF_REQUEST_DEADLINE_MS": "18000",
                             "DSDF_HTTP_SOCKET_TIMEOUT_MS": "3000"})
    httpd, thread, base = _serve()
    try:
        health = _health(base)
    finally:
        _stop(httpd, thread)

    assert health["metadata_timeout_ms"] == 18000
    assert health["request_deadline_ms"] == 18000
    assert health["http_socket_timeout_ms"] == 18000


# ---------------------------------------------------------------------------
# 3. One OID per describe call; comments are single-table lookups
# ---------------------------------------------------------------------------
def test_oid_is_resolved_once_for_450_columns(monkeypatch):
    columns = _columns(450)
    db = MetadataDB(columns=columns, comments={"c000": "第一列", "c449": "最后一列"})

    result = run_describe(db, monkeypatch)

    assert result["count"] == 450
    assert result["columns"][0]["comment"] == "第一列"
    assert result["columns"][-1]["comment"] == "最后一列"
    assert result["comment_completed"] is True and result["comment_error"] == ""
    # The regression under test: one OID lookup, not one per 200-column batch.
    assert len(db.oid_calls()) == 1
    assert db.oid_calls()[0]["params"] == ("analytics", "fact_sales")
    batches = db.sql_calls("col_description")
    assert [len(call["params"]) for call in batches] == [200, 200, 50]
    names = [row["column_name"] for row in columns]
    assert [list(call["params"]) for call in batches] == [names[:200], names[200:400],
                                                          names[400:]]


def test_oid_is_resolved_once_per_call_not_per_describe(monkeypatch):
    db = MetadataDB()

    run_describe(db, monkeypatch)
    run_describe(db, monkeypatch)

    assert len(db.oid_calls()) == 2          # once per call, still no caching
    assert [call["params"] for call in db.oid_calls()] == [
        ("analytics", "fact_sales"), ("analytics", "fact_sales")]


def test_column_comment_sql_is_single_table_and_oid_is_an_integer_literal(monkeypatch):
    db = MetadataDB(oid="24680")

    run_describe(db, monkeypatch)

    batch = db.sql_calls("col_description")[0]
    sql = batch["sql"]
    assert "to_regclass" not in sql.lower()
    assert "regclass" not in sql.lower()
    assert "information_schema" not in sql
    # The OID travels as a validated literal, never as a VARCHAR parameter.
    assert "a.attrelid = 24680" in sql
    assert "a.attrelid = ?" not in sql
    assert "JOIN" not in sql                 # one table only, no catalog join
    assert "pg_catalog.pg_attribute a" in sql
    assert _placeholders(sql) == len(batch["params"]) == 2
    assert batch["params"] == ("id", "agent_name")     # names only
    assert all(isinstance(name, str) for name in batch["params"])


def test_table_comment_is_looked_up_by_oid(monkeypatch):
    db = MetadataDB(oid="24680", table_comment="自定义智能体表")

    result = run_describe(db, monkeypatch)

    assert result["table_comment"] == "自定义智能体表"
    table_calls = db.sql_calls("objsubid = 0")
    assert len(table_calls) == 1
    assert "d.objoid = 24680" in table_calls[0]["sql"]
    assert "to_regclass" not in table_calls[0]["sql"].lower()
    assert table_calls[0]["params"] == ()          # nothing bound at all


@pytest.mark.parametrize("failure", [
    None,                                                   # happy path
    {"col_description": "function col_description does not exist"},   # fallback
    {"col_description": TIMEOUT_TEXT},                      # column comment timeout
    {"objsubid = 0": "syntax error at or near \"regclass\""},         # table fallback
])
def test_no_metadata_statement_ever_uses_to_regclass(monkeypatch, failure):
    """GaussDB(DWS) has no to_regclass(); no degraded path may reintroduce it."""
    db = MetadataDB(fail=failure)

    run_describe(db, monkeypatch)

    assert db.calls, "no metadata query was issued"
    for call in db.calls:
        assert "to_regclass" not in call["sql"].lower(), call["sql"]


# ---------------------------------------------------------------------------
# 4. Fallbacks and graceful degradation
# ---------------------------------------------------------------------------
def test_col_description_failure_falls_back_to_pg_description(monkeypatch):
    db = MetadataDB(comments={"id": "主键", "agent_name": "智能体名称"},
                    table_comment="智能体表",
                    fail={"col_description": "function col_description(oid, "
                                             "smallint) does not exist"})

    result = run_describe(db, monkeypatch)

    assert [row["comment"] for row in result["columns"]] == ["主键", "智能体名称"]
    assert result["table_comment"] == "智能体表"
    assert result["comment_completed"] is True and result["comment_error"] == ""
    assert result["timeouts"] == []
    primary = db.sql_calls("col_description")
    fallback = [call for call in db.sql_calls("pg_description")
                if "pg_attribute" in call["sql"]]
    assert len(primary) == 1 and len(fallback) == 1
    sql = fallback[0]["sql"]
    assert "LEFT JOIN pg_catalog.pg_description" in sql
    assert "d.objsubid = a.attnum" in sql
    assert "regclass" not in sql.lower()          # classoid comes from a subquery
    assert "a.attrelid = 16384" in sql
    assert fallback[0]["params"] == ("id", "agent_name")


def test_table_comment_regclass_failure_falls_back_without_regclass(monkeypatch):
    db = MetadataDB(table_comment="智能体表", comments={"id": "主键"},
                    fail={"'pg_catalog.pg_class'::regclass": "syntax error"})

    result = run_describe(db, monkeypatch)

    assert result["table_comment"] == "智能体表"
    assert result["columns"][0]["comment"] == "主键"
    assert result["comment_completed"] is True and result["comment_error"] == ""
    table_calls = db.sql_calls("objsubid = 0")
    assert len(table_calls) == 2                  # primary + one retry
    assert "regclass" not in table_calls[1]["sql"].lower()
    assert "pg_catalog.pg_class" in table_calls[1]["sql"]   # via subquery


def test_column_comment_timeout_keeps_name_type_nullability(monkeypatch):
    db = MetadataDB(table_comment="智能体表",
                    fail={"pg_catalog.pg_attribute": TIMEOUT_TEXT})

    result = run_describe(db, monkeypatch)

    assert result["ok"] is True and result["count"] == 2
    assert [(row["column_name"], row["data_type"], row["is_nullable"])
            for row in result["columns"]] == [
        ("id", "integer", "NO"), ("agent_name", "character varying", "YES")]
    assert [row["comment"] for row in result["columns"]] == ["", ""]
    assert result["comment_incomplete"] is True
    assert result["comment_completed"] is False
    assert result["incomplete"] is True
    # The table comment is a separate statement and still succeeded.
    assert result["table_comment"] == "智能体表"
    entry = result["timeouts"][0]
    assert entry["stage"] == "column_comment"
    assert entry["reason"] == "statement_timeout"
    assert entry["table"] == "fact_sales"
    assert entry["columns"] == ["id", "agent_name"]
    assert entry["timeout_ms"] == 10000
    # A timeout degrades instead of retrying: exactly one comment statement.
    assert len(db.sql_calls("col_description")) == 1


def test_column_comment_error_keeps_the_column_list(monkeypatch):
    db = MetadataDB(fail={"pg_catalog.pg_attribute":
                          "permission denied for relation pg_attribute"})

    result = run_describe(db, monkeypatch)

    assert result["ok"] is True and result["count"] == 2
    assert [row["column_name"] for row in result["columns"]] == ["id", "agent_name"]
    assert result["comment_completed"] is False
    assert "permission denied" in result["comment_error"]
    assert result["timeouts"] == []
    assert result["incomplete"] is True
    # Primary + one pg_description retry, both failed: the columns still stand.
    assert len(db.sql_calls("col_description")) == 1


def test_table_comment_error_keeps_the_column_comments(monkeypatch):
    db = MetadataDB(comments={"id": "主键"},
                    fail={"objsubid = 0": "syntax error at or near \"regclass\""})

    result = run_describe(db, monkeypatch)

    assert result["table_comment"] == ""
    assert result["columns"][0]["comment"] == "主键"
    assert result["count"] == 2
    assert "syntax error" in result["comment_error"]
    assert result["comment_incomplete"] is False     # an error, not a timeout
    assert result["incomplete"] is True


def test_oid_lookup_error_keeps_the_column_list(monkeypatch):
    db = MetadataDB(fail={"AS table_oid": "permission denied for relation pg_class"})

    result = run_describe(db, monkeypatch)

    assert result["count"] == 2
    assert [row["column_name"] for row in result["columns"]] == ["id", "agent_name"]
    assert "permission denied" in result["comment_error"]
    assert result["timeouts"] == []
    assert db.comment_calls() == []          # no OID, so no comment query at all


def test_missing_oid_skips_only_the_comments(monkeypatch):
    db = MetadataDB(oid=0)

    result = run_describe(db, monkeypatch)

    assert result["ok"] is True and result["count"] == 2
    assert result["comment_completed"] is False
    assert "OID" in result["comment_error"]
    assert result["timeouts"] == [] and result["comment_incomplete"] is False
    assert db.comment_calls() == []


def test_comment_phase_is_skipped_when_the_request_budget_is_spent(monkeypatch):
    """A slow column-list query must not leave the describe call unbounded."""
    server.configure_limits({"DSDF_METADATA_QUERY_TIMEOUT_MS": "1000",
                             "DSDF_REQUEST_DEADLINE_MS": "1000",
                             "DSDF_HTTP_SOCKET_TIMEOUT_MS": "1000"})
    db = MetadataDB(delay={"information_schema.columns": 0.95})

    result = run_describe(db, monkeypatch)

    assert result["ok"] is True and result["count"] == 2
    assert result["deadline_ms"] == 1000
    assert result["comment_incomplete"] is True
    entry = result["timeouts"][0]
    assert entry["stage"] == "table_oid"
    assert entry["reason"] == "metadata_budget_exhausted"
    assert entry["timeout_ms"] == 0
    # The budget ran out before the OID lookup, so nothing else was queried.
    assert db.oid_calls() == [] and db.comment_calls() == []


# ---------------------------------------------------------------------------
# 5. The inlined OID is validated, never trusted
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("oid, accepted, literal", [
    ("16384", True, "16384"),
    (" 16385 ", True, "16385"),        # surrounding blanks are stripped
    ("007", True, "7"),               # leading zeros normalise to one integer
    ("4294967295", True, "4294967295"),   # the oid upper bound
    ("0", False, None),
    ("", False, None),
    ("-1", False, None),
    ("1.5", False, None),
    ("4294967296", False, None),      # one past the oid upper bound
    ("16384; DROP TABLE diag.events", False, None),
    ("16384 OR 1=1", False, None),
])
def test_oid_must_be_a_plain_decimal_integer(monkeypatch, oid, accepted, literal):
    db = MetadataDB(oid=oid)

    result = run_describe(db, monkeypatch)

    # Whatever the catalog returns, the column list is never lost.
    assert result["ok"] is True and result["count"] == 2
    assert [row["column_name"] for row in result["columns"]] == ["id", "agent_name"]
    if accepted:
        assert result["comment_completed"] is True
        assert "a.attrelid = %s " % literal in db.sql_calls("col_description")[0]["sql"]
    else:
        assert db.comment_calls() == []
        assert "OID" in result["comment_error"]
        assert result["comment_incomplete"] is False
        assert result["timeouts"] == []


# ---------------------------------------------------------------------------
# 6. Regressions: list_tables / describe scope / run_select
# ---------------------------------------------------------------------------
def test_list_tables_still_lists_only_policy_tables(monkeypatch):
    db = MetadataDB(tables={"diag": ["agent_turn_fact", "secret", "tool_dimension"]})
    monkeypatch.setattr(server.jdbc, "query", db)

    result = server.list_tables()

    assert sorted(row["table_name"] for row in result["tables"]) == [
        "agent_turn_fact", "tool_dimension"]
    assert result["completed"] is True and result["timeouts"] == []
    assert result["metadata_timeout_ms"] == 10000
    assert result["deadline_ms"] == 30000
    assert all(call["kwargs"]["statement_timeout_ms"] == 10000 for call in db.calls)


def test_describe_still_rejects_out_of_scope_tables(monkeypatch):
    monkeypatch.setattr(server.jdbc, "query",
                        lambda *a, **k: pytest.fail("越权时不得查询元数据"))

    for schema, table in (("analytics", "dim_customer"), ("public", "users"),
                          ("diag", "secret"), ("pg_catalog", "pg_class")):
        with pytest.raises(ValueError) as err:
            server.describe_table(table, schema)
        assert str(err.value) == "TABLE_OUT_OF_SCOPE"


def test_run_select_keeps_using_the_policy_statement_timeout(monkeypatch):
    seen = {}

    def fake_explain(sql, search_path=None, statement_timeout_ms=None):
        seen["explain"] = statement_timeout_ms
        return {"Plan": {"Node Type": "Seq Scan", "Schema": "analytics",
                         "Relation Name": "fact_sales"}}

    def fake_query(sql, params=(), **kwargs):
        seen["query"] = sql
        seen["query_kwargs"] = kwargs
        return [{"n": 1}]

    monkeypatch.setattr(server.jdbc, "explain", fake_explain)
    monkeypatch.setattr(server.jdbc, "query", fake_query)

    result = server.run_select("SELECT count(*) AS n FROM analytics.fact_sales")

    assert result["ok"] is True and result["row_count"] == 1
    assert result["columns"] == ["n"]
    # run_select is untouched by the P0 change: the policy's 9000 ms wins over
    # the 10000 ms metadata cap, and the row limit still wraps the user SQL.
    assert seen["explain"] == 9000
    assert seen["query_kwargs"]["statement_timeout_ms"] == 9000
    assert seen["query"].rstrip().endswith("LIMIT 201")








