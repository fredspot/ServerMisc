#!/bin/bash

# Ensure Jellyfin config/cache are owned by UID 1000 (fleur).
# Prevents crash-loops when the container runs as user 1000:1000.

set -uo pipefail

CONFIG_DIR="${JELLYFIN_CONFIG_DIR:-/home/fleur/media-server/jellyfin/config}"
CACHE_DIR="${JELLYFIN_CACHE_DIR:-/home/fleur/media-server/jellyfin/cache}"
UID_TARGET="${JELLYFIN_UID:-1000}"
GID_TARGET="${JELLYFIN_GID:-1000}"
LOG_DIR="${JELLYFIN_LOG_DIR:-$CONFIG_DIR/logs}"
LOG_FILE="$LOG_DIR/jellyfin_permissions.log"

mkdir -p "$LOG_DIR"

log() {
    echo "[$(date +'%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG_FILE"
}

bad_count=0
for dir in "$CONFIG_DIR" "$CACHE_DIR"; do
    if [ ! -d "$dir" ]; then
        log "Directory missing: $dir"
        continue
    fi
    count="$(find "$dir" ! -user "$UID_TARGET" 2>/dev/null | wc -l | tr -d ' ')"
    if [ "${count:-0}" -gt 0 ]; then
        bad_count=$((bad_count + count))
        log "Found $count path(s) not owned by UID $UID_TARGET under $dir"
    fi
done

if [ "$bad_count" -eq 0 ]; then
    log "Permissions OK."
    exit 0
fi

log "Fixing ownership to $UID_TARGET:$GID_TARGET via Docker..."
if docker run --rm \
    -v "$CONFIG_DIR:/config" \
    -v "$CACHE_DIR:/cache" \
    alpine chown -R "$UID_TARGET:$GID_TARGET" /config /cache >>"$LOG_FILE" 2>&1; then
    log "Ownership fixed ($bad_count path(s) corrected)."
    exit 0
fi

log "Failed to fix ownership."
exit 1
