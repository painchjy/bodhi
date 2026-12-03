"""打交付包：前端 / bodhi 运行时 / 手册 / it_platform 四包，**包与包之间零重复内容**。

产出（`--out` 目录下）：
    bodhi2-delivery-<version>/
      MANUAL.md  README.md  MANIFEST.json  SHA256SUMS
      bodhi2-01-frontend.tar.gz     UI 镜像(可选 docker save) + nginx 模板 + overlay + 打补丁脚本 + FRONTEND.md
      bodhi2-02-mcp-server.tar.gz   bodhi 运行时完整包：bodhi-mcp 8765 + agent_diag 8771 +
                                    analytics-admin 8781 + diag/analytics SQL/init + config/systemd +
                                    systemd unit/logrotate/自检/install.sh + 配置手册
      bodhi2-03-manual.tar.gz       docs/ + ontology/(TTL 真源) + 维护工具 + 五份手册（不含 SQL/seed）
      bodhi2-04-it-platform-mcp.tar.gz  it_platform 外部服务（8770）
      # 以上四个主包；dsdf-mcp（8772）另用独立 packer 出包

分包口径（2026-11-23 更新，**每个文件只属于一个包**）
----------------------------------------------------
| 内容 | 归属 | 理由 |
|---|---|---|
| `deploy/weknora-fork/frontend/**`、UI 镜像、`FRONTEND.md` | 01 | 只跟 UI 有关 |
| `tools/**`（除 delivery/it-platform/dsdf-mcp）、`sql/**`、`artifacts/**`、`skills/**` | 02 | bodhi 运行时 + diag/analytics 初始化 |
| `docs/**`、`ontology/**`、`tools/delivery/**`、其余手册 | 03 | 文档 + 本体真源 + 维护工具（**不含 seed/SQL**） |
| `tools/it-platform/**` | 04 | 外部 it_platform 服务 |
| `tools/dsdf-mcp/**` | 05 | 外部 DSDF JDBC MCP（pack_dsdf.py） |

两处容易踩的重复（已用代码去掉，并有断言兜底）
--------------------------------------------
1. `artifacts/shacl/authored/*.ttl` 与 `ontology/shapes/*.ttl` **逐字节相同** → 只留 `ontology/shapes`
   （真源，在 03）；运行时不需要 shapes（编译器用），故 02 不带 `artifacts/shacl`。
2. 各包不再把手册复制成包内 `README.md`（那会让 `01/README.md` == `03/FRONTEND.md`）→ 每包一个
   **包专属** `README.txt`。

`check_no_duplicates()` 在打包末尾对全部暂存文件做 sha256 比对（**跨包 + 包内**），发现重复直接报错
退出 —— 把「不许重复」变成机制，而不是靠人记得。

用法：
    python3 tools/delivery/pack_release.py --version 1.0 [--out dist-delivery] [--no-image]
    # --no-image：跳过 `docker save`（在没装 docker 的机器上打"轻包"）

设计：纯标准库；每次打包都先跑 `export_db.py` 刷新种子（保证包与当前库一致）。
"""

from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

from release_catalog import validate_services

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parents[1]
DELIVERY = REPO / "deploy" / "delivery"
SERVICES_DIR = REPO / "deploy" / "services"
PACKAGES_DIR = REPO / "deploy" / "packages"
PAYLOAD = PACKAGES_DIR / "02-mcp-server"
ONTOLOGY_KB = "08810cbd-af86-48d1-bd25-3b2c338e3d68"   # 企业本体模型
UI_IMAGE = "weknora-ui:bodhi2"
# 根目录只放 MANUAL.md；FRONTEND.md → 01，MCP-SERVER.md → 02，其余 4 份 → 03
MANUAL_ROOT = ("MANUAL.md",)
MANUAL_PKG_03 = ("ONTOLOGY-KB.md", "KB-CONFIG.md", "TROUBLESHOOTING.md", "AGENTS-SQL.md")
MANUALS = MANUAL_ROOT + ("FRONTEND.md", "MCP-SERVER.md") + MANUAL_PKG_03 + (
    "DIAG-CONFIG.md", "ANALYTICS-CONFIG.md", "ANALYTICS-ADMIN.md")
MCP_ARTIFACT_SKIP = ("shacl",)          # 与 03 的 ontology/shapes 逐字节相同 → 只留真源
TOOLS_MANUAL_PKG = ("delivery",)         # tools/delivery 归 03；tools/diag 依赖 ke-core，随 02 交付
# 01 包里这三份补丁脚本只放 `frontend/patches/`（源目录里同时存在同名文件 → 必须排除一侧，否则包内重复）
FRONTEND_PATCH_FILES = ("patch_frontend.py", "gen_frontend_types.py", "ontologyTypes.ts",
                        "bodhi_type_migration.ts")
PACKAGES = (("01-frontend", "bodhi2-01-frontend.tar.gz"),
            ("02-mcp-server", "bodhi2-02-mcp-server.tar.gz"),
            ("03-manual", "bodhi2-03-manual.tar.gz"),
            ("04-it-platform-mcp", "bodhi2-04-it-platform-mcp.tar.gz"))
# 04 独立服务包口径（2026-10-26 用户裁定）：
#   - `tools/it-platform/**` **只进 04**（02 排除，两个服务互不牵连）；
#   - 只带文本种子（allowlist/denylist/issues/flows），**不带** docs/files/images 二进制；
#   - `ke-core` 是 02/04 共用的运行时库 ⇒ **不复制**（重复内容会被去重断言拦），由 install.sh 指向 02 的 tools/ke-core。
EXT_TOOL_DIR = "it-platform"
TOOLS_02_SKIP = TOOLS_MANUAL_PKG + (EXT_TOOL_DIR, "dsdf-mcp")
EXT_SEED_SKIP = ("docs", "files", "images", "state")


