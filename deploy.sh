#!/usr/bin/env bash
# Deploy version-controlled configs & scripts from a ServerMisc checkout
# into /home/fleur/media-server on fleur without touching .env secrets or
# container runtime data.
#
# Usage on fleur:
#   ./deploy.sh --pull --monitoring     # git pull, sync monitoring/, reload Grafana/Prometheus
#   ./deploy.sh --dry-run --all         # preview everything without changing files
#   ./deploy.sh --monitoring            # sync monitoring/ only (default if no target given)
#   ./deploy.sh --access                # sync access/ only
#   ./deploy.sh --dune-seats            # sync dune-seats/ seating planner
#   ./deploy.sh --tailscale             # sync tailscale/serve-config.json
#   ./deploy.sh --scripts               # sync jellyfin/qbittorrent helper scripts
#   ./deploy.sh --compose               # sync root docker-compose.yml (check diff first!)
#   ./deploy.sh --all                   # sync monitoring + access + dune-seats + media-hygiene + tailscale + scripts

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_DIR="${MEDIA_SERVER_DIR:-/home/fleur/media-server}"

DO_PULL=false
DRY_RUN=false
SYNC_MONITORING=false
SYNC_ACCESS=false
SYNC_DUNE_SEATS=false
SYNC_MEDIA_HYGIENE=false
SYNC_TAILSCALE=false
SYNC_SCRIPTS=false
SYNC_COMPOSE=false
ANY_TARGET=false

usage() {
    cat <<'EOF'
Usage: ./deploy.sh [options]

Options:
  --pull         Run 'git pull --ff-only' in the repo before syncing
  -n, --dry-run  Preview rsync changes without modifying anything
  --monitoring   Sync monitoring/ (Grafana dashboards reload automatically within 30s)
  --access         Sync access/ (Caddy, Gatekeeper, DuckDNS — preserves .env & seeds.json)
  --dune-seats     Sync dune-seats/ (IMAX seating planner — preserves .env)
  --media-hygiene  Sync media-hygiene/ (Prowlarr, Recyclarr, Media Track Sanitizer, Bazarr config)
  --tailscale      Sync tailscale/serve-config.json
  --scripts      Sync jellyfin/qbittorrent cron & helper scripts
  --compose      Sync root docker-compose.yml (opt-in; verify include: lines first)
  --all          Sync monitoring + access + dune-seats + media-hygiene + tailscale + scripts (excludes root compose)
  -h, --help     Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --pull)        DO_PULL=true ;;
        -n|--dry-run)  DRY_RUN=true ;;
        --monitoring)  SYNC_MONITORING=true; ANY_TARGET=true ;;
        --access)        SYNC_ACCESS=true; ANY_TARGET=true ;;
        --dune-seats)    SYNC_DUNE_SEATS=true; ANY_TARGET=true ;;
        --media-hygiene) SYNC_MEDIA_HYGIENE=true; ANY_TARGET=true ;;
        --tailscale)     SYNC_TAILSCALE=true; ANY_TARGET=true ;;
        --scripts)     SYNC_SCRIPTS=true; ANY_TARGET=true ;;
        --compose)     SYNC_COMPOSE=true; ANY_TARGET=true ;;
        --all)
            SYNC_MONITORING=true
            SYNC_ACCESS=true
            SYNC_DUNE_SEATS=true
            SYNC_MEDIA_HYGIENE=true
            SYNC_TAILSCALE=true
            SYNC_SCRIPTS=true
            ANY_TARGET=true
            ;;
        -h|--help)     usage; exit 0 ;;
        *)             echo "Unknown option: $1" >&2; usage; exit 1 ;;
    esac
    shift
done

if [[ "$ANY_TARGET" == false ]]; then
    SYNC_MONITORING=true
fi

if [[ ! -d "$TARGET_DIR" ]]; then
    echo "Target directory not found: $TARGET_DIR" >&2
    echo "Run this script on fleur (or set MEDIA_SERVER_DIR)." >&2
    exit 1
fi

if [[ "$DO_PULL" == true ]]; then
    echo "==> git pull --ff-only"
    git -C "$REPO_DIR" pull --ff-only
fi

