"""DSDF DWS read-only analytics MCP using an independent PostgreSQL JDBC connection."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jdbc
import sql_scope
from policy import DEFAULT_POLICY_FILE, Policy, PolicyError, load_policy

SERVER_NAME = "dsdf-mcp"
SERVER_VERSION = "0.3.0"
PROTOCOL = "2024-11-05"
DEFAULT_PORT = 8772
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy|"
    r"call|do|merge|vacuum|analyze)\b", re.I)
# Row-filter predicates may embed sensitive literals.  Database errors can echo
# them, so the wrapper only keeps the offending column name (leak-free hint).
_COLUMN_MISSING = re.compile(
    r'column\s+"?(?P<name>[A-Za-z_][A-Za-z0-9_.]*)"?\s+does not exist', re.I)
_COLUMN_AMBIGUOUS = re.compile(
    r'column reference\s+"?(?P<name>[A-Za-z_][A-Za-z0-9_.]*)"?\s+is ambiguous', re.I)

LOGGER = logging.getLogger(SERVER_NAME)
# Phase I: the policy file is the only authorization source. None == deny all.
POLICY: Policy | None = None
# Kept for /health so operators can tell a new process from a stale listener.
POLICY_FILE = ""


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


def _log_payload(payload: dict) -> None:
    LOGGER.info(json.dumps(payload, ensure_ascii=False))


def _log_decision(tool: str, decision: str, reason: str,
                  tables: list[str], policy: Policy,
                  row_filter_count: int = 0) -> None:
    """One JSON line per decision; never SQL text, connection string or password.

    ``row_filter_count`` is added only when row filters were involved; predicate
    text and its literals are never logged.
    """
    payload = {"event": "policy_decision", "tool": tool, "decision": decision,
               "reason": reason, "tables": list(tables),
               "policy_version": policy.version}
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

    This is defense in depth, not a SQL firewall: comments/quoting can evade a
    name-based check, so a non-superuser read-only DB account is still required.
    """
    names = [re.escape(name) for name in policy.deny_functions]
    if not names:
        return ""
    match = re.search(r"\b(?:%s)\b" % "|".join(names), sql, re.I)
    return match.group(0) if match else ""


def _row_filter_error(exc: Exception) -> str:
    """Return a leak-free hint for a failed row-filter wrapper.

    Raw database text can echo predicate literals, so only the offending column
    name is extracted; everything else becomes a generic hint.  The caller must
    still treat the request as failed (never return the unfiltered result).
    """
    detail = jdbc.sanitize(exc)
    match = _COLUMN_MISSING.search(detail)
    if match:
        return "column %s does not exist in the query result" % match.group("name")
    match = _COLUMN_AMBIGUOUS.search(detail)
    if match:
        return "column %s is ambiguous in the query result" % match.group("name")
    return "row filter could not be applied (check the predicate columns)"


def _active_service(service_id: str = "") -> dict:
    config = jdbc.load_config()
    requested = str(service_id or "").strip()
    if requested and requested != config.service_id:
        raise ValueError("没有可用的 DSDF MCP 服务：%s" % requested)
    return config.service()


def list_tables(service_id: str = "", keyword: str = "") -> dict:
    policy = _active_policy()
    service = _active_service(service_id)
    schemas = policy.allowed_schemas
    if not schemas:
        _log_decision("list_tables", "deny", "no_allowed_schema", [], policy)
        return {"ok": True, "service": service, "tables": [], "count": 0}
    placeholders = ", ".join("?" for _ in schemas)
    rows = jdbc.query(
        "SELECT table_schema AS schema_name, table_name, table_type "
        "FROM information_schema.tables "
        "WHERE table_schema IN (%s) "
        "ORDER BY table_schema, table_name" % placeholders,
        tuple(schemas))
    rows = [row for row in rows
            if policy.is_allowed(row.get("schema_name", ""), row.get("table_name", ""))]
    kw = (keyword or "").strip().lower()
    if kw:
        rows = [row for row in rows
                if kw in row.get("table_name", "").lower()
                or kw in row.get("schema_name", "").lower()]
    _log_decision("list_tables", "allow", "policy_applied", [], policy)
    return {"ok": True, "service": service, "tables": rows, "count": len(rows)}


