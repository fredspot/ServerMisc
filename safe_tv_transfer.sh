#!/bin/bash

# Safe tv Transfer Script with Resource Monitoring
# Transfers tvs from 192.168.1.151 to 192.168.1.55
# Monitors system resources to prevent server overload

set -uo pipefail
# Note: Removed -e flag to allow script to continue on non-critical errors

# Trap handlers for crash detection
trap 'crash_handler' ERR INT TERM

# Global variables for crash handling
CURRENT_FOLDER=""
SCRIPT_START_TIME=$(date +%s)

# Crash handler to log errors and system state
crash_handler() {
    local exit_code=${1:-$?}
    local line_number=${BASH_LINENO[0]:-unknown}
    local command="${BASH_COMMAND:-unknown}"
    
    # Don't log if it's a clean exit (0) or user interrupt (130)
    if [ $exit_code -eq 0 ] || [ $exit_code -eq 130 ]; then
        return 0
    fi
    
    {
        echo ""
        echo "=== CRASH DETECTED ==="
        echo "Time: $(date)"
        echo "Exit Code: $exit_code"
        echo "Line: $line_number"
        echo "Command: $command"
        [ -n "$CURRENT_FOLDER" ] && echo "Current Folder: $CURRENT_FOLDER"
        echo "System Metrics: $(get_system_metrics 2>/dev/null || echo 'unavailable')"
        echo "Uptime: $(uptime 2>/dev/null || echo 'unavailable')"
        echo "Memory: $(free -h 2>/dev/null | grep Mem || echo 'unavailable')"
        echo "Disk Space: $(df -h / 2>/dev/null | tail -1 || echo 'unavailable')"
        echo "Recent Log Entries:"
        [ -f "$LOG_FILE" ] && tail -20 "$LOG_FILE" 2>/dev/null || echo "Log file not accessible"
        echo "=== END CRASH LOG ==="
    } >> "$CRASH_LOG" 2>/dev/null
    
    echo "" >&2
    echo "CRASH DETECTED! Details saved to: $CRASH_LOG" >&2
}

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
SOURCE_SERVER="192.168.1.151"
DEST_SERVER="192.168.2.55"
SOURCE_PATH="/mnt/media/tv"
DEST_PATH="/mnt/storage1/tv"
SSH_USER="${MEDIA_SSH_USER:-fred}"
SSH_PASS="${MEDIA_SSH_PASS:?set MEDIA_SSH_PASS in .env}"
# Use permanent log directory instead of /tmp
LOG_DIR="$HOME/logs/tv_transfer"
mkdir -p "$LOG_DIR" 2>/dev/null || LOG_DIR="/tmp"
LOG_FILE="$LOG_DIR/tv_transfer_$(date +%Y%m%d_%H%M%S).log"
CRASH_LOG="$LOG_DIR/crash_log_$(date +%Y%m%d_%H%M%S).log"

# Safety thresholds
MAX_CPU_PERCENT=75          # Pause if CPU > 75%
MAX_MEM_PERCENT=80          # Pause if Memory > 80%
MAX_LOAD_AVG=4.0            # Pause if load average > 4.0
MAX_DISK_IO_WAIT=20         # Pause if disk I/O wait > 20%
PAUSE_DURATION=30           # Seconds to wait when thresholds exceeded
RSYNC_BWLIMIT="50M"         # Bandwidth limit per transfer (50MB/s)

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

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

# Check if sshpass is available
check_dependencies() {
    if ! command -v sshpass &> /dev/null; then
        log_error "sshpass is not installed. Installing..."
        if command -v apt-get &> /dev/null; then
            sudo apt-get update && sudo apt-get install -y sshpass
        elif command -v yum &> /dev/null; then
            sudo yum install -y sshpass
        else
            log_error "Cannot install sshpass automatically. Please install it manually."
            exit 1
        fi
    fi
    
    if ! command -v rsync &> /dev/null; then
        log_error "rsync is not installed. Please install it."
        exit 1
    fi
    
    if ! command -v bc &> /dev/null; then
        log_error "bc is not installed. Installing..."
        if command -v apt-get &> /dev/null; then
            sudo apt-get install -y bc
        elif command -v yum &> /dev/null; then
            sudo yum install -y bc
        fi
    fi
}

