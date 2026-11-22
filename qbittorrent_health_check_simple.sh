#!/bin/bash

# Simplified qBittorrent Health Check Script
# Checks if qBittorrent is actually downloading anything
# If not, and there are queued torrents, restarts containers

set -uo pipefail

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

# Configuration
QBITTORRENT_HOST="localhost"
QBITTORRENT_PORT="8080"
QBITTORRENT_URL="http://${QBITTORRENT_HOST}:${QBITTORRENT_PORT}"
QBITTORRENT_USER="${QBITTORRENT_USER:-fred}"
QBITTORRENT_PASS="${QBITTORRENT_PASS:?set QBITTORRENT_PASS in .env}"
QBITTORRENT_USE_CONTAINER=false
QBITTORRENT_CONTAINER="qbittorrent"

# Logging
LOG_DIR="/home/fleur/media-server/qbittorrent/config/logs"
mkdir -p "$LOG_DIR" 2>/dev/null || LOG_DIR="/tmp"
LOG_FILE="$LOG_DIR/qbittorrent_health_$(date +%Y%m%d_%H%M%S).log"
LOCK_FILE="/tmp/qbittorrent_health_check.lock"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log() {
    echo "[$(date +'%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG_FILE"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1" | tee -a "$LOG_FILE"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1" | tee -a "$LOG_FILE"
}

log_info() {
    echo -e "${GREEN}[INFO]${NC} $1" | tee -a "$LOG_FILE"
}

# Cleanup function
cleanup() {
    rm -f "$LOCK_FILE" 2>/dev/null
}
trap cleanup EXIT INT TERM

# Check if another instance is running
check_lock() {
    if [ -f "$LOCK_FILE" ]; then
        local lock_pid=$(cat "$LOCK_FILE" 2>/dev/null | tr -d '\n\r ' || echo "")
        if [ -n "$lock_pid" ] && [ "$lock_pid" -gt 0 ] 2>/dev/null && ps -p "$lock_pid" > /dev/null 2>&1; then
            log_warn "Another health check is already running (PID: $lock_pid)"
            exit 0
        else
            rm -f "$LOCK_FILE"
        fi
    fi
    echo $$ > "$LOCK_FILE"
}

# Run curl command (from host or container)
run_api_call() {
    local endpoint="$1"
    local url="${QBITTORRENT_URL}${endpoint}"
    
    if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
        docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt "$url" --max-time 10
    else
        curl -s -b /tmp/qbittorrent_cookies.txt "$url" --max-time 10
    fi
}

# Check if qbittorrent is accessible
check_qbittorrent_accessible() {
    if curl -s -f --max-time 5 "${QBITTORRENT_URL}/api/v2/app/version" > /dev/null 2>&1; then
        return 0
    fi
    
    if docker exec qbittorrent curl -s -f --max-time 5 "http://localhost:8080/api/v2/app/version" > /dev/null 2>&1; then
        QBITTORRENT_USE_CONTAINER=true
        return 0
    fi
    
    if docker exec nordvpn curl -s -f --max-time 5 "http://localhost:8080/api/v2/app/version" > /dev/null 2>&1; then
        QBITTORRENT_USE_CONTAINER=true
        QBITTORRENT_CONTAINER="nordvpn"
        return 0
    fi
    
    return 1
}

# Login to qbittorrent API
qbittorrent_login() {
    local login_url="${QBITTORRENT_URL}/api/v2/auth/login"
    local login_data="username=${QBITTORRENT_USER}&password=${QBITTORRENT_PASS}"
    
    if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
        local response=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -c /tmp/qbittorrent_cookies.txt \
            -X POST \
            "http://localhost:8080/api/v2/auth/login" \
            -d "$login_data" \
            --max-time 10)
    else
        local response=$(curl -s -c /tmp/qbittorrent_cookies.txt \
            -X POST \
            "$login_url" \
            -d "$login_data" \
            --max-time 10)
    fi
    
    [ "$response" = "Ok." ]
}

