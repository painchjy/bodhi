"""DSDF DWS read-only analytics MCP using an independent PostgreSQL JDBC connection."""
from __future__ import annotations

import argparse
import datetime as dt
import hmac
import json
import logging
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping

import context as caller_context
import dynamic_policy
import jdbc
import sql_filter
import sql_scope
import ticket as ticket_mod
from dynamic_policy import DynamicPolicyError, DynamicPolicyRegistry
from policy import DEFAULT_DENY_FUNCTIONS, DEFAULT_POLICY_FILE, Policy, PolicyError, load_policy

SERVER_NAME = "dsdf-mcp"
SERVER_VERSION = "0.6.1"
PROTOCOL = "2024-11-05"
DEFAULT_PORT = 8772
DEFAULT_TICKET_MAX_TTL = 900
API_KEY_HEADER = "X-DSDF-API-Key"
CONTEXT_HEADER = "X-Bodhi-Context"
# Hard rules: no policy (fixed or dynamic) can remove these.
HARD_DENY_FUNCTIONS = DEFAULT_DENY_FUNCTIONS
HARD_MAX_ROWS = 1000
DEFAULT_LIST_LIMIT = 500
HARD_LIST_LIMIT = 2000
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy|"
    r"call|do|merge|vacuum|analyze)\b", re.I)

LOGGER = logging.getLogger(SERVER_NAME)
# Phase I: the policy file is the only authorization source. None == deny all.
POLICY: Policy | None = None
# Kept for /health so operators can tell a new process from a stale listener.
POLICY_FILE = ""
# Phase II: service credential, signed caller context and scope tickets.
API_KEY = ""
CONTEXT_SECRET = ""
TICKET_SECRET = ""
TICKET_MAX_TTL = DEFAULT_TICKET_MAX_TTL
DYNAMIC_REGISTRY = DynamicPolicyRegistry()
DYNAMIC_POLICIES_FILE = ""


def configure_policy(path: str | Path) -> Policy:
    """Load a policy file and make it the active scope (fail closed on error)."""
    global POLICY, POLICY_FILE
    POLICY = load_policy(path)
    POLICY_FILE = str(path)
    return POLICY


def set_policy(policy: Policy | None) -> None:
    global POLICY
    POLICY = policy


def _active_policy() -> Policy:
    if POLICY is None:
        raise ValueError("POLICY_NOT_CONFIGURED")
    return POLICY


def configure_security(environ: Mapping[str, str] | None = None) -> dict:
    """Read the Phase II service credentials from the environment (or mapping).

    Empty values keep Phase I behaviour: no API key check, no ticket issuance.
    Secrets are never logged or exposed through ``/health``.
    """
    global API_KEY, CONTEXT_SECRET, TICKET_SECRET, TICKET_MAX_TTL
    env = os.environ if environ is None else environ
    API_KEY = str(env.get("DSDF_API_KEY", "") or "").strip()
    CONTEXT_SECRET = str(env.get("DSDF_CONTEXT_SECRET", "") or "").strip()
    TICKET_SECRET = str(env.get("DSDF_TICKET_SECRET", "") or "").strip()
    raw_ttl = str(env.get("DSDF_TICKET_MAX_TTL", "") or "").strip()
    TICKET_MAX_TTL = (int(raw_ttl) if raw_ttl.isdigit() and int(raw_ttl) > 0
                      else DEFAULT_TICKET_MAX_TTL)
    return security_status()


def security_status() -> dict:
    """Boolean-only view for ``/health`` and startup logs (never the secrets).

    Since Phase II-A the caller subject travels in tool arguments, so tickets
    need ``DSDF_TICKET_SECRET`` only.  ``DSDF_CONTEXT_SECRET`` still enables the
    (future) signed ``X-Bodhi-Context`` header path and is reported separately.
    """
    return {"api_key_required": bool(API_KEY),
            "ticket_enabled": bool(TICKET_SECRET),
            "context_header_enabled": bool(CONTEXT_SECRET)}


def configure_dynamic_policies(path: str | Path | None = None,
                               environ: Mapping[str, str] | None = None
                               ) -> DynamicPolicyRegistry:
    """Load the dynamic policy registry; keep the fixed policy on any error.

    A missing file simply means "no dynamic policies" (Phase I keeps working).
    A malformed file is fail-closed for tickets only: the registry stays empty,
    ``request_scope_ticket`` answers ``DYNAMIC_POLICY_NOT_CONFIGURED`` and the
    fixed policy still serves the three read-only tools.
    """
    global DYNAMIC_REGISTRY, DYNAMIC_POLICIES_FILE
    env = os.environ if environ is None else environ
    DYNAMIC_POLICIES_FILE = DynamicPolicyRegistry.resolve_path(path, env)
    try:
        DYNAMIC_REGISTRY = DynamicPolicyRegistry.load(DYNAMIC_POLICIES_FILE)
    except (DynamicPolicyError, PolicyError, OSError) as exc:
        DYNAMIC_REGISTRY = DynamicPolicyRegistry.empty(source=DYNAMIC_POLICIES_FILE,
                                                       error=str(exc))
    return DYNAMIC_REGISTRY


