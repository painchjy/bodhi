"""Scope tickets: signing, expiry, audience and full subject binding."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tools" / "dsdf-mcp"))

import ticket  # noqa: E402

SECRET = "ticket-secret-for-tests"
NOW = 1_800_000_000
SUBJECT = ticket.TicketSubject(tenant_id="tenant-a", user_id="user-1",
                               session_id="session-1", agent_id="agent-1")
DYNAMIC = SimpleNamespace(id="dyn_test", version=2,
                          scope_hash="sha256:" + "a" * 64)


def _payload(ticket_text: str) -> dict:
    body = ticket_text.split(".")[0]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def _token(payload: dict, secret: str = SECRET) -> str:
    body = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    signature = base64.urlsafe_b64encode(
        hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    ).decode("ascii").rstrip("=")
    return body + "." + signature


def test_issue_and_verify_roundtrip():
    token, claims = ticket.issue(SECRET, SUBJECT, DYNAMIC, 300, reason="临时分析",
                                 now=NOW)
    assert len(token.split(".")) == 2
    assert claims.policy_id == "dyn_test"
    assert claims.policy_version == 2
    assert claims.expires_at == NOW + 300
    verified = ticket.verify(SECRET, token, SUBJECT, now=NOW)
    assert verified == claims


def test_payload_carries_the_contract_but_not_the_policy_body():
    token, _ = ticket.issue(SECRET, SUBJECT, DYNAMIC, 300, now=NOW)
    payload = _payload(token)
    assert set(payload) == {"v", "iss", "aud", "jti", "iat", "nbf", "exp", "sub",
                            "policy", "issued_by", "reason"}
    assert payload["v"] == 1
    assert payload["iss"] == "dsdf-mcp"
    assert payload["aud"] == "dsdf-mcp"
    assert payload["issued_by"] == "weknora_hitl"
    assert payload["exp"] - payload["iat"] == 300
    assert payload["sub"] == SUBJECT.to_mapping()
    assert payload["policy"] == {"id": "dyn_test", "version": 2,
                                 "scope_hash": DYNAMIC.scope_hash}
    # The policy body never travels in the ticket.
    assert "allow" not in json.dumps(payload)


def test_reason_is_truncated_and_kid_is_optional():
    _, claims = ticket.issue(SECRET, SUBJECT, DYNAMIC, 60, reason="x" * 500, now=NOW)
    assert len(claims.reason) == 200
    token, claims = ticket.issue(SECRET, SUBJECT, DYNAMIC, 60, now=NOW, kid="k1")
    assert claims.kid == "k1"
    assert _payload(token)["kid"] == "k1"


def test_expired_ticket_is_rejected_with_skew():
    token, _ = ticket.issue(SECRET, SUBJECT, DYNAMIC, 60, now=NOW)
    assert ticket.verify(SECRET, token, SUBJECT, now=NOW + 60 + 30 - 1)
    with pytest.raises(ticket.TicketError) as err:
        ticket.verify(SECRET, token, SUBJECT, now=NOW + 60 + 30)
    assert err.value.code == "TICKET_EXPIRED"


def test_tampered_signature_and_payload_are_rejected():
    token, _ = ticket.issue(SECRET, SUBJECT, DYNAMIC, 60, now=NOW)
    body, signature = token.split(".")
    with pytest.raises(ticket.TicketError) as err:
        ticket.verify(SECRET, body + "." + signature[:-2] + "AA", SUBJECT, now=NOW)
    assert err.value.code == "TICKET_INVALID"
    with pytest.raises(ticket.TicketError):
        ticket.verify("another-secret", token, SUBJECT, now=NOW)
    # A widened scope with an attacker-made signature never verifies.
    widened = _payload(token)
    widened["policy"]["scope_hash"] = "sha256:" + "b" * 64
    with pytest.raises(ticket.TicketError) as err:
        ticket.verify(SECRET, _token(widened, secret="attacker"), SUBJECT, now=NOW)
    assert err.value.code == "TICKET_INVALID"


def test_audience_and_issuer_are_checked():
    payload = _payload(ticket.issue(SECRET, SUBJECT, DYNAMIC, 60, now=NOW)[0])
    with pytest.raises(ticket.TicketError) as err:
        ticket.verify(SECRET, _token(dict(payload, aud="other-mcp")), SUBJECT, now=NOW)
    assert err.value.code == "TICKET_AUDIENCE_MISMATCH"
    with pytest.raises(ticket.TicketError) as err:
        ticket.verify(SECRET, _token(dict(payload, iss="someone-else")), SUBJECT, now=NOW)
    assert err.value.code == "TICKET_INVALID"


@pytest.mark.parametrize("field, code", [
    ("tenant_id", "TICKET_TENANT_MISMATCH"),
    ("user_id", "TICKET_USER_MISMATCH"),
    ("session_id", "TICKET_SESSION_MISMATCH"),
    ("agent_id", "TICKET_AGENT_MISMATCH"),
])
def test_every_subject_field_is_bound(field, code):
    token, _ = ticket.issue(SECRET, SUBJECT, DYNAMIC, 60, now=NOW)
    other = TicketSubjectAlias(**dict(SUBJECT.to_mapping(), **{field: "another"}))
    with pytest.raises(ticket.TicketError) as err:
        ticket.verify(SECRET, token, other, now=NOW)
    assert err.value.code == code


class TicketSubjectAlias:
    """Duck-typed subject (server code passes the context subject)."""

    def __init__(self, **fields):
        for name, value in fields.items():
            setattr(self, name, value)


def test_policy_claims_must_be_complete():
    payload = _payload(ticket.issue(SECRET, SUBJECT, DYNAMIC, 60, now=NOW)[0])
    for broken in (None, {"id": "dyn_test"}, {"id": "", "version": 1,
                                              "scope_hash": "sha256:x"},
                   {"id": "dyn_test", "version": 0, "scope_hash": "sha256:x"}):
        with pytest.raises(ticket.TicketError) as err:
            ticket.verify(SECRET, _token(dict(payload, policy=broken)), SUBJECT, now=NOW)
        assert err.value.code == "TICKET_INVALID"


def test_issue_requires_a_bound_subject_and_a_policy():
    with pytest.raises(ticket.TicketError) as err:
        ticket.issue(SECRET, {"tenant_id": "t", "user_id": "u"}, DYNAMIC, 60, now=NOW)
    assert err.value.code == "TICKET_INVALID"
    with pytest.raises(ticket.TicketError):
        ticket.issue(SECRET, SUBJECT, SimpleNamespace(id="", version=1,
                                                      scope_hash="sha256:x"), 60, now=NOW)
    with pytest.raises(ticket.TicketError):
        ticket.issue(SECRET, SUBJECT, SimpleNamespace(id="dyn", version=1), 60, now=NOW)
    with pytest.raises(ticket.TicketError):
        ticket.issue(SECRET, SUBJECT, DYNAMIC, 0, now=NOW)


def test_verify_requires_a_subject_and_a_secret():
    token, _ = ticket.issue(SECRET, SUBJECT, DYNAMIC, 60, now=NOW)
    with pytest.raises(ticket.TicketError) as err:
        ticket.verify(SECRET, token, None, now=NOW)
    assert err.value.code == "TICKET_INVALID"
    with pytest.raises(ticket.TicketError) as err:
        ticket.verify("", token, SUBJECT, now=NOW)
    assert err.value.code == "TICKET_INVALID"


def test_ticket_signer_caps_the_requested_ttl():
    signer = ticket.TicketSigner(SECRET, max_ttl=120, skew=0)
    assert signer.configured is True
    token, claims = signer.issue(SUBJECT, DYNAMIC, ttl=10_000, now=NOW)
    assert claims.expires_at - claims.issued_at == 120
    assert signer.verify(token, SUBJECT, now=NOW).policy_id == "dyn_test"
    _, defaulted = signer.issue(SUBJECT, DYNAMIC, now=NOW)
    assert defaulted.expires_at - defaulted.issued_at == 120
    assert ticket.TicketSigner("").configured is False
