#!/bin/bash

# qBittorrent Download Health Check Script
# Tests downloading a trusted torrent (Ubuntu) to verify qbittorrent is working
# If download fails, restarts qbittorrent and VPN containers

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for _env in "$SCRIPT_DIR/.env" "/home/fleur/media-server/monitoring/.env" "/home/fred/ServerMisc/.env" "/home/fleur/ServerMisc/.env"; do
    [[ -f "$_env" && -r "$_env" ]] || continue
    while IFS= read -r _line || [[ -n "$_line" ]]; do
        [[ -z "$_line" || "$_line" == \#* || "$_line" != *=* ]] && continue
        _k="${_line%%=*}"; _v="${_line#*=}"
        _v="${_v%\"}"; _v="${_v#\"}"; _v="${_v%\'}"; _v="${_v#\'}"
        [[ -z "${!_k+x}" ]] && export "$_k=$_v"
    done < "$_env"
done

# Configuration
QBITTORRENT_HOST="localhost"
QBITTORRENT_PORT="8080"
QBITTORRENT_URL="http://${QBITTORRENT_HOST}:${QBITTORRENT_PORT}"
QBITTORRENT_USER="${QBITTORRENT_USER:-${QBIT_USER:-fred}}"
QBITTORRENT_PASS="${QBITTORRENT_PASS:-${QBIT_PASSWORD:?set QBITTORRENT_PASS or QBIT_PASSWORD in .env}}"
QBITTORRENT_USE_CONTAINER=false
QBITTORRENT_CONTAINER="qbittorrent"

# Configuration: Set to false to add a test torrent, true to check existing downloads
# Default to true since adding test torrents is unreliable with VPN container setup
CHECK_EXISTING_DOWNLOADS="${CHECK_EXISTING_DOWNLOADS:-true}"

# Test torrent URL - using Ubuntu Server (usually more reliable than Desktop)
# This is a well-seeded official Ubuntu torrent that should always work
UBUNTU_SERVER_TORRENT_URL="https://releases.ubuntu.com/22.04.3/ubuntu-22.04.3-live-server-amd64.iso.torrent"

# Alternative torrents (will be used if UBUNTU_SERVER_TORRENT_URL doesn't work)
DEBIAN_TORRENT_URL="https://cdimage.debian.org/debian-cd/current/amd64/bt-cd/debian-12.7.0-amd64-netinst.iso.torrent"
UBUNTU_TORRENT_URL="https://releases.ubuntu.com/22.04.3/ubuntu-22.04.3-desktop-amd64.iso.torrent"

# Alternative: Ubuntu Server (usually more reliable than Desktop)
# UBUNTU_SERVER_TORRENT_URL="https://releases.ubuntu.com/22.04.3/ubuntu-22.04.3-live-server-amd64.iso.torrent"

# Alternative: Use a real magnet link (get from https://ubuntu.com/download/desktop)
# Format: magnet:?xt=urn:btih:REAL_HASH&dn=ubuntu-22.04.3-desktop-amd64.iso&tr=http%3A%2F%2Ftorrent.ubuntu.com%3A6969%2Fannounce
# UBUNTU_MAGNET="magnet:?xt=urn:btih:REAL_HASH_HERE&dn=ubuntu-22.04.3-desktop-amd64.iso&tr=http%3A%2F%2Ftorrent.ubuntu.com%3A6969%2Fannounce"

# Alternative: Use a small test file torrent URL (if magnet doesn't work)
# UBUNTU_TORRENT_URL="https://releases.ubuntu.com/22.04.3/ubuntu-22.04.3-desktop-amd64.iso.torrent"

# Alternative: Use torrent URL (if magnet doesn't work)
# UBUNTU_TORRENT_URL="https://releases.ubuntu.com/22.04.3/ubuntu-22.04.3-desktop-amd64.iso.torrent"

TEST_TORRENT_NAME="ubuntu-test"
TEST_DOWNLOAD_DIR="/mnt/media/downloads/test"

# Timeouts and thresholds
MAX_WAIT_TIME=300          # Maximum time to wait for download to start (5 minutes)
PROGRESS_CHECK_INTERVAL=30 # Check progress every 30 seconds
MIN_DOWNLOAD_SPEED=1000    # Minimum download speed in bytes/sec (1KB/s) to consider it working
MIN_PROGRESS_PERCENT=1     # Minimum progress percentage to consider it working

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
    # Remove lock file
    rm -f "$LOCK_FILE" 2>/dev/null
    # Remove test torrent if it exists
    if [ -n "${TEST_TORRENT_HASH:-}" ]; then
        log_info "Cleaning up test torrent..."
        remove_torrent "$TEST_TORRENT_HASH" 2>/dev/null || true
    fi
}

trap cleanup EXIT INT TERM

# Check if another instance is running
check_lock() {
    if [ -f "$LOCK_FILE" ]; then
        local lock_age=$(($(date +%s) - $(stat -c %Y "$LOCK_FILE" 2>/dev/null || echo 0)))
        local lock_pid=$(cat "$LOCK_FILE" 2>/dev/null | tr -d '\n\r ' || echo "")
        
        # Always check if the process is still running first
        if [ -n "$lock_pid" ] && [ "$lock_pid" -gt 0 ] 2>/dev/null; then
            if ! ps -p "$lock_pid" > /dev/null 2>&1; then
                # Process doesn't exist - stale lock file, remove it
                log_warn "Removing stale lock file (process $lock_pid not running, age: ${lock_age}s)"
                rm -f "$LOCK_FILE"
            elif [ $lock_age -lt 600 ]; then
                # Process exists and lock is recent - another instance is running
                log_warn "Another health check is already running (PID: $lock_pid, age: ${lock_age}s)"
                exit 0
            else
                # Process exists but lock is old - might be stuck, remove lock anyway
                log_warn "Lock file exists but process $lock_pid may be stale (age: ${lock_age}s)"
                log_warn "Removing old lock file..."
                rm -f "$LOCK_FILE"
            fi
        else
            # Invalid or empty PID in lock file - remove it
            log_warn "Removing invalid lock file (invalid PID: '$lock_pid', age: ${lock_age}s)"
            rm -f "$LOCK_FILE"
        fi
    fi
    echo $$ > "$LOCK_FILE"
}

# Helper function to run curl commands (either from host or container)
run_curl() {
    local method="$1"
    local url="$2"
    local data="$3"
    local file_upload="$4"
    
    if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
        # Run curl from inside the container
        if [ -n "$file_upload" ]; then
            # For file uploads, we need to copy file to container first
            local temp_file="/tmp/curl_upload_$$"
            echo "$file_upload" > "$temp_file"
            docker cp "$temp_file" "${QBITTORRENT_CONTAINER}:/tmp/upload_file" 2>/dev/null
            docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
                -X "$method" \
                -F "torrents=@/tmp/upload_file" \
                -F "$data" \
                "$url" \
                --max-time 10
            rm -f "$temp_file"
        else
            docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
                -X "$method" \
                -d "$data" \
                "$url" \
                --max-time 10
        fi
    else
        # Run curl from host
        if [ -n "$file_upload" ]; then
            curl -s -b /tmp/qbittorrent_cookies.txt \
                -X "$method" \
                -F "$file_upload" \
                -F "$data" \
                "$url" \
                --max-time 10
        else
            curl -s -b /tmp/qbittorrent_cookies.txt \
                -X "$method" \
                -d "$data" \
                "$url" \
                --max-time 10
        fi
    fi
}

# Login to qbittorrent API
qbittorrent_login() {
    local login_url="${QBITTORRENT_URL}/api/v2/auth/login"
    local login_data="username=${QBITTORRENT_USER}&password=${QBITTORRENT_PASS}"
    
    if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
        # Need to set up cookies in container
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
    
    if [ "$response" = "Ok." ]; then
        return 0
    else
        log_error "Failed to login to qbittorrent: $response"
        return 1
    fi
}

# Check if qbittorrent is accessible
check_qbittorrent_accessible() {
    # Try from host first
    if curl -s -f --max-time 5 "${QBITTORRENT_URL}/api/v2/app/version" > /dev/null 2>&1; then
        return 0
    fi
    
    # If that fails, try from inside the qbittorrent container
    log_info "Trying to access qBittorrent from inside container..."
    if docker exec qbittorrent curl -s -f --max-time 5 "http://localhost:8080/api/v2/app/version" > /dev/null 2>&1; then
        log_info "qBittorrent is accessible from inside container"
        # Update URL to use container exec for API calls
        QBITTORRENT_USE_CONTAINER=true
        return 0
    fi
    
    # If that also fails, try from VPN container (since qbittorrent shares its network)
    if docker exec nordvpn curl -s -f --max-time 5 "http://localhost:8080/api/v2/app/version" > /dev/null 2>&1; then
        log_info "qBittorrent is accessible from VPN container"
        QBITTORRENT_USE_CONTAINER=true
        QBITTORRENT_CONTAINER="nordvpn"
        return 0
    fi
    
    log_error "qBittorrent is not accessible at ${QBITTORRENT_URL} (tried host, qbittorrent container, and VPN container)"
    return 1
}

# Add torrent via magnet link, URL, or torrent file
add_torrent() {
    local torrent_source="$1"
    local save_path="$2"
    
    log_info "Adding test torrent from: $torrent_source"
    
    # If it's a URL (including .torrent URLs), pass it directly to qBittorrent
    # qBittorrent can download .torrent files from URLs automatically
    if echo "$torrent_source" | grep -qE "^(http|https|magnet):"; then
        log_info "Adding torrent via URL (qBittorrent will download it)..."
        local api_url="${QBITTORRENT_URL}/api/v2/torrents/add"
        
        if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
            local response=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
                -X POST \
                "http://localhost:8080/api/v2/torrents/add" \
                -d "urls=${torrent_source}" \
                -d "savepath=${save_path}" \
                -d "category=test" \
                --max-time 30)
        else
            local response=$(curl -s -b /tmp/qbittorrent_cookies.txt \
                -X POST \
                "$api_url" \
                -d "urls=${torrent_source}" \
                -d "savepath=${save_path}" \
                -d "category=test" \
                --max-time 30)
        fi
        
        log_info "API response: ${response:-empty}"
    else
        # Use magnet link or direct URL
        local api_url="${QBITTORRENT_URL}/api/v2/torrents/add"
        
        if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
            log_info "Adding torrent via API from container..."
            # qBittorrent API can accept URLs (including .torrent URLs) directly
            # It will download the .torrent file automatically
            local response=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
                -X POST \
                "http://localhost:8080/api/v2/torrents/add" \
                -d "urls=${torrent_source}" \
                -d "savepath=${save_path}" \
                -d "category=test" \
                --max-time 10)
        else
            log_info "Adding torrent via API from host..."
            local response=$(curl -s -b /tmp/qbittorrent_cookies.txt \
                -X POST \
                "$api_url" \
                -d "urls=${torrent_source}" \
                -d "savepath=${save_path}" \
                -d "category=test" \
                --max-time 10)
        fi
        
        log_info "API response: ${response:-empty}"
    fi
    
    if [ -z "$response" ] || [ "$response" = "Ok." ]; then
        log_info "Torrent add request accepted by API"
        # Note: "Ok." doesn't guarantee the torrent was actually added
        # It just means the API accepted the request
        # The torrent might fail to download the .torrent file or parse it
        return 0
    else
        log_error "Failed to add torrent: $response"
        return 1
    fi
}

