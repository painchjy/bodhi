"""DSDF DWS read-only analytics MCP using an independent PostgreSQL JDBC connection."""
from __future__ import annotations

import argparse
import datetime as dt
import hmac
import json
import logging
import math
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
SERVER_VERSION = "0.7.1"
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
# P0 metadata budget.  One metadata query never runs longer than
# ``METADATA_QUERY_TIMEOUT_MS`` and a whole tool call never longer than
# ``REQUEST_DEADLINE_MS``, whatever ``limits.statement_timeout_ms`` the fixed or
# dynamic policy asks for.  The budget is enforced three times:
#   1. ``SET LOCAL statement_timeout`` (server side cancel),
#   2. the JDBC ``socketTimeout`` connection property (client side abort),
#   3. this module stops issuing further queries once the budget is spent.
# All three values are startup parameters, see :func:`configure_limits`:
#   DSDF_METADATA_QUERY_TIMEOUT_MS (default 10000, 500..300000)
#   DSDF_REQUEST_DEADLINE_MS       (default 30000, 1000..600000)
#   DSDF_HTTP_SOCKET_TIMEOUT_MS    (default 30000, 1000..600000)
DEFAULT_METADATA_QUERY_TIMEOUT_MS = 10000
DEFAULT_REQUEST_DEADLINE_MS = 30000
DEFAULT_HTTP_SOCKET_TIMEOUT_MS = 30000
# A metadata query under 0.5 s cannot finish on a large catalog, and a request
# budget over 10 min defeats the point of bounding an HTTP call.
MIN_METADATA_QUERY_TIMEOUT_MS = 500
MAX_METADATA_QUERY_TIMEOUT_MS = 300000
MIN_REQUEST_DEADLINE_MS = 1000
MAX_REQUEST_DEADLINE_MS = 600000
MIN_HTTP_SOCKET_TIMEOUT_MS = 1000
MAX_HTTP_SOCKET_TIMEOUT_MS = 600000
# Effective values; ``configure_limits`` replaces them from the environment at
# startup, so ``/health`` and the tool results always show what really runs.
METADATA_QUERY_TIMEOUT_MS = DEFAULT_METADATA_QUERY_TIMEOUT_MS
REQUEST_DEADLINE_MS = DEFAULT_REQUEST_DEADLINE_MS
HTTP_SOCKET_TIMEOUT_MS = DEFAULT_HTTP_SOCKET_TIMEOUT_MS
# The budget above only covers query execution.  A single blocking socket
# operation of one HTTP request (request line, body read, response write) is
# capped at the same value, so a half-open connection, an idle keep-alive client
# or a client that stops reading the response can never pin a
# ThreadingHTTPServer thread forever.
HTTP_SOCKET_TIMEOUT_SECONDS = HTTP_SOCKET_TIMEOUT_MS / 1000.0
# Exact policy tables are looked up in batches of this size; a timed out batch
# is bisected until a single table name fails, so one slow table cannot hide the
# rest of the schema.
LIST_TABLE_BATCH = 100
# Column comments are fetched 200 column names per ``IN (...)`` batch.
COMMENT_COLUMN_BATCH = 200
# Do not start a query with less budget than this; finish with partial results.
_MIN_QUERY_BUDGET_MS = 250
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy|"
    r"call|do|merge|vacuum|analyze)\b", re.I)
# Error texts that mean "the query was cancelled for time", not "the query is
# wrong".  Only these degrade to a partial result; anything else still fails
# closed so operators see real database/permission errors.
_TIMEOUT_MARKERS = (
    ("statement timeout", "statement_timeout"),
    ("canceling statement", "statement_timeout"),
    ("query_canceled", "statement_timeout"),
    ("57014", "statement_timeout"),
    ("sockettimeout", "socket_timeout"),
    ("socket timeout", "socket_timeout"),
    ("read timed out", "socket_timeout"),
)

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
    """Return the service bound to **this MCP endpoint**.

    Callers select a service by choosing the WeKnora-registered MCP tool
    name/prefix; the endpoint itself owns the JDBC config. ``service_id`` is
    accepted only for backward compatibility and is deliberately ignored.
    """
    config = jdbc.load_config()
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


# ---------------------------------------------------------------------------
# Metadata budget helpers (P0)
# ---------------------------------------------------------------------------


def _env_positive_int(env: Mapping[str, str], name: str, default: int,
                      minimum: int, maximum: int) -> tuple[int, list[str]]:
    """Read one positive-integer budget parameter and clamp it to its bounds.

    An empty value means "use the default".  A non-integer or non-positive value
    is a startup error (fail closed, like a broken policy file) instead of a
    silent fallback, so a typo cannot make /health lie about the budget.
    """
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return int(default), []
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError("%s 必须是正整数：%r" % (name, raw)) from exc
    if value <= 0:
        raise ValueError("%s 必须是正整数：%r" % (name, raw))
    if value < minimum:
        return minimum, ["%s=%d 小于下限，按 %d 生效" % (name, value, minimum)]
    if value > maximum:
        return maximum, ["%s=%d 大于上限，按 %d 生效" % (name, value, maximum)]
    return value, []


