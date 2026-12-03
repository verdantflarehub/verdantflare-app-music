from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from verdantflare_music_mcp import artifacts as artifacts_mod
from verdantflare_music_mcp import content_rating as cr_mod
from verdantflare_music_mcp.artifacts import ArtifactStore
from verdantflare_music_mcp.content_rating import ContentRatingStore
from verdantflare_music_mcp.dashboard import MusicDashboard


class TestT33MusicPerfHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        cr_mod.reset_ready_cache()
        artifacts_mod.reset_ready_cache()

    def tearDown(self) -> None:
        cr_mod.reset_ready_cache()
        artifacts_mod.reset_ready_cache()
        self._tmp.cleanup()

    def test_content_rating_and_artifact_ensure_ready_once_and_failure_not_cached(self) -> None:
        db_path = self.root / "ratings.db"
        cr = ContentRatingStore(db_path)

        orig_connect = sqlite3.connect
        state = {"fail": True}

        def flaky_connect(*args, **kwargs):
            if state["fail"]:
                state["fail"] = False
                raise sqlite3.OperationalError("simulated init fail")
            return orig_connect(*args, **kwargs)

        with mock.patch("verdantflare_music_mcp.content_rating.sqlite3.connect", side_effect=flaky_connect):
            with self.assertRaises(sqlite3.OperationalError):
                cr.ensure_ready()

        before = cr_mod._RATING_DDL_INIT_COUNT
        cr.ensure_ready()
        self.assertEqual(cr_mod._RATING_DDL_INIT_COUNT, before + 1)

        # 50 hot-path calls execute 0 extra DDL
        for i in range(50):
            cr.ensure_ready()
            cr.get(f"ver-{i}")
        self.assertEqual(cr_mod._RATING_DDL_INIT_COUNT, before + 1)

        # ArtifactStore ensure_ready runs once per root
        art = ArtifactStore(self.root / "store")
        art_before = artifacts_mod._ARTIFACT_INIT_COUNT
        for _ in range(50):
            art.ensure_ready()
        self.assertEqual(artifacts_mod._ARTIFACT_INIT_COUNT, art_before + 1)

    def test_dashboard_probe_services_swr_30s_cache(self) -> None:
        probe_calls = 0
        bg_done = threading.Event()

        def fake_uncached():
            nonlocal probe_calls
            probe_calls += 1
            if probe_calls >= 2:
                time.sleep(0.05)
                bg_done.set()
            return ([{"key": "music3", "ready": True, "status": "ready", "seq": probe_calls}], [])

        dash = MusicDashboard(
            store=mock.MagicMock(),
            tasks=mock.MagicMock(),
            executor=mock.MagicMock(),
            registry=mock.MagicMock(),
            tools_schema=[],
            assets=mock.MagicMock(),
        )
        try:
            with mock.patch.object(dash, "_probe_services_uncached", side_effect=fake_uncached):
                # 1. Cold call populates cache once
                s1, _ = dash._probe_services()
                self.assertEqual(s1[0]["seq"], 1)
                self.assertEqual(probe_calls, 1)

                # 2. Subsequent calls within TTL hit cache (0 upstream probes)
                for _ in range(10):
                    s2, _ = dash._probe_services()
                    self.assertEqual(s2[0]["seq"], 1)
                self.assertEqual(probe_calls, 1)

                # 3. After TTL expires, caller gets stale snapshot immediately (< 20ms) while bg refreshes
                dash._probe_until = time.monotonic() - 1.0
                t0 = time.monotonic()
                s3, _ = dash._probe_services()
                self.assertLess(time.monotonic() - t0, 0.03)
                self.assertEqual(s3[0]["seq"], 1)

                self.assertTrue(bg_done.wait(timeout=2.0))
                time.sleep(0.02)
                s4, _ = dash._probe_services()
                self.assertEqual(s4[0]["seq"], 2)
        finally:
            dash._dashboard_pool.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
