# Jellyfin via Tailscale Funnel

Public URL (no Tailscale app required for viewers):

**https://fleur.skink-sirius.ts.net** — Jellyfin (movies/TV)

**https://fleur.skink-sirius.ts.net:8443** — Seerr (media requests)

## What is exposed

| Service | Public Funnel URL | Tailscale login |
|---------|-------------------|-----------------|
| Jellyfin | https://fleur.skink-sirius.ts.net | No (Jellyfin login only) |
| Seerr | https://fleur.skink-sirius.ts.net:8443 | No (Seerr login only) |
| Sonarr, Radarr, qBittorrent, etc. | No | Yes |

## Jellyfin settings applied

In **Dashboard → Networking**:

- **Known Proxies:** must be set correctly for Funnel client IPs (see below)
- **Public HTTPS port:** `443`
- **Allow remote connections:** enabled

Restart Jellyfin after changing Known Proxies:

```bash
docker restart jellyfin
```

## Persistence

Funnel is configured via `tailscale/serve-config.json` and `TS_SERVE_CONFIG` in `docker-compose.yml`. The Tailscale container applies this on startup.

Verify after a restart:

```bash
docker exec tailscale tailscale funnel status
```

## Useful commands

```bash
# Funnel status
docker exec tailscale tailscale funnel status

# Disable public Funnel (Jellyfin stays on LAN/Tailscale)
docker exec tailscale tailscale funnel --https=443 off

# Re-enable manually if needed
docker exec tailscale tailscale funnel --bg --yes 8096
```

## Client IP logging

Check **Dashboard → Activity** or `/home/fleur/media-server/jellyfin/config/log/` for login and session IPs.

Tailscale Funnel sends the real client IP in the `X-Forwarded-For` header. Jellyfin only trusts that header if **Known Proxies** is configured correctly.

In **Dashboard → Networking → Known Proxies**, add:

```
127.0.0.1
172.18.0.1
172.18.0.0/16
```

Restart Jellyfin after saving.

**Important:** If you edit `network.xml` directly, use separate `<string>` entries — not a comma-separated line in one tag:

```xml
<KnownProxies>
  <string>127.0.0.1</string>
  <string>172.18.0.1</string>
  <string>172.18.0.0/16</string>
</KnownProxies>
```

A single value like `127.0.0.1,172.18.0.1` is parsed as one invalid address and Jellyfin ignores all forwarded headers — every Funnel user then appears as `172.18.0.1`.

- **Funnel users:** should show their real public IP (e.g. `70.x.x.x`) after this fix
- **LAN users:** show LAN IPs (e.g. `192.168.1.x`)
- **Tailscale VPN users** (not Funnel): may show `100.x.x.x` Tailscale addresses

## First-time Tailscale approval

If Funnel is not yet enabled on the tailnet, run `docker exec tailscale tailscale funnel --bg --yes 8096` and visit the URL Tailscale prints to approve Funnel once in the admin console.

## GPU / NVENC recovery

Jellyfin can lose its GPU link; playback then fails until a restart. Two mechanisms handle this:

1. **Autoheal (reactive)** — Jellyfin has an NVENC healthcheck and the `autoheal=true` label. If GPU encoding fails, the autoheal container restarts Jellyfin automatically (usually within a few minutes).

2. **Scheduled restart (preventive)** — `jellyfin_scheduled_restart.sh` runs every 3 hours via cron. It skips the restart if someone is actively playing.

Install on the server:

```bash
cp jellyfin_scheduled_restart.sh /home/fleur/media-server/jellyfin/config/
chmod +x /home/fleur/media-server/jellyfin/config/jellyfin_scheduled_restart.sh
```

Cron (as `fleur`):

```
0 */3 * * * /home/fleur/media-server/jellyfin/config/jellyfin_scheduled_restart.sh >> /home/fleur/media-server/jellyfin/config/logs/restart-cron.log 2>&1
```

Manual test:

```bash
/home/fleur/media-server/jellyfin/config/jellyfin_scheduled_restart.sh
```

Force restart even during playback:

```bash
SKIP_IF_STREAMING=0 /home/fleur/media-server/jellyfin/config/jellyfin_scheduled_restart.sh
```

Logs: `/home/fleur/media-server/jellyfin/config/logs/jellyfin_restart.log`

## Preventing 502 / permission crash-loops

Jellyfin runs as UID `1000` (`fleur`). If config or cache files are owned by `root` (from an older setup), Jellyfin cannot start and Funnel returns **502**.

Safeguards in place:

1. **`user: "1000:1000"`** in `docker-compose.yml` — new files are created as `fleur`.
2. **`jellyfin_fix_permissions.sh`** — runs daily and before each scheduled restart; fixes ownership via Docker if needed.
3. **Ownership already corrected** on config and cache (July 2026).

Daily cron (as `fleur`):

```
15 4 * * * /home/fleur/media-server/jellyfin/config/jellyfin_fix_permissions.sh >> /home/fleur/media-server/jellyfin/config/logs/permissions-cron.log 2>&1
```

Manual check:

```bash
/home/fleur/media-server/jellyfin/config/jellyfin_fix_permissions.sh
```

Brief outages (~10–30 seconds) can still happen during scheduled or autoheal restarts, but permission-related 502s should not recur.

## Health monitoring + Signal alerts

`jellyfin_health_check.sh` runs every 5 minutes and checks:

- Public URL: `https://fleur.skink-sirius.ts.net`
- Local Jellyfin: `http://127.0.0.1:8096`
- Docker container status and health

On failure it sends a **Signal** message; on recovery it sends an all-clear. Reminders repeat every 6 hours if still down.

One-time Signal setup: see [`SIGNAL_SETUP.md`](SIGNAL_SETUP.md).

```bash
/home/fleur/media-server/jellyfin/config/jellyfin_health_check.sh
tail -f /home/fleur/media-server/jellyfin/config/logs/jellyfin_health.log
```
