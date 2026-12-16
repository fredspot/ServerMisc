#!/usr/bin/env python3
"""missing-hunter: Paced, backoff-aware missing-media search scheduler for Radarr & Sonarr.

Designed for reliability & zero indexer bans:
- Pure Python stdlib + SQLite (no external packages, zero exposed host ports).
- Tiered priority + exponential backoff per item:
    Tier 1 (hot)     : released/aired <= 30d ago (or newly available / never searched) -> every 6h
    Tier 2 (recent)  : 30d < age <= 180d -> 24h -> 48h
    Tier 3 (backlog) : age > 180d -> 3d -> 7d -> 14d -> 30d max
- Release-date transition wake-up: resets backoff to Tier 1 immediately when a movie's
  availability flips False->True or its digital/physical release date passes.
- Sonarr season coalescing: groups >=2 missing aired episodes in the same season into a
  single SeasonSearch instead of blasting N individual EpisodeSearch calls.
- Safety guards checked every tick: disk-space floor, queue-depth cap, indexer health check,
  and strict per-tick search budget (default: 3 movies + 3 seasons/episodes per 30m tick).
- Internal Prometheus /metrics & /healthz endpoint on LISTEN_PORT (default 9879).

Usage:
  python3 hunter.py                    # Run daemon + metrics server
  python3 hunter.py --once --dry-run   # Single dry-run tick (prints planned searches)
  python3 hunter.py --once             # Single live tick
"""

import argparse
import datetime
import json
import logging
import os
import shutil
import signal
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Set, Tuple

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("missing-hunter")

HOUR = 3600.0
DAY = 86400.0

TIER_RANK = {"hot": 0, "recent": 1, "backlog": 2}


# --------------------------------------------------------------------------- Date & Tier logic
def parse_iso_utc(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def compute_tier_and_interval(age_days: float, miss_count: int) -> Tuple[str, float]:
    """Return (tier_name, min_seconds_between_searches)."""
    if age_days <= 30.0:
        return ("hot", 6.0 * HOUR)
    if age_days <= 180.0:
        hours = 24.0 if miss_count <= 1 else 48.0
        return ("recent", hours * HOUR)
    # Backlog exponential backoff: 3d -> 7d -> 14d -> 30d
    schedule_days = (3.0, 7.0, 14.0, 30.0)
    idx = min(max(miss_count - 1, 0), len(schedule_days) - 1)
    return ("backlog", schedule_days[idx] * DAY)


def movie_age_and_marker(movie: Dict[str, Any], now: float) -> Tuple[float, str]:
    """Compute effective age (days since most recent past release date) and a transition marker."""
    dig_ts = parse_iso_utc(movie.get("digitalRelease"))
    phys_ts = parse_iso_utc(movie.get("physicalRelease"))
    cin_ts = parse_iso_utc(movie.get("inCinemas"))
    add_ts = parse_iso_utc(movie.get("added"))

    # Marker encodes which milestones have already passed; when digital/physical passes, marker changes!
    dig_passed = 1 if (dig_ts is not None and dig_ts <= now) else 0
    phys_passed = 1 if (phys_ts is not None and phys_ts <= now) else 0
    cin_passed = 1 if (cin_ts is not None and cin_ts <= now) else 0
    marker = f"d{dig_passed}:p{phys_passed}:c{cin_passed}"

    past_release_dates = [ts for ts in (dig_ts, phys_ts, cin_ts) if ts is not None and ts <= now]
    if past_release_dates:
        # Use most recent past release milestone (e.g. digitalRelease yesterday -> age ~1 day = HOT)
        ref_ts = max(past_release_dates)
        return (max(0.0, (now - ref_ts) / DAY), marker)

    # No past release date on TMDB; fall back to year or added date
    year = int(movie.get("year") or 0)
    cur_year = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).year
    if year and year >= cur_year - 1:
        # Recent-year release with missing TMDB dates: treat using added date (or 15d = HOT)
        if add_ts is not None:
            return (max(0.0, (now - add_ts) / DAY), marker)
        return (15.0, marker)

    if year:
        approx_ts = datetime.datetime(year, 7, 1, tzinfo=datetime.timezone.utc).timestamp()
        return (max(0.0, (now - approx_ts) / DAY), marker)

    return (365.0, marker)


