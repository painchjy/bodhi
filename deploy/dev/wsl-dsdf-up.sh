#!/usr/bin/env bash
# WSL 环境下独立启停 DSDF MCP（默认 8772）；不依赖 wsl-up.sh，也不触碰 8765/8771/8781。
#   sudo bash deploy/dev/wsl-dsdf-up.sh up|restart|status|logs|down
#
# `up` 解决“前端仍命中旧进程”：先停 systemd unit、reset-failed、清理仍占用端口的旧监听，
# 再 start；随后校验 /health 必须包含 policy_version 与 policy_file，缺一即报错。
set -uo pipefail

BODHI="${BODHI_REPO_DIR:-/mnt/c/Users/PHJY/source/bodhi2}"
ENV_FILE="${DSDF_ENV_FILE:-/etc/dsdf-mcp.env}"
UNIT="dsdf-mcp.service"
PORT="${DSDF_MCP_PORT:-8772}"
SERVER="$BODHI/tools/dsdf-mcp/server.py"
JAR="/opt/dsdf-mcp/lib/postgresql-42.5.1.jar"
# 仅用于首次检查/生成策略文件；服务运行时的策略路径来自 $ENV_FILE 的 DSDF_POLICY_FILE。
POLICY="${DSDF_POLICY_FILE:-/etc/dsdf-mcp-policy.json}"
POLICY_TEMPLATE="$BODHI/deploy/services/dsdf-mcp/policy.example.json"
HEALTH="http://127.0.0.1:$PORT/health"
MCP="http://127.0.0.1:$PORT/mcp"

say() { echo "  $*"; }
fail() { echo "  ! $*" >&2; }

need_root() {
  [ "$(id -u)" -eq 0 ] && return 0
  fail "需要 root：sudo bash $0 ${1:-up}"
  return 1
}

listener_pids() {
  command -v ss >/dev/null 2>&1 || return 0
  ss -ltnp 2>/dev/null | awk -v port=":$PORT" '$4 ~ port "$" {print}' \
    | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u
}

port_busy() {
  command -v ss >/dev/null 2>&1 || return 1
  ss -ltn 2>/dev/null \
    | awk -v port=":$PORT" '$4 ~ port "$" {found=1} END {exit(found ? 0 : 1)}'
}

# 只清理监听本端口的旧实例；先 fuser，再按 repo server.py 命令行匹配，最后 SIGKILL。
kill_stale_listener() {
  if ! port_busy; then say "端口 $PORT 空闲"; return 0; fi
  say "端口 $PORT 仍被监听（PID: $(listener_pids | tr '\n' ' ')），清理旧实例"
  if command -v fuser >/dev/null 2>&1; then
    fuser -k -n tcp "$PORT" >/dev/null 2>&1 || true
  fi
  for _ in $(seq 1 10); do port_busy || break; sleep 1; done
  if port_busy; then
    pkill -f -- "$SERVER" >/dev/null 2>&1 || true
    for _ in $(seq 1 10); do port_busy || break; sleep 1; done
  fi
  if port_busy; then
    pids="$(listener_pids | tr '\n' ' ')"
    if [ -n "${pids// /}" ]; then
      say "向 PID $pids 发送 SIGKILL"
      # shellcheck disable=SC2086
      kill -9 $pids >/dev/null 2>&1 || true
      sleep 1
    fi
  fi
  if port_busy; then
    fail "端口 $PORT 仍被占用（PID: $(listener_pids | tr '\n' ' ')）；请手工处理后重试"
    return 1
  fi
  say "端口 $PORT 已释放"
}

wait_health() {
  for _ in $(seq 1 20); do
    curl -fsS -m 2 "$HEALTH" >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}

# /health 缺 policy_version/policy_file ⇒ 命中的是旧代码，明确报“旧进程仍占用”。
verify_policy_health() {
  body="$(curl -fsS -m 5 "$HEALTH" 2>/dev/null)" \
    || { fail "health 不可访问：$HEALTH"; return 1; }
  say "health: $body"
  printf '%s' "$body" | python3 -c '
import json, sys
data = json.load(sys.stdin)
missing = [key for key in ("policy_version", "policy_file")
           if data.get(key) in (None, "")]
if missing:
    print("  ! /health 缺少 %s ⇒ 旧进程仍占用 %s；请重跑本脚本或执行 fuser -k %s/tcp"
          % (", ".join(missing), sys.argv[1], sys.argv[1]), file=sys.stderr)
    raise SystemExit(1)
print("  OK 运行中的是新代码：policy_version=%s policy_file=%s"
      % (data["policy_version"], data["policy_file"]))
' "$PORT"
}

