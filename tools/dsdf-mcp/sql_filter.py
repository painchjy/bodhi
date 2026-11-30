"""Required-predicate enforcement for policy ``row_filters`` (Phase II-B).

Phase I appended the policy predicate as a ``WHERE`` over the user result.  That
guard forced every query to keep rows one-for-one (no aggregation, no
``LIMIT``) and could not express per-alias predicates.  Phase II-B changes the
meaning of ``row_filters``: **every occurrence of a filtered relation must carry
the predicate itself**, in its own ``WHERE`` or ``JOIN ... ON``:

    SELECT * FROM public.custom_agents                       -- denied
    SELECT * FROM public.custom_agents WHERE tenant_id=10000 -- allowed
    SELECT * FROM t a JOIN t b ON a.id=b.id
      WHERE a.tenant_id=10000 AND b.tenant_id=10000          -- allowed
    SELECT * FROM t a JOIN t b ON a.tenant_id=b.tenant_id
      WHERE a.tenant_id=10000                                -- allowed (propagated)
    SELECT * FROM (SELECT * FROM t) s                        -- denied (inner scope)
    WITH c AS (SELECT * FROM t) SELECT * FROM c              -- denied (inner scope)

Scope analysis uses :mod:`sqlglot` (pure Python, no other dependency).  Each
``SELECT``/``UNION`` scope reports its base tables, aliases, ``WHERE`` and join
``ON`` expressions.  Supported atoms are ``col = literal``, ``col IN (...)`` and
``col IS NULL``; column equalities (``a.col = b.col``) propagate a satisfied
predicate to the other side.  Anything that cannot be proven is a denial:
unsupported predicate shapes (``OR``, ``>``, functions), unparsable SQL, an
unfiltered scope, or a filtered relation the planner reaches without a
corresponding query occurrence (e.g. through a view).

The module never executes SQL and never logs predicate text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable, Sequence

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from policy import RowFilter

DIALECT = "postgres"
# ``IS NULL`` is not an equality, so it gets its own value token and never
# matches a literal.
NULL_TOKEN = "<null>"
_NUMERIC = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?$")
# Only the caller's own tenant id can be substituted; anything else would need a
# data source this service does not have.
PLACEHOLDER_NAMES = ("tenant_id",)
_PLACEHOLDER = re.compile(r"[:$]\{?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}?")


class RowFilterInvalid(ValueError):
    """The policy predicate (or the SQL) cannot be analysed: fail closed."""


@dataclass(frozen=True)
class PredicateAtom:
    """One conjunct of a policy predicate: a column restricted to a value set."""

    column: str
    values: frozenset[str]


@dataclass(frozen=True)
class Predicate:
    """A parsed policy predicate: all atoms must hold (``AND``)."""

    where: str
    atoms: tuple[PredicateAtom, ...]


@dataclass(frozen=True)
class _Source:
    """One base-table occurrence inside a query scope."""

    ref: str
    name: str
    schema: str
    alias: str



# -- policy predicate -------------------------------------------------------


def _quote(value: str) -> str:
    """Render a placeholder value as a SQL literal (numbers stay numbers)."""
    text = str(value).strip()
    if _NUMERIC.match(text):
        return text
    return "'%s'" % text.replace("'", "''")


def resolve_placeholders(where: str, tenant_id: str = "") -> str:
    """Replace ``:tenant_id`` / ``$tenant_id`` with the calling subject's value."""
    values = {"tenant_id": str(tenant_id or "").strip()}

    def replace(match: re.Match) -> str:
        name = match.group("name").lower()
        if name not in PLACEHOLDER_NAMES:
            raise RowFilterInvalid(
                "row filter uses the unsupported placeholder %s" % match.group(0))
        value = values.get(name, "")
        if not value:
            raise RowFilterInvalid(
                "row filter placeholder %s needs the tenant_id call argument"
                % match.group(0))
        return _quote(value)

    return _PLACEHOLDER.sub(replace, str(where))