# Get current system metrics
get_system_metrics() {
    # CPU usage (average of all cores)
    local cpu_usage=$(top -bn1 | grep "Cpu(s)" | sed "s/.*, *\([0-9.]*\)%* id.*/\1/" | awk '{print 100 - $1}')
    
    # Memory usage percentage
    local mem_info=$(free | grep Mem)
    local mem_total=$(echo $mem_info | awk '{print $2}')
    local mem_used=$(echo $mem_info | awk '{print $3}')
    local mem_percent=$(awk "BEGIN {printf \"%.1f\", ($mem_used/$mem_total)*100}")
    
    # Load average (1 minute)
    local load_avg=$(uptime | awk -F'load average:' '{print $2}' | awk '{print $1}' | tr -d ',')
    
    # Disk I/O wait (from iostat if available, otherwise from top)
    local io_wait=0
    if command -v iostat &> /dev/null; then
        io_wait=$(iostat -x 1 2 | tail -n +4 | awk '{sum+=$10} END {if (NR>0) print sum/NR; else print 0}')
    else
        io_wait=$(top -bn1 | grep "Cpu(s)" | awk -F'%wa' '{print $1}' | awk '{print $NF}' | tr -d '%' || echo "0")
    fi
    
    echo "$cpu_usage|$mem_percent|$load_avg|$io_wait"
}

