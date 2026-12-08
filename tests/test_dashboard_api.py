"""Unit tests for Phase 4: Shared Web Dashboard & Native Desktop API (v0.9.0)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from tests._loader import PLUGIN_ROOT, load_plugin_package

pkg = load_plugin_package()
from hermes_lookout_pkg.store import ProactiveStore


def _load_dashboard_api():
    api_path = PLUGIN_ROOT / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_lookout_dashboard_api_test", api_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dash_api = _load_dashboard_api()


class TestLookoutDashboardApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "profile_home"
        self.home.mkdir(parents=True)
        (self.home / "SOUL.md").write_text("# Untouched Soul\n", encoding="utf-8")
        (self.home / "config.yaml").write_text(
            "model:\n"
            "  default: local-test-model\n"
            "plugins:\n"
            "  enabled:\n"
            "    - hermes-lookout\n"
            "    - hermes-lookout-comms\n"
            "  entries:\n"
            "    hermes-lookout:\n"
            "      allow_gateway_injection: true\n"
            "      settings:\n"
            "        mode: suggest\n"
            "        background_radar:\n"
            "          enabled: true\n"
            "          notify_via_gateway: true\n"
            "          notify_channel: both\n"
            "          max_pushes_per_day: 20\n"
            "    hermes-lookout-comms:\n"
            "      settings:\n"
            "        mode: active\n"
            "        mail:\n"
            "          account: personal\n"
            "          realtime_idle: true\n"
            "          vip_senders:\n"
            "            - '@school.example'\n",
            encoding="utf-8",
        )
        self.sample_cfg = {
            "model": {"default": "local-test-model"},
            "plugins": {
                "enabled": ["hermes-lookout", "hermes-lookout-comms"],
                "entries": {
                    "hermes-lookout": {
                        "allow_gateway_injection": True,
                        "settings": {
                            "mode": "suggest",
                            "background_radar": {
                                "enabled": True,
                                "notify_via_gateway": True,
                                "notify_channel": "both",
                                "max_pushes_per_day": 20,
                            },
                        },
                    },
                    "hermes-lookout-comms": {
                        "settings": {
                            "mode": "active",
                            "mail": {
                                "account": "personal",
                                "realtime_idle": True,
                                "vip_senders": ["@school.example"],
                            },
                        },
                    },
                },
            },
        }
        self.now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
        self.store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-lookout")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_manifest_and_static_assets_present_and_valid(self):
        manifest = json.loads((PLUGIN_ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "hermes-lookout")
        self.assertEqual(manifest["api"], "plugin_api.py")
        self.assertTrue((PLUGIN_ROOT / "dashboard" / manifest["entry"]).is_file())
        self.assertTrue((PLUGIN_ROOT / "dashboard" / manifest["css"]).is_file())
        self.assertTrue((PLUGIN_ROOT / "desktop" / "plugin.js").is_file())

    def test_overview_triage_actions_declines_and_ttl(self):
        now_ts = int(self.now.timestamp())
        p1 = self.store.upsert_proposal(
            fingerprint="dash-p1",
            source="mail",
            title="VIP Mail: School Meeting",
            reason="Unread VIP email",
            suggested_action="Add to Calendar",
            priority="high",
            now_ts=now_ts,
        )
        p2 = self.store.upsert_proposal(
            fingerprint="dash-p2",
            source="cron_health",
            title="Failed cron job: Backup",
            reason="3 failures",
            suggested_action="Inspect logs",
            priority="high",
            now_ts=now_ts,
        )
        # Old item (10 days old) -> auto-expires via 7d default TTL on get_overview()
        p_stale = self.store.upsert_proposal(
            fingerprint="dash-stale",
            source="mail",
            title="Stale Proposal",
            reason="Old",
            suggested_action="Check",
            now_ts=now_ts - 10 * 86400,
        )
        assert p1 is not None and p2 is not None and p_stale is not None
        self.store.record_radar_push(target_key="telegram:1", proposal_ids=[p1], now_ts=now_ts)

        svc = dash_api.LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            config_provider=lambda: self.sample_cfg,
        )
        ov = svc.get_overview()
        self.assertTrue(ov["ok"])
        self.assertEqual(ov["lookout"]["mode"], "suggest")
        self.assertEqual(ov["comms"]["vip_senders"], ["@school.example"])
        self.assertEqual(ov["lookout"]["pushes_today"], 1)
        self.assertEqual(ov["lookout"]["unanswered_pushes"], 1)
        self.assertEqual(ov["counts"]["open"], 2)
        self.assertEqual(len(ov["inbox"]["history"]), 1)
        self.assertEqual(ov["inbox"]["history"][0]["state"], "expired")

        # 1. Snooze p1 for 2h -> moves from open to snoozed & resets unanswered_pushes to 0!
        res_sn = svc.proposal_action(p1, "snooze", "2h")
        self.assertTrue(res_sn["ok"])
        ov2 = svc.get_overview()
        self.assertEqual(ov2["counts"]["open"], 1)
        self.assertEqual(ov2["counts"]["snoozed"], 1)
        self.assertEqual(ov2["lookout"]["unanswered_pushes"], 0)

        # 2. Decline p2 -> creates remembered decline, then forget it
        res_dec = svc.proposal_action(p2, "decline")
        self.assertTrue(res_dec["ok"])
        ov3 = svc.get_overview()
        self.assertEqual(ov3["counts"]["declines"], 1)
        dec_id = ov3["declines"][0]["id"]
        self.assertTrue(svc.forget_decline(dec_id)["ok"])
        self.assertEqual(svc.get_overview()["counts"]["declines"], 0)

        # 3. Invalid action / unknown ID raise proper errors
        with self.assertRaises(ValueError):
            svc.proposal_action(p1, "drop_database")
        with self.assertRaises(LookupError):
            svc.proposal_action(99999, "dismiss")

    def test_dashboard_never_rewrites_config_yaml_or_imports_yaml(self):
        # Dashboard API must never import PyYAML or expose config.yaml mutation helpers/routes
        self.assertFalse(hasattr(dash_api, "yaml"))
        self.assertFalse(hasattr(dash_api.LookoutDashboardService, "update_settings"))
        self.assertFalse(hasattr(dash_api.LookoutDashboardService, "update_comms_rule"))
        self.assertFalse(hasattr(dash_api.LookoutDashboardService, "update_comms_triage"))
        if dash_api.router is not None:
            route_paths = {getattr(r, "path", "") for r in dash_api.router.routes}
            self.assertNotIn("/settings", route_paths)
            self.assertNotIn("/comms/rules", route_paths)
            self.assertNotIn("/comms/triage", route_paths)

        soul_before = hashlib.sha256((self.home / "SOUL.md").read_bytes()).hexdigest()
        cfg_before = hashlib.sha256((self.home / "config.yaml").read_bytes()).hexdigest()

        now_ts = int(self.now.timestamp())
        pid = self.store.upsert_proposal(
            fingerprint="ro-cfg-p1",
            source="mail",
            title="Check invoice",
            reason="Unread mail",
            suggested_action="Review",
            now_ts=now_ts,
        )
        assert pid is not None

        svc = dash_api.LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            config_provider=lambda: self.sample_cfg,
        )
        ov = svc.get_overview()
        self.assertEqual(ov["lookout"]["mode"], "suggest")
        self.assertEqual(ov["lookout"]["max_pushes_per_day"], 20)
        self.assertEqual(ov["comms"]["mode"], "active")
        self.assertTrue(svc.proposal_action(pid, "decline")["ok"])

        # Both config.yaml and SOUL.md stay 100% byte-for-byte untouched!
        self.assertEqual(hashlib.sha256((self.home / "config.yaml").read_bytes()).hexdigest(), cfg_before)
        self.assertEqual(hashlib.sha256((self.home / "SOUL.md").read_bytes()).hexdigest(), soul_before)

    def test_readonly_calendar_discovery_and_warmup_delegate_without_reading_token_files(self):
        # Verify LookoutDashboardService never needs or touches any credential/token file on disk
        def _fake_discover(_home, **_kw):
            return (
                [
                    {"id": "alice@example.org", "summary": "Alice", "primary": "true", "access_role": "owner"},
                    {"id": "fam@group.calendar.google.com", "summary": "Family", "primary": "false", "access_role": "reader"},
                ],
                None,
            )

        svc = dash_api.LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            config_provider=lambda: self.sample_cfg,
            calendar_discover_fn=_fake_discover,
            warmup_fn=lambda _h, _s: ([{"email": "coach@club.example", "name": "Coach", "count": 4}], 50, "himalaya", None),
        )
        cal_res = svc.discover_calendars()
        self.assertTrue(cal_res["ok"])
        self.assertEqual(len(cal_res["calendars"]), 2)
        self.assertTrue(cal_res["calendars"][0]["active"])
        self.assertFalse(cal_res["calendars"][1]["active"])
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), ["SOUL.md", "config.yaml"])

        warm_res = svc.run_contact_warmup()
        self.assertTrue(warm_res["ok"])
        self.assertEqual(warm_res["candidates"][0]["email"], "coach@club.example")

        # Without companion installed and no injected discover fn, fails gracefully with Hermes auth guidance
        svc_plain = dash_api.LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )
        cal_missing = svc_plain.discover_calendars()
        self.assertFalse(cal_missing["ok"])
        self.assertIn("hermes auth add", cal_missing["error"])


if __name__ == "__main__":
    unittest.main()