# Get torrent hash by name
get_torrent_hash() {
    local torrent_name="$1"
    local api_url="${QBITTORRENT_URL}/api/v2/torrents/info?filter=all"
    
    if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
        local response=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
            "http://localhost:8080/api/v2/torrents/info?filter=all" \
            --max-time 10)
    else
        local response=$(curl -s -b /tmp/qbittorrent_cookies.txt \
            "$api_url" \
            --max-time 10)
    fi
    
    # Parse JSON to find torrent hash (using basic grep/sed since jq might not be available)
    echo "$response" | grep -o "\"hash\":\"[^\"]*\"" | head -1 | sed 's/"hash":"\([^"]*\)"/\1/' || echo ""
}

# Get torrent info
get_torrent_info() {
    local hash="$1"
    local api_url="${QBITTORRENT_URL}/api/v2/torrents/info?hashes=${hash}"
    
    if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
        docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
            "http://localhost:8080/api/v2/torrents/info?hashes=${hash}" \
            --max-time 10
    else
        curl -s -b /tmp/qbittorrent_cookies.txt \
            "$api_url" \
            --max-time 10
    fi
}

# Get torrent properties (includes download speed)
get_torrent_properties() {
    local hash="$1"
    local api_url="${QBITTORRENT_URL}/api/v2/torrents/properties?hash=${hash}"
    
    if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
        docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
            "http://localhost:8080/api/v2/torrents/properties?hash=${hash}" \
            --max-time 10
    else
        curl -s -b /tmp/qbittorrent_cookies.txt \
            "$api_url" \
            --max-time 10
    fi
}

