"""DSDF must remain independent of bodhi ke-core and WeKnora settings."""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
APP = REPO / "tools" / "dsdf-mcp"


def test_dsdf_app_does_not_import_ke_core_or_ke_db():
    for path in APP.glob("*.py"):
        body = path.read_text(encoding="utf-8")
        assert "ke_core" not in body and "ke_db" not in body, path


def test_dsdf_app_does_not_read_bodhi_env():
    for path in APP.glob("*.py"):
        body = path.read_text(encoding="utf-8")
        assert "BODHI_" not in body, path