# Restart containers
restart_containers() {
    log_warn "Restarting qbittorrent and VPN containers..."
    
    # Restart VPN first (qbittorrent depends on it)
    log_info "Restarting VPN container first..."
    if ! docker restart nordvpn 2>&1 | tee -a "$LOG_FILE"; then
        log_error "Failed to restart VPN container"
        return 1
    fi
    
    # Wait for VPN to be ready
    log_info "Waiting for VPN container to be ready..."
    sleep 10
    
    # Restart qbittorrent
    log_info "Restarting qbittorrent container..."
    if ! docker restart qbittorrent 2>&1 | tee -a "$LOG_FILE"; then
        log_error "Failed to restart qbittorrent container"
        return 1
    fi
    
    # Wait for qbittorrent to start
    log_info "Waiting for qbittorrent to start..."
    sleep 15
    
    # Verify containers are running
    if ! docker ps | grep -q qbittorrent; then
        log_error "qbittorrent container is not running after restart"
        return 1
    fi
    
    if ! docker ps | grep -q nordvpn; then
        log_error "VPN container is not running after restart"
        return 1
    fi
    
    log_info "Containers restarted successfully and are running"
    return 0
}

# Main health check - simplified
main_health_check() {
    log_info "=== Starting qBittorrent Health Check ==="
    
    # Check if qbittorrent is accessible
    if ! check_qbittorrent_accessible; then
        log_error "qBittorrent is not accessible"
        exit 1
    fi
    
    # Login to API
    if ! qbittorrent_login; then
        log_error "Failed to login to qBittorrent API"
        exit 1
    fi
    
    # Get all torrents
    local all_torrents=$(run_api_call "/api/v2/torrents/info?filter=all")
    
    if [ -z "$all_torrents" ] || [ "$all_torrents" = "[]" ]; then
        log_info "No torrents found - qBittorrent is ready"
        return 0
    fi
    
    # Count torrents by state and check download speeds
    local downloading_count=0
    local queued_count=0
    local error_count=0
    local stalled_count=0  # Torrents that should be downloading but have 0 speed
    
    # Extract all torrent hashes
    local torrent_hashes=$(echo "$all_torrents" | grep -o '"hash":"[^"]*"' | sed 's/"hash":"\([^"]*\)"/\1/')
    
    for hash in $torrent_hashes; do
        if [ -z "$hash" ]; then
            continue
        fi
        
        # Get torrent state and download speed
        local torrent_info=$(run_api_call "/api/v2/torrents/info?hashes=${hash}")
        local state=$(echo "$torrent_info" | grep -o '"state":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
        
        # Get download speed from properties
        local properties=$(run_api_call "/api/v2/torrents/properties?hash=${hash}")
        local dl_speed=$(echo "$properties" | grep -o '"dl_speed":[0-9]*' | head -1 | cut -d':' -f2 || echo "0")
        
        case "$state" in
            downloading|metaDL|checkingDL)
                downloading_count=$((downloading_count + 1))
                # If download speed is 0, it's stalled
                if [ "${dl_speed:-0}" -eq 0 ]; then
                    stalled_count=$((stalled_count + 1))
                fi
                ;;
            queuedDL|queuedUP)
                queued_count=$((queued_count + 1))
                ;;
            error|missingFiles)
                error_count=$((error_count + 1))
                ;;
        esac
    done
    
    log_info "Torrent status - Downloading: $downloading_count (Stalled: $stalled_count), Queued: $queued_count, Errors: $error_count"
    
    # If anything is actually downloading (has speed > 0), qBittorrent is working
    local active_downloads=$((downloading_count - stalled_count))
    if [ $active_downloads -gt 0 ]; then
        log_info "qBittorrent is working - $active_downloads torrent(s) are actively downloading"
        return 0
    fi
    
    # If all downloading torrents are stalled (speed = 0), qBittorrent is stuck
    if [ $downloading_count -gt 0 ] && [ $stalled_count -eq $downloading_count ]; then
        log_error "All $downloading_count downloading torrent(s) are stalled (0 bytes/s)"
        log_error "qBittorrent appears to be stuck - restarting containers..."
        restart_containers
        return 1
    fi
    
    # If nothing is downloading but there are queued torrents, check if they're stuck
    if [ $queued_count -gt 0 ]; then
        log_warn "Found $queued_count queued torrent(s) but nothing is downloading"
        log_warn "This might indicate qBittorrent is stuck"
        log_warn "Restarting containers..."
        restart_containers
        return 1
    fi
    
    # No active downloads and no queued torrents - normal state
    log_info "No active downloads - qBittorrent is ready"
    return 0
}

# Main execution
main() {
    check_lock
    main_health_check
}

main "$@"
