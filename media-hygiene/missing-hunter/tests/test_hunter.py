import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hunter as H


class TestBackoffAndTransitions(unittest.TestCase):
    def test_tiered_intervals(self):
        self.assertEqual(H.compute_tier_and_interval(5.0, 0), ("hot", 6 * H.HOUR))
        self.assertEqual(H.compute_tier_and_interval(29.0, 10), ("hot", 6 * H.HOUR))
        self.assertEqual(H.compute_tier_and_interval(60.0, 1), ("recent", 24 * H.HOUR))
        self.assertEqual(H.compute_tier_and_interval(60.0, 2), ("recent", 48 * H.HOUR))
        self.assertEqual(H.compute_tier_and_interval(400.0, 1), ("backlog", 3 * H.DAY))
        self.assertEqual(H.compute_tier_and_interval(400.0, 2), ("backlog", 7 * H.DAY))
        self.assertEqual(H.compute_tier_and_interval(400.0, 3), ("backlog", 14 * H.DAY))
        self.assertEqual(H.compute_tier_and_interval(400.0, 8), ("backlog", 30 * H.DAY))

    def test_release_transition_resets_backoff_to_hot(self):
        with tempfile.TemporaryDirectory() as td:
            store = H.StateStore(os.path.join(td, "test.db"))
            now = 1_790_000_000.0

            # Day 0: movie is inCinemas (not yet digital) and searched twice -> backoff
            u_cin = H.SearchUnit(
                key="radarr:movie:551", app="radarr", kind="movie",
                title="Pickpocket (2026)", target_id=551, season_number=None,
                age_days=45.0, marker="d0:p0:c1", is_available=True,
            )
            store.observe_and_check_due(u_cin, now)
            store.mark_searched(u_cin, now)
            store.mark_searched(u_cin, now + 10)
            # 1 hour later, still not due (24h/48h recent interval)
            due, tier, _, misses = store.observe_and_check_due(u_cin, now + 3600)
            self.assertFalse(due)
            self.assertEqual(misses, 2)

            # Digital release date passes -> marker flips d0 -> d1 -> resets to due immediately!
            u_dig = H.SearchUnit(
                key="radarr:movie:551", app="radarr", kind="movie",
                title="Pickpocket (2026)", target_id=551, season_number=None,
                age_days=0.5, marker="d1:p0:c1", is_available=True,
            )
            due2, tier2, _, misses2 = store.observe_and_check_due(u_dig, now + 3600)
            self.assertTrue(due2)
            self.assertEqual(tier2, "hot")
            self.assertEqual(misses2, 0)
            store.close()

    def test_unavailable_to_available_transition(self):
        with tempfile.TemporaryDirectory() as td:
            store = H.StateStore(os.path.join(td, "test.db"))
            now = 1_790_000_000.0
            u_wait = H.SearchUnit(
                key="radarr:movie:565", app="radarr", kind="movie",
                title="Ray Gunn (2026)", target_id=565, season_number=None,
                age_days=14.0, marker="d0:p0:c1", is_available=False,
            )
            due, tier, _, _ = store.observe_and_check_due(u_wait, now)
            self.assertFalse(due)
            self.assertEqual(tier, "waiting")

            u_avail = H.SearchUnit(
                key="radarr:movie:565", app="radarr", kind="movie",
                title="Ray Gunn (2026)", target_id=565, season_number=None,
                age_days=0.2, marker="d1:p0:c1", is_available=True,
            )
            due2, tier2, _, _ = store.observe_and_check_due(u_avail, now + 1000)
            self.assertTrue(due2)
            self.assertEqual(tier2, "hot")
            store.close()


