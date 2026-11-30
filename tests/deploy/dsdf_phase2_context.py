#!/usr/bin/env python3
"""Sign one ``X-Bodhi-Context`` header for dsdf-mcp Phase II manual validation.

This mirrors the WeKnora runtime patch exactly (same payload/format/HMAC), so the
MCP service can be exercised over its real HTTP API before the Go patch ships:

    python3 tests/deploy/dsdf_phase2_context.py --secret <context-secret> \
        --tenant 10000 --user user-1 --session session-1 \
        --agent builtin-smart-reasoning --request-id req-1 --ttl 300

Never log the produced token; it is a bearer credential for one short call.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools" / "dsdf-mcp"))

import context  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sign a dsdf-mcp X-Bodhi-Context header")
    ap.add_argument("--secret", required=True, help="DSDF_CONTEXT_SECRET / BODHI_CONTEXT_SECRET")
    ap.add_argument("--tenant", default="", help="tenant_id")
    ap.add_argument("--user", default="", help="user_id")
    ap.add_argument("--session", default="", help="session_id")
    ap.add_argument("--agent", default="", help="agent_id")
    ap.add_argument("--request-id", default="", help="request_id")
    ap.add_argument("--ttl", type=int, default=300, help="seconds (default 300)")
    ap.add_argument("--subject-json", default="",
                    help="JSON object alternative to the four --tenant/--user/... flags")
    args = ap.parse_args(argv)
    if args.subject_json:
        import json
        subject = context.ContextSubject.from_mapping(json.loads(args.subject_json))
    else:
        subject = context.ContextSubject(tenant_id=args.tenant, user_id=args.user,
                                         session_id=args.session, agent_id=args.agent)
    print(context.sign(args.secret, subject, ttl_seconds=args.ttl,
                       request_id=args.request_id))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
