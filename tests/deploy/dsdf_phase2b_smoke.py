#!/usr/bin/env python3
"""Black-box MCP smoke test for the dsdf-mcp Phase II-B temp instance (8773).

Covers the two required acceptance scenarios against the real DWS:

A. allow/deny schemas: the fixed policy *allows* ``diag.*`` and
   ``public.custom_agents`` but explicitly *denies* ``public.custom_agents``, so
   ``list_tables`` / ``describe_table`` / ``run_select`` must all agree.
B. required WHERE predicates: the ticket-bound dynamic policy allows
   ``public.custom_agents`` with ``row_filters=[{"table": "public.custom_agents",
   "where": "tenant_id = 10000"}]``.  A query without the predicate is refused
   with ``ROW_FILTER_NOT_SATISFIED``; every alias / subquery / CTE must carry it;
   ``JOIN ... ON a.tenant_id = b.tenant_id`` propagates it; aggregation, GROUP BY
   and LIMIT stay usable; ``list_tables`` / ``describe_table`` are unaffected.

Calls go through ``POST /mcp`` with the credential and caller context as tool
arguments (Phase II-A path).  Never prints the API key, secrets or ticket text.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "deploy"))
sys.path.insert(0, str(REPO / "tools" / "dsdf-mcp"))

import dsdf_phase2_smoke as base  # noqa: E402  (shared MCP client)
import dynamic_policy  # noqa: E402

POLICY_ID = "dyn_public_agents_tenant"
PLACEHOLDER_POLICY_ID = "dyn_public_agents_subject_tenant"
WHERE = "tenant_id = 10000"
TABLE = "public.custom_agents"


def _tenant(value):
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return None


def _expect_refused(client, label, sql, args):
    status, err, payload = client.call("run_select", {"sql": sql, **args})
    message = base._error(payload)
    client.check(label, bool(err) and message.startswith("ROW_FILTER_NOT_SATISFIED")
                 and TABLE in message and WHERE in message, message)


def _expect_ok(client, label, sql, args):
    status, err, payload = client.call("run_select", {"sql": sql, **args})
    client.check(label, not err and payload.get("ok") is True,
                 base._error(payload) if err
                 else "row_count=%s" % payload.get("row_count"))
    return payload


def _run_placeholder_policy(client, subject) -> None:
    """The ``:tenant_id`` placeholder is filled from the call arguments."""
    status, err, issued = client.call("request_scope_ticket",
                                      {"policy_id": PLACEHOLDER_POLICY_ID,
                                       "reason": "phase2b placeholder", **subject})
    ticket_text = str(issued.get("ticket") or "")
    client.check("B: ticket issued for the placeholder policy",
                 not err and bool(ticket_text),
                 "policy=%s version=%s" % (issued.get("policy_id"),
                                           issued.get("policy_version")))
    call_args = {**subject, "ticket": ticket_text}

    _expect_ok(client, "B: :tenant_id resolves to the calling tenant",
               "SELECT count(*) AS n FROM %s WHERE tenant_id = 10000" % TABLE,
               call_args)
    status, err, payload = client.call(
        "run_select", {"sql": "SELECT * FROM %s" % TABLE, **call_args})
    client.check("B: placeholder policy still requires the predicate",
                 bool(err) and base._error(payload).startswith("ROW_FILTER_NOT_SATISFIED")
                 and ":tenant_id" in base._error(payload), base._error(payload))
    status, err, payload = client.call(
        "run_select", {"sql": "SELECT * FROM %s WHERE tenant_id = 10001" % TABLE,
                       **call_args})
    client.check("B: placeholder value cannot be widened",
                 bool(err) and base._error(payload).startswith("ROW_FILTER_NOT_SATISFIED"),
                 base._error(payload))


def run(client, args: argparse.Namespace) -> int:
    key = args.api_key

    health = client.health()
    client.check("health: Phase II flags and dynamic policy count",
                 health.get("api_key_required") is True
                 and health.get("dynamic_policy_count") == 2
                 and health.get("ticket_enabled") is True,
                 json.dumps({name: health.get(name) for name in
                             ("tools", "api_key_required", "dynamic_policy_count",
                              "ticket_enabled")}))
    dumped = json.dumps(health)
    client.check("health leaks no secrets",
                 key not in dumped and args.ticket_secret not in dumped)

    # -- A. allow/deny schemas on the fixed policy -------------------------
    status, err, listed = client.call("list_tables", {"api_key": key})
    fixed_tables = base._tables(listed.get("tables"))
    public_listed = [name for name in fixed_tables if name.startswith("public.")]
    client.check("A: list_tables follows allow (diag.*) and deny (public.custom_agents)",
                 not err and any(name.startswith("diag.") for name in fixed_tables)
                 and TABLE not in fixed_tables,
                 "diag=%d public=%s" % (len(fixed_tables), public_listed))

    status, err, payload = client.call(
        "describe_table", {"table": "custom_agents", "schema": "public",
                           "api_key": key})
    client.check("A: describe_table(public.custom_agents) is out of scope",
                 bool(err) and base._error(payload).startswith("TABLE_OUT_OF_SCOPE"),
                 base._error(payload))

    status, err, payload = client.call(
        "run_select", {"sql": "SELECT * FROM %s" % TABLE, "api_key": key})
    client.check("A: run_select(public.custom_agents) is out of scope",
                 bool(err) and base._error(payload).startswith("TABLE_OUT_OF_SCOPE"),
                 base._error(payload))

    candidates = [name for name in fixed_tables if name.startswith("diag.")][:4]
    attempts = []
    for scope_table in candidates:
        status, err, payload = client.call(
            "run_select", {"sql": "SELECT * FROM %s" % scope_table,
                           "max_rows": 1, "api_key": key})
        if not err and payload.get("ok") is True:
            attempts.append((scope_table, ""))
            break
        attempts.append((scope_table, base._error(payload)))
    client.check("A: run_select on an allowed diag table works",
                 bool(attempts) and not attempts[-1][1],
                 " | ".join("%s%s" % (name, (" -> " + why) if why else "")
                            for name, why in attempts) or "no diag table listed")

    # -- B. required WHERE predicate via the ticket ------------------------
    subject = base._args(key)
    status, err, issued = client.call("request_scope_ticket",
                                      {"policy_id": POLICY_ID,
                                       "reason": "phase2b smoke", **subject})
    ticket_text = str(issued.get("ticket") or "")
    summary = issued.get("scope_summary") or {}
    client.check("B: ticket issued for the tenant-filtered policy",
                 not err and bool(ticket_text),
                 "policy=%s version=%s" % (issued.get("policy_id"),
                                           issued.get("policy_version")))
    client.check("B: scope_summary shows 1 row filter and no predicate text",
                 summary.get("row_filter_count") == 1
                 and summary.get("allow") == [TABLE]
                 and "where" not in summary and "row_filters" not in summary,
                 json.dumps(summary, ensure_ascii=False))
    return _run_filters(client, args, subject, ticket_text)


def _run_filters(client, args, subject, ticket_text) -> int:
    """Scenario B: every occurrence of the filtered table needs the predicate."""
    args_with_ticket = {**subject, "ticket": ticket_text}

    status, err, listed = client.call("list_tables", args_with_ticket)
    client.check("B: list_tables is not limited by the row filter",
                 not err and base._tables(listed.get("tables")) == [TABLE],
                 base._error(listed) or ",".join(base._tables(listed.get("tables"))))

    status, err, described = client.call(
        "describe_table", {"table": "custom_agents", "schema": "public",
                           **args_with_ticket})
    client.check("B: describe_table is not limited by the row filter",
                 not err and described.get("count", 0) > 0,
                 base._error(described) if err
                 else "columns=%s" % described.get("count"))

    _expect_refused(client, "B: query without the predicate is refused",
                    "SELECT * FROM %s" % TABLE, args_with_ticket)
    _expect_refused(client, "B: a different tenant value is refused",
                    "SELECT * FROM %s WHERE tenant_id = 10001" % TABLE,
                    args_with_ticket)

    rows = _expect_ok(client, "B: query with the predicate runs",
                      "SELECT * FROM %s WHERE %s" % (TABLE, WHERE),
                      args_with_ticket)
    tenants = {_tenant(row.get("tenant_id")) for row in rows.get("rows") or []}
    client.check("B: every returned row belongs to tenant 10000",
                 tenants <= {10000}, "tenants=%s rows=%s"
                 % (sorted(tenants), rows.get("row_count")))

    _expect_ok(client, "B: aggregate is allowed once the predicate is present",
               "SELECT count(*) AS n FROM %s WHERE %s" % (TABLE, WHERE),
               args_with_ticket)
    _expect_ok(client, "B: GROUP BY / LIMIT are allowed once the predicate is present",
               "SELECT tenant_id, count(*) AS n FROM %s WHERE %s "
               "GROUP BY tenant_id LIMIT 5" % (TABLE, WHERE), args_with_ticket)

    _expect_refused(client, "B: one unfiltered alias of a self join is refused",
                    "SELECT count(*) FROM %s a, %s b WHERE a.tenant_id = 10000"
                    % (TABLE, TABLE), args_with_ticket)
    _expect_ok(client, "B: every alias filtered is allowed",
               "SELECT count(*) FROM %s a, %s b "
               "WHERE a.tenant_id = 10000 AND b.tenant_id = 10000" % (TABLE, TABLE),
               args_with_ticket)
    _expect_ok(client, "B: JOIN tenant_id equality propagates to the other alias",
               "SELECT count(*) FROM %s a JOIN %s b "
               "ON a.tenant_id = b.tenant_id WHERE a.tenant_id = 10000"
               % (TABLE, TABLE), args_with_ticket)

    _expect_refused(client, "B: subquery without the predicate is refused",
                    "SELECT count(*) FROM (SELECT * FROM %s) s" % TABLE,
                    args_with_ticket)
    _expect_ok(client, "B: subquery with the predicate is allowed",
               "SELECT count(*) FROM (SELECT * FROM %s WHERE %s) s"
               % (TABLE, WHERE), args_with_ticket)
    _expect_refused(client, "B: CTE without the predicate is refused",
                    "WITH c AS (SELECT * FROM %s) SELECT count(*) FROM c" % TABLE,
                    args_with_ticket)
    _expect_ok(client, "B: CTE with the predicate is allowed",
               "WITH c AS (SELECT * FROM %s WHERE %s) SELECT count(*) FROM c"
               % (TABLE, WHERE), args_with_ticket)

    status, err, payload = client.call("run_select",
                                       {"sql": "SELECT * FROM %s" % TABLE, **subject})
    client.check("B: without the ticket the table stays out of scope",
                 bool(err) and base._error(payload).startswith("TABLE_OUT_OF_SCOPE"),
                 base._error(payload))

    _run_placeholder_policy(client, subject)

    log = Path(args.log).read_text(encoding="utf-8", errors="replace")
    client.check("log records the predicate denial reason",
                 '"reason": "row_filter_not_satisfied"' in log
                 and '"row_filter_count": 1' in log)
    client.check("log leaks no secrets, ticket or predicate text",
                 args.api_key not in log and args.ticket_secret not in log
                 and ticket_text not in log and WHERE not in log)
    client.check("log has no SQL text", "SELECT count(" not in log)

    failed = [name for name, ok, _ in client.results if not ok]
    print("\n%s（%d 项，失败 %d）" % ("全绿 ✓" if not failed else "失败 ✗",
                                     len(client.results), len(failed)))
    if failed:
        print("失败项：%s" % ", ".join(failed))
    return 0 if not failed else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="dsdf-mcp Phase II-B real API smoke test")
    ap.add_argument("--port", type=int, default=8773)
    ap.add_argument("--api-key", required=True)
    ap.add_argument("--ticket-secret", required=True)
    ap.add_argument("--dynamic-policies", required=True)
    ap.add_argument("--log", required=True)
    args = ap.parse_args(argv)
    registry = dynamic_policy.DynamicPolicyRegistry.load(args.dynamic_policies)
    if registry.get(POLICY_ID) is None:  # fail early on a wrong policy file
        print("动态策略文件缺少 %s" % POLICY_ID, file=sys.stderr)
        return 2
    client = base.Client("http://127.0.0.1:%d" % args.port, args.api_key)
    return run(client, args)


if __name__ == "__main__":
    raise SystemExit(main())


