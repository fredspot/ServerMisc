#!/bin/bash

# Monitor Jellyfin (local + public Funnel URL) and send Signal alerts on failure/recovery.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SIGNAL_ENV="${SIGNAL_ENV:-$SCRIPT_DIR/signal.env}"
LOG_DIR="${JELLYFIN_LOG_DIR:-$SCRIPT_DIR/logs}"
LOG_FILE="$LOG_DIR/jellyfin_health.log"
STATE_FILE="$LOG_DIR/jellyfin_health.state"
LOCK_FILE="/tmp/jellyfin_health_check.lock"

PUBLIC_URL="${JELLYFIN_PUBLIC_URL:-https://fleur.skink-sirius.ts.net}"
LOCAL_URL="${JELLYFIN_LOCAL_URL:-http://127.0.0.1:8096}"
CONTAINER="${JELLYFIN_CONTAINER:-jellyfin}"
CHECK_TIMEOUT="${CHECK_TIMEOUT:-15}"
REMIND_HOURS="${REMIND_HOURS:-6}"

mkdir -p "$LOG_DIR"

if [ -f "$SIGNAL_ENV" ]; then
    # shellcheck disable=SC1090
    source "$SIGNAL_ENV"
fi

SIGNAL_CLI="${SIGNAL_CLI:-$HOME/.local/bin/signal-cli}"
SIGNAL_ACCOUNT="${SIGNAL_ACCOUNT:-}"
SIGNAL_RECIPIENT="${SIGNAL_RECIPIENT:-}"

log() {
    echo "[$(date +'%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG_FILE"
}

cleanup() {
    rm -f "$LOCK_FILE" 2>/dev/null
}
trap cleanup EXIT INT TERM

if [ -f "$LOCK_FILE" ]; then
    exit 0
fi
echo $$ > "$LOCK_FILE"

read_state() {
    CURRENT_STATE="up"
    LAST_ALERT_EPOCH=0
    if [ -f "$STATE_FILE" ]; then
        # shellcheck disable=SC1090
        source "$STATE_FILE"
    fi
}

write_state() {
    cat > "$STATE_FILE" <<EOF
CURRENT_STATE=$1
LAST_ALERT_EPOCH=$2
EOF
}

send_signal() {
    local message="$1"

    if [ -z "$SIGNAL_RECIPIENT" ]; then
        log "Signal skipped: set SIGNAL_RECIPIENT in $SIGNAL_ENV"
        return 1
    fi

    if [ ! -x "$SIGNAL_CLI" ]; then
        log "Signal skipped: signal-cli not found at $SIGNAL_CLI"
        return 1
    fi

    local account_args=()
    if [ -n "$SIGNAL_ACCOUNT" ]; then
        account_args=(-a "$SIGNAL_ACCOUNT")
    fi

    # -a is an option of signal-cli itself, so it must come AFTER the binary.
    if "$SIGNAL_CLI" ${account_args[@]+"${account_args[@]}"} send -m "$message" "$SIGNAL_RECIPIENT" >>"$LOG_FILE" 2>&1; then
        log "Signal alert sent."
        return 0
    fi

    log "Signal alert failed (see the signal-cli output just above for the real reason)."
    return 1
}

# curl -w already prints 000 when it cannot connect, so do not append another
# fallback value (that produced the old "HTTP 000000").
http_code() {
    local code
    code="$(curl -sS --max-time "$CHECK_TIMEOUT" -o /dev/null -w "%{http_code}" "$1" 2>/dev/null)" || true
    echo "${code:-000}"
}

check_public_url() {
    local code
    code="$(http_code "$PUBLIC_URL")"
    case "$code" in
        200|302|301) return 0 ;;
        *) echo "public HTTP $code"; return 1 ;;
    esac
}

check_local_url() {
    local code
    code="$(http_code "$LOCAL_URL")"
    case "$code" in
        200|302|301) return 0 ;;
        *) echo "local HTTP $code"; return 1 ;;
    esac
}

check_container() {
    local status health
    if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
        echo "container missing"
        return 1
    fi

    status="$(docker inspect "$CONTAINER" --format '{{.State.Status}}' 2>/dev/null || echo unknown)"
    if [ "$status" != "running" ]; then
        echo "container $status"
        return 1
    fi

    health="$(docker inspect "$CONTAINER" --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' 2>/dev/null || echo unknown)"
    if [ "$health" = "unhealthy" ]; then
        echo "container unhealthy"
        return 1
    fi

    return 0
}

run_checks() {
    local errors=()

    if ! public_err="$(check_public_url)"; then
        errors+=("$public_err")
    fi
    if ! local_err="$(check_local_url)"; then
        errors+=("$local_err")
    fi
    if ! container_err="$(check_container)"; then
        errors+=("$container_err")
    fi

    if [ "${#errors[@]}" -eq 0 ]; then
        HEALTH_OK=1
        FAILURE_REASON=""
    else
        HEALTH_OK=0
        FAILURE_REASON="$(IFS='; '; echo "${errors[*]}")"
    fi
}

read_state
run_checks
now_epoch="$(date +%s)"

if [ "$HEALTH_OK" -eq 1 ]; then
    log "OK: Jellyfin healthy ($PUBLIC_URL)"
    if [ "$CURRENT_STATE" = "down" ]; then
        send_signal "Jellyfin recovered on fleur-server. $PUBLIC_URL is responding again."
        write_state "up" 0
    else
        write_state "up" "$LAST_ALERT_EPOCH"
    fi
    exit 0
fi

log "FAIL: Jellyfin unhealthy ($FAILURE_REASON)"

should_alert=0
if [ "$CURRENT_STATE" != "down" ]; then
    should_alert=1
elif [ "$LAST_ALERT_EPOCH" -eq 0 ]; then
    should_alert=1
else
    remind_secs=$((REMIND_HOURS * 3600))
    if [ $((now_epoch - LAST_ALERT_EPOCH)) -ge "$remind_secs" ]; then
        should_alert=1
    fi
fi

if [ "$should_alert" -eq 1 ]; then
    send_signal "Jellyfin DOWN on fleur-server. $PUBLIC_URL not healthy. Reason: $FAILURE_REASON"
    write_state "down" "$now_epoch"
else
    write_state "down" "$LAST_ALERT_EPOCH"
fi

exit 1
