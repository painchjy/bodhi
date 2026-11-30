"""Signed caller context (``X-Bodhi-Context``) for dsdf-mcp Phase II.

The context is issued by the calling runtime (WeKnora patch), never by the model
or tools, and proves *who* is behind one MCP call:

    token = base64url(payload) + "." + base64url(HMAC-SHA256(secret, base64url(payload)))

The HMAC input is the encoded body segment (ASCII), which keeps signing and
verification byte-for-byte stable across JSON serialisers.  Standard library
only: HMAC / base64 / json / time.

No context, ticket or API key material is ever logged from this module.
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

CONTEXT_AUDIENCE = "dsdf-mcp"
CONTEXT_VERSION = 1
DEFAULT_CONTEXT_TTL_SECONDS = 300
DEFAULT_SKEW_SECONDS = 30
# Every signed context must identify the caller well enough to bind a ticket.
REQUIRED_SUBJECT_FIELDS = ("tenant_id", "user_id", "session_id")
SUBJECT_FIELDS = ("tenant_id", "user_id", "session_id", "agent_id")
_B64URL = re.compile(r"^[A-Za-z0-9_-]+$")


class ContextError(ValueError):
    """Raised when a caller context is missing, unreadable or not trusted.

    ``code`` is the stable error token surfaced to the caller
    (``CONTEXT_INVALID`` / ``CONTEXT_EXPIRED`` / ``CONTEXT_AUDIENCE_MISMATCH``).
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
    raise ContextError("CONTEXT_INVALID", "subject field must be a string")


@dataclass(frozen=True)
class ContextSubject:
    """The four identifiers a context/ticket is bound to."""

    tenant_id: str = ""
    user_id: str = ""
    session_id: str = ""
    agent_id: str = ""

    @classmethod
    def from_mapping(cls, data: Any) -> "ContextSubject":
        if not isinstance(data, Mapping):
            raise ContextError("CONTEXT_INVALID", "sub must be an object")
        subject = cls(**{name: _text(data.get(name)) for name in SUBJECT_FIELDS})
        missing = [name for name in REQUIRED_SUBJECT_FIELDS if not getattr(subject, name)]
        if missing:
            raise ContextError("CONTEXT_INVALID", "sub is missing " + ", ".join(missing))
        return subject

    def to_mapping(self) -> dict[str, str]:
        return {name: getattr(self, name) for name in SUBJECT_FIELDS}

    @property
    def is_bound(self) -> bool:
        return all(getattr(self, name) for name in REQUIRED_SUBJECT_FIELDS)


def _secret(secret: Any) -> bytes:
    text = str(secret if secret is not None else "")
    if not text:
        raise ContextError("CONTEXT_INVALID", "context secret is not configured")
    return text.encode("utf-8")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(segment: Any) -> bytes:
    text = str(segment if segment is not None else "")
    if not text or not _B64URL.match(text):
        raise ContextError("CONTEXT_INVALID", "segment is not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, binascii.Error) as exc:  # pragma: no cover - regex guards it
        raise ContextError("CONTEXT_INVALID", "segment is not base64url") from exc


def _mac(secret: bytes, body: str) -> bytes:
    return hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest()


def _clock(now: float | None) -> float:
    return time.time() if now is None else float(now)


def _split(token: Any) -> tuple[str, str]:
    parts = str(token if token is not None else "").strip().split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ContextError("CONTEXT_INVALID", "malformed token")
    return parts[0], parts[1]


def _payload(body: str) -> dict:
    try:
        data = json.loads(_b64url_decode(body).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ContextError("CONTEXT_INVALID", "payload is not JSON") from exc
    if not isinstance(data, dict):
        raise ContextError("CONTEXT_INVALID", "payload must be an object")
    return data


def _int_claim(data: Mapping[str, Any], name: str, default: int | None = None) -> int:
    value = data.get(name, default)
    if value is None:
        raise ContextError("CONTEXT_INVALID", "missing %s" % name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ContextError("CONTEXT_INVALID", "%s must be a number" % name)
    return int(value)


def sign(secret: Any, subject: ContextSubject, ttl_seconds: int = DEFAULT_CONTEXT_TTL_SECONDS,
         now: float | None = None, request_id: str = "",
         jti: str = "") -> str:
    """Sign one context payload (used by tests and the WeKnora patch reference)."""
    key = _secret(secret)
    if not isinstance(subject, ContextSubject):
        subject = ContextSubject.from_mapping(subject)
    if not subject.is_bound:
        raise ContextError("CONTEXT_INVALID", "subject is not bound")
    issued = int(_clock(now))
    ttl = int(ttl_seconds)
    if ttl <= 0:
        raise ContextError("CONTEXT_INVALID", "ttl must be positive")
    payload = {
        "v": CONTEXT_VERSION,
        "aud": CONTEXT_AUDIENCE,
        "iat": issued,
        "nbf": issued,
        "exp": issued + ttl,
        "jti": str(jti or uuid.uuid4().hex),
        "sub": subject.to_mapping(),
        "request_id": str(request_id or ""),
    }
    body = _b64url_encode(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8"))
    return body + "." + _b64url_encode(_mac(key, body))


def verify(secret: Any, token: Any, now: float | None = None,
           skew: int = DEFAULT_SKEW_SECONDS) -> ContextSubject:
    """Verify signature, audience, validity window and ``sub``; return the subject."""
    key = _secret(secret)
    body, signature = _split(token)
    if not hmac.compare_digest(_mac(key, body), _b64url_decode(signature)):
        raise ContextError("CONTEXT_INVALID", "signature mismatch")
    data = _payload(body)
    if _int_claim(data, "v", 0) != CONTEXT_VERSION:
        raise ContextError("CONTEXT_INVALID", "unsupported version")
    if str(data.get("aud") or "") != CONTEXT_AUDIENCE:
        raise ContextError("CONTEXT_AUDIENCE_MISMATCH",
                           "aud must be %s" % CONTEXT_AUDIENCE)
    issued = _int_claim(data, "iat", 0)
    not_before = _int_claim(data, "nbf", issued)
    expires = _int_claim(data, "exp", 0)
    clock = _clock(now)
    if clock + int(skew) < not_before:
        raise ContextError("CONTEXT_INVALID", "token is not valid yet")
    if clock >= expires + int(skew):
        raise ContextError("CONTEXT_EXPIRED", "token expired")
    return ContextSubject.from_mapping(data.get("sub"))


@dataclass(frozen=True)
class ContextVerifier:
    """Convenience wrapper binding one secret/skew pair to the service."""

    secret: str = ""
    skew: int = DEFAULT_SKEW_SECONDS

    @property
    def configured(self) -> bool:
        return bool(str(self.secret or ""))

    def verify(self, token: Any, now: float | None = None) -> ContextSubject:
        return verify(self.secret, token, now=now, skew=self.skew)
