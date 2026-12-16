#!/usr/bin/env python3
"""Disk-safe batched YTS/YIFY movie upgrader for Radarr on fleur.

Identifies movies whose current file is from YTS/YIFY (no embedded subtitles,
low-bitrate AAC, und audio) and upgrades them to studio multi-sub WEB-DL / BluRay
MKVs in controlled batches while enforcing a minimum free-disk-space guardrail.

Usage (on fleur):
  python3 yts_upgrade.py --status
  python3 yts_upgrade.py --tag
  python3 yts_upgrade.py --batch 10 --min-free-gb 350 --dry-run
  python3 yts_upgrade.py --batch 10 --min-free-gb 350
"""

import argparse
import json
import os
import re
import shutil
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

RADARR_URL = os.environ.get("RADARR_URL", "http://127.0.0.1:7878").rstrip("/")
RADARR_XML = os.environ.get("RADARR_XML", "/home/fleur/media-server/radarr/config/config.xml")
MEDIA_MOUNT = os.environ.get("MEDIA_MOUNT", "/mnt/media")
STATE_FILE = os.environ.get("YTS_UPGRADE_STATE", os.path.expanduser("~/.cache/yts_upgrade_searched.json"))
YTS_RE = re.compile(r"\b(yts|yify)\b", re.I)


def get_api_key() -> str:
    if os.environ.get("RADARR_API_KEY"):
        return os.environ["RADARR_API_KEY"].strip()
    return ET.parse(RADARR_XML).findtext("ApiKey").strip()


def api_req(method: str, endpoint: str, key: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"X-Api-Key": key}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{RADARR_URL}/api/v3/{endpoint}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw else None


def is_yts_movie(m: dict) -> bool:
    mf = m.get("movieFile") or {}
    if not mf:
        return False
    grp = mf.get("releaseGroup") or ""
    rel = mf.get("relativePath") or ""
    return bool(YTS_RE.search(grp) or YTS_RE.search(rel))


def free_gb(path: str) -> float:
    usage = shutil.disk_usage(path)
    return usage.free / (1024 ** 3)


def ensure_tag(label: str, key: str) -> int:
    tags = api_req("GET", "tag", key)
    for t in tags:
        if t.get("label", "").lower() == label.lower():
            return t["id"]
    created = api_req("POST", "tag", key, {"label": label})
    return created["id"]


def load_searched(cooldown_days: float) -> dict:
    if not os.path.isfile(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        cutoff = time.time() - cooldown_days * 86400
        return {str(k): float(v) for k, v in data.items() if float(v) >= cutoff}
    except Exception:
        return {}


def save_searched(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(os.path.abspath(STATE_FILE)), exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except OSError:
        pass


def main():
    p = argparse.ArgumentParser(description="Gradual disk-safe YTS -> WEB-DL movie upgrader")
    p.add_argument("--status", action="store_true", help="Show YTS movie count, size, and disk headroom")
    p.add_argument("--tag", action="store_true", help="Tag all YTS movies in Radarr with 'yts-upgrade'")
    p.add_argument("--batch", type=int, default=0, help="Trigger Radarr upgrade search for N YTS movies")
    p.add_argument("--min-free-gb", type=float, default=350.0, help="Abort if free space on /mnt/media is below this GB")
    p.add_argument("--cooldown-days", type=float, default=7.0, help="Skip YTS movies already searched within N days (default: 7)")
    p.add_argument("--dry-run", action="store_true", help="Preview batch without triggering downloads")
    args = p.parse_args()

    key = get_api_key()
    movies = api_req("GET", "movie", key)
    yts = [m for m in movies if is_yts_movie(m)]
    total_gb = sum((m.get("movieFile") or {}).get("size", 0) for m in yts) / (1024 ** 3)
    avail_gb = free_gb(MEDIA_MOUNT) if os.path.exists(MEDIA_MOUNT) else 0.0

    # Prioritize movies with ZERO embedded subtitles and monitored=True
    def priority_key(m):
        mi = (m.get("movieFile") or {}).get("mediaInfo") or {}
        has_subs = 1 if (mi.get("subtitles") or "").strip() else 0
        monitored = 0 if m.get("monitored") else 1
        return (monitored, has_subs, -int(m.get("year") or 0), m.get("title", ""))

    yts.sort(key=priority_key)

    print(f"YTS/YIFY movies found : {len(yts)} / {len(movies)} total movies")
    print(f"Current YTS disk size : {total_gb:.1f} GB")
    print(f"Free space {MEDIA_MOUNT:10s} : {avail_gb:.1f} GB (guardrail: {args.min_free_gb:.0f} GB)")

    if args.tag:
        tag_id = ensure_tag("yts-upgrade", key)
        to_tag = [m["id"] for m in yts if tag_id not in (m.get("tags") or [])]
        print(f"Tagging {len(to_tag)} movies with 'yts-upgrade' (id={tag_id})...")
        if to_tag and not args.dry_run:
            api_req("PUT", "movie/editor", key, {"movieIds": to_tag, "tags": [tag_id], "applyTags": "add"})
        print("Done tagging.")

    if args.batch > 0:
        if avail_gb < args.min_free_gb:
            print(f"ABORT: Free space ({avail_gb:.1f} GB) is below --min-free-gb ({args.min_free_gb:.0f} GB).", file=sys.stderr)
            sys.exit(1)

        q = api_req("GET", "queue?pageSize=200", key) or {}
        queued_ids = {rec.get("movieId") for rec in (q.get("records") or []) if rec.get("movieId")}
        searched = load_searched(args.cooldown_days)

        eligible = [m for m in yts if m["id"] not in queued_ids and str(m["id"]) not in searched]
        chosen = eligible[: args.batch]
        print(f"\nSelected {len(chosen)} fresh movies for upgrade search (skipped {len(yts) - len(eligible)} queued/cooldown):")
        for m in chosen:
            mf = m.get("movieFile") or {}
            sz = mf.get("size", 0) / (1024 ** 3)
            print(f"  - [{m['id']}] {m['title']} ({m.get('year')}) | {sz:.2f} GB | {mf.get('relativePath')}")

        if args.dry_run or not chosen:
            if not chosen:
                print("\nNo eligible YTS movies left outside queue/cooldown.")
            else:
                print("\n[DRY RUN] No Radarr search triggered.")
            return

        # Ensure selected movies are monitored so Radarr upgrades them
        unmon = [m["id"] for m in chosen if not m.get("monitored")]
        if unmon:
            api_req("PUT", "movie/editor", key, {"movieIds": unmon, "monitored": True})

        resp = api_req("POST", "command", key, {"name": "MoviesSearch", "movieIds": [m["id"] for m in chosen]})
        now = time.time()
        for m in chosen:
            searched[str(m["id"])] = now
        save_searched(searched)
        print(f"\nTriggered Radarr MoviesSearch command id={resp.get('id')} for {len(chosen)} movies.")


if __name__ == "__main__":
    main()