probe_mcp() {
  payload='{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"run_select","arguments":{"sql":"SELECT current_database(), current_user"}}}'
  response="$(curl -fsS -m 30 -X POST "$MCP" -H 'Content-Type: application/json' \
    -H 'Accept: application/json' -d "$payload" 2>/dev/null)" || return 1
  printf '%s' "$response" | python3 -c '
import json, sys
data = json.load(sys.stdin)
result = data.get("result") or {}
content = result.get("content") or []
try:
    out = json.loads(content[0].get("text", "{}")) if content else {}
except ValueError:
    out = {}
if result.get("isError") or not out.get("ok"):
    print("  ! MCP 探测返回错误：%s" % str(out.get("error") or data)[:300], file=sys.stderr)
    raise SystemExit(1)
'
}

show_state() {
  echo
  systemctl --no-pager --full status "$UNIT" 2>/dev/null | head -n 15 || true
  echo
  journalctl -u "$UNIT" -n 30 --no-pager 2>/dev/null || true
}


start() {
  need_root up || return 1
  [ -r "$ENV_FILE" ] || { fail "缺少 $ENV_FILE"; return 1; }
  [ -f "$JAR" ] || { fail "缺少 JDBC JAR $JAR"; return 1; }
  [ -x /opt/bodhi-venv/bin/python3 ] || { fail "缺少 /opt/bodhi-venv/bin/python3"; return 1; }
  [ -f "$SERVER" ] || { fail "缺少 $SERVER"; return 1; }
  if [ ! -f "$POLICY" ]; then
    [ -f "$POLICY_TEMPLATE" ] || { fail "缺少策略模板 $POLICY_TEMPLATE"; return 1; }
    install -m 0644 -o root -g root "$POLICY_TEMPLATE" "$POLICY" || return 1
    say "已生成 $POLICY（默认 diag.*）；按需修改后重跑本脚本"
  fi
  install -m 0644 "$BODHI/deploy/dev/dsdf-mcp.service" "/etc/systemd/system/$UNIT" || return 1

  systemctl daemon-reload || return 1
  systemctl enable "$UNIT" >/dev/null 2>&1 || return 1

  # 1) 停掉 systemd 实例；2) 清重启计数；3) 清掉占用端口的旧进程；4) 只 start 一次。
  systemctl stop "$UNIT" >/dev/null 2>&1 || true
  systemctl reset-failed "$UNIT" >/dev/null 2>&1 || true
  kill_stale_listener || return 1

  systemctl start "$UNIT" || {
    fail "systemctl start $UNIT 失败"
    show_state
    return 1
  }
  wait_health || {
    fail "$UNIT 未能提供 $HEALTH"
    show_state
    return 1
  }
  verify_policy_health || {
    show_state
    return 1
  }
  probe_mcp || {
    fail "HTTP 已起，但 MCP/JDBC 探测失败；检查 $ENV_FILE 与 journalctl -u $UNIT"
    show_state
    return 1
  }
  say "$UNIT active；health 策略字段与 MCP/JDBC 探测均通过"
  show_state
}

down() {
  need_root down || return 1
  systemctl stop "$UNIT" >/dev/null 2>&1 || true
  systemctl reset-failed "$UNIT" >/dev/null 2>&1 || true
  kill_stale_listener
}

status() {
  systemctl --no-pager --full status "$UNIT" 2>/dev/null | head -n 15 || true
  body="$(curl -fsS -m 3 "$HEALTH" 2>/dev/null)" || { fail "$HEALTH 不可达"; return 1; }
  say "health: $body"
  if printf '%s' "$body" | grep -q '"policy_version"'; then
    say "OK 运行中的进程带 policy_version（新代码）"
  else
    fail "/health 无 policy_version：旧进程仍占用 $PORT；执行 sudo bash $0 up"
    return 1
  fi
  if port_busy; then
    say "监听 $PORT 的 PID：$(listener_pids | tr '\n' ' ')"
  fi
}

case "${1:-up}" in
  up|start|restart) start ;;
  down|stop) down ;;
  status) status ;;
  logs) tail -n 40 -F /var/log/dsdf-mcp.log /var/log/dsdf-mcp.err.log 2>/dev/null ;;
  *) echo "用法: $0 [up|status|logs|down]"; exit 1 ;;
esac
