#!/usr/bin/env bash
# One container, five small processes, all on loopback:
#   Xvfb :99 (a screen for the browsers)   x11vnc + noVNC :6080 (watch it, sign in to Reddit; only if PIGEON_VNC_PASSWORD is set)
#   pigeon server :4400 (the team's encrypted store)   pigeon app :4410 (Loft)   pigeon mcp --http :4430 (what Claude connects to)
# If any of them dies the container exits and Docker restarts it: simpler and safer than half a stack.
set -euo pipefail
log() { echo "[pigeon-host] $*"; }

: "${PIGEON_MCP_TOKEN:?set PIGEON_MCP_TOKEN: a long random secret (make one with: pigeon mcp-token). Anyone who has it can send from your accounts.}"
: "${PIGEON_MCP_DOMAIN:?set PIGEON_MCP_DOMAIN to the domain Caddy serves, e.g. mcp.example.com}"
TOKEN="$PIGEON_MCP_TOKEN"; unset PIGEON_MCP_TOKEN   # only the MCP process gets it (below)
SERVER_PORT="${PIGEON_SERVER_PORT:-4400}" APP_PORT="${PIGEON_APP_PORT:-4410}" MCP_PORT="${PIGEON_MCP_PORT:-4430}"
export PIGEON_SERVER_URL="http://127.0.0.1:$SERVER_PORT" PIGEON_APP_URL="http://127.0.0.1:$APP_PORT" PIGEON_API_BASE="http://127.0.0.1:$APP_PORT/v1"
mkdir -p "$HOME" "${PIGEON_DATA_DIR:-/data}/server"

pids=()
start() { "$@" & pids+=("$!"); }
stop_all() { log "stopping"; kill -TERM "${pids[@]}" 2>/dev/null || true; wait 2>/dev/null || true; }
trap 'stop_all; exit 0' TERM INT

start Xvfb "$DISPLAY" -screen 0 1440x900x24 -nolisten tcp
for _ in $(seq 1 25); do [ -e "/tmp/.X11-unix/X${DISPLAY#:}" ] && break; sleep 0.2; done

if [ -n "${PIGEON_VNC_PASSWORD:-}" ]; then
  x11vnc -storepasswd "$PIGEON_VNC_PASSWORD" "$HOME/.vncpass" >/dev/null 2>&1
  start x11vnc -display "$DISPLAY" -rfbauth "$HOME/.vncpass" -localhost -rfbport 5900 -forever -shared -quiet
  start websockify --web /usr/share/novnc 127.0.0.1:6080 127.0.0.1:5900
  log "screen: ssh -L 6080:127.0.0.1:6080 <you>@<server>, then open http://127.0.0.1:6080/vnc.html"
else
  log "no PIGEON_VNC_PASSWORD: the screen is not shared (you won't be able to sign in to Reddit by hand)"
fi

start env -u PIGEON_OWNER_PASSWORD pigeon server --host 127.0.0.1 --port "$SERVER_PORT" --data "${PIGEON_DATA_DIR:-/data}/server"
until curl -fsS "http://127.0.0.1:$SERVER_PORT/health" >/dev/null 2>&1; do sleep 0.5; done

start env -u PIGEON_OWNER_PASSWORD PIGEON_UNIQUE_IP="${PIGEON_UNIQUE_IP:-1}" pigeon app --no-window --port "$APP_PORT"
pigeon host-init || { log "setup needs your attention (see above)"; stop_all; exit 1; }
unset PIGEON_OWNER_PASSWORD

args=(--http --host 127.0.0.1 --port "$MCP_PORT" --public-host "$PIGEON_MCP_DOMAIN")
[ "${PIGEON_MCP_NO_SEND:-0}" = "1" ] && args+=(--no-send)
[ "${PIGEON_MCP_ALLOW_DIRECT_IP:-0}" = "1" ] && args+=(--allow-direct-ip)
start env PIGEON_MCP_TOKEN="$TOKEN" PIGEON_MCP_RELAY="${PIGEON_MCP_RELAY:-auto}" PIGEON_UNIQUE_IP="${PIGEON_UNIQUE_IP:-1}" pigeon mcp "${args[@]}"
log "up: https://$PIGEON_MCP_DOMAIN/mcp"

# Watch them (a poll rather than `wait -n`, so it runs the same on any bash): if one dies, take the rest down and let Docker restart us.
while true; do
  for p in "${pids[@]}"; do
    kill -0 "$p" 2>/dev/null || { log "a process exited (pid $p): restarting the container"; stop_all; exit 1; }
  done
  sleep 2
done
