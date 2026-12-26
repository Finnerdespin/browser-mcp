#!/usr/bin/env bash
# chatgpt-connect: start the MCP server + a Cloudflare tunnel, print the URL.
# Installed into ~/.local/bin by install.sh so it can be run from anywhere.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$REPO_DIR/.venv/bin/python"
[ -x "$PY" ] || PY="${PYTHON:-python3}"

if ! command -v cloudflared >/dev/null 2>&1; then
    echo "cloudflared not found. Install it (or re-run install.sh, which fetches it):"
    echo "  https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/"
    exit 1
fi

SECRET="$("$PY" -c 'import secrets; print(secrets.token_hex(16))')"
PORT="${BROWSER_MCP_PORT:-8000}"
TLOG="$(mktemp -t browser-mcp-tunnel.XXXXXX.log)"
SLOG="$(mktemp -t browser-mcp-server.XXXXXX.log)"
SRV_PID=""

cleanup() {
    [ -n "$SRV_PID" ] && kill "$SRV_PID" 2>/dev/null || true
    [ -n "${TUNNEL_PID:-}" ] && kill "$TUNNEL_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

cloudflared tunnel --url "http://127.0.0.1:$PORT" >"$TLOG" 2>&1 &
TUNNEL_PID=$!

URL=""
for _ in $(seq 1 30); do
    URL="$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$TLOG" | head -1 || true)"
    [ -n "$URL" ] && break
    sleep 1
done
if [ -z "$URL" ]; then
    echo "Tunnel failed to start. Log:"
    cat "$TLOG"
    exit 1
fi
HOST="${URL#https://}"

BROWSER_MCP_TRANSPORT=http \
BROWSER_MCP_AUTH=none \
BROWSER_MCP_PORT="$PORT" \
BROWSER_MCP_PATH="/$SECRET/mcp" \
FASTMCP_HTTP_ALLOWED_HOSTS="[\"$HOST\",\"127.0.0.1\",\"localhost\"]" \
"$PY" "$REPO_DIR/server.py" >"$SLOG" 2>&1 &
SRV_PID=$!

sleep 2
if ! kill -0 "$SRV_PID" 2>/dev/null; then
    echo "MCP server failed to start. Log:"
    cat "$SLOG"
    exit 1
fi

echo "================================================================"
echo " ChatGPT connector URL (paste into ChatGPT ->"
echo " Settings -> Apps & Connectors -> Advanced -> Developer mode"
echo " -> Create, authentication: No authentication):"
echo
echo " $URL/$SECRET/mcp"
echo
echo " The random path is the access secret - treat it like a password."
echo " Server log: $SLOG"
echo " Press Ctrl-C to stop both."
echo "================================================================"
wait