@dataclass
class SearchUnit:
    key: str
    app: str              # "radarr" or "sonarr"
    kind: str             # "movie", "season", or "episode"
    title: str
    target_id: int        # movieId, seriesId (for season), or episodeId
    season_number: Optional[int]
    age_days: float
    marker: str
    is_available: bool = True
    episode_count: int = 1
    series_id: Optional[int] = None


def is_marker_progression(app: str, old_marker: str, new_marker: str) -> bool:
    """Return True only when a genuine new release milestone occurred (not when counts shrink)."""
    if not old_marker or not new_marker or old_marker == new_marker:
        return False
    if app == "sonarr":
        # Sonarr marker is 'max<unix_ts>' of newest missing aired episode.
        # Only reset to Tier 1 when a NEWER episode airs (timestamp increases).
        if old_marker.startswith("max") and new_marker.startswith("max"):
            try:
                return int(new_marker[3:]) > int(old_marker[3:])
            except ValueError:
                return False
        return False
    # Radarr marker is 'd<0|1>:p<0|1>:c<0|1>'. Only trigger if digital or physical flipped 0 -> 1.
    try:
        old_p = dict(part.split(":", 1) if ":" in part else (part[0], part[1:]) for part in old_marker.split(":"))
        new_p = dict(part.split(":", 1) if ":" in part else (part[0], part[1:]) for part in new_marker.split(":"))
        return (old_p.get("d") == "0" and new_p.get("d") == "1") or (old_p.get("p") == "0" and new_p.get("p") == "1")
    except Exception:
        return False


