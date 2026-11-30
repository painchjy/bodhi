"""Dynamic policy registry: parsing, scope hash, subjects and fail-closed rules."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tools" / "dsdf-mcp"))

import dynamic_policy  # noqa: E402
from dynamic_policy import DynamicPolicyError, DynamicPolicyRegistry  # noqa: E402

POLICY = {
    "default_schema": "public",
    "allow": ["public.custom_agents"],
    "deny": [],
    "limits": {"max_rows": 200, "max_rows_hard": 1000, "statement_timeout_ms": 15000},
    "sql": {"deny_schemas": ["pg_catalog", "information_schema"],
            "deny_functions": ["pg_read_file"],
            "allow_functions": ["jsonb_array_elements"]},
    "row_filters": [],
}


def _entry(**overrides):
    entry = {"id": "dyn_readonly", "version": 1, "description": "临时只读",
             "enabled": True, "ttl_seconds": 600,
             "subjects": {"tenant_ids": [], "user_ids": [], "session_ids": [],
                          "agent_ids": ["agent-1"], "roles": []},
             "policy": json.loads(json.dumps(POLICY))}
    entry.update(overrides)
    return entry


def _write(tmp_path, entries, name="dynamic-policies.json"):
    path = tmp_path / name
    path.write_text(json.dumps({"policies": entries}), encoding="utf-8")
    return path


class Subject:
    def __init__(self, tenant_id="tenant-a", user_id="user-1",
                 session_id="session-1", agent_id="agent-1"):
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.session_id = session_id
        self.agent_id = agent_id


def test_load_parses_policies_and_computes_scope_hash(tmp_path):
    registry = DynamicPolicyRegistry.load(_write(tmp_path, [_entry()]))

    assert registry.configured is True
    assert registry.count == 1
    assert registry.ids() == ("dyn_readonly",)
    dynamic = registry.get("dyn_readonly")
    assert dynamic.version == 1
    assert dynamic.ttl_seconds == 600
    assert dynamic.policy.allowed_schemas == ("public",)
    assert dynamic.policy.is_allowed("public", "custom_agents")
    assert dynamic.scope_hash.startswith("sha256:")
    assert len(dynamic.scope_hash) == len("sha256:") + 64
    assert dynamic.scope_hash == dynamic_policy.scope_hash(POLICY)


def test_scope_hash_is_stable_across_key_order_and_whitespace():
    reordered = {"row_filters": [], "sql": POLICY["sql"], "limits": POLICY["limits"],
                 "deny": [], "allow": POLICY["allow"],
                 "default_schema": POLICY["default_schema"]}
    assert dynamic_policy.scope_hash(reordered) == dynamic_policy.scope_hash(POLICY)
    changed = dict(POLICY, allow=["public.custom_agents", "public.messages"])
    assert dynamic_policy.scope_hash(changed) != dynamic_policy.scope_hash(POLICY)


def test_missing_file_is_an_empty_registry(tmp_path):
    registry = DynamicPolicyRegistry.load(tmp_path / "missing.json")
    assert registry.configured is False
    assert registry.count == 0
    assert registry.source.endswith("missing.json")
    with pytest.raises(DynamicPolicyError) as err:
        registry.get("dyn_readonly")
    assert err.value.code == "DYNAMIC_POLICY_NOT_CONFIGURED"


def test_explicit_empty_path_disables_dynamic_policies(tmp_path, monkeypatch):
    monkeypatch.setenv("DSDF_DYNAMIC_POLICIES", str(tmp_path / "x.json"))
    assert DynamicPolicyRegistry.resolve_path("") == ""
    assert DynamicPolicyRegistry.load("").count == 0
    assert DynamicPolicyRegistry.resolve_path() == str(tmp_path / "x.json")


def test_invalid_json_and_structure_fail_closed(tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(DynamicPolicyError) as err:
        DynamicPolicyRegistry.load(broken)
    assert err.value.code == "DYNAMIC_POLICY_INVALID"

    for payload in ({"policies": {}}, {"policy": []}, {"policies": [], "x": 1}):
        path = tmp_path / "bad.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(DynamicPolicyError) as err:
            DynamicPolicyRegistry.load(path)
        assert err.value.code == "DYNAMIC_POLICY_INVALID"

    with pytest.raises(DynamicPolicyError):
        DynamicPolicyRegistry.load(_write(tmp_path, [_entry(id="bad id")]))
    with pytest.raises(DynamicPolicyError):
        DynamicPolicyRegistry.load(_write(tmp_path, [_entry(version=0)]))
    with pytest.raises(DynamicPolicyError):
        DynamicPolicyRegistry.load(_write(tmp_path, [_entry(enabled="yes")]))
    with pytest.raises(DynamicPolicyError):
        DynamicPolicyRegistry.load(_write(tmp_path, [_entry(unknown=1)]))
    with pytest.raises(DynamicPolicyError):
        DynamicPolicyRegistry.load(_write(tmp_path, [_entry(), _entry()]))
    with pytest.raises(DynamicPolicyError):
        DynamicPolicyRegistry.load(_write(tmp_path, [
            _entry(policy=dict(POLICY, allow=["public"]))]))


def test_registry_checks_version_hash_and_enabled(tmp_path):
    registry = DynamicPolicyRegistry.load(_write(tmp_path, [
        _entry(), _entry(id="dyn_off", enabled=False, version=3)]))

    assert registry.get("dyn_readonly", version=1).id == "dyn_readonly"
    hash_value = registry.get("dyn_readonly").scope_hash
    assert registry.get("dyn_readonly", 1, hash_value).id == "dyn_readonly"

    with pytest.raises(DynamicPolicyError) as err:
        registry.get("dyn_readonly", version=2)
    assert err.value.code == "DYNAMIC_POLICY_VERSION_CHANGED"

    with pytest.raises(DynamicPolicyError) as err:
        registry.get("dyn_readonly", 1, "sha256:" + "f" * 64)
    assert err.value.code == "DYNAMIC_POLICY_VERSION_CHANGED"

    with pytest.raises(DynamicPolicyError) as err:
        registry.get("dyn_off")
    assert err.value.code == "DYNAMIC_POLICY_DISABLED"

    with pytest.raises(DynamicPolicyError) as err:
        registry.get("dyn_nope")
    assert err.value.code == "DYNAMIC_POLICY_NOT_FOUND"
    with pytest.raises(DynamicPolicyError) as err:
        registry.get("")
    assert err.value.code == "DYNAMIC_POLICY_NOT_FOUND"
    assert registry.require("dyn_readonly").id == "dyn_readonly"


def test_subject_whitelists_must_all_match(tmp_path):
    registry = DynamicPolicyRegistry.load(_write(tmp_path, [
        _entry(),
        _entry(id="dyn_all_empty", subjects={}),
        _entry(id="dyn_roles", subjects={"roles": ["analyst"]}),
        _entry(id="dyn_scoped", subjects={"tenant_ids": ["tenant-a"],
                                          "session_ids": ["session-1"]}),
    ]))

    assert registry.get("dyn_readonly").subjects.allows(Subject()) is True
    assert registry.get("dyn_readonly").subjects.allows(Subject(agent_id="other")) is False
    # No whitelist at all means "nobody", never "everybody".
    assert registry.get("dyn_all_empty").subjects.allows(Subject()) is False
    # Phase II contexts carry no role claim: a role whitelist fails closed.
    assert registry.get("dyn_roles").subjects.allows(Subject()) is False
    assert registry.get("dyn_scoped").subjects.allows(Subject()) is True
    assert registry.get("dyn_scoped").subjects.allows(Subject(tenant_id="tenant-b")) is False
    assert registry.get("dyn_scoped").subjects.allows(
        Subject(session_id="session-2")) is False
    assert registry.get("dyn_readonly").subjects.summary() == {
        "tenant_ids": 0, "user_ids": 0, "session_ids": 0, "agent_ids": 1, "roles": 0}


def test_scope_summary_has_no_predicates(tmp_path):
    policy = dict(POLICY, row_filters=[{"table": "public.custom_agents",
                                        "where": "tenant_id = 'secret-co'"}])
    registry = DynamicPolicyRegistry.load(_write(tmp_path, [_entry(policy=policy)]))
    summary = registry.get("dyn_readonly").scope_summary()

    assert summary["allow"] == ["public.custom_agents"]
    assert summary["row_filter_count"] == 1
    assert summary["limits"]["max_rows"] == 200
    assert "where" not in json.dumps(summary)
    assert "secret-co" not in json.dumps(summary)
    assert "tenant_id = " not in json.dumps(summary)


def test_describe_is_log_safe(tmp_path):
    registry = DynamicPolicyRegistry.load(_write(tmp_path, [_entry()]))
    described = registry.describe()
    assert described[0]["id"] == "dyn_readonly"
    assert "allow" not in described[0]
    assert "policy" not in described[0]


def test_repository_template_parses():
    template = REPO / "deploy" / "services" / "dsdf-mcp" / "dynamic-policies.example.json"
    registry = DynamicPolicyRegistry.load(template)

    assert registry.count >= 1
    first = registry.get("dyn_public_agents_readonly")
    assert first.enabled is True
    # Phase II-A: the template whitelists a tenant (the subject comes from tool
    # arguments), not an agent id.
    assert first.subjects.allows(Subject(tenant_id="10000")) is True
    assert first.subjects.allows(Subject(tenant_id="tenant-a")) is False
    assert first.policy.is_allowed("public", "custom_agents") is True
    assert first.scope_summary()["description"]
    with pytest.raises(DynamicPolicyError) as err:
        registry.get("dyn_public_agents_tenant")
    assert err.value.code == "DYNAMIC_POLICY_DISABLED"
