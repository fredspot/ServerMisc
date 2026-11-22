#!/usr/bin/env bash
# Link the always-connected Signal gateway to your phone ONCE.
#
#   ./link_signal.sh            link (shows QR), save the number, send a test
#   ./link_signal.sh status     show linked accounts and relay state
#   ./link_signal.sh test       send a test alert through Signal + ntfy
#
# On your phone: Signal > Settings > Linked devices > "+" (Link new device),
# then scan the QR code. After this the link lives in the signal-data docker
# volume and the container stays connected, so you do not have to re-link.
# If it is ever lost, the SignalChannelDown alert reaches you through ntfy.

set -euo pipefail
cd "$(dirname "$0")/.."   # media-server dir (where docker-compose.yml lives)

DEVICE_NAME="${DEVICE_NAME:-media-server-monitoring}"
QR_PNG="${QR_PNG:-/tmp/signal-link.png}"
ENV_FILE="monitoring/.env"
API="http://localhost:8080"   # inside the signal-cli-rest-api container

sig() { docker exec signal-cli-rest-api "$@"; }
api_get() { sig curl -fsS "$API$1"; }

accounts() { api_get /v1/accounts 2>/dev/null | tr -d '[]" \n' ; }

case "${1:-link}" in
status)
    echo "linked accounts: $(accounts || echo '(api unreachable)')"
    docker exec alert-relay python - <<'PY'
import urllib.request
print(urllib.request.urlopen("http://localhost:8080/metrics", timeout=5).read().decode())
PY
    exit 0
    ;;
test)
    docker exec alert-relay python - <<'PY'
import urllib.request
r = urllib.request.Request("http://localhost:8080/test?channel=both", method="POST")
print(urllib.request.urlopen(r, timeout=60).read().decode())
PY
    exit 0
    ;;
esac

docker compose up -d signal-cli-rest-api alert-relay >/dev/null

echo "Waiting for the Signal gateway..."
for _ in $(seq 1 30); do
    api_get /v1/about >/dev/null 2>&1 && break
    sleep 2
done

existing="$(accounts || true)"
if [ -n "$existing" ]; then
    echo "Already linked: $existing (nothing to do). Use '$0 test' to send a test."
    exit 0
fi

echo "Fetching link QR..."
sig curl -fsS "$API/v1/qrcodelink?device_name=$DEVICE_NAME" > "$QR_PNG"
echo "QR code saved to $QR_PNG"
if command -v qrencode >/dev/null 2>&1; then
    uri="$(api_get "/v1/qrcodelink/raw?device_name=$DEVICE_NAME" | tr -d '"' || true)"
    [ -n "$uri" ] && qrencode -t ansiutf8 "$uri" || true
fi
echo
echo "Scan it NOW from Signal > Settings > Linked devices > +  (the code expires in about a minute)."
echo "Waiting up to 3 minutes for the link to complete..."

for _ in $(seq 1 90); do
    sleep 2
    acct="$(accounts || true)"
    if [ -n "$acct" ]; then
        acct="${acct%%,*}"
        echo "Linked: $acct"
        sed -i "s|^SIGNAL_NUMBER=.*|SIGNAL_NUMBER=$acct|" "$ENV_FILE"
        docker compose up -d --force-recreate signal-cli-rest-api alert-relay >/dev/null
        sleep 15
        "$0" test
        exit 0
    fi
done

echo "Timed out: the code was not scanned in time. Run $0 again for a fresh QR." >&2
exit 1