@dataclass(frozen=True)
class EffectivePolicy:
    """The policy actually used by one tool call, plus its provenance."""

    policy: Policy
    source: str = "fixed"
    ticket_jti: str = ""
    policy_id: str = ""
    policy_version: int = 0


# Ticket-side names for registry failures (docs §4 error codes).
_TICKET_POLICY_CODES = {
    "DYNAMIC_POLICY_NOT_CONFIGURED": "TICKET_POLICY_NOT_FOUND",
    "DYNAMIC_POLICY_NOT_FOUND": "TICKET_POLICY_NOT_FOUND",
    "DYNAMIC_POLICY_VERSION_CHANGED": "TICKET_POLICY_VERSION_CHANGED",
    "DYNAMIC_POLICY_DISABLED": "TICKET_POLICY_DISABLED",
}


def _resolve_policy(ticket: str = "", context: Any = None) -> EffectivePolicy:
    """Pick the effective policy for this call.

    * no ticket            -> fixed policy (Phase I behaviour, source="fixed");
    * valid ticket         -> the bound dynamic policy replaces the fixed one;
    * ticket invalid/stale -> raise; never fall back to the fixed policy.
    """
    token = str(ticket if ticket is not None else "").strip()
    if not token:
        fixed = _active_policy()
        return EffectivePolicy(policy=fixed, source="fixed",
                               policy_version=fixed.version)
    if not TICKET_SECRET:
        raise ValueError("TICKET_INVALID: ticket verification is not configured")
    if context is None:
        raise ValueError("TICKET_CONTEXT_REQUIRED")
    claims = ticket_mod.verify(TICKET_SECRET, token, context)
    try:
        dynamic = DYNAMIC_REGISTRY.require(claims.policy_id, claims.policy_version,
                                           claims.scope_hash)
    except DynamicPolicyError as exc:
        raise ValueError(_TICKET_POLICY_CODES.get(exc.code, "TICKET_INVALID")) from exc
    return EffectivePolicy(policy=dynamic.policy, source="ticket",
                           ticket_jti=claims.jti, policy_id=dynamic.id,
                           policy_version=dynamic.version)


def api_key_ok(headers: Any = None, api_key: str = "") -> bool:
    """Constant-time service credential check; empty ``DSDF_API_KEY`` skips it.

    The credential may arrive as the ``api_key`` tool argument (Phase II-A) or as
    the ``X-DSDF-API-Key`` header (WeKnora ``mcp_services.headers``); either one
    is enough, and neither is ever logged.
    """
    if not API_KEY:
        return True
    provided = str(api_key or "").strip()
    if not provided and headers is not None:
        provided = str(headers.get(API_KEY_HEADER) or "").strip()
    return hmac.compare_digest(provided, API_KEY)


def require_api_key(api_key: str = "") -> None:
    """Tool-layer guard: fail closed with ``API_KEY_INVALID`` when configured."""
    if not API_KEY:
        return
    if api_key_ok(None, api_key):
        return
    raise ValueError("API_KEY_INVALID")


def context_from_arguments(args: Any) -> Any:
    """Build a :class:`context.ContextSubject` from tool arguments.

    Phase II-A lets the calling agent platform pass ``tenant_id`` / ``user_id`` /
    ``session_id`` / ``agent_id`` as tool arguments instead of a signed
    ``X-Bodhi-Context`` header.  Returns ``None`` when no subject field is
    present so Phase I calls (no ticket, no subject) keep working.

    A partial subject fails closed: once a caller starts describing itself, the
    three required fields must all be there (``CONTEXT_INVALID``).  The argument
    values are *not* signed in this phase; the platform is responsible for
    injecting them (documented risk, see docs/dsdf-mcp-phase2-ticket.md §12.1).
    """
    data = args if isinstance(args, Mapping) else {}
    raw = {name: data.get(name) for name in caller_context.SUBJECT_FIELDS}
    if not any(str(value if value is not None else "").strip()
               for value in raw.values()):
        return None
    try:
        return caller_context.ContextSubject.from_mapping(raw)
    except caller_context.ContextError as exc:
        raise ValueError(str(exc)) from exc


