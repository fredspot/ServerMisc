#!/bin/bash
# List audiobooks on the media server, pick one with arrow keys, copy to phone via ADB.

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

SERVER="${AUDIO_SERVER:-192.168.2.55}"
SSH_USER="${AUDIO_SSH_USER:-fred}"
SSH_PASS="${AUDIO_SSH_PASS:-${MEDIA_SSH_PASS:-}}"
REMOTE_DIR="${AUDIO_REMOTE_DIR:-/home/fleur/media-server/audiobookshelf/audiobooks}"
PHONE_DIR="${AUDIO_PHONE_DIR:-/storage/emulated/0/Download/AUDIOBOOK}"
STAGING_DIR="${AUDIO_STAGING_DIR:-$HOME/audiobook_staging}"

SSH_OPTS="-o StrictHostKeyChecking=accept-new -o PreferredAuthentications=password -o PubkeyAuthentication=no"
SSH_CMD="ssh $SSH_OPTS"
if [[ -n "$SSH_PASS" ]] && command -v sshpass &>/dev/null; then
    SSH_CMD="sshpass -p $SSH_PASS ssh $SSH_OPTS"
    export RSYNC_RSH="sshpass -p $SSH_PASS ssh $SSH_OPTS"
fi

log() { echo "[$(date +%H:%M:%S)] $*" >&2; }
err() { echo "[$(date +%H:%M:%S)] ERROR: $*" >&2; }

# Android shared storage follows FAT filename rules and rejects " * / : < > ? \ |
android_safe_name() {
    local name="$1"
    name="${name//: / - }"
    name="${name//[:\"*?<>|\\]/-}"
    while [[ "$name" == *[[:space:].] ]]; do
        name="${name%[[:space:].]}"
    done
    [ -n "$name" ] || name="audiobook"
    printf '%s' "$name"
}

# Rename a file or directory (and anything inside it) so adb can create it on the phone.
# Prints the resulting path. Children are renamed before parents.
sanitize_for_phone() {
    local path="$1"
    local entry dir base safe dest n stem ext

    while IFS= read -r -d '' entry; do
        dir="${entry%/*}"
        base="${entry##*/}"
        safe="$(android_safe_name "$base")"
        [ "$base" = "$safe" ] && continue

        dest="$dir/$safe"
        if [ -e "$dest" ]; then
            n=2
            if [[ -f "$entry" && "$safe" == *.* ]]; then
                ext=".${safe##*.}"
                stem="${safe%.*}"
            else
                ext=""
                stem="$safe"
            fi
            while [ -e "$dir/${stem}_$n$ext" ]; do
                n=$((n + 1))
            done
            safe="${stem}_$n$ext"
            dest="$dir/$safe"
        fi

        mv "$entry" "$dest"
        log "Phone-safe name: $base -> $safe"
        if [ "$entry" = "$path" ]; then
            path="$dest"
        fi
    done < <(find "$path" -depth -print0)

    printf '%s' "$path"
}

require_cmd() {
    for cmd in "$@"; do
        command -v "$cmd" &>/dev/null || { err "Missing: $cmd"; exit 1; }
    done
}

PICKED_CHOICE=""
PICKED_INDEX=""

pick_from_menu() {
    local title="$1"
    local prompt="$2"
    shift 2
    local -a names=("$@")
    local -a menu=()
    local i=0 choice

    for name in "${names[@]}"; do
        menu+=("$i" "$name")
        ((i++)) || true
    done

    choice=$(whiptail --title "$title" --backtitle "$SSH_USER@$SERVER" \
        --menu "$prompt" 22 90 14 \
        "${menu[@]}" 3>&1 1>&2 2>&3) || exit 0

    PICKED_INDEX="$choice"
    PICKED_CHOICE="${names[$choice]}"
}

# One SSH call: walk the tree and return "relative_path<TAB>display_name" per book.
list_all_books() {
    local script
    script="remote_dir=$(printf '%q' "$REMOTE_DIR")
shopt -s nullglob
audio_re='\.(m4b|mp3|m4a|opus|flac|aac|ogg|wav)\$'
scan() {
    local dir=\$1 rel=\$2 entry name child_rel inner iname has_audio subdirs
    for entry in \"\$dir\"/*; do
        [ -e \"\$entry\" ] || continue
        name=\${entry##*/}
        if [ -n \"\$rel\" ]; then child_rel=\"\$rel/\$name\"; else child_rel=\"\$name\"; fi
        if [[ -f \"\$entry\" && \"\$name\" =~ \$audio_re ]]; then
            printf '%s\t%s\n' \"\$child_rel\" \"\$name\"
            continue
        fi
        [ -d \"\$entry\" ] || continue
        has_audio=0
        subdirs=0
        for inner in \"\$entry\"/*; do
            [ -e \"\$inner\" ] || continue
            iname=\${inner##*/}
            if [[ -f \"\$inner\" && \"\$iname\" =~ \$audio_re ]]; then
                has_audio=1
                break
            fi
            [ -d \"\$inner\" ] && subdirs=\$((subdirs + 1))
        done
        if [ \"\$has_audio\" -eq 1 ]; then
            printf '%s\t%s\n' \"\$child_rel\" \"\$name\"
        elif [ \"\$subdirs\" -gt 0 ]; then
            scan \"\$entry\" \"\$child_rel\"
        fi
    done
}
scan \"\$remote_dir\" \"\""

    $SSH_CMD -o ConnectTimeout=10 "$SSH_USER@$SERVER" \
        bash -c "$(printf '%q' "$script")"
}

pick_book() {
    local -a paths=()
    local -a labels=()
    local rel_path display

    whiptail --backtitle "$SSH_USER@$SERVER" \
        --infobox "Loading audiobooks from server..." 8 60 >/dev/tty 2>&1 || true

    while IFS=$'\t' read -r rel_path display; do
        [ -z "$rel_path" ] && continue
        paths+=("$rel_path")
        labels+=("$display")
    done < <(list_all_books | sort -t $'\t' -k2,2)

    if [ "${#paths[@]}" -eq 0 ]; then
        err "No audiobooks found in $REMOTE_DIR"
        exit 1
    fi

    pick_from_menu "Audiobooks" "Use ↑↓ to select, Enter to transfer:" "${labels[@]}"
    SELECTED_BOOK="${paths[$PICKED_INDEX]}"
}

transfer_book() {
    local book="$1"
    local remote="${REMOTE_DIR}/${book}"
    local leaf="${book##*/}"
    local local_path="$STAGING_DIR/$leaf"

    mkdir -p "$STAGING_DIR"
    rm -rf "$local_path"

    log "Downloading: $book"
    rsync -avzs --protect-args --progress -e "$SSH_CMD" \
        "$SSH_USER@$SERVER:$remote" "$STAGING_DIR/"

    log "Pushing to phone: $PHONE_DIR"
    local_path="$(sanitize_for_phone "$local_path")"
    leaf="${local_path##*/}"
    adb shell "mkdir -p '$PHONE_DIR'"
    adb push "$local_path" "$PHONE_DIR/"

    rm -rf "$local_path"
    log "Done: $PHONE_DIR/$leaf"
}

main() {
    require_cmd whiptail rsync adb sshpass

    if ! adb devices | grep -q "device$"; then
        err "No Android device connected. Plug in the phone and enable USB debugging."
        exit 1
    fi

    log "Server: $SSH_USER@$SERVER"
    pick_book
    transfer_book "$SELECTED_BOOK"
}

main "$@"
