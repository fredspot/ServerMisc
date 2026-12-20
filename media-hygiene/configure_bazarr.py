#!/usr/bin/env python3
"""Idempotent Bazarr overhaul script for fleur.

Updates Bazarr config.yaml (with timestamped backup) and SQLite language profiles so:
  - High-coverage providers are enabled (opensubtitlescom, gestdown, tvsubtitles,
    subf2m, bsplayer, yifysubtitles, embeddedsubtitles + optional subdl/subsource/jimaku
    if API keys set)
  - Broken/low-quality providers are disabled (supersubtitles, animetosho, podnapisi)
  - Profile #1 ("Netflix Standard") guarantees EN + EN (Forced) + FR + ES everywhere
    and is assigned to all unassigned movies & TV shows
  - Subsync fixes framerate drift (no_fix_framerate: false) and aligns against synced
    embedded subtitle tracks first (force_audio: false)
  - SubZero mods clean ads & OCR glitches
  - Jellyfin instant library refresh is enabled

Note: bazarr/config on fleur is owned by UID 1000 (fleur); run --apply as UID 1000
(or via `docker run --rm --user 1000:1000 ...`).

Usage (on fleur):
  python3 configure_bazarr.py --dry-run
  python3 configure_bazarr.py --apply
"""

import argparse
import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
import yaml

BAZARR_CONFIG = os.environ.get("BAZARR_CONFIG", "/home/fleur/media-server/bazarr/config/config/config.yaml")
BAZARR_DB = os.environ.get("BAZARR_DB", "/home/fleur/media-server/bazarr/config/db/bazarr.db")
ENV_FILE = os.environ.get("MEDIA_HYGIENE_ENV", "/home/fleur/media-server/media-hygiene/.env")
MONITORING_ENV = "/home/fleur/media-server/monitoring/.env"