def _literal_value(node: Any) -> str | None:
    """Canonical token for a scalar literal; ``None`` when it is not one."""
    if isinstance(node, exp.Paren):
        return _literal_value(node.this)
    if isinstance(node, exp.Boolean):
        return "bool:%s" % ("true" if node.this else "false")
    if isinstance(node, exp.Neg):
        inner = _literal_value(node.this)
        return "num:-%s" % inner[4:] if inner and inner.startswith("num:") else None
    if isinstance(node, exp.Literal):
        if node.is_string:
            return "str:%s" % node.this
        try:
            return "num:%s" % format(Decimal(str(node.this)).normalize(), "f")
        except Exception:  # noqa: BLE001 - defensive: unreadable number
            return "num:%s" % node.this
    return None


def _conjuncts(node: Any) -> list[Any]:
    """Split an ``AND`` chain; everything else is returned unchanged.

    ``OR``/``NOT`` branches deliberately stay opaque: a predicate inside them
    does not restrict the result set, so it must not count as satisfied.
    """
    out: list[Any] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, exp.Paren):
            stack.append(current.this)
        elif isinstance(current, exp.And):
            stack.append(current.this)
            stack.append(current.expression)
        else:
            out.append(current)
    return out


def _atoms(node: Any, where: str) -> list[PredicateAtom]:
    atoms: list[PredicateAtom] = []
    for part in _conjuncts(node):
        if isinstance(part, exp.EQ):
            left, right = part.this, part.expression
            left_value, right_value = _literal_value(left), _literal_value(right)
            if isinstance(left, exp.Column) and right_value is not None:
                atoms.append(PredicateAtom(str(left.name).lower(),
                                           frozenset({right_value})))
                continue
            if isinstance(right, exp.Column) and left_value is not None:
                atoms.append(PredicateAtom(str(right.name).lower(),
                                           frozenset({left_value})))
                continue
            raise RowFilterInvalid(
                "row filter %r is not a supported equality" % where)
        if isinstance(part, exp.In):
            values = {value for value in (_literal_value(item)
                                          for item in part.expressions) if value}
            if not isinstance(part.this, exp.Column) \
                    or not values or len(values) != len(part.expressions):
                raise RowFilterInvalid(
                    "row filter %r must list literals in col IN (...)" % where)
            atoms.append(PredicateAtom(str(part.this.name).lower(), frozenset(values)))
            continue
        if isinstance(part, exp.Is) and isinstance(part.this, exp.Column) \
                and isinstance(part.expression, exp.Null):
            atoms.append(PredicateAtom(str(part.this.name).lower(),
                                       frozenset({NULL_TOKEN})))
            continue
        raise RowFilterInvalid(
            "row filter %r is not supported (use col = literal, col IN (...) or "
            "col IS NULL, combined with AND)" % where)
    if not atoms:
        raise RowFilterInvalid("row filter %r has no usable predicate" % where)
    return atoms


def compile_where(where: str, tenant_id: str = "") -> Predicate:
    """Parse one policy ``where`` into atoms; raises :class:`RowFilterInvalid`."""
    text = resolve_placeholders(where, tenant_id)
    try:
        node = sqlglot.parse_one(text, dialect=DIALECT)
    except SqlglotError as exc:
        raise RowFilterInvalid("row filter %r cannot be parsed: %s"
                               % (where, str(exc).splitlines()[0][:160])) from exc
    if node is None:
        raise RowFilterInvalid("row filter %r cannot be parsed" % where)
    return Predicate(where=str(where), atoms=tuple(_atoms(node, where)))


# -- query scope analysis ---------------------------------------------------


def _parse(sql: str) -> Any:
    try:
        tree = sqlglot.parse_one(sql, dialect=DIALECT)
    except SqlglotError as exc:
        raise RowFilterInvalid(
            "the query cannot be parsed for row-filter checking: %s"
            % str(exc).splitlines()[0][:160]) from exc
    if tree is None:
        raise RowFilterInvalid("the query cannot be parsed for row-filter checking")
    return tree