class TestSonarrCoalescingAndGuards(unittest.TestCase):
    def test_coalesces_multiple_missing_episodes_into_one_season_search(self):
        now = H.parse_iso_utc("2026-12-16T12:00:00Z")
        eps = [
            {"id": 101, "seriesId": 10, "seasonNumber": 2, "episodeNumber": 1, "airDateUtc": "2026-12-01T01:00:00Z"},
            {"id": 102, "seriesId": 10, "seasonNumber": 2, "episodeNumber": 2, "airDateUtc": "2026-12-15T01:00:00Z"},
            {"id": 103, "seriesId": 10, "seasonNumber": 0, "episodeNumber": 1, "airDateUtc": "2026-12-10T01:00:00Z"},  # special skipped
            {"id": 104, "seriesId": 10, "seasonNumber": 2, "episodeNumber": 3, "airDateUtc": "2026-12-25T01:00:00Z"},  # future skipped
            {"id": 201, "seriesId": 20, "seasonNumber": 1, "episodeNumber": 4, "airDateUtc": "2026-12-14T01:00:00Z"},  # single ep
        ]
        units = H.coalesce_sonarr_episodes(eps, {10: "Show A", 20: "Show B"}, now)
        by_key = {u.key: u for u in units}
        self.assertEqual(set(by_key.keys()), {"sonarr:season:10:2", "sonarr:episode:201"})
        self.assertEqual(by_key["sonarr:season:10:2"].kind, "season")
        self.assertEqual(by_key["sonarr:season:10:2"].episode_count, 2)
        self.assertLess(by_key["sonarr:season:10:2"].age_days, 2.0)  # uses newest episode airDate!
        self.assertEqual(by_key["sonarr:episode:201"].kind, "episode")

    def test_queue_guard_and_budget_enforced(self):
        with tempfile.TemporaryDirectory() as td:
            store = H.StateStore(os.path.join(td, "test.db"))
            metrics = H.Metrics()
            now = H.parse_iso_utc("2026-12-16T12:00:00Z")

            radarr = MagicMock(spec=H.ArrClient)
            radarr.name = "radarr"
            radarr.enabled.return_value = True
            radarr.indexers_healthy.return_value = (True, "")
            # 12 queued items >= max_queue_depth (10) -> must skip searches!
            radarr.get_queue.return_value = [{"movieId": i} for i in range(1, 13)]
            radarr.req.return_value = [
                {"id": 551, "title": "New Movie", "year": 2026, "monitored": True, "hasFile": False, "isAvailable": True, "digitalRelease": "2026-12-15T00:00:00Z"}
            ]

            res = H.run_tick(
                radarr, None, store, metrics,
                media_path=td, min_free_gb=0.0, max_queue_depth=10,
                radarr_budget=3, sonarr_budget=3, dry_run=False, now=now,
            )
            self.assertEqual(res["radarr"]["status"], "skipped_queue_full")
            self.assertEqual(metrics.skipped_total[("radarr", "queue_full")], 1)

            # Now queue drops to 1 and we have 5 missing movies -> budget caps at 3!
            radarr.get_queue.return_value = [{"movieId": 999}]
            radarr.req.side_effect = [
                [
                    {"id": i, "title": f"Movie {i}", "year": 2026, "monitored": True, "hasFile": False, "isAvailable": True, "digitalRelease": f"2026-12-{10+i:02d}T00:00:00Z"}
                    for i in range(1, 6)
                ],
                {"id": 1001}, {"id": 1002}, {"id": 1003},
            ]
            res2 = H.run_tick(
                radarr, None, store, metrics,
                media_path=td, min_free_gb=0.0, max_queue_depth=10,
                radarr_budget=3, sonarr_budget=3, dry_run=False, now=now,
            )
            self.assertEqual(res2["radarr"]["status"], "ok")
            self.assertEqual(len(res2["radarr"]["triggered"]), 3)
            self.assertEqual(metrics.searches_total[("radarr", "hot")], 3)
            # Metrics text renders cleanly
            prom = metrics.render_prometheus()
            self.assertIn('missing_hunter_searches_total{app="radarr",tier="hot"} 3', prom)
            store.close()


if __name__ == "__main__":
    unittest.main()
