"""Build the standalone dsdf-mcp JDBC service package."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import re
import tarfile
from pathlib import Path

from release_catalog import validate_services

REPO = Path(__file__).resolve().parents[2]
DEFAULT_OUT = REPO / "dist-delivery"
SERVICE_PREFIX = "deploy/services/dsdf-mcp/"
FILES = (
    "tools/dsdf-mcp/server.py",
    "tools/dsdf-mcp/jdbc.py",
    "tools/dsdf-mcp/policy.py",
    "tools/dsdf-mcp/context.py",
    "tools/dsdf-mcp/ticket.py",
    "tools/dsdf-mcp/dynamic_policy.py",
    "tools/dsdf-mcp/sql_scope.py",
    "tools/dsdf-mcp/sql_filter.py",
    "tools/dsdf-mcp/requirements.txt",
    "tools/dsdf-mcp/VERSION",
    "tools/dsdf-mcp/README.md",
    "deploy/services/dsdf-mcp/dsdf-mcp.env.example",
    "deploy/services/dsdf-mcp/dsdf-mcp.service",
    "deploy/services/dsdf-mcp/install.sh",
    "deploy/services/dsdf-mcp/policy.example.json",
    "deploy/services/dsdf-mcp/dynamic-policies.example.json",
    "deploy/services/dsdf-mcp/selfcheck.py",
    "deploy/services/dsdf-mcp/README.md",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone dsdf-mcp package")
    parser.add_argument("--version", default=dt.date.today().strftime("%Y%m%d"))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    version = str(args.version).strip()
    validate_services()
    if not re.fullmatch(r"[0-9A-Za-z._-]+", version):
        print("版本号只允许字母/数字/._-：%r" % version)
        return 2
    files = list(FILES)
    wheelhouse = REPO / "deploy" / "services" / "dsdf-mcp" / "wheelhouse"
    if wheelhouse.is_dir():
        files += [str(p.relative_to(REPO)) for p in sorted(wheelhouse.rglob("*")) if p.is_file()]
    missing = [name for name in files if not (REPO / name).is_file()]
    if missing:
        print("缺少 dsdf-mcp 文件：%s" % ", ".join(missing))
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    package_dir = out_dir / ("bodhi2-dsdf-mcp-%s" % version)
    package_dir.mkdir(parents=True, exist_ok=True)
    tar_path = package_dir / ("bodhi2-dsdf-mcp-%s.tar.gz" % version)
    with tarfile.open(tar_path, "w:gz") as archive:
        for name in files:
            path = REPO / name
            if name.startswith(SERVICE_PREFIX):
                arcname = "dsdf-mcp/" + name[len(SERVICE_PREFIX):]
            else:
                arcname = "dsdf-mcp/" + name
            info = archive.gettarinfo(str(path), arcname=arcname)
            info.mode = 0o755 if name.endswith((".sh", ".py")) and (
                name.endswith(".sh") or name.endswith("selfcheck.py")) else 0o644
            with path.open("rb") as stream:
                archive.addfile(info, stream)
    sums = package_dir / "SHA256SUMS"
    sums.write_text("%s  %s\n" % (_sha256(tar_path), tar_path.name), encoding="utf-8")
    print("Package: %s" % tar_path)
    print("SHA256: %s" % sums)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
