#!/bin/bash
# Admin tool for the home-proxy allowlist. Run on the media server:
#   ./access.sh list                      all allowed IPs
#   ./access.sh list --user anna
#   ./access.sh add-ip 203.0.113.7 --user anna [--days 30]
#   ./access.sh revoke-ip 203.0.113.7
#   ./access.sh revoke-user anna          cut a person off immediately
#   ./access.sh check 203.0.113.7         would this IP get in right now?
#   ./access.sh audit -n 50               recent changes
#   ./access.sh issue-link anna           one-time join URL (10 minutes)
#   ./access.sh totp-reset anna
#   ./access.sh stats
exec docker exec -i gatekeeper python /app/cli.py "$@"