def describe_table(table: str, schema: str = "", service_id: str = "") -> dict:
    policy = _active_policy()
    service = _active_service(service_id)
    table = str(table or "").strip()
    schema = str(schema or "").strip() or policy.default_schema
    if not _IDENT.match(table) or (schema and not _IDENT.match(schema)):
        raise ValueError("table/schema 必须是简单标识符")
    if not policy.is_allowed(schema, table):
        _log_decision("describe_table", "deny", "table_out_of_scope",
                      ["%s.%s" % (schema, table)], policy)
        raise ValueError("TABLE_OUT_OF_SCOPE")
    rows = jdbc.query(
        "SELECT column_name, data_type, is_nullable, ordinal_position "
        "FROM information_schema.columns "
        "WHERE table_schema=? AND table_name=? ORDER BY ordinal_position",
        (schema, table))
    if not rows:
        raise ValueError("表不存在或无字段：%s.%s" % (schema, table))
    _log_decision("describe_table", "allow", "in_scope",
                  ["%s.%s" % (schema, table)], policy)
    return {"ok": True, "service": service, "schema": schema, "table": table,
            "columns": rows, "count": len(rows)}


def run_select(sql: str, max_rows: int = 0, service_id: str = "") -> dict:
    policy = _active_policy()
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
        _log_decision("run_select", "deny", "function_not_allowed", [], policy)
        raise ValueError("SQL_FUNCTION_NOT_ALLOWED: %s" % denied)
    limit = max(1, min(int(max_rows or policy.max_rows), policy.max_rows_hard))

    plan = jdbc.explain(body, search_path=policy.search_path,
                        statement_timeout_ms=policy.statement_timeout_ms)
    try:
        relations = sql_scope.relations_from_plan(
            plan, allow_functions=policy.allow_functions)
    except sql_scope.FunctionScanNotAllowed as exc:
        _log_decision("run_select", "deny", "function_scan_not_allowed", [], policy)
        raise ValueError("SQL_FUNCTION_SCAN_NOT_ALLOWED") from exc
    except sql_scope.SqlScopeError as exc:
        _log_decision("run_select", "deny", "plan_unparsable", [], policy)
        raise ValueError("SQL_SCOPE_UNPARSABLE: %s" % str(exc)[:200]) from exc

    outside = sorted("%s.%s" % (schema, table) for schema, table in relations
                     if not policy.is_allowed(schema, table))
    if outside:
        _log_decision("run_select", "deny", "table_out_of_scope", outside, policy)
        raise ValueError("TABLE_OUT_OF_SCOPE: " + ", ".join(outside))

    allowed_tables = sorted("%s.%s" % relation for relation in relations)
    filters = policy.row_filters_for(relations)
    filtered_tables = sorted("%s.%s" % (schema, table) for schema, table in relations
                             if any(item.matches(schema, table) for item in filters))

    if filters:
        # Phase I row control is a result-level guard: the predicate is applied
        # to the user result, so row shape must be one-for-one.  Reject plans
        # that aggregate, group, dedupe, set-operate or limit rows first,
        # otherwise the guard cannot see (or could hide) the affected rows.
        blocked = sql_scope.unsupported_plan_nodes(
            plan, sql_scope.ROW_FILTER_UNSUPPORTED_NODES)
        if blocked:
            _log_decision("run_select", "deny", "row_filter_unsupported_plan",
                          filtered_tables, policy, row_filter_count=len(filters))
            raise ValueError("ROW_FILTER_UNSUPPORTED_PLAN: " + ", ".join(blocked))
        predicate = " AND ".join("(%s)" % item.where for item in filters)
        wrapped = ("SELECT * FROM (\n%s\n) AS _dsdf_policy_q\n"
                   "WHERE %s\nLIMIT %d" % (body, predicate, limit + 1))
        try:
            rows = jdbc.query(wrapped, search_path=policy.search_path,
                              statement_timeout_ms=policy.statement_timeout_ms)
        except Exception as exc:  # noqa: BLE001
            # Never fall back to the unfiltered result; never echo literals.
            _log_decision("run_select", "deny", "row_filter_not_applicable",
                          filtered_tables, policy, row_filter_count=len(filters))
            raise ValueError("ROW_FILTER_NOT_APPLICABLE: %s"
                             % _row_filter_error(exc)) from exc
    else:
        # Newlines keep a trailing SQL comment from swallowing the wrapping ')'.
        wrapped = "SELECT * FROM (\n%s\n) AS _analytics_q LIMIT %d" % (body, limit + 1)
        rows = jdbc.query(wrapped, search_path=policy.search_path,
                          statement_timeout_ms=policy.statement_timeout_ms)

    truncated = len(rows) > limit
    rows = rows[:limit]
    columns = list(rows[0].keys()) if rows else []
    _log_decision("run_select", "allow", "in_scope", allowed_tables, policy,
                  row_filter_count=len(filters))
    return {"ok": True, "service": service, "columns": columns,
            "rows": rows, "row_count": len(rows), "truncated": truncated,
            "max_rows": limit, "row_filter_count": len(filters)}