# Remove torrent
remove_torrent() {
    local hash="$1"
    local api_url="${QBITTORRENT_URL}/api/v2/torrents/delete"
    
    if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
        docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
            -X POST \
            "http://localhost:8080/api/v2/torrents/delete" \
            -d "hashes=${hash}&deleteFiles=true" \
            --max-time 10 > /dev/null
    else
        curl -s -b /tmp/qbittorrent_cookies.txt \
            -X POST \
            "$api_url" \
            -d "hashes=${hash}&deleteFiles=true" \
            --max-time 10 > /dev/null
    fi
}

# Check if download is making progress
check_download_progress() {
    local hash="$1"
    local initial_progress="${2:-0}"
    
    # Get current torrent info
    local torrent_info=$(get_torrent_info "$hash")
    if [ -z "$torrent_info" ]; then
        log_error "Could not get torrent info"
        return 1
    fi
    
    # Extract progress (percentage) - basic parsing
    local progress=$(echo "$torrent_info" | grep -o '"progress":[0-9.]*' | head -1 | cut -d':' -f2 || echo "0")
    local state=$(echo "$torrent_info" | grep -o '"state":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
    
    # Get download speed from properties
    local properties=$(get_torrent_properties "$hash")
    local dl_speed=$(echo "$properties" | grep -o '"dl_speed":[0-9]*' | head -1 | cut -d':' -f2 || echo "0")
    
    log_info "Torrent state: $state, Progress: ${progress}%, Download speed: ${dl_speed} bytes/s"
    
    # Check if download is working
    if [ "$state" = "downloading" ] || [ "$state" = "metaDL" ]; then
        # Check if progress increased or download speed is above threshold
        local progress_float=$(echo "$progress" | cut -d'.' -f1)
        local initial_float=$(echo "$initial_progress" | cut -d'.' -f1)
        
        if [ "$progress_float" -gt "$initial_float" ] || [ "$dl_speed" -gt "$MIN_DOWNLOAD_SPEED" ]; then
            log_info "Download is making progress!"
            return 0
        fi
    elif [ "$state" = "completed" ] || [ "$state" = "uploading" ]; then
        log_info "Download completed successfully!"
        return 0
    elif [ "$state" = "error" ] || [ "$state" = "missingFiles" ]; then
        log_error "Torrent is in error state: $state"
        return 1
    fi
    
    return 1
}

# Check existing active downloads instead of adding a test torrent
check_existing_downloads() {
    log_info "Checking for active downloads in qBittorrent..."
    
    # Get all torrents in various states
    local all_torrents=""
    local downloading_torrents=""
    if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
        all_torrents=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
            "http://localhost:8080/api/v2/torrents/info?filter=all" \
            --max-time 10)
        downloading_torrents=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
            "http://localhost:8080/api/v2/torrents/info?filter=downloading" \
            --max-time 10)
    else
        all_torrents=$(curl -s -b /tmp/qbittorrent_cookies.txt \
            "${QBITTORRENT_URL}/api/v2/torrents/info?filter=all" \
            --max-time 10)
        downloading_torrents=$(curl -s -b /tmp/qbittorrent_cookies.txt \
            "${QBITTORRENT_URL}/api/v2/torrents/info?filter=downloading" \
            --max-time 10)
    fi
    
    # Check if there are any actually downloading (not just queued)
    local actually_downloading=""
    if [ -n "$downloading_torrents" ] && [ "$downloading_torrents" != "[]" ]; then
        # Filter out queued torrents - only get ones actually downloading
        local dl_hashes=$(echo "$downloading_torrents" | grep -o '"hash":"[^"]*"' | sed 's/"hash":"\([^"]*\)"/\1/')
        for hash in $dl_hashes; do
            if [ -z "$hash" ]; then
                continue
            fi
            local torrent_info=$(get_torrent_info "$hash")
            local state=$(echo "$torrent_info" | grep -o '"state":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
            # Only count as "actually downloading" if state is downloading, metaDL, or checkingDL
            if [ "$state" = "downloading" ] || [ "$state" = "metaDL" ] || [ "$state" = "checkingDL" ]; then
                actually_downloading="$hash"
                break
            fi
        done
    fi
    
    # If no torrents are actually downloading, check if there are queued ones
    if [ -z "$actually_downloading" ]; then
        if [ -z "$all_torrents" ] || [ "$all_torrents" = "[]" ]; then
            log_info "No torrents found in qBittorrent."
            log_info "This is normal if there are no downloads queued."
            log_info "qBittorrent appears to be working (API accessible, no errors)."
            log_info "Health check passed - qBittorrent is ready for downloads."
            return 0
        fi
        
        # Check if there are queued torrents
        local queued_torrents=$(echo "$all_torrents" | grep -o '"state":"queuedDL"' | wc -l || echo "0")
        if [ "$queued_torrents" -gt 0 ]; then
            log_warn "Found $queued_torrents queued torrent(s) but none are actually downloading."
            log_warn "This might indicate qBittorrent is stuck - torrents are queued but not starting."
            log_warn "Will monitor to see if queue progresses..."
            # Continue to monitoring section to check if queue is progressing
        else
            log_info "No active or queued downloads found."
            log_info "qBittorrent appears to be working (API accessible, no errors)."
            log_info "Health check passed - qBittorrent is ready for downloads."
            return 0
        fi
    fi
    
    # Get torrent hashes - prefer actually downloading, fallback to queued
    local torrent_hashes=""
    local hash_count=0
    
    if [ -n "$actually_downloading" ]; then
        # Use the actually downloading torrent
        torrent_hashes="$actually_downloading"
        hash_count=1
        log_info "Found torrent actually downloading. Monitoring progress..."
    else
        # Fall back to queued torrents to monitor if queue progresses
        torrent_hashes=$(echo "$downloading_torrents" | grep -o '"hash":"[^"]*"' | sed 's/"hash":"\([^"]*\)"/\1/' | head -1)
        hash_count=1
        log_warn "No torrents actually downloading, but found queued torrents."
        log_warn "Monitoring to see if queue progresses (torrents should start downloading)..."
    fi
    
    if [ -z "$torrent_hashes" ]; then
        log_error "Could not get torrent hash from active downloads"
        return 1
    fi
    
    # Monitor the first torrent
    local first_hash=$(echo "$torrent_hashes" | head -1)
    
    local torrent_info=$(get_torrent_info "$first_hash")
    local torrent_name=$(echo "$torrent_info" | grep -o '"name":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
    log_info "Monitoring torrent: $torrent_name"
    
    # Get initial progress
    local initial_progress=$(echo "$torrent_info" | grep -o '"progress":[0-9.]*' | head -1 | cut -d':' -f2 || echo "0")
    local initial_properties=$(get_torrent_properties "$first_hash")
    local initial_dl_speed=$(echo "$initial_properties" | grep -o '"dl_speed":[0-9]*' | head -1 | cut -d':' -f2 || echo "0")
    
    log_info "Initial state - Progress: ${initial_progress}%, Download speed: ${initial_dl_speed} bytes/s"
    
    # Monitor for progress
    local start_time=$(date +%s)
    local last_progress="$initial_progress"
    local checks_without_progress=0
    local max_checks_without_progress=6  # 3 minutes without progress = failure
    
    for i in {1..20}; do
        sleep $PROGRESS_CHECK_INTERVAL
        
        local current_info=$(get_torrent_info "$first_hash")
        local current_state=$(echo "$current_info" | grep -o '"state":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
        local current_progress=$(echo "$current_info" | grep -o '"progress":[0-9.]*' | head -1 | cut -d':' -f2 || echo "0")
        local current_properties=$(get_torrent_properties "$first_hash")
        local current_dl_speed=$(echo "$current_properties" | grep -o '"dl_speed":[0-9]*' | head -1 | cut -d':' -f2 || echo "0")
        
        log_info "Check $i - State: $current_state, Progress: ${current_progress}%, Speed: ${current_dl_speed} bytes/s"
        
        # Check if download is making progress
        local progress_float=$(echo "$current_progress" | cut -d'.' -f1)
        local last_float=$(echo "$last_progress" | cut -d'.' -f1)
        
        if [ "$progress_float" -gt "$last_float" ] || [ "$current_dl_speed" -gt "$MIN_DOWNLOAD_SPEED" ]; then
            log_info "Download is making progress! qBittorrent is working correctly."
            return 0
        fi
        
        # Check if completed
        if [ "$current_state" = "completed" ] || [ "$current_state" = "uploading" ]; then
            log_info "Download completed - qBittorrent is working correctly."
            return 0
        fi
        
        # Metadata download (metaDL) is a valid state - torrent is working, just downloading metadata
        # Don't count this as "no progress" - it's normal and expected
        if [ "$current_state" = "metaDL" ]; then
            log_info "Torrent is downloading metadata - this is normal and expected."
            log_info "qBittorrent is working correctly (downloading metadata from trackers)."
            # Reset progress counter since metadata download is valid activity
            checks_without_progress=0
            # Continue monitoring but don't count this as stuck
            last_progress="$current_progress"
            continue
        fi
        
        # Checking/resuming states are also valid - torrent is working
        if [ "$current_state" = "checkingDL" ] || [ "$current_state" = "checkingResumeData" ] || [ "$current_state" = "allocating" ]; then
            log_info "Torrent is in $current_state state - this is normal (preparing to download)."
            checks_without_progress=0
            last_progress="$current_progress"
            continue
        fi
        
        # Check if in error state
        if [ "$current_state" = "error" ] || [ "$current_state" = "missingFiles" ]; then
            log_warn "Torrent is in error state, but this might be torrent-specific."
            log_warn "Checking other active downloads..."
            # Try next torrent if available
            local next_hash=$(echo "$torrent_hashes" | sed -n '2p')
            if [ -n "$next_hash" ]; then
                first_hash="$next_hash"
                torrent_info=$(get_torrent_info "$first_hash")
                torrent_name=$(echo "$torrent_info" | grep -o '"name":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
                log_info "Switching to monitor: $torrent_name"
                last_progress="0"
                checks_without_progress=0
                continue
            fi
        fi
        
        # Track progress
        if [ "$current_progress" = "$last_progress" ]; then
            checks_without_progress=$((checks_without_progress + 1))
        else
            checks_without_progress=0
            last_progress="$current_progress"
        fi
        
        # Calculate elapsed time
        local current_time=$(date +%s)
        local elapsed=$((current_time - start_time))
        
        # If no progress after multiple checks and torrent is in a downloading state (not metaDL), restart
        # metaDL is excluded because metadata download can take time and is valid activity
        if [ $checks_without_progress -ge $max_checks_without_progress ]; then
            if [ "$current_state" = "downloading" ]; then
                log_error "Active downloads are not making progress after ${max_checks_without_progress} checks (${elapsed}s)."
                log_error "State: $current_state, Progress: ${current_progress}%, Speed: ${current_dl_speed} bytes/s"
                log_error "qBittorrent appears to be stuck. Restarting containers..."
                restart_containers
                return 1
            elif [ "$current_state" = "queuedDL" ]; then
                # If torrent is still queued after multiple checks, it might be stuck
                # Check if there are other torrents actually downloading
                local other_downloading=""
                if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
                    other_downloading=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
                        "http://localhost:8080/api/v2/torrents/info?filter=downloading" \
                        --max-time 10)
                else
                    other_downloading=$(curl -s -b /tmp/qbittorrent_cookies.txt \
                        "${QBITTORRENT_URL}/api/v2/torrents/info?filter=downloading" \
                        --max-time 10)
                fi
                
                # Check if any torrent is actually downloading (not queued)
                local has_actual_download=false
                if [ -n "$other_downloading" ] && [ "$other_downloading" != "[]" ]; then
                    local other_hashes=$(echo "$other_downloading" | grep -o '"hash":"[^"]*"' | sed 's/"hash":"\([^"]*\)"/\1/')
                    for other_hash in $other_hashes; do
                        if [ "$other_hash" = "$first_hash" ]; then
                            continue
                        fi
                        local other_info=$(get_torrent_info "$other_hash")
                        local other_state=$(echo "$other_info" | grep -o '"state":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
                        if [ "$other_state" = "downloading" ] || [ "$other_state" = "metaDL" ]; then
                            has_actual_download=true
                            break
                        fi
                    done
                fi
                
                if [ "$has_actual_download" = "true" ]; then
                    log_info "Torrent is queued, but other torrents are downloading - this is normal."
                    log_info "qBittorrent is working correctly, this torrent is just waiting in queue."
                    return 0
                else
                    log_error "Torrent is queued but NO torrents are actually downloading after ${max_checks_without_progress} checks."
                    log_error "qBittorrent appears to be stuck - torrents are queued but not starting."
                    log_error "Restarting containers..."
                    restart_containers
                    return 1
                fi
            elif [ "$current_state" = "pausedDL" ]; then
                log_warn "Download is paused - this is normal if manually paused."
                log_info "qBittorrent is working, download is just paused."
                return 0
            fi
        fi
        
        # If we've been monitoring for too long (over 5 minutes) and torrent is still queued, check if anything is downloading
        if [ $elapsed -gt 300 ] && [ "$current_state" = "queuedDL" ]; then
            # Check if any torrent is actually downloading
            local any_downloading=""
            if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
                any_downloading=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
                    "http://localhost:8080/api/v2/torrents/info?filter=downloading" \
                    --max-time 10)
            else
                any_downloading=$(curl -s -b /tmp/qbittorrent_cookies.txt \
                    "${QBITTORRENT_URL}/api/v2/torrents/info?filter=downloading" \
                    --max-time 10)
            fi
            
            local has_download=false
            if [ -n "$any_downloading" ] && [ "$any_downloading" != "[]" ]; then
                local any_hashes=$(echo "$any_downloading" | grep -o '"hash":"[^"]*"' | sed 's/"hash":"\([^"]*\)"/\1/')
                for any_hash in $any_hashes; do
                    local any_info=$(get_torrent_info "$any_hash")
                    local any_state=$(echo "$any_info" | grep -o '"state":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
                    if [ "$any_state" = "downloading" ] || [ "$any_state" = "metaDL" ]; then
                        has_download=true
                        break
                    fi
                done
            fi
            
            if [ "$has_download" = "true" ]; then
                log_info "Torrent has been queued for ${elapsed}s, but other torrents are downloading."
                log_info "qBittorrent is working correctly, this torrent is just waiting in queue."
                return 0
            else
                log_error "Torrent has been queued for ${elapsed}s and NO torrents are actually downloading."
                log_error "qBittorrent appears to be stuck - restarting containers..."
                restart_containers
                return 1
            fi
        fi
    done
    
    log_warn "Monitoring completed. Downloads may still be active but slow."
    return 0
}

# Restart containers
restart_containers() {
    log_warn "Restarting qbittorrent and VPN containers..."
    
    # Try docker-compose first, then docker directly
    if command -v docker-compose &> /dev/null; then
        cd /home/fleur/media-server 2>/dev/null || cd ~
        if [ -f "docker-compose.yml" ] || [ -f "compose.yml" ]; then
            docker-compose restart qbittorrent vpn 2>&1 | tee -a "$LOG_FILE"
            return $?
        fi
    fi
    
    # Fallback to direct docker commands
    if docker restart qbittorrent nordvpn 2>&1 | tee -a "$LOG_FILE"; then
        log_info "Containers restarted successfully"
        return 0
    else
        log_error "Failed to restart containers"
        return 1
    fi
}

# Main health check function
main_health_check() {
    log_info "=== Starting qBittorrent Health Check ==="
    
    # Check if qbittorrent is accessible
    if ! check_qbittorrent_accessible; then
        log_error "qBittorrent is not accessible. This might be a temporary issue."
        log_error "Not restarting containers - please check manually if the issue persists."
        exit 1
    fi
    
    # Login to API
    if ! qbittorrent_login; then
        log_error "Failed to login to qBittorrent API. Check credentials."
        log_error "Not restarting containers - please check credentials manually."
        exit 1
    fi
    
    # Check if we should monitor existing downloads instead of adding a test torrent
    # Default to false - will add test torrent
    if [ "${CHECK_EXISTING_DOWNLOADS:-false}" = "true" ]; then
        log_info "Checking existing active downloads instead of adding test torrent..."
        check_existing_downloads
        return $?
    fi
    
    # Otherwise, try to add a test torrent (only if explicitly disabled CHECK_EXISTING_DOWNLOADS)
    log_info "Attempting to add test torrent..."
    mkdir -p "$TEST_DOWNLOAD_DIR" 2>/dev/null || true
    
    # Add test torrent (prefer Ubuntu Server, then Debian, then Ubuntu Desktop)
    local torrent_source=""
    if [ -n "${UBUNTU_SERVER_TORRENT_URL:-}" ]; then
        torrent_source="$UBUNTU_SERVER_TORRENT_URL"
        log_info "Using Ubuntu Server torrent URL for test torrent"
    elif [ -n "${DEBIAN_TORRENT_URL:-}" ]; then
        torrent_source="$DEBIAN_TORRENT_URL"
        log_info "Using Debian torrent URL for test torrent"
    elif [ -n "${UBUNTU_TORRENT_URL:-}" ]; then
        torrent_source="$UBUNTU_TORRENT_URL"
        log_info "Using Ubuntu Desktop torrent URL for test torrent"
    elif [ -n "${UBUNTU_MAGNET:-}" ]; then
        torrent_source="$UBUNTU_MAGNET"
        log_info "Using magnet link for test torrent"
    else
        log_error "No torrent source configured. Please set UBUNTU_SERVER_TORRENT_URL, DEBIAN_TORRENT_URL, UBUNTU_TORRENT_URL, or UBUNTU_MAGNET"
        exit 1
    fi
    
    if ! add_torrent "$torrent_source" "$TEST_DOWNLOAD_DIR"; then
        log_error "Failed to add test torrent. This might be due to an invalid magnet link or API issue."
        log_error "Please check the magnet link or torrent URL is valid."
        log_error "Skipping download test - not restarting containers."
        exit 1
    fi
    
    # Wait a bit for torrent to be added and processed
    # Give it time to download metadata and connect to trackers
    log_info "Waiting for torrent to be processed and connect to trackers..."
    log_info "This may take 30-60 seconds..."
    sleep 30
    
    # Get torrent hash - wait a bit and try multiple times
    TEST_TORRENT_HASH=""
    for i in {1..10}; do
        sleep 3
        # Get all torrents including errored ones - try different filters
        local all_torrents=""
        local errored_torrents=""
        
        if [ "$QBITTORRENT_USE_CONTAINER" = "true" ]; then
            # Get all torrents (including errored)
            all_torrents=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
                "http://localhost:8080/api/v2/torrents/info?filter=all" \
                --max-time 10)
            # Also check errored torrents specifically
            errored_torrents=$(docker exec "${QBITTORRENT_CONTAINER}" curl -s -b /tmp/qbittorrent_cookies.txt \
                "http://localhost:8080/api/v2/torrents/info?filter=errored" \
                --max-time 10)
        else
            all_torrents=$(curl -s -b /tmp/qbittorrent_cookies.txt \
                "${QBITTORRENT_URL}/api/v2/torrents/info?filter=all" \
                --max-time 10)
            errored_torrents=$(curl -s -b /tmp/qbittorrent_cookies.txt \
                "${QBITTORRENT_URL}/api/v2/torrents/info?filter=errored" \
                --max-time 10)
        fi
        
        # Check errored torrents first - maybe our test torrent failed immediately
        if [ -n "$errored_torrents" ] && [ "$errored_torrents" != "[]" ]; then
            local errored_hashes=$(echo "$errored_torrents" | grep -o '"hash":"[^"]*"' | sed 's/"hash":"\([^"]*\)"/\1/')
            for hash in $errored_hashes; do
                if [ -z "$hash" ]; then
                    continue
                fi
                local error_info=$(get_torrent_info "$hash")
                local error_name=$(echo "$error_info" | grep -o '"name":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "")
                local error_category=$(echo "$error_info" | grep -o '"category":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "")
                
                # Check if it's our test torrent
                if echo "$error_name" | grep -qi "ubuntu\|debian" || [ "$error_category" = "test" ]; then
                    TEST_TORRENT_HASH="$hash"
                    log_warn "Found test torrent in ERROR state: $error_name"
                    break
                fi
            done
        fi
        
        # Debug: Check if we got any response
        if [ -z "$all_torrents" ] || [ "$all_torrents" = "[]" ]; then
            if [ -z "$TEST_TORRENT_HASH" ]; then
                log_info "No torrents found in list (attempt $i/10)"
                continue
            fi
        fi
        
        # Debug: Show all torrent names for troubleshooting (only first time)
        if [ $i -eq 1 ] && [ -z "$TEST_TORRENT_HASH" ]; then
            log_info "Checking for test torrent in existing torrents..."
            local all_names=$(echo "$all_torrents" | grep -o '"name":"[^"]*"' | sed 's/"name":"\([^"]*\)"/\1/' | head -5)
            if [ -n "$all_names" ]; then
                log_info "Existing torrents found: $(echo "$all_names" | tr '\n' ', ')"
            fi
        fi
        
        # If we already found it in errored torrents, skip the rest
        if [ -n "$TEST_TORRENT_HASH" ]; then
            break
        fi
        
        # Look for torrents with "ubuntu", "debian", or "test" in the name or in the test category
        # Extract all hashes and check their names
        local torrent_hashes=$(echo "$all_torrents" | grep -o '"hash":"[^"]*"' | sed 's/"hash":"\([^"]*\)"/\1/')
        
        # If no hashes found, try getting the most recent torrent (might be our test one)
        if [ -z "$torrent_hashes" ]; then
            if [ $i -lt 3 ]; then
                log_info "No torrent hashes found in response (attempt $i/10) - torrent may still be processing"
            fi
            continue
        fi
        
        # Check each torrent
        for hash in $torrent_hashes; do
            if [ -z "$hash" ]; then
                continue
            fi
            
            # Get torrent info to check name and category
            local torrent_info=$(get_torrent_info "$hash")
            if [ -z "$torrent_info" ]; then
                continue
            fi
            
            local torrent_name=$(echo "$torrent_info" | grep -o '"name":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "")
            local torrent_category=$(echo "$torrent_info" | grep -o '"category":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "")
            
            # Check if it's our test torrent (ubuntu, debian, or test in name or test category)
            # Also check if it was added recently (within last 2 minutes)
            if echo "$torrent_name" | grep -qi "ubuntu\|debian\|test" || [ "$torrent_category" = "test" ]; then
                TEST_TORRENT_HASH="$hash"
                log_info "Found test torrent: $torrent_name (category: $torrent_category, hash: ${hash:0:8}...)"
                break
            fi
        done
        
        # If still not found, try getting the most recently added torrent (might be our test one)
        if [ -z "$TEST_TORRENT_HASH" ] && [ -n "$torrent_hashes" ]; then
            # Get the first hash (usually most recent) and check if it was just added
            local first_hash=$(echo "$torrent_hashes" | head -1)
            if [ -n "$first_hash" ]; then
                local first_info=$(get_torrent_info "$first_hash")
                local first_name=$(echo "$first_info" | grep -o '"name":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "")
                local first_added=$(echo "$first_info" | grep -o '"added_on":[0-9]*' | head -1 | cut -d':' -f2 || echo "0")
                local current_time=$(date +%s)
                local time_diff=$((current_time - first_added))
                
                # If torrent was added in the last 2 minutes, assume it's our test torrent
                if [ $time_diff -lt 120 ] && [ $time_diff -gt 0 ]; then
                    TEST_TORRENT_HASH="$first_hash"
                    log_info "Found recently added torrent (likely our test): $first_name (added ${time_diff}s ago, hash: ${first_hash:0:8}...)"
                    break
                fi
            fi
        fi
        
        if [ -n "$TEST_TORRENT_HASH" ]; then
            break
        fi
        
        log_info "Waiting for torrent to appear... (attempt $i/10)"
    done
    
    if [ -z "$TEST_TORRENT_HASH" ]; then
        log_error "Could not find test torrent after adding."
        log_error "The torrent may have been added but is not visible yet, or it failed immediately."
        log_error "Not restarting containers - please check qBittorrent manually."
        exit 1
    fi
    
    # Check initial torrent state - wait a bit more if it's still in metadata download
    log_info "Checking initial torrent state..."
    local initial_info=$(get_torrent_info "$TEST_TORRENT_HASH")
    local initial_state=$(echo "$initial_info" | grep -o '"state":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
    log_info "Initial torrent state: $initial_state"
    
    # If it's still downloading metadata, wait a bit more
    if [ "$initial_state" = "metaDL" ]; then
        log_info "Torrent is downloading metadata, waiting a bit more..."
        sleep 20
        initial_info=$(get_torrent_info "$TEST_TORRENT_HASH")
        initial_state=$(echo "$initial_info" | grep -o '"state":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
        log_info "Torrent state after waiting: $initial_state"
    fi
    
    # If torrent is in error state, that's a different issue (invalid torrent, network, etc.)
    # Don't restart containers for this - just report and exit
    if [ "$initial_state" = "error" ] || [ "$initial_state" = "missingFiles" ]; then
        log_error "Torrent is in error state: $initial_state"
        log_error "This might be due to an invalid torrent, network issue, or tracker problem."
        log_error "Not restarting containers - this is not a qBittorrent download functionality issue."
        log_info "Removing failed test torrent..."
        remove_torrent "$TEST_TORRENT_HASH"
        TEST_TORRENT_HASH=""
        exit 1
    fi
    
    log_info "Test torrent hash: $TEST_TORRENT_HASH"
    
    # Wait for download to start and check progress
    local start_time=$(date +%s)
    local initial_progress="0"
    local last_progress="0"
    local checks_without_progress=0
    local max_checks_without_progress=6  # 3 minutes without progress = failure
    
    while true; do
        local current_time=$(date +%s)
        local elapsed=$((current_time - start_time))
        
        if [ $elapsed -gt $MAX_WAIT_TIME ]; then
            log_error "Download test timed out after ${MAX_WAIT_TIME}s"
            restart_containers
            exit 1
        fi
        
        # Check progress
        if check_download_progress "$TEST_TORRENT_HASH" "$initial_progress"; then
            log_info "Download test PASSED - qBittorrent is working correctly!"
            
            # Clean up test torrent
            log_info "Removing test torrent..."
            remove_torrent "$TEST_TORRENT_HASH"
            TEST_TORRENT_HASH=""
            
            exit 0
        else
            # Check current state
            local current_info=$(get_torrent_info "$TEST_TORRENT_HASH")
            local current_state=$(echo "$current_info" | grep -o '"state":"[^"]*"' | head -1 | cut -d'"' -f4 || echo "unknown")
            local current_progress=$(echo "$current_info" | grep -o '"progress":[0-9.]*' | head -1 | cut -d':' -f2 || echo "0")
            
            # If torrent goes into error state during monitoring, that's a different issue
            # Don't restart for this - just report and exit
            if [ "$current_state" = "error" ] || [ "$current_state" = "missingFiles" ]; then
                log_error "Torrent entered error state during monitoring: $current_state"
                log_error "This might be due to tracker issues, network problems, or invalid torrent."
                log_error "Not restarting containers - this is not a qBittorrent download functionality issue."
                log_info "Removing failed test torrent..."
                remove_torrent "$TEST_TORRENT_HASH"
                TEST_TORRENT_HASH=""
                exit 1
            fi
            
            # Only check for "not downloading" if torrent is in a valid state (not error)
            # Valid states that should be downloading: downloading, metaDL, queuedDL, etc.
            if [ "$current_state" != "downloading" ] && [ "$current_state" != "metaDL" ] && [ "$current_state" != "queuedDL" ] && [ "$current_state" != "checkingDL" ] && [ "$current_state" != "pausedDL" ]; then
                # If it's completed or uploading, that's fine
                if [ "$current_state" = "completed" ] || [ "$current_state" = "uploading" ] || [ "$current_state" = "queuedUP" ]; then
                    log_info "Torrent completed or uploading - test passed!"
                    remove_torrent "$TEST_TORRENT_HASH"
                    TEST_TORRENT_HASH=""
                    exit 0
                fi
                # Otherwise, it's in a state where it should be downloading but isn't
                log_warn "Torrent is in state '$current_state' but not downloading"
            fi
            
            # Check if we've had progress recently
            if [ "$current_progress" = "$last_progress" ]; then
                checks_without_progress=$((checks_without_progress + 1))
            else
                checks_without_progress=0
                last_progress="$current_progress"
            fi
            
            # Only restart if torrent is in a valid state but not making progress
            if [ $checks_without_progress -ge $max_checks_without_progress ]; then
                log_error "Download is not making progress after ${max_checks_without_progress} checks (${elapsed}s elapsed)."
                log_error "Current state: $current_state, Progress: ${current_progress}%"
                log_error "Torrent is in a valid state but not downloading - qBittorrent appears to be stuck."
                log_error "Restarting containers..."
                restart_containers
                exit 1
            fi
        fi
        
        sleep $PROGRESS_CHECK_INTERVAL
    done
}

# Main execution
main() {
    check_lock
    main_health_check
}

main "$@"
