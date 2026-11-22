#!/bin/bash

# Restart Jellyfin on a schedule to recover from GPU/NVENC link loss.
# Skips restart while users are actively playing (defer to next run).

set -uo pipefail

CONTAINER="${JELLYFIN_CONTAINER:-jellyfin}"
JELLYFIN_URL="${JELLYFIN_URL:-http://localhost:8096}"
JELLYFIN_DB="${JELLYFIN_DB:-/home/fleur/media-server/jellyfin/config/data/jellyfin.db}"
LOG_DIR="${JELLYFIN_LOG_DIR:-/home/fleur/media-server/jellyfin/config/logs}"
LOG_FILE="$LOG_DIR/jellyfin_restart.log"
LOCK_FILE="/tmp/jellyfin_scheduled_restart.lock"
SKIP_IF_STREAMING="${SKIP_IF_STREAMING:-1}"

mkdir -p "$LOG_DIR"

log() {
    echo "[$(date +'%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG_FILE"
}

cleanup() {
    rm -f "$LOCK_FILE" 2>/dev/null
}
trap cleanup EXIT INT TERM

if [ -f "$LOCK_FILE" ]; then
    log "Another restart job is already running; exiting."
    exit 0
fi
echo $$ > "$LOCK_FILE"

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
    log "Container '$CONTAINER' not found; exiting."
    exit 1
fi

get_api_key() {
    python3 - "$JELLYFIN_DB" <<'PY'
import sqlite3
import sys

db_path = sys.argv[1]
conn = sqlite3.connect(db_path)
cur = conn.cursor()
cur.execute("SELECT AccessToken FROM ApiKeys ORDER BY rowid DESC LIMIT 1")
row = cur.fetchone()
if row and row[0]:
    print(row[0])
PY
}

active_playback_sessions() {
    local api_key sessions
    api_key="$(get_api_key 2>/dev/null || true)"
    if [ -z "$api_key" ]; then
        log "Could not read Jellyfin API key; proceeding without session check."
        echo 0
        return
    fi

    # Jellyfin 12.x rejects "X-Emby-Token" for API keys (HTTP 401); it needs this header.
    local body_file http_code
    body_file="$(mktemp)"
    http_code="$(curl -s --max-time 10 -o "$body_file" -w '%{http_code}' \
        -H "Authorization: MediaBrowser Token=\"$api_key\"" \
        "$JELLYFIN_URL/Sessions" 2>/dev/null)" || true
    http_code="${http_code:-000}"
    sessions="$(cat "$body_file" 2>/dev/null)"
    rm -f "$body_file"

    if [ "$http_code" != "200" ]; then
        # Fail open (recovery from GPU loss matters) but never silently.
        log "WARNING: session check FAILED (HTTP $http_code); proceeding as if nobody is playing."
        echo 0
        return
    fi

    python3 - "$sessions" <<'PY'
import json
import sys

try:
    sessions = json.loads(sys.argv[1])
except json.JSONDecodeError:
    print("session check: unparsable response", file=sys.stderr)
    print(0)
    raise SystemExit

# PlayState has no "IsPlaying" field. A session is watching when it has a
# NowPlayingItem (this also covers paused viewers, who would lose their place).
count = 0
for session in sessions:
    now_playing = session.get("NowPlayingItem")
    if now_playing:
        count += 1
        user = session.get("UserName") or "unknown"
        title = now_playing.get("Name") or "unknown"
        paused = (session.get("PlayState") or {}).get("IsPaused")
        print(f"active:{user}:{title}:paused={paused}", file=sys.stderr)
print(count)
PY
}

if [ "$SKIP_IF_STREAMING" = "1" ]; then
    active_count="$(active_playback_sessions 2>>"$LOG_FILE" | tail -1)"
    if [ "${active_count:-0}" -gt 0 ]; then
        log "Skipping restart: $active_count active playback session(s)."
        exit 0
    fi
fi

PERMS_SCRIPT="$(dirname "$0")/jellyfin_fix_permissions.sh"
if [ -x "$PERMS_SCRIPT" ]; then
    log "Checking Jellyfin file permissions before restart..."
    "$PERMS_SCRIPT" >>"$LOG_FILE" 2>&1 || log "Permission fix script reported an error."
fi

log "Restarting Jellyfin container '$CONTAINER'..."
if docker restart "$CONTAINER" >>"$LOG_FILE" 2>&1; then
    log "Restart completed successfully."
else
    log "Restart failed."
    exit 1
fi
