"""Scope tickets (Phase II, option A) for dsdf-mcp.

A ticket is a short-lived, HMAC-signed grant that binds one *predefined* dynamic
policy to the verified caller subject (tenant/user/session/agent):

    ticket = base64url(payload) + "." + base64url(HMAC-SHA256(secret, base64url(payload)))
    payload = {v, iss, aud, jti, iat, nbf, exp, sub, policy{id,version,scope_hash},
               issued_by, reason}

The same HMAC-over-encoded-body construction as ``context.py`` keeps the two
formats independent (separate secrets) but structurally identical.

Tickets never carry the policy body: only ``policy.id`` / ``version`` /
``scope_hash``.  The service resolves the actual policy from its own registry,
so a tampered or stale ticket cannot widen the scope.  Raw tickets are never
logged.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Mapping

TICKET_AUDIENCE = "dsdf-mcp"
TICKET_ISSUER = "dsdf-mcp"
TICKET_ISSUED_BY = "weknora_hitl"
TICKET_VERSION = 1
DEFAULT_TICKET_MAX_TTL = 900
DEFAULT_SKEW_SECONDS = 30
SUBJECT_FIELDS = ("tenant_id", "user_id", "session_id", "agent_id")
_MISMATCH_CODES = (
    ("tenant_id", "TICKET_TENANT_MISMATCH"),
    ("user_id", "TICKET_USER_MISMATCH"),
    ("session_id", "TICKET_SESSION_MISMATCH"),
    ("agent_id", "TICKET_AGENT_MISMATCH"),
)
_B64URL = re.compile(r"^[A-Za-z0-9_-]+$")


class TicketError(ValueError):
    """Raised when a ticket cannot be issued or does not match this call.

    ``code`` is the stable error token (see docs/dsdf-mcp-phase2-ticket.md §4);
    it never contains the ticket text or any secret.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = str(code)
        self.detail = str(detail)
        super().__init__("%s: %s" % (self.code, detail) if detail else self.code)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    raise TicketError("TICKET_INVALID", "subject field must be a string")


@dataclass(frozen=True)
class TicketSubject:
    """Subject bound into a ticket; must match the verified context exactly."""

    tenant_id: str = ""
    user_id: str = ""
    session_id: str = ""
    agent_id: str = ""

    @classmethod
    def from_mapping(cls, data: Any) -> "TicketSubject":
        if not isinstance(data, Mapping):
            raise TicketError("TICKET_INVALID", "sub must be an object")
        return cls(**{name: _text(data.get(name)) for name in SUBJECT_FIELDS})

    @classmethod
    def from_subject(cls, subject: Any) -> "TicketSubject":
        """Bind either a :class:`context.ContextSubject` or a plain object."""
        if isinstance(subject, TicketSubject):
            return subject
        if isinstance(subject, Mapping):
            return cls.from_mapping(subject)
        return cls(**{name: _text(getattr(subject, name, "")) for name in SUBJECT_FIELDS})

    def to_mapping(self) -> dict[str, str]:
        return {name: getattr(self, name) for name in SUBJECT_FIELDS}

    def mismatch(self, other: "TicketSubject") -> str:
        """Return the first mismatch error code, or ``''`` when fully bound."""
        for name, code in _MISMATCH_CODES:
            if getattr(self, name) != getattr(other, name):
                return code
        return ""


@dataclass(frozen=True)
class TicketClaims:
    """Verified ticket content.  Never stores the raw token."""

    jti: str
    subject: TicketSubject
    policy_id: str
    policy_version: int
    scope_hash: str
    reason: str = ""
    issued_by: str = TICKET_ISSUED_BY
    issued_at: int = 0
    not_before: int = 0
    expires_at: int = 0
    kid: str = ""