def _subject_value(subject: Any, name: str) -> str:
    """Read one subject field from a ContextSubject or a plain mapping."""
    if isinstance(subject, Mapping):
        value = subject.get(name)
    else:
        value = getattr(subject, name, "")
    return str(value if value is not None else "").strip()


def combine_context(header_context: Any, argument_context: Any) -> Any:
    """Merge the signed header subject with the argument subject.

    The signed ``X-Bodhi-Context`` header (future WeKnora patch) wins; arguments
    only fill blanks (``agent_id``) or have to agree.  Two different identities
    in one call is never valid, so a field supplied by both with different values
    fails closed with ``CONTEXT_INVALID``.
    """
    if header_context is None:
        return argument_context
    if argument_context is None:
        return header_context
    merged: dict[str, str] = {}
    for name in caller_context.SUBJECT_FIELDS:
        left = _subject_value(header_context, name)
        right = _subject_value(argument_context, name)
        if left and right and left != right:
            raise ValueError("CONTEXT_INVALID: header and argument context disagree")
        merged[name] = left or right
    return caller_context.ContextSubject(**merged)


def _context_tool_properties() -> dict:
    """inputSchema fragment for the Phase II-A authorization/context arguments."""
    return {
        "api_key": {"type": "string",
                    "description": "服务凭证；与 X-DSDF-API-Key header 二选一（未配置 DSDF_API_KEY 时忽略）"},
        "tenant_id": {"type": "string",
                      "description": "租户 ID（授权上下文；使用 ticket 时必填）"},
        "user_id": {"type": "string",
                    "description": "用户 ID（授权上下文；使用 ticket 时必填）"},
        "session_id": {"type": "string",
                       "description": "会话 ID（授权上下文；使用 ticket 时必填）"},
        "agent_id": {"type": "string", "description": "Agent ID（可选）"},
    }