# Ensure synced configs/dashboards remain world-readable for unprivileged
# containers (Grafana UID 472, Prometheus nobody, etc.) regardless of host umask.
# Secret files (.env, seeds.json) are always excluded and never touched.
RSYNC_OPTS=(-av --itemize-changes --chmod=a+rX)
if [[ "$DRY_RUN" == true ]]; then
    RSYNC_OPTS+=(--dry-run)
    echo "==> DRY RUN (no files will be modified)"
fi

if [[ "$SYNC_MONITORING" == true ]]; then
    echo "==> Syncing monitoring/ -> $TARGET_DIR/monitoring/"
    rsync "${RSYNC_OPTS[@]}" \
        --exclude='.env' \
        --exclude='__pycache__/' \
        --exclude='*.pyc' \
        "$REPO_DIR/monitoring/" "$TARGET_DIR/monitoring/"

    if [[ "$DRY_RUN" == false ]]; then
        # Reload Prometheus rules/config if reachable locally; Grafana auto-reloads dashboards every 30s.
        if curl -fsS -X POST http://127.0.0.1:9090/-/reload >/dev/null 2>&1; then
            echo "    Prometheus reloaded."
        fi
        echo "    Grafana reloads dashboards automatically within 30s."
    fi
fi

if [[ "$SYNC_ACCESS" == true ]]; then
    echo "==> Syncing access/ -> $TARGET_DIR/access/"
    rsync "${RSYNC_OPTS[@]}" \
        --exclude='.env' \
        --exclude='seeds.json' \
        --exclude='__pycache__/' \
        --exclude='*.pyc' \
        "$REPO_DIR/access/" "$TARGET_DIR/access/"
fi

if [[ "$SYNC_DUNE_SEATS" == true ]]; then
    echo "==> Syncing dune-seats/ -> $TARGET_DIR/dune-seats/"
    rsync "${RSYNC_OPTS[@]}" \
        --exclude='.env' \
        --exclude='__pycache__/' \
        --exclude='*.pyc' \
        --exclude='.pytest_cache/' \
        "$REPO_DIR/dune-seats/" "$TARGET_DIR/dune-seats/"
fi

if [[ "$SYNC_MEDIA_HYGIENE" == true ]]; then
    echo "==> Syncing media-hygiene/ -> $TARGET_DIR/media-hygiene/"
    rsync "${RSYNC_OPTS[@]}" \
        --exclude='.env' \
        --exclude='state/' \
        --exclude='__pycache__/' \
        --exclude='*.pyc' \
        --exclude='.pytest_cache/' \
        "$REPO_DIR/media-hygiene/" "$TARGET_DIR/media-hygiene/"
fi

if [[ "$SYNC_TAILSCALE" == true ]]; then
    echo "==> Syncing tailscale/serve-config.json"
    rsync "${RSYNC_OPTS[@]}" \
        "$REPO_DIR/tailscale/serve-config.json" "$TARGET_DIR/tailscale/serve-config.json"
fi

if [[ "$SYNC_SCRIPTS" == true ]]; then
    echo "==> Syncing server scripts"
    if [[ -f "$REPO_DIR/create_user.py" ]]; then
        rsync "${RSYNC_OPTS[@]}" "$REPO_DIR/create_user.py" "$TARGET_DIR/create_user.py"
    fi
    for f in jellyfin_fix_permissions.sh jellyfin_health_check.sh jellyfin_scheduled_restart.sh signal_link_helper.sh signal.env.example; do
        if [[ -f "$REPO_DIR/$f" && -d "$TARGET_DIR/jellyfin/config" ]]; then
            rsync "${RSYNC_OPTS[@]}" "$REPO_DIR/$f" "$TARGET_DIR/jellyfin/config/$f"
        fi
    done
    for f in qbittorrent_health_check.sh qbittorrent_health_check_simple.sh qbittorrent_audiobook_hook.sh; do
        if [[ -f "$REPO_DIR/$f" && -d "$TARGET_DIR/qbittorrent/config" ]]; then
            rsync "${RSYNC_OPTS[@]}" "$REPO_DIR/$f" "$TARGET_DIR/qbittorrent/config/$f"
        fi
    done
fi

if [[ "$SYNC_COMPOSE" == true ]]; then
    echo "==> Syncing docker-compose.yml -> $TARGET_DIR/docker-compose.yml"
    rsync "${RSYNC_OPTS[@]}" "$REPO_DIR/docker-compose.yml" "$TARGET_DIR/docker-compose.yml"
fi

echo "==> Done."
