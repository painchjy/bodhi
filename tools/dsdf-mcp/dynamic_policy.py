"""Predefined dynamic policies for dsdf-mcp Phase II (option A).

The runtime file (``/etc/dsdf-mcp-dynamic-policies.json`` by default) lists
admin-curated policies that a *ticket* may switch on.  Agents can only ask for a
``policy_id``; they can never supply ``allow`` / ``where`` / limits.

Fail-closed rules:

* missing file            -> empty registry (fixed policy keeps working);
* unreadable / bad JSON   -> :class:`DynamicPolicyError` (the service keeps the
  fixed policy and disables ticket issuance);
* empty ``subjects``      -> nobody may request the policy;
* ``enabled: false``      -> ticket requests and existing tickets are rejected;
* version / scope hash change -> old tickets stop working.

``scope_hash`` is the sha256 of the canonical JSON of the raw ``policy`` object,
so editing it (even semantically equal re-formatting keeps the hash) invalidates
already-issued tickets.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from policy import Policy, PolicyError, canonical_json

DEFAULT_DYNAMIC_POLICIES_FILE = "/etc/dsdf-mcp-dynamic-policies.json"
DEFAULT_DYNAMIC_TTL_SECONDS = 600
SCOPE_HASH_PREFIX = "sha256:"
_POLICY_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
_SUBJECT_LISTS = ("tenant_ids", "user_ids", "session_ids", "agent_ids", "roles")
_ENTRY_KEYS = {"id", "version", "description", "enabled", "ttl_seconds",
               "subjects", "policy"}


class DynamicPolicyError(ValueError):
    """Raised for an unusable dynamic policy file or lookup.

    ``code`` values: ``DYNAMIC_POLICY_NOT_CONFIGURED``,
    ``DYNAMIC_POLICY_INVALID``, ``DYNAMIC_POLICY_NOT_FOUND``,
    ``DYNAMIC_POLICY_VERSION_CHANGED``, ``DYNAMIC_POLICY_DISABLED``,
    ``DYNAMIC_POLICY_SUBJECT_NOT_ALLOWED``.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = str(code)
        self.detail = str(detail)
        super().__init__("%s: %s" % (self.code, detail) if detail else self.code)


def scope_hash(raw_policy: Any) -> str:
    """``sha256:<hex>`` of the canonical JSON of one ``policy`` object."""
    digest = hashlib.sha256(canonical_json(raw_policy).encode("utf-8")).hexdigest()
    return SCOPE_HASH_PREFIX + digest


def _positive_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                 "%s must be a positive integer" % label)
    return int(value)


def _strings(value: Any, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                 "%s must be an array of strings" % label)
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                     "%s entries must be non-empty strings" % label)
        text = item.strip()
        if text not in out:
            out.append(text)
    return tuple(out)


@dataclass(frozen=True)
class DynamicSubjects:
    """Who may request a dynamic policy; every non-empty list must match."""

    tenant_ids: tuple[str, ...] = ()
    user_ids: tuple[str, ...] = ()
    session_ids: tuple[str, ...] = ()
    agent_ids: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        return any(getattr(self, name) for name in _SUBJECT_LISTS)

    def allows(self, subject: Any) -> bool:
        """``subject`` is a verified context subject (tenant/user/session/agent)."""
        if not self.configured:
            return False
        if self.roles:
            # Phase II contexts carry no role claim; do not guess.
            return False
        checks = (("tenant_id", self.tenant_ids), ("user_id", self.user_ids),
                  ("session_id", self.session_ids), ("agent_id", self.agent_ids))
        for name, allowed in checks:
            if not allowed:
                continue
            if str(getattr(subject, name, "") or "") not in allowed:
                return False
        return True

    def summary(self) -> dict[str, int]:
        """Counts only: the whitelists themselves are deployment data."""
        return {name: len(getattr(self, name)) for name in _SUBJECT_LISTS}


def _subjects(data: Any, label: str) -> DynamicSubjects:
    if data is None:
        return DynamicSubjects()
    if not isinstance(data, Mapping):
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID", "%s must be an object" % label)
    unknown = sorted(set(data) - set(_SUBJECT_LISTS))
    if unknown:
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                 "%s has unknown fields: %s" % (label, ", ".join(unknown)))
    return DynamicSubjects(**{name: _strings(data.get(name), "%s.%s" % (label, name))
                              for name in _SUBJECT_LISTS})


@dataclass(frozen=True)
class DynamicPolicy:
    """One predefined dynamic policy plus its request whitelist."""

    id: str
    version: int
    description: str
    enabled: bool
    ttl_seconds: int
    subjects: DynamicSubjects
    policy: Policy
    raw_policy: Any = field(default=None, repr=False, compare=False)
    scope_hash: str = ""

    def scope_summary(self) -> dict[str, Any]:
        """Ticket response summary: never includes row-filter ``where`` text."""
        return {"description": self.description,
                "allow": list(self.policy.allow),
                "deny": list(self.policy.deny),
                "row_filter_count": len(self.policy.row_filters),
                "limits": self.policy.limits()}

    def to_mapping(self) -> dict[str, Any]:
        return {"id": self.id, "version": self.version,
                "description": self.description, "enabled": self.enabled,
                "ttl_seconds": self.ttl_seconds,
                "subjects": self.subjects.summary(),
                "scope_hash": self.scope_hash,
                "policy": self.policy.describe()}


