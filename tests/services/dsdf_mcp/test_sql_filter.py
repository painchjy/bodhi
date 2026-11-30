"""Phase II-B: required WHERE predicates for policy row filters (sqlglot)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tools" / "dsdf-mcp"))

import sql_filter  # noqa: E402
from policy import RowFilter  # noqa: E402

TENANT = RowFilter(schema="public", table="custom_agents", where="tenant_id = 10000")
RELATIONS = {("public", "custom_agents")}


def _check(sql: str, filters=(TENANT,), relations=RELATIONS, tenant_id=""):
    return sql_filter.check(sql, list(filters), relations, tenant_id=tenant_id)


def test_single_table_requires_the_predicate():
    assert _check("SELECT * FROM public.custom_agents") == [
        "public.custom_agents requires tenant_id = 10000"]
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id = 10000") == []
    assert _check("SELECT * FROM public.custom_agents c "
                  "WHERE c.tenant_id = 10000") == []


def test_a_different_or_wider_predicate_is_not_satisfied():
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id = 10001")
    assert _check("SELECT * FROM public.custom_agents "
                  "WHERE tenant_id IN (10000, 20000)")
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id = 10000 "
                  "OR tenant_id = 20000")
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id IN (10000)") == []


def test_every_alias_of_a_join_must_be_filtered():
    sql = ("SELECT * FROM public.custom_agents a JOIN public.custom_agents b "
           "ON a.id = b.id WHERE a.tenant_id = 10000")
    assert _check(sql) == [
        "public.custom_agents [b] requires tenant_id = 10000"]

    both = sql + " AND b.tenant_id = 10000"
    assert _check(both) == []

    in_on = ("SELECT * FROM public.custom_agents a JOIN public.custom_agents b "
             "ON a.id = b.id AND b.tenant_id = 10000 WHERE a.tenant_id = 10000")
    assert _check(in_on) == []


def test_join_tenant_id_equality_propagates_to_the_other_alias():
    sql = ("SELECT * FROM public.custom_agents a JOIN public.custom_agents b "
           "ON a.tenant_id = b.tenant_id WHERE a.tenant_id = 10000")
    assert _check(sql) == []
    # Propagation follows the column: another column is not a tenant restriction.
    assert _check("SELECT * FROM public.custom_agents a JOIN public.custom_agents b "
                  "ON a.id = b.id WHERE a.tenant_id = 10000") != []


def test_unqualified_column_is_not_enough_when_several_relations_are_in_scope():
    sql = ("SELECT * FROM public.custom_agents a JOIN public.custom_agents b "
           "ON a.id = b.id WHERE tenant_id = 10000")
    messages = _check(sql)
    assert messages and all("qualify the column with the alias" in text
                            for text in messages)


def test_subquery_and_cte_scopes_are_checked_separately():
    assert _check("SELECT * FROM (SELECT * FROM public.custom_agents) s")
    assert _check("SELECT * FROM (SELECT * FROM public.custom_agents "
                  "WHERE tenant_id = 10000) s") == []
    assert _check("WITH c AS (SELECT * FROM public.custom_agents) SELECT * FROM c")
    assert _check("WITH c AS (SELECT * FROM public.custom_agents "
                  "WHERE tenant_id = 10000) SELECT count(*) FROM c") == []
    # One filtered and one unfiltered branch of a UNION still fails.
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id = 10000 "
                  "UNION ALL SELECT * FROM public.custom_agents")


def test_aggregate_group_distinct_limit_are_allowed_once_filtered():
    for sql in ("SELECT count(*) FROM public.custom_agents WHERE tenant_id = 10000",
                "SELECT tenant_id, count(*) FROM public.custom_agents "
                "WHERE tenant_id = 10000 GROUP BY tenant_id",
                "SELECT DISTINCT tenant_id FROM public.custom_agents "
                "WHERE tenant_id = 10000 LIMIT 5",
                "SELECT * FROM public.custom_agents WHERE tenant_id = 10000 LIMIT 5"):
        assert _check(sql) == []


def test_messages_name_the_relation_alias_and_predicate():
    messages = _check("SELECT * FROM public.custom_agents x")
    assert messages == ["public.custom_agents [x] requires tenant_id = 10000"]
    assert _check("SELECT * FROM custom_agents") == [
        "public.custom_agents requires tenant_id = 10000"]


def test_a_schema_wildcard_filter_covers_every_table_of_that_schema():
    wildcard = RowFilter(schema="public", table=None, where="tenant_id = 10000")
    assert _check("SELECT * FROM public.custom_agents", [wildcard]) == [
        "public.custom_agents requires tenant_id = 10000"]
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id = 10000",
                  [wildcard]) == []


def test_tenant_id_placeholder_is_filled_from_the_call_argument():
    item = RowFilter(schema="public", table="custom_agents",
                     where="tenant_id = :tenant_id")
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id = 'acme'",
                  [item], tenant_id="acme") == []
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id = 10000",
                  [item], tenant_id="10000") == []
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id = 20000",
                  [item], tenant_id="10000")
    with pytest.raises(sql_filter.RowFilterInvalid):
        _check("SELECT * FROM public.custom_agents", [item])

    dollar = RowFilter(schema="public", table="custom_agents",
                       where="tenant_id = $tenant_id")
    assert _check("SELECT * FROM public.custom_agents WHERE tenant_id = 7",
                  [dollar], tenant_id="7") == []


def test_placeholders_are_quoted_and_other_names_are_rejected():
    assert sql_filter.resolve_placeholders("tenant_id = :tenant_id", "3007") == \
        "tenant_id = 3007"
    assert sql_filter.resolve_placeholders("code = :tenant_id", "a'b") == \
        "code = 'a''b'"
    with pytest.raises(sql_filter.RowFilterInvalid):
        sql_filter.resolve_placeholders("tenant_id = :user_id", "10000")


def test_unsupported_predicate_shapes_fail_closed():
    for where in ("amount > 10", "lower(name) = 'x'", "a = 1 OR b = 2",
                  "tenant_id = coalesce(1, 2)", "true", ""):
        item = RowFilter(schema="public", table="custom_agents", where=where)
        with pytest.raises(sql_filter.RowFilterInvalid):
            _check("SELECT * FROM public.custom_agents", [item])


def test_unparsable_sql_fails_closed():
    with pytest.raises(sql_filter.RowFilterInvalid):
        _check("SELECT * FROM WHERE")


def test_relation_without_a_query_occurrence_is_refused():
    """planner expansion (view) hides the base table from the SQL text."""
    messages = _check("SELECT * FROM public.agents_view")
    assert len(messages) == 1
    assert messages[0].startswith("public.custom_agents requires tenant_id = 10000")
    assert "cannot be verified" in messages[0]


def test_no_filters_means_no_parsing_at_all():
    assert _check("SELECT * FROM WHERE", filters=()) == []
