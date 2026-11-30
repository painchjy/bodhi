#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$HERE/tools/dsdf-mcp/server.py" ]; then APP_ROOT="$HERE"; else APP_ROOT="$(cd "$HERE/../../.." && pwd)"; fi
APP="$APP_ROOT/tools/dsdf-mcp"
SERVICE_DIR="$HERE"
PREFIX="/opt/dsdf-mcp"
CONF="/etc/dsdf-mcp.env"
POLICY="/etc/dsdf-mcp-policy.json"
PYTHON="/opt/bodhi-venv/bin/python3"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行：sudo bash install.sh" >&2
  exit 1
fi
command -v rsync >/dev/null 2>&1 || { echo "缺少 rsync" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "缺少 python3" >&2; exit 1; }
command -v curl >/dev/null 2>&1 || { echo "缺少 curl" >&2; exit 1; }
if [ ! -x "$PYTHON" ]; then
  echo "缺少服务 Python 环境：$PYTHON" >&2
  exit 1
fi

if ! getent passwd dsdf-mcp >/dev/null; then
  useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin dsdf-mcp
fi
install -d -m 0755 "$PREFIX"
install -d -m 0750 -o root -g dsdf-mcp "$PREFIX/lib"
install -d -m 0755 "$PREFIX/tools/dsdf-mcp"
rsync -a --delete "$APP/" "$PREFIX/tools/dsdf-mcp/"
# Keep the documented /opt/dsdf-mcp/selfcheck.py path available after install.
install -m 0755 "$SERVICE_DIR/selfcheck.py" "$PREFIX/selfcheck.py"

PIP_ARGS=()
if [ -d "$SERVICE_DIR/wheelhouse" ]; then PIP_ARGS=(--no-index --find-links "$SERVICE_DIR/wheelhouse"); fi
"$PYTHON" -m pip install "${PIP_ARGS[@]}" --requirement "$PREFIX/tools/dsdf-mcp/requirements.txt"

# Phase I authorization lives in the policy file; it must exist before the
# service starts, otherwise the service refuses to boot (fail closed).
if [ ! -f "$POLICY" ]; then
  if [ ! -f "$SERVICE_DIR/policy.example.json" ]; then
    echo "缺少策略模板：$SERVICE_DIR/policy.example.json" >&2
    exit 1
  fi
  install -m 0644 -o root -g root "$SERVICE_DIR/policy.example.json" "$POLICY"
  echo "已生成 $POLICY（默认只读 diag.*）；按需修改后再确认服务范围。"
fi
chown root:root "$POLICY"
chmod 0644 "$POLICY"

if [ ! -f "$CONF" ]; then
  install -m 0600 "$SERVICE_DIR/dsdf-mcp.env.example" "$CONF"
  echo "已生成 $CONF，请先填写 DWS 连接信息并确认 JDBC JAR 路径，再重新运行安装。"
  exit 2
fi
chmod 0600 "$CONF"

# Phase II is optional at install time: without the dynamic policy file the
# service keeps the fixed policy and simply cannot issue tickets.  Never
# auto-enable an example dynamic policy; copy/edit it deliberately.
DYNAMIC_POLICIES="$(awk -F= '/^DSDF_DYNAMIC_POLICIES=/{print $2}' "$CONF" 2>/dev/null | tr -d '\r"')"
DYNAMIC_POLICIES="${DYNAMIC_POLICIES:-/etc/dsdf-mcp-dynamic-policies.json}"
if [ ! -f "$DYNAMIC_POLICIES" ]; then
  echo "提示：未配置动态策略 $DYNAMIC_POLICIES：request_scope_ticket 不可用，固定策略照常；"
  echo "      需要 Phase II 时，编辑 $SERVICE_DIR/dynamic-policies.example.json 后安装到该路径（0644 root:root）。"
fi

"$PYTHON" "$SERVICE_DIR/selfcheck.py" --env-file "$CONF" \
  --python "$PYTHON" --policy "$POLICY"
install -m 0644 "$SERVICE_DIR/dsdf-mcp.service" \
  /etc/systemd/system/dsdf-mcp.service
systemctl daemon-reload

# A stale, manually started server can keep the port and make a new unit look
# "active" while the front end still talks to old code.  Stop the unit, clear
# the restart counter, free the port, then start exactly once.
PORT="$(awk -F= '/^DSDF_MCP_PORT=/{gsub(/[^0-9]/, "", $2); print $2}' "$CONF" 2>/dev/null)"
PORT="${PORT:-8772}"
systemctl stop dsdf-mcp.service >/dev/null 2>&1 || true
systemctl reset-failed dsdf-mcp.service >/dev/null 2>&1 || true
if command -v fuser >/dev/null 2>&1; then
  fuser -k -n tcp "$PORT" >/dev/null 2>&1 || true
  sleep 1
fi
systemctl enable dsdf-mcp.service >/dev/null 2>&1 || true
systemctl start dsdf-mcp.service

STALE=0
for _ in $(seq 1 20); do
  if BODY="$(curl -fsS -m 3 "http://127.0.0.1:$PORT/health" 2>/dev/null)"; then
    if printf '%s' "$BODY" | grep -q '"policy_version"'; then
      echo "OK: dsdf-mcp healthy（/health 已暴露 policy_version）"
      exit 0
    fi
    STALE=1
  fi
  sleep 1
done

if [ "$STALE" -eq 1 ]; then
  echo "WARN: /health 缺少 policy_version：旧进程仍占用 $PORT；请用 fuser -k $PORT/tcp 清理后 systemctl start dsdf-mcp" >&2
else
  echo "WARN: health check failed; run journalctl -u dsdf-mcp -n 80" >&2
fi
exit 1
