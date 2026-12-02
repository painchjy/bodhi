"""Static checks for the WSL dev systemd units and install refresh.

The running /etc units used to be older than deploy/dev/*.service and kept
pointing at tools/ontology-mcp and a missing repo .env.  These tests pin the
repository-side contract without touching systemd.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
DEV = REPO / "deploy" / "dev"


def _read(name: str) -> str:
    return (DEV / name).read_text(encoding="utf-8")


def test_bodhi_mcp_unit_uses_bodhi_mcp_server_and_optional_env():
    body = _read("bodhi-mcp.service")
    assert "tools/bodhi-mcp/server.py" in body
    assert "tools/ontology-mcp/server.py" not in body
    assert "EnvironmentFile=-" in body
    assert "BODHI_WEKNORA_DIR=" in body
    assert "--host 0.0.0.0 --port 8765" in body


def test_it_platform_unit_uses_it_platform_server_without_env_file():
    body = _read("bodhi-it-mcp.service")
    assert "tools/it-platform/server.py" in body
    assert "tools/domain-mcp/it_platform/server.py" not in body
    assert "EnvironmentFile=" not in body
    assert "BODHI_EXT_ROOT=" in body
    assert "BODHI_EXT_SEED=" in body
    assert "--host 0.0.0.0 --port 8770" in body


def test_wsl_up_installs_units_and_removes_stale_dropin_before_restart():
    body = _read("wsl-up.sh")
    install_at = body.index('"$BODHI/deploy/dev/$s" "/etc/systemd/system/$s"')
    dropin_at = body.index("/etc/systemd/system/bodhi-mcp.service.d/env.conf")
    restart_at = body.index("SCTL restart \"$s\"")
    assert install_at < restart_at
    assert dropin_at < restart_at
    assert "$SUDO install -m 0644" in body
    assert "$SUDO systemctl daemon-reload" in body
