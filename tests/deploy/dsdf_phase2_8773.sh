#!/usr/bin/env bash
# Bring up a temporary dsdf-mcp instance on 127.0.0.1:8773 with Phase II enabled,
# run the black-box MCP smoke test, then stop the process and clean /tmp.
#
# Phase II-A: the smoke test passes api_key / tenant_id / user_id / session_id /
# agent_id / ticket as *tool arguments*; the signed X-Bodhi-Context header is only
# used by a small compatibility block (this script still sets DSDF_CONTEXT_SECRET).
#
# Never touches 8771/8772, /etc/dsdf-mcp-policy.json or any running service.
# Must run as root (reads /etc/dsdf-mcp.env); KEEP=1 keeps /tmp for inspection.
set -euo pipefail

REPO="${REPO:-/mnt/c/Users/PHJY/source/bodhi2}"
PORT="${PORT:-8773}"
WORK="${WORK:-/tmp/dsdf-phase2}"
PYTHON="${PYTHON:-/opt/bodhi-venv/bin/python3}"
ENV_SRC="${ENV_SRC:-/etc/dsdf-mcp.env}"
RUN_USER="${RUN_USER:-painchjy}"
KEEP="${KEEP:-0}"
export JAVA_HOME="${JAVA_HOME:-/opt/temurin-21-jre}"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行（需要读取 $ENV_SRC）" >&2
  exit 1
fi
if ss -ltn 2>/dev/null | grep -q ":$PORT "; then
  echo "端口 $PORT 已被占用，拒绝启动临时实例" >&2
  exit 1
fi

mkdir -p "$WORK"
chmod 700 "$WORK"
tr -d '\r' < "$ENV_SRC" > "$WORK/env"
chmod 600 "$WORK/env"

API_KEY="$("$PYTHON" -c 'import secrets; print(secrets.token_hex(24))')"
CONTEXT_SECRET="$("$PYTHON" -c 'import secrets; print(secrets.token_hex(24))')"
TICKET_SECRET="$("$PYTHON" -c 'import secrets; print(secrets.token_hex(24))')"
cat >> "$WORK/env" <<EOF
DSDF_MCP_PORT=$PORT
DSDF_API_KEY=$API_KEY
DSDF_CONTEXT_SECRET=$CONTEXT_SECRET
DSDF_TICKET_SECRET=$TICKET_SECRET
DSDF_DYNAMIC_POLICIES=$WORK/dynamic-policies.json
DSDF_TICKET_MAX_TTL=900
EOF
cp "$REPO/tests/deploy/dsdf-dynamic-policies.phase2.json" "$WORK/dynamic-policies.json"
# Fixed policy for the temp instance: the repo template (diag.* only) so the
# dynamic policy is observably different; /etc/dsdf-mcp-policy.json is untouched.
cp "$REPO/deploy/services/dsdf-mcp/policy.example.json" "$WORK/policy.json"
chown -R "$RUN_USER":"$RUN_USER" "$WORK"

runuser -u "$RUN_USER" -- bash -c "
  set -a; . '$WORK/env'; set +a
  cd '$REPO/tools/dsdf-mcp'
  exec '$PYTHON' server.py --host 127.0.0.1 --port $PORT \
    --policy '$WORK/policy.json' \
    --dynamic-policies '$WORK/dynamic-policies.json'
" > "$WORK/server.log" 2>&1 &
SERVER_PID=$!
echo "$SERVER_PID" > "$WORK/server.pid"

cleanup() {
  kill "$SERVER_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
  if [ "$KEEP" != "1" ]; then rm -rf "$WORK"; fi
}
trap cleanup EXIT

for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:$PORT/health" > "$WORK/health.json" 2>/dev/null; then
    break
  fi
  sleep 1
done
echo "--- health ---"
cat "$WORK/health.json" 2>/dev/null || echo "(no health response)"
echo
echo "--- raw HTTP: tools/list without API key ---"
curl -sS -o /dev/null -w 'HTTP %{http_code}\n' -H 'Content-Type: application/json' \
  --data '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' \
  "http://127.0.0.1:$PORT/mcp"

set +e
"$PYTHON" "$REPO/tests/deploy/dsdf_phase2_smoke.py" \
  --port "$PORT" --api-key "$API_KEY" --context-secret "$CONTEXT_SECRET" \
  --ticket-secret "$TICKET_SECRET" \
  --dynamic-policies "$WORK/dynamic-policies.json" --log "$WORK/server.log"
STATUS=$?
set -e

echo "--- log events ---"
grep -oE '"event": "[a-z_]+"' "$WORK/server.log" | sort | uniq -c || true
echo "--- log leak scan (expect 0 matches) ---"
grep -cE "$API_KEY|$CONTEXT_SECRET|$TICKET_SECRET|SELECT count" "$WORK/server.log" || true

exit "$STATUS"
