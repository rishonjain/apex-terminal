#!/usr/bin/env bash
# Publish your local worldwide ship feed to the hosted site through a free Cloudflare Quick Tunnel.
#
# Run it in the terminal where AISSTREAM_API_KEY and AIS_RELAY_TOKEN are set. If the server isn't already running there,
# the script starts it (python3 server.py), because that is what starts the relay on 127.0.0.1:8767.
# The tunnel's address is new every time, so each run:
#   1. starts the tunnel and checks it from outside (no token = refused, right token = served)
#   2. points the Vercel project at that address (AIS_RELAY_URL) and stores the token (AIS_RELAY_TOKEN)
#   3. redeploys, then keeps the tunnel open until you press Ctrl-C
# When the tunnel closes (or this computer sleeps) the hosted site falls back to the Baltic feed by itself.
#
#   ./scripts/go-public.sh            publish
#   ./scripts/go-public.sh --dry-run  start and check the tunnel only; touches nothing on Vercel
set -euo pipefail
cd "$(dirname "$0")/.."

DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
RELAY="http://127.0.0.1:${AIS_RELAY_PORT:-8767}"

: "${AIS_RELAY_TOKEN:?AIS_RELAY_TOKEN is not set. Create one first (it prints nothing else): export AIS_RELAY_TOKEN=\"\$(openssl rand -hex 32)\"}"
[ "${#AIS_RELAY_TOKEN}" -ge 16 ] || { echo "AIS_RELAY_TOKEN is too short to be safe (use at least 16 characters)." >&2; exit 1; }
command -v cloudflared >/dev/null || { echo "cloudflared is not installed: brew install cloudflared" >&2; exit 1; }
SERVER=""
if ! curl -fsS -m 5 "$RELAY/healthz" >/dev/null 2>&1; then
  : "${AISSTREAM_API_KEY:?AISSTREAM_API_KEY is not set, so the relay cannot start}"
  echo "Starting the server (python3 server.py; its output goes to server.log)..."
  python3 server.py >server.log 2>&1 &
  SERVER=$!
  for _ in $(seq 1 25); do curl -fsS -m 2 "$RELAY/healthz" >/dev/null 2>&1 && break; sleep 1; done
  curl -fsS -m 5 "$RELAY/healthz" >/dev/null 2>&1 || { echo "The relay did not start; see server.log." >&2; kill "$SERVER" 2>/dev/null || true; exit 1; }
fi
# The local relay must have been started WITH the same token, or it would serve anyone who finds the tunnel address.
[ "$(curl -s -m 5 -o /dev/null -w '%{http_code}' -H 'Cf-Connecting-Ip: 203.0.113.1' "$RELAY/status")" = "401" ] \
  || { echo "The running relay is not enforcing a token. Stop the server, make sure AIS_RELAY_TOKEN is exported, and start it again." >&2; exit 1; }

LOG="$(mktemp)"
cloudflared tunnel --no-autoupdate --url "$RELAY" >"$LOG" 2>&1 &
TUNNEL=$!
trap 'kill "$TUNNEL" 2>/dev/null || true; [ -z "$SERVER" ] || kill "$SERVER" 2>/dev/null || true; rm -f "$LOG"' EXIT INT TERM

URL=""
for _ in $(seq 1 45); do
  URL="$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG" | head -1 || true)"
  [ -n "$URL" ] && break
  kill -0 "$TUNNEL" 2>/dev/null || { echo "cloudflared stopped early:" >&2; tail -5 "$LOG" >&2; exit 1; }
  sleep 1
done
[ -n "$URL" ] || { echo "No tunnel address appeared after 45 seconds." >&2; tail -5 "$LOG" >&2; exit 1; }
echo "Tunnel address: $URL"

# A brand-new hostname takes a few seconds to appear in DNS, and a lookup made too early gets remembered as "doesn't exist" for a while,
# so wait before the first request instead of retrying early. Then check from the outside: no token must be refused, the token must be served.
echo "Waiting for the address to become reachable..."
sleep 20
ok=0
for _ in $(seq 1 20); do
  plain="$(curl -s -m 8 -o /dev/null -w '%{http_code}' "$URL/vessels?limit=1" || true)"
  authed="$(curl -s -m 8 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $AIS_RELAY_TOKEN" "$URL/vessels?limit=1" || true)"
  [ "$plain" = "401" ] && [ "$authed" = "200" ] && { ok=1; break; }
  sleep 3
done
[ "$ok" = "1" ] || { echo "Tunnel check failed (without token: $plain, with token: $authed). Expected 401 and 200. Not publishing." >&2; exit 1; }
echo "Tunnel check passed: refuses requests without the token, serves requests with it."

if [ "$DRY" = "1" ]; then
  echo "Dry run: nothing was changed on Vercel. Tunnel stays open for 20 seconds."
  sleep 20; exit 0
fi

printf '%s' "$URL"              | npx -y vercel@latest env add AIS_RELAY_URL   production --force --no-sensitive >/dev/null
printf '%s' "$AIS_RELAY_TOKEN"  | npx -y vercel@latest env add AIS_RELAY_TOKEN production --force --sensitive    >/dev/null
echo "Vercel settings updated. Redeploying..."
npx -y vercel@latest deploy --prod --yes 2>&1 | grep -E "Production:|Aliased:|Error" || true
echo
echo "Live. Keep this window open: the tunnel closes when it does. Ctrl-C to stop everything (the site then falls back to the Baltic feed)."
wait "$TUNNEL"
