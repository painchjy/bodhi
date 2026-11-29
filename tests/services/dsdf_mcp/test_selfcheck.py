"""deploy/services/dsdf-mcp/selfcheck.py: policy parsing and optional DB checks."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[3]
APP = REPO / "tools" / "dsdf-mcp"
SELFCHECK = REPO / "deploy" / "services" / "dsdf-mcp" / "selfcheck.py"
sys.path.insert(0, str(APP))

_spec = importlib.util.spec_from_file_location("dsdf_selfcheck", SELFCHECK)
assert _spec and _spec.loader
selfcheck = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(selfcheck)


def _policy(tmp_path, allow=("diag.*", "analytics.fact_sales"), row_filters=None):
    payload = {
        "version": 2,
        "default_schema": "diag",
        "allow": list(allow),
        "deny": [],
        "limits": {"max_rows": 100, "max_rows_hard": 300, "statement_timeout_ms": 5000},
        "sql": {"deny_schemas": ["pg_catalog", "information_schema", "public"]},
    }
    if row_filters is not None:
        payload["row_filters"] = row_filters
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _fake_environment(monkeypatch):
    monkeypatch.setattr(selfcheck.jdbc, "load_config", lambda: SimpleNamespace(
        host="dws.example", port=5432, database="warehouse"))
    monkeypatch.setattr(selfcheck.jdbc, "validate_config", lambda config: None)
    monkeypatch.setattr(selfcheck.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="/opt/java/bin/java\n", stderr=""))
    monkeypatch.setattr(selfcheck.shutil, "which", lambda name: "/usr/bin/" + str(name))
    monkeypatch.delitem(sys.modules, "ke_db", raising=False)


def test_main_parses_policy_and_reports_scope(tmp_path, monkeypatch, capsys):
    _fake_environment(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["selfcheck.py", "--policy", str(_policy(tmp_path))])

    assert selfcheck.main() == 0
    out = capsys.readouterr().out
    assert 'allow：["diag.*", "analytics.fact_sales"]' in out
    assert "max_rows_hard" in out
    assert "policy file parsed" in out


def test_main_fails_when_policy_is_missing(tmp_path, monkeypatch, capsys):
    _fake_environment(monkeypatch)
    monkeypatch.setattr(sys, "argv",
                        ["selfcheck.py", "--policy", str(tmp_path / "missing.json")])

    assert selfcheck.main() != 0
    assert "✗ policy file parsed" in capsys.readouterr().out


def test_main_prints_row_filter_patterns_without_predicates(tmp_path, monkeypatch, capsys):
    _fake_environment(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["selfcheck.py", "--policy", str(_policy(
        tmp_path,
        row_filters=[{"table": "diag.*", "where": "tenant = 'secret-co'"},
                     {"table": "diag.events", "where": "is_pending = false"}]))])

    assert selfcheck.main() == 0
    out = capsys.readouterr().out
    assert 'row_filters（2 条，仅 pattern）：["diag.*", "diag.events"]' in out
    assert "✓ row filters inside allowed scope" in out
    assert "secret-co" not in out
    assert "is_pending" not in out


def test_row_filters_outside_the_allowed_scope_are_flagged(tmp_path):
    active = selfcheck.policy.load_policy(_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "a = 1"},
        {"table": "analytics.dim_customer", "where": "b = 2"},
        {"table": "public.*", "where": "c = 3"},
    ]))
    checks = dict((label, (ok, detail))
                  for label, ok, detail in selfcheck._row_filter_checks(active))

    ok, detail = checks["row filters inside allowed scope"]
    assert ok is False
    assert "analytics.dim_customer" in detail
    assert "public.*" in detail
    assert "a = 1" not in detail
    assert "c = 3" not in detail

    inside = selfcheck.policy.load_policy(_policy(tmp_path, row_filters=[
        {"table": "diag.*", "where": "a = 1"},
        {"table": "analytics.fact_sales", "where": "b = 2"},
    ]))
    assert selfcheck._row_filter_checks(inside) == [
        ("row filters inside allowed scope", True, "")]



def test_check_db_verifies_tables_privileges_and_schemas(tmp_path, monkeypatch):
    active = selfcheck.policy.load_policy(_policy(tmp_path))
    calls = []

    def fake_query(sql, params=(), **kwargs):
        calls.append((sql, params))
        if "information_schema.tables" in sql:
            return [{"found": "1"}] if params == ("analytics", "fact_sales") else []
        if "has_table_privilege" in sql:
            return [{"allowed": "f"}]
        return [{"found": "1"}]

    monkeypatch.setattr(selfcheck.jdbc, "query", fake_query)
    checks = dict((label, (ok, detail)) for label, ok, detail in selfcheck._check_db(active))

    assert checks["analytics.fact_sales 存在"] == (True, "")
    assert checks["analytics.fact_sales 可 SELECT"] == (False, "当前账号没有 SELECT 权限")
    assert checks["schema diag 存在"] == (True, "")
    assert ("SELECT 1 AS found FROM information_schema.schemata WHERE schema_name=?",
            ("diag",)) in calls


def test_check_db_rejects_superuser(tmp_path, monkeypatch):
    active = selfcheck.policy.load_policy(_policy(tmp_path))

    def fake_query(sql, params=(), **kwargs):
        if "pg_roles" in sql:
            return [{"rolsuper": "t"}]
        if "has_table_privilege" in sql:
            return [{"allowed": "t"}]
        return [{"found": "1"}]

    monkeypatch.setattr(selfcheck.jdbc, "query", fake_query)
    checks = dict((label, (ok, detail)) for label, ok, detail in selfcheck._check_db(active))
    assert checks["DB account is not superuser"] == (
        False, "superuser 可绕过表级策略；请改用只读普通账号")


def test_check_db_reports_connection_failures_without_secrets(tmp_path, monkeypatch):
    active = selfcheck.policy.load_policy(_policy(tmp_path))

    def broken(sql, params=(), **kwargs):
        raise RuntimeError("login failed")

    monkeypatch.setattr(selfcheck.jdbc, "query", broken)
    checks = selfcheck._check_db(active)
    assert checks[-1][0] == "策略与数据库核对"
    assert checks[-1][1] is False