def _iso(epoch: float | int) -> str:
    moment = dt.datetime.fromtimestamp(int(epoch), tz=dt.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _log_payload(payload: dict) -> None:
    LOGGER.info(json.dumps(payload, ensure_ascii=False))


def _log_decision(tool: str, decision: str, reason: str,
                  tables: list[str], effective: EffectivePolicy,
                  row_filter_count: int = 0) -> None:
    """One JSON line per decision; never SQL text, ticket text or predicates.

    ``policy_source`` tells operators whether a call ran on the fixed policy or
    on a ticket-bound dynamic policy; ``ticket_jti``/``policy_id`` appear only
    for the latter.  ``row_filter_count`` is added only when row filters were
    involved; predicate text and its literals are never logged.
    """
    payload = {"event": "policy_decision", "tool": tool, "decision": decision,
               "reason": reason, "tables": list(tables),
               "policy_version": effective.policy_version or effective.policy.version,
               "policy_source": effective.source}
    if effective.ticket_jti:
        payload["ticket_jti"] = effective.ticket_jti
    if effective.policy_id:
        payload["policy_id"] = effective.policy_id
    if row_filter_count:
        payload["row_filter_count"] = int(row_filter_count)
    _log_payload(payload)


def _log_tool_call(tool: str, is_error: bool, started: float) -> None:
    """One line per tools/call; tool name only, never SQL or arguments."""
    _log_payload({"event": "tool_call", "tool": tool, "is_error": bool(is_error),
                  "duration_ms": int(round((time.monotonic() - started) * 1000)),
                  "policy_version": POLICY.version if POLICY else None})


def _denied_function(sql: str, policy: Policy) -> str:
    """Return the first denied function name in ``sql`` (best-effort filter).

    ``HARD_DENY_FUNCTIONS`` is always unioned in, so neither the fixed policy nor
    a dynamic policy can un-block ``pg_read_file`` / ``pg_sleep`` / ``set_config``.
    This is defense in depth, not a SQL firewall: comments/quoting can evade a
    name-based check, so a non-superuser read-only DB account is still required.
    """
    names = sorted({str(name) for name in (*HARD_DENY_FUNCTIONS, *policy.deny_functions)})
    if not names:
        return ""
    match = re.search(r"\b(?:%s)\b" % "|".join(re.escape(name) for name in names),
                      sql, re.I)
    return match.group(0) if match else ""


def _active_service(service_id: str = "") -> dict:
    config = jdbc.load_config()
    requested = str(service_id or "").strip()
    if requested and requested != config.service_id:
        raise ValueError("没有可用的 DSDF MCP 服务：%s" % requested)
    return config.service()


def _normalize_lookup_name(value: Any) -> str:
    """DWS folds unquoted identifiers to lower case; use that for lookups."""
    return str(value if value is not None else "").strip().lower()


def _list_window(limit: Any, offset: Any) -> tuple[int, int]:
    try:
        requested = int(limit or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("limit 必须是整数") from exc
    try:
        start = int(offset or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("offset 必须是整数") from exc
    if requested <= 0:
        requested = DEFAULT_LIST_LIMIT
    return max(1, min(requested, HARD_LIST_LIMIT)), max(0, start)


def _contains_like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped.lower() + "%"


def list_tables(service_id: str = "", keyword: str = "", ticket: str = "",
                context: Any = None, api_key: str = "",
                limit: int = 0, offset: int = 0) -> dict:
    require_api_key(api_key)
    effective = _resolve_policy(ticket, context)
    policy = effective.policy
    service = _active_service(service_id)
    page, start = _list_window(limit, offset)

    # Exact allow patterns are queried by table name; only schema.* patterns
    # require a schema-wide scan.  Do not scan every allowed schema.
    exact: dict[str, set[str]] = {}
    wildcard: set[str] = set()
    for schema, table in policy.allow_patterns:
        if policy.is_denied_schema(schema):
            continue
        if table is None:
            wildcard.add(schema)
        else:
            exact.setdefault(schema, set()).add(table)
    for schema in wildcard:
        exact.pop(schema, None)

    clauses: list[str] = []
    params: list[Any] = []
    for schema in sorted(exact):
        tables = sorted(exact[schema])
        clauses.append("(table_schema = ? AND table_name IN (%s))"
                       % ", ".join("?" for _ in tables))
        params.append(schema)
        params.extend(tables)
    for schema in sorted(wildcard):
        clauses.append("table_schema = ?")
        params.append(schema)

    if not clauses:
        _log_decision("list_tables", "deny", "no_allowed_schema", [], effective)
        return {"ok": True, "service": service, "tables": [], "count": 0,
                "limit": page, "offset": start, "truncated": False}

    # Exclude deny rows in SQL so a denied row cannot consume a page slot.
    deny_exact: dict[str, set[str]] = {}
    deny_wildcard: set[str] = set()
    for schema, table in policy.deny_patterns:
        if table is None:
            deny_wildcard.add(schema)
        else:
            deny_exact.setdefault(schema, set()).add(table)
    deny_clauses: list[str] = []
    deny_params: list[Any] = []
    for schema in sorted(deny_exact):
        tables = sorted(deny_exact[schema])
        deny_clauses.append("(table_schema = ? AND table_name IN (%s))"
                            % ", ".join("?" for _ in tables))
        deny_params.append(schema)
        deny_params.extend(tables)
    for schema in sorted(deny_wildcard):
        deny_clauses.append("table_schema = ?")
        deny_params.append(schema)
    deny_sql = ""
    if deny_clauses:
        deny_sql = " AND NOT (" + " OR ".join(deny_clauses) + ")"
        params.extend(deny_params)

    kw = (keyword or "").strip().lower()
    keyword_sql = ""
    if kw:
        keyword_sql = (" AND (LOWER(table_schema) LIKE ? ESCAPE '\\'"
                       " OR LOWER(table_name) LIKE ? ESCAPE '\\')")
        like = _contains_like(kw)
        params.extend([like, like])

    rows = jdbc.query(
        "SELECT table_schema AS schema_name, table_name, table_type "
        "FROM information_schema.tables "
        "WHERE (" + " OR ".join(clauses) + ")" + deny_sql + keyword_sql +
        " ORDER BY table_schema, table_name LIMIT ? OFFSET ?",
        tuple(params + [page + 1, start]),
        statement_timeout_ms=policy.statement_timeout_ms)
    rows = [row for row in rows
            if policy.is_allowed(row.get("schema_name", ""), row.get("table_name", ""))]
    if kw:
        rows = [row for row in rows
                if kw in row.get("table_name", "").lower()
                or kw in row.get("schema_name", "").lower()]

    truncated = len(rows) > page
    rows = rows[:page]
    _log_decision("list_tables", "allow", "policy_applied", [], effective)
    result = {"ok": True, "service": service, "tables": rows, "count": len(rows),
              "limit": page, "offset": start, "truncated": truncated}
    if truncated:
        result["next_offset"] = start + len(rows)
    return result


def describe_table(table: str, schema: str = "", service_id: str = "",
                   ticket: str = "", context: Any = None,
                   api_key: str = "") -> dict:
    require_api_key(api_key)
    effective = _resolve_policy(ticket, context)
    policy = effective.policy
    service = _active_service(service_id)
    table = _normalize_lookup_name(table)
    schema = _normalize_lookup_name(schema) or policy.default_schema
    if not _IDENT.match(table) or (schema and not _IDENT.match(schema)):
        raise ValueError("table/schema 必须是简单标识符")
    if not policy.is_allowed(schema, table):
        _log_decision("describe_table", "deny", "table_out_of_scope",
                      ["%s.%s" % (schema, table)], effective)
        raise ValueError("TABLE_OUT_OF_SCOPE")
    rows = jdbc.query(
        "SELECT c.column_name, c.data_type, c.is_nullable, c.ordinal_position, "
        "COALESCE(d.description, '') AS comment "
        "FROM information_schema.columns c "
        "JOIN pg_catalog.pg_namespace n ON n.nspname = c.table_schema "
        "JOIN pg_catalog.pg_class cl ON cl.relnamespace = n.oid "
        "AND cl.relname = c.table_name "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = cl.oid "
        "AND a.attname = c.column_name AND a.attnum > 0 "
        "AND NOT a.attisdropped "
        "LEFT JOIN pg_catalog.pg_description d ON d.objoid = cl.oid "
        "AND d.objsubid = a.attnum "
        "AND d.classoid = 'pg_catalog.pg_class'::regclass "
        "WHERE c.table_schema=? AND c.table_name=? "
        "ORDER BY c.ordinal_position",
        (schema, table),
        statement_timeout_ms=policy.statement_timeout_ms)
    if not rows:
        raise ValueError("表不存在或无字段：%s.%s" % (schema, table))
    table_comment_rows = jdbc.query(
        "SELECT COALESCE(d.description, '') AS table_comment "
        "FROM pg_catalog.pg_class cl "
        "JOIN pg_catalog.pg_namespace n ON n.oid = cl.relnamespace "
        "LEFT JOIN pg_catalog.pg_description d ON d.objoid = cl.oid "
        "AND d.objsubid = 0 "
        "AND d.classoid = 'pg_catalog.pg_class'::regclass "
        "WHERE n.nspname=? AND cl.relname=?",
        (schema, table),
        statement_timeout_ms=policy.statement_timeout_ms)
    table_comment = (str(table_comment_rows[0].get("table_comment") or "")
                     if table_comment_rows else "")
    _log_decision("describe_table", "allow", "in_scope",
                  ["%s.%s" % (schema, table)], effective)
    return {"ok": True, "service": service, "schema": schema, "table": table,
            "table_comment": table_comment, "columns": rows, "count": len(rows)}


def run_select(sql: str, max_rows: int = 0, service_id: str = "",
               ticket: str = "", context: Any = None,
               api_key: str = "") -> dict:
    require_api_key(api_key)
    effective = _resolve_policy(ticket, context)
    policy = effective.policy
    service = _active_service(service_id)
    text = str(sql or "").strip()
    if not text:
        raise ValueError("sql 不能为空")
    if len(text) > 20000:
        raise ValueError("sql 过长（>20000 字符）")
    body = text[:-1].rstrip() if text.endswith(";") else text
    if ";" in body:
        raise ValueError("只允许单条 SQL")
    if not re.match(r"^(select|with)\b", body, re.I):
        raise ValueError("只允许 SELECT / WITH 只读查询")
    if _FORBIDDEN.search(body):
        raise ValueError("检测到非只读关键字")
    denied = _denied_function(body, policy)
    if denied:
        _log_decision("run_select", "deny", "function_not_allowed", [], effective)
        raise ValueError("SQL_FUNCTION_NOT_ALLOWED: %s" % denied)
    limit = _row_limit(max_rows, policy)

    plan = jdbc.explain(body, search_path=policy.search_path,
                        statement_timeout_ms=policy.statement_timeout_ms)
    try:
        relations = sql_scope.relations_from_plan(
            plan, allow_functions=policy.allow_functions)
    except sql_scope.FunctionScanNotAllowed as exc:
        _log_decision("run_select", "deny", "function_scan_not_allowed", [], effective)
        raise ValueError("SQL_FUNCTION_SCAN_NOT_ALLOWED") from exc
    except sql_scope.SqlScopeError as exc:
        _log_decision("run_select", "deny", "plan_unparsable", [], effective)
        raise ValueError("SQL_SCOPE_UNPARSABLE: %s" % str(exc)[:200]) from exc

    outside = sorted("%s.%s" % (schema, table) for schema, table in relations
                     if not policy.is_allowed(schema, table))
    if outside:
        _log_decision("run_select", "deny", "table_out_of_scope", outside, effective)
        raise ValueError("TABLE_OUT_OF_SCOPE: " + ", ".join(outside))

    allowed_tables = sorted("%s.%s" % relation for relation in relations)
    filters = policy.row_filters_for(relations)
    filtered_tables = sorted("%s.%s" % (schema, table) for schema, table in relations
                             if any(item.matches(schema, table) for item in filters))

    if filters:
        # Phase II-B: row filters are required predicates, not a result-level
        # WHERE.  Every occurrence of a filtered relation has to carry the
        # predicate in its own WHERE/JOIN ON (sqlglot scope analysis); the user
        # result is therefore never rewritten, so aggregation, GROUP BY,
        # DISTINCT and LIMIT stay available.
        try:
            violations = sql_filter.check(
                body, filters, relations,
                tenant_id=_subject_value(context, "tenant_id"))
        except sql_filter.RowFilterInvalid as exc:
            _log_decision("run_select", "deny", "row_filter_invalid",
                          filtered_tables, effective, row_filter_count=len(filters))
            raise ValueError("ROW_FILTER_INVALID: %s" % exc) from exc
        if violations:
            _log_decision("run_select", "deny", "row_filter_not_satisfied",
                          filtered_tables, effective, row_filter_count=len(filters))
            raise ValueError("ROW_FILTER_NOT_SATISFIED: " + "; ".join(violations))

    # Newlines keep a trailing SQL comment from swallowing the wrapping ')'.
    wrapped = "SELECT * FROM (\n%s\n) AS _analytics_q LIMIT %d" % (body, limit + 1)
    rows = jdbc.query(wrapped, search_path=policy.search_path,
                      statement_timeout_ms=policy.statement_timeout_ms)

    truncated = len(rows) > limit
    rows = rows[:limit]
    columns = list(rows[0].keys()) if rows else []
    _log_decision("run_select", "allow", "in_scope", allowed_tables, effective,
                  row_filter_count=len(filters))
    return {"ok": True, "service": service, "columns": columns,
            "rows": rows, "row_count": len(rows), "truncated": truncated,
            "max_rows": limit, "row_filter_count": len(filters)}


def _row_limit(max_rows: int, policy: Policy) -> int:
    """Requested/default rows, capped by the policy and the hard global ceiling."""
    hard = min(int(policy.max_rows_hard), HARD_MAX_ROWS)
    return max(1, min(int(max_rows or policy.max_rows), hard))


def request_scope_ticket(policy_id: str, reason: str = "", context: Any = None,
                         api_key: str = "") -> dict:
    """Issue a ticket for one predefined dynamic policy (HITL-approved by caller).

    The caller (agent platform / WeKnora) must put this tool behind human
    approval: it can widen the scope for the bound subject until ``expires_at``.
    Only ``policy_id`` and a free-text ``reason`` come from the model; the scope
    itself is admin-defined.

    Phase II-A: the subject is built from the ``tenant_id`` / ``user_id`` /
    ``session_id`` / ``agent_id`` tool arguments, so ``DSDF_CONTEXT_SECRET`` is
    not required — a valid ``DSDF_TICKET_SECRET`` is enough.
    """
    require_api_key(api_key)
    if not TICKET_SECRET:
        raise ValueError("TICKET_DISABLED")
    if context is None:
        raise ValueError("TICKET_CONTEXT_REQUIRED")
    dynamic = DYNAMIC_REGISTRY.get(policy_id)
    if not dynamic.subjects.allows(context):
        raise DynamicPolicyError("DYNAMIC_POLICY_SUBJECT_NOT_ALLOWED",
                                 "subject is not allowed by %s" % dynamic.id)
    ttl = max(1, min(int(dynamic.ttl_seconds), int(TICKET_MAX_TTL)))
    token, claims = ticket_mod.issue(TICKET_SECRET, context, dynamic, ttl, reason)
    _log_payload({"event": "ticket_issued", "jti": claims.jti,
                  "tenant_id": claims.subject.tenant_id,
                  "user_id": claims.subject.user_id,
                  "session_id": claims.subject.session_id,
                  "agent_id": claims.subject.agent_id,
                  "policy_id": dynamic.id, "policy_version": dynamic.version,
                  "expires_at": _iso(claims.expires_at)})
    return {"ok": True, "ticket": token, "policy_id": dynamic.id,
            "policy_version": dynamic.version, "jti": claims.jti,
            "expires_at": _iso(claims.expires_at),
            "scope_summary": dynamic.scope_summary()}


TOOLS = [
    {"name": "list_tables",
     "description": "列出当前策略允许的表/视图（只读）；可用 keyword 过滤，limit/offset 分页（默认 500，最大 2000）。携带 ticket 时按 ticket 的动态策略返回。授权上下文（api_key/tenant_id/user_id/session_id/agent_id）由智能体平台按每次调用注入。",
     "inputSchema": {"type": "object", "properties": {
         "service_id": {"type": "string"}, "keyword": {"type": "string"},
         "limit": {"type": "integer", "description": "本页最大返回条数；0/省略=500，最大 2000"},
         "offset": {"type": "integer", "description": "分页偏移，默认 0"},
         "ticket": {"type": "string"},
         **_context_tool_properties()}}},
    {"name": "describe_table",
     "description": "查看当前策略允许的表/视图的字段、类型、可空性和中文注释（comment/table_comment，只读）。schema/table 不区分大小写，按 DWS 小写标识符查找。携带 ticket 时按 ticket 的动态策略校验。授权上下文（api_key/tenant_id/user_id/session_id/agent_id）由智能体平台按每次调用注入。",
     "inputSchema": {"type": "object", "properties": {
         "table": {"type": "string"}, "schema": {"type": "string"},
         "service_id": {"type": "string"}, "ticket": {"type": "string"},
         **_context_tool_properties()},
         "required": ["table"]}},
    {"name": "run_select",
     "description": "在当前策略允许的表/视图上执行单条只读 SELECT/CTE；禁止 DML/DDL，最多返回 max_rows 行。携带 ticket 时按 ticket 的动态策略执行。授权上下文（api_key/tenant_id/user_id/session_id/agent_id）由智能体平台按每次调用注入。",
     "inputSchema": {"type": "object", "properties": {
         "sql": {"type": "string"}, "max_rows": {"type": "integer"},
         "service_id": {"type": "string"}, "ticket": {"type": "string"},
         **_context_tool_properties()},
         "required": ["sql"]}},
    {"name": "request_scope_ticket",
     "description": "申请绑定指定 tenant/user/session（agent 可选）的临时授权票据，用于放宽到管理员预定义的动态策略；需人工审批，不能指定 allow/where。tenant_id/user_id/session_id 由智能体平台按调用注入。",
     "inputSchema": {"type": "object", "properties": {
         "policy_id": {"type": "string"}, "reason": {"type": "string"},
         **_context_tool_properties()},
         "required": ["policy_id"]}},
]


def call_tool(name: str, args: dict, context: Any = None,
              api_key: str = "") -> dict:
    """Dispatch one ``tools/call``.

    ``context`` is the transport-level signed-header subject and ``api_key`` the
    credential that already satisfied the HTTP layer.  Phase II-A also accepts
    both as tool arguments (``api_key`` / ``tenant_id`` / ``user_id`` /
    ``session_id`` / ``agent_id``), which is the path used while the agent
    platform does not inject a signed ``X-Bodhi-Context`` header yet.
    """
    a = args or {}
    credential = str(a.get("api_key") or "").strip() or str(api_key or "").strip()
    require_api_key(credential)
    ctx = combine_context(context, context_from_arguments(a))
    if name == "list_tables":
        return list_tables(str(a.get("service_id") or ""), str(a.get("keyword") or ""),
                           str(a.get("ticket") or ""), ctx, credential,
                           int(a.get("limit") or 0), int(a.get("offset") or 0))
    if name == "describe_table":
        return describe_table(str(a.get("table") or ""),
                              str(a.get("schema") or ""),
                              str(a.get("service_id") or ""),
                              str(a.get("ticket") or ""), ctx, credential)
    if name == "run_select":
        return run_select(str(a.get("sql") or ""), int(a.get("max_rows") or 0),
                          str(a.get("service_id") or ""),
                          str(a.get("ticket") or ""), ctx, credential)
    if name == "request_scope_ticket":
        return request_scope_ticket(str(a.get("policy_id") or ""),
                                    str(a.get("reason") or ""), ctx, credential)
    raise ValueError("tool not found: %s" % name)


def handle_rpc(req: dict, context: Any = None, api_key: str = "") -> tuple:
    method = str(req.get("method") or "")
    rid = req.get("id")
    if method == "initialize":
        sid = uuid.uuid4().hex[:24]
        return ({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}}, sid, False)
    if method.startswith("notifications/"):
        return None, "", True
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rid, "result": {}}, "", False
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}}, "", False
    if method == "tools/call":
        params = req.get("params") or {}
        name = str(params.get("name") or "")
        started = time.monotonic()
        try:
            out = call_tool(name, params.get("arguments") or {}, context, api_key)
            err = False
        except Exception as exc:  # noqa: BLE001
            out = {"ok": False, "error": str(exc)[:500]}
            err = True
        _log_tool_call(name, err, started)
        return ({"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
            "isError": err}}, "", False)
    return {"jsonrpc": "2.0", "id": rid,
            "error": {"code": -32601, "message": "method not found"}}, "", False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "%s/%s" % (SERVER_NAME, SERVER_VERSION)

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, sid: str = "") -> None:
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        if sid:
            self.send_header("Mcp-Session-Id", sid)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?", 1)[0].rstrip("/") in ("", "/health"):
            status = security_status()
            self._send(200, json.dumps({
                "ok": True, "server": SERVER_NAME, "tools": len(TOOLS),
                "policy_version": POLICY.version if POLICY else None,
                "policy_file": POLICY_FILE or None,
                "api_key_required": status["api_key_required"],
                "dynamic_policy_count": DYNAMIC_REGISTRY.count,
                "ticket_enabled": status["ticket_enabled"],
                "context_header_enabled": status["context_header_enabled"],
            }).encode("utf-8"))
            return
        self._send(405, b'{"ok":false,"error":"use POST /mcp"}')

    def _reject(self, code: int, error: str) -> None:
        self._send(code, json.dumps({"ok": False, "error": error},
                                    ensure_ascii=False).encode("utf-8"))

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(size) if size > 0 else b""
            body = json.loads(raw.decode("utf-8") or "{}")
            # Phase II-A: the credential may also arrive as the ``api_key`` tool
            # argument, so it has to be read from the parsed body.
            argument_key = ""
            params = body.get("params") if isinstance(body, dict) else None
            json_arguments = params.get("arguments") if isinstance(params, dict) else None
            if isinstance(json_arguments, dict):
                argument_key = str(json_arguments.get("api_key") or "").strip()
            header_key = str(self.headers.get(API_KEY_HEADER) or "").strip()
            if not api_key_ok(self.headers, argument_key):
                self._reject(401, "API_KEY_INVALID")
                return
            try:
                context = context_from_headers(self.headers)
            except caller_context.ContextError as exc:
                self._reject(401, exc.code)
                return
            payload, sid, notification = handle_rpc(body, context,
                                                    argument_key or header_key)
            if notification:
                self._send(204, b"", sid)
                return
            self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"), sid)
        except Exception as exc:  # noqa: BLE001
            self._send(400, json.dumps({"ok": False, "error": str(exc)[:300]},
                                       ensure_ascii=False).encode("utf-8"))