def run(cmd: list[str], cwd: pathlib.Path | None = None, check: bool = True) -> int:
    print("      $ %s" % " ".join(str(c) for c in cmd))
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=check).returncode


def copy_tree(src: pathlib.Path, dst: pathlib.Path, ignore_pycache: bool = True,
              skip_top: tuple[str, ...] = (), skip_names: tuple[str, ...] = ("uploads",),
              skip_files: tuple[str, ...] = ()) -> None:
    """复制目录树；**排除 `__pycache__` / `.pyc` / `archive`**，并可按名排除。

    - `skip_top`：排除源目录下的顶层条目（如 `artifacts/shacl`、`tools/delivery`）；
    - `skip_names`：排除任意层级的同名目录（默认排除 `uploads/` —— 上传暂存不交付）；
    - `skip_files`：排除任意层级的同名**文件**（用于「同一份内容只放一个路径」）。
    排除 `archive/` 是交付口径：归档脚本里可能有旧口令写法/旧 API 用法，不进发布包。
    """
    if not src.exists():
        return

    def _ignore(dir_path, names):
        out = []
        cur = pathlib.Path(dir_path)
        for n in names:
            if n in ("archive", ".backup") or n in skip_names or n in skip_files:
                out.append(n)
            elif n.startswith("~$"):          # Excel/Office 临时锁文件（0 字节，内容相同会撞去重断言）
                out.append(n)
            elif cur == src and n in skip_top:
                out.append(n)
            elif ignore_pycache and (n == "__pycache__" or n.endswith(".pyc")):
                out.append(n)
        return out

    shutil.copytree(src, dst, dirs_exist_ok=True, ignore=_ignore)


def check_mcp_artifacts(stage: pathlib.Path) -> dict:
    """断言 02 包里**带着运行时必需的编译产物**。

    为什么要断言：`artifacts/` 在 `.gitignore` 里（编译产物不入库），所以**从 git 干净签出的机器出包时
    02 包会缺 32 个文件**（`artifacts/json_schema|prompts|neo4j|mapping` 等），装上去既没有类型索引也没有
    提示词 —— 这次排查重复内容时就撞到过。缺了直接报错，别让残缺包流出去。
    """
    art = stage / "02-mcp-server" / "artifacts"
    need = art / "weknora" / "ontology_index.json"
    files = [p for p in art.rglob("*") if p.is_file()] if art.is_dir() else []
    if not need.is_file() or len(files) < 20:
        raise SystemExit(
            "!! 02 包里的编译产物不完整（%d 个文件，`artifacts/weknora/ontology_index.json` %s）：\n"
            "   `artifacts/` 被 .gitignore，必须**在有编译产物的机器上出包**，或先跑\n"
            "   `python3 tools/ontology-compiler/compile.py compile`（需要 rdflib + PyYAML）重新生成。"
            % (len(files), "存在" if need.is_file() else "缺失"))
    return {"artifact_files": len(files), "has_index": True}


def check_no_machine_ids(stage: pathlib.Path) -> dict:
    """断言交付 SQL 里**没有写死我们这套环境的 UUID**（用户 2026-09-22 抓到的坑）。

    `export_db.py` 在生成时已脱敏并自带断言；这里是**打包侧的第二道闸**（覆盖 02/03 包内所有 SQL，
    也防止将来有人手改 SQL 又把某个 id 写回去）。白名单只有 MCP 服务自身的固定 id
    （它在 `mcp_service.sql` 里被 INSERT，并被 `agents.sql` 用 `__MCP_SERVICE_ID__` 引用）。
    """
    allow = {"a7c1f0d2-1b2e-4f3a-9c4d-b0d100000001",
             "a7c1f0d2-1b2e-4f3a-9c4d-b0d100000002"}
    uuid_re = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
    hits: list[str] = []
    scanned = 0
    roots = [stage / "02-mcp-server" / "sql", stage / "03-manual" / "sql"]
    for root in roots:
        if not root.is_dir():
            continue
        for f in sorted(root.rglob("*.sql")):
            scanned += 1
            for found in set(uuid_re.findall(f.read_text(encoding="utf-8"))):
                if found not in allow:
                    hits.append("%s: %s" % (f.name, found))
    if hits:
        raise SystemExit("!! 交付 SQL 里写死了我们环境的 UUID（客户库里不存在这些对象）：\n   "
                         + "\n   ".join(hits))
    return {"sql_files": scanned, "machine_ids": 0}


