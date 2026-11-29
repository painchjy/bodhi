#!/usr/bin/env bash
# WSL 环境下独立启停 DSDF MCP（8772）；不依赖 wsl-up.sh，也不触碰 8765/8771/8781。
#   sudo bash deploy/dev/wsl-dsdf-up.sh up|status|logs|down
set -uo pipefail
BODHI="${BODHI_REPO_DIR:-/mnt/c/Users/PHJY/source/bodhi2}"
ENV_FILE="${DSDF_ENV_FILE:-/etc/dsdf-mcp.env}"
UNIT="dsdf-mcp.service"
JAR="/opt/dsdf-mcp/lib/postgresql-42.5.1.jar"

start() {
  if [ "$(id -u)" -ne 0 ]; then echo "  ! 需要 root：sudo bash $0 up"; return 1; fi
  [ -r "$ENV_FILE" ] || { echo "  ! 缺少 $ENV_FILE"; return 1; }
  [ -f "$JAR" ] || { echo "  ! 缺少 JDBC JAR $JAR"; return 1; }
  [ -x /opt/bodhi-venv/bin/python3 ] || { echo "  ! 缺少 /opt/bodhi-venv/bin/python3"; return 1; }
  [ -f "$BODHI/tools/dsdf-mcp/server.py" ] || { echo "  ! 缺少 tools/dsdf-mcp/server.py"; return 1; }
  install -m 0644 "$BODHI/deploy/dev/dsdf-mcp.service" "/etc/systemd/system/$UNIT" || return 1
  systemctl daemon-reload || return 1
  systemctl enable "$UNIT" >/dev/null 2>&1 || return 1
  systemctl restart "$UNIT" || return 1
  for _ in $(seq 1 10); do curl -fsS -m 2 http://127.0.0.1:8772/health >/dev/null && break; sleep 1; done
  curl -fsS -m 3 http://127.0.0.1:8772/health >/dev/null || { echo "  ! DSDF health 未就绪；journalctl -u $UNIT"; return 1; }
  if curl -fsS -m 20 -X POST http://127.0.0.1:8772/mcp -H 'Content-Type: application/json' -H 'Accept: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"run_select","arguments":{"sql":"SELECT current_database(), current_user"}}}' | python3 -c 'import json,sys; d=json.load(sys.stdin); r=d.get("result") or {}; c=r.get("content") or []; sys.exit(0 if not r.get("isError") and c and json.loads(c[0].get("text","{}")).get("ok") else 1)' >/dev/null 2>&1; then
    echo "  $UNIT active; HTTP/JDBC probe passed"
  else
    echo "  ! HTTP 已起，但 JDBC 探测失败；检查 $ENV_FILE 和 journalctl -u $UNIT"
    return 1
  fi
}

down() { systemctl stop "$UNIT" 2>/dev/null || true; }

case "${1:-up}" in
  up|start) start ;;
  down) down ;;
  status) systemctl --no-pager --full status "$UNIT" || true; curl -s -o /dev/null -w 'health -> %{http_code}\n' http://127.0.0.1:8772/health || true ;;
  logs) tail -n 40 -F /var/log/dsdf-mcp.log /var/log/dsdf-mcp.err.log 2>/dev/null ;;
  *) echo "用法: $0 [up|status|logs|down]"; exit 1 ;;
esac
