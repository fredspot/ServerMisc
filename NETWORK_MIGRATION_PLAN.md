# Home Network Segmentation & Ad-Blocker Migration Plan

Last updated: 2026-11-20

## Goal

Isolate the media server **fleur** into its own router-enforced VLAN with a one-way firewall rule:
- **VLAN 1 (Home, `192.168.1.0/24`)** can initiate connections to **VLAN 20 (Fleur, `192.168.2.0/24`)** and receive replies (streaming, SSH, Grafana, file transfers).
- **VLAN 20 (Fleur)** **cannot** initiate new connections to **VLAN 1 (Home)**.
- **Ad blocker** runs on the other home server (VLAN 1 only). Fleur uses external DNS (`1.1.1.1` / `9.9.9.9`).

---

## Topology & ER707-M2 Port Map

Router: **TP-Link Omada ER707-M2 v1.30** (Firmware `1.4.3`, Standalone Mode, Web UI at `https://192.168.1.1`)

```text
Helix Fi (bridge mode, 2.5G port)
        │  2.5G
┌───────┴─────────────────────────────────────────┐
│               Omada ER707-M2                    │
│  Port 1 (2.5G WAN1)   : WAN (Dynamic IP)        │
│  Port 2 (2.5G LAN)    : VLAN 1 -> Home Switch 1 │
│  Port 3 (1G LAN)      : VLAN 1 -> Home Switch 2 │
│  Port 4 (1G LAN)      : VLAN 1 -> Home Switch 3 │
│  Port 5 (1G LAN)      : VLAN 1 -> Spare         │
│  Port 6 (1G LAN)      : VLAN 20 -> Fleur ONLY   │
│  Port 7 (SFP LAN)     : VLAN 1 -> Unused        │
└─────────────────────────────────────────────────┘
```

| Network | Name on Router | VLAN ID | Ports (Untagged / PVID) | Subnet / Gateway | DHCP Pool | DNS |
|---|---|---|---|---|---|---|
| Home | `LAN` | **1** | Ports 2, 3, 4, 5, 7 | `192.168.1.1/24` | `192.168.1.20` – `192.168.1.140` | Temp: `1.1.1.1` / `9.9.9.9` → **Ad Blocker IP only** (Phase 5) |
| Fleur | `Fleur` | **20** | **Port 6 only** | `192.168.2.1/24` | `192.168.2.100` – `192.168.2.200` | `1.1.1.1` / `9.9.9.9` |

Key static IPs:
- **ER707-M2**: `192.168.1.1` (VLAN 1) / `192.168.2.1` (VLAN 20)
- **Fleur (media server)**: `192.168.2.55` (moved from `192.168.1.55` / `10.0.0.55`)
- **Other server (`momo`, ad blocker)**: `192.168.1.151` (moved from DHCP `10.0.0.148`; AdGuard Home on port `53` / Web UI on port `80`)

---

## Phase 1: ER707-M2 Standalone Configuration — DONE

- [x] **WAN Mode** (`Network → WAN → WAN Mode`): Only `2.5G WAN1` enabled (`Dynamic IP`); Ports 2–7 set as LAN.
- [x] **VLAN 20 (`Fleur`)** (`Network → LAN` + `Network → VLAN`):
  - `192.168.2.1/24`, DHCP `192.168.2.100`–`192.168.2.200`, DNS `1.1.1.1` / `9.9.9.9`, Network Isolation **off**.
  - **Port 6** set to `20(UNTAG)`, **PVID = 20**, removed from VLAN 1.
- [x] **VLAN 1 (`LAN`)** (`Network → LAN`):
  - Changed from `192.168.0.1` → `192.168.1.1/24`, DHCP `192.168.1.20`–`192.168.1.140`, temporary DNS `1.1.1.1` / `9.9.9.9`.
  - Ports 2, 3, 4, 5, 7 set to `1(UNTAG)`, **PVID = 1**.
  - Verified login page at `https://192.168.1.1`.
- [x] **One-Way Firewall Rule** (`Firewall → Access Control`):
  - `Block_VLAN20_to_VLAN1`: Policy=`Block`, Protocols=`ALL`, IPv4, Direction=`LAN->LAN`, Source=`Fleur` (Network), Destination=`LAN` (Network), Effective Time=`Any`, States=`New, Invalid` (`Established`/`Related` unchecked).
