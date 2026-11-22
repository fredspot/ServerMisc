#!/bin/bash

# Generate a scannable Signal link QR when the native terminal QR shows as "?".

set -euo pipefail

SIGNAL_CLI="${SIGNAL_CLI:-$HOME/.local/bin/signal-cli}"
DEVICE_NAME="${1:-fleur-server}"
OUT_DIR="${SIGNAL_LINK_DIR:-$HOME/media-server/jellyfin/config}"
URI_FILE="$OUT_DIR/signal-link.uri"
PNG_FILE="$OUT_DIR/signal-link.png"
LOG_FILE="$OUT_DIR/logs/signal-link.log"

mkdir -p "$OUT_DIR/logs"

if [ ! -x "$SIGNAL_CLI" ]; then
    echo "signal-cli not found at $SIGNAL_CLI"
    exit 1
fi

if ! command -v qrencode >/dev/null 2>&1; then
    echo "Installing qrencode..."
    sudo apt-get update -qq && sudo apt-get install -y qrencode
fi

echo "Starting Signal link for '$DEVICE_NAME'..."
echo "Waiting for link URI (this may take a few seconds)..."
echo

: > "$URI_FILE"
"$SIGNAL_CLI" link -n "$DEVICE_NAME" 2>&1 | tee "$LOG_FILE" &
link_pid=$!

uri=""
for _ in $(seq 1 60); do
    uri="$(grep -oE 'sgnl://linkdevice[^[:space:]]+' "$LOG_FILE" 2>/dev/null | head -1 || true)"
    if [ -n "$uri" ]; then
        break
    fi
    sleep 1
done

if [ -z "$uri" ]; then
    echo "Could not capture sgnl:// URI. Check $LOG_FILE"
    kill "$link_pid" 2>/dev/null || true
    exit 1
fi

echo "$uri" > "$URI_FILE"
qrencode -s 10 -m 2 -l H -o "$PNG_FILE" "$uri"

echo
echo "=========================================="
echo "Signal link ready"
echo "=========================================="
echo
echo "Link URI saved to:"
echo "  $URI_FILE"
echo
echo "QR code PNG saved to:"
echo "  $PNG_FILE"
echo
echo "How to scan:"
echo "  1. Open the PNG on a screen you can scan (see options below)"
echo "  2. On your phone: Signal -> Settings -> Linked devices -> Link new device"
echo "  3. Scan the QR code"
echo
echo "Open PNG on your phone (same Wi-Fi):"
echo "  http://192.168.2.55:8765/signal-link.png"
echo
echo "Or copy PNG to your laptop:"
echo "  scp fleur@192.168.2.55:$PNG_FILE ~/Downloads/"
echo
echo "Waiting for you to scan (Ctrl+C to cancel)..."
echo

(
    cd "$OUT_DIR"
    python3 -m http.server 8765 --bind 0.0.0.0 >/dev/null 2>&1
) &
http_pid=$!

cleanup() {
    kill "$http_pid" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

wait "$link_pid"
cleanup
echo
echo "Signal link completed successfully."
