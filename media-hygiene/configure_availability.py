#!/usr/bin/env python3
"""Layer 1 availability, RSS sync, and Sonarr indexer-seeder alignment for fleur.

Idempotently applies:
  1. Seerr -> Radarr default minimumAvailability: 'inCinemas' (safe with TRaSH HD Bluray+WEB
     which blocks CAM/TS/Screener/LQ; prevents missing/late TMDB digital dates from hiding WEB-DLs).
  2. Existing monitored missing Radarr movies: minimumAvailability -> 'inCinemas'.
  3. Radarr rssSyncInterval: 30m -> 15m (matches Sonarr so public feeds don't roll past releases).
  4. Sonarr legacy Jackett indexers: minimumSeeders -> 12 (matches Prowlarr indexers).

Usage (on fleur):
  python3 configure_availability.py --dry-run
  python3 configure_availability.py --apply
"""

import argparse
import json
import urllib.request
import xml.etree.ElementTree as ET

SEERR_SETTINGS = "/home/fleur/media-server/seerr/config/settings.json"
RADARR_XML = "/home/fleur/media-server/radarr/config/config.xml"
SONARR_XML = "/home/fleur/media-server/sonarr/config/config.xml"


def json_req(url: str, headers: dict, method: str = "GET", body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers)
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(r, timeout=25) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else None


def main():
    p = argparse.ArgumentParser(description="Align Seerr/Radarr availability, RSS sync, and Sonarr minSeeders")
    p.add_argument("--apply", action="store_true", help="Apply changes (default is dry-run)")
    p.add_argument("--dry-run", action="store_true", help="Preview changes only")
    args = p.parse_args()
    apply = bool(args.apply and not args.dry_run)

    # 1. Seerr -> Radarr minimumAvailability
    with open(SEERR_SETTINGS, "r", encoding="utf-8") as f:
        s_key = (json.load(f).get("main") or {}).get("apiKey", "").strip()
    sh = {"X-Api-Key": s_key}
    for svc in json_req("http://127.0.0.1:5055/api/v1/settings/radarr", sh):
        cur = svc.get("minimumAvailability")
        print(f"Seerr Radarr '{svc.get('name')}': minimumAvailability {cur!r} -> 'inCinemas'")
        if cur != "inCinemas" and apply:
            sid = svc["id"]
            payload = {k: v for k, v in svc.items() if k != "id"}
            payload["minimumAvailability"] = "inCinemas"
            json_req(f"http://127.0.0.1:5055/api/v1/settings/radarr/{sid}", sh, method="PUT", body=payload)

    # 2. Radarr monitored missing movies -> minimumAvailability = inCinemas
    r_key = ET.parse(RADARR_XML).findtext("ApiKey").strip()
    rh = {"X-Api-Key": r_key}
    movies = json_req("http://127.0.0.1:7878/api/v3/movie", rh)
    to_update = [
        m for m in movies
        if not m.get("hasFile") and m.get("monitored") and m.get("minimumAvailability") == "released"
    ]
    print(f"Radarr monitored missing movies with minAvail='released' -> 'inCinemas': {len(to_update)}")
    for m in to_update[:15]:
        print(f"  - [{m['id']}] {m['title']} ({m.get('year')}) | status={m.get('status')} | inCinemas={m.get('inCinemas')}")
    if to_update and apply:
        json_req(
            "http://127.0.0.1:7878/api/v3/movie/editor",
            rh,
            method="PUT",
            body={"movieIds": [m["id"] for m in to_update], "minimumAvailability": "inCinemas"},
        )

    # 3. Radarr rssSyncInterval -> 15 min
    rcfg = json_req("http://127.0.0.1:7878/api/v3/config/indexer", rh)
    cur_rss = rcfg.get("rssSyncInterval")
    print(f"Radarr rssSyncInterval: {cur_rss} -> 15")
    if cur_rss != 15 and apply:
        rcfg["rssSyncInterval"] = 15
        json_req(f"http://127.0.0.1:7878/api/v3/config/indexer/{rcfg['id']}", rh, method="PUT", body=rcfg)

    # 4. Sonarr legacy Jackett indexers -> minimumSeeders = 12
    s_arr_key = ET.parse(SONARR_XML).findtext("ApiKey").strip()
    sah = {"X-Api-Key": s_arr_key}
    for idx in json_req("http://127.0.0.1:8989/api/v3/indexer", sah):
        if "(Prowlarr)" in (idx.get("name") or ""):
            continue
        changed = False
        for f in idx.get("fields", []):
            if f.get("name") == "minimumSeeders" and (f.get("value") is None or int(f.get("value")) < 12):
                print(f"Sonarr legacy indexer '{idx['name']}': minimumSeeders {f.get('value')} -> 12")
                f["value"] = 12
                changed = True
        if changed and apply:
            json_req(f"http://127.0.0.1:8989/api/v3/indexer/{idx['id']}?forceSave=true", sah, method="PUT", body=idx)

    if not apply:
        print("\n[DRY RUN] Re-run with --apply to apply.")
    else:
        print("\nApplied Layer 1 availability, RSS sync, and Sonarr seeder updates.")


if __name__ == "__main__":
    main()