- [x] **Port Forward** (`Transmission → NAT → Virtual Servers`):
  - `Fleur_HTTPS`: `2.5G WAN1`, TCP `443` → `192.168.2.55:443`.
- [x] **Hardening verified**:
  - UPnP disabled / empty.
  - Remote Management empty.
  - IPv6 disabled on both VLAN 1 and VLAN 20 (`Assigned Type: None`, Prefix Delegation off).
- [x] Saved config backup: `ER707-M2v1.30_20260512_143(00000000)n_agc3300.bin` in `/home/fred/ServerMisc`.

---

## Phase 2: Fleur (`192.168.2.55`) & Repo Preparation — STAGED

- [x] **On Fleur** (currently still reachable at `10.0.0.55` until cutover):
  - Backed up `/etc/netplan/50-cloud-init.yaml` → `/etc/netplan/50-cloud-init.yaml.bak-20261120`.
  - Staged new `/etc/netplan/50-cloud-init.yaml` (`192.168.2.55/24`, gateway `192.168.2.1`, DNS `1.1.1.1` / `9.9.9.9`) and validated with `sudo netplan generate` (**not applied yet**).
  - Updated `192.168.1.55` → `192.168.2.55` in:
    - `/home/fleur/media-server/access/caddy/Caddyfile` (`default_bind`)
    - `/home/fleur/media-server/access/docker-compose.yml` (Caddy healthcheck)
    - `/home/fleur/media-server/docker-compose.yml` (`FIREWALL_OUTBOUND_SUBNETS`)
    - `/home/fleur/media-server/monitoring/.env`, `.env.example`, and `docker-compose.yml` (`GRAFANA_URL`)
  - Confirmed `access/gatekeeper/app/store.py` already allows `192.168.0.0/16` (no change needed).
  - Confirmed `fleur-lan-contain` service is `disabled`/`inactive` (containment is now enforced at the ER707-M2 router).
- [x] **In `/home/fred/ServerMisc` (local repo)**:
  - Updated `access/caddy/Caddyfile`, `access/docker-compose.yml`, `docker-compose.yml`, `monitoring/docker-compose.yml`, `monitoring/.env.example`, `audiobook_to_phone.sh`, `media_to_phone.sh`, `audiobookshelf_download.sh`, `safe_tv_transfer.sh`, `signal_link_helper.sh` to `192.168.2.55`.

---

## Phase 3: Physical Cutover & Helix Fi Bridge Mode — DONE

- [x] **Deleted desktop temporary `omada-setup` profile** and switched back to `GokMachar Wired` (`192.168.1.28`, default metric `100` via `192.168.1.1`).
- [x] **Helix Fi in Bridge Mode** connected to ER707-M2 **Port 1 (`2.5G WAN1`)**: `Link Up`, public IP `70.80.24.98`, `Online`.
- [x] **Home LAN (VLAN 1)** connected to ER707-M2 Ports 2–4; **`momo`** booted onto static **`192.168.1.151`**.
- [x] **Fleur (VLAN 20)** connected to ER707-M2 **Port 6**; booted onto static **`192.168.2.55`**.

---

## Phase 4: Post-Cutover Fleur Refresh & Verification — DONE

- [x] **Refreshed Fleur containers** (`docker compose up -d vpn qbittorrent jackett caddy alert-relay`): all recreated & started cleanly; Caddy `healthy` on `192.168.2.55:443`.
- [x] **Verified VLAN 1 → VLAN 20 works**: Jellyfin (`:8096` HTTP 302), Grafana (`:3000` HTTP 302), qBittorrent (`:8080` HTTP 200), and SSH all reachable from desktop (`192.168.1.28`).
- [x] **Verified one-way block VLAN 20 → VLAN 1**:
  - `ping 192.168.1.28` from Fleur → **100% packet loss (BLOCKED)**.
  - `nc -vz 192.168.1.151 53` and `:22` from Fleur → **timed out (BLOCKED)**.
