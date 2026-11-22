# Fleur security setup

This is the current protection around the media server **fleur** (`192.168.1.55`). It is written so another admin can explain it without reading the code.

The goal is not to hide the movie library. The goal is to keep a break-in on the media server from becoming a path to the other computers on the home network.

## The short version

1. The internet can reach fleur on **TCP 443** only, and that door is closed unless the visitor's address is on an allowlist.
2. People get onto the allowlist by signing in on a private page and opening a one-time link on the network they watch from.
3. Fleur can answer anyone on the LAN, but fleur cannot start a connection to another LAN computer.
4. Apps on fleur still talk to each other inside Docker. Jellylog, Sonarr, and Radarr are unaffected.

## What sits where

| Name | Where it lives | Who it is for |
|---|---|---|
| fleur | `192.168.1.55`, hostname fleur | The media server |
| Home proxy | `https://skink-sirius.duckdns.org` | Remote Jellyfin, only for allowlisted networks |
| Access page | Tailscale Funnel, path `/access` | Signing in to get an allowlist link |
| Funnel Jellyfin | `https://fleur.skink-sirius.ts.net` | Existing remote Jellyfin path. It does **not** use the IP allowlist |
| Funnel Seerr | Tailscale port 8443 | Request app. Still Funnel-only |
| Grafana | `http://192.168.1.55:3000` | LAN and Tailscale only |
| Prometheus | `127.0.0.1:9090` on fleur | The server itself only |

The server address is set statically to `192.168.1.55`. Caddy binds only to that address, because Tailscale already uses port 443 on its own addresses.

## Door 1: the home proxy on port 443

The router forwards **TCP 443** to fleur. Caddy is the only program behind that forward. It asks a small service called the gatekeeper, on `127.0.0.1:8098`, whether the visitor's IP is allowed.

- An unknown address is dropped. There is no error page.
- An allowlisted address is proxied to Jellyfin only (`127.0.0.1:8096`).
- Sonarr, Radarr, qBittorrent, Grafana, Prometheus, and Seerr are not on this public port.
- The certificate is from Let's Encrypt, for `skink-sirius.duckdns.org`. DuckDNS keeps that name pointed at the home IP.
- Port 80 is not forwarded. Certificate renewal uses TLS on 443.

The old router forward of WAN port 22 to `192.168.1.151` was turned off.

## How a network gets on the allowlist

Someone opens the access page on the Tailscale Funnel (`/access`), signs in with a Jellyfin username and password, and chooses how long the network should stay allowed:

- **1, 5, or 10 days.** These end on that schedule. Watching does not extend them. Use one of these when the person knows they are not staying.
- **30 days.** This is the default. It renews each time someone on that network watches, so regular use does not expire.

They then get a link that works **once**, for **10 minutes**. They open it on the same Wi-Fi as the TV or computer. That records the network's public address. After that, Jellyfin at `https://skink-sirius.duckdns.org` works from that network until the chosen time runs out.

A phone on mobile data is a poor fit: those addresses change often. Home Wi-Fi, or Tailscale on the phone, is the reliable path.

LAN addresses (`192.168.1.0/24`) and Tailscale addresses are always allowed. They do not need a link.

## Door 2: Tailscale Funnel

Funnel is still on, as a separate public path:

- `https://fleur.skink-sirius.ts.net` goes straight to Jellyfin. The IP allowlist does not apply there.
- Seerr stays on Funnel.
- The access page that issues allowlist links is also on Funnel.

Funnel is the fallback when someone does not yet have an allowlisted address. It is also still a public login page for Jellyfin.

## The LAN firewall

This is the control that matches the actual worry: other computers on the same network hold private information.

The firewall is `fleur-lan-contain`. It is enabled and comes back after a reboot or a Docker restart.

Fleur may still **answer** connections that another computer starts. TVs, phones, laptops, and the port 443 forward all keep working. Replies to those sessions are allowed.

Fleur may **not start** a new connection to another computer on `192.168.1.0/24`. The same block covers the IPv6 prefix on the home LAN. It applies in both places an attacker could land:

- Jellyfin and the other normal containers, through Docker's `DOCKER-USER` chain.
- Caddy and Tailscale, which use the host network, through the host `OUTPUT` chain.

What fleur can still open on its own:

- The internet, including NordVPN, DuckDNS, and Let's Encrypt.
- The router at `192.168.1.1`.
- Itself, `192.168.1.55`.
- Other containers, by their Docker names. Jellylog uses `http://jellyfin:8096` and `http://seerr:5055`. Those stay inside Docker and were checked after the firewall was turned on.

qBittorrent runs inside the VPN container. That container's own rule is `FIREWALL_OUTBOUND_SUBNETS=192.168.1.55/32`, so it can reach services on fleur and cannot open the rest of the LAN on its own.

There is no exception list. Copying files still works when **your computer connects to fleur**, which is what `audiobook_to_phone.sh`, `media_to_phone.sh`, and `audiobookshelf_download.sh` already do. `safe_tv_transfer.sh` also connects to fleur.

### Turning the LAN firewall off

Stopping it requires two secrets: the normal sudo password, then a second passphrase that is stored only on fleur (hashed, in `/etc/fleur-lan-contain/stop.pass`). It is not written in this file.

```bash
sudo systemctl stop fleur-lan-contain
```

The same extra passphrase is required to disable, restart, mask, or kill that service. A wrong passphrase leaves the rules in place.

To change the passphrase, on fleur:

```bash
sudo fleur-lan-contain set-stop-pass
```

## What a stranger can do

| Situation | What they get |
|---|---|
| They only find port 443 | A TLS certificate, then a dropped connection. No Jellyfin, no other apps, no other PCs. |
| They have a valid one-time link | Their network is added for the length that was chosen. They still need a Jellyfin login. |
| They have a normal Jellyfin login | They can watch what that user can watch. They do not get Sonarr, Radarr, or qBittorrent from port 443. |
| They break Jellyfin or Caddy and can run code | They are on fleur. The LAN firewall stops that code from opening connections to other home computers. |

## What this does not cover

- A person who gets **root on fleur** can remove the firewall rules. A separate VLAN at the router would still contain that case. The host firewall cannot.
- Funnel Jellyfin is still a public login page. The allowlist does not apply to it.
- The movie and TV folders are still writable by Jellyfin. Making those mounts read-only was discussed and not turned on.
- Jellyfin admin accounts can still sign in through Caddy and Funnel. Blocking admin on remote connections was discussed and not turned on.
- Computers on the Wi-Fi can still talk to each other. The firewall only stops fleur from starting those connections.
- Other apps (Sonarr, Radarr, qBittorrent, Grafana, Jellylog) listen on the LAN. They are not published through the port 443 proxy. They should not be given their own router forwards.

## Where the pieces live

On fleur, under `/home/fleur/media-server`:

- `access/` holds Caddy, the gatekeeper, and DuckDNS.
- `access/firewall/` holds the LAN firewall script. The installed copy is `/usr/local/sbin/fleur-lan-contain`, started by `fleur-lan-contain.service`.
- `docker-compose.yml` holds the VPN subnet limit.

A copy of the same files is in this repo under `access/` and `docker-compose.yml`.