def configure_limits(environ: Mapping[str, str] | None = None) -> dict:
    """Read the P0 budget parameters and keep them internally consistent.

    * ``DSDF_METADATA_QUERY_TIMEOUT_MS`` — one metadata query (default 10000);
    * ``DSDF_REQUEST_DEADLINE_MS`` — one tool call / HTTP request (default 30000);
    * ``DSDF_HTTP_SOCKET_TIMEOUT_MS`` — one blocking socket operation (default
      30000).

    Invariants enforced here, never left to the caller:

    * a non-positive / non-integer value fails startup (``ValueError``);
    * out-of-range values are clamped to the documented bounds;
    * ``metadata_timeout_ms <= request_deadline_ms`` — a larger metadata value is
      truncated to the request deadline, so ``/health`` can never advertise an
      inconsistent 100000/30000 pair;
    * ``http_socket_timeout_ms >= request_deadline_ms`` — the single socket call
      that writes a slow (but valid) response must not be cut short, so a smaller
      configured value is raised to the request deadline.

    Every adjustment is returned in ``adjustments`` so ``main`` can log it.
    """
    global METADATA_QUERY_TIMEOUT_MS, REQUEST_DEADLINE_MS
    global HTTP_SOCKET_TIMEOUT_MS, HTTP_SOCKET_TIMEOUT_SECONDS
    env = os.environ if environ is None else environ
    notes: list[str] = []
    metadata, extra = _env_positive_int(env, "DSDF_METADATA_QUERY_TIMEOUT_MS",
                                        DEFAULT_METADATA_QUERY_TIMEOUT_MS,
                                        MIN_METADATA_QUERY_TIMEOUT_MS,
                                        MAX_METADATA_QUERY_TIMEOUT_MS)
    notes.extend(extra)
    deadline, extra = _env_positive_int(env, "DSDF_REQUEST_DEADLINE_MS",
                                        DEFAULT_REQUEST_DEADLINE_MS,
                                        MIN_REQUEST_DEADLINE_MS,
                                        MAX_REQUEST_DEADLINE_MS)
    notes.extend(extra)
    socket_ms, extra = _env_positive_int(env, "DSDF_HTTP_SOCKET_TIMEOUT_MS",
                                         DEFAULT_HTTP_SOCKET_TIMEOUT_MS,
                                         MIN_HTTP_SOCKET_TIMEOUT_MS,
                                         MAX_HTTP_SOCKET_TIMEOUT_MS)
    notes.extend(extra)
    if metadata > deadline:
        notes.append("DSDF_METADATA_QUERY_TIMEOUT_MS=%d 超过 DSDF_REQUEST_DEADLINE_MS=%d，"
                     "按 %d 截断" % (metadata, deadline, deadline))
        metadata = deadline
    if socket_ms < deadline:
        notes.append("DSDF_HTTP_SOCKET_TIMEOUT_MS=%d 小于 DSDF_REQUEST_DEADLINE_MS=%d，"
                     "按 %d 提升以避免正常响应被提前截断" % (socket_ms, deadline, deadline))
        socket_ms = deadline
    METADATA_QUERY_TIMEOUT_MS = metadata
    REQUEST_DEADLINE_MS = deadline
    HTTP_SOCKET_TIMEOUT_MS = socket_ms
    HTTP_SOCKET_TIMEOUT_SECONDS = socket_ms / 1000.0
    Handler.timeout = HTTP_SOCKET_TIMEOUT_SECONDS
    _refresh_tool_descriptions()
    return {"metadata_timeout_ms": metadata, "request_deadline_ms": deadline,
            "http_socket_timeout_ms": socket_ms, "adjustments": notes}



class _BudgetExhausted(RuntimeError):
    """No time left in the 30 s request budget for another metadata query."""


class RequestBudget:
    """Wall-clock budget shared by every query of one tool call.

    A metadata query gets ``min(METADATA_QUERY_TIMEOUT_MS, remaining)`` as its
    ``statement_timeout`` so the database cancels it, and the same value (+ a
    margin) as the JDBC ``socketTimeout`` so the client socket also gives up.
    ``remaining_ms`` stops the tool from starting yet another query once the
    30 s are gone, which is what keeps the HTTP response bounded.
    """

    def __init__(self, total_ms: int | None = None) -> None:
        self.total_ms = max(1, int(total_ms if total_ms is not None
                                   else REQUEST_DEADLINE_MS))
        self.started = time.monotonic()

    @property
    def elapsed_ms(self) -> int:
        return int(round((time.monotonic() - self.started) * 1000))

    @property
    def remaining_ms(self) -> int:
        return max(0, self.total_ms - self.elapsed_ms)

    def query_timeout_ms(self, cap_ms: int | None = None) -> int:
        """Per-query timeout: the cap, never more than what is left."""
        cap = int(cap_ms if cap_ms is not None else METADATA_QUERY_TIMEOUT_MS)
        return max(0, min(cap, self.remaining_ms))

    def socket_timeout_seconds(self) -> int:
        """JDBC socketTimeout: a few seconds past the last possible statement."""
        return max(3, int(math.ceil(self.remaining_ms / 1000.0)) + 3)


def _timeout_reason(exc: Any) -> str:
    """Classify a JDBC error as a timeout; empty string means "a real error"."""
    text = str(exc).lower()
    for marker, reason in _TIMEOUT_MARKERS:
        if marker in text:
            return reason
    return ""