TOOLS = [
    {"name": "list_tables",
     "description": "列出当前策略允许的表/视图（只读）；可用 keyword 过滤。",
     "inputSchema": {"type": "object", "properties": {
         "service_id": {"type": "string"}, "keyword": {"type": "string"}}}},
    {"name": "describe_table",
     "description": "查看当前策略允许的表/视图的字段、类型和可空性（只读）。",
     "inputSchema": {"type": "object", "properties": {
         "table": {"type": "string"}, "schema": {"type": "string"},
         "service_id": {"type": "string"}}, "required": ["table"]}},
    {"name": "run_select",
     "description": "在当前策略允许的表/视图上执行单条只读 SELECT/CTE；禁止 DML/DDL，最多返回 max_rows 行。",
     "inputSchema": {"type": "object", "properties": {
         "sql": {"type": "string"}, "max_rows": {"type": "integer"},
         "service_id": {"type": "string"}}, "required": ["sql"]}},
]


def call_tool(name: str, args: dict) -> dict:
    a = args or {}
    if name == "list_tables":
        return list_tables(str(a.get("service_id") or ""), str(a.get("keyword") or ""))
    if name == "describe_table":
        return describe_table(str(a.get("table") or ""),
                              str(a.get("schema") or ""),
                              str(a.get("service_id") or ""))
    if name == "run_select":
        return run_select(str(a.get("sql") or ""), int(a.get("max_rows") or 0),
                          str(a.get("service_id") or ""))
    raise ValueError("tool not found: %s" % name)


def handle_rpc(req: dict) -> tuple:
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
            out = call_tool(name, params.get("arguments") or {})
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
            self._send(200, json.dumps({
                "ok": True, "server": SERVER_NAME, "tools": len(TOOLS),
                "policy_version": POLICY.version if POLICY else None,
                "policy_file": POLICY_FILE or None,
            }).encode("utf-8"))
            return
        self._send(405, b'{"ok":false,"error":"use POST /mcp"}')

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size).decode("utf-8") or "{}")
            payload, sid, notification = handle_rpc(body)
            if notification:
                self._send(204, b"", sid)
                return
            self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"), sid)
        except Exception as exc:  # noqa: BLE001
            self._send(400, json.dumps({"ok": False, "error": str(exc)[:300]},
                                       ensure_ascii=False).encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.environ.get("DSDF_MCP_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("DSDF_MCP_PORT", str(DEFAULT_PORT))))
    ap.add_argument("--policy", default=None,
                    help="策略文件路径（默认环境变量 DSDF_POLICY_FILE 或 %s）"
                         % DEFAULT_POLICY_FILE)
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

    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
    return 0



if __name__ == "__main__":
    raise SystemExit(main())
