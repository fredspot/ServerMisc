#!/bin/bash
# Copy selected TV episodes and movies from media server (192.168.2.55) to
# Android device Download folder via ADB.
#
# This run: Game of Thrones S06 E05–E10 + full S07; movies Nomadland, The Secret Agent.
#
# Verified server layout:
#   /mnt/media/tv/Game of Thrones/Season 6/  (S06E01..S06E10), Season 7/ (all)
#   /mnt/media/movies/Nomadland (2021)/, The Secret Agent (2025)/

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _env in "$SCRIPT_DIR/.env" "/home/fleur/ServerMisc/.env"; do
    [[ -f "$_env" ]] || continue
    while IFS= read -r _line || [[ -n "$_line" ]]; do
        [[ -z "$_line" || "$_line" == \#* || "$_line" != *=* ]] && continue
        _k="${_line%%=*}"; _v="${_line#*=}"
        _v="${_v%\"}"; _v="${_v#\"}"; _v="${_v%\'}"; _v="${_v#\'}"
        [[ -z "${!_k+x}" ]] && export "$_k=$_v"
    done < "$_env"
    break
done

SERVER="${MEDIA_SERVER:-192.168.2.55}"
SSH_USER="${MEDIA_SSH_USER:-fred}"
# Override with MEDIA_SSH_USER and MEDIA_SSH_PASS (or set them in .env).
SSH_PASS="${MEDIA_SSH_PASS:-}"
TV_BASE="/mnt/media/tv"
MOVIES_BASE="/mnt/media/movies"
STAGING_DIR="${STAGING_DIR:-$HOME/media_to_phone_staging}"
ANDROID_DOWNLOAD="/sdcard/Download"

# Use password auth only to avoid "Too many authentication failures" from key attempts
SSH_OPTS="-o StrictHostKeyChecking=accept-new -o PreferredAuthentications=password -o PubkeyAuthentication=no"
SSH_CMD="ssh $SSH_OPTS"
if [[ -n "$SSH_PASS" ]] && command -v sshpass &>/dev/null; then
    SSH_CMD="sshpass -p $SSH_PASS ssh $SSH_OPTS"
    export RSYNC_RSH="sshpass -p $SSH_PASS ssh $SSH_OPTS"
fi

log() { echo "[$(date +%H:%M:%S)] $*"; }
err()  { echo "[$(date +%H:%M:%S)] ERROR: $*" >&2; }

# Resolve show/movie folder names on server (flexible matching)
resolve_remote_dir() {
    local base="$1"
    local pattern="$2"
    $SSH_CMD -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new "$SSH_USER@$SERVER" \
        "ls -1d $base/*/ 2>/dev/null" | while read -r path; do
        path="${path%/}"
        name="${path##*/}"
        if [[ "$name" == *"$pattern"* ]]; then
            echo "$path"
            break
        fi
    done
}

# List remote path (one level)
list_remote() {
    $SSH_CMD -o ConnectTimeout=10 "$SSH_USER@$SERVER" "ls -1 $(printf '%q' "$1") 2>/dev/null" || true
}

# Rsync one path from server to local (optional include filter file)
rsync_from_server() {
    local remote_path="$1"
    local local_path="$2"
    local filter_file="${3:-}"
    local rsync_opts=(-avz --progress -e "$SSH_CMD")
    if [ -n "$filter_file" ] && [ -f "$filter_file" ]; then
        rsync_opts+=(--include-from="$filter_file")
    fi
    rsync "${rsync_opts[@]}" "$SSH_USER@$SERVER:$remote_path" "$local_path"
}

main() {
    log "Media server: $SSH_USER@$SERVER"
    log "Staging dir: $STAGING_DIR"
    mkdir -p "$STAGING_DIR"

    # Check ADB
    if ! adb devices | grep -q "device$"; then
        err "No Android device in 'adb devices'. Connect the phone and enable USB debugging."
        exit 1
    fi

    # Resolve "Game of Thrones" folder name
    GOT_DIR=$(resolve_remote_dir "$TV_BASE" "Game of Thrones")
    if [ -z "$GOT_DIR" ]; then
        GOT_DIR=$(resolve_remote_dir "$TV_BASE" "Game Of Thrones")
    fi
    if [ -z "$GOT_DIR" ]; then
        err "Could not find Game of Thrones under $TV_BASE"
        exit 1
    fi
    log "Found show: $GOT_DIR"

    # Find season folders (on server: "Season 6", "Season 7" under Game of Thrones)
    S06_DIR=""
    S07_DIR=""
    while IFS= read -r s; do
        [ -z "$s" ] && continue
        case "$s" in
            *[Ss]eason*6*)  S06_DIR="$GOT_DIR/$s" ;;
            *[Ss]eason*7*)  S07_DIR="$GOT_DIR/$s" ;;
        esac
    done < <(list_remote "$GOT_DIR")

    if [ -z "$S06_DIR" ]; then
        err "Season 6 not found under $GOT_DIR"
        exit 1
    fi
    if [ -z "$S07_DIR" ]; then
        err "Season 7 not found under $GOT_DIR"
        exit 1
    fi

    # Filter for S06 E05–E10 only (include dirs, then matching episodes, exclude rest)
    FILTER_S06=$(mktemp)
    trap "rm -f $FILTER_S06" EXIT
    cat <<'EOF' > "$FILTER_S06"
+ */
+ *[eE]05*
+ *[eE]06*
+ *[eE]07*
+ *[eE]08*
+ *[eE]09*
+ *[eE]10*
- *
EOF

    # Staging paths
    GOT_LOCAL="$STAGING_DIR/Game of Thrones"
    mkdir -p "$GOT_LOCAL"
    S06_LOCAL="$GOT_LOCAL/Season 6"
    S07_LOCAL="$GOT_LOCAL/Season 7"
    mkdir -p "$S06_LOCAL" "$S07_LOCAL"

    log "Copying Game of Thrones S06 (E05–E10)..."
    rsync_from_server "$S06_DIR/" "$S06_LOCAL/" "$FILTER_S06"

    log "Copying Game of Thrones S07 (all)..."
    rsync_from_server "$S07_DIR/" "$S07_LOCAL/"

    # Movies: Nomadland, The Secret Agent
    for pattern in "Nomadland" "Secret Agent"; do
        MOV_DIR=$(resolve_remote_dir "$MOVIES_BASE" "$pattern")
        if [ -z "$MOV_DIR" ]; then
            err "Movie not found: $pattern"
            continue
        fi
        name="${MOV_DIR##*/}"
        log "Copying movie: $name"
        rsync_from_server "$MOV_DIR" "$STAGING_DIR/"
    done

    log "Pushing to Android: $ANDROID_DOWNLOAD"
    adb shell "mkdir -p $ANDROID_DOWNLOAD"
    adb push "$STAGING_DIR/." "$ANDROID_DOWNLOAD/"

    log "Done. Content is in Download: Game of Thrones (Season 6 & 7), Nomadland, The Secret Agent."
}

main "$@"
