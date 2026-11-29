"""Delivery catalog is the single service boundary source."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tools" / "delivery"))
import release_catalog  # noqa: E402


def test_catalog_has_expected_services():
    services = release_catalog.validate_services()
    assert set(services) == {"bodhi-mcp", "agent-diag", "analytics-admin", "dsdf-mcp", "it-platform"}
    assert services["dsdf-mcp"]["kind"] == "standalone"
    assert services["dsdf-mcp"]["port"] == 8772
    assert services["bodhi-mcp"]["kind"] == "shared-core"