def _timeout_entry(stage: str, schema: str = "", reason: str = "",
                   timeout_ms: int | None = None,
                   tables: Any = (), table_range: Any = None,
                   columns: Any = (), offset: int | None = None,
                   table: str = "") -> dict:
    """One machine-readable ``timeouts[]`` entry (schema/table/column range)."""
    entry: dict[str, Any] = {"stage": stage, "schema": schema,
                             "reason": reason or "timeout",
                             "timeout_ms": int(timeout_ms if timeout_ms is not None
                                               else METADATA_QUERY_TIMEOUT_MS)}
    if table:
        entry["table"] = table
    if tables:
        entry["tables"] = [str(name) for name in tables]
    if table_range is not None:
        entry["table_range"] = [str(item) for item in table_range]
    if columns:
        entry["columns"] = [str(name) for name in columns]
    if offset is not None:
        entry["offset"] = int(offset)
    return entry


def _chunks(items: Any, size: int) -> list[tuple[str, ...]]:
    """Split a name list into deterministic batches of at most ``size``."""
    values = tuple(str(item) for item in items)
    step = max(1, int(size))
    return [values[index:index + step] for index in range(0, len(values), step)]


def _table_name_ranges() -> tuple[tuple[str, str], ...]:
    """Lexicographic buckets used to split one huge schema list query.

    The first bucket covers everything before ``a`` (digits, ``_``, upper case)
    and the last one everything from ``z`` on, so the buckets never overlap and
    their union is the whole namespace.
    """
    bounds = ["", *[chr(code) for code in range(ord("a"), ord("z") + 1)], "{"]
    return tuple((bounds[index], bounds[index + 1])
                 for index in range(len(bounds) - 1))


def _metadata_query(sql: str, params: Any, budget: RequestBudget,
                    search_path: Any = None) -> list[dict]:
    """Run one metadata query inside the shared budget (10 s per query)."""
    timeout = budget.query_timeout_ms()
    if timeout < _MIN_QUERY_BUDGET_MS:
        raise _BudgetExhausted("metadata budget exhausted")
    return jdbc.query(sql, tuple(params), search_path=search_path,
                      statement_timeout_ms=timeout,
                      socket_timeout_seconds=budget.socket_timeout_seconds())


def _log_metadata_partial(tool: str, timeouts: list[dict],
                          elapsed_ms: int) -> None:
    """One line when a metadata call degraded; no SQL, no predicate text."""
    if not timeouts:
        return
    _log_payload({"event": "metadata_partial", "tool": tool,
                  "elapsed_ms": int(elapsed_ms),
                  "timeout_count": len(timeouts),
                  "timeouts": [{"stage": item.get("stage"),
                                "schema": item.get("schema"),
                                "reason": item.get("reason")}
                               for item in timeouts[:20]]})


@dataclass(frozen=True)
class _ListUnit:
    """One metadata query unit: a schema's exact tables or a whole schema."""

    kind: str                              # "exact" | "wildcard"
    schema: str
    tables: tuple[str, ...] = ()           # exact only, sorted
    deny_tables: tuple[str, ...] = ()      # wildcard only, excluded in SQL


def _list_units(policy: Policy) -> list[_ListUnit]:
    """Plan the queries for one policy, schema by schema (never OR-joined).

    * exact ``schema.table`` patterns -> ``table_name IN (...)`` batches per
      schema, so three exact tables never scan a 38k table schema;
    * ``schema.*`` -> one paginated query per schema;
    * ``deny`` is applied per unit (dropped names / ``NOT IN``) instead of one
      cross-schema ``NOT (... OR ...)``, so every query stays single-schema.
    """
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

    deny_exact: dict[str, set[str]] = {}
    deny_wildcard: set[str] = set()
    for schema, table in policy.deny_patterns:
        if table is None:
            deny_wildcard.add(schema)
        else:
            deny_exact.setdefault(schema, set()).add(table)

    units: list[_ListUnit] = []
    # Schema-major order, exactly like the old ORDER BY table_schema, table_name,
    # so ``offset``/``limit`` keep their meaning across mixed pattern kinds.
    for schema in sorted(set(exact) | set(wildcard)):
        if schema in deny_wildcard:
            continue
        denied = deny_exact.get(schema, set())
        if schema in wildcard:
            units.append(_ListUnit("wildcard", schema,
                                   deny_tables=tuple(sorted(denied))))
            continue
        kept = tuple(sorted(name for name in exact[schema] if name not in denied))
        if kept:
            units.append(_ListUnit("exact", schema, tables=kept))
    return units


_LIST_SELECT = ("SELECT table_schema AS schema_name, table_name, table_type "
                "FROM information_schema.tables ")


def _keyword_sql(kw: str, params: list) -> str:
    """Push ``keyword`` down; the schema OR is constant in a single-schema query."""
    if not kw:
        return ""
    like = _contains_like(kw)
    params.extend([like, like])
    return (" AND (LOWER(table_schema) LIKE ? ESCAPE '\\'"
            " OR LOWER(table_name) LIKE ? ESCAPE '\\')")


def _query_exact_tables(schema: str, batch: tuple[str, ...], kw: str,
                        budget: RequestBudget) -> list[dict]:
    """One ``IN (...)`` batch (``=`` for a single name) of exact policy tables."""
    params: list = [schema]
    if len(batch) == 1:
        params.append(batch[0])
        where = "table_schema = ? AND table_name = ?"
    else:
        params.extend(batch)
        where = ("table_schema = ? AND table_name IN (%s)"
                 % ", ".join("?" for _ in batch))
    keyword_sql = _keyword_sql(kw, params)
    return _metadata_query(_LIST_SELECT + "WHERE " + where + keyword_sql
                           + " ORDER BY table_name", params, budget)


