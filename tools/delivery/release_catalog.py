"""Service catalog for the delivery packers (single source of service boundaries)."""
from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SERVICES = REPO / "deploy" / "services"


def load_services() -> dict[str, dict]:
    out = {}
    for path in sorted(SERVICES.glob("*/service.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        sid = str(data.get("id") or "").strip()
        if not sid:
            raise SystemExit("service.json 缺少 id：%s" % path)
        out[sid] = data
    return out


def validate_services() -> dict[str, dict]:
    services = load_services()
    for sid, item in services.items():
        for key in ("id", "port", "kind", "source", "deploy", "entrypoint", "unit", "package"):
            if key not in item:
                raise SystemExit("service.json 缺少 %s：%s" % (key, sid))
        if item["kind"] not in ("shared-core", "standalone"):
            raise SystemExit("未知 kind：%s" % item["kind"])
    return services


if __name__ == "__main__":
    print(json.dumps(validate_services(), ensure_ascii=False, indent=2))
