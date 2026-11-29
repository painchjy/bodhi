"""Directory layout contract after service reorg."""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
TOOLS = REPO / "tools"
SERVICES = REPO / "deploy" / "services"


def test_service_dirs_are_flat_and_old_dirs_gone():
    for name in ("bodhi-mcp", "agent-diag", "analytics-admin", "dsdf-mcp", "it-platform", "ke-core"):
        assert (TOOLS / name).is_dir(), name
    for legacy in ("ontology-mcp", "domain-mcp"):
        assert not (TOOLS / legacy).exists(), legacy


def test_each_service_has_manifest_and_deploy_dir():
    for name in ("bodhi-mcp", "agent-diag", "analytics-admin", "dsdf-mcp", "it-platform"):
        assert (SERVICES / name / "service.json").is_file(), name
        assert (SERVICES / name).is_dir(), name


def test_wsl_up_is_separate_from_dsdf():
    up = (REPO / "deploy" / "dev" / "wsl-up.sh").read_text(encoding="utf-8")
    dsdf = (REPO / "deploy" / "dev" / "wsl-dsdf-up.sh").read_text(encoding="utf-8")
    assert "dsdf" not in up.lower()
    assert "8772" not in up
    assert "dsdf-mcp" in dsdf.lower()
    assert "8772" in dsdf


if __name__ == "__main__":
    test_service_dirs_are_flat_and_old_dirs_gone()
    test_each_service_has_manifest_and_deploy_dir()
    test_wsl_up_is_separate_from_dsdf()
    print("layout OK")