def _query_schema_tables(unit: _ListUnit, kw: str, budget: RequestBudget,
                         limit: int, offset: int,
                         name_range: tuple[str, str] | None = None) -> list[dict]:
    """One paginated schema query; ``name_range`` narrows a huge schema."""
    params: list = [unit.schema]
    where = "table_schema = ?"
    if name_range is not None:
        where += " AND table_name >= ? AND table_name < ?"
        params.extend([name_range[0], name_range[1]])
    if unit.deny_tables:
        where += (" AND table_name NOT IN (%s)"
                  % ", ".join("?" for _ in unit.deny_tables))
        params.extend(unit.deny_tables)
    keyword_sql = _keyword_sql(kw, params)
    params.extend([int(limit), int(offset)])
    return _metadata_query(_LIST_SELECT + "WHERE " + where + keyword_sql
                           + " ORDER BY table_name LIMIT ? OFFSET ?",
                           params, budget)


def _fetch_exact_batch(schema: str, batch: tuple[str, ...], kw: str,
                       budget: RequestBudget, rows: list[dict],
                       timeouts: list[dict]) -> None:
    """Fetch one batch; on timeout bisect it down to a single table name."""
    try:
        rows.extend(_query_exact_tables(schema, batch, kw, budget))
        return
    except _BudgetExhausted:
        timeouts.append(_timeout_entry("table_list", schema,
                                       "metadata_budget_exhausted",
                                       timeout_ms=0, tables=batch))
        return
    except Exception as exc:  # noqa: BLE001 - timeouts degrade, others re-raise
        reason = _timeout_reason(exc)
        if not reason:
            raise
    if len(batch) == 1:
        timeouts.append(_timeout_entry("table_list", schema, reason, tables=batch))
        return
    middle = len(batch) // 2
    _fetch_exact_batch(schema, batch[:middle], kw, budget, rows, timeouts)
    _fetch_exact_batch(schema, batch[middle:], kw, budget, rows, timeouts)


def _exact_unit_rows(unit: _ListUnit, kw: str, budget: RequestBudget
                     ) -> tuple[list[dict], list[dict]]:
    """All rows of a schema's exact policy tables, in ``table_name`` order."""
    rows: list[dict] = []
    timeouts: list[dict] = []
    batches = _chunks(unit.tables, LIST_TABLE_BATCH)
    for position, batch in enumerate(batches):
        if budget.remaining_ms < _MIN_QUERY_BUDGET_MS:
            rest = tuple(name for item in batches[position:] for name in item)
            timeouts.append(_timeout_entry("table_list", unit.schema,
                                           "metadata_budget_exhausted",
                                           timeout_ms=0, tables=rest))
            break
        _fetch_exact_batch(unit.schema, batch, kw, budget, rows, timeouts)
    rows.sort(key=lambda row: (str(row.get("schema_name") or ""),
                               str(row.get("table_name") or "")))
    return rows, timeouts


def _wildcard_split_rows(unit: _ListUnit, kw: str, budget: RequestBudget,
                         skip: int, need: int
                         ) -> tuple[list[dict], list[dict]]:
    """Degraded path: walk one schema in table-name buckets until the page is full.

    A bucket that times out is recorded and the next bucket is tried; only a
    spent budget ends the loop.  Without a known per-bucket row count the offset
    cannot be pushed down, so at most ``HARD_LIST_LIMIT + 1`` rows are inspected
    per bucket and a deeper offset is reported instead of scanned.
    """
    rows: list[dict] = []
    timeouts: list[dict] = []
    window = max(1, min(int(need) + int(skip), HARD_LIST_LIMIT + 1))
    for name_range in _table_name_ranges():
        if need <= 0:
            break
        if budget.remaining_ms < _MIN_QUERY_BUDGET_MS:
            timeouts.append(_timeout_entry("table_list", unit.schema,
                                           "metadata_budget_exhausted",
                                           timeout_ms=0, table_range=name_range))
            break
        try:
            found = _query_schema_tables(unit, kw, budget, limit=window, offset=0,
                                          name_range=name_range)
        except _BudgetExhausted:
            timeouts.append(_timeout_entry("table_list", unit.schema,
                                           "metadata_budget_exhausted",
                                           timeout_ms=0, table_range=name_range))
            break
        except Exception as exc:  # noqa: BLE001
            reason = _timeout_reason(exc)
            if not reason:
                raise
            timeouts.append(_timeout_entry("table_list", unit.schema, reason,
                                           table_range=name_range))
            continue
        if skip:
            drop = min(skip, len(found))
            found = found[drop:]
            skip -= drop
        take = found[:need]
        rows.extend(take)
        need -= len(take)
    if skip:
        # The requested window starts beyond what the split buckets could cover.
        timeouts.append(_timeout_entry("table_list", unit.schema,
                                       "offset_unreachable", timeout_ms=0,
                                       offset=skip))
    return rows, timeouts


def _wildcard_unit_rows(unit: _ListUnit, kw: str, budget: RequestBudget,
                        offset: int, limit: int
                        ) -> tuple[list[dict], list[dict]]:
    """One ``schema.*`` query; on timeout fall back to table-name buckets.

    ``offset`` is pushed into SQL: every earlier unit already returned all of its
    rows, so the number of rows to skip inside this schema is exact.
    """
    try:
        return _query_schema_tables(unit, kw, budget, limit=limit,
                                    offset=offset), []
    except _BudgetExhausted:
        return [], [_timeout_entry("table_list", unit.schema,
                                   "metadata_budget_exhausted", timeout_ms=0,
                                   offset=offset)]
    except Exception as exc:  # noqa: BLE001
        reason = _timeout_reason(exc)
        if not reason:
            raise
    timeouts = [_timeout_entry("table_list", unit.schema, reason, offset=offset)]
    rows, more = _wildcard_split_rows(unit, kw, budget, skip=offset, need=limit)
    return rows, timeouts + more


