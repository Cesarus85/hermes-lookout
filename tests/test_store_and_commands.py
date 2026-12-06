"""Tests for SQLite ledger concurrency, max-hold expiration, and /proactive commands."""

from __future__ import annotations

import concurrent.futures
from pathlib import Path
import tempfile
import unittest

from tests._loader import load_plugin_package

pkg = load_plugin_package()
from hermes_proactive_pkg.commands import ProactiveController
from hermes_proactive_pkg.config import load_proactive_config
from hermes_proactive_pkg.store import ProactiveStore


class TestStoreAndCommands(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name) / "plugin-data" / "hermes-proactive"
        self.store = ProactiveStore(data_dir=self.data_dir)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_concurrent_delivery_cap_never_exceeds_budget(self):
        # 12 concurrent ticks racing against a daily cap of 4 must deliver exactly 4 and hold 8.
        day_start = 1_700_000_000
        now_ts = day_start + 3600

        def _worker(i: int) -> str:
            dec = self.store.evaluate_delivery(
                target_key="telegram",
                job_id=f"job-{i}",
                job_name=f"Job {i}",
                body=f"Update {i}",
                daily_cap=4,
                is_quiet=False,
                max_hold_hours=12,
                max_digest_items=5,
                local_day_start_ts=day_start,
                commit_changes=True,
                now_ts=now_ts,
            )
            return dec.action

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            actions = list(pool.map(_worker, range(12)))

        self.assertEqual(actions.count("deliver"), 4)
        self.assertEqual(actions.count("hold"), 8)

    def test_max_hold_age_expires_stale_items_without_silent_vanish(self):
        day_start = 1_700_000_000
        # Hold an item during quiet hours at t0
        dec_hold = self.store.evaluate_delivery(
            target_key="telegram",
            job_id="job-old",
            job_name="Old Night Job",
            body="Old update",
            daily_cap=6,
            is_quiet=True,
            max_hold_hours=12,
            max_digest_items=5,
            local_day_start_ts=day_start,
            commit_changes=True,
            now_ts=day_start + 100,
        )
        self.assertEqual(dec_hold.action, "hold")

        # 15 hours later -> old item expires and is reported in expired_count
        dec_later = self.store.evaluate_delivery(
            target_key="telegram",
            job_id="job-new",
            job_name="Fresh Job",
            body="Fresh update",
            daily_cap=6,
            is_quiet=False,
            max_hold_hours=12,
            max_digest_items=5,
            local_day_start_ts=day_start + 15 * 3600,
            commit_changes=True,
            now_ts=day_start + 15 * 3600 + 60,
        )
        self.assertEqual(dec_later.action, "deliver")
        self.assertEqual(len(dec_later.held_items), 0)
        self.assertEqual(dec_later.expired_count, 1)

    def test_slash_commands_declines_repeats_budget(self):
        mode_holder = {"mode": "suggest"}
        cleared = {"count": 0}
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(mode_holder),
            set_mode=lambda m: mode_holder.__setitem__("mode", m),
            profile_name_provider=lambda: "work",
            on_clear_runtime=lambda: cleared.__setitem__("count", cleared["count"] + 1),
            native_cards_detector=lambda: False,
        )

        did = self.store.record_decline(
            fingerprint="abc",
            target_key="telegram",
            schedule_norm="interval:3600s",
            prompt_norm="watch stock",
            summary="Stock watch",
        )
        self.assertIn("Stock watch", ctrl.handle_slash("declines list"))
        self.assertIn("removed", ctrl.handle_slash(f"declines forget {did}"))
        self.assertIn("No active", ctrl.handle_slash("declines list"))

        self.store.record_repeat_observation(job_id="j1", job_name="Watch", fingerprint="fp1", threshold=3)
        self.assertIn("j1", ctrl.handle_slash("repeats list"))
        self.assertIn("Reset repeat streak", ctrl.handle_slash("repeats reset j1"))

        self.assertIn("Delivery Budget", ctrl.handle_slash("budget"))
        self.assertIn("Reset today's delivery budget", ctrl.handle_slash("budget reset"))

        self.assertIn("off", ctrl.handle_slash("off"))
        self.assertEqual(mode_holder["mode"], "off")
        self.assertEqual(cleared["count"], 1)


if __name__ == "__main__":
    unittest.main()
