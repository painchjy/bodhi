#!/usr/bin/env python3
"""Black-box P0 acceptance for the dsdf-mcp metadata budget (temp 8773 instance).

Exercises the same surface the agent platform uses (``GET /health`` and
``POST /mcp``) against the real DWS:

1. ``list_tables`` splits by schema: three exact policy tables plus one
   ``schema.*`` wildcard, still paged, with ``completed``/``incomplete``/
   ``timeouts`` in the response.
2. ``limit``/``offset`` paging and ``keyword`` push-down still work.
3. ``describe_table`` answers from ``information_schema.columns`` first and adds
   comments afterwards, reporting ``comment_completed``/``comment_incomplete``.
4. Every metadata call finishes well inside the 30 s request deadline, although
   the policy asks for a 150 s ``statement_timeout_ms``.
5. Out-of-scope / denied / unknown tables keep the Phase I/II behaviour.

Never prints the API key.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "deploy"))

import dsdf_phase2_smoke as base  # noqa: E402  (shared MCP client)

EXACT = {"diag.agent_turn_fact", "diag.tool_dimension", "diag.tool_problem_dimension"}
DENIED = "public.custom_agents"
BUDGET_MS = 30000
METADATA_MS = 10000


def _names(payload) -> list[str]:
    return base._tables(payload.get("tables"))


def _timed(client, name, arguments):
    started = time.monotonic()
    status, err, payload = client.call(name, arguments)
    return time.monotonic() - started, err, payload


def run(client, args: argparse.Namespace) -> int:
    key = args.api_key

    health = client.health()
    client.check("health reports the P0 budgets",
                 health.get("metadata_timeout_ms") == METADATA_MS
                 and health.get("request_deadline_ms") == BUDGET_MS,
                 json.dumps({name: health.get(name) for name in
                             ("metadata_timeout_ms", "request_deadline_ms",
                              "tools")}))
    # 0.7.1: the socket cap is its own parameter and may never be shorter than the
    # request deadline, otherwise a slow but valid response would be cut short.
    socket_ms = health.get("http_socket_timeout_ms")
    client.check("health reports a socket cap >= the request deadline",
                 isinstance(socket_ms, int) and socket_ms >= BUDGET_MS,
                 "http_socket_timeout_ms=%s" % socket_ms)
    client.check("health leaks no api key", key not in json.dumps(health))

    # -- 1. schema-split listing on the real DWS ---------------------------
    elapsed, err, listed = _timed(client, "list_tables", {"api_key": key, "limit": 500})
    names = _names(listed)
    client.check("list_tables returns the three exact policy tables",
                 not err and EXACT <= set(names),
                 "count=%s" % listed.get("count"))
    client.check("public.* wildcard is listed, the denied table is not",
                 not err and DENIED not in names
                 and any(name.startswith("public.") for name in names),
                 "public=%d diag=%d" % (len([n for n in names if n.startswith("public.")]),
                                        len([n for n in names if n.startswith("diag.")])))
    client.check("list_tables reports a complete, timeout-free page",
                 listed.get("completed") is True
                 and listed.get("incomplete") is False
                 and listed.get("timeouts") == []
                 and listed.get("metadata_timeout_ms") == METADATA_MS,
                 json.dumps({name: listed.get(name) for name in
                             ("completed", "incomplete", "timeouts",
                              "metadata_timeout_ms", "deadline_ms")}, ensure_ascii=False))
    client.check("list_tables finishes inside the 30 s request deadline",
                 elapsed < 30 and int(listed.get("elapsed_ms") or 0) < BUDGET_MS,
                 "wall=%.2fs reported=%sms" % (elapsed, listed.get("elapsed_ms")))

    # -- 2. paging + keyword ----------------------------------------------
    _, err1, page1 = _timed(client, "list_tables", {"api_key": key, "limit": 2})
    first = [row["table_name"] for row in page1.get("tables") or []]
    client.check("limit=2 pages with next_offset",
                 not err1 and page1.get("count") == 2
                 and page1.get("truncated") is True
                 and page1.get("next_offset") == 2,
                 "truncated=%s next_offset=%s" % (page1.get("truncated"),
                                                  page1.get("next_offset")))
    _, err2, page2 = _timed(client, "list_tables",
                            {"api_key": key, "limit": 2,
                             "offset": page1.get("next_offset") or 2})
    second = [row["table_name"] for row in page2.get("tables") or []]
    client.check("the second page does not repeat the first",
                 not err2 and bool(second) and not (set(first) & set(second)),
                 "page1=%s page2=%s" % (first, second))

    _, err3, filtered = _timed(client, "list_tables",
                               {"api_key": key, "keyword": "tool_dim"})
    filtered_names = _names(filtered)
    client.check("keyword is pushed down and filtered in the policy scope",
                 not err3 and bool(filtered_names)
                 and all("tool_dim" in name for name in filtered_names)
                 and set(filtered_names) <= EXACT,
                 ",".join(filtered_names))

    _, err4, empty = _timed(client, "list_tables",
                            {"api_key": key, "keyword": "no-such-table-p0"})
    client.check("a keyword without matches is an empty, complete page",
                 not err4 and empty.get("count") == 0
                 and empty.get("completed") is True and empty.get("timeouts") == [],
                 "count=%s" % empty.get("count"))

    # -- 3. two-phase describe --------------------------------------------
    elapsed, err, described = _timed(client, "describe_table",
                                     {"table": "agent_turn_fact", "api_key": key})
    columns = described.get("columns") or []
    client.check("describe_table returns the column list first",
                 not err and described.get("count", 0) >= 10
                 and all("comment" in row for row in columns),
                 "columns=%s" % described.get("count"))
    client.check("describe_table keeps the table comment",
                 bool(described.get("table_comment")),
                 str(described.get("table_comment") or "")[:40])
    client.check("describe_table resolves comments through one relation OID",
                 bool(described.get("table_comment"))
                 and all(row.get("comment") is not None for row in columns),
                 "columns=%d with_comment=%d" % (
                     len(columns), len([row for row in columns
                                        if row.get("comment")])))
    client.check("describe_table reports a complete comment pass",
                 described.get("comment_completed") is True
                 and described.get("comment_incomplete") is False
                 and described.get("comment_error") == ""
                 and described.get("timeouts") == [],
                 json.dumps({name: described.get(name) for name in
                             ("comment_completed", "comment_incomplete",
                              "comment_error", "timeouts")}, ensure_ascii=False))
    # 0.7.1: comments are read through one resolved relation OID, so a non-empty
    # table comment proves the pg_class/pg_description path works on this DWS.
    client.check("describe_table reports the effective budgets",
                 described.get("metadata_timeout_ms") == METADATA_MS
                 and described.get("deadline_ms") == BUDGET_MS,
                 "metadata=%s deadline=%s" % (described.get("metadata_timeout_ms"),
                                              described.get("deadline_ms")))
    client.check("describe_table finishes inside the 30 s request deadline",
                 elapsed < 30 and int(described.get("elapsed_ms") or 0) < BUDGET_MS,
                 "wall=%.2fs reported=%sms" % (elapsed, described.get("elapsed_ms")))

    _, err, uppercase = _timed(client, "describe_table",
                               {"table": "TOOL_DIMENSION", "schema": "DIAG",
                                "api_key": key})
    client.check("describe_table still lowercases identifiers",
                 not err and uppercase.get("schema") == "diag"
                 and uppercase.get("table") == "tool_dimension",
                 "schema=%s table=%s" % (uppercase.get("schema"),
                                         uppercase.get("table")))

    # -- 4. scope / deny / unknown ----------------------------------------
    _, err, payload = _timed(client, "describe_table",
                             {"table": "events", "schema": "diag", "api_key": key})
    client.check("an exact policy table list stays closed (diag.events denied)",
                 bool(err) and base._error(payload).startswith("TABLE_OUT_OF_SCOPE"),
                 base._error(payload))

    _, err, payload = _timed(client, "describe_table",
                             {"table": "no_such_table_p0", "schema": "public",
                              "api_key": key})
    client.check("an unknown table inside the wildcard schema is reported",
                 bool(err) and "表不存在或无字段" in base._error(payload),
                 base._error(payload))

    _, err, payload = _timed(client, "run_select",
                             {"sql": "SELECT * FROM %s" % DENIED, "api_key": key})
    client.check("deny still wins inside a wildcard schema",
                 bool(err) and base._error(payload).startswith("TABLE_OUT_OF_SCOPE"),
                 base._error(payload))

    elapsed, err, rows = _timed(client, "run_select",
                                {"sql": "SELECT count(*) AS n FROM diag.tool_dimension",
                                 "api_key": key})
    client.check("run_select still works with the 150 s policy timeout",
                 not err and rows.get("ok") is True,
                 base._error(rows) if err else "rows=%s" % rows.get("row_count"))
    client.check("run_select also stays inside the 30 s deadline", elapsed < 30,
                 "wall=%.2fs" % elapsed)

    failed = [name for name, ok, _ in client.results if not ok]
    print("\n%s（%d 项，失败 %d）" % ("全绿 ✓" if not failed else "失败 ✗",
                                     len(client.results), len(failed)))
    if failed:
        print("失败项：%s" % ", ".join(failed))
    return 0 if not failed else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="dsdf-mcp P0 metadata real API smoke")
    ap.add_argument("--port", type=int, default=8773)
    ap.add_argument("--api-key", required=True)
    args = ap.parse_args(argv)
    client = base.Client("http://127.0.0.1:%d" % args.port, args.api_key)
    return run(client, args)


if __name__ == "__main__":
    raise SystemExit(main())