def load_env_file(path: str) -> dict:
    out = {}
    if not os.path.isfile(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def desired_config_updates(cfg: dict, env: dict) -> dict:
    providers = [
        "opensubtitlescom",
        "gestdown",
        "tvsubtitles",
        "subf2m",
        "bsplayer",
        "yifysubtitles",
        "embeddedsubtitles",
    ]
    subdl_key = env.get("SUBDL_API_KEY", "").strip()
    subsource_key = env.get("SUBSOURCE_API_KEY", "").strip()
    jimaku_key = env.get("JIMAKU_API_KEY", "").strip()
    jf_key = env.get("JELLYFIN_API_KEY", "").strip()

    if subdl_key:
        providers.append("subdl")
    if subsource_key:
        providers.append("subsource")
    if jimaku_key:
        providers.append("jimaku")

    changes = {
        "general.enabled_providers": providers,
        "general.ignore_pgs_subs": True,
        "general.ignore_vobsub_subs": True,
        "general.parse_embedded_audio_track": True,
        "general.subzero_mods": "remove_tags,OCR_fixes,common,fix_uppercase",
        "general.minimum_score": 80,
        "general.minimum_score_movie": 70,
        "general.upgrade_subs": True,
        "general.days_to_upgrade_subs": 14,
        "general.movie_default_enabled": True,
        "general.movie_default_profile": 1,
        "general.serie_default_enabled": True,
        "general.serie_default_profile": 1,
        "general.path_mappings": [["/data/tv", "/tv"]],
        "general.path_mappings_movie": [["/data/movies", "/movies"]],
        "subsync.use_subsync": True,
        "subsync.no_fix_framerate": False,
        "subsync.force_audio": False,
        "subsync.max_offset_seconds": 60,
        "subsync.use_subsync_threshold": False,
        "subsync.use_subsync_movie_threshold": False,
        "opensubtitlescom.include_ai_translated": False,
        "opensubtitlescom.include_machine_translated": False,
        "opensubtitlescom.use_hash": True,
        "subf2m.user_agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    }

    if subdl_key:
        changes["subdl.api_key"] = subdl_key
    if subsource_key:
        changes["subsource.apikey"] = subsource_key
    if jimaku_key:
        changes["jimaku.api_key"] = jimaku_key

    if jf_key:
        changes["general.use_jellyfin"] = True
        changes["jellyfin.url"] = "http://jellyfin:8096"
        changes["jellyfin.apikey"] = jf_key
        changes["jellyfin.update_movie_library"] = True
        changes["jellyfin.update_series_library"] = True
        changes["jellyfin.refresh_method"] = "immediate"

    return changes


def get_nested(d: dict, dotted: str):
    cur = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def set_nested(d: dict, dotted: str, value):
    parts = dotted.split(".")
    cur = d
    for part in parts[:-1]:
        if part not in cur or not isinstance(cur[part], dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value


def mask_key(dotted: str, val):
    if any(w in dotted.lower() for w in ("key", "pass", "token", "secret")):
        return "<SET>" if val else "<EMPTY>"
    return val


def main():
    p = argparse.ArgumentParser(description="Overhaul Bazarr configuration on fleur")
    p.add_argument("--apply", action="store_true", help="Apply changes and restart bazarr container")
    p.add_argument("--dry-run", action="store_true", help="Preview changes without modifying anything")
    args = p.parse_args()
    if not args.apply:
        args.dry_run = True

    env = {}
    env.update(load_env_file(MONITORING_ENV))
    env.update(load_env_file(ENV_FILE))
    for k in ("JELLYFIN_API_KEY", "SUBDL_API_KEY", "SUBSOURCE_API_KEY", "JIMAKU_API_KEY"):
        if os.environ.get(k):
            env[k] = os.environ[k]

    with open(BAZARR_CONFIG, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    updates = desired_config_updates(cfg, env)
    print("=== Bazarr config.yaml planned changes ===")
    diffs = 0
    for k, new_v in updates.items():
        old_v = get_nested(cfg, k)
        if old_v != new_v:
            diffs += 1
            print(f"  {k}: {mask_key(k, old_v)!r} -> {mask_key(k, new_v)!r}")
    if diffs == 0:
        print("  (config.yaml already matches target state)")

    # Desired Profile #1: EN + EN (Forced) + FR + ES (all guaranteed, cutoff=None)
    desired_profile_items = [
        {"id": 1, "language": "en", "audio_exclude": "False", "audio_only_include": "False", "hi": "False", "forced": "False"},
        {"id": 2, "language": "en", "audio_exclude": "False", "audio_only_include": "False", "hi": "False", "forced": "True"},
        {"id": 3, "language": "fr", "audio_exclude": "False", "audio_only_include": "False", "hi": "False", "forced": "False"},
        {"id": 4, "language": "es", "audio_exclude": "False", "audio_only_include": "False", "hi": "False", "forced": "False"},
    ]
    desired_items_json = json.dumps(desired_profile_items)

    conn = sqlite3.connect(f"file:{BAZARR_DB}?mode=ro", uri=True)
    cur = conn.cursor()
    prof1 = cur.execute("SELECT name, items, cutoff FROM table_languages_profiles WHERE profileId=1").fetchone()
    unassigned_movies = cur.execute("SELECT COUNT(*) FROM table_movies WHERE profileId IS NULL").fetchone()[0]
    unassigned_shows = cur.execute("SELECT COUNT(*) FROM table_shows WHERE profileId IS NULL").fetchone()[0]
    conn.close()

    print("\n=== Bazarr DB planned changes ===")
    print(f"  Profile #1 current: name={prof1[0]!r}, cutoff={prof1[2]!r}")
    print(f"  Profile #1 target : name='Netflix Standard', cutoff=None, items=[en, en:forced, fr, es]")
    print(f"  Unassigned movies -> Profile #1: {unassigned_movies}")
    print(f"  Unassigned shows  -> Profile #1: {unassigned_shows}")

    if args.dry_run:
        print("\n[DRY RUN] No changes made. Re-run with --apply to apply.")
        return

    # Stop bazarr cleanly before editing config.yaml & sqlite so Bazarr doesn't overwrite changes
    print("\n==> Stopping bazarr container...")
    subprocess.run(["docker", "stop", "bazarr"], check=True)

    try:
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        bak_cfg = f"{BAZARR_CONFIG}.bak-{ts}"
        bak_db = f"{BAZARR_DB}.bak-{ts}"
        shutil.copy2(BAZARR_CONFIG, bak_cfg)
        shutil.copy2(BAZARR_DB, bak_db)
        print(f"==> Backups saved: {bak_cfg}, {bak_db}")

        for k, v in updates.items():
            set_nested(cfg, k, v)
        with open(BAZARR_CONFIG, "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg, f, sort_keys=True, default_flow_style=False)

        conn = sqlite3.connect(BAZARR_DB)
        cur = conn.cursor()
        # Ensure en, fr, es are enabled in table_settings_languages
        cur.execute("UPDATE table_settings_languages SET enabled=1 WHERE code2 IN ('en','fr','es')")
        # Update Profile #1
        cur.execute(
            "UPDATE table_languages_profiles SET name=?, items=?, cutoff=NULL WHERE profileId=1",
            ("Netflix Standard", desired_items_json),
        )
        # Assign Profile #1 to unassigned movies & shows
        cur.execute("UPDATE table_movies SET profileId=1 WHERE profileId IS NULL")
        cur.execute("UPDATE table_shows SET profileId=1 WHERE profileId IS NULL")
        conn.commit()
        conn.close()
        print("==> Updated config.yaml and bazarr.db.")
    finally:
        print("==> Starting bazarr container...")
        subprocess.run(["docker", "start", "bazarr"], check=True)

    # Wait briefly and verify API
    import time
    bkey = cfg["auth"]["apikey"]
    for _ in range(15):
        time.sleep(2)
        try:
            req = urllib.request.Request("http://127.0.0.1:6767/api/providers", headers={"X-API-KEY": bkey})
            with urllib.request.urlopen(req, timeout=5) as r:
                data = json.loads(r.read().decode())
                print("==> Bazarr live providers:", data.get("data"))
                break
        except Exception:
            continue


if __name__ == "__main__":
    main()
