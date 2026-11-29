"""Phase I policy loading, validation and scope decisions."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
APP = REPO / "tools" / "dsdf-mcp"
sys.path.insert(0, str(APP))

import policy  # noqa: E402


def _write(tmp_path, **overrides):
    data = {
        "version": 1,
        "default_schema": "diag",
        "allow": ["diag.*"],
        "deny": [],
        "limits": {"max_rows": 200, "max_rows_hard": 1000,
                   "statement_timeout_ms": 15000},
        "sql": {"deny_schemas": ["pg_catalog", "information_schema", "public"]},
    }
    data.update(overrides)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_repository_template_is_loadable():
    loaded = policy.load_policy(
        REPO / "deploy" / "services" / "dsdf-mcp" / "policy.example.json")
    assert loaded.version == 1
    assert loaded.default_schema == "diag"
    assert loaded.allow == ("diag.*",)
    assert loaded.deny == ()
    assert loaded.max_rows == 200
    assert loaded.max_rows_hard == 1000
    assert loaded.statement_timeout_ms == 15000
    assert "pg_catalog" in loaded.deny_schemas
    assert loaded.allowed_schemas == ("diag",)
    assert loaded.search_path == ("diag",)


def test_default_and_overridden_deny_functions(tmp_path):
    loaded = policy.load_policy(_write(tmp_path))
    assert "pg_read_file" in loaded.deny_functions
    assert "pg_sleep" in loaded.deny_functions
    assert "jsonb_array_elements" in loaded.allow_functions

    custom = policy.load_policy(_write(tmp_path, sql={
        "deny_schemas": ["pg_catalog"], "deny_functions": [],
        "allow_functions": []}))
    assert custom.deny_functions == ()
    assert custom.allow_functions == ()


def test_allow_deny_and_scope_decisions(tmp_path):
    loaded = policy.load_policy(_write(
        tmp_path,
        allow=["diag.*", "analytics.fact_sales", "analytics.fact_sales"],
        deny=["diag.secret"]))

    assert loaded.allow == ("diag.*", "analytics.fact_sales")
    assert loaded.deny == ("diag.secret",)
    assert loaded.is_allowed("diag", "events") is True
    assert loaded.is_allowed("diag", "secret") is False
    assert loaded.is_allowed("analytics", "fact_sales") is True
    assert loaded.is_allowed("analytics", "dim_customer") is False
    assert loaded.allowed_schemas == ("diag", "analytics")
    assert loaded.search_path == ("diag", "analytics")


def test_search_path_puts_default_schema_first(tmp_path):
    loaded = policy.load_policy(_write(tmp_path, default_schema="analytics",
                                      allow=["diag.*", "analytics.*"]))
    assert loaded.allowed_schemas == ("diag", "analytics")
    assert loaded.search_path == ("analytics", "diag")


def test_empty_allow_denies_everything(tmp_path):
    loaded = policy.load_policy(_write(tmp_path, allow=[], default_schema=""))
    assert loaded.allow == ()
    assert loaded.allowed_schemas == ()
    assert loaded.search_path == ()
    assert loaded.is_allowed("diag", "events") is False


def test_system_and_denied_schemas(tmp_path):
    loaded = policy.load_policy(_write(tmp_path, allow=["diag.*", "public.*"]))
    assert loaded.is_denied_schema("pg_catalog") is True
    assert loaded.is_denied_schema("information_schema") is True
    assert loaded.is_denied_schema("pg_temp_3") is True
    assert loaded.is_denied_schema("") is True
    assert loaded.is_denied_schema("diag") is False
    assert loaded.allowed_schemas == ("diag",)
    assert loaded.is_allowed("public", "events") is False


@pytest.mark.parametrize("pattern", ["diag", "diag.*.*", "*.events", "diag.eve*",
                                     "diag.*.events", "di ag.events", "", "diag."])
def test_invalid_patterns_are_rejected(tmp_path, pattern):
    with pytest.raises(policy.PolicyError):
        policy.load_policy(_write(tmp_path, allow=[pattern]))


def test_invalid_values_are_rejected(tmp_path):
    with pytest.raises(policy.PolicyError):
        policy.load_policy(_write(tmp_path, allow="diag.*"))
    with pytest.raises(policy.PolicyError):
        policy.load_policy(_write(tmp_path, allow=[1]))
    with pytest.raises(policy.PolicyError):
        policy.load_policy(_write(tmp_path, limits={"max_rows": 0}))


def test_default_schema_must_be_inside_the_allowed_scope(tmp_path):
    for default_schema in ("analytics", "pg_catalog", ""):
        with pytest.raises(policy.PolicyError):
            policy.load_policy(_write(tmp_path, default_schema=default_schema))


def test_missing_or_malformed_files_are_rejected(tmp_path):
    with pytest.raises(policy.PolicyError):
        policy.load_policy(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(policy.PolicyError):
        policy.load_policy(bad)
    array = tmp_path / "array.json"
    array.write_text("[]", encoding="utf-8")
    with pytest.raises(policy.PolicyError):
        policy.load_policy(array)


def test_is_allowed_rejects_unsafe_names(tmp_path):
    loaded = policy.load_policy(_write(tmp_path))
    assert loaded.is_allowed("diag", "events;drop") is False
    assert loaded.is_allowed("diag.events", "x") is False
    assert loaded.is_allowed("", "events") is False
    assert loaded.is_allowed("diag", "") is False


def test_repository_template_has_no_row_filters():
    loaded = policy.load_policy(
        REPO / "deploy" / "services" / "dsdf-mcp" / "policy.example.json")
    assert loaded.row_filters == ()
    assert loaded.row_filter_tables == ()
    assert loaded.describe()["row_filters"] == []


def test_row_filters_are_parsed_and_deduplicated(tmp_path):
    loaded = policy.load_policy(_write(tmp_path, row_filters=[
        {"table": "diag.tool_dimension", "where": " category_code = 'runtime_control' "},
        {"table": "diag.*", "where": "is_pending = false"},
        {"table": "diag.*", "where": "is_pending = false"},
    ]))

    assert [item.pattern for item in loaded.row_filters] == [
        "diag.tool_dimension", "diag.*"]
    assert loaded.row_filters[0].where == "category_code = 'runtime_control'"
    assert loaded.row_filter_tables == ("diag.tool_dimension", "diag.*")
    assert loaded.describe()["row_filters"] == ["diag.tool_dimension", "diag.*"]


def test_row_filter_patterns_match_exact_and_schema_wildcards(tmp_path):
    loaded = policy.load_policy(_write(tmp_path, row_filters=[
        {"table": "diag.*", "where": "tenant = 'a'"},
        {"table": "diag.tool_dimension", "where": "is_pending = false"},
        {"table": "analytics.fact_sales", "where": "region = 'eu'"},
    ]))

    assert [item.where for item in loaded.row_filters_for({("diag", "tool_dimension")})] == [
        "tenant = 'a'", "is_pending = false"]
    assert [item.where for item in loaded.row_filters_for({("diag", "other")})] == [
        "tenant = 'a'"]
    assert loaded.row_filters_for({("analytics", "fact_sales")})[0].where == "region = 'eu'"
    assert loaded.row_filters_for({("analytics", "dim_customer")}) == ()
    assert loaded.row_filters_for(set()) == ()


@pytest.mark.parametrize("where", [
    "", "   ", "a = 1; SELECT 2", "a = 1 -- tail", "a = 1 /* tail */",
    "a = 1 */", "/* head */ a = 1",
])
def test_row_filter_where_rejects_separators_and_comments(tmp_path, where):
    with pytest.raises(policy.PolicyError):
        policy.load_policy(_write(
            tmp_path, row_filters=[{"table": "diag.*", "where": where}]))


@pytest.mark.parametrize("entry", [
    {"table": "diag.*"},
    {"table": "diag.*", "where": None},
    {"table": "diag.*", "where": 1},
    {"where": "a = 1"},
    {"table": "diag", "where": "a = 1"},
    {"table": "diag.*", "where": "a = 1", "note": "x"},
    "diag.*",
])
def test_row_filter_entries_are_validated(tmp_path, entry):
    with pytest.raises(policy.PolicyError):
        policy.load_policy(_write(tmp_path, row_filters=[entry]))
    with pytest.raises(policy.PolicyError):
        policy.load_policy(_write(tmp_path, row_filters={"table": "diag.*"}))