def _sources(scope: Any) -> dict[str, _Source]:
    """Base-table occurrences of one scope, keyed by the name SQL must qualify."""
    found: dict[str, _Source] = {}
    for key, source in (scope.sources or {}).items():
        if not isinstance(source, exp.Table):
            continue  # CTE / derived table: its own scope is checked separately
        ref = str(key or source.alias_or_name or source.name).strip().lower()
        if not ref:
            raise RowFilterInvalid("a table reference in the query has no name")
        found[ref] = _Source(ref=ref, name=str(source.name).strip().lower(),
                             schema=str(source.db or "").strip().lower(),
                             alias=str(source.alias or "").strip().lower())
    return found


def _target(column: Any, sources: dict[str, _Source], single: str | None,
            ambiguous: set[str]) -> tuple[str, str] | None:
    """Resolve a column occurrence to ``(ref, column)``; ``None`` == unknown."""
    name = str(column.name).strip().lower()
    qualifier = str(column.table or "").strip().lower()
    database = str(column.db or "").strip().lower()
    if qualifier:
        source = sources.get(qualifier)
        if source is None:
            return None  # qualified by a CTE/derived table: not a base table
        if database and source.schema and database != source.schema:
            return None
        return (qualifier, name)
    if single is not None:
        return (single, name)
    # Several relations in one scope: an unqualified column cannot be pinned to
    # one of them, so it never satisfies a policy predicate.
    ambiguous.add(name)
    return None


def _facts(scope: Any, sources: dict[str, _Source],
           single: str | None) -> tuple[dict[tuple[str, str], set[str]],
                                        list[tuple[tuple[str, str], tuple[str, str]]],
                                        set[str]]:
    """Collect literal assignments, column equalities and ambiguous columns."""
    assignments: dict[tuple[str, str], set[str]] = {}
    edges: list[tuple[tuple[str, str], tuple[str, str]]] = []
    ambiguous: set[str] = set()

    expressions: list[Any] = []
    where = scope.expression.args.get("where")
    if isinstance(where, exp.Where):
        expressions.append(where.this)
    for join in scope.expression.args.get("joins") or []:
        on = join.args.get("on")
        if isinstance(on, exp.Expression):
            expressions.append(on)

    def assign(column: Any, values: Iterable[str]) -> None:
        key = _target(column, sources, single, ambiguous)
        if key is not None:
            assignments.setdefault(key, set()).update(values)

    for node in expressions:
        for part in _conjuncts(node):
            if isinstance(part, exp.EQ):
                left, right = part.this, part.expression
                left_value, right_value = _literal_value(left), _literal_value(right)
                if isinstance(left, exp.Column) and right_value is not None:
                    assign(left, (right_value,))
                elif isinstance(right, exp.Column) and left_value is not None:
                    assign(right, (left_value,))
                elif isinstance(left, exp.Column) and isinstance(right, exp.Column):
                    start = _target(left, sources, single, ambiguous)
                    end = _target(right, sources, single, ambiguous)
                    if start is not None and end is not None:
                        edges.append((start, end))
                continue
            if isinstance(part, exp.In) and isinstance(part.this, exp.Column):
                values = [value for value in (_literal_value(item)
                                              for item in part.expressions) if value]
                if values:
                    assign(part.this, values)
                continue
            if isinstance(part, exp.Is) and isinstance(part.this, exp.Column) \
                    and isinstance(part.expression, exp.Null):
                assign(part.this, (NULL_TOKEN,))
    return assignments, edges, ambiguous