def _parse_entry(entry: Any, index: int) -> DynamicPolicy:
    label = "policies[%d]" % index
    if not isinstance(entry, Mapping):
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID", "%s must be an object" % label)
    unknown = sorted(set(entry) - _ENTRY_KEYS)
    if unknown:
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                 "%s has unknown fields: %s" % (label, ", ".join(unknown)))
    policy_id = str(entry.get("id") or "").strip()
    if not _POLICY_ID.match(policy_id):
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                 "%s.id must match %s" % (label, _POLICY_ID.pattern))
    version = _positive_int(entry.get("version"), "%s.version" % label)
    enabled = entry.get("enabled", True)
    if not isinstance(enabled, bool):
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                 "%s.enabled must be true/false" % label)
    description = str(entry.get("description") or "").strip()
    ttl = _positive_int(entry.get("ttl_seconds", DEFAULT_DYNAMIC_TTL_SECONDS),
                        "%s.ttl_seconds" % label)
    subjects = _subjects(entry.get("subjects"), "%s.subjects" % label)
    raw_policy = entry.get("policy")
    if not isinstance(raw_policy, Mapping):
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                 "%s.policy must be an object" % label)
    try:
        parsed = Policy.from_mapping(raw_policy, source="%s.policy" % label)
    except PolicyError as exc:
        raise DynamicPolicyError("DYNAMIC_POLICY_INVALID", str(exc)) from exc
    return DynamicPolicy(id=policy_id, version=version, description=description,
                         enabled=enabled, ttl_seconds=ttl, subjects=subjects,
                         policy=parsed, raw_policy=dict(raw_policy),
                         scope_hash=scope_hash(raw_policy))


@dataclass(frozen=True)
class DynamicPolicyRegistry:
    """The parsed dynamic policy file.  Empty registry == tickets unavailable."""

    policies: tuple[DynamicPolicy, ...] = ()
    source: str = ""
    error: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.policies)

    @property
    def count(self) -> int:
        return len(self.policies)

    def ids(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.policies)

    def get(self, policy_id: Any, version: int | None = None,
            scope_hash: str = "") -> DynamicPolicy:
        """Resolve one policy, checking id, version, scope hash and enabled."""
        wanted = str(policy_id if policy_id is not None else "").strip()
        if not self.configured:
            raise DynamicPolicyError("DYNAMIC_POLICY_NOT_CONFIGURED",
                                     self.error or self.source or "no dynamic policies")
        if not wanted:
            raise DynamicPolicyError("DYNAMIC_POLICY_NOT_FOUND", "empty policy id")
        for item in self.policies:
            if item.id != wanted:
                continue
            if version is not None and int(version) != item.version:
                raise DynamicPolicyError(
                    "DYNAMIC_POLICY_VERSION_CHANGED",
                    "%s is version %d, ticket has %s" % (wanted, item.version, version))
            if scope_hash and str(scope_hash) != item.scope_hash:
                raise DynamicPolicyError("DYNAMIC_POLICY_VERSION_CHANGED",
                                         "%s scope hash changed" % wanted)
            if not item.enabled:
                raise DynamicPolicyError("DYNAMIC_POLICY_DISABLED", wanted)
            return item
        raise DynamicPolicyError("DYNAMIC_POLICY_NOT_FOUND", wanted)

    # ``require`` mirrors the naming used in docs/dsdf-mcp-phase2-ticket.md §7.
    def require(self, policy_id: Any, version: int | None = None,
                scope_hash: str = "") -> DynamicPolicy:
        return self.get(policy_id, version=version, scope_hash=scope_hash)

    def describe(self) -> list[dict[str, Any]]:
        """Log-safe view: no policy body, no row-filter predicates."""
        return [{"id": item.id, "version": item.version, "enabled": item.enabled,
                 "ttl_seconds": item.ttl_seconds,
                 "subjects": item.subjects.summary(),
                 "scope_hash": item.scope_hash} for item in self.policies]

    @classmethod
    def empty(cls, source: str = "", error: str = "") -> "DynamicPolicyRegistry":
        return cls(policies=(), source=source, error=error)

    @classmethod
    def resolve_path(cls, path: str | Path | None = None,
                     environ: Mapping[str, str] | None = None) -> str:
        env = os.environ if environ is None else environ
        if path is None:
            raw = env.get("DSDF_DYNAMIC_POLICIES")
            chosen = DEFAULT_DYNAMIC_POLICIES_FILE if raw is None else raw
        else:
            chosen = path
        return str(chosen or "").strip()

    @classmethod
    def load(cls, path: str | Path | None = None,
             environ: Mapping[str, str] | None = None) -> "DynamicPolicyRegistry":
        """Parse the runtime file; missing file means "no dynamic policies".

        Every other problem raises :class:`DynamicPolicyError` so the caller can
        keep the fixed policy and disable ticket issuance (fail closed).
        """
        target = cls.resolve_path(path, environ)
        if not target:
            return cls.empty()
        file = Path(target)
        try:
            raw = file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return cls.empty(source=target)
        except OSError as exc:
            raise DynamicPolicyError(
                "DYNAMIC_POLICY_INVALID",
                "%s: %s" % (target, exc.strerror or exc)) from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                     "%s: JSON 非法" % target) from exc
        if not isinstance(data, Mapping):
            raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                     "%s: 顶层必须是 JSON 对象" % target)
        unknown = sorted(set(data) - {"policies", "version"})
        if unknown:
            raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                     "%s: 未知顶层字段 %s" % (target, ", ".join(unknown)))
        entries = data.get("policies")
        if not isinstance(entries, list):
            raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                     "%s: 缺少 policies 数组" % target)
        parsed = tuple(_parse_entry(entry, index) for index, entry in enumerate(entries))
        seen: set[str] = set()
        for item in parsed:
            if item.id in seen:
                raise DynamicPolicyError("DYNAMIC_POLICY_INVALID",
                                         "%s: 重复的 policy id %s" % (target, item.id))
            seen.add(item.id)
        return cls(policies=parsed, source=target)
