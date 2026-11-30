"""Signed caller context (X-Bodhi-Context): format, signature, audience, expiry."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tools" / "dsdf-mcp"))

import context  # noqa: E402

SECRET = "context-secret-for-tests"
NOW = 1_800_000_000
SUBJECT = context.ContextSubject(tenant_id="tenant-a", user_id="user-1",
                                 session_id="session-1", agent_id="agent-1")


def _token(payload: dict, secret: str = SECRET) -> str:
    """Independent encoder: pins the documented wire format."""
    body = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    signature = base64.urlsafe_b64encode(
        hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    ).decode("ascii").rstrip("=")
    return body + "." + signature


def _payload(exp_offset: int = 60, **overrides) -> dict:
    payload = {"v": 1, "aud": "dsdf-mcp", "iat": NOW, "nbf": NOW,
               "exp": NOW + exp_offset, "jti": "jti-1",
               "sub": SUBJECT.to_mapping(), "request_id": "req-1"}
    payload.update(overrides)
    return payload


def _body(token: str) -> dict:
    body = token.split(".")[0]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def test_sign_and_verify_roundtrip():
    token = context.sign(SECRET, SUBJECT, ttl_seconds=60, now=NOW, request_id="req-1")
    assert token.count(".") == 1
    assert context.verify(SECRET, token, now=NOW) == SUBJECT


def test_payload_has_the_documented_fields():
    payload = _body(context.sign(SECRET, SUBJECT, ttl_seconds=60, now=NOW,
                                 request_id="req-1"))
    assert set(payload) == {"v", "aud", "iat", "nbf", "exp", "jti", "sub", "request_id"}
    assert payload["v"] == 1
    assert payload["aud"] == "dsdf-mcp"
    assert payload["exp"] - payload["iat"] == 60
    assert payload["sub"] == SUBJECT.to_mapping()
    assert payload["request_id"] == "req-1"


def test_verify_accepts_the_independently_built_format():
    assert context.verify(SECRET, _token(_payload()), now=NOW) == SUBJECT


def test_tampered_payload_is_rejected():
    body, signature = _token(_payload()).split(".")
    forged = _token(_payload(sub={"tenant_id": "tenant-b", "user_id": "user-1",
                                 "session_id": "session-1", "agent_id": "agent-1"}))
    with pytest.raises(context.ContextError) as err:
        context.verify(SECRET, forged.split(".")[0] + "." + signature, now=NOW)
    assert err.value.code == "CONTEXT_INVALID"
    assert body != forged.split(".")[0]


def test_wrong_secret_and_broken_tokens_are_rejected():
    token = context.sign(SECRET, SUBJECT, ttl_seconds=60, now=NOW)
    with pytest.raises(context.ContextError) as err:
        context.verify("another-secret", token, now=NOW)
    assert err.value.code == "CONTEXT_INVALID"
    for broken in ("", "   ", "abc", "a.b.c", "!!!.???", token.split(".")[0]):
        with pytest.raises(context.ContextError) as err:
            context.verify(SECRET, broken, now=NOW)
        assert err.value.code == "CONTEXT_INVALID"


def test_expired_and_not_yet_valid_tokens_are_rejected():
    token = context.sign(SECRET, SUBJECT, ttl_seconds=60, now=NOW)
    # Valid until exp + skew (exclusive), then CONTEXT_EXPIRED.
    assert context.verify(SECRET, token, now=NOW + 60 + 30 - 1)
    with pytest.raises(context.ContextError) as err:
        context.verify(SECRET, token, now=NOW + 60 + 30)
    assert err.value.code == "CONTEXT_EXPIRED"

    future = _token(_payload(exp_offset=600, nbf=NOW + 600))
    with pytest.raises(context.ContextError) as err:
        context.verify(SECRET, future, now=NOW)
    assert err.value.code == "CONTEXT_INVALID"


def test_audience_mismatch_is_reported():
    with pytest.raises(context.ContextError) as err:
        context.verify(SECRET, _token(_payload(aud="other-mcp")), now=NOW)
    assert err.value.code == "CONTEXT_AUDIENCE_MISMATCH"


def test_subject_must_be_present_and_bound():
    for sub in (None, {}, {"tenant_id": "tenant-a"},
                {"tenant_id": "tenant-a", "user_id": "user-1"},
                {"tenant_id": "tenant-a", "user_id": "user-1", "session_id": "  "}):
        with pytest.raises(context.ContextError) as err:
            context.verify(SECRET, _token(_payload(sub=sub)), now=NOW)
        assert err.value.code == "CONTEXT_INVALID"
    assert not context.ContextSubject(tenant_id="t", user_id="u").is_bound


def test_missing_or_empty_secret_fails_closed():
    token = context.sign(SECRET, SUBJECT, ttl_seconds=60, now=NOW)
    for secret in ("", None):
        with pytest.raises(context.ContextError) as err:
            context.verify(secret, token, now=NOW)
        assert err.value.code == "CONTEXT_INVALID"
        with pytest.raises(context.ContextError):
            context.sign(secret, SUBJECT, ttl_seconds=60, now=NOW)


def test_context_verifier_wrapper():
    verifier = context.ContextVerifier(SECRET, skew=0)
    token = context.sign(SECRET, SUBJECT, ttl_seconds=60, now=NOW)
    assert verifier.configured is True
    assert verifier.verify(token, now=NOW) == SUBJECT
    assert context.ContextVerifier("").configured is False