def _propagate(values: dict[tuple[str, str], set[str]],
               edges: Sequence[tuple[tuple[str, str], tuple[str, str]]]) -> None:
    """``a.tid = b.tid`` moves a satisfied ``tenant_id`` restriction to ``b``."""
    if not edges:
        return
    changed = True
    while changed:
        changed = False
        for left, right in edges:
            if left[1] != right[1]:
                continue  # an equality on a different column says nothing
            for source, target in ((left, right), (right, left)):
                known = values.get(source)
                if not known:
                    continue
                current = values.setdefault(target, set())
                extra = known - current
                if extra:
                    current.update(extra)
                    changed = True


def _resolve_schema(source: _Source, relations: set[tuple[str, str]]) -> str:
    """Schema for an unqualified reference: the plan's only match, else empty."""
    if source.schema:
        return source.schema
    candidates = {schema for schema, table in relations if table == source.name}
    return next(iter(candidates)) if len(candidates) == 1 else ""


def _applies(item: RowFilter, source: _Source, schema: str) -> bool:
    """Does this policy filter govern that base-table occurrence?"""
    if item.table is not None and item.table != source.name:
        return False
    return not schema or item.schema == schema


def _message(schema: str, source: _Source, item: RowFilter, hint: str = "") -> str:
    relation = "%s.%s" % (schema or "?", source.name)
    framed = ("%s [%s]" % (relation, source.alias) if source.alias
              and source.alias != source.name else relation)
    text = "%s requires %s" % (framed, item.where)
    return text + (" (%s)" % hint if hint else "")


def _check_scope(scope: Any, items: Sequence[RowFilter],
                 predicates: Sequence[Predicate], relations: set[tuple[str, str]],
                 applied: list[bool]) -> list[str]:
    sources = _sources(scope)
    if not sources:
        return []  # UNION wrapper / scope over CTEs only
    single = next(iter(sources)) if len(scope.sources or {}) == 1 else None
    assignments, edges, ambiguous = _facts(scope, sources, single)
    _propagate(assignments, edges)

    violations: list[str] = []
    for ref, source in sources.items():
        schema = _resolve_schema(source, relations)
        for index, (item, predicate) in enumerate(zip(items, predicates)):
            if not _applies(item, source, schema):
                continue
            applied[index] = True
            for atom in predicate.atoms:
                satisfied = assignments.get((ref, atom.column)) or set()
                if satisfied and satisfied <= set(atom.values):
                    continue
                hint = ("qualify the column with the alias when the scope has "
                        "several relations" if atom.column in ambiguous else "")
                violations.append(_message(schema, source, item, hint))
    return violations


def check(sql: str, items: Sequence[RowFilter],
          relations: Iterable[tuple[str, str]] = (),
          tenant_id: str = "") -> list[str]:
    """Verify the required predicates; ``[]`` means the query may run.

    ``relations`` are the ``(schema, table)`` pairs the database reported in its
    plan.  They disambiguate unqualified references and make the check fail
    closed when a filtered relation is only reachable through a view (there is
    no query occurrence whose ``WHERE``/``ON`` could be inspected).  Raises
    :class:`RowFilterInvalid` when the policy predicate or the query cannot be
    analysed.
    """
    filters = list(items)
    if not filters:
        return []
    predicates = [compile_where(item.where, tenant_id) for item in filters]
    tree = _parse(sql)
    plan_relations = {(str(schema).strip().lower(), str(table).strip().lower())
                      for schema, table in relations}
    applied = [False] * len(filters)
    violations: list[str] = []
    for scope in traverse_scope(tree):
        violations.extend(_check_scope(scope, filters, predicates,
                                       plan_relations, applied))
    for index, item in enumerate(filters):
        if applied[index]:
            continue
        violations.append(
            "%s requires %s (the relation is reached without a query occurrence, "
            "e.g. through a view, so the predicate cannot be verified)"
            % (item.pattern, item.where))
    # Stable order, but each (relation, alias, predicate) is reported once.
    seen: set[str] = set()
    unique: list[str] = []
    for text in violations:
        if text not in seen:
            seen.add(text)
            unique.append(text)
    return unique