# Check if system is under safe thresholds
check_system_health() {
    local metrics=$(get_system_metrics)
    local cpu=$(echo "$metrics" | cut -d'|' -f1)
    local mem=$(echo "$metrics" | cut -d'|' -f2)
    local load=$(echo "$metrics" | cut -d'|' -f3)
    local io_wait=$(echo "$metrics" | cut -d'|' -f4)
    
    local issues=()
    
    if (( $(echo "$cpu > $MAX_CPU_PERCENT" | bc -l) )); then
        issues+=("CPU: ${cpu}%")
    fi
    
    if (( $(echo "$mem > $MAX_MEM_PERCENT" | bc -l) )); then
        issues+=("Memory: ${mem}%")
    fi
    
    if (( $(echo "$load > $MAX_LOAD_AVG" | bc -l) )); then
        issues+=("Load: ${load}")
    fi
    
    if (( $(echo "$io_wait > $MAX_DISK_IO_WAIT" | bc -l) )); then
        issues+=("I/O Wait: ${io_wait}%")
    fi
    
    if [ ${#issues[@]} -gt 0 ]; then
        log_warn "System thresholds exceeded: ${issues[*]}"
        return 1
    fi
    
    return 0
}

# Wait until system is healthy
wait_for_system_health() {
    local wait_count=0
    while ! check_system_health; do
        wait_count=$((wait_count + 1))
        if [ $wait_count -gt 10 ]; then
            log_error "System has been unhealthy for too long. Aborting transfer."
            exit 1
        fi
        log_info "Waiting ${PAUSE_DURATION}s for system to recover..."
        sleep $PAUSE_DURATION
    done
}

# Get list of all tv files on destination with their relative paths
get_existing_tv_files() {
    log_info "Scanning destination server for existing tv files..."
    sshpass -p "$SSH_PASS" ssh -o StrictHostKeyChecking=no "$SSH_USER@$DEST_SERVER" \
        "find $DEST_PATH -type f \( -name '*.mkv' -o -name '*.mp4' -o -name '*.avi' -o -name '*.mov' -o -name '*.m4v' \) 2>/dev/null" | \
        while read -r file; do
            # Get relative path from DEST_PATH
            echo "$file" | sed "s|^$DEST_PATH/||"
        done | sort > /tmp/existing_tv_files.txt
    local file_count=$(wc -l < /tmp/existing_tv_files.txt)
    log_info "Found $file_count existing tv files on destination"
}

# Check if a tv file exists on destination (by relative path)
tv_file_exists_on_dest() {
    local relative_path="$1"
    grep -Fxq "$relative_path" /tmp/existing_tv_files.txt 2>/dev/null
}

# Check if a folder needs to be transferred (has missing tv files)
folder_needs_transfer() {
    local source_folder="$1"
    local foldername=$(basename "$source_folder")
    
    # Find all tv files in the source folder
    local source_files=$(find "$source_folder" -type f \( -name "*.mkv" -o -name "*.mp4" -o -name "*.avi" -o -name "*.mov" -o -name "*.m4v" \) 2>/dev/null)
    
    # If folder has no tv files, skip it
    if [ -z "$source_files" ]; then
        return 1  # No files to transfer
    fi
    
    # Check each tv file in the source folder
    while IFS= read -r source_file; do
        if [ -z "$source_file" ]; then
            continue
        fi
        
        # Get relative path (folder/filename)
        local relative_path="${source_file#$SOURCE_PATH/}"
        
        # Check if this file exists on destination
        if ! tv_file_exists_on_dest "$relative_path"; then
            return 0  # Found a missing file, needs transfer
        fi
    done <<< "$source_files"
    
    return 1  # All files exist, no transfer needed
}

# Validate a file before transfer
validate_file() {
    local file_path="$1"
    
    # Check if file exists and is readable
    if [ ! -r "$file_path" ]; then
        log_error "File is not readable: $file_path"
        return 1
    fi
    
    # Check if file is zero bytes
    if [ ! -s "$file_path" ]; then
        log_warn "File is zero bytes (skipping): $file_path"
        return 1
    fi
    
    # Check if file has reasonable size (at least 1MB for video files)
    local file_size=$(stat -f%z "$file_path" 2>/dev/null || stat -c%s "$file_path" 2>/dev/null || echo "0")
    if [ "$file_size" -lt 1048576 ]; then  # Less than 1MB
        log_warn "File is suspiciously small (${file_size} bytes): $file_path"
        # Don't fail, just warn - might be a subtitle or small file
    fi
    
    return 0
}

# Transfer a single folder with monitoring
transfer_folder() {
    local source_folder="$1"
    local foldername=$(basename "$source_folder")
    
    # Set current folder for crash logging
    CURRENT_FOLDER="$foldername"
    
    # Check system health before transfer
    if ! check_system_health; then
        wait_for_system_health
    fi
    
    log_info "Transferring folder: $foldername"
    
    # Validate tv files before transfer
    log_info "Validating files in folder: $foldername"
    local invalid_files=0
    while IFS= read -r tv_file; do
        if [ -n "$tv_file" ] && ! validate_file "$tv_file"; then
            invalid_files=$((invalid_files + 1))
        fi
    done < <(find "$source_folder" -type f \( -name "*.mkv" -o -name "*.mp4" -o -name "*.avi" -o -name "*.mov" -o -name "*.m4v" \) 2>/dev/null)
    
    if [ $invalid_files -gt 0 ]; then
        log_warn "Found $invalid_files potentially problematic files in $foldername (continuing anyway)"
    fi
    
    # Use rsync with bandwidth limiting and progress
    # -a: archive mode (preserves structure), -v: verbose, -h: human readable
    # --progress: show progress, --bwlimit: limit bandwidth, --partial: keep partial files
    # --inplace: write directly to destination file (avoids temp file permission issues)
    # --no-perms --no-owner --no-group: don't try to preserve permissions/ownership (fred can't set these)
    # --chmod: set permissions that fred can actually set (664 for files, 775 for dirs)
    # --relative: preserve the full path structure relative to source
    # Note: Using source_folder/ (with trailing slash) ensures contents are copied, not the folder itself
    local rsync_cmd="rsync -avh --progress --bwlimit=$RSYNC_BWLIMIT --partial --inplace --no-perms --no-owner --no-group --chmod=Du=rwx,Dgo=rx,Fu=rw,Fgo=r"
    
    # Ensure destination directory exists first
    sshpass -p "$SSH_PASS" ssh -o StrictHostKeyChecking=no "$SSH_USER@$DEST_SERVER" \
        "mkdir -p '$DEST_PATH/$foldername'" 2>&1 | tee -a "$LOG_FILE" > /dev/null
    
    # Transfer with explicit structure preservation
    # The trailing slash on source means "contents of this directory"
    # This preserves all subdirectories and files exactly as they are
    # Add timeout and better error handling
    local transfer_start=$(date +%s)
    local rsync_output=$(mktemp /tmp/rsync_output.XXXXXX 2>/dev/null || echo "/tmp/rsync_output.$$")
    
    # Test network connectivity before transfer
    log_info "Testing connectivity to destination server..."
    if ! sshpass -p "$SSH_PASS" ssh -o StrictHostKeyChecking=no -o ConnectTimeout=10 "$SSH_USER@$DEST_SERVER" "echo 'Connection test successful'" > /dev/null 2>&1; then
        log_error "Cannot connect to destination server. Skipping folder: $foldername"
        rm -f "$rsync_output" 2>/dev/null
        CURRENT_FOLDER=""
        return 1
    fi
    
    # Calculate timeout based on file size (allow 1 hour per 10GB + 30 min buffer)
    local largest_file=$(find "$source_folder" -type f \( -name "*.mkv" -o -name "*.mp4" -o -name "*.avi" -o -name "*.mov" -o -name "*.m4v" \) -exec stat -c%s {} \; 2>/dev/null | sort -n | tail -1)
    local timeout_seconds=3600  # Default 1 hour
    if [ -n "$largest_file" ] && [ "$largest_file" -gt 0 ]; then
        # Calculate: (file_size_gb * 60 minutes * 60 seconds) / transfer_speed_mbps + buffer
        # Assuming ~40MB/s transfer speed, add 50% buffer
        local file_size_gb=$((largest_file / 1073741824))
        timeout_seconds=$((file_size_gb * 90 + 1800))  # 90 seconds per GB + 30 min buffer
        if [ $timeout_seconds -gt 14400 ]; then
            timeout_seconds=14400  # Max 4 hours
        fi
        log_info "Calculated timeout: ${timeout_seconds}s for largest file (~${file_size_gb}GB)"
    fi
    
    log_info "Starting rsync with ${timeout_seconds}s timeout..."
    if timeout $timeout_seconds sshpass -p "$SSH_PASS" $rsync_cmd \
        "$source_folder/" \
        "$SSH_USER@$DEST_SERVER:$DEST_PATH/$foldername/" 2>&1 | tee -a "$LOG_FILE" > "$rsync_output"; then
        local transfer_end=$(date +%s)
        local transfer_duration=$((transfer_end - transfer_start))
        log_info "Successfully transferred folder: $foldername (took ${transfer_duration}s)"
        
        # Check for errors in rsync output
        if grep -qi "error\|failed\|broken" "$rsync_output" 2>/dev/null; then
            log_warn "Warnings detected in rsync output for $foldername"
            grep -i "error\|failed\|broken" "$rsync_output" | head -5 | while read -r warning; do
                log_warn "  $warning"
            done
        fi
        
        # Verify structure was preserved by comparing directory counts
        local source_dirs=$(find "$source_folder" -type d 2>/dev/null | wc -l || echo "0")
        local dest_dirs=$(sshpass -p "$SSH_PASS" ssh -o StrictHostKeyChecking=no "$SSH_USER@$DEST_SERVER" \
            "find '$DEST_PATH/$foldername' -type d 2>/dev/null | wc -l" 2>/dev/null || echo "0")
        
        if [ "$source_dirs" -eq "$dest_dirs" ] 2>/dev/null; then
            log_info "Verified: Directory structure preserved ($source_dirs directories)"
        else
            log_warn "Warning: Directory count mismatch (source: $source_dirs, dest: $dest_dirs)"
        fi
        
        rm -f "$rsync_output" 2>/dev/null
        CURRENT_FOLDER=""  # Clear current folder on success
        return 0
    else
        local rsync_exit_code=$?
        
        # Check if it was a timeout
        if [ $rsync_exit_code -eq 124 ]; then
            log_error "TIMEOUT: Transfer of folder $foldername exceeded ${timeout_seconds}s timeout"
            log_error "This may indicate a network issue or the file is too large. Consider transferring manually."
        else
            log_error "Failed to transfer folder: $foldername (exit code: $rsync_exit_code)"
        fi
        
        # Log last 20 lines of rsync output for debugging
        if [ -f "$rsync_output" ]; then
            log_error "Last 20 lines of rsync output:"
            tail -20 "$rsync_output" | while read -r line; do
                log_error "  $line"
            done
            rm -f "$rsync_output" 2>/dev/null
        fi
        
        # Check system health after failure
        if ! check_system_health; then
            log_warn "System health check failed after transfer error. Waiting before continuing..."
            wait_for_system_health
        fi
        
        CURRENT_FOLDER=""  # Clear current folder even on failure
        return 1
    fi
}

# Main transfer function
main() {
    log_info "=== Starting Safe tv Transfer ==="
    log_info "Source: $SOURCE_SERVER:$SOURCE_PATH"
    log_info "Destination: $DEST_SERVER:$DEST_PATH"
    log_info "Log file: $LOG_FILE"
    log_info "Crash log: $CRASH_LOG"
    log_info "Log directory: $LOG_DIR"
    
    check_dependencies
    
    # Initial system health check
    log_info "Performing initial system health check..."
    if ! check_system_health; then
        log_warn "System is not healthy. Waiting for recovery..."
        wait_for_system_health
    fi
    
    # Get list of existing tv files on destination FIRST
    get_existing_tv_files
    
    # Find all folders on source
    log_info "Scanning source directory for tv folders..."
    find "$SOURCE_PATH" -mindepth 1 -maxdepth 1 -type d > /tmp/all_source_folders.txt
    local total_source_folders=$(wc -l < /tmp/all_source_folders.txt)
    log_info "Found $total_source_folders folders on source"
    
    # Check each folder to see if it needs transfer (has missing tv files)
    log_info "Checking which folders have missing tv files..."
    > /tmp/source_folders.txt  # Clear the file
    local skipped_count=0
    local empty_folders=0
    
    while IFS= read -r folder; do
        if [ -z "$folder" ]; then
            continue
        fi
        
        # Check if folder has any tv files at all
        local has_tvs=$(find "$folder" -type f \( -name "*.mkv" -o -name "*.mp4" -o -name "*.avi" -o -name "*.mov" -o -name "*.m4v" \) 2>/dev/null | wc -l)
        
        if [ "$has_tvs" -eq 0 ]; then
            empty_folders=$((empty_folders + 1))
            log_info "Skipping empty folder: $(basename "$folder")"
            continue
        fi
        
        # Check if folder needs transfer (has missing files)
        if folder_needs_transfer "$folder"; then
            echo "$folder" >> /tmp/source_folders.txt
            log_info "Folder needs transfer: $(basename "$folder") (has missing tv files)"
        else
            skipped_count=$((skipped_count + 1))
            log_info "Skipping folder: $(basename "$folder") (all tv files already exist)"
        fi
    done < /tmp/all_source_folders.txt
    
    local folders_to_transfer=$(wc -l < /tmp/source_folders.txt)
    log_info "Summary: $folders_to_transfer folders need transfer, $skipped_count folders complete, $empty_folders empty folders"
    
    if [ $folders_to_transfer -eq 0 ]; then
        log_info "All tv files already exist on destination. Nothing to transfer!"
        log_info "Total folders on source: $total_source_folders"
        log_info "Complete on destination: $skipped_count"
        log_info "Empty folders: $empty_folders"
        log_info "Log saved to: $LOG_FILE"
        return 0
    fi
    
    local transferred=0
    local failed=0
    
    # Process only folders that need to be transferred
    # Use mapfile to read all folders into an array for more reliable processing
    mapfile -t folders_array < /tmp/source_folders.txt
    
    for folder in "${folders_array[@]}"; do
        if [ -z "$folder" ]; then
            continue
        fi
        
        # Periodic system health check
        if ! check_system_health; then
            wait_for_system_health
        fi
        
        # Show current metrics
        local metrics=$(get_system_metrics 2>/dev/null || echo "0|0|0|0")
        local cpu=$(echo "$metrics" | cut -d'|' -f1)
        local mem=$(echo "$metrics" | cut -d'|' -f2)
        log_info "System status - CPU: ${cpu}%, Memory: ${mem}%"
        
        if transfer_folder "$folder"; then
            transferred=$((transferred + 1))
        else
            failed=$((failed + 1))
        fi
        
        local processed=$((transferred + failed))
        log_info "Progress: $processed/$folders_to_transfer (Transferred: $transferred, Failed: $failed)"
        
        # Small delay between folders to prevent overwhelming the system
        sleep 2
        
    done
    
    local script_end_time=$(date +%s)
    local total_duration=$((script_end_time - SCRIPT_START_TIME))
    local hours=$((total_duration / 3600))
    local minutes=$(((total_duration % 3600) / 60))
    local seconds=$((total_duration % 60))
    
    log_info "=== Transfer Complete ==="
    log_info "Total folders on source: $total_source_folders"
    log_info "Folders with all files complete: $skipped_count"
    log_info "Folders transferred: $transferred"
    log_info "Folders failed: $failed"
    log_info "Total execution time: ${hours}h ${minutes}m ${seconds}s"
    log_info "Note: rsync only transfers missing or changed files within each folder"
    log_info "Log saved to: $LOG_FILE"
    log_info "All logs available in: $LOG_DIR"
    
    # Clear trap on successful completion
    trap - ERR INT TERM EXIT
}

# Run main function
main "$@"