def _collect_tables(units: list[_ListUnit], kw: str, page: int, start: int,
                    budget: RequestBudget) -> tuple[list[dict], list[dict]]:
    """Walk the units in schema order and fill one page of ``page + 1`` rows.

    ``start`` is the caller's ``offset``.  Exact units are materialised in full
    (they come from the policy, so they are small) and skipped in Python; a
    ``schema.*`` unit gets the offset pushed into SQL, which is exact because all
    earlier units are complete at that point.  After an incomplete unit a
    wildcard schema can no longer be positioned reliably, so it is reported
    instead of guessed.
    """
    need = page + 1
    skip = start
    rows: list[dict] = []
    timeouts: list[dict] = []
    for unit in units:
        if need <= 0:
            break
        if unit.kind == "exact":
            found, failures = _exact_unit_rows(unit, kw, budget)
            timeouts.extend(failures)
            if skip:
                drop = min(skip, len(found))
                found = found[drop:]
                skip -= drop
            take = found[:need]
            rows.extend(take)
            need -= len(take)
            continue
        if not timeouts:
            found, failures = _wildcard_unit_rows(unit, kw, budget,
                                                  offset=skip, limit=need)
        elif skip:
            found, failures = [], [_timeout_entry("table_list", unit.schema,
                                                  "offset_unverified", timeout_ms=0,
                                                  offset=skip)]
            timeouts.extend(failures)
            need = 0
            break
        else:
            found, failures = _wildcard_unit_rows(unit, kw, budget,
                                                  offset=0, limit=need)
        timeouts.extend(failures)
        take = found[:need]
        rows.extend(take)
        need -= len(take)
        skip = 0
    return rows, timeouts


def list_tables(service_id: str = "", keyword: str = "", ticket: str = "",
                context: Any = None, api_key: str = "",
                limit: int = 0, offset: int = 0) -> dict:
    require_api_key(api_key)
    effective = _resolve_policy(ticket, context)
    policy = effective.policy
    service = _active_service(service_id)
    page, start = _list_window(limit, offset)
    budget = RequestBudget()

    # One query per schema: exact allow patterns are looked up by table name,
    # only schema.* needs a schema wide (paginated) query.  No cross schema OR.
    units = _list_units(policy)
    if not units:
        _log_decision("list_tables", "deny", "no_allowed_schema", [], effective)
        return {"ok": True, "service": service, "tables": [], "count": 0,
                "limit": page, "offset": start, "truncated": False,
                "completed": True, "incomplete": False, "timeouts": [],
                "metadata_timeout_ms": METADATA_QUERY_TIMEOUT_MS,
                "deadline_ms": budget.total_ms, "elapsed_ms": budget.elapsed_ms}

    kw = (keyword or "").strip().lower()
    rows, timeouts = _collect_tables(units, kw, page, start, budget)
    # Defense in depth: the SQL already excludes denied rows, this check makes
    # sure a policy change between planning and execution cannot leak one.
    rows = [row for row in rows
            if policy.is_allowed(row.get("schema_name", ""), row.get("table_name", ""))]
    if kw:
        rows = [row for row in rows
                if kw in row.get("table_name", "").lower()
                or kw in row.get("schema_name", "").lower()]

    truncated = len(rows) > page
    rows = rows[:page]
    incomplete = bool(timeouts)
    _log_metadata_partial("list_tables", timeouts, budget.elapsed_ms)
    _log_decision("list_tables", "allow", "policy_applied", [], effective)
    result = {"ok": True, "service": service, "tables": rows, "count": len(rows),
              "limit": page, "offset": start, "truncated": truncated,
              "completed": not incomplete, "incomplete": incomplete,
              "timeouts": timeouts,
              "metadata_timeout_ms": METADATA_QUERY_TIMEOUT_MS,
              "deadline_ms": budget.total_ms, "elapsed_ms": budget.elapsed_ms}
    if truncated or (incomplete and rows):
        result["next_offset"] = start + len(rows)
    if incomplete:
        result["hint"] = ("元数据查询超过 %d ms 或请求预算 %d ms 用尽，已返回部分结果；"
                          "请用 keyword 缩小范围、减小 limit 或改用更小的 offset 重试"
                          % (METADATA_QUERY_TIMEOUT_MS, REQUEST_DEADLINE_MS))
    return result


_COLUMN_SQL = (
    "SELECT c.column_name, c.data_type, c.is_nullable, c.ordinal_position "
    "FROM information_schema.columns c "
    "WHERE c.table_schema = ? AND c.table_name = ? "
    "ORDER BY c.ordinal_position")

# Comments are read through one relation OID, resolved once per describe_table
# call.  ``to_regclass()`` is deliberately not used: Huawei GaussDB(DWS) does not
# implement it, and the varchar parameter JPype sends cannot be compared with an
# oid without a cast.  The OID therefore travels as a validated integer literal
# (``attrelid = <oid>``), which also keeps the (attrelid, attnum) index usable.
_TABLE_OID_SQL = (
    "SELECT c.oid AS table_oid "
    "FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = ? AND c.relname = ?")

