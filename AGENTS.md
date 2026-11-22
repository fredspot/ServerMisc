# ServerMisc — Project Operating Rules

This repository (`git@github.com:fredspot/ServerMisc.git`, branch `main`) is the **single source of truth** for scripts, Docker configs, monitoring, and access-control tooling for the home media server **fleur**.

---

## 1. Machines & Layout

| Machine | IP / VLAN | Role | Path |
| --- | --- | --- | --- |
| **Desktop** *(this machine)* | `192.168.1.28` (VLAN 1) | Authoring, testing, `git commit` / `git push` | `/home/fred/ServerMisc` |
| **Fleur** *(media server)* | `192.168.2.55` (VLAN 20, isolated) | Pulls from GitHub (read-only deploy key) & runs services | Clone: `~/ServerMisc`<br>Live runtime: `/home/fleur/media-server` |
| **Momo** *(other server)* | `192.168.1.151` (VLAN 1) | AdGuard Home / home services | — |

* **Network isolation:** VLAN 1 can initiate connections to VLAN 20 (`fleur`), but `fleur` cannot initiate connections back to VLAN 1 (enforced by ER707-M2).
* **Read-only server key:** `fleur` uses a **read-only GitHub Deploy Key**. Never push from `fleur` or put personal GitHub credentials on `fleur`.

---

## 2. Standard Development & Deployment Workflow

Do **not** transfer tracked scripts or configs to `fleur` with ad-hoc `scp`. Always use Git + `deploy.sh`:

1. **Edit & verify locally** in `/home/fred/ServerMisc` on this desktop.
   * Shell scripts: run `bash -n <script.sh>` and ensure `chmod +x`.
   * Python scripts: run `python3 -m py_compile <script.py>` (and `pytest` / unit tests where present, e.g. `access/gatekeeper/tests/`).
   * Grafana dashboards: **always edit `monitoring/grafana/build_dashboards.py`** and run `python3 monitoring/grafana/build_dashboards.py` to regenerate `monitoring/grafana/dashboards/*.json`. Never hand-edit generated JSON files.
2. **Commit & push** from desktop:
   ```bash
   git add <files>
   git commit -m "<clear summary>"
   git push
   ```
3. **Pull & deploy on `fleur`** (`ssh fred@192.168.2.55`):
   ```bash
   cd ~/ServerMisc
   ./deploy.sh --pull --dry-run --monitoring   # preview first when unsure
   ./deploy.sh --pull --monitoring             # Grafana reloads within 30s; Prometheus reloads automatically
   ```
   Available `deploy.sh` targets:
   * `--monitoring` — `monitoring/` (Grafana, Prometheus, Alertmanager, exporters)
   * `--access` — `access/` (Caddy, Gatekeeper, DuckDNS, firewall scripts)
   * `--tailscale` — `tailscale/serve-config.json`
   * `--scripts` — `create_user.py`, Jellyfin & qBittorrent server scripts
   * `--all` — all of the above (excludes root `docker-compose.yml`)
   * `--compose` — opt-in only for root `docker-compose.yml` (check diff against `/home/fleur/media-server/docker-compose.yml` first because `fleur` may include sub-compose files)

---

## 3. Rules for Creating New Scripts

When creating a new script, decide up front where it runs:

### A. Desktop-only scripts (run on this computer)
Examples: `media_to_phone.sh`, `audiobook_to_phone.sh`, `audiobookshelf_download.sh`, `safe_tv_transfer.sh`.
* Place at the repo root (`/home/fred/ServerMisc/<name>`), mark executable (`chmod +x`), and commit to Git so it is version-controlled.
* Default server host to `192.168.2.55` (overridable via env var).
* Do **not** add desktop-only scripts to `deploy.sh`.

### B. Server scripts (run on `fleur`, or auto-forward to `fleur`)
Examples: `create_user.py`, `jellyfin_*.sh`, `qbittorrent_*.sh`, `monitoring/*`, `access/*`.
* Place in the appropriate folder (`monitoring/`, `access/`, or repo root for standalone server scripts) and mark executable (`chmod +x`).
* **Update `deploy.sh`** so `./deploy.sh --pull` copies the new script to its exact runtime destination inside `/home/fleur/media-server/`.
* If a service container needs a rebuild or restart after deploying (e.g., changes to `media-exporter/`, `alert-relay/`, `gatekeeper/`, or `docker-compose.yml`), state the exact `docker compose up -d <service>` command to run on `fleur`.

---

## 4. Secrets & `.env` Rules (Mandatory)

* **Never commit secrets:** No hardcoded passwords, API keys, tokens, `sudo -S` passwords, router `.bin` backups, or friend IP lists (`access/seeds.json`) in any tracked script, config, or doc.
* **Use `.env` files:**
  * Root scripts load `.env` from `"$SCRIPT_DIR/.env"` (or `"/home/fleur/ServerMisc/.env"`) without overwriting variables already set in the environment.
  * Monitoring secrets live in `/home/fleur/media-server/monitoring/.env`.
  * Access/DuckDNS secrets live in `/home/fleur/media-server/access/.env`.
* **Update `.env.example`:** Whenever a script introduces a new env var, add it (with an empty or placeholder value) to the matching `.env.example` file. Keep real `.env` files `chmod 600` and gitignored.
* **Preserve server state:** `deploy.sh` must always exclude `.env`, `signal.env`, `access/seeds.json`, and container data directories so deployments never wipe live secrets or runtime state.
