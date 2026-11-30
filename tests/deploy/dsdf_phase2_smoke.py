#!/usr/bin/env python3
"""Black-box MCP HTTP smoke test for the dsdf-mcp Phase II temp instance.

Phase II-A: the authorization context and the API key travel as *tool arguments*
(``api_key`` / ``tenant_id`` / ``user_id`` / ``session_id`` / ``agent_id`` /
``ticket``), so this run does not need the signed ``X-Bodhi-Context`` header that
WeKnora does not inject yet.  One header-compatibility case is kept at the end
(when ``--context-secret`` is given).

Every check goes through ``GET /health`` or ``POST /mcp`` — the same surface the
agent platform uses.  Tickets are only obtained through ``request_scope_ticket``
(the expired ticket is a deliberate negative case built with the service secret).

Never prints the API key, secrets, context tokens or ticket text.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "dsdf-mcp"))

import context  # noqa: E402
import dynamic_policy  # noqa: E402
import ticket as ticket_mod  # noqa: E402

POLICY_ID = "dyn_public_agents_readonly"
SUBJECT = {"tenant_id": "10000", "user_id": "user-phase2",
           "session_id": "session-phase2", "agent_id": "builtin-smart-reasoning"}


class Client:
    """Minimal MCP HTTP client (streamable HTTP + plain JSON response)."""

    def __init__(self, base: str, api_key: str) -> None:
        self.base = base
        self.api_key = api_key
        self.results: list[tuple[str, bool, str]] = []

    # -- transport ---------------------------------------------------------
    def request(self, method: str, body: dict | None = None,
                header_api_key: str | None = None,
                context_token: str = "") -> tuple[int, dict]:
        """No header by default: tool calls carry the credential as an argument."""
        headers = {"Content-Type": "application/json"}
        if header_api_key:
            headers["X-DSDF-API-Key"] = header_api_key
        if context_token:
            headers["X-Bodhi-Context"] = context_token
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + "/mcp", data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def health(self) -> dict:
        with urllib.request.urlopen(self.base + "/health", timeout=10) as response:
            return json.loads(response.read())

    # -- MCP ---------------------------------------------------------------
    def rpc(self, body: dict, header_api_key: str | None = None,
            context_token: str = "") -> tuple[int, dict]:
        return self.request("POST", body, header_api_key, context_token)

    def call(self, name: str, arguments: dict, header_api_key: str | None = None,
             context_token: str = "") -> tuple[int, bool, dict]:
        status, payload = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": name, "arguments": arguments}},
                                   header_api_key, context_token)
        if status != 200:
            return status, True, payload
        result = payload.get("result") or {}
        text = (result.get("content") or [{}])[0].get("text") or "{}"
        return status, bool(result.get("isError")), json.loads(text)

    # -- assertions --------------------------------------------------------
    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, bool(ok), detail))
        print("%s %s%s" % ("PASS" if ok else "FAIL", name,
                           (" — " + detail) if detail else ""))


def _args(api_key: str, **overrides) -> dict:
    """The argument payload the agent platform injects into every tool call."""
    data = {"api_key": api_key, **SUBJECT}
    data.update(overrides)
    return data


def _error(payload: dict) -> str:
    return str(payload.get("error") or "")[:120]


def _tables(rows) -> list[str]:
    return sorted("%s.%s" % (row.get("schema_name"), row.get("table_name"))
                  for row in rows or [])



def run(client: Client, args: argparse.Namespace) -> int:
    key = args.api_key

    health = client.health()
    dumped_health = json.dumps(health)
    client.check("health reports Phase II flags",
                 health.get("api_key_required") is True
                 and health.get("dynamic_policy_count") == 1
                 and health.get("ticket_enabled") is True
                 and health.get("context_header_enabled") is bool(args.context_secret),
                 json.dumps({name: health.get(name) for name in
                             ("tools", "api_key_required", "dynamic_policy_count",
                              "ticket_enabled", "context_header_enabled")}))
    client.check("health leaks no secrets",
                 key not in dumped_health
                 and args.ticket_secret not in dumped_health
                 and (not args.context_secret or args.context_secret not in dumped_health))

    status, payload = client.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 header_api_key="wrong-key")
    client.check("wrong API key header rejected",
                 status == 401 and payload.get("error") == "API_KEY_INVALID",
                 "HTTP %s" % status)
    status, payload = client.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    client.check("missing API key rejected",
                 status == 401 and payload.get("error") == "API_KEY_INVALID",
                 "HTTP %s" % status)

    status, payload = client.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 header_api_key=key)
    names = [tool["name"] for tool in (payload.get("result") or {}).get("tools", [])]
    client.check("tools/list returns 4 tools",
                 status == 200 and names == ["list_tables", "describe_table",
                                             "run_select", "request_scope_ticket"],
                 ",".join(names))

    # -- Phase II-A: credential + caller context as tool arguments ---------
    status, err, fixed = client.call("list_tables", {"api_key": key})
    fixed_tables = _tables(fixed.get("tables"))
    client.check("api_key argument only -> fixed policy works",
                 status == 200 and not err and fixed.get("count", 0) > 0,
                 "count=%s tables=%s" % (fixed.get("count"), fixed_tables[:4]))
    client.check("fixed policy does not expose public.custom_agents",
                 "public.custom_agents" not in fixed_tables)

    status, err, payload = client.call("list_tables", {"api_key": "wrong-key"})
    client.check("wrong api_key argument rejected",
                 status == 401 and payload.get("error") == "API_KEY_INVALID",
                 "HTTP %s" % status)

    status, err, payload = client.call("request_scope_ticket",
                                       {"api_key": key, "policy_id": POLICY_ID})
    client.check("ticket request without context arguments refused",
                 status == 200 and err
                 and _error(payload).startswith("TICKET_CONTEXT_REQUIRED"),
                 _error(payload))

    status, err, payload = client.call("request_scope_ticket",
                                       {"api_key": key, "policy_id": POLICY_ID,
                                        "tenant_id": "10000"})
    client.check("partial context arguments fail closed",
                 status == 200 and err and _error(payload).startswith("CONTEXT_INVALID"),
                 _error(payload))

    status, err, issued = client.call("request_scope_ticket",
                                      {"policy_id": POLICY_ID,
                                       "reason": "phase2 smoke test", **_args(key)})
    ticket_text = str(issued.get("ticket") or "")
    summary = issued.get("scope_summary") or {}
    client.check("request_scope_ticket issues a ticket from arguments",
                 not err and bool(ticket_text),
                 "policy=%s version=%s expires_at=%s"
                 % (issued.get("policy_id"), issued.get("policy_version"),
                    issued.get("expires_at")))
    client.check("scope_summary has allow/limits and no where predicate",
                 summary.get("allow") == ["public.custom_agents"]
                 and "limits" in summary and "row_filter_count" in summary
                 and "where" not in json.dumps(summary),
                 json.dumps(summary, ensure_ascii=False))

    status, err, listed = client.call("list_tables",
                                      {"ticket": ticket_text, **_args(key)})
    dynamic_tables = _tables(listed.get("tables"))
    client.check("ticket + same arguments switches list_tables",
                 not err and dynamic_tables == ["public.custom_agents"],
                 ",".join(dynamic_tables) or _error(listed))

    status, err, described = client.call(
        "describe_table", {"table": "custom_agents", "schema": "public",
                           "ticket": ticket_text, **_args(key)})
    client.check("ticket allows describe_table(public.custom_agents)",
                 not err and described.get("count", 0) > 0,
                 "columns=%s schema=%s" % (described.get("count"),
                                           described.get("schema")))

    sql = "SELECT count(*) AS n FROM public.custom_agents"
    status, err, ran = client.call("run_select",
                                   {"sql": sql, "ticket": ticket_text, **_args(key)})
    rows = ran.get("rows") or []
    client.check("ticket allows run_select(public.custom_agents)",
                 not err and ran.get("row_count") == 1,
                 "rows=%s n=%s max_rows=%s"
                 % (ran.get("row_count"), rows[0].get("n") if rows else None,
                    ran.get("max_rows")))

    status, err, denied = client.call("run_select", {"sql": sql, **_args(key)})
    client.check("no ticket -> public.custom_agents stays out of scope",
                 err and _error(denied).startswith("TABLE_OUT_OF_SCOPE"),
                 _error(denied))

    for label, override, code in (
            ("session", {"session_id": "session-other"}, "TICKET_SESSION_MISMATCH"),
            ("user", {"user_id": "user-other"}, "TICKET_USER_MISMATCH"),
            ("tenant", {"tenant_id": "10001"}, "TICKET_TENANT_MISMATCH"),
            ("agent", {"agent_id": "other-agent"}, "TICKET_AGENT_MISMATCH")):
        status, err, payload = client.call(
            "list_tables", {"ticket": ticket_text, **_args(key, **override)})
        client.check("ticket bound to another %s is rejected" % label,
                     err and _error(payload).startswith(code), _error(payload))

    status, err, payload = client.call(
        "list_tables", {"ticket": ticket_text, "api_key": key, "tenant_id": "10000",
                        "user_id": "user-phase2", "session_id": "session-phase2"})
    client.check("ticket bound agent cannot be dropped",
                 err and _error(payload).startswith("TICKET_AGENT_MISMATCH"),
                 _error(payload))

    status, err, payload = client.call("list_tables",
                                       {"ticket": ticket_text[:-2] + "AA",
                                        **_args(key)})
    client.check("tampered ticket is rejected",
                 err and _error(payload).startswith("TICKET_INVALID"), _error(payload))

    registry = dynamic_policy.DynamicPolicyRegistry.load(args.dynamic_policies)
    dynamic = registry.get(POLICY_ID)
    expired, _ = ticket_mod.issue(args.ticket_secret, ticket_mod.TicketSubject(**SUBJECT),
                                  dynamic, 60, now=time.time() - 3600)
    status, err, payload = client.call("list_tables", {"ticket": expired, **_args(key)})
    client.check("expired ticket is rejected",
                 err and _error(payload).startswith("TICKET_EXPIRED"), _error(payload))


    # -- Optional header compatibility (future WeKnora patch) --------------
    ctx = ""
    header_ticket = ""
    if args.context_secret:
        ctx = context.sign(args.context_secret, context.ContextSubject(**SUBJECT),
                           ttl_seconds=300, request_id="req-phase2")
        status, err, issued_header = client.call(
            "request_scope_ticket", {"policy_id": POLICY_ID, "reason": "header compat"},
            header_api_key=key, context_token=ctx)
        header_ticket = str(issued_header.get("ticket") or "")
        client.check("header compat: ticket issued without context arguments",
                     not err and bool(header_ticket), _error(issued_header))
        status, err, listed_header = client.call(
            "list_tables", {"ticket": header_ticket},
            header_api_key=key, context_token=ctx)
        client.check("header compat: ticket works with the header only",
                     not err and _tables(listed_header.get("tables"))
                     == ["public.custom_agents"], _error(listed_header))
        status, payload = client.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                     header_api_key=key,
                                     context_token=ctx[:-3] + "abc")
        client.check("invalid X-Bodhi-Context rejects the whole request",
                     status == 401 and payload.get("error") == "CONTEXT_INVALID",
                     "HTTP %s" % status)
        status, err, payload = client.call(
            "list_tables",
            {"api_key": key, "tenant_id": "10000", "user_id": "user-phase2",
             "session_id": "session-other"},
            context_token=ctx)
        client.check("header and argument context conflict is refused",
                     err and "CONTEXT_INVALID" in _error(payload), _error(payload))

    log = Path(args.log).read_text(encoding="utf-8", errors="replace")
    client.check("audit log has ticket_issued with jti and policy",
                 '"event": "ticket_issued"' in log and '"jti"' in log
                 and '"policy_id": "dyn_public_agents_readonly"' in log)
    client.check("audit log marks policy_source=ticket for ticket calls",
                 '"policy_source": "ticket"' in log and '"ticket_jti"' in log)
    client.check("audit log has tool_call entries", '"event": "tool_call"' in log)
    client.check("log leaks no secrets or ticket/context text",
                 key not in log and args.ticket_secret not in log
                 and (not args.context_secret or args.context_secret not in log)
                 and ticket_text not in log
                 and (not header_ticket or header_ticket not in log)
                 and (not ctx or ctx not in log))
    client.check("log has no SQL text", "SELECT count" not in log)

    failed = [name for name, ok, _ in client.results if not ok]
    print("\n%s（%d 项，失败 %d）" % ("全绿 ✓" if not failed else "失败 ✗",
                                     len(client.results), len(failed)))
    if failed:
        print("失败项：%s" % ", ".join(failed))
    return 0 if not failed else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="dsdf-mcp Phase II real API smoke test")
    ap.add_argument("--port", type=int, default=8773)
    ap.add_argument("--api-key", required=True,
                    help="passed as the api_key tool argument (and tools/list header)")
    ap.add_argument("--ticket-secret", required=True)
    ap.add_argument("--context-secret", default="",
                    help="optional: enables the X-Bodhi-Context compatibility checks")
    ap.add_argument("--dynamic-policies", required=True)
    ap.add_argument("--log", required=True)
    args = ap.parse_args(argv)
    client = Client("http://127.0.0.1:%d" % args.port, args.api_key)
    return run(client, args)


if __name__ == "__main__":
    raise SystemExit(main())
