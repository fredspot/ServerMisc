#!/bin/bash
# qBittorrent "run external program on torrent completion" hook.
# Installed on the server inside the qbittorrent container at:
#   /config/cleanup.sh
# (host: /home/fleur/media-server/qbittorrent/config/cleanup.sh)
#
# Configured in qBittorrent via the autorun_program preference:
#   bash /config/cleanup.sh "%N" "%L" "%I" "%F"
#
# Behavior by category:
#   audiobook         -> move content into the Audiobookshelf library
#                        (/audiobooks) via /config/scripts/audiobook_done.sh
#   tv-sonarr, radarr -> delete torrent + files 30 min after completion
#                        (the *arr apps have imported them by then)
#   anything else     -> keep (permanent)

TORRENT_NAME=$1
TORRENT_CATEGORY=$2
TORRENT_HASH=$3
CONTENT_PATH=$4
LOGFILE="/config/cleanup_log.txt"

# Log the start
echo "$(date): $TORRENT_NAME finished. Category: $TORRENT_CATEGORY." >> $LOGFILE

if [[ "${TORRENT_CATEGORY,,}" == "audiobook" ]]; then
    /config/scripts/audiobook_done.sh "$TORRENT_NAME" "$TORRENT_CATEGORY" "$CONTENT_PATH" "$TORRENT_HASH"
elif [[ "$TORRENT_CATEGORY" == "tv-sonarr" || "$TORRENT_CATEGORY" == "radarr" ]]; then
    echo "$(date): Waiting 30m before cleanup..." >> $LOGFILE
    sleep 1800

    # The actual delete command
    curl -X POST "http://localhost:8080/api/v2/torrents/delete" \
         -d "hashes=$TORRENT_HASH&deleteFiles=true"

    echo "$(date): DELETED $TORRENT_NAME from $TORRENT_CATEGORY" >> $LOGFILE
else
    echo "$(date): KEEPING $TORRENT_NAME (Category $TORRENT_CATEGORY is permanent)" >> $LOGFILE
fi
