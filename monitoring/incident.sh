#!/usr/bin/env bash
# "What happened around 10:05?"  Prints the incident journal (session starts/ends,
# lost contact, stalls, home-relay flips, Funnel probe failures, container restarts,
# Jellyfin's own stop/websocket lines with client IPs) in time order.
#
#   ./incident.sh 10:05            +-15 minutes around 10:05 today (server time)
#   ./incident.sh 10:05 30         +-30 minutes
#   ./incident.sh 2026-11-02 21:50 +-15 minutes on another day
#   ./incident.sh last 120         the last 120 minutes
#   ./incident.sh kinds            list the kinds of events recorded
#
# Server time zone is shown in each line. Data lives in the exporter's volume
# (kept for 2 files x 30 MB); Prometheus graphs keep 30 days.

set -euo pipefail
URL="${EXPORTER_URL:-http://127.0.0.1:9877}"

case "${1:-last}" in
kinds)
    curl -fsS "$URL/events?minutes=100000&format=json" | python3 -c "
import sys, json, collections
c = collections.Counter(r['kind'] for r in json.load(sys.stdin))
for k, n in sorted(c.items()): print('%6d  %s' % (n, k))"
    ;;
last)
    curl -fsS "$URL/events?minutes=${2:-120}"
    ;;
20[0-9][0-9]-*)
    curl -fsS "$URL/events?date=$1&at=$2&window=${3:-15}"
    ;;
*)
    curl -fsS "$URL/events?at=$1&window=${2:-15}"
    ;;
esac
