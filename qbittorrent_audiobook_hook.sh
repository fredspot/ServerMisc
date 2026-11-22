#!/bin/bash
# qBittorrent completion hook: move finished "audiobook" category torrents
# from the qBittorrent downloads folder into the Audiobookshelf library.
#
# Installed on the server inside the qbittorrent container at:
#   /config/scripts/audiobook_done.sh
# (host: /home/fleur/media-server/qbittorrent/config/scripts/audiobook_done.sh)
#
# It is called by /config/cleanup.sh (qBittorrent's "run external program on
# torrent completion" hook) with:
#   $1 = torrent name (%N), $2 = category (%L),
#   $3 = content path (%F), $4 = info hash (%I)

set -uo pipefail

# ---- Configuration ---------------------------------------------------------
CATEGORY_MATCH="audiobook"      # category to match (case-insensitive)
DEST_DIR="/audiobooks"          # Audiobookshelf library (container path)
LOG_FILE="/config/scripts/audiobook_done.log"
REMOVE_TORRENT=true             # remove torrent from qBittorrent after a successful move
QBIT_URL="http://localhost:8080"  # localhost is auth-whitelisted, no login needed
# -----------------------------------------------------------------------------

TORRENT_NAME="${1:-}"
CATEGORY="${2:-}"
CONTENT_PATH="${3:-}"
INFO_HASH="${4:-}"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG_FILE"; }

log "Triggered: name='$TORRENT_NAME' category='$CATEGORY' path='$CONTENT_PATH' hash='$INFO_HASH'"

# Only handle the audiobook category (case-insensitive)
if [ "${CATEGORY,,}" != "$CATEGORY_MATCH" ]; then
    log "Skipped: category '$CATEGORY' is not '$CATEGORY_MATCH'"
    exit 0
fi

if [ -z "$CONTENT_PATH" ] || [ ! -e "$CONTENT_PATH" ]; then
    log "ERROR: content path missing or not found: '$CONTENT_PATH'"
    exit 1
fi

mkdir -p "$DEST_DIR"
BASE="$(basename "$CONTENT_PATH")"
DEST="$DEST_DIR/$BASE"

# Never clobber an existing book with the same name
if [ -e "$DEST" ]; then
    DEST="$DEST_DIR/${BASE}_$(date +%Y%m%d%H%M%S)"
    log "Destination already exists, using '$DEST' instead"
fi

log "Moving '$CONTENT_PATH' -> '$DEST'"
if ! mv -- "$CONTENT_PATH" "$DEST"; then
    log "ERROR: move failed"
    exit 1
fi
log "Move OK"

# Remove the torrent from qBittorrent so it doesn't sit in "missing files"
# state trying to seed data that is no longer there. Files are NOT deleted
# (they live in DEST_DIR now).
if [ "$REMOVE_TORRENT" = true ] && [ -n "$INFO_HASH" ]; then
    CODE=$(curl -s -o /dev/null -w "%{http_code}" -m 10 -X POST \
        --data "hashes=$INFO_HASH&deleteFiles=false" \
        "$QBIT_URL/api/v2/torrents/delete")
    if [ "$CODE" = "200" ]; then
        log "Removed torrent from qBittorrent (data kept)"
    else
        log "WARN: could not remove torrent (HTTP $CODE); it may show 'missing files'"
    fi
fi

log "Done: '$TORRENT_NAME'"
exit 0
