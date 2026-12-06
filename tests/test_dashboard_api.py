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
        )
        ov = svc.get_overview()
        self.assertTrue(ov["ok"])
        if dash_api.yaml is not None:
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

    def test_settings_and_comms_rules_preserve_foreign_config_and_soul(self):
        if dash_api.yaml is None:
            self.skipTest("PyYAML not installed in local test interpreter")

        soul_before = hashlib.sha256((self.home / "SOUL.md").read_bytes()).hexdigest()
        svc = dash_api.LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )

        # Update Lookout settings
        svc.update_settings({
            "mode": "full",
            "quiet_hours": "23:00-07:00",
            "proposal_expire_days": 14,
            "adaptive_silence": False,
            "telegram_inline_buttons": False,
            "notify_channel": "telegram",
            "max_pushes_per_day": 12,
        })
        ov = svc.get_overview()
        self.assertEqual(ov["lookout"]["mode"], "full")
        self.assertEqual(ov["lookout"]["quiet_hours"], "23:00-07:00")
        self.assertEqual(ov["lookout"]["proposal_expire_days"], 14)
        self.assertFalse(ov["lookout"]["adaptive_silence"])
        self.assertFalse(ov["lookout"]["telegram_inline_buttons"])
        self.assertEqual(ov["lookout"]["notify_channel"], "telegram")
        self.assertEqual(ov["lookout"]["max_pushes_per_day"], 12)

        # Invalid settings rejected cleanly
        with self.assertRaises(ValueError):
            svc.update_settings({"mode": "destroy"})
        with self.assertRaises(ValueError):
            svc.update_settings({"quiet_hours": "99:99-00:00"})

        # Update Comms VIP, Ignore & Calendar rules
        svc.update_comms_rule("vip", "add", "doctor@clinic.example")
        svc.update_comms_rule("ignore", "add", "@promo.example")
        svc.update_comms_rule("calendar", "add", "family@group.calendar.google.com")
        ov2 = svc.get_overview()
        self.assertIn("doctor@clinic.example", ov2["comms"]["vip_senders"])
        self.assertIn("@promo.example", ov2["comms"]["ignore_senders"])
        self.assertIn("family@group.calendar.google.com", ov2["comms"]["calendar_ids"])

        svc.update_comms_rule("vip", "remove", "doctor@clinic.example")
        svc.update_comms_rule("calendar", "remove", "family@group.calendar.google.com")
        ov3 = svc.get_overview()
        self.assertNotIn("doctor@clinic.example", ov3["comms"]["vip_senders"])
        self.assertEqual(ov3["comms"]["calendar_ids"], ["primary"])

        # Toggle Stage 2 opt-in AI header triage & per-scan cap
        self.assertFalse(ov3["comms"]["llm_triage"])
        res_tr = svc.update_comms_triage(enabled=True, max_per_scan=8)
        self.assertTrue(res_tr["ok"])
        self.assertTrue(res_tr["llm_triage"])
        self.assertEqual(res_tr["max_llm_triage_per_scan"], 8)
        ov4 = svc.get_overview()
        self.assertTrue(ov4["comms"]["llm_triage"])
        self.assertEqual(ov4["comms"]["max_llm_triage_per_scan"], 8)
        with self.assertRaises(ValueError):
            svc.update_comms_triage(max_per_scan=0)
        with self.assertRaises(ValueError):
            svc.update_comms_triage(max_per_scan=99)
        svc.update_comms_triage(enabled=False)
        self.assertFalse(svc.get_overview()["comms"]["llm_triage"])

        # Foreign config keys & SOUL.md untouched!
        raw_after = dash_api.yaml.safe_load((self.home / "config.yaml").read_text(encoding="utf-8"))
        self.assertEqual(raw_after["model"]["default"], "local-test-model")
        self.assertTrue(raw_after["plugins"]["entries"]["hermes-lookout"]["allow_gateway_injection"])
        self.assertEqual(hashlib.sha256((self.home / "SOUL.md").read_bytes()).hexdigest(), soul_before)

    def test_readonly_calendar_discovery_and_warmup_never_mutate_token(self):
        token_file = self.home / "google_token.json"
        token_payload = json.dumps({
            "token": "valid-tok",
            "expiry": (self.now + timedelta(hours=2)).isoformat(),
            "scopes": ["https://www.googleapis.com/auth/calendar"],
        })
        token_file.write_text(token_payload, encoding="utf-8")

        seen: list[tuple[str, str]] = []

        class _FakeResp:
            def __init__(self, body: str) -> None:
                self._b = body.encode("utf-8")
            def read(self, _n: int = -1) -> bytes:
                return self._b
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return False

        def _fake_opener(req, timeout=15):
            seen.append((req.get_method(), req.full_url))
            return _FakeResp(json.dumps({
                "items": [
                    {"id": "alice@example.org", "summary": "Alice", "primary": True, "accessRole": "owner"},
                    {"id": "fam@group.calendar.google.com", "summary": "Family", "accessRole": "reader"},
                ]
            }))

        svc = dash_api.LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            calendar_discover_fn=lambda home, **kw: dash_api._discover_google_calendars_readonly(home, opener=_fake_opener, **kw),
            warmup_fn=lambda _h, _s: ([{"email": "coach@club.example", "name": "Coach", "count": 4}], 50, "himalaya", None),
        )
        cal_res = svc.discover_calendars()
        self.assertTrue(cal_res["ok"])
        self.assertEqual(len(cal_res["calendars"]), 2)
        self.assertTrue(cal_res["calendars"][0]["active"])
        self.assertFalse(cal_res["calendars"][1]["active"])
        self.assertEqual(seen[0][0], "GET")
        self.assertEqual(token_file.read_text(encoding="utf-8"), token_payload)

        warm_res = svc.run_contact_warmup()
        self.assertTrue(warm_res["ok"])
        self.assertEqual(warm_res["candidates"][0]["email"], "coach@club.example")


if __name__ == "__main__":
    unittest.main()