- [x] **Verified WAN internet + DuckDNS**: Fleur public IP `70.80.24.98`; DuckDNS logged `update_ok=1 public=70.80.24.98 dns=70.80.24.98 match=1`.
- [x] **Verified external Port 443** (`https://skink-sirius.duckdns.org`):
  - Direct to `192.168.2.55:443` (LAN allowlisted) → `HTTP/2 302` to Jellyfin (`via: 1.1 Caddy`).
  - Public internet (`70.80.24.98:443` + Android cellular `207.134.122.150`) → TLSv1.3 (`CN=skink-sirius.duckdns.org`) reached Caddy through ER707-M2 port 443 forward and gatekeeper dropped non-allowlisted IPs (`status: 0`) as designed.
- [ ] **Update client apps / bookmarks** on TVs/phones to `http://192.168.2.55:8096` (or `https://skink-sirius.duckdns.org`).
- [ ] **Update `FLEUR_SECURITY.md`** to document the new ER707-M2 VLAN 20 + Tailscale `tag:fleur` isolation setup.

---

## Phase 5: Network Ad Blocker on `momo` (VLAN 1 Only) — DONE

- [x] **Freed port 53 cleanly on `momo`**: disabled `systemd-resolved` stub listener (`/etc/systemd/resolved.conf.d/adguardhome.conf`) while keeping `momo` host DNS on `1.1.1.1` / `9.9.9.9` so other containers never lose DNS.
- [x] **Deployed AdGuard Home on `momo`** (`/home/fred/adguardhome/docker-compose.yml`, `network_mode: host`, `restart: unless-stopped`, listening on `All interfaces` port `53` DNS + port `80` Web UI).
- [x] **Configured blocklists & DNS settings**:
  - AdGuard DNS filter + **HaGeZi's Pro Blocklist** + **HaGeZi's Threat Intelligence Feeds** (~1.66M rules).
  - Encrypted upstreams: `https://cloudflare-dns.com/dns-query` + `https://dns.quad9.net/dns-query`, **Parallel requests**, Rate limit = `0`.
- [x] **Verified AdGuard Home live at `192.168.1.151` after cutover**:
  - `dig +short @192.168.1.151 example.com` → `104.20.23.154` / `172.66.147.243`.
  - `dig +short @192.168.1.151 doubleclick.net` → `0.0.0.0` (blocked).
  - Web UI live at `http://192.168.1.151` (`HTTP 302`).
- [x] **Pointed VLAN 1 DHCP DNS to `momo`** on ER707-M2 (`LAN` VLAN 1: Primary DNS = `192.168.1.151`, Secondary DNS = blank; `Fleur` VLAN 20 remains on `1.1.1.1` / `9.9.9.9`).
- [x] **Verified automatic system-wide ad blocking on desktop**: `resolvectl dns enp6s0` → `192.168.1.151`; `dig +short doubleclick.net` → `0.0.0.0`.
- [ ] *(Optional)* Add a local DNS rewrite in AdGuard Home (`http://192.168.1.151` → **Filters → DNS rewrites**): `fleur.home` → `192.168.2.55`.

---

## Phase 6: Tailscale One-Way ACL Isolation (`tag:fleur`) — DONE

- [x] **Updated Tailscale Access Controls (`grants` + `nodeAttrs` + `tests`)**:
  - Replaced allow-all `* -> *` grant with `autogroup:member -> autogroup:member, tag:fleur`.
  - Added `"tag:fleur"` to `nodeAttrs` `"funnel"` so Tailscale Funnel (`/access`, Seerr, `fleur.skink-sirius.ts.net`) stays active.
  - Verified in Preview Rules: `tag:fleur cannot access any ports on the network.`
- [x] **Applied `tag:fleur` to the `fleur` machine** (`100.95.86.64`): `tag:fleur`, `Expiry disabled`, and green `Funnel` badge all verified active.

---

## Rollback Notes

- **Fleur IP rollback**: Restore `/etc/netplan/50-cloud-init.yaml.bak-20261120` → `/etc/netplan/50-cloud-init.yaml` and run `sudo netplan apply`.
- **`momo` IP rollback**: Restore `/etc/netplan/01-netcfg.yaml.bak-20261120` → `/etc/netplan/01-netcfg.yaml` and run `sudo netplan apply`.
- **DNS rollback**: On ER707-M2 `Network → LAN → Edit LAN (VLAN 1)`, set Primary DNS back to `1.1.1.1` and Secondary DNS to `9.9.9.9`.
- **Helix Fi rollback**: Disable bridge mode on Helix Fi (or factory reset if unreachable) to restore its original router mode.
