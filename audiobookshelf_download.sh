#!/bin/bash

# Audiobookshelf Download and Transfer Script
# Downloads audiobooks from Audiobookshelf server and transfers to Android device via ADB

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
AUDIOBOOKSHELF_SERVER="${AUDIOBOOKSHELF_SERVER:-192.168.2.55}"
AUDIOBOOKSHELF_PORT="${AUDIOBOOKSHELF_PORT:-13378}"
AUDIOBOOKSHELF_USER="${AUDIOBOOKSHELF_USER:-fred}"
AUDIOBOOKSHELF_PASS="${AUDIOBOOKSHELF_PASS:?set AUDIOBOOKSHELF_PASS in .env}"
BASE_URL="http://${AUDIOBOOKSHELF_SERVER}:${AUDIOBOOKSHELF_PORT}"

# Logging
LOG_DIR="$HOME/logs/audiobookshelf"
mkdir -p "$LOG_DIR" 2>/dev/null || LOG_DIR="/tmp"
LOG_FILE="$LOG_DIR/audiobookshelf_download_$(date +%Y%m%d_%H%M%S).log"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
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

log_debug() {
    echo -e "${BLUE}[DEBUG]${NC} $1" | tee -a "$LOG_FILE"
}

# Check dependencies
check_dependencies() {
    local missing_deps=()
    
    for cmd in curl jq adb; do
        if ! command -v "$cmd" &> /dev/null; then
            missing_deps+=("$cmd")
        fi
    done
    
    if [ ${#missing_deps[@]} -gt 0 ]; then
        log_error "Missing dependencies: ${missing_deps[*]}"
        log_info "Install with: sudo apt-get install ${missing_deps[*]}"
        return 1
    fi
    
    return 0
}

# Authenticate with Audiobookshelf API
authenticate() {
    log_info "Authenticating with Audiobookshelf server..."
    
    # Try different API endpoints
    local endpoints=("/api/login" "/login" "/audiobookshelf/api/login")
    local response=""
    local http_code=""
    
    for endpoint in "${endpoints[@]}"; do
        log_debug "Trying endpoint: ${BASE_URL}${endpoint}"
        response=$(curl -s -X POST "${BASE_URL}${endpoint}" \
            -H "Content-Type: application/json" \
            -d "{\"username\":\"${AUDIOBOOKSHELF_USER}\",\"password\":\"${AUDIOBOOKSHELF_PASS}\"}" \
            -w "\n%{http_code}" \
            -c /tmp/abs_cookies.txt 2>/dev/null)
        
        http_code=$(echo "$response" | tail -n1)
        local body=$(echo "$response" | sed '$d')
        
        if [ "$http_code" = "200" ]; then
            log_info "Authentication successful using endpoint: $endpoint"
            
            # Try to extract token from JSON response
            if command -v jq &> /dev/null && echo "$body" | jq . >/dev/null 2>&1; then
                TOKEN=$(echo "$body" | jq -r '.user.token // .user.accessToken // .token // .accessToken // empty' 2>/dev/null)
                if [ -n "$TOKEN" ] && [ "$TOKEN" != "null" ]; then
                    log_info "Token extracted successfully"
                    return 0
                fi
            fi
            
            # If no token but 200, might be cookie-based auth
            if [ -f /tmp/abs_cookies.txt ] && [ -s /tmp/abs_cookies.txt ]; then
                log_info "Using cookie-based authentication"
                TOKEN="cookie"  # Flag to use cookies
                return 0
            fi
        else
            log_debug "Endpoint $endpoint returned HTTP $http_code"
        fi
    done
    
    log_error "Authentication failed. HTTP code: $http_code"
    log_debug "Response: $body"
    return 1
}

# List available libraries
list_libraries() {
    log_info "Fetching libraries..." >&2
    
    local response=""
    if [ "$TOKEN" = "cookie" ]; then
        response=$(curl -s -X GET "${BASE_URL}/api/libraries" \
            -b /tmp/abs_cookies.txt)
    else
        response=$(curl -s -X GET "${BASE_URL}/api/libraries" \
            -H "Authorization: Bearer ${TOKEN}")
    fi
    
    # The API returns { "libraries": [...] } so we need to parse it correctly
    echo "$response" | jq -r '.libraries[]? // .[]? | "\(.id)|\(.name)"'
}

# List books in a library
list_books() {
    local library_id="$1"
    log_info "Fetching books from library $library_id..." >&2
    
    if [ "$TOKEN" = "cookie" ]; then
        local response=$(curl -s -X GET "${BASE_URL}/api/libraries/${library_id}/items?limit=1000" \
            -b /tmp/abs_cookies.txt)
    else
        local response=$(curl -s -X GET "${BASE_URL}/api/libraries/${library_id}/items?limit=1000" \
            -H "Authorization: Bearer ${TOKEN}")
    fi
    
    echo "$response" | jq -r '.results[]? | select(.mediaType == "book") | "\(.id)|\(.media.metadata.title)|\(.media.metadata.authorName // "Unknown")"'
}

# Get book details
get_book_details() {
    local book_id="$1"
    
    if [ "$TOKEN" = "cookie" ]; then
        local response=$(curl -s -X GET "${BASE_URL}/api/items/${book_id}" \
            -b /tmp/abs_cookies.txt)
    else
        local response=$(curl -s -X GET "${BASE_URL}/api/items/${book_id}" \
            -H "Authorization: Bearer ${TOKEN}")
    fi
    
    echo "$response"
}

# Download book file
download_book() {
    local book_id="$1"
    local output_dir="$2"
    
    log_info "Getting book details for ID: $book_id"
    local book_details=$(get_book_details "$book_id")
    
    local book_title=$(echo "$book_details" | jq -r '.media.metadata.title // "Unknown"')
    local book_author=$(echo "$book_details" | jq -r '.media.metadata.authorName // "Unknown"')
    
    log_info "Book: $book_title by $book_author"
    
    # Get the download URL - Audiobookshelf uses /api/items/{id}/download
    local download_url="${BASE_URL}/api/items/${book_id}/download"
    
    # Create safe directory name
    local safe_title=$(echo "$book_title" | tr -d '/<>:"|?*' | sed 's/ /_/g')
    local safe_author=$(echo "$book_author" | tr -d '/<>:"|?*' | sed 's/ /_/g')
    local book_dir="${output_dir}/${safe_author}_${safe_title}"
    mkdir -p "$book_dir"
    
    log_info "Downloading to: $book_dir"
    
    # Download the book (Audiobookshelf may return a zip file or direct files)
    local temp_file="${book_dir}/book_download.zip"
    local http_code=""
    
    if [ "$TOKEN" = "cookie" ]; then
        http_code=$(curl -s -X GET "$download_url" \
            -b /tmp/abs_cookies.txt \
            -o "$temp_file" \
            -w "%{http_code}")
    else
        http_code=$(curl -s -X GET "$download_url" \
            -H "Authorization: Bearer ${TOKEN}" \
            -o "$temp_file" \
            -w "%{http_code}")
    fi
    
    if echo "$http_code" | grep -q "200"; then
        
        log_info "Download completed"
        
        # Check if it's a zip file and extract
        if file "$temp_file" | grep -q "Zip archive"; then
            log_info "Extracting zip archive..."
            unzip -q -o "$temp_file" -d "$book_dir" 2>/dev/null
            rm -f "$temp_file"
        else
            # Might be a single file, rename it appropriately
            local ext=$(file "$temp_file" | grep -oE 'MPEG|MP4|audio' | head -1)
            if [ -n "$ext" ]; then
                if echo "$ext" | grep -qi "MPEG"; then
                    mv "$temp_file" "${book_dir}/${safe_title}.mp3"
                elif echo "$ext" | grep -qi "MP4"; then
                    mv "$temp_file" "${book_dir}/${safe_title}.m4b"
                else
                    mv "$temp_file" "${book_dir}/${safe_title}.mp3"
                fi
            else
                mv "$temp_file" "${book_dir}/${safe_title}"
            fi
        fi
        
        log_info "Book downloaded successfully to: $book_dir"
        echo "$book_dir"
        return 0
    else
        log_error "Download failed"
        rm -f "$temp_file"
        return 1
    fi
}

# Find Android download location by searching for existing books
find_android_download_location() {
    log_info "Finding Audiobookshelf download location on Android device..."
    
    # Check if ADB device is connected and authorized
    if ! adb devices | grep -q "device$"; then
        log_error "No authorized Android device found. Please authorize ADB on your device."
        return 1
    fi
    
    # First, try to find "red rising" book to locate the correct folder
    log_info "Searching for 'red rising' book to identify download location..."
    local red_rising_path=$(adb shell "find /sdcard /storage -type d -iname '*red*rising*' 2>/dev/null" | head -1)
    
    if [ -n "$red_rising_path" ]; then
        # Get the parent directory (the download folder)
        local download_folder=$(adb shell "dirname '$red_rising_path' 2>/dev/null" | tr -d '\r\n')
        if [ -n "$download_folder" ] && [ "$download_folder" != "." ]; then
            log_info "Found download location by locating 'red rising': $download_folder"
            echo "$download_folder"
            return 0
        fi
    fi
    
    # If not found via book search, check common locations
    log_info "Searching common download locations..."
    local possible_paths=(
        "/sdcard/Audiobooks"
        "/sdcard/Android/media/com.audiobookshelf.app"
        "/sdcard/Android/data/com.audiobookshelf.app/files"
        "/sdcard/Audiobookshelf"
        "/storage/emulated/0/Audiobooks"
        "/storage/emulated/0/Android/media/com.audiobookshelf.app"
        "/storage/emulated/0/Audiobookshelf"
        "/sdcard/Download/Audiobookshelf"
    )
    
    # Try to find the app's data directory
    local app_package=$(adb shell "pm list packages | grep audiobookshelf" | cut -d: -f2)
    
    if [ -n "$app_package" ]; then
        log_info "Found Audiobookshelf app: $app_package"
        
        # Check external storage paths
        for path in "${possible_paths[@]}"; do
            if adb shell "test -d '$path' 2>/dev/null" 2>/dev/null; then
                log_info "Found download location: $path"
                echo "$path"
                return 0
            fi
        done
    fi
    
    # Check if /sdcard/Audiobooks exists (even if empty, it's likely the right location)
    if adb shell "test -d '/sdcard/Audiobooks' 2>/dev/null" 2>/dev/null; then
        log_info "Using /sdcard/Audiobooks as download location"
        echo "/sdcard/Audiobooks"
        return 0
    fi
    
    # If not found, use a default location
    log_warn "Could not find Audiobookshelf download location. Using default: /sdcard/Audiobooks"
    log_info "You may need to configure this path in the Audiobookshelf app settings"
    echo "/sdcard/Audiobooks"
    return 0
}

# Transfer book to Android device
transfer_to_android() {
    local local_path="$1"
    local android_path="$2"
    
    log_info "Transferring book to Android device..."
    log_info "Source: $local_path"
    log_info "Destination: $android_path"
    
    # Create destination directory on Android
    adb shell "mkdir -p '$android_path'" 2>/dev/null
    
    # Push the book directory
    if adb push "$local_path" "$android_path/" 2>&1 | tee -a "$LOG_FILE"; then
        log_info "Transfer completed successfully"
        return 0
    else
        log_error "Transfer failed"
        return 1
    fi
}

# Interactive book selection
select_book() {
    log_info "Fetching available libraries and books..." >&2
    
    # Get libraries (redirect stderr to capture only the data)
    local libraries=$(list_libraries 2>/dev/null)
    
    if [ -z "$libraries" ]; then
        log_error "No libraries found or failed to fetch libraries"
        return 1
    fi
    
    echo ""
    echo "Available Libraries:"
    echo "==================="
    local lib_num=1
    declare -A lib_map
    while IFS='|' read -r lib_id lib_name; do
        echo "$lib_num) $lib_name (ID: $lib_id)"
        lib_map[$lib_num]="$lib_id"
        ((lib_num++))
    done <<< "$libraries"
    
    echo ""
    read -p "Select library number: " selected_lib_num
    
    if [ -z "${lib_map[$selected_lib_num]:-}" ]; then
        log_error "Invalid library selection"
        return 1
    fi
    
    local selected_lib_id="${lib_map[$selected_lib_num]}"
    
    # Get books (redirect stderr to capture only the data)
    local books=$(list_books "$selected_lib_id" 2>/dev/null)
    
    if [ -z "$books" ]; then
        log_error "No books found in selected library"
        return 1
    fi
    
    echo ""
    echo "Available Books:"
    echo "================"
    local book_num=1
    declare -A book_map
    while IFS='|' read -r book_id book_title book_author; do
        echo "$book_num) $book_title by $book_author (ID: $book_id)"
        book_map[$book_num]="$book_id"
        ((book_num++))
    done <<< "$books"
    
    echo ""
    read -p "Select book number: " selected_book_num
    
    if [ -z "${book_map[$selected_book_num]:-}" ]; then
        log_error "Invalid book selection"
        return 1
    fi
    
    echo "${book_map[$selected_book_num]}"
    return 0
}

# Main function
main() {
    log_info "=== Audiobookshelf Download and Transfer Script ==="
    log_info "Server: ${BASE_URL}"
    log_info "Log file: $LOG_FILE"
    
    # Check dependencies
    if ! check_dependencies; then
        exit 1
    fi
    
    # Authenticate
    if ! authenticate; then
        log_error "Failed to authenticate. Please check your credentials and server URL."
        exit 1
    fi
    
    # Select book interactively
    local book_id=$(select_book)
    if [ -z "$book_id" ]; then
        exit 1
    fi
    
    # Create temporary download directory
    local download_dir="/tmp/audiobookshelf_downloads"
    mkdir -p "$download_dir"
    
    # Download book
    local book_path=$(download_book "$book_id" "$download_dir")
    if [ -z "$book_path" ]; then
        log_error "Failed to download book"
        exit 1
    fi
    
    # Find Android download location
    local android_path=$(find_android_download_location)
    if [ -z "$android_path" ]; then
        log_error "Failed to find Android download location"
        exit 1
    fi
    
    # Transfer to Android
    if transfer_to_android "$book_path" "$android_path"; then
        log_info "=== Transfer completed successfully ==="
        log_info "Book location on device: ${android_path}/$(basename "$book_path")"
    else
        log_error "=== Transfer failed ==="
        exit 1
    fi
    
    # Cleanup
    log_info "Cleaning up temporary files..."
    rm -rf "$download_dir"
    rm -f /tmp/abs_cookies.txt
}

# Run main function
main "$@"
