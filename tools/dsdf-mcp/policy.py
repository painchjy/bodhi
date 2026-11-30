"""Policy file loading and table-scope decisions for dsdf-mcp (Phase I).

Phase I only answers one question: which ``schema.table`` pairs may the three
tools touch?  There is no API key, ticket, user or session context here; the
policy file is the single source of authorization truth.

Any load/validation problem raises :class:`PolicyError`; callers must stop the
service (fail closed) instead of falling back to an open scope.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

DEFAULT_POLICY_FILE = "/etc/dsdf-mcp-policy.json"
DEFAULT_MAX_ROWS = 200
DEFAULT_MAX_ROWS_HARD = 1000
DEFAULT_STATEMENT_TIMEOUT_MS = 15000

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Schemas that are never reachable, whatever the allow list says.
_SYSTEM_SCHEMAS = frozenset({
    "information_schema", "pg_catalog", "pg_toast", "pg_temp", "pg_toast_temp",
})

# Defense in depth: these functions can read server files, signal backends or
# block a session.  They are not table-scope checks by themselves and can be
# overridden through sql.deny_functions; a non-superuser DB account is still
# required because a name-based filter is not a SQL firewall.
DEFAULT_DENY_FUNCTIONS = (
    "current_setting",
    "dblink",
    "lo_export",
    "lo_import",
    "pg_cancel_backend",
    "pg_ls_dir",
    "pg_read_binary_file",
    "pg_read_file",
    "pg_reload_conf",
    "pg_rotate_logfile",
    "pg_sleep",
    "pg_stat_file",
    "pg_terminate_backend",
    "set_config",
)

# Built-in SRFs commonly used by analytical views.  They are allowed only in
# pg_catalog; a user-defined function with the same name in another schema is
# rejected.  Extend through sql.allow_functions if a trusted view needs more.
DEFAULT_ALLOW_FUNCTIONS = (
    "jsonb_array_elements",
    "jsonb_array_elements_text",
    "jsonb_each",
    "jsonb_each_text",
    "jsonb_object_keys",
    "jsonb_to_record",
    "jsonb_to_recordset",
    "regexp_split_to_table",
    "string_to_table",
    "unnest",
)


class PolicyError(ValueError):
    """Raised when the policy file is missing, malformed, or violates the rules."""


def _ident(value: Any, label: str) -> str:
    text = str(value if value is not None else "").strip()
    if not _IDENT.match(text):
        raise PolicyError("%s 必须是简单标识符：%r" % (label, value))
    return text.lower()


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PolicyError("%s 必须是正整数：%r" % (label, value))
    return int(value)


def _pattern(value: Any, label: str) -> tuple[str, str | None]:
    """Parse ``schema.*`` / ``schema.table``; ``None`` means "any table"."""
    if not isinstance(value, str):
        raise PolicyError("%s 每项必须是字符串：%r" % (label, value))
    text = value.strip()
    if text.count(".") != 1:
        raise PolicyError("%s 每项必须是 schema.* 或 schema.table：%r" % (label, value))
    schema, table = text.split(".", 1)
    schema = _ident(schema, "%s schema" % label)
    if table == "*":
        return schema, None
    return schema, _ident(table, "%s table" % label)


def _patterns(values: Any, label: str) -> tuple[tuple[str, str | None], ...]:
    if values is None:
        return ()
    if not isinstance(values, list):
        raise PolicyError("%s 必须是字符串数组" % label)
    out: list[tuple[str, str | None]] = []
    for item in values:
        parsed = _pattern(item, label)
        if parsed not in out:
            out.append(parsed)
    return tuple(out)


def _render(pattern: tuple[str, str | None]) -> str:
    schema, table = pattern
    return "%s.%s" % (schema, "*" if table is None else table)


def canonical_json(data: Any) -> str:
    """Stable JSON used for dynamic-policy scope hashes.

    ``sort_keys`` + compact separators make the digest independent of key order
    and whitespace, so re-formatting a policy file does not invalidate tickets.
    Phase I policy parsing/decisions do not use this helper.
    """
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# Phase I row filters are a result-level guard: the predicate is appended as a
# WHERE over the user result, so it must stay one self-contained boolean
# expression.  Statement separators and comment markers are rejected because
# they could escape that guard.
_FORBIDDEN_WHERE_TOKENS = (";", "--", "/*", "*/")


def _where(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise PolicyError("%s 必须是字符串" % label)
    text = value.strip()
    if not text:
        raise PolicyError("%s 不能为空" % label)
    for token in _FORBIDDEN_WHERE_TOKENS:
        if token in text:
            raise PolicyError("%s 不允许包含 %r" % (label, token))
    return text


@dataclass(frozen=True)
class RowFilter:
    """One ``row_filters`` entry: a table pattern plus a boolean predicate.

    ``where`` may contain sensitive literals, so it is never logged, never put
    in ``/health`` and never printed by selfcheck.
    """

    schema: str
    table: str | None
    where: str

    @property
    def pattern(self) -> str:
        return _render((self.schema, self.table))

    def matches(self, schema: str, table: str) -> bool:
        name = str(schema if schema is not None else "").strip().lower()
        relation = str(table if table is not None else "").strip().lower()
        if name != self.schema:
            return False
        return self.table is None or self.table == relation


def _row_filters(values: Any) -> tuple[RowFilter, ...]:
    if values is None:
        return ()
    if not isinstance(values, list):
        raise PolicyError("row_filters 必须是对象数组")
    out: list[RowFilter] = []
    for index, item in enumerate(values):
        label = "row_filters[%d]" % index
        if not isinstance(item, Mapping):
            raise PolicyError("%s 必须是 JSON 对象" % label)
        unknown = sorted(set(item) - {"table", "where"})
        if unknown:
            raise PolicyError("%s 包含未知字段：%s" % (label, ", ".join(unknown)))
        schema, table = _pattern(item.get("table"), "%s.table" % label)
        entry = RowFilter(schema=schema, table=table,
                          where=_where(item.get("where"), "%s.where" % label))
        if entry not in out:
            out.append(entry)
    return tuple(out)



@dataclass(frozen=True)
class Policy:
    """Validated, immutable view of one policy file."""

    version: int
    default_schema: str
    allow: tuple[str, ...]
    deny: tuple[str, ...]
    max_rows: int
    max_rows_hard: int
    statement_timeout_ms: int
    deny_schemas: tuple[str, ...]
    deny_functions: tuple[str, ...]
    allow_functions: tuple[str, ...]
    row_filters: tuple[RowFilter, ...] = ()

    # -- normalized accessors ------------------------------------------------

    @property
    def allow_patterns(self) -> tuple[tuple[str, str | None], ...]:
        return tuple(_pattern(item, "allow") for item in self.allow)

    @property
    def deny_patterns(self) -> tuple[tuple[str, str | None], ...]:
        return tuple(_pattern(item, "deny") for item in self.deny)

    @property
    def allowed_schemas(self) -> tuple[str, ...]:
        """Schemas worth looking at; system/deny schemas are dropped."""
        found: list[str] = []
        for schema, _table in self.allow_patterns:
            if schema in found or self.is_denied_schema(schema):
                continue
            found.append(schema)
        return tuple(found)

    @property
    def search_path(self) -> tuple[str, ...]:
        """``default_schema`` first, then the remaining allowed schemas."""
        schemas = self.allowed_schemas
        head = (self.default_schema,) if self.default_schema else ()
        return head + tuple(schema for schema in schemas if schema != self.default_schema)

    # -- decisions ----------------------------------------------------------

    def is_denied_schema(self, schema: str) -> bool:
        name = str(schema if schema is not None else "").strip().lower()
        if not name:
            return True
        if name in _SYSTEM_SCHEMAS or name.startswith("pg_"):
            return True
        return name in {item.lower() for item in self.deny_schemas}

    def is_allowed(self, schema: str, table: str) -> bool:
        """deny wins over allow; empty allow means "nothing"."""
        name = str(schema if schema is not None else "").strip().lower()
        relation = str(table if table is not None else "").strip().lower()
        if not _IDENT.match(name) or not _IDENT.match(relation):
            return False
        if self.is_denied_schema(name):
            return False
        if any(ps == name and (pt is None or pt == relation)
               for ps, pt in self.deny_patterns):
            return False
        return any(ps == name and (pt is None or pt == relation)
                   for ps, pt in self.allow_patterns)

    def row_filters_for(self,
                        relations: Iterable[tuple[str, str]]) -> tuple[RowFilter, ...]:
        """Row filters matching any scanned relation, in policy order.

        Order is the policy file order so the generated ``WHERE`` stays stable;
        duplicate predicates are already collapsed while parsing.
        """
        scanned = {(str(schema).strip().lower(), str(table).strip().lower())
                   for schema, table in relations}
        return tuple(item for item in self.row_filters
                     if any(item.matches(schema, table) for schema, table in scanned))

    @property
    def row_filter_tables(self) -> tuple[str, ...]:
        """Matched patterns only (no predicate text, safe to print/log)."""
        return tuple(item.pattern for item in self.row_filters)

    # -- reporting ----------------------------------------------------------

    def limits(self) -> dict[str, int]:
        return {"max_rows": self.max_rows, "max_rows_hard": self.max_rows_hard,
                "statement_timeout_ms": self.statement_timeout_ms}

    def describe(self) -> dict[str, Any]:
        return {"version": self.version, "default_schema": self.default_schema,
                "allow": list(self.allow), "deny": list(self.deny),
                "limits": self.limits(), "deny_schemas": list(self.deny_schemas),
                "deny_functions": list(self.deny_functions),
                "allow_functions": list(self.allow_functions),
                "allowed_schemas": list(self.allowed_schemas),
                "row_filters": list(self.row_filter_tables)}

    # -- construction -------------------------------------------------------

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], source: str = "") -> "Policy":
        if not isinstance(data, Mapping):
            raise PolicyError("策略必须是 JSON 对象：%s" % (source or "<memory>"))
        try:
            version = int(data.get("version", 1))
        except (TypeError, ValueError) as exc:
            raise PolicyError("version 必须是整数：%r" % (data.get("version"),)) from exc

        allow = _patterns(data.get("allow"), "allow")
        deny = _patterns(data.get("deny"), "deny")

        limits = data.get("limits") or {}
        if not isinstance(limits, Mapping):
            raise PolicyError("limits 必须是 JSON 对象")
        max_rows = _positive_int(limits.get("max_rows", DEFAULT_MAX_ROWS),
                                 "limits.max_rows")
        max_rows_hard = _positive_int(limits.get("max_rows_hard", DEFAULT_MAX_ROWS_HARD),
                                      "limits.max_rows_hard")
        statement_timeout_ms = _positive_int(
            limits.get("statement_timeout_ms", DEFAULT_STATEMENT_TIMEOUT_MS),
            "limits.statement_timeout_ms")

        raw_sql = data.get("sql") or {}
        if not isinstance(raw_sql, Mapping):
            raise PolicyError("sql 必须是 JSON 对象")
        raw_deny_schemas = raw_sql.get("deny_schemas") or []
        if not isinstance(raw_deny_schemas, list):
            raise PolicyError("sql.deny_schemas 必须是字符串数组")
        deny_schemas = tuple(_ident(item, "sql.deny_schemas") for item in raw_deny_schemas)
        raw_deny_functions = raw_sql.get("deny_functions")
        if raw_deny_functions is None:
            raw_deny_functions = DEFAULT_DENY_FUNCTIONS
        if not isinstance(raw_deny_functions, (list, tuple)):
            raise PolicyError("sql.deny_functions 必须是字符串数组")
        deny_functions = tuple(_ident(item, "sql.deny_functions")
                               for item in raw_deny_functions)
        raw_allow_functions = raw_sql.get("allow_functions")
        if raw_allow_functions is None:
            raw_allow_functions = DEFAULT_ALLOW_FUNCTIONS
        if not isinstance(raw_allow_functions, (list, tuple)):
            raise PolicyError("sql.allow_functions 必须是字符串数组")
        allow_functions = tuple(_ident(item, "sql.allow_functions")
                                for item in raw_allow_functions)

        raw_default = str(data.get("default_schema") or "").strip()
        default_schema = _ident(raw_default, "default_schema") if raw_default else ""
        row_filters = _row_filters(data.get("row_filters"))

        policy = cls(
            version=version,
            default_schema=default_schema,
            allow=tuple(_render(item) for item in allow),
            deny=tuple(_render(item) for item in deny),
            max_rows=max_rows,
            max_rows_hard=max_rows_hard,
            statement_timeout_ms=statement_timeout_ms,
            deny_schemas=deny_schemas,
            deny_functions=deny_functions,
            allow_functions=allow_functions,
            row_filters=row_filters,
        )
        # Empty allow == deny-all: nothing default_schema could point at, so only
        # a non-empty scope needs a matching default schema.
        if policy.allowed_schemas:
            if not default_schema:
                raise PolicyError("策略缺少 default_schema")
            if default_schema not in policy.allowed_schemas:
                raise PolicyError("default_schema 不在允许的 schema 集合内：%s"
                                  % default_schema)
        return policy


def load_policy(path: str | Path) -> Policy:
    """Read and validate one policy file; every failure raises PolicyError."""
    target = Path(str(path))
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise PolicyError("策略文件不存在：%s" % target) from exc
    except OSError as exc:
        raise PolicyError("策略文件无法读取：%s（%s）" % (target, exc.strerror or exc)) from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise PolicyError("策略文件 JSON 非法：%s（%s）" % (target, exc)) from exc
    return Policy.from_mapping(data, source=str(target))