# pg_class's own OID, resolved without a regclass cast for engines that cannot
# parse ``'pg_catalog.pg_class'::regclass``; used only on the fallback paths.
_PG_CLASS_OID_SQL = (
    "(SELECT c.oid FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'pg_catalog' AND c.relname = 'pg_class')")

# Column comments: one single-table pg_attribute lookup, 200 names per batch.
_COLUMN_COMMENT_SQL = (
    "SELECT a.attname AS column_name, "
    "COALESCE(col_description(a.attrelid, a.attnum), '') AS comment "
    "FROM pg_catalog.pg_attribute a "
    "WHERE a.attrelid = %d AND a.attnum > 0 "
    "AND NOT a.attisdropped AND a.attname IN (%s)")

# Fallback for engines without col_description(): one pg_attribute row plus one
# pg_description lookup per column; not the normal path, still one relation, and
# no regclass cast.
_COLUMN_COMMENT_FALLBACK_SQL = (
    "SELECT a.attname AS column_name, COALESCE(d.description, '') AS comment "
    "FROM pg_catalog.pg_attribute a "
    "LEFT JOIN pg_catalog.pg_description d ON d.objoid = a.attrelid "
    "AND d.objsubid = a.attnum AND d.classoid = " + _PG_CLASS_OID_SQL + " "
    "WHERE a.attrelid = %d AND a.attnum > 0 "
    "AND NOT a.attisdropped AND a.attname IN (%s)")

# Table comment: relcomment is the pg_description row with objsubid = 0.
_TABLE_COMMENT_SQL = (
    "SELECT COALESCE(d.description, '') AS table_comment "
    "FROM pg_catalog.pg_description d "
    "WHERE d.objoid = %d AND d.objsubid = 0 "
    "AND d.classoid = 'pg_catalog.pg_class'::regclass")

_TABLE_COMMENT_FALLBACK_SQL = (
    "SELECT COALESCE(d.description, '') AS table_comment "
    "FROM pg_catalog.pg_description d "
    "WHERE d.objoid = %d AND d.objsubid = 0 "
    "AND d.classoid = " + _PG_CLASS_OID_SQL)


def _resolve_table_oid(schema: str, table: str,
                       budget: RequestBudget) -> tuple[int, list[dict], str]:
    """Resolve one relation OID; the only ``pg_class`` lookup of the call.

    Returns ``(oid, timeouts, error)``.  ``oid`` is 0 when the comments cannot be
    read at all; ``error`` is a short operator-facing message (never SQL) and
    only ever degrades the comment part of ``describe_table``.
    """
    try:
        rows = _metadata_query(_TABLE_OID_SQL, (schema, table), budget)
    except _BudgetExhausted:
        return 0, [_timeout_entry("table_oid", schema, "metadata_budget_exhausted",
                                  timeout_ms=0, table=table)], ""
    except Exception as exc:  # noqa: BLE001
        reason = _timeout_reason(exc)
        if reason:
            return 0, [_timeout_entry("table_oid", schema, reason,
                                      table=table)], ""
        return 0, [], jdbc.sanitize(exc)
    for row in rows:
        value = str(row.get("table_oid") or "").strip()
        # Only a catalog-generated decimal OID is accepted: it is inlined into
        # the comment SQL as an integer literal.
        if value.isdigit() and 0 < int(value) <= 0xFFFFFFFF:
            return int(value), [], ""
    return 0, [], "pg_class 中找不到 %s.%s 的 OID，已跳过注释" % (schema, table)



def _comment_batch(sql: str, oid: int, batch: tuple[str, ...],
                   budget: RequestBudget) -> list[dict]:
    """One comment batch for one relation OID; the caller handles timeouts."""
    statement = sql % (int(oid), ", ".join("?" for _ in batch))
    return _metadata_query(statement, tuple(batch), budget)


def _column_comments(oid: int, schema: str, table: str, names: tuple[str, ...],
                     budget: RequestBudget
                     ) -> tuple[dict[str, str], list[dict], list[str]]:
    """Best-effort column comments: a failed batch never fails ``describe``.

    Returns ``(comments, timeouts, errors)``; a batch that times out is recorded
    and skipped, a batch that errors for another reason is retried once with the
    ``pg_description`` join and only then reported in ``errors``.
    """
    found: dict[str, str] = {}
    timeouts: list[dict] = []
    errors: list[str] = []
    for batch in _chunks(names, COMMENT_COLUMN_BATCH):
        try:
            rows = _comment_batch(_COLUMN_COMMENT_SQL, oid, batch, budget)
        except _BudgetExhausted:
            timeouts.append(_timeout_entry("column_comment", schema,
                                           "metadata_budget_exhausted",
                                           timeout_ms=0, table=table,
                                           columns=batch))
            break
        except Exception as exc:  # noqa: BLE001
            reason = _timeout_reason(exc)
            if reason:
                timeouts.append(_timeout_entry("column_comment", schema, reason,
                                               table=table, columns=batch))
                continue
            try:
                rows = _comment_batch(_COLUMN_COMMENT_FALLBACK_SQL, oid, batch,
                                      budget)
            except _BudgetExhausted:
                timeouts.append(_timeout_entry("column_comment", schema,
                                               "metadata_budget_exhausted",
                                               timeout_ms=0, table=table,
                                               columns=batch))
                break
            except Exception as fallback_exc:  # noqa: BLE001
                reason = _timeout_reason(fallback_exc)
                if reason:
                    timeouts.append(_timeout_entry("column_comment", schema,
                                                   reason, table=table,
                                                   columns=batch))
                    continue
                errors.append(jdbc.sanitize(fallback_exc))
                continue
        for row in rows:
            name = str(row.get("column_name") or "")
            if name:
                found[name] = str(row.get("comment") or "")
    return found, timeouts, errors


