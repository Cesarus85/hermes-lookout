"""Deep v1.1.0 tests for hermes-lookout:
1. Cross-device overnight / silent background catch-up
2. Cron efficiency / low-yield idle-noise detector & saved-interruptions metric
3. Radar pattern hardening (quoted/forwarded stripping, self-obligation override,
   international date/time canonicalization) & comms source_health bridge
4. Dashboard API overview & settings parity
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(_ROOT.parent))


def _load_pkg():
    pkg_name = "hermes_lookout_v110_test"
    if pkg_name in sys.modules:
        return sys.modules[pkg_name]
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        _ROOT / "__init__.py",
        submodule_search_locations=[str(_ROOT)],
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    spec.loader.exec_module(mod)
    return mod


_load_pkg()
from hermes_lookout_v110_test.background_radar import BackgroundRadar
from hermes_lookout_v110_test.commands import ProactiveController
from hermes_lookout_v110_test.config import load_proactive_config
from hermes_lookout_v110_test.delivery_gate import DeliveryGate
from hermes_lookout_v110_test.normalize import (
    date_markers_conflict,
    extract_canonical_date_markers,
    strip_quoted_and_forwarded_text,
)
from hermes_lookout_v110_test.store import ProactiveStore


def _load_plugin_api():
    spec = importlib.util.spec_from_file_location(
        "lookout_plugin_api_v110",
        _ROOT / "dashboard" / "plugin_api.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestV110Features(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "cron").mkdir(parents=True, exist_ok=True)
        self.store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-lookout")
        self.clock = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
        self.raw_cfg: dict = {
            "mode": "suggest",
            "delivery_gate": {
                "enabled": True,
                "daily_cap_per_target": 6,
                "quiet_hours": "22:00-07:30",
                "repeat_threshold": 3,
            },
            "background_radar": {
                "enabled": True,
                "sources": ["cron_health", "recent_sessions"],
                "desktop_nudge_on_chat": True,
                "overnight_catchup": True,
                "low_yield_min_runs": 10,
                "low_yield_max_novel_ratio": 0.15,
            },
        }

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _write_jobs(self, jobs: list[dict]) -> None:
        (self.home / "cron" / "jobs.json").write_text(
            json.dumps({"jobs": jobs}, indent=2),
            encoding="utf-8",
        )

    def _make_radar(self) -> BackgroundRadar:
        return BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.raw_cfg),
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.clock,
        )

    # ── Feature 2: Cross-Device Overnight / Silent Background Catch-up ────

    def test_overnight_catchup_cross_device_one_shot_and_poller_filtering(self) -> None:
        radar = self._make_radar()

        # 1. Very first interactive turn on Desktop at 21:00 -> sets baseline only (0 noise)
        self.clock = datetime(2026, 12, 6, 21, 0, tzinfo=timezone.utc)
        first = radar.on_pre_llm_call_nudge(session_id="s1", user_message="Good night", platform="desktop")
        self.assertIsNone(first)

        # Overnight jobs run at 03:00 (silent local agent job), 05:00 (telegram agent job),
        # and 07:58 (high-frequency 2m no_agent script poller -> MUST be ignored!)
        self._write_jobs([
            {
                "id": "job-proto",
                "name": "Overnight Prototype Builder",
                "enabled": True,
                "no_agent": False,
                "deliver": "local",
                "last_status": "ok",
                "last_run_at": "2026-12-07T03:00:00+00:00",
                "schedule": {"kind": "cron", "expr": "0 3 * * *"},
            },
            {
                "id": "job-tg",
                "name": "Telegram Morning Digest",
                "enabled": True,
                "no_agent": False,
                "deliver": "origin",
                "origin": {"platform": "telegram"},
                "last_status": "ok",
                "last_run_at": "2026-12-07T05:00:00+00:00",
                "schedule": {"kind": "cron", "expr": "0 5 * * *"},
            },
            {
                "id": "job-poller",
                "name": "Family Intercom Watcher",
                "enabled": True,
                "no_agent": True,
                "deliver": "origin",
                "last_status": "ok",
                "last_run_at": "2026-12-07T07:58:00+00:00",
                "schedule": {"kind": "interval", "minutes": 2},
            },
        ])

        # Also simulate a quiet-hours held delivery at 06:15
        held_ts = int(datetime(2026, 12, 7, 6, 15, tzinfo=timezone.utc).timestamp())
        self.store.evaluate_delivery(
            target_key="telegram",
            job_id="job-quiet",
            job_name="Early Finance Ping",
            body="Market snapshot",
            daily_cap=6,
            is_quiet=True,
            max_hold_hours=12,
            max_digest_items=5,
            local_day_start_ts=int(datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc).timestamp()),
            commit_changes=True,
            now_ts=held_ts,
        )

        # 2. Passive surfaces (api_server / cron) & slash commands must NEVER trigger or consume catch-up!
        self.clock = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
        self.assertIsNone(radar.on_pre_llm_call_nudge(session_id="car", user_message="Hey", platform="api_server"))
        self.assertIsNone(radar.on_pre_llm_call_nudge(session_id="s2", user_message="/lookout status", platform="telegram"))

        # 3. User wakes up on Telegram -> sees silent local job + held delivery, NOT same-platform Telegram job, NOT 2m poller!
        res_tg = radar.on_pre_llm_call_nudge(session_id="tg1", user_message="What's next today?", platform="telegram")
        self.assertIsNotNone(res_tg)
        ctx = res_tg["context"]
        self.assertIn("Overnight Prototype Builder", ctx)
        self.assertIn("Early Finance Ping", ctx)
        self.assertNotIn("Family Intercom Watcher", ctx)
        self.assertNotIn("Telegram Morning Digest", ctx)  # already delivered on telegram!

        # 4. Immediate follow-up turn -> strictly one-shot, ZERO repeat!
        self.clock = datetime(2026, 12, 7, 8, 2, tzinfo=timezone.utc)
        self.assertIsNone(radar.on_pre_llm_call_nudge(session_id="tg1", user_message="Thanks!", platform="telegram"))

        # 5. Later, Telegram-only job runs again at 09:00 and user switches to Desktop at 09:05 -> cross-device awareness fires once!
        self._write_jobs([
            {
                "id": "job-tg",
                "name": "Telegram Morning Digest",
                "enabled": True,
                "no_agent": False,
                "deliver": "origin",
                "origin": {"platform": "telegram"},
                "last_status": "ok",
                "last_run_at": "2026-12-07T09:00:00+00:00",
                "schedule": {"kind": "cron", "expr": "0 9 * * *"},
            },
        ])
        self.clock = datetime(2026, 12, 7, 9, 5, tzinfo=timezone.utc)
        res_desk = radar.on_pre_llm_call_nudge(session_id="desk2", user_message="Morning", platform="desktop")
        self.assertIsNotNone(res_desk)
        self.assertIn("Telegram Morning Digest", res_desk["context"])
        self.assertIn("delivered on telegram", res_desk["context"])

        # 6. Turning overnight_catchup off disables it completely
        self.raw_cfg["background_radar"]["overnight_catchup"] = False
        self._write_jobs([
            {
                "id": "job-proto",
                "name": "Overnight Prototype Builder",
                "enabled": True,
                "no_agent": False,
                "deliver": "local",
                "last_status": "ok",
                "last_run_at": "2026-12-07T10:00:00+00:00",
                "schedule": {"kind": "cron", "expr": "0 10 * * *"},
            },
        ])
        self.clock = datetime(2026, 12, 7, 10, 5, tzinfo=timezone.utc)
        self.assertIsNone(radar.on_pre_llm_call_nudge(session_id="tg2", user_message="Hi", platform="telegram"))

    # ── Feature 3: Cron Efficiency / Low-Yield Detector & Saved Metrics ───

    def test_low_yield_cron_detector_saved_interruptions_and_auto_resolve(self) -> None:
        noisy_job = {
            "id": "job-noisy",
            "name": "Promise Chat Scanner",
            "enabled": True,
            "no_agent": False,
            "deliver": "telegram",
            "schedule": {"kind": "cron", "expr": "0 */2 * * *"},
        }
        healthy_job = {
            "id": "job-healthy",
            "name": "Useful Briefing",
            "enabled": True,
            "no_agent": False,
            "deliver": "telegram",
            "schedule": {"kind": "cron", "expr": "0 7 * * *"},
        }
        script_job = {
            "id": "job-script",
            "name": "Plain Python Poller",
            "enabled": True,
            "no_agent": True,
            "deliver": "telegram",
            "schedule": {"kind": "interval", "minutes": 5},
        }
        self._write_jobs([noisy_job, healthy_job, script_job])

        # Drive DeliveryGate with realistic runs for job-noisy:
        # 1 novel + 2 repeats (delivered, streak=3 notice) + 8 repeat-muted + 3 self-[SILENT] + 1 quiet hold
        cur_exec = {"exec": SimpleNamespace(job_id="job-noisy", job_name="Promise Chat Scanner")}
        gate = DeliveryGate(
            store=self.store,
            get_config=lambda: load_proactive_config(self.raw_cfg),
            cron_execution_provider=lambda: cur_exec["exec"],
            delivery_platforms_provider=lambda _jid=None: ["telegram"],
            tool_error_provider=lambda _sid: False,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.clock,
        )

        # Simulate 11 identical outputs across 3 days (daytime 10:00 so quiet hours don't block first 3)
        base = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
        for i in range(11):
            self.clock = base + timedelta(hours=i * 3)
            # Keep daytime (10:00..19:00) for repeat test
            self.clock = self.clock.replace(hour=10 + (i % 6))
            out = gate.transform_cron_output(response_text="No open promises found today.", session_id=f"c{i}")
            if i >= 3:
                self.assertEqual(out, "[SILENT]")
        # Plus 12 self-[SILENT] outputs so novel ratio <= 15% (3 / 23 = 13%)
        for i in range(12):
            self.clock = base + timedelta(days=1, hours=i % 8)
            out = gate.transform_cron_output(response_text="[SILENT]", session_id=f"s{i}")
            self.assertIsNone(out)
        # Plus 2 quiet-hours holds (at 23:00)
        for i in range(2):
            self.clock = datetime(2026, 12, 6, 23, 10 + i, tzinfo=timezone.utc)
            out = gate.transform_cron_output(response_text=f"Unique late update {i} xyz", session_id=f"q{i}")
            self.assertEqual(out, "[SILENT]")

        # Healthy job: 10 novel distinct deliveries across days (high yield -> must NOT be flagged)
        cur_exec["exec"] = SimpleNamespace(job_id="job-healthy", job_name="Useful Briefing")
        for i in range(10):
            self.clock = datetime(2026, 12, 3 + (i // 3), 10 + (i % 3), 0, tzinfo=timezone.utc)
            gate.transform_cron_output(response_text=f"Distinct topic alpha_{i}_beta_{i*7}", session_id=f"h{i}")

        self.clock = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        eff = self.store.cron_efficiency_stats(since_ts=int(self.clock.timestamp()) - 7 * 86400)
        self.assertEqual(eff["by_job"]["job-noisy"]["repeat_muted"], 8)
        self.assertEqual(eff["by_job"]["job-noisy"]["self_silent"], 12)
        self.assertEqual(eff["by_job"]["job-noisy"]["held_or_flushed"], 2)
        self.assertEqual(eff["totals"]["saved_interruptions"], 10)  # 8 repeat-muted + 2 quiet-held

        # Radar scan flags ONLY job-noisy, NOT job-healthy or job-script
        radar = self._make_radar()
        report = radar.run_scan(force=True)
        open_props = self.store.list_proposals(state="open")
        low_yield_titles = [p["title"] for p in open_props if "Low-yield" in p["title"]]
        self.assertEqual(low_yield_titles, ["Low-yield cron job: Promise Chat Scanner"])
        self.assertEqual(len(report.created_ids), 1)

        # Status displays saved interruptions (7d)
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.raw_cfg),
            set_mode=lambda m: None,
            profile_name_provider=lambda: "test",
            on_clear_runtime=lambda: None,
            radar=radar,
            now_provider=lambda: self.clock,
        )
        status_txt = ctrl.format_status()
        self.assertIn("Saved interruptions (7d): `10` (8 repeat-muted, 2 quiet/cap-held)", status_txt)
        self.assertIn("catchup=on", status_txt)

        # Auto-resolve when user pauses/switches job to no_agent
        noisy_job["no_agent"] = True
        self._write_jobs([noisy_job, healthy_job, script_job])
        report2 = radar.run_scan(force=True)
        self.assertEqual(report2.resolved_count, 1)
        self.assertEqual(self.store.list_proposals(state="open"), [])

    # ── Feature 4: Radar Pattern & International Date/Duplicate Hardening ─

    def test_quoted_forwarded_stripping_and_self_obligation_override(self) -> None:
        # 1. Pure quoted/forwarded text stripped cleanly
        fwd = (
            "Bitte nur kurz speichern.\n\n"
            "---------- Forwarded message ---------\n"
            "From: airline@example.com\n"
            "Flug am Freitag nach London, Deadline am 12.12.!"
        )
        self.assertEqual(strip_quoted_and_forwarded_text(fwd), "Bitte nur kurz speichern.")

        quoted = "> Ich muss bis Montag die Steuer abgeben\n> Flug am Dienstag\n\nAlles klar, danke!"
        self.assertEqual(strip_quoted_and_forwarded_text(quoted), "Alles klar, danke!")

        code_msg = "Schau dir das Beispiel an:\n```\n# deadline is tomorrow, flight on Monday\n```"
        self.assertEqual(strip_quoted_and_forwarded_text(code_msg), "Schau dir das Beispiel an:")

        # 2. Verify inside real _scan_recent_sessions (SQLite state.db read-only)
        db_path = self.home / "state.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, started_at INTEGER);
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, tool_name TEXT, content TEXT);
            """
        )
        now_ts = int(self.clock.timestamp())
        conn.execute("INSERT INTO sessions VALUES ('s1', 'telegram', ?)", (now_ts - 600,))
        # Message 1: Commitment ONLY inside forwarded mail -> MUST be ignored!
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s1', 'user', '', ?)",
            (fwd,),
        )
        # Message 2: Pure third-party gossip -> MUST be ignored!
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s1', 'user', '', ?)",
            ("Mein Kollege hat am Freitag einen Flug nach Paris.",),
        )
        # Message 3: Third-party mentioned BUT user has explicit self-obligation -> MUST be detected!
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s1', 'user', '', ?)",
            ("Ich muss am Freitag einen Freund vom Flughafen abholen.",),
        )
        # Message 4: User commitment BEFORE a quote block -> MUST still be detected!
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s1', 'user', '', ?)",
            ("Darf ich nicht vergessen: Steuererklärung einreichen!\n\n> Alte Notiz ohne Bezug",),
        )
        conn.commit()
        conn.close()

        radar = self._make_radar()
        found, err = radar._scan_recent_sessions(
            home=self.home,
            jobs=[],
            lookback_hours=24,
            now_ts=now_ts,
            similarity_threshold=0.78,
        )
        self.assertIsNone(err)
        titles = [c.title for c in found]
        self.assertEqual(len(titles), 2, f"Expected exactly 2 proposals, got: {titles}")
        combined = " | ".join(titles)
        self.assertIn("Flughafen abholen", combined)
        self.assertIn("Steuererklärung", combined)
        self.assertNotIn("Paris", combined)
        self.assertNotIn("London", combined)

    def test_canonical_international_dates_and_source_health_dedup(self) -> None:
        # Cross-format equivalence
        m_iso = extract_canonical_date_markers("Arzttermin 2026-12-12 09:30")
        m_de = extract_canonical_date_markers("Arzttermin 12.12. 9.30am")
        m_word = extract_canonical_date_markers("Arzttermin 12. Dezember 09:30")
        m_slash = extract_canonical_date_markers("Arzttermin 12/12 9:30 am")
        m_en = extract_canonical_date_markers("Arzttermin Dec 12 09:30")
        self.assertEqual(m_iso[0], frozenset({"d:12-12", "t:09:30"}))
        self.assertEqual(m_de[0], m_iso[0])
        self.assertEqual(m_word[0], m_iso[0])
        self.assertEqual(m_slash[0], m_iso[0])
        self.assertEqual(m_en[0], m_iso[0])
        self.assertFalse(date_markers_conflict(m_iso, m_de))
        self.assertFalse(date_markers_conflict(m_iso, m_word))

        # Distinct dates & distinct explicit years MUST conflict (not collapse!)
        m_2027 = extract_canonical_date_markers("Arzttermin 2027-12-12 09:30")
        self.assertTrue(date_markers_conflict(m_iso, m_2027))

        m_dec29 = extract_canonical_date_markers("Training Extra - 29. Dez.")
        m_jan04 = extract_canonical_date_markers("Training Extra - 4. Jan.")
        m_slash_eu = extract_canonical_date_markers("Training Extra - 29/12")
        self.assertEqual(m_dec29[0], m_slash_eu[0])
        self.assertTrue(date_markers_conflict(m_dec29, m_jan04))

        # Store dedup collapses cross-format same-date proposals, keeps different-date ones separate!
        self.store.upsert_proposal(
            fingerprint="fp-arzt-iso",
            source="calendar",
            title="Upcoming event soon: Arzttermin 2026-12-12",
            reason="Calendar",
            suggested_action="Check",
        )
        self.assertTrue(
            self.store.has_similar_proposal(
                title="Important mail: Arzttermin 12.12.",
                reason="Mail",
                source="mail",
            )
        )
        self.assertFalse(
            self.store.has_similar_proposal(
                title="Important mail: Arzttermin 15.12.",
                reason="Mail",
                source="mail",
            )
        )

        # Simultaneous Mail + Calendar source_health findings must NOT falsely collapse!
        radar = self._make_radar()
        p1 = radar.ingest_external_finding(
            {
                "fingerprint": "sh-mail-1",
                "source": "source_health",
                "title": "Source degraded: Email (3× failed)",
                "reason": "Email check failed 3 consecutive time(s). Last error: IMAP timeout",
                "suggested_action": "Run /comms doctor",
                "priority": "high",
            },
            allow_push=False,
        )
        p2 = radar.ingest_external_finding(
            {
                "fingerprint": "sh-cal-1",
                "source": "source_health",
                "title": "Source degraded: Calendar (3× failed)",
                "reason": "Calendar check failed 3 consecutive time(s). Last error: HTTP 500",
                "suggested_action": "Run /comms doctor",
                "priority": "high",
            },
            allow_push=False,
        )
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)
        self.assertNotEqual(p1, p2)

        # Resolving Mail resolves ONLY Mail, leaving Calendar open!
        resolved_n = radar.resolve_external_findings({"fingerprints": ["sh-mail-1"], "reason": "source_recovered:mail"})
        self.assertEqual(resolved_n, 1)
        still_open = [p["title"] for p in self.store.list_proposals(state="open") if p["source"] == "source_health"]
        self.assertEqual(still_open, ["Source degraded: Calendar (3× failed)"])

    # ── Dashboard API integration (delivery_stats_7d + comms source_health) ─

    def test_dashboard_api_exposes_saved_interruptions_and_comms_health_ro(self) -> None:
        api = _load_plugin_api()
        # Seed a muted + held delivery in ledger.db
        now_ts = int(self.clock.timestamp())
        self.store.record_delivery_suppression(
            target_key="telegram", job_id="j1", job_name="J1", state="muted", reason="repeat", now_ts=now_ts - 100
        )
        self.store.record_delivery_suppression(
            target_key="telegram", job_id="j1", job_name="J1", state="muted", reason="repeat", now_ts=now_ts - 50
        )

        # Seed a read-only comms.db with 1 degraded source
        comms_dir = self.home / "plugin-data" / "hermes-lookout-comms"
        comms_dir.mkdir(parents=True, exist_ok=True)
        cconn = sqlite3.connect(str(comms_dir / "comms.db"))
        cconn.execute(
            "CREATE TABLE source_health (source_name TEXT PRIMARY KEY, consecutive_failures INTEGER, "
            "last_error TEXT, first_failed_at INTEGER, last_failed_at INTEGER, last_ok_at INTEGER, "
            "alert_fingerprint TEXT, alerted_at INTEGER)"
        )
        cconn.execute(
            "INSERT INTO source_health VALUES ('calendar', 2, 'HTTP 429', ?, ?, ?, '', NULL)",
            (now_ts - 1800, now_ts - 60, now_ts - 7200),
        )
        cconn.commit()
        cconn.close()

        svc = api.LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.clock,
            config_provider=lambda: {
                "plugins": {
                    "enabled": ["hermes-lookout", "hermes-lookout-comms"],
                    "entries": {
                        "hermes-lookout": {"settings": {"mode": "suggest", "background_radar": {"overnight_catchup": True}}},
                        "hermes-lookout-comms": {"settings": {"mode": "active"}},
                    },
                }
            },
        )
        ov = svc.get_overview()
        self.assertEqual(ov["lookout"]["delivery_stats_7d"]["repeat_muted"], 2)
        self.assertEqual(ov["lookout"]["delivery_stats_7d"]["saved_interruptions"], 2)
        self.assertTrue(ov["lookout"]["overnight_catchup"])
        self.assertEqual(len(ov["comms"]["source_health"]), 1)
        self.assertEqual(ov["comms"]["source_health"][0]["source"], "calendar")
        self.assertTrue(ov["comms"]["source_health"][0]["degraded"])
        self.assertEqual(ov["comms"]["source_health"][0]["consecutive_failures"], 2)


if __name__ == "__main__":
    unittest.main()
