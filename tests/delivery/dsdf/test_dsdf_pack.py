"""Standalone dsdf-mcp release package tests."""
from __future__ import annotations

import json
import sys
import tarfile
from pathlib import Path


REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tools" / "delivery"))

import pack_dsdf  # noqa: E402


def test_dsdf_package_contains_runtime_and_no_vendor_jar(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["pack_dsdf.py", "--version", "test1",
                                      "--out", str(tmp_path)])

    assert pack_dsdf.main() == 0

    archive_path = tmp_path / "bodhi2-dsdf-mcp-test1" / "bodhi2-dsdf-mcp-test1.tar.gz"
    with tarfile.open(archive_path, "r:gz") as archive:
        names = archive.getnames()
    assert "dsdf-mcp/tools/dsdf-mcp/server.py" in names
    assert "dsdf-mcp/tools/dsdf-mcp/policy.py" in names
    assert "dsdf-mcp/tools/dsdf-mcp/context.py" in names
    assert "dsdf-mcp/tools/dsdf-mcp/ticket.py" in names
    assert "dsdf-mcp/tools/dsdf-mcp/dynamic_policy.py" in names
    assert "dsdf-mcp/tools/dsdf-mcp/sql_scope.py" in names
    assert "dsdf-mcp/tools/dsdf-mcp/sql_filter.py" in names
    assert "dsdf-mcp/wheelhouse/sqlglot-30.35.0-py3-none-any.whl" in names
    assert "dsdf-mcp/dsdf-mcp.env.example" in names
    assert "dsdf-mcp/policy.example.json" in names
    assert "dsdf-mcp/dynamic-policies.example.json" in names
    assert not any(name.lower().endswith(".jar") for name in names)
    assert not any(name.endswith(".env") for name in names)
    assert not any("ke-core" in name or "BODHI_" in name for name in names)

    with tarfile.open(archive_path, "r:gz") as archive:
        requirements = archive.extractfile(
            "dsdf-mcp/tools/dsdf-mcp/requirements.txt").read().decode("utf-8")
    assert "JayDeBeApi==1.2.3" in requirements
    assert "sqlglot==30.35.0" in requirements


def test_policy_template_matches_documented_example():
    template = REPO / "deploy" / "services" / "dsdf-mcp" / "policy.example.json"
    data = json.loads(template.read_text(encoding="utf-8"))
    assert data["default_schema"] == "diag"
    assert data["allow"] == ["diag.*"]
    assert data["deny"] == []
    assert data["row_filters"] == []
    assert data["limits"] == {"max_rows": 200, "max_rows_hard": 1000,
                              "statement_timeout_ms": 15000}
    assert "pg_catalog" in data["sql"]["deny_schemas"]
    assert "pg_read_file" in data["sql"]["deny_functions"]
    assert "jsonb_array_elements" in data["sql"]["allow_functions"]