def _table_comment(oid: int, schema: str, table: str,
                   budget: RequestBudget) -> tuple[str, list[dict], str]:
    """Best-effort table comment; a timeout only marks the comment incomplete.

    A non-timeout error is retried once without a ``regclass`` cast, because that
    cast is the one engine-specific piece left in the statement.
    """
    try:
        rows = _metadata_query(_TABLE_COMMENT_SQL % int(oid), (), budget)
    except _BudgetExhausted:
        return "", [_timeout_entry("table_comment", schema,
                                   "metadata_budget_exhausted", timeout_ms=0,
                                   table=table)], ""
    except Exception as exc:  # noqa: BLE001
        reason = _timeout_reason(exc)
        if reason:
            return "", [_timeout_entry("table_comment", schema, reason,
                                       table=table)], ""
        try:
            rows = _metadata_query(_TABLE_COMMENT_FALLBACK_SQL % int(oid), (),
                                   budget)
        except _BudgetExhausted:
            return "", [_timeout_entry("table_comment", schema,
                                       "metadata_budget_exhausted", timeout_ms=0,
                                       table=table)], ""
        except Exception as fallback_exc:  # noqa: BLE001
            reason = _timeout_reason(fallback_exc)
            if reason:
                return "", [_timeout_entry("table_comment", schema, reason,
                                           table=table)], ""
            return "", [], jdbc.sanitize(fallback_exc)
    if not rows:
        return "", [], ""
    return str(rows[0].get("table_comment") or ""), [], ""



def describe_table(table: str, schema: str = "", service_id: str = "",
                   ticket: str = "", context: Any = None,
                   api_key: str = "") -> dict:
    """Two phases: the column list first, then (best effort) the comments.

    Phase 1 is one ``information_schema.columns`` query capped at
    ``METADATA_QUERY_TIMEOUT_MS``; it is the authoritative answer for
    name/type/nullability and must succeed.  Phase 2 resolves the relation OID
    **once** and adds ``comment``/``table_comment`` from single-table
    ``pg_attribute``/``pg_description`` lookups (200 column names per batch); any
    comment timeout or error only sets ``comment_incomplete``/``comment_error``
    and never hides the column list.
    """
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
    budget = RequestBudget()

    # Phase 1: column list only (no catalog join), so it stays fast on DWS.
    try:
        columns = _metadata_query(_COLUMN_SQL, (schema, table), budget)
    except _BudgetExhausted as exc:
        raise ValueError("METADATA_TIMEOUT: 字段清单查询未获得执行预算（%d ms）：%s.%s"
                         % (METADATA_QUERY_TIMEOUT_MS, schema, table)) from exc
    except Exception as exc:  # noqa: BLE001
        reason = _timeout_reason(exc)
        if reason:
            raise ValueError("METADATA_TIMEOUT: 字段清单查询超时（%d ms，%s）：%s.%s"
                             % (METADATA_QUERY_TIMEOUT_MS, reason, schema, table)) from exc
        raise
    if not columns:
        raise ValueError("表不存在或无字段：%s.%s" % (schema, table))
    for row in columns:
        row["comment"] = ""

    # Phase 2: resolve the relation OID once, then read comments; never fatal.
    names = tuple(name for name in
                  (str(row.get("column_name") or "") for row in columns) if name)
    oid, oid_timeouts, oid_error = _resolve_table_oid(schema, table, budget)
    timeouts: list[dict] = list(oid_timeouts)
    errors: list[str] = [oid_error] if oid_error else []
    table_comment = ""
    if oid:
        comments, comment_timeouts, comment_errors = _column_comments(
            oid, schema, table, names, budget)
        for row in columns:
            row["comment"] = comments.get(str(row.get("column_name") or ""), "")
        timeouts.extend(comment_timeouts)
        errors.extend(comment_errors)
        table_comment, comment_timeouts, comment_error = _table_comment(
            oid, schema, table, budget)
        timeouts.extend(comment_timeouts)
        if comment_error:
            errors.append(comment_error)

    incomplete = bool(timeouts or errors)
    _log_metadata_partial("describe_table", timeouts, budget.elapsed_ms)
    _log_decision("describe_table", "allow", "in_scope",
                  ["%s.%s" % (schema, table)], effective)
    return {"ok": True, "service": service, "schema": schema, "table": table,
            "table_comment": table_comment, "columns": columns,
            "count": len(columns), "completed": True, "incomplete": incomplete,
            "comment_completed": not incomplete,
            "comment_incomplete": bool(timeouts),
            "comment_error": "; ".join(dict.fromkeys(errors))[:300],
            "timeouts": timeouts,
            "metadata_timeout_ms": METADATA_QUERY_TIMEOUT_MS,
            "deadline_ms": budget.total_ms, "elapsed_ms": budget.elapsed_ms}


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
    budget = RequestBudget()

    plan = jdbc.explain(body, search_path=policy.search_path,
                        statement_timeout_ms=_statement_timeout_ms(policy, budget))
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
                      statement_timeout_ms=_statement_timeout_ms(policy, budget))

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