def _secret(secret: Any) -> bytes:
    text = str(secret if secret is not None else "")
    if not text:
        raise TicketError("TICKET_INVALID", "ticket secret is not configured")
    return text.encode("utf-8")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(segment: Any) -> bytes:
    text = str(segment if segment is not None else "")
    if not text or not _B64URL.match(text):
        raise TicketError("TICKET_INVALID", "segment is not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, binascii.Error) as exc:  # pragma: no cover - regex guards it
        raise TicketError("TICKET_INVALID", "segment is not base64url") from exc


def _mac(secret: bytes, body: str) -> bytes:
    return hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest()


def _clock(now: float | None) -> float:
    return time.time() if now is None else float(now)


def _split(token: Any) -> tuple[str, str]:
    parts = str(token if token is not None else "").strip().split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise TicketError("TICKET_INVALID", "malformed ticket")
    return parts[0], parts[1]


def _payload(body: str) -> dict:
    try:
        data = json.loads(_b64url_decode(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise TicketError("TICKET_INVALID", "payload is not JSON") from exc
    if not isinstance(data, dict):
        raise TicketError("TICKET_INVALID", "payload must be an object")
    return data


def _int_claim(data: Mapping[str, Any], name: str, default: int | None = None) -> int:
    value = data.get(name, default)
    if value is None:
        raise TicketError("TICKET_INVALID", "missing %s" % name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TicketError("TICKET_INVALID", "%s must be a number" % name)
    return int(value)


def issue(secret: Any, subject: Any, dynamic: Any, ttl: int, reason: str = "",
          now: float | None = None, kid: str = "") -> tuple[str, TicketClaims]:
    """Issue one ticket bound to ``subject`` and one dynamic policy.

    ``dynamic`` only needs ``id`` / ``version`` / ``scope_hash``: the policy body
    stays in the service registry, never in the ticket.  Returns the encoded
    ticket and its claims (for audit/response fields).
    """
    key = _secret(secret)
    bound = TicketSubject.from_subject(subject)
    if not (bound.tenant_id and bound.user_id and bound.session_id):
        raise TicketError("TICKET_INVALID", "subject is not bound")
    policy_id = str(getattr(dynamic, "id", "") or "").strip()
    if not policy_id:
        raise TicketError("TICKET_INVALID", "dynamic policy has no id")
    version = int(getattr(dynamic, "version", 0) or 0)
    if version <= 0:
        raise TicketError("TICKET_INVALID", "dynamic policy has no version")
    scope = str(getattr(dynamic, "scope_hash", "") or "").strip()
    if not scope:
        raise TicketError("TICKET_INVALID", "dynamic policy has no scope hash")
    lifetime = int(ttl)
    if lifetime <= 0:
        raise TicketError("TICKET_INVALID", "ttl must be positive")
    issued = int(_clock(now))
    jti = uuid.uuid4().hex
    payload = {
        "v": TICKET_VERSION,
        "iss": TICKET_ISSUER,
        "aud": TICKET_AUDIENCE,
        "jti": jti,
        "iat": issued,
        "nbf": issued,
        "exp": issued + lifetime,
        "sub": bound.to_mapping(),
        "policy": {"id": policy_id, "version": version, "scope_hash": scope},
        "issued_by": TICKET_ISSUED_BY,
        "reason": str(reason or "")[:200],
    }
    if kid:
        payload["kid"] = str(kid)
    body = _b64url_encode(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8"))
    token = body + "." + _b64url_encode(_mac(key, body))
    claims = TicketClaims(
        jti=jti, subject=bound, policy_id=policy_id, policy_version=version,
        scope_hash=scope, reason=payload["reason"], issued_by=TICKET_ISSUED_BY,
        issued_at=issued, not_before=issued, expires_at=issued + lifetime,
        kid=str(kid or ""))
    return token, claims


def verify(secret: Any, token: Any, subject: Any, now: float | None = None,
           skew: int = DEFAULT_SKEW_SECONDS) -> TicketClaims:
    """Verify a ticket against the *current* verified context subject."""
    key = _secret(secret)
    if subject is None:
        raise TicketError("TICKET_INVALID", "subject is required")
    expected = TicketSubject.from_subject(subject)
    body, signature = _split(token)
    if not hmac.compare_digest(_mac(key, body), _b64url_decode(signature)):
        raise TicketError("TICKET_INVALID", "signature mismatch")
    data = _payload(body)
    if _int_claim(data, "v", 0) != TICKET_VERSION:
        raise TicketError("TICKET_INVALID", "unsupported version")
    if str(data.get("iss") or "") != TICKET_ISSUER:
        raise TicketError("TICKET_INVALID", "unexpected issuer")
    if str(data.get("aud") or "") != TICKET_AUDIENCE:
        raise TicketError("TICKET_AUDIENCE_MISMATCH",
                          "aud must be %s" % TICKET_AUDIENCE)
    issued = _int_claim(data, "iat", 0)
    not_before = _int_claim(data, "nbf", issued)
    expires = _int_claim(data, "exp", 0)
    clock = _clock(now)
    if clock + int(skew) < not_before:
        raise TicketError("TICKET_INVALID", "ticket is not valid yet")
    if clock >= expires + int(skew):
        raise TicketError("TICKET_EXPIRED", "ticket expired")

    bound = TicketSubject.from_mapping(data.get("sub"))
    mismatch = bound.mismatch(expected)
    if mismatch:
        raise TicketError(mismatch, "ticket is bound to another subject")

    policy = data.get("policy")
    if not isinstance(policy, Mapping):
        raise TicketError("TICKET_INVALID", "policy claim is missing")
    policy_id = str(policy.get("id") or "").strip()
    scope_hash = str(policy.get("scope_hash") or "").strip()
    version = _int_claim(policy, "version", 0)
    if not policy_id or not scope_hash or version <= 0:
        raise TicketError("TICKET_INVALID", "policy claim is incomplete")
    return TicketClaims(
        jti=str(data.get("jti") or ""),
        subject=bound,
        policy_id=policy_id,
        policy_version=version,
        scope_hash=scope_hash,
        reason=str(data.get("reason") or ""),
        issued_by=str(data.get("issued_by") or ""),
        issued_at=issued,
        not_before=not_before,
        expires_at=expires,
        kid=str(data.get("kid") or ""),
    )


@dataclass(frozen=True)
class TicketSigner:
    """Bind a secret / TTL ceiling / skew to module-level issue and verify."""

    secret: str = ""
    max_ttl: int = DEFAULT_TICKET_MAX_TTL
    skew: int = DEFAULT_SKEW_SECONDS

    @property
    def configured(self) -> bool:
        return bool(str(self.secret or ""))

    def issue(self, subject: Any, dynamic: Any, ttl: int | None = None,
              reason: str = "", now: float | None = None) -> tuple[str, TicketClaims]:
        ceiling = max(1, int(self.max_ttl))
        requested = ceiling if ttl is None else int(ttl)
        return issue(self.secret, subject, dynamic, max(1, min(requested, ceiling)),
                     reason=reason, now=now)

    def verify(self, token: Any, subject: Any,
               now: float | None = None) -> TicketClaims:
        return verify(self.secret, token, subject, now=now, skew=self.skew)
