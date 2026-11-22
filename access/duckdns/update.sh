#!/bin/sh
# Keeps <DUCKDNS_DOMAIN>.duckdns.org pointing at this home's public IP and
# writes a small status file that the monitoring stack can read.
# The token is never printed.
INTERVAL="${INTERVAL:-300}"
STATE=/state/duckdns.json
FQDN="${DUCKDNS_DOMAIN}.duckdns.org"

public_ip() {
    for u in https://api.ipify.org https://ifconfig.me/ip https://icanhazip.com; do
        ip=$(curl -fsS -m 8 "$u" 2>/dev/null | tr -d '[:space:]')
        case "$ip" in
            *[!0-9.]*|"") continue ;;
            *) echo "$ip"; return ;;
        esac
    done
}

while true; do
    # Empty ip= makes DuckDNS use the address this request came from.
    resp=$(curl -sS -m 20 "https://www.duckdns.org/update?domains=${DUCKDNS_DOMAIN}&token=${DUCKDNS_TOKEN}&ip=" 2>/dev/null)
    ok=0; [ "$resp" = "OK" ] && ok=1
    pub=$(public_ip)
    dns=$(dig +short +time=3 +tries=1 A "$FQDN" @1.1.1.1 2>/dev/null | head -n1)
    match=0; [ -n "$pub" ] && [ "$pub" = "$dns" ] && match=1
    printf '{"ts":%s,"update_ok":%s,"public_ip":"%s","dns_ip":"%s","match":%s}\n' \
        "$(date +%s)" "$ok" "$pub" "$dns" "$match" > "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
    echo "$(date -Iseconds) update_ok=$ok public=$pub dns=$dns match=$match"
    sleep "$INTERVAL"
done