def _statement_timeout_ms(policy: Policy, budget: RequestBudget) -> int:
    """``run_select`` timeout: the policy value, capped by the 30 s budget."""
    timeout = budget.query_timeout_ms(policy.statement_timeout_ms)
    if timeout < _MIN_QUERY_BUDGET_MS:
        raise ValueError("REQUEST_TIMEOUT: 请求预算 %d ms 已用尽" % budget.total_ms)
    return timeout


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


def _list_tables_tool_description() -> str:
    """Short tool description with the *effective* budget (rebuilt at startup)."""
    return ("列出当前策略允许的表/视图（只读）；可用 keyword 过滤，limit/offset 分页"
            "（默认 500，最大 2000）。元数据查询单条限 %d ms、整个请求限 %d ms："
            "超时返回已完成部分，并在 completed/incomplete/timeouts 中标注，不抛整体错误；"
            "精确表按 100 个/批查询，schema.* 超时后按表名前缀分桶。"
            "携带 ticket 时按 ticket 的动态策略返回。授权上下文"
            "（api_key/tenant_id/user_id/session_id/agent_id）由智能体平台按每次调用注入。"
            % (METADATA_QUERY_TIMEOUT_MS, REQUEST_DEADLINE_MS))


def _describe_table_tool_description() -> str:
    """Short tool description with the *effective* budget (rebuilt at startup)."""
    return ("查看当前策略允许的表/视图的字段、类型、可空性和中文注释"
            "（comment/table_comment，只读）。先返回 information_schema.columns 的字段清单"
            "（单条查询限 %d ms），再按表 OID 解析一次、按 200 列/批补充注释；"
            "注释超时或失败只标记 comment_incomplete/comment_error，不影响字段信息。"
            "schema/table 不区分大小写，按 DWS 小写标识符查找。携带 ticket 时按 ticket 的动态策略校验。"
            "授权上下文（api_key/tenant_id/user_id/session_id/agent_id）由智能体平台按每次调用注入。"
            % METADATA_QUERY_TIMEOUT_MS)


def _refresh_tool_descriptions() -> None:
    """Keep ``tools/list`` in sync with the effective budget after startup."""
    for tool in TOOLS:
        if tool["name"] == "list_tables":
            tool["description"] = _list_tables_tool_description()
        elif tool["name"] == "describe_table":
            tool["description"] = _describe_table_tool_description()


TOOLS = [
    {"name": "list_tables",
     "description": _list_tables_tool_description(),
     "inputSchema": {"type": "object", "properties": {
         "keyword": {"type": "string"},
         "limit": {"type": "integer", "description": "本页最大返回条数；0/省略=500，最大 2000"},
         "offset": {"type": "integer", "description": "分页偏移，默认 0"},
         "ticket": {"type": "string"},
         **_context_tool_properties()}}},
    {"name": "describe_table",
     "description": _describe_table_tool_description(),
     "inputSchema": {"type": "object", "properties": {
         "table": {"type": "string"}, "schema": {"type": "string"},
         "ticket": {"type": "string"},
         **_context_tool_properties()},
         "required": ["table"]}},
    {"name": "run_select",
     "description": "在当前策略允许的表/视图上执行单条只读 SELECT/CTE；禁止 DML/DDL，最多返回 max_rows 行。携带 ticket 时按 ticket 的动态策略执行。授权上下文（api_key/tenant_id/user_id/session_id/agent_id）由智能体平台按每次调用注入。",
     "inputSchema": {"type": "object", "properties": {
         "sql": {"type": "string"}, "max_rows": {"type": "integer"},
         "ticket": {"type": "string"},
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
    # ``StreamRequestHandler.setup`` applies this to the accepted socket, which
    # bounds ``readline`` (request line), ``rfile.read`` (body) and
    # ``wfile.write`` (response) to 30 s each.  ``BaseHTTPRequestHandler``
    # turns the resulting timeout into ``close_connection``, so an idle
    # keep-alive connection is closed after 30 s idle instead of holding a
    # thread, and a stalled body/response aborts the request.  Normal requests
    # are unaffected: the timeout is per socket call, not a request deadline,
    # and every response is written at once.
    timeout = HTTP_SOCKET_TIMEOUT_SECONDS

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
                "metadata_timeout_ms": METADATA_QUERY_TIMEOUT_MS,
                "request_deadline_ms": REQUEST_DEADLINE_MS,
                "http_socket_timeout_ms": HTTP_SOCKET_TIMEOUT_MS,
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
            if isinstance(exc, OSError):
                # Socket timeout/broken pipe (client stalled or gone): a second
                # write would block for the same 30 s again, so drop the
                # connection and let ``handle_one_request`` finish the thread.
                self.close_connection = True
                return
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
    # Budget parameters first: a typo must fail before the service starts
    # answering, and the effective values feed /health and tools/list.
    try:
        budget = configure_limits()
    except ValueError as exc:
        print("dsdf-mcp 启动失败：超时参数非法：%s" % exc, file=sys.stderr)
        return 2
    _log_payload({"event": "budget_configured",
                  "metadata_timeout_ms": budget["metadata_timeout_ms"],
                  "request_deadline_ms": budget["request_deadline_ms"],
                  "http_socket_timeout_ms": budget["http_socket_timeout_ms"],
                  "adjustments": budget["adjustments"]})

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