# --------------------------------------------------------------------------- SQLite State Store
class StateStore:
    def __init__(self, db_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS items (
                    item_key TEXT PRIMARY KEY,
                    app TEXT NOT NULL,
                    title TEXT NOT NULL,
                    was_available INTEGER NOT NULL DEFAULT 0,
                    last_marker TEXT NOT NULL DEFAULT '',
                    last_searched_at REAL NOT NULL DEFAULT 0,
                    miss_count INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                )
                """
            )
            self.conn.commit()

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self.conn.execute("SELECT * FROM items WHERE item_key=?", (key,)).fetchone()
            return dict(row) if row else None

    def observe_and_check_due(self, unit: SearchUnit, now: float, dry_run: bool = False) -> Tuple[bool, str, float, int, float]:
        """Record availability/release transitions and return (is_due, tier, next_due_in_sec, miss_count, eff_last_searched)."""
        row = self.get(unit.key)
        was_avail = int(row["was_available"]) if row else 0
        last_marker = str(row["last_marker"]) if row else ""
        last_searched = float(row["last_searched_at"]) if row else 0.0
        miss_count = int(row["miss_count"]) if row else 0

        # Detect transition: became available OR new release milestone passed (digital/physical/newer episode)
        transitioned = False
        if row is not None:
            if unit.is_available and not was_avail:
                transitioned = True
            elif unit.is_available and is_marker_progression(unit.app, last_marker, unit.marker):
                transitioned = True

        if transitioned:
            log.info("[%s] Release transition detected for %s (%s -> %s); resetting to Tier 1 Hot", unit.app, unit.title, last_marker, unit.marker)
            miss_count = 0
            last_searched = 0.0

        if not dry_run:
            with self._lock:
                self.conn.execute(
                    """
                    INSERT INTO items (item_key, app, title, was_available, last_marker, last_searched_at, miss_count, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(item_key) DO UPDATE SET
                        title=excluded.title,
                        was_available=excluded.was_available,
                        last_marker=excluded.last_marker,
                        last_searched_at=excluded.last_searched_at,
                        miss_count=excluded.miss_count,
                        updated_at=excluded.updated_at
                    """,
                    (unit.key, unit.app, unit.title, int(unit.is_available), unit.marker, last_searched, miss_count, now),
                )
                self.conn.commit()

        if not unit.is_available:
            return (False, "waiting", 0.0, miss_count, last_searched)

        tier, interval = compute_tier_and_interval(unit.age_days, miss_count)
        if last_searched <= 0.0:
            # Never searched yet (or just transitioned) -> immediately due!
            return (True, "hot" if transitioned or unit.age_days <= 30.0 else tier, 0.0, miss_count, 0.0)

        elapsed = now - last_searched
        if elapsed >= interval:
            return (True, tier, 0.0, miss_count, last_searched)
        return (False, tier, max(0.0, interval - elapsed), miss_count, last_searched)

    def mark_searched(self, unit: SearchUnit, now: float) -> None:
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO items (item_key, app, title, was_available, last_marker, last_searched_at, miss_count, updated_at)
                VALUES (?, ?, ?, 1, ?, ?, 1, ?)
                ON CONFLICT(item_key) DO UPDATE SET
                    title=excluded.title,
                    was_available=1,
                    last_marker=excluded.last_marker,
                    last_searched_at=excluded.last_searched_at,
                    miss_count=items.miss_count + 1,
                    updated_at=excluded.updated_at
                """,
                (unit.key, unit.app, unit.title, unit.marker, now, now),
            )
            self.conn.commit()

    def prune_resolved(self, app: str, active_keys: Set[str]) -> int:
        with self._lock:
            rows = self.conn.execute("SELECT item_key FROM items WHERE app=?", (app,)).fetchall()
            stale = [r[0] for r in rows if r[0] not in active_keys]
            if stale:
                self.conn.executemany("DELETE FROM items WHERE item_key=?", [(k,) for k in stale])
                self.conn.commit()
            return len(stale)

    def close(self) -> None:
        self.conn.close()


# --------------------------------------------------------------------------- Metrics Store
class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self.last_tick_ts = 0.0
        self.media_free_bytes = 0.0
        self.missing_items: Dict[str, int] = {"radarr": 0, "sonarr": 0}
        self.due_items: Dict[str, int] = {"radarr": 0, "sonarr": 0}
        self.queue_depth: Dict[str, int] = {"radarr": 0, "sonarr": 0}
        self.searches_total: Dict[Tuple[str, str], int] = {}
        self.skipped_total: Dict[Tuple[str, str], int] = {}
        self.errors_total: Dict[str, int] = {"radarr": 0, "sonarr": 0}
        # Pre-initialize common counter series at 0 for clean Prometheus increase()
        for app in ("radarr", "sonarr"):
            for tier in ("hot", "recent", "backlog"):
                self.searches_total[(app, tier)] = 0
            for reason in ("queue_full", "low_disk", "indexer_unhealthy"):
                self.skipped_total[(app, reason)] = 0

    def inc_search(self, app: str, tier: str) -> None:
        with self._lock:
            self.searches_total[(app, tier)] = self.searches_total.get((app, tier), 0) + 1

    def inc_skip(self, app: str, reason: str) -> None:
        with self._lock:
            self.skipped_total[(app, reason)] = self.skipped_total.get((app, reason), 0) + 1

    def inc_error(self, app: str) -> None:
        with self._lock:
            self.errors_total[app] = self.errors_total.get(app, 0) + 1

    def render_prometheus(self) -> str:
        with self._lock:
            lines = [
                "# HELP missing_hunter_up 1 when the missing-hunter process is running.",
                "# TYPE missing_hunter_up gauge",
                "missing_hunter_up 1",
                "# HELP missing_hunter_last_tick_timestamp Unix timestamp of the last completed scheduler tick.",
                "# TYPE missing_hunter_last_tick_timestamp gauge",
                f"missing_hunter_last_tick_timestamp {self.last_tick_ts:.3f}",
                "# HELP missing_hunter_media_free_bytes Free bytes on the media mount checked by disk guard.",
                "# TYPE missing_hunter_media_free_bytes gauge",
                f"missing_hunter_media_free_bytes {self.media_free_bytes:.0f}",
                "# HELP missing_hunter_missing_items Monitored available missing search units per app.",
                "# TYPE missing_hunter_missing_items gauge",
            ]
            for app, val in sorted(self.missing_items.items()):
                lines.append(f'missing_hunter_missing_items{{app="{app}"}} {val}')
            lines += [
                "# HELP missing_hunter_due_items Missing units currently due for search per app.",
                "# TYPE missing_hunter_due_items gauge",
            ]
            for app, val in sorted(self.due_items.items()):
                lines.append(f'missing_hunter_due_items{{app="{app}"}} {val}')
            lines += [
                "# HELP missing_hunter_queue_depth Current download queue depth per app.",
                "# TYPE missing_hunter_queue_depth gauge",
            ]
            for app, val in sorted(self.queue_depth.items()):
                lines.append(f'missing_hunter_queue_depth{{app="{app}"}} {val}')
            lines += [
                "# HELP missing_hunter_searches_total Total active searches triggered by app and tier.",
                "# TYPE missing_hunter_searches_total counter",
            ]
            for (app, tier), val in sorted(self.searches_total.items()):
                lines.append(f'missing_hunter_searches_total{{app="{app}",tier="{tier}"}} {val}')
            lines += [
                "# HELP missing_hunter_skipped_total Total ticks skipped due to safety guards.",
                "# TYPE missing_hunter_skipped_total counter",
            ]
            for (app, reason), val in sorted(self.skipped_total.items()):
                lines.append(f'missing_hunter_skipped_total{{app="{app}",reason="{reason}"}} {val}')
            lines += [
                "# HELP missing_hunter_errors_total Total tick errors per app.",
                "# TYPE missing_hunter_errors_total counter",
            ]
            for app, val in sorted(self.errors_total.items()):
                lines.append(f'missing_hunter_errors_total{{app="{app}"}} {val}')
            return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- *Arr API Client
class ArrClient:
    def __init__(self, name: str, base_url: str, api_key: str, timeout: int = 25):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout

    def enabled(self) -> bool:
        return bool(self.base_url and self.api_key)

    def req(self, method: str, endpoint: str, body: Any = None) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"X-Api-Key": self.api_key}
        if data is not None:
            headers["Content-Type"] = "application/json"
        r = urllib.request.Request(
            f"{self.base_url}/api/v3/{endpoint.lstrip('/')}",
            data=data,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(r, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None

    def get_queue(self) -> List[Dict[str, Any]]:
        data = self.req("GET", "queue?pageSize=200") or {}
        return data.get("records") or []

    def indexers_healthy(self) -> Tuple[bool, str]:
        """Return (True, '') unless all indexers are unavailable / critical indexer error reported."""
        health = self.req("GET", "health") or []
        for item in health:
            if (item.get("type") or "").lower() == "error":
                src = (item.get("source") or "").lower()
                msg = item.get("message") or ""
                if "indexer" in src and ("no indexers available" in msg.lower() or "all indexers" in msg.lower()):
                    return (False, msg)
        return (True, "")


# --------------------------------------------------------------------------- Candidate Builders
def build_radarr_units(client: ArrClient, now: float) -> Tuple[List[SearchUnit], Set[int], int]:
    """Return (all_monitored_missing_units, queued_movie_ids, queue_len)."""
    queue = client.get_queue()
    queued_ids = {int(r["movieId"]) for r in queue if r.get("movieId") is not None}
    movies = client.req("GET", "movie") or []

    units: List[SearchUnit] = []
    for m in movies:
        if m.get("hasFile") or not m.get("monitored"):
            continue
        mid = int(m["id"])
        age_days, marker = movie_age_and_marker(m, now)
        units.append(
            SearchUnit(
                key=f"radarr:movie:{mid}",
                app="radarr",
                kind="movie",
                title=f"{m.get('title')} ({m.get('year')})",
                target_id=mid,
                season_number=None,
                age_days=age_days,
                marker=marker,
                is_available=bool(m.get("isAvailable")),
            )
        )
    return (units, queued_ids, len(queue))


def coalesce_sonarr_episodes(
    episodes: List[Dict[str, Any]],
    series_titles: Dict[int, str],
    now: float,
) -> List[SearchUnit]:
    """Group monitored missing aired episodes by (seriesId, seasonNumber).
    >=2 missing episodes in a season coalesce into 1 SeasonSearch; 1 episode stays EpisodeSearch.
    """
    by_season: Dict[Tuple[int, int], List[Tuple[Dict[str, Any], float]]] = defaultdict(list)
    for ep in episodes:
        season_num = int(ep.get("seasonNumber") or 0)
        if season_num <= 0:
            continue  # skip Specials (Season 0)
        air_ts = parse_iso_utc(ep.get("airDateUtc"))
        if air_ts is None or air_ts > now:
            continue  # not aired yet
        sid = int(ep.get("seriesId"))
        by_season[(sid, season_num)].append((ep, air_ts))

    units: List[SearchUnit] = []
    for (sid, season_num), ep_pairs in by_season.items():
        show = series_titles.get(sid, f"Series#{sid}")
        newest_air = max(ts for _, ts in ep_pairs)
        age_days = max(0.0, (now - newest_air) / DAY)
        marker = f"max{int(newest_air)}"

        if len(ep_pairs) >= 2:
            units.append(
                SearchUnit(
                    key=f"sonarr:season:{sid}:{season_num}",
                    app="sonarr",
                    kind="season",
                    title=f"{show} S{season_num:02d} ({len(ep_pairs)} missing eps)",
                    target_id=sid,
                    season_number=season_num,
                    age_days=age_days,
                    marker=marker,
                    is_available=True,
                    episode_count=len(ep_pairs),
                    series_id=sid,
                )
            )
        else:
            ep, _ = ep_pairs[0]
            ep_num = int(ep.get("episodeNumber") or 0)
            units.append(
                SearchUnit(
                    key=f"sonarr:episode:{int(ep['id'])}",
                    app="sonarr",
                    kind="episode",
                    title=f"{show} S{season_num:02d}E{ep_num:02d}",
                    target_id=int(ep["id"]),
                    season_number=season_num,
                    age_days=age_days,
                    marker=marker,
                    is_available=True,
                    episode_count=1,
                    series_id=sid,
                )
            )
    return units


def build_sonarr_units(client: ArrClient, now: float) -> Tuple[List[SearchUnit], Set[int], int]:
    """Return (coalesced_missing_units, queued_series_ids, queue_len)."""
    queue = client.get_queue()
    queued_series = {int(r["seriesId"]) for r in queue if r.get("seriesId") is not None}

    series_list = client.req("GET", "series") or []
    series_titles = {int(s["id"]): str(s.get("title") or f"Series#{s['id']}") for s in series_list}

    # Paginate wanted/missing up to 1,000 monitored episodes (4 pages of 250)
    episodes: List[Dict[str, Any]] = []
    for page in range(1, 5):
        resp = client.req(
            "GET",
            f"wanted/missing?page={page}&pageSize=250&monitored=true&sortKey=airDateUtc&sortDirection=descending",
        ) or {}
        recs = resp.get("records") or []
        episodes.extend(recs)
        total = int(resp.get("totalRecords") or 0)
        if len(episodes) >= total or not recs:
            break

    units = coalesce_sonarr_episodes(episodes, series_titles, now)
    return (units, queued_series, len(queue))


# --------------------------------------------------------------------------- Core Tick Logic
def select_due_units(
    units: List[SearchUnit],
    queued_target_ids: Set[int],
    store: StateStore,
    now: float,
    budget: int,
    dry_run: bool = False,
) -> Tuple[List[Tuple[SearchUnit, str]], int]:
    """Observe all units, filter queued, sort due items by priority, and return (selected, total_due)."""
    due: List[Tuple[Tuple[int, int, float, float], SearchUnit, str]] = []
    for u in units:
        is_due, tier, _, _miss_count, last_searched = store.observe_and_check_due(u, now, dry_run=dry_run)
        if not is_due:
            continue
        if u.app == "radarr" and u.target_id in queued_target_ids:
            continue
        if u.app == "sonarr" and (u.series_id in queued_target_ids or u.target_id in queued_target_ids):
            continue
        never_searched = 0 if last_searched <= 0.0 else 1
        priority = (TIER_RANK.get(tier, 2), never_searched, u.age_days, last_searched)
        due.append((priority, u, tier))

    due.sort(key=lambda x: x[0])
    selected = [(u, tier) for _, u, tier in due[:budget]]
    return (selected, len(due))


def trigger_unit_search(client: ArrClient, unit: SearchUnit) -> Any:
    if unit.app == "radarr":
        return client.req("POST", "command", {"name": "MoviesSearch", "movieIds": [unit.target_id]})
    if unit.kind == "season":
        return client.req(
            "POST",
            "command",
            {"name": "SeasonSearch", "seriesId": unit.target_id, "seasonNumber": unit.season_number},
        )
    return client.req("POST", "command", {"name": "EpisodeSearch", "episodeIds": [unit.target_id]})


def run_tick(
    radarr: Optional[ArrClient],
    sonarr: Optional[ArrClient],
    store: StateStore,
    metrics: Metrics,
    media_path: str,
    min_free_gb: float,
    max_queue_depth: int,
    radarr_budget: int,
    sonarr_budget: int,
    dry_run: bool = False,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    now = now if now is not None else time.time()
    summary: Dict[str, Any] = {"timestamp": now, "dry_run": dry_run, "radarr": {}, "sonarr": {}}

    # Disk space guard
    free_bytes = 0
    free_gb = 9999.0
    if media_path and os.path.exists(media_path):
        free_bytes = shutil.disk_usage(media_path).free
        free_gb = free_bytes / (1024 ** 3)
        with metrics._lock:
            metrics.media_free_bytes = float(free_bytes)
    summary["media_free_gb"] = round(free_gb, 1)

    disk_ok = free_gb >= min_free_gb

    for app_name, client, budget in (
        ("radarr", radarr, radarr_budget),
        ("sonarr", sonarr, sonarr_budget),
    ):
        if client is None or not client.enabled() or budget <= 0:
            summary[app_name] = {"status": "disabled"}
            continue
        try:
            if app_name == "radarr":
                units, queued_ids, q_len = build_radarr_units(client, now)
            else:
                units, queued_ids, q_len = build_sonarr_units(client, now)

            avail_units = [u for u in units if u.is_available]
            with metrics._lock:
                metrics.missing_items[app_name] = len(avail_units)
                metrics.queue_depth[app_name] = q_len

            if not dry_run:
                store.prune_resolved(app_name, {u.key for u in units})

            # Always observe transitions even if guards skip actual searching
            selected, total_due = select_due_units(units, queued_ids, store, now, budget, dry_run=dry_run)
            with metrics._lock:
                metrics.due_items[app_name] = total_due

            if not disk_ok:
                log.warning("[%s] Skipping searches: free disk %.1f GB < %.1f GB floor", app_name, free_gb, min_free_gb)
                metrics.inc_skip(app_name, "low_disk")
                summary[app_name] = {"status": "skipped_low_disk", "missing_available": len(avail_units), "due": total_due}
                continue

            if q_len >= max_queue_depth:
                log.info("[%s] Skipping searches: queue depth %d >= %d cap", app_name, q_len, max_queue_depth)
                metrics.inc_skip(app_name, "queue_full")
                summary[app_name] = {"status": "skipped_queue_full", "queue_depth": q_len, "missing_available": len(avail_units), "due": total_due}
                continue

            idx_ok, idx_msg = client.indexers_healthy()
            if not idx_ok:
                log.warning("[%s] Skipping searches: indexers unhealthy (%s)", app_name, idx_msg)
                metrics.inc_skip(app_name, "indexer_unhealthy")
                summary[app_name] = {"status": "skipped_indexer_unhealthy", "detail": idx_msg}
                continue

            triggered = []
            for unit, tier in selected:
                entry = {"key": unit.key, "kind": unit.kind, "title": unit.title, "tier": tier, "age_days": round(unit.age_days, 1)}
                if dry_run:
                    log.info("[%s] [DRY-RUN] Would search (%s, age=%.1fd): %s", app_name, tier, unit.age_days, unit.title)
                else:
                    resp = trigger_unit_search(client, unit)
                    store.mark_searched(unit, now)
                    metrics.inc_search(app_name, tier)
                    entry["command_id"] = (resp or {}).get("id")
                    log.info("[%s] Triggered %s search (%s, age=%.1fd): %s (cmd=%s)", app_name, unit.kind, tier, unit.age_days, unit.title, entry["command_id"])
                triggered.append(entry)

            summary[app_name] = {
                "status": "ok",
                "queue_depth": q_len,
                "missing_available": len(avail_units),
                "waiting_unavailable": len(units) - len(avail_units),
                "due": total_due,
                "triggered": triggered,
            }
        except Exception as e:
            log.exception("[%s] Tick error: %s", app_name, e)
            metrics.inc_error(app_name)
            summary[app_name] = {"status": "error", "error": str(e)}

    with metrics._lock:
        metrics.last_tick_ts = now
    return summary


# --------------------------------------------------------------------------- HTTP Server (/metrics & /healthz)
def start_http_server(metrics: Metrics, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # quiet Prometheus scrapes

        def do_GET(self):
            if self.path == "/healthz":
                body = json.dumps({"status": "ok", "last_tick_ts": metrics.last_tick_ts}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/metrics":
                body = metrics.render_prometheus().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    log.info("missing-hunter HTTP (/metrics, /healthz) listening on :%d", port)
    return srv


def main():
    p = argparse.ArgumentParser(description="Backoff-aware missing-media search scheduler for Radarr & Sonarr")
    p.add_argument("--once", action="store_true", help="Run a single tick and exit")
    p.add_argument("--dry-run", action="store_true", help="Do not trigger searches or mutate SQLite state")
    args = p.parse_args()

    state_db = os.environ.get("STATE_DB", "/state/hunter.db")
    media_path = os.environ.get("MEDIA_PATH", "/media")
    min_free_gb = float(os.environ.get("MIN_FREE_GB", "150"))
    max_queue_depth = int(os.environ.get("MAX_QUEUE_DEPTH", "10"))
    radarr_budget = int(os.environ.get("RADARR_BUDGET_PER_TICK", "3"))
    sonarr_budget = int(os.environ.get("SONARR_BUDGET_PER_TICK", "3"))
    tick_interval = int(os.environ.get("TICK_INTERVAL_SECONDS", "1800"))
    listen_port = int(os.environ.get("LISTEN_PORT", "9879"))

    radarr = ArrClient("radarr", os.environ.get("RADARR_URL", ""), os.environ.get("RADARR_API_KEY", ""))
    sonarr = ArrClient("sonarr", os.environ.get("SONARR_URL", ""), os.environ.get("SONARR_API_KEY", ""))
    store = StateStore(state_db)
    metrics = Metrics()

    if args.once:
        res = run_tick(
            radarr, sonarr, store, metrics,
            media_path=media_path,
            min_free_gb=min_free_gb,
            max_queue_depth=max_queue_depth,
            radarr_budget=radarr_budget,
            sonarr_budget=sonarr_budget,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, indent=2))
        store.close()
        return

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        log.info("Received signal %s; shutting down gracefully...", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    srv = start_http_server(metrics, listen_port)
    log.info(
        "Starting missing-hunter loop (tick=%ds, budget=radarr:%d/sonarr:%d, min_free=%.0fGB, max_queue=%d)",
        tick_interval, radarr_budget, sonarr_budget, min_free_gb, max_queue_depth,
    )
    # Short startup delay so Radarr/Sonarr finish booting if started simultaneously
    stop_event.wait(5)
    try:
        while not stop_event.is_set():
            run_tick(
                radarr, sonarr, store, metrics,
                media_path=media_path,
                min_free_gb=min_free_gb,
                max_queue_depth=max_queue_depth,
                radarr_budget=radarr_budget,
                sonarr_budget=sonarr_budget,
                dry_run=args.dry_run,
            )
            stop_event.wait(tick_interval)
    finally:
        srv.shutdown()
        store.close()
        log.info("missing-hunter exited cleanly.")


if __name__ == "__main__":
    main()