def check_no_duplicates(stage: pathlib.Path) -> dict:
    """断言**各包之间 + 各包内部**没有内容相同的文件（用户口径：包与包不应有重复内容）。

    以 sha256 判定「同一份内容」；空文件也算重复（所以占位文件必须带一行注释）。

    **唯一例外（2026-10-26 用户裁定）**：`it-platform/schema.json`（数据契约）必须同时随
    02 与 04 发布 —— 02 的 `x-ext`/快照回写要读标签，04 的服务本身要用它；
    两处内容一致由 `deploy/services/it-platform/selfcheck.py` 断言（改了忘同步会红）。
    """
    seen: dict[str, tuple[str, str]] = {}
    dups: list[tuple[str, str, str]] = []
    per_pkg = collections.Counter()
    for pkg in sorted(p for p in stage.iterdir() if p.is_dir()):
        for f in sorted(pkg.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(stage).as_posix()
            per_pkg[pkg.name] += 1
            h = sha256(f)
            if h in seen:
                prev = seen[h][1]
                if rel.endswith("/schema.json") and prev.endswith("/schema.json") \
                        and "it-platform" in rel and "it-platform" in prev:
                    continue                       # 契约双份（02 读标签 / 04 服务）——见 docstring
                # 2026-11-02：`ke_fs.py` 是**同源副本** —— 04 必须自带运行库（不指向 02），
                # 两份内容一致由 `tests/test_mcp_isolation.py::test_ke_fs_copies_identical` 断言。
                if rel.endswith("/ke_fs.py") and prev.endswith("/ke_fs.py"):
                    continue
                dups.append((seen[h][0], prev, rel))
            else:
                seen[h] = (pkg.name, rel)
    if dups:
        lines = "\n".join("   %s  ==  %s" % (d[1], d[2]) for d in dups)
        raise SystemExit("!! 发现重复内容（每个文件只能属于一个路径/一个包）：\n%s" % lines)
    return {"unique_files": len(seen), "per_package": dict(per_pkg)}


def write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _normalize_member(ti: tarfile.TarInfo) -> tarfile.TarInfo:
    """把 tar 成员的"环境噪声"清零（时间/属主/权限），使打包**可复现**。"""
    ti.mtime = 0
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    ti.mode = 0o755 if ti.isdir() else 0o644
    return ti


def write_tar(src: pathlib.Path, out_tar: pathlib.Path, arcname: str) -> None:
    """打 tar.gz（**可复现**：gzip 无时间戳 + 成员顺序/时间/属主固定）→ 同内容必同 sha256。

    为什么在乎：交付时"这次重打包要不要给客户重发某个包"只需比 sha256 即可判断；
    否则 tar 里嵌的当前时间会让每次哈希都变，逼人逐个解包比对（我们就这么比过一轮）。
    """
    out_tar.parent.mkdir(parents=True, exist_ok=True)
    members = [src] + sorted((p for p in src.rglob("*")), key=lambda p: p.as_posix())
    with open(out_tar, "wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
                for path in members:
                    rel = pathlib.PurePosixPath(arcname)
                    if path != src:
                        rel = rel / path.relative_to(src).as_posix()
                    tf.add(path, arcname=str(rel), recursive=False, filter=_normalize_member)


def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def normalize_inner_tar(raw_tar: pathlib.Path, out_gz: pathlib.Path) -> None:
    """把 `docker save` 的产出**标准化后再 gzip**，使 01 包可复现。

    `docker save` 写出的 tar 里每个成员的 mtime 都是"当时"，所以同样的镜像两次 save 字节不同 →
    外层 tar.gz 哈希每次都变。这里重排（按名排序）+ 清零时间/属主/权限，再 gzip(mtime=0)。
    `docker load -i` 不看成员顺序（它顺序扫描找 `index.json` / `manifest.json`），所以照样能加载。
    """
    out_gz.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(raw_tar, "r") as src, \
            open(out_gz, "wb") as raw, \
            gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6, mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as dst:
        for ti in sorted(src.getmembers(), key=lambda m: m.name):
            fh = src.extractfile(ti) if ti.isreg() else None
            dst.addfile(_normalize_member(ti), fh)


def pkg_frontend(stage: pathlib.Path, with_image: bool) -> dict:
    """01 前端包：UI 镜像 + nginx 模板 + overlay + 切换脚本 + 打补丁脚本 + 手册。"""
    d = stage / "01-frontend"
    d.mkdir(parents=True, exist_ok=True)
    (d / "frontend").mkdir(parents=True, exist_ok=True)
    shutil.copy2(DELIVERY / "FRONTEND.md", d / "FRONTEND.md")
    write(d / "README.txt",
          "bodhi2 前端包（01）\n"
          "====================\n\n"
          "先读 **FRONTEND.md**（部署/验收/外部资源清单）。\n\n"
          "  weknora-ui-bodhi2.tar.gz   UI 镜像（docker load 后得到 `%s`）\n"
          "  frontend/                  nginx 模板 / compose overlay / 部署与补丁脚本 / patches\n\n"
          "本包**不含**：MCP 服务、本体 TTL、docs/（分别在 02 / 03 包）；也不含任何密钥。\n"
          % UI_IMAGE)
    copy_tree(REPO / "deploy" / "weknora-fork" / "frontend", d / "frontend",
              skip_files=FRONTEND_PATCH_FILES)
    copy_tree(PAYLOAD / "frontend", d / "frontend", skip_files=FRONTEND_PATCH_FILES)
    shutil.copy2(REPO / "deploy" / "weknora-fork" / "deploy_frontend.sh",
                 d / "frontend" / "deploy_frontend.sh")
    shutil.copy2(REPO / "deploy" / "docker-compose.weknora.yml",
                 d / "frontend" / "docker-compose.weknora.yml")
    # 三份补丁脚本**只放 `patches/`**（否则它们会与 frontend/ 下的同名文件内容重复 → 去重断言会拦）
    (d / "frontend" / "patches").mkdir(parents=True, exist_ok=True)
    for name in FRONTEND_PATCH_FILES:
        for cand in (REPO / "deploy" / "weknora-fork" / name,
                     REPO / "deploy" / "weknora-fork" / "frontend" / name):
            if cand.is_file():
                shutil.copy2(cand, d / "frontend" / "patches" / name)
                break
    info = {"image": UI_IMAGE, "image_tar": "", "image_sha256": ""}
    if with_image:
        tar_path = d / "weknora-ui-bodhi2.tar.gz"
        tmp_tar = pathlib.Path(tempfile.gettempdir()) / "weknora-ui-bodhi2.tar"
        if run(["docker", "save", "-o", str(tmp_tar), UI_IMAGE], check=False) == 0:
            normalize_inner_tar(tmp_tar, tar_path)      # 标准化 → 同一镜像哈希稳定
            tmp_tar.unlink(missing_ok=True)
            info["image_tar"] = tar_path.name
            info["image_sha256"] = sha256(tar_path)
        else:
            print("      !! docker save 失败（没装 docker？）→ 用 --no-image 或自行构建镜像")
    else:
        print("      （--no-image：跳过 docker save；README 里有自行构建说明）")
    return info


def pkg_mcp(stage: pathlib.Path, version: str, seed_dir: pathlib.Path) -> dict:
    """02 服务包：**bodhi 运行时完整包**（仓库根形状 + diag/analytics 初始化 + 三个服务）。

    组件（可选择性启动）：
      - bodhi-mcp 8765：本体/知识/语义工具
      - agent_diag 8771：只读 analytics-sql MCP（依赖 02 的 tools/ke-core）
      - analytics-admin 8781：业务对象映射/语义层管理台
      - diag-init：diag + analytics 建表/视图/种子（一次性脚本，非常驻）
    """
    d = stage / "02-mcp-server"
    d.mkdir(parents=True, exist_ok=True)
    # 02 不含外部服务：tools/delivery 属于 03；it_platform 与 dsdf-mcp 独立交付。
    copy_tree(REPO / "tools", d / "tools",
              skip_top=TOOLS_02_SKIP)
    # active 技能源 + 沙箱 bundle；退役技能不进运行时包
    copy_tree(REPO / "skills", d / "skills", skip_names=("uploads", "_deprecated"))
    copy_tree(REPO / "artifacts", d / "artifacts", skip_top=MCP_ARTIFACT_SKIP)
    # diag / analytics 建表、视图、种子 + 智能体/MCP 登记（seed_dir 由 export_db 生成）
    copy_tree(REPO / "sql", d / "sql")
    copy_tree(seed_dir / "sql", d / "sql" / "agent_registration")
    # 运行时用得到的两个可写目录（占位文件带一行注释：空文件会与他包占位文件判为重复）
    write(d / "logs" / ".gitkeep", "# 工具调用日志 mcp_calls_YYYYMMDD.log（宿主机 systemd 运行，目录必须可写）\n")
    write(d / "ontology" / "uploads" / ".gitkeep",
          "# TTL 上传暂存目录（/bodhi/ontology/upload 写入这里）\n"
          "# 注意：本体**真源** TTL 在 03-manual 包的 ontology/ 里，本目录只作运行时暂存。\n")
    for name in (".env.example", "logrotate.bodhi2", "selfcheck.py", "install.sh",
                 "start.sh", "stop.sh", "status.sh", "init-db.sh"):
        shutil.copy2(PAYLOAD / name, d / name)
    copy_tree(PAYLOAD / "config", d / "config")
    for service, unit, env in (("bodhi-mcp", "bodhi2-mcp.service", "mcp.env.example"),
                               ("agent-diag", "bodhi2-agent-diag.service", "agent-diag.env.example"),
                               ("analytics-admin", "bodhi2-analytics-admin.service", "analytics-admin.env.example")):
        shutil.copy2(SERVICES_DIR / service / unit, d / unit)
        shutil.copy2(SERVICES_DIR / service / "config" / env, d / "config" / env)
    for name in ("install.sh", "start.sh", "stop.sh", "status.sh", "init-db.sh"):
        (d / name).chmod(0o755)
    for name in ("bodhi2-mcp.service", "bodhi2-agent-diag.service", "bodhi2-analytics-admin.service", "logrotate.bodhi2"):
        (d / name).chmod(0o644)
    shutil.copy2(DELIVERY / "MCP-SERVER.md", d / "MCP-SERVER.md")
    for name in ("DIAG-CONFIG.md", "ANALYTICS-CONFIG.md", "ANALYTICS-ADMIN.md"):
        if (DELIVERY / name).is_file():
            shutil.copy2(DELIVERY / name, d / name)
    write(d / "VERSION", "%s\n" % version)   # 不带打包时间（时间在 MANIFEST.generated_at）→ 02 包可复现
    write(d / "README.txt",
          "bodhi2 MCP 服务包（02）：bodhi 运行时完整包（systemd-only）\n"
          "==========================================\n\n"
          "先读 **MCP-SERVER.md**（组件矩阵/安装/启停/自检）。\n\n"
          "包内就是「仓库根」形状，解包即得：\n"
          "  tools/        bodhi-mcp + agent_diag + analytics-admin + ke-core + 编译/投影/诊断工具\n"
          "  sql/          diag/analytics 建表、视图、种子；sql/agent_registration 智能体/MCP 登记\n"
          "  config/       三个服务 + diag-init 的独立配置模板\n"
          "  包根三个 systemd 单元：bodhi2-mcp / bodhi2-agent-diag / bodhi2-analytics-admin\n"
          "  start.sh / stop.sh / status.sh / init-db.sh  选择性启停与初始化\n"
          "  artifacts/    本体编译产物（ontology_index.json 等）——服务运行时要读\n"
          "  skills/       active 技能源 + dist 沙箱 bundle\n"
          "  logs/         工具调用日志目录（可写）\n"
          "  ontology/uploads/  上传暂存目录（TTL 真源在 03-manual 包）\n\n"
          "启动（选择性）：\n"
          "  ./start.sh mcp      # 8765\n"
          "  ./start.sh diag     # 8771\n"
          "  ./start.sh admin    # 8781\n"
          "  ./start.sh all\n\n"
          "初始化：./init-db.sh all\n\n"
          "本包**不含**：docs/、ontology/ 真源 TTL、页面种子、其它手册（都在 03-manual 包）；\n"
          "dsdf-mcp（8772，独立 JDBC 包）、it_platform（8770，独立 04 包）。\n"
          "也不含任何 API Key / 口令（配置见 MCP-SERVER.md / DIAG-CONFIG.md / ANALYTICS-CONFIG.md）。\n")
    return {"files": sum(1 for _ in d.rglob("*") if _.is_file()),
            "layout": sorted(p.name for p in d.iterdir())}


def check_mcp_runtime(stage: pathlib.Path) -> dict:
    """02 包必须是 systemd-only，且三个服务共享同一份 ke-core / admin / diag 代码。"""
    d = stage / "02-mcp-server"
    required = (
        "tools/bodhi-mcp/server.py",
        "tools/bodhi-mcp/srv/schemas.py",
        "tools/ke-core/ke_db.py",
        "tools/analytics-admin/server.py",
        "tools/agent-diag/server.py",
        "bodhi2-mcp.service",
        "bodhi2-agent-diag.service",
        "bodhi2-analytics-admin.service",
        "logrotate.bodhi2",
    )
    missing = [name for name in required if not (d / name).is_file()]
    if missing:
        raise SystemExit("!! 02 包缺少运行时文件：%s" % "、".join(missing))
    schemas = d / "tools/bodhi-mcp/srv/schemas.py"
    text = schemas.read_text(encoding="utf-8")
    # 只数顶层工具定义的 `"name": "<tool>"`（12 空格缩进）；属性名/required 里的 "name" 不算。
    count = len(re.findall(r'^ {12}"name": "', text, re.M))
    if count != 55:
        raise SystemExit("!! 02 包工具定义应为 55，实际 %d；请检查是否打进了旧代码" % count)
    for unit in ("bodhi2-mcp.service", "bodhi2-agent-diag.service", "bodhi2-analytics-admin.service"):
        body = (d / unit).read_text(encoding="utf-8")
        if "WorkingDirectory=/opt/bodhi2" not in body:
            raise SystemExit("!! %s 未指向 /opt/bodhi2" % unit)
        if "StandardError=append:/opt/bodhi2/logs/" not in body:
            raise SystemExit("!! %s 未配置错误日志目录" % unit)
    for forbidden in ("Dockerfile", "docker-compose.mcp.yml"):
        if (d / forbidden).exists():
            raise SystemExit("!! 02 包不应再包含 %s（已改为 systemd-only）" % forbidden)
    return {"tool_count": count, "runtime_files": len(required)}

def pkg_manual(stage: pathlib.Path, seed_dir: pathlib.Path) -> dict:
    """03 手册包：文档 + **本体真源**（TTL/词表/shapes/queries）+ 页面种子 + 登记 SQL + 维护工具。"""
    d = stage / "03-manual"
    d.mkdir(parents=True, exist_ok=True)
    for fname in MANUAL_ROOT + MANUAL_PKG_03:
        if (DELIVERY / fname).is_file():
            shutil.copy2(DELIVERY / fname, d / fname)
    # 本体真源（2026-09-30）：`ontology/sources/` 是**上传真源**；若它与根目录的出厂副本
    # （`BMM完整版.ttl` / `EA完整版.ttl`）内容相同，则**只带 sources/ 那份** ——
    # 同一份真源只放一个路径（否则去重断言会拦下"上传 bmm = 随包那份"的常见情形）。
    import hashlib as _hashlib

    def _sha(p: pathlib.Path) -> str:
        return _hashlib.sha256(p.read_bytes()).hexdigest()

    src_dir = REPO / "ontology" / "sources"
    src_hashes = {_sha(p) for p in src_dir.glob("*.ttl")} if src_dir.is_dir() else set()
    dup_root = tuple(p.name for p in (REPO / "ontology").glob("*完整版.ttl")
                     if _sha(p) in src_hashes)
    # `docs/ontology/*.ttl` 是阅读用的副本（与 sources/ 逐字节相同）⇒ 真源只带一份，
    # 否则去重断言会拦（2026-10-26 实测：4 份 docs 副本撞上 sources/）。
    dup_docs = tuple(p.name for p in (REPO / "docs" / "ontology").glob("*.ttl")
                     if _sha(p) in src_hashes) if (REPO / "docs" / "ontology").is_dir() else ()
    copy_tree(REPO / "docs", d / "docs", skip_files=dup_docs)
    if dup_docs:
        print("   docs/：跳过与 ontology/sources/ 相同的副本 %s（真源只带一份）"
              % "、".join(dup_docs))
    copy_tree(REPO / "ontology", d / "ontology",
              skip_names=("uploads",), skip_files=dup_root + ("_registry.json.tmp",))
    if dup_root:
        print("   ontology/：跳过与 sources/ 内容相同的出厂副本 %s（真源只带一份）" % "、".join(dup_root))
    # 2026-10-26 用户裁定：**知识库页面不出包**；2026-11-23 起 03 也不再带 SQL/seed：
    # diag/analytics 建表、视图、种子统一在 02 包（运行时完整包）。
    copy_tree(REPO / "tools" / "delivery", d / "tools" / "delivery")
    # 2026-10-27：`tools/delivery/apply_config.py` 的**真源**（内置工具面 + 提示词）必须同包 ——
    #   否则客户拿到 03 包跑 `apply_config.py --apply` 会找不到 `agent_tools.yaml`
    #   （旧包四个包里都没有这两个文件，实测确认）。包内层级与 `apply_config.py` 的
    #   `REPO/deploy/weknora-fork/config` 对齐：`<03-manual>/deploy/weknora-fork/config/`。
    copy_tree(REPO / "deploy" / "weknora-fork" / "config", d / "deploy" / "weknora-fork" / "config")
    shutil.copy2(REPO / "deploy" / "weknora-fork" / "refresh_ontology_kb.sh",
                 d / "refresh_ontology_kb.sh")
    write(d / "README.txt",
          "bodhi2 手册包（03）：文档 + 本体真源\n"
          "==================================\n\n"
          "先读 **MANUAL.md**（安装部署总指引），再按需读：\n"
          "- `ONTOLOGY-KB.md` —— 本体知识库（**TTL 真源就在本包 `ontology/`**；编译/投影/上传流程）\n"
          "- `KB-CONFIG.md` —— 自定义知识库配置（wiki_config / 页面与类型约定 / 验收）\n"
          "- `TROUBLESHOOTING.md` —— 排错（含 SSRF / nginx 上游 / EOF 等真实故障）\n"
          "- `AGENTS-SQL.md` —— 智能体与 MCP 登记 SQL 说明（SQL 在 **02 包** `sql/agent_registration/`）\n"
          "- `docs/` —— 设计与运维文档（`agent-design-flow.md` 是建模流程真源）\n"
          "- `ontology/` —— 本体真源：`*完整版.ttl`、`extensions/`、`shapes/`、`lexicon/`、`queries/`\n"
          "- **diag / analytics 建表、视图、种子与启动脚本在 02 包**\n"
          "- `deploy/weknora-fork/config/` —— **智能体配置真源**（`agent_tools.yaml` 的 `builtin_tools`\n"
          "  = 内置工具；MCP 工具由 `mcp_services` 挂载决定，**不写在这里**；`agent_review_prompt.md` = 提示词真源）\n"
          "  ⇒ 跑 `python3 tools/delivery/apply_config.py --check|--apply`（**需与 02 包解到同一父目录**：\n"
          "  它 import `tools/ke-core/ke_db.py`）\n"
          "- **知识库页面（`seed/`）不在本包**（2026-10-26 用户裁定：页面由用户手工导出/导入内网）\n"
          "- `tools/delivery/` —— 维护工具（外链体检 `offline_harden.py`、密钥审计 `scan_secrets.py`、\n"
          "  打包 `pack_release.py`、导出种子 `export_db.py`、版本徽标 `patch_version_badge.py`）\n"
          "- `refresh_ontology_kb.sh` —— 编译 TTL → 投影本体知识库（**需与 02 包解到同一父目录**：\n"
          "  它调用 02 包的 `tools/ontology-compiler` 与 `tools/ontology-extract/ontology_wiki.py`）\n\n"
          "本包**不含**：前端材料（01 包）、MCP 服务与编译产物（02 包）、ext 服务（04 包）。\n")
    pages = 0
    seed_sql = d / "seed" / "ontology_kb_pages.sql"
    if seed_sql.is_file():                    # 保留能力：若将来重新带种子，这里会给出页数
        pages = sum(1 for ln in seed_sql.read_text(encoding="utf-8").splitlines()
                    if ln.startswith("INSERT INTO wiki_pages"))
    return {"seed_pages": pages,
            "seed_note": ("知识库页面不出包：由用户手工导出后导入内网知识库"
                          if not pages else "已带页面种子"),
            "manuals": [f for f in MANUAL_ROOT + MANUAL_PKG_03 if (d / f).is_file()],
            "layout": sorted(p.name for p in d.iterdir())}


def pkg_ext(stage: pathlib.Path) -> dict:
    """04 ext 服务包：**it-platform MCP 独立服务**（文件存取 + 流程 + 台账）+ 自带运行库 + 安装/自检。

    口径（2026-10-28 用户裁定：**完全独立**）：
      - `tools/it-platform/**` 只在本包（02 已排除）；
      - **自带 ext 运行库**：`ke_ext_{store,docs,flow,issues,catalog}.py` 随包走
        ⇒ 不依赖 02 的 `tools/ke-core`，也不依赖 WeKnora/PG/docker；
      - 文档正文**不解析**（PDF/DOCX 由 bodhi-mcp 的 `ext_doc_parse` 拉原件再解析）；
      - 种子只带文本（allowlist/denylist/issues/flows），**二进制目录不带**；
      - 智能体工具面/提示词**不由本包写**（走 `tools/delivery/apply_config.py`）。
    """
    d = stage / "04-it-platform-mcp"
    d.mkdir(parents=True, exist_ok=True)
    # 整目录搬：`tools/it-platform/{it_platform,lib}`（lib 自带，不指向 02）；
    # `analytics_sql` 属于 02 的 agent_diag 伴随服务，不在本包。
    copy_tree(REPO / "tools" / EXT_TOOL_DIR, d / "tools" / EXT_TOOL_DIR,
              skip_top=("analytics_sql",))
    need = ("ke_domain_store.py", "ke_domain_items.py", "ke_domain_docs.py",
            "ke_domain_flow.py", "ke_domain_catalog.py", "ke_fs.py")
    missing = [n for n in need if not (d / "tools" / EXT_TOOL_DIR / "lib" / n).is_file()]
    if missing:
        raise SystemExit("!! 04 包缺少运行库：tools/it-platform/lib/%s" % "、".join(missing))
    copy_tree(REPO / "deploy" / "mock-ext" / "it-platform",
              d / "deploy" / "mock-ext" / "it-platform", skip_names=EXT_SEED_SKIP)
    for name in ("upload_doc.sh", "README.md"):
        src = REPO / "deploy" / "mock-ext" / name
        if src.is_file():
            shutil.copy2(src, d / "deploy" / "mock-ext" / name)
    copy_tree(SERVICES_DIR / "it-platform", d / "deploy" / "services" / "it-platform")
    if (DELIVERY / "CONFIG-MATRIX.md").is_file():
        shutil.copy2(DELIVERY / "CONFIG-MATRIX.md", d / "CONFIG-MATRIX.md")
    write(d / "README.txt",
          "bodhi2 ext 服务包（04）：it-platform MCP（**完全独立**）\n"
          "=================================================\n\n"
          "先读 **deploy/services/it-platform/README.md**（能力边界、安装、自检），\n"
          "配置口径见 **CONFIG-MATRIX.md**。\n\n"
          "  tools/it-platform/ 服务代码 + schema.json（**契约真源**，随服务版本走）\n"
          "  tools/it-platform/lib/        自带运行库（ke_domain_* + ke_fs，6 个文件）\n"
          "  deploy/mock-ext/it-platform/ 文本种子（allowlist / denylist / issues / flows）\n"
          "  deploy/services/it-platform/  install.sh / selfcheck.py / .env.sample / systemd unit\n\n"
          "安装：sudo bash deploy/services/it-platform/install.sh --prefix /opt/bodhi-ext\n"
          "自检：python3 deploy/services/it-platform/selfcheck.py --base /opt/bodhi-ext\n\n"
          "依赖：**零第三方 Python 依赖、零数据库、零 docker**（只用标准库 + 本包内的 5 个运行库文件）。\n"
          "      不需要 02 包、不需要 WeKnora；文档正文由 bodhi-mcp 侧的 `ext_doc_parse` 解析。\n"
          "本包**不含**：知识库页面/种子、二进制附件（docs/files/images 现场生成）。\n")
    return {"files": sum(1 for p in d.rglob("*") if p.is_file()),
            "layout": sorted(p.name for p in d.iterdir())}

    return {"files": sum(1 for p in d.rglob("*") if p.is_file()),
            "layout": sorted(p.name for p in d.iterdir())}


def prepare_out_dir(out: pathlib.Path) -> None:
    """准备输出目录：已存在则清空（**先整体删，删不掉就清内容复用**）。

    DrvFs（/mnt/c）上目录偶尔会因 Windows 侧句柄/属性而 `rmdir` 失败（实测：`rm -rf` 与
    `rename` 都被拒，但目录内的文件可以删）。这种情况下**清空内容继续用同一个目录**，
    而不是让打包崩掉或产出到意外路径。
    """
    if not out.exists():
        out.mkdir(parents=True)
        return
    try:
        shutil.rmtree(out)
    except OSError as exc:
        print("   !! 旧目录整体删不掉（%s）→ 改为清空内容复用" % exc)
    if out.exists():
        stuck: list[str] = []
        for child in sorted(out.iterdir()):
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            except OSError as exc:
                stuck.append("%s（%s）" % (child.name, exc))
        if stuck:
            raise SystemExit("!! 旧目录里这些条目删不掉，无法复用 %s：\n   %s\n"
                             "   请关掉占用它们的程序（资源管理器/编辑器/解压工具）或换 --out 目录。"
                             % (out, "\n   ".join(stuck)))
    out.mkdir(parents=True, exist_ok=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="打 bodhi2 交付包")
    ap.add_argument("--version", default=time.strftime("%Y%m%d"), help="版本号（默认日期）")
    ap.add_argument("--out", default=str(REPO / "dist-delivery"), help="输出目录")
    ap.add_argument("--no-image", action="store_true", help="跳过 docker save（轻包）")
    ap.add_argument("--skip-export", action="store_true", help="跳过刷新 DB 种子")
    args = ap.parse_args()

    out = pathlib.Path(args.out) / ("bodhi2-delivery-%s" % args.version)
    prepare_out_dir(out)

    print("== 1/6 刷新 DB 种子（本体模型库页面 + 智能体/MCP 登记）")
    seed_dir = pathlib.Path(tempfile.mkdtemp(prefix="bodhi-seed-"))
    if args.skip_export:
        print("   （--skip-export）")
    else:
        run([sys.executable, str(HERE / "export_db.py"), "--ontology-kb", ONTOLOGY_KB,
             "--agents", "--out", str(seed_dir)])

    print("== 2/6 暂存四个包")
    catalog = validate_services()
    print("   service catalog: %s" % ", ".join(sorted(catalog)))
    stage = pathlib.Path(tempfile.mkdtemp(prefix="bodhi-stage-"))
    fe = pkg_frontend(stage, not args.no_image)
    mcp = pkg_mcp(stage, args.version, seed_dir)
    runtime = check_mcp_runtime(stage)
    print("   systemd 运行时断言通过：%d 个工具 / %d 个必需文件" % (runtime["tool_count"], runtime["runtime_files"]))
    man = pkg_manual(stage, seed_dir)
    ext = pkg_ext(stage)
    dup = check_no_duplicates(stage)          # 零重复断言（跨包 + 包内）
    print("   去重断言通过：%d 个文件，无任何内容重复" % dup["unique_files"])
    for name, cnt in sorted(dup["per_package"].items()):
        print("      %-16s %4d 个文件" % (name, cnt))
    mid = check_no_machine_ids(stage)         # 交付 SQL 不许写死我们环境的 UUID
    print("   ID 断言通过：%d 个 SQL 文件里无写死 UUID（仅保留 MCP 服务自身 id）" % mid["sql_files"])
    art = check_mcp_artifacts(stage)          # 02 必须带编译产物（artifacts/ 不入 git）
    print("   编译产物断言通过：%d 个文件，ontology_index.json 在" % art["artifact_files"])

    print("== 3/6 打 tar.gz（可复现：同内容 → 同哈希）")
    packs = {}
    for sub, tar_name in PACKAGES:
        tar_path = out / tar_name
        write_tar(stage / sub, tar_path, sub)
        packs[tar_name] = {"sha256": sha256(tar_path), "bytes": tar_path.stat().st_size}
        print("   %-34s %9.1f MB" % (tar_name, tar_path.stat().st_size / 1e6))

    print("== 4/6 顶层：只放 MANUAL.md（总指引）+ 清单")
    manual_hashes = {}
    for fname in MANUALS:
        src_file = DELIVERY / fname
        if src_file.is_file():
            manual_hashes[fname] = sha256(src_file)
    if (DELIVERY / "MANUAL.md").is_file():
        shutil.copy2(DELIVERY / "MANUAL.md", out / "MANUAL.md")
    write(out / "README.md",
          "# bodhi2 交付包 %s\n\n先读 **MANUAL.md**（安装部署总指引）。以下四个为主交付包；dsdf-mcp 和 gateway 另行独立打包：\n\n"
          "| 包 | 内容 | 手册 |\n|---|---|---|\n"
          "| `bodhi2-01-frontend.tar.gz` | UI 镜像 + nginx 模板 + overlay + 部署/补丁脚本 | FRONTEND.md |\n"
          "| `bodhi2-02-mcp-server.tar.gz` | **bodhi 运行时完整包（systemd-only）**：bodhi-mcp 8765 + agent_diag 8771 + analytics-admin 8781 + diag/analytics SQL/init + config/systemd | MCP-SERVER.md / DIAG-CONFIG.md / ANALYTICS-CONFIG.md / ANALYTICS-ADMIN.md |\n"
          "| `bodhi2-03-manual.tar.gz` | **文档 + 本体真源 TTL** + 维护工具 + 其余手册（**不含 SQL/seed**） | MANUAL.md / ONTOLOGY-KB.md / KB-CONFIG.md / TROUBLESHOOTING.md |\n"
          "| `bodhi2-04-it-platform-mcp.tar.gz` | **it_platform 外部服务**（8770）+ 文本种子 + 安装/自检 | 包内 `README.md`（04 目录）|\n\n"
          "**知识库页面不在任何包里**（2026-10-26 用户裁定）：本体模型库页面由用户导出/导入；**dsdf-mcp（8772）**用 `pack_dsdf.py` 单独出包。\n"
          "diag/analytics 运行 SQL 与智能体/MCP 登记 SQL 在 **02 包**（`sql/`）。\n\n"
          "## 手册在哪\n\n"
          "- **根目录只放 `MANUAL.md`**（总指引，免解压即可读）；\n"
          "- 各包自带自己的部署手册（`FRONTEND.md` 在 01、`MCP-SERVER.md` 在 02、04 的 README 在包内），\n"
          "  `ONTOLOGY-KB.md` / `KB-CONFIG.md` / `TROUBLESHOOTING.md` / `AGENTS-SQL.md` 与 `docs/`、`ontology/` 在 **`bodhi2-03-manual.tar.gz`** 里；\n"
          "- **交接/归档以包内为准**；单一来源是仓库 `deploy/delivery/*.md`，`MANIFEST.json` 的 "
          "`manual_sha256` 记录每份哈希，可自校验。\n\n"
          "## 为什么不重复（可选读）\n\n"
          "打包器对**所有暂存文件做 sha256 两两比对**（跨包 + 包内），一旦有重复内容即报错退出：\n"
          "本体编译产物 `artifacts/shacl/authored/*.ttl` 与真源 `ontology/shapes/*.ttl` 逐字节相同，故只留真源；\n"
          "`tools/ke-core` 是 02/04 共用运行库 ⇒ 只随 02 交付，04 用 `install.sh --kecore` 软链；\n"
          "各包不再把手册复制成包内 `README.md`，改为包专属 `README.txt`。\n\n"
          "## 依赖（省心）\n\n"
          "MCP 服务**零第三方 Python 依赖**（标准库 + `psql`）；`rdflib`/`PyYAML` **只在本体编译时**需要\n"
          "（`tools/ontology-compiler`，随 02 包交付）；**不需要 `openai`**（抽取由智能体按技能做，服务端不调 LLM）。\n\n"
          "## 密钥说明\n\n"
          "发布包**不含任何 API Key / 访问令牌 / 数据库口令**（打包前跑 `tools/delivery/scan_secrets.py` 审计）：\n"
          "LLM API key 由你们在内网 WeKnora 里配置（只落在你们自己的数据库），数据库口令通过 `BODHI_DB_PASSWORD` "
          "或 WeKnora `.env` 提供 —— 清单见 `MANUAL.md` §3。\n\n"
          "校验：`sha256sum -c SHA256SUMS`\n" % args.version)
    manifest = {"version": args.version, "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "ontology_kb": ONTOLOGY_KB, "ui_image": fe.get("image", ""),
                "packages_count": len(PACKAGES),
                "no_duplicate_contents": True,
                "no_machine_specific_ids": True,
                "unique_files": dup["unique_files"], "files_per_package": dup["per_package"],
                "manual_sha256": manual_hashes,
                "manuals_authoritative": ("按包归属：根目录 MANUAL.md；FRONTEND.md→01；MCP-SERVER.md + DIAG-CONFIG.md + "
                                          "ANALYTICS-CONFIG.md + ANALYTICS-ADMIN.md→02；其余手册 + docs/ + ontology/(TTL 真源)→03"),
                "split_policy": {"01": "前端材料（镜像/模板/脚本/FRONTEND.md）",
                                 "02": ("bodhi 运行时完整包：bodhi-mcp 8765 + agent_diag 8771 + analytics-admin 8781 + "
                                        "diag/analytics SQL/初始化/启动脚本 + config/systemd + tools/ke-core（systemd-only，不含 Dockerfile/compose）"),
                                 "03": "文档 + 本体真源 ontology/** + tools/delivery/** + 其余手册（**知识库页面/seed 不出包**）",
                                 "04": "it_platform 外部服务（8770）：tools/it-platform + lib + mock-ext 文本种子 + 安装/自检",
                                 "05": "dsdf-mcp DWS JDBC 服务（8772）：tools/dsdf-mcp 独立包"},
                "runtime_deps": {"mcp_server": "零第三方 Python 依赖（标准库 + psql）",
                                 "ontology_compile": "rdflib + PyYAML（仅 tools/ontology-compiler）",
                                 "llm": "服务端不调 LLM（无 openai 依赖）"},
                "secrets_note": "包内不含 API key / token / 数据库口令；请在内网重新配置（MANUAL.md §3）",
                "packages": packs,
                "detail": {"frontend": fe, "mcp": mcp, "manual": man, "ext": ext}}
    write(out / "MANIFEST.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    write(out / "SHA256SUMS",
          "".join("%s  %s\n" % (v["sha256"], k) for k, v in packs.items()))

    print("== 5/6 清理临时目录")
    shutil.rmtree(stage, ignore_errors=True)
    shutil.rmtree(seed_dir, ignore_errors=True)

    print("== 6/6 完成：%s" % out)
    for f in sorted(out.iterdir()):
        print("   %-32s %9.2f MB" % (f.name, f.stat().st_size / 1e6))
    return 0


if __name__ == "__main__":
    sys.exit(main())