def context_from_headers(headers: Any) -> Any:
    """Verify ``X-Bodhi-Context`` when present; absent header -> ``None``.

    Kept for the future WeKnora patch: Phase II-A callers pass the same subject
    as tool arguments instead, and that path is merged in :func:`combine_context`.
    """
    token = str(headers.get(CONTEXT_HEADER) or "").strip()
    if not token:
        return None
    if not CONTEXT_SECRET:
        raise caller_context.ContextError("CONTEXT_INVALID",
                                          "context secret is not configured")
    return caller_context.verify(CONTEXT_SECRET, token)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("DSDF_MCP_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("DSDF_MCP_PORT", str(DEFAULT_PORT))))
    ap.add_argument("--policy", default=None,
                    help="策略文件路径（默认环境变量 DSDF_POLICY_FILE 或 %s）"
                         % DEFAULT_POLICY_FILE)
    ap.add_argument("--dynamic-policies", default=None,
                    help="动态策略文件路径（默认环境变量 DSDF_DYNAMIC_POLICIES 或 %s）"
                         % dynamic_policy.DEFAULT_DYNAMIC_POLICIES_FILE)
    args = ap.parse_args(argv)
    # Decision/tool logs go to stdout so systemd's
    # StandardOutput=append:/var/log/dsdf-mcp.log captures them; startup and
    # fatal errors stay on stderr.
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)

    path = str(args.policy if args.policy is not None
               else os.environ.get("DSDF_POLICY_FILE", DEFAULT_POLICY_FILE)).strip()
    if not path:
        print("dsdf-mcp 启动失败：未配置策略文件（--policy / DSDF_POLICY_FILE）",
              file=sys.stderr)
        return 2
    try:
        policy = configure_policy(path)
    except (PolicyError, OSError) as exc:
        print("dsdf-mcp 启动失败：策略文件不可用：%s" % exc, file=sys.stderr)
        return 2
    _log_payload({"event": "policy_loaded", "policy_file": path,
                  "version": policy.version,
                  "allowed_schemas": list(policy.allowed_schemas),
                  "row_filters": list(policy.row_filter_tables),
                  "limits": policy.limits()})

    status = configure_security()
    _log_payload({"event": "security_configured",
                  "api_key_required": status["api_key_required"],
                  "ticket_enabled": status["ticket_enabled"],
                  "context_header_enabled": status["context_header_enabled"],
                  "ticket_max_ttl": TICKET_MAX_TTL})
    registry = configure_dynamic_policies(args.dynamic_policies)
    if registry.configured:
        _log_payload({"event": "dynamic_policies_loaded",
                      "file": DYNAMIC_POLICIES_FILE, "count": registry.count,
                      "policies": registry.describe()})
    else:
        _log_payload({"event": "dynamic_policies_unavailable",
                      "file": DYNAMIC_POLICIES_FILE,
                      "error": registry.error or "未配置"})

    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
