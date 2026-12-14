"""Unit tests for v0.2 BackgroundRadar, Proposals Inbox, read-only MCP enforcement,
and length-invariant decline matching.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tests._loader import load_plugin_package

pkg = load_plugin_package()
from hermes_lookout_pkg.background_radar import BackgroundRadar
from hermes_lookout_pkg.commands import ProactiveController
from hermes_lookout_pkg.config import load_proactive_config
from hermes_lookout_pkg.store import ProactiveStore
from hermes_lookout_pkg.tools import build_lookout_inbox_handler


def _seed_state_db(path: Path, now_ts: int) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, started_at REAL);
        CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT);
        """
    )
    conn.execute("INSERT INTO sessions VALUES ('s1', 'telegram', ?)", (now_ts - 600,))
    conn.execute("INSERT INTO sessions VALUES ('s_api', 'api_server', ?)", (now_ts - 300,))
    # 1. Genuine unbacked commitment -> should produce proposal
    conn.execute(
        "INSERT INTO messages (session_id, role, content) VALUES ('s1', 'user', ?)",
        ("Ich muss unbedingt bis Montag meine Steuererklärung abgeben und vergesse das immer.",),
    )
    # 2. Explicit opt-out -> must NOT produce proposal
    conn.execute(
        "INSERT INTO messages (session_id, role, content) VALUES ('s1', 'user', ?)",
        ("Termin am Donnerstag beim Notar, bitte nicht erinnern, habe ich im Griff.",),
    )
    # 3. Third-party plan -> must NOT produce proposal
    conn.execute(
        "INSERT INTO messages (session_id, role, content) VALUES ('s1', 'user', ?)",
        ("Mein Kollege hat seinen Flug am Freitag nach Tokio.",),
    )
    # 4. Already covered by existing job -> must NOT produce proposal
    conn.execute(
        "INSERT INTO messages (session_id, role, content) VALUES ('s1', 'user', ?)",
        ("Ich vergesse immer das IT-Morgenbriefing per Mail.",),
    )
    # 5. api_server session -> must stay passive / ignored
    conn.execute(
        "INSERT INTO messages (session_id, role, content) VALUES ('s_api', 'user', ?)",
        ("Ich vergesse immer die Nova-Aufgabe am Dienstag.",),
    )
    conn.commit()
    conn.close()


class TestBackgroundRadar(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "hermes_home"
        (self.home / "cron").mkdir(parents=True)
        self.now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        self.now_ts = int(self.now.timestamp())

        (self.home / "cron" / "jobs.json").write_text(
            json.dumps({
                "jobs": [
                    {
                        "id": "job-fail",
                        "name": "OAuth Check",
                        "enabled": True,
                        "no_agent": True,
                        "failure_streak": 3,
                        "last_error": "HTTP 401 unauthorized",
                        "deliver": "telegram",
                        "schedule": {"kind": "cron", "expr": "0 8 * * *"},
                    },
                    {
                        "id": "job-ungated",
                        "name": "Slack Poller",
                        "enabled": True,
                        "no_agent": False,
                        "monitor_script": None,
                        "deliver": "all",
                        "schedule": {"kind": "interval", "minutes": 30},
                    },
                    {
                        "id": "job-brief",
                        "name": "IT-Morgenbriefing per Mail",
                        "enabled": True,
                        "no_agent": False,
                        "deliver": "local",
                        "schedule": {"kind": "cron", "expr": "0 8 * * 1-5"},
                    },
                ]
            }),
            encoding="utf-8",
        )
        _seed_state_db(self.home / "state.db", self.now_ts)

        self.store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-lookout")
        self.cfg_dict = {
            "mode": "suggest",
            "background_radar": {
                "enabled": True,
                "sources": ["cron_health", "recent_sessions", "mcp_sources"],
                "mcp_allowlist": ["calendar:list_upcoming", "mail:send_email"],
                "max_proposals_per_scan": 10,
            },
        }
        self.mcp_calls: list[tuple[str, str]] = []

        def _fake_mcp(server: str, tool: str, _args: dict):
            self.mcp_calls.append((server, tool))
            return {"ok": True, "text": "Zahnarzt am Donnerstag 15:00 ohne Puffer"}

        self.radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            call_mcp_provider=_fake_mcp,
            now_provider=lambda: self.now,
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_scan_produces_expected_readonly_proposals_and_blocks_mutating_mcp(self):
        report = self.radar.run_scan()
        self.assertEqual(report.scanned_sources, ("cron_health", "recent_sessions", "mcp_sources"))
        # Mutating MCP tool (mail:send_email) must be refused in code, never called!
        self.assertEqual(self.mcp_calls, [("calendar", "list_upcoming")])
        self.assertTrue(any("refused non-read-only MCP tool" in e for e in report.errors))

        proposals = self.store.list_proposals(state="open")
        titles = [p["title"] for p in proposals]
        self.assertTrue(any("Failed cron job: OAuth Check" in t for t in titles))
        self.assertTrue(any("Ungated agent watcher: Slack Poller" in t for t in titles))
        self.assertTrue(any("Broadcast delivery" in t and "Slack Poller" in t for t in titles))
        self.assertTrue(any("Steuererklärung" in t for t in titles))
        self.assertTrue(any("calendar (list_upcoming)" in t for t in titles))
        # Opt-out, third-party, covered job, and api_server must NOT appear!
        joined = "\n".join(titles + [p["reason"] for p in proposals])
        self.assertNotIn("Notar", joined)
        self.assertNotIn("Tokio", joined)
        self.assertNotIn("Nova-Aufgabe", joined)

        # Second scan must dedupe everything cleanly (0 new proposals)
        report2 = self.radar.run_scan()
        self.assertEqual(len(report2.created_ids), 0)
        self.assertGreaterEqual(report2.skipped_duplicates, 4)

    def test_idle_tick_noop_when_radar_disabled(self):
        self.cfg_dict["background_radar"]["enabled"] = False
        self.assertIsNone(self.radar.run_idle_tick())
        self.assertEqual(len(self.store.list_proposals(state="open")), 0)

    def test_inbox_decline_flows_into_decline_memory(self):
        self.radar.run_scan()
        proposals = self.store.list_proposals(state="open")
        target = next(p for p in proposals if "Steuererklärung" in p["title"])

        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            set_mode=lambda m: self.cfg_dict.__setitem__("mode", m),
            profile_name_provider=lambda: "personal",
            on_clear_runtime=lambda: None,
            radar=self.radar,
            set_radar_enabled=lambda val: self.cfg_dict["background_radar"].__setitem__("enabled", val),
        )
        out = ctrl.handle_slash(f"inbox decline {target['id']}")
        # L05: Decline confirmation reflects configurable decline_expire_days (default 30d), not permanent suppression.
        self.assertIn("declined; similar topics suppressed for 30 day(s)", out)
        self.assertNotIn("permanently", out.lower())
        self.assertEqual(len(self.store.list_declines()), 1)

    def test_length_invariant_decline_matching_catches_short_reproposal(self):
        # Mirrors real-world verbose declined prompt vs. short re-proposal!
        self.store.record_decline(
            fingerprint="fp-verbose-1",
            target_key="desktop:telegram",
            schedule_norm="interval:3600s",
            prompt_norm=(
                "github watcher hermes agent script only prüft stündlich nousresearch hermes agent "
                "issue auf neue kommentare oder statuswechsel geschlossen wieder geöffnet nichts neues still"
            ),
            summary="GitHub-Watcher hermes-agent #158538",
        )
        matched = self.store.find_matching_decline(
            fingerprint="fp-short-2",
            prompt_text="GitHub Issue Watcher hermes-agent github_issue_watch.py",
            summary_text="GitHub Issue Watcher hermes-agent",
            target_key="desktop:telegram",
        )
        self.assertIsNotNone(matched)
        self.assertEqual(matched["summary"], "GitHub-Watcher hermes-agent #158538")

        # Also matches conversational wording referencing the same declined issue (#158538)
        matched_chat = self.store.find_matching_decline(
            fingerprint="fp-chat-3",
            prompt_text=(
                "Ich vergesse immer nachzuschauen, ob es bei GitHub Issue 158538 von "
                "hermes-agent neue Kommentare gibt – behalt das bitte regelmäßig im Auge"
            ),
            summary_text="Offener Punkt aus Chat: GitHub Issue 158538",
            target_key="*",
        )
        self.assertIsNotNone(matched_chat)

    def test_v021_filters_already_handled_turns_and_near_duplicate_proposals(self):
        # Seed a realistic state.db with tool_name column showing handled turns + near-duplicate messages
        db_path = self.home / "state.db"
        db_path.unlink()
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, started_at REAL);
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                role TEXT,
                tool_name TEXT,
                content TEXT
            );
            """
        )
        conn.execute("INSERT INTO sessions VALUES ('s_handled', 'local', ?)", (self.now_ts - 300,))
        # Handled via family-brain -> must be skipped
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s_handled', 'user', NULL, ?)",
            ("Ich vergesse ständig, dass ich am Freitag um 15 Uhr zum Friseur muss",),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s_handled', 'tool', 'family_brain_create_task', ?)",
            ('{"success": true, "id": "fb-42"}',),
        )
        # Handled via cronjob_manage -> must be skipped
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s_handled', 'user', NULL, ?)",
            ("Ich muss am Freitag um 17:15 Uhr mit den Kindern zum Training und vergesse das ständig",),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s_handled', 'tool', 'cronjob_manage', ?)",
            ('{"success": true, "job_id": "2f5bbcb40ecc"}',),
        )
        # Genuine unhandled item repeated with slight prefix variation -> must collapse to 1 proposal!
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s_handled', 'user', NULL, ?)",
            ("Ich muss unbedingt bis Montag den KFZ-Vertrag kündigen und vergesse das immer.",),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, tool_name, content) VALUES ('s_handled', 'user', NULL, ?)",
            ("Hinweis): Ich muss unbedingt bis Montag den KFZ-Vertrag kündigen und vergesse das immer.",),
        )
        conn.commit()
        conn.close()

        self.cfg_dict["background_radar"]["sources"] = ["recent_sessions"]
        report = self.radar.run_scan()
        self.assertEqual(len(report.created_ids), 1)
        self.assertEqual(report.skipped_duplicates, 1)
        items = self.store.list_proposals(state="open")
        self.assertEqual(len(items), 1)
        self.assertIn("KFZ-Vertrag", items[0]["title"])

        # /lookout inbox clear empties open proposals cleanly
        self.assertEqual(self.store.clear_open_proposals(), 1)
        self.assertEqual(len(self.store.list_proposals(state="open")), 0)

    def test_v030_markdown_tasks_overdue_noremind_clash_and_assignee_filter(self):
        vault = self.home / "FakeFamilyBrain"
        (vault / "30 Alltag").mkdir(parents=True)
        (vault / ".obsidian").mkdir(parents=True)
        # Auto-discovery via family-brain/config.json
        (self.home / "family-brain").mkdir(parents=True)
        (self.home / "family-brain" / "config.json").write_text(
            json.dumps({"vault_path": str(vault)}),
            encoding="utf-8",
        )
        # 1. Overdue active task for Alex
        (vault / "30 Alltag" / "steuer.md").write_text(
            "---\ntitle: File tax return\nstatus: active\ndue: '2026-12-01T10:00:00+00:00'\nassigned_to:\n- alex\n---\n",
            encoding="utf-8",
        )
        # 2. Upcoming task WITHOUT remind_at (14:00 today)
        (vault / "30 Alltag" / "arzt.md").write_text(
            "---\ntitle: Dentist\nstatus: active\ndue: '2026-12-02T14:00:00+00:00'\nassigned_to:\n- alex\n---\n",
            encoding="utf-8",
        )
        # 3. Upcoming task WITH remind_at (14:30 today -> clashes with Dentist by 30m!)
        (vault / "30 Alltag" / "schule.md").write_text(
            "---\ntitle: Parent Night\nstatus: active\ndue: '2026-12-02T14:30:00+00:00'\nremind_at: '2026-12-02T13:30:00+00:00'\nnotify: true\nassigned_to:\n- alex\n---\n",
            encoding="utf-8",
        )
        # 4. Task assigned to someone else -> filtered out by assignee_filter
        (vault / "30 Alltag" / "sam.md").write_text(
            "---\ntitle: Math Homework\nstatus: active\ndue: '2026-12-01T09:00:00+00:00'\nassigned_to:\n- sam\n---\n",
            encoding="utf-8",
        )
        # 5. Completed task -> ignored
        (vault / "30 Alltag" / "done.md").write_text(
            "---\ntitle: Already Finished\nstatus: done\ndue: '2026-12-01T08:00:00+00:00'\n---\n",
            encoding="utf-8",
        )

        self.cfg_dict["background_radar"]["sources"] = ["markdown_tasks"]
        self.cfg_dict["background_radar"]["assignee_filter"] = ["alex"]
        report = self.radar.run_scan()
        self.assertEqual(report.scanned_sources, ("markdown_tasks",))

        titles = [p["title"] for p in self.store.list_proposals(state="open")]
        self.assertTrue(any("Overdue task: File tax return" in t for t in titles))
        self.assertTrue(any("Upcoming task without reminder: Dentist" in t for t in titles))
        self.assertTrue(any("Possible schedule conflict" in t and "Dentist" in t and "Parent Night" in t for t in titles))
        # Parent Night had remind_at -> no "without reminder" warning for it!
        self.assertFalse(any("without reminder: Parent Night" in t for t in titles))
        self.assertFalse(any("Math" in t or "Already Finished" in t for t in titles))

    def test_v030_active_gateway_push_respects_quiet_hours_and_no_double_notify(self):
        pushed: list[tuple[str, dict]] = []
        self.cfg_dict["background_radar"].update({
            "sources": ["cron_health"],
            "notify_via_gateway": True,
            "max_pushes_per_day": 1,
        })
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            inject_origin_provider=lambda text, origin: (pushed.append((text, dict(origin))) or True),
            origin_resolver=lambda _cfg: {"platform": "telegram", "chat_id": "12345", "chat_type": "dm", "user_id": "12345"},
            now_provider=lambda: self.now,
        )

        # Quiet hours (23:00) -> proposals stored, but NOT pushed yet
        self.now = datetime(2026, 12, 2, 23, 0, tzinfo=timezone.utc)
        rep_quiet = radar.run_scan(allow_push=True)
        self.assertGreater(len(rep_quiet.created_ids), 0)
        self.assertEqual(rep_quiet.pushed_count, 0)
        self.assertIn("quiet", rep_quiet.push_note)
        self.assertEqual(len(pushed), 0)

        # Daytime (10:00) -> pushes unnotified open proposals once
        self.now = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
        rep_day = radar.run_scan(allow_push=True)
        self.assertGreater(rep_day.pushed_count, 0)
        self.assertEqual(len(pushed), 1)
        self.assertEqual(pushed[0][1]["platform"], "telegram")
        self.assertIn("Do NOT execute any write, send, or cronjob tools", pushed[0][0])

        # Running again does NOT push the same proposals twice
        rep_again = radar.run_scan(allow_push=True)
        self.assertEqual(rep_again.pushed_count, 0)
        self.assertEqual(len(pushed), 1)

    def test_v040_desktop_on_chat_nudge_and_fallback_and_no_carplay_leak(self):
        # Seed one open proposal
        pid = self.store.upsert_proposal(
            fingerprint="fp-desktop-1",
            source="markdown_tasks",
            title="Überfällige Aufgabe: TÜV Termin",
            reason="Fällig am 01.12.2026",
            suggested_action="Im Chat erledigen oder neu planen.",
        )
        assert pid is not None

        posted_cards: list[str] = []
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            post_message_provider=lambda txt: (posted_cards.append(txt) or True),
            now_provider=lambda: self.now,
        )

        # 1. Must NEVER fire on api_server (CarPlay)
        self.assertIsNone(
            radar.on_pre_llm_call_desktop_nudge(
                session_id="api-1", user_message="Wie ist das Wetter?", platform="api_server"
            )
        )
        self.assertEqual(len(posted_cards), 0)

        # 2. Must NOT fire while typing /lookout commands
        self.assertIsNone(
            radar.on_pre_llm_call_desktop_nudge(
                session_id="local-1", user_message="/lookout status", platform="desktop"
            )
        )
        self.assertEqual(len(posted_cards), 0)

        # 3. Fires once on normal Desktop/iOS message via interactive pre_llm_call context (never out-of-band post_message)
        res = radar.on_pre_llm_call_desktop_nudge(
            session_id="local-1", user_message="Good morning", platform="desktop"
        )
        assert res is not None
        self.assertIn("TÜV Termin", res["context"])
        self.assertIn("Suggested:", res["context"])
        self.assertEqual(len(posted_cards), 0)

        # Second turn in Desktop -> already shown, stays silent
        self.assertIsNone(
            radar.on_pre_llm_call_desktop_nudge(
                session_id="local-1", user_message="Noch was", platform="desktop"
            )
        )

        # 4. Subsequent new proposal is surfaced interactively in the next turn
        self.store.upsert_proposal(
            fingerprint="fp-desktop-2",
            source="car_sessions",
            title="Offener Punkt aus Auto/API: Vertrag kündigen",
            reason="Weil du kürzlich im Auto/API-Chat sagtest…",
            suggested_action="Erinnerung anlegen?",
        )
        radar_fallback = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )
        ctx_out = radar_fallback.on_pre_llm_call_desktop_nudge(
            session_id="local-2", user_message="Hallo", platform="desktop"
        )
        assert ctx_out is not None
        self.assertIn("Vertrag kündigen", ctx_out["context"])

    def test_v040_desktop_channel_queues_for_nudge_and_car_sessions_opt_in(self):
        # Enable scan_api_sessions -> picks up the seeded api_server session from _seed_state_db!
        self.cfg_dict["background_radar"].update({
            "sources": ["recent_sessions"],
            "scan_api_sessions": True,
            "notify_via_gateway": True,
            "notify_channel": "desktop",
        })
        tg_pushes: list = []
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            inject_origin_provider=lambda text, origin: (tg_pushes.append((origin, text)) or True),
            now_provider=lambda: self.now,
        )
        report = radar.run_scan(allow_push=True)

        items = self.store.list_proposals(state="open")
        car_items = [it for it in items if it["source"] == "car_sessions"]
        self.assertEqual(len(car_items), 1)
        self.assertIn("API/voice", car_items[0]["reason"])
        # Desktop-only NEVER pushes to Telegram and NEVER pre-marks desktop_shown_at!
        self.assertEqual(len(tg_pushes), 0)
        self.assertEqual(report.pushed_count, 0)
        self.assertEqual(len(self.store.list_unshown_desktop_proposals(limit=10)), len(items))
        # On next real Desktop/iOS chat message, the interactive context nudge delivers once!
        nudge = radar.on_pre_llm_call_desktop_nudge(session_id="local-tab-2", user_message="Moin", platform="local")
        assert nudge is not None
        self.assertIn("context", nudge)
        self.assertEqual(self.store.list_unshown_desktop_proposals(limit=10), [])

    def test_v041_external_finding_ingestion_respects_declines_and_dedup(self):
        payload = {
            "fingerprint": "ext-mail-1",
            "source": "mail",
            "title": "Ungelesene Mail: Rechnung #90421 fällig",
            "reason": "Ungelesene Mail von buchhaltung@example.org",
            "suggested_action": "Prüfen oder Erinnerung anlegen.",
            "match_text": "rechnung buchhaltung fällig #90421",
        }
        pid = self.radar.ingest_external_finding(payload, allow_push=False)
        self.assertIsNotNone(pid)
        # Duplicate skipped
        self.assertIsNone(self.radar.ingest_external_finding(payload, allow_push=False))
        # Declined external finding skipped
        self.store.record_decline(
            fingerprint="ext-cal-declined",
            target_key="*",
            schedule_norm="",
            prompt_norm="termin konflikt zahnarzt steuerberater",
            summary="Termin-Konflikt: Zahnarzt & Steuerberater",
        )
        self.assertIsNone(
            self.radar.ingest_external_finding(
                {
                    "fingerprint": "ext-cal-declined",
                    "source": "calendar",
                    "title": "Termin-Konflikt: Zahnarzt & Steuerberater",
                    "reason": "Beide um 14:00",
                    "suggested_action": "Verschieben?",
                },
                allow_push=False,
            )
        )

    def test_v042_event_bus_unpacked_kwargs_subscription(self):
        """Regression test matching Hermes plugins_dispatch._deliver_event: callback(**payload)."""
        subs: dict[str, list] = {}
        orig_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(self.home)
        try:
            class _FakeCtx:
                profile_name = "personal"
                def get_config(self, key, default=None):
                    return {"mode": "suggest", "background_radar": {"enabled": True, "notify_via_gateway": False}}.get(key, default)
                def set_config(self, *_a): pass
                def register_system_prompt_section(self, *_a, **_kw): pass
                def register_hook(self, *_a, **_kw): pass
                def register_command(self, *_a, **_kw): pass
                def register_cli_command(self, *_a, **_kw): pass
                def register_idle_task(self, *_a, **_kw): pass
                def subscribe(self, event, cb):
                    subs.setdefault(event, []).append(cb)
                def on_unload(self, cb):
                    self._unload = cb

            ctx = _FakeCtx()
            pkg.register(ctx)
            self.assertIn("hermes-lookout-comms:finding", subs)
            cb = subs["hermes-lookout-comms:finding"][0]
            # Exact Hermes dispatch signature: callback(**payload)
            cb(
                fingerprint="mail-zahnarzt-1",
                source="mail",
                title="Wichtige Mail: Termin Zahnarzt",
                reason="Ungelesene Mail von Alice Example",
                suggested_action="Im Chat prüfen.",
                match_text="unread mail zahnarzt",
            )
            store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-lookout")
            items = store.list_proposals(state="open")
            self.assertTrue(any("Termin Zahnarzt" in it["title"] for it in items))
            store.close()
            ctx._unload()
        finally:
            if orig_home is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = orig_home

    def test_v043_both_channel_live_dual_push_and_calendar_first_guidance(self):
        from hermes_lookout_pkg.conversation_guard import PROACTIVE_GUIDANCE_TEXT
        self.assertIn("Calendar FIRST", PROACTIVE_GUIDANCE_TEXT)
        self.assertLessEqual(len(PROACTIVE_GUIDANCE_TEXT), 1200)

        self.cfg_dict["background_radar"].update({
            "notify_via_gateway": True,
            "notify_channel": "both",
            "notify_platform": "telegram",
            "notify_chat_id": "123456",
        })
        tg_pushes: list[tuple[dict, str]] = []
        desk_pushes: list[tuple[str, str]] = []
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            inject_origin_provider=lambda text, origin: (tg_pushes.append((dict(origin), text)) or True),
            inject_session_provider=lambda text, sid: (desk_pushes.append((sid, text)) or True),
            now_provider=lambda: self.now,
        )
        radar.record_desktop_session(session_id="local-live-99", platform="desktop")
        pid = radar.ingest_external_finding(
            {
                "fingerprint": "mail-zahnarzt-dual",
                "source": "mail",
                "title": "Wichtige Mail: Termin Zahnarzt",
                "reason": "Ungelesene Mail von Alice",
                "suggested_action": "Zuerst im Kalender prüfen/eintragen.",
            },
            allow_push=True,
        )
        self.assertIsNotNone(pid)
        self.assertEqual(len(tg_pushes), 1)
        self.assertEqual(tg_pushes[0][0]["platform"], "telegram")
        # In `both` mode, desktop_shown_at stays NULL until the user's real active Desktop chat turn!
        self.assertEqual(len(self.store.list_unshown_desktop_proposals(limit=5)), 1)

    def test_v044_two_distinct_mails_from_same_sender_not_deduplicated(self):
        p1 = self.radar.ingest_external_finding(
            {
                "fingerprint": "mail-dentist",
                "source": "mail",
                "title": "Important Mail: Dentist Appointment",
                "reason": "Unread email from Alice Example <alice@example.org> (via himalaya, left unread).",
                "suggested_action": "Check or add to Calendar first.",
            },
            allow_push=False,
        )
        p2 = self.radar.ingest_external_finding(
            {
                "fingerprint": "mail-garage",
                "source": "mail",
                "title": "Important Mail: Car Service Appointment",
                "reason": "Unread email from Alice Example <alice@example.org> (via himalaya, left unread).",
                "suggested_action": "Check or add to Calendar first.",
            },
            allow_push=False,
        )
        p3_dup = self.radar.ingest_external_finding(
            {
                "fingerprint": "mail-dentist-2",
                "source": "mail",
                "title": "Important Mail: Dentist Appointment",
                "reason": "Unread email from Alice Example <alice@example.org> (via himalaya, left unread).",
                "suggested_action": "Check or add to Calendar first.",
            },
            allow_push=False,
        )
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)
        self.assertIsNone(p3_dup)

    def test_v046_phantom_guard_recognizes_terminal_google_calendar_skill(self):
        from hermes_lookout_pkg.conversation_guard import _is_trusted_reminder_mutation
        self.assertTrue(
            _is_trusted_reminder_mutation(
                "terminal",
                {"command": "python3 ~/.hermes/skills/productivity/google-workspace/scripts/google_api.py calendar create --summary 'Zahnarzt'"},
                ("family_brain", "calendar"),
            )
        )
        # Read-only calendar list via terminal must NOT bypass phantom guard
        self.assertFalse(
            _is_trusted_reminder_mutation(
                "terminal",
                {"command": "python3 google_api.py calendar list"},
                ("family_brain", "calendar"),
            )
        )

    def test_v047_short_two_word_declined_mail_topic_blocks_expanded_reproposal(self):
        self.store.record_decline(
            fingerprint="dec-zahnarzt",
            target_key="*",
            schedule_norm="",
            prompt_norm="wichtige mail termin zahnarzt",
            summary="Wichtige Mail: Termin Zahnarzt",
        )
        # Re-ordered / expanded same topic -> MUST be blocked
        self.assertIsNone(
            self.radar.ingest_external_finding(
                {
                    "fingerprint": "new-zahnarzt-2",
                    "source": "mail",
                    "title": "Wichtige Mail: Zahnarzt Termin Erinnerung",
                    "reason": "Ungelesene Mail von Praxis",
                    "suggested_action": "Kalender",
                },
                allow_push=False,
            )
        )
        # Different 2-word topic ("Termin Autohaus") -> MUST still pass!
        self.assertIsNotNone(
            self.radar.ingest_external_finding(
                {
                    "fingerprint": "new-autohaus",
                    "source": "mail",
                    "title": "Wichtige Mail: Termin Autohaus",
                    "reason": "Ungelesene Mail von Autohaus",
                    "suggested_action": "Kalender",
                },
                allow_push=False,
            )
        )

    def test_v050_cron_health_stale_job_and_deadman_ticker(self):
        cron_dir = self.home / "cron"
        cron_dir.mkdir(exist_ok=True)
        # Overdue active job (5h past next_run_at), healthy job, paused job
        overdue_ts = (self.now - timedelta(hours=5)).isoformat()
        future_ts = (self.now + timedelta(hours=2)).isoformat()
        (cron_dir / "jobs.json").write_text(
            json.dumps({
                "jobs": [
                    {
                        "id": "stale-1",
                        "name": "Morning Digest",
                        "enabled": True,
                        "state": "scheduled",
                        "schedule": {"kind": "cron", "expr": "0 7 * * *"},
                        "next_run_at": overdue_ts,
                        "failure_streak": 0,
                    },
                    {
                        "id": "healthy-1",
                        "name": "Future Backup",
                        "enabled": True,
                        "state": "scheduled",
                        "schedule": {"kind": "cron", "expr": "0 14 * * *"},
                        "next_run_at": future_ts,
                        "failure_streak": 0,
                    },
                    {
                        "id": "paused-1",
                        "name": "Paused Old Job",
                        "enabled": False,
                        "state": "paused",
                        "next_run_at": overdue_ts,
                        "failure_streak": 0,
                    },
                ]
            }),
            encoding="utf-8",
        )
        # Seed stale ticker_last_success (mtime 90 minutes before self.now)
        ticker = cron_dir / "ticker_last_success"
        ticker.write_text("ok\n", encoding="utf-8")
        stale_mtime = int((self.now - timedelta(minutes=90)).timestamp())
        os.utime(ticker, (stale_mtime, stale_mtime))

        self.cfg_dict["background_radar"]["sources"] = ["cron_health"]
        report = self.radar.run_scan(force=True)
        titles = [it["title"] for it in self.store.list_proposals(state="open")]

        self.assertTrue(any("Overdue cron job: Morning Digest" in t for t in titles), titles)
        self.assertTrue(any("Cron scheduler stalled" in t for t in titles), titles)
        self.assertFalse(any("Future Backup" in t for t in titles), titles)
        self.assertFalse(any("Paused Old Job" in t for t in titles), titles)
        self.assertEqual(len(report.created_ids), 2)

    def test_v050_multi_profile_readonly_escalation_funnel(self):
        import hashlib

        # Create a sibling peer profile 'jarvis' with its own isolated ledger.db
        peer_dir = self.home / "profiles" / "jarvis" / "plugin-data" / "hermes-lookout"
        peer_store = ProactiveStore(data_dir=peer_dir)
        peer_store.upsert_proposal(
            fingerprint="jarvis-fp-1",
            source="markdown_tasks",
            title="Aufgabe überfällig: Server Zertifikat erneuern",
            reason="Fällig seit gestern",
            suggested_action="Certbot prüfen",
        )
        p_dis = peer_store.upsert_proposal(
            fingerprint="jarvis-fp-2",
            source="cron_health",
            title="Schon erledigt",
            reason="Alt",
            suggested_action="Nichts",
        )
        assert p_dis is not None
        peer_store.set_proposal_state(p_dis, "dismissed")
        peer_store.close()

        peer_db_file = peer_dir / "ledger.db"
        before_hash = hashlib.sha256(peer_db_file.read_bytes()).hexdigest()

        self.cfg_dict["background_radar"]["sources"] = ["cron_health"]
        self.cfg_dict["background_radar"]["aggregate_profiles"] = ["jarvis"]

        report1 = self.radar.run_scan(force=True)
        self.assertIn("peer_profiles", report1.scanned_sources)
        open_items = self.store.list_proposals(state="open")
        peer_items = [it for it in open_items if it["source"] == "peer:jarvis"]
        self.assertEqual(len(peer_items), 1)
        self.assertIn("[jarvis]", peer_items[0]["title"])
        self.assertIn("Server Zertifikat erneuern", peer_items[0]["title"])
        # Second scan deduplicates cleanly!
        report2 = self.radar.run_scan(force=True)
        self.assertEqual(len(report2.created_ids), 0)
        self.assertGreaterEqual(report2.skipped_duplicates, 1)
        # Strict Zero-Residue: peer profile's ledger.db was NEVER modified!
        after_hash = hashlib.sha256(peer_db_file.read_bytes()).hexdigest()
        self.assertEqual(before_hash, after_hash)

    def test_v051_notify_limit_slash_command(self):
        saved: list[int] = []
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "personal",
            on_clear_runtime=lambda: None,
            radar=self.radar,
            set_notify_limit=lambda v: (saved.append(v), self.cfg_dict["background_radar"].__setitem__("max_pushes_per_day", v)),
        )
        out20 = ctrl.handle_slash("notify limit 20")
        self.assertIn("20/day", out20)
        self.assertEqual(saved[-1], 20)
        self.assertEqual(load_proactive_config(self.cfg_dict).background_radar.max_pushes_per_day, 20)
        out0 = ctrl.handle_slash("notify limit 0")
        self.assertIn("unlimited", out0)
        self.assertEqual(saved[-1], 0)

    def test_v052_quiet_hours_deferred_finding_flushes_promptly_after_quiet_hours(self):
        # Exact reproduction: finding arrives at 05:52 during quiet hours (22:00-07:30)
        # -> deferred; flush_pending_pushes() at 07:31 delivers immediately without waiting 12h!
        clock = [datetime(2026, 12, 4, 5, 52, tzinfo=timezone.utc)]
        self.cfg_dict["background_radar"].update({
            "notify_via_gateway": True,
            "notify_channel": "both",
            "notify_platform": "telegram",
            "notify_chat_id": "123456",
        })
        pushes: list[str] = []
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            inject_origin_provider=lambda text, _origin: (pushes.append(text) or True),
            now_provider=lambda: clock[0],
        )
        pid = radar.ingest_external_finding(
            {
                "fingerprint": "mail-gathering-0552",
                "source": "mail",
                "title": "Important Mail: Invitation: Team Gathering - Fri 4 Dec",
                "reason": "Unread email at 05:52",
                "suggested_action": "Check or add to Calendar first.",
            },
            allow_push=True,
        )
        self.assertIsNotNone(pid)
        # Still quiet hours at 05:52 and 07:25 -> 0 pushes
        self.assertEqual(len(pushes), 0)
        clock[0] = datetime(2026, 12, 4, 7, 25, tzinfo=timezone.utc)
        count_early, note_early = radar.flush_pending_pushes()
        self.assertEqual(count_early, 0)
        self.assertIn("quiet hours", note_early)

        # Quiet hours end at 07:30 -> flush at 07:31 pushes immediately!
        clock[0] = datetime(2026, 12, 4, 7, 31, tzinfo=timezone.utc)
        count_ok, _note_ok = radar.flush_pending_pushes()
        self.assertEqual(count_ok, 1)
        self.assertEqual(len(pushes), 1)
        self.assertIn("Team Gathering", pushes[0])

        # Second flush at 07:36 -> 0 pushes (no double delivery)
        clock[0] = datetime(2026, 12, 4, 7, 36, tzinfo=timezone.utc)
        count_again, _ = radar.flush_pending_pushes()
        self.assertEqual(count_again, 0)
        self.assertEqual(len(pushes), 1)

    def test_v053_distinct_dated_mail_invites_not_collapsed_while_same_date_deduplicates(self):
        # 3 distinct dates for the same series -> ALL 3 must be ingested!
        p1 = self.radar.ingest_external_finding(
            {
                "fingerprint": "inv-1",
                "source": "mail",
                "title": "Important Mail: Invitation: Club Practice Extra - Thu 7. Jan. 2027 16:00",
                "reason": "Unread email",
                "suggested_action": "Check or add to Calendar first.",
            },
            allow_push=False,
        )
        p2 = self.radar.ingest_external_finding(
            {
                "fingerprint": "inv-2",
                "source": "mail",
                "title": "Important Mail: Invitation: Club Practice Extra - Mon 4. Jan. 2027 16:00",
                "reason": "Unread email",
                "suggested_action": "Check or add to Calendar first.",
            },
            allow_push=False,
        )
        p3 = self.radar.ingest_external_finding(
            {
                "fingerprint": "inv-3",
                "source": "mail",
                "title": "Important Mail: Invitation: Club Practice Extra - Tue 29. Dec. 2026 16:00",
                "reason": "Unread email",
                "suggested_action": "Check or add to Calendar first.",
            },
            allow_push=False,
        )
        self.assertIsNotNone(p1)
        self.assertIsNotNone(p2)
        self.assertIsNotNone(p3)

        # Two identical weekly invites with the same time -> 2nd MUST still be deduplicated!
        w1 = self.radar.ingest_external_finding(
            {
                "fingerprint": "wk-1",
                "source": "mail",
                "title": "Important Mail: Updated Invitation: Club Practice - Weekly from 17:30 to 19:00",
                "reason": "Unread email",
                "suggested_action": "Check or add to Calendar first.",
            },
            allow_push=False,
        )
        w2 = self.radar.ingest_external_finding(
            {
                "fingerprint": "wk-2",
                "source": "mail",
                "title": "Important Mail: Updated Invitation: Club Practice - Weekly from 17:30 to 19:00",
                "reason": "Unread email",
                "suggested_action": "Check or add to Calendar first.",
            },
            allow_push=False,
        )
        self.assertIsNotNone(w1)
        self.assertIsNone(w2)

    def test_v060_inbox_snooze_suppresses_until_deadline_then_flushes_and_nudges(self):
        from hermes_lookout_pkg.commands import parse_snooze_until

        base = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(parse_snooze_until("30m", base), datetime(2026, 12, 5, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(parse_snooze_until("2h", base), datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(parse_snooze_until("1d", base), datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(parse_snooze_until("abend", base), datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(parse_snooze_until("morgen", base), datetime(2026, 12, 6, 8, 0, tzinfo=timezone.utc))
        self.assertEqual(parse_snooze_until("19:30", base), datetime(2026, 12, 5, 19, 30, tzinfo=timezone.utc))
        self.assertIsNone(parse_snooze_until("quatsch", base))

        clock = [base]
        self.cfg_dict["background_radar"].update({
            "notify_via_gateway": True,
            "notify_channel": "both",
            "notify_platform": "telegram",
            "notify_chat_id": "123456",
            "desktop_nudge_on_chat": True,
        })
        pushes: list[str] = []
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            inject_origin_provider=lambda text, _origin: (pushes.append(text) or True),
            now_provider=lambda: clock[0],
        )
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "personal",
            on_clear_runtime=lambda: None,
            radar=radar,
            now_provider=lambda: clock[0],
        )
        pid = radar.ingest_external_finding(
            {
                "fingerprint": "mail-snooze-test",
                "source": "mail",
                "title": "Wichtige Mail: Steuerbeleg prüfen",
                "reason": "Ungelesene Mail",
                "suggested_action": "Später prüfen.",
            },
            allow_push=True,
        )
        self.assertIsNotNone(pid)
        assert pid is not None
        self.assertEqual(len(pushes), 1)
        self.assertIsNotNone(radar.on_pre_llm_call_desktop_nudge(session_id="local-1", user_message="hi", platform="desktop"))

        # User snoozes the proposal for 2 hours (until 12:00)
        reply = ctrl.handle_slash(f"inbox snooze {pid} 2h")
        self.assertIn("Snoozed proposal", reply)
        self.assertIn("snoozed until", ctrl.format_inbox())

        # At 11:00 -> still snoozed: neither Telegram flush nor Desktop nudge fires
        clock[0] = datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)
        flushed_early, _ = radar.flush_pending_pushes()
        self.assertEqual(flushed_early, 0)
        self.assertEqual(len(pushes), 1)
        self.assertIsNone(radar.on_pre_llm_call_desktop_nudge(session_id="local-1", user_message="hi", platform="desktop"))

        # At 12:01 -> snooze elapsed: both Telegram flush & Desktop nudge re-deliver!
        clock[0] = datetime(2026, 12, 5, 12, 1, tzinfo=timezone.utc)
        flushed_due, _ = radar.flush_pending_pushes()
        self.assertEqual(flushed_due, 1)
        self.assertEqual(len(pushes), 2)
        nudge = radar.on_pre_llm_call_desktop_nudge(session_id="local-1", user_message="hi", platform="desktop")
        self.assertIsNotNone(nudge)
        assert nudge is not None
        self.assertIn("Steuerbeleg", nudge["context"])

    def test_v060_quiet_hours_slash_command_and_validation(self):
        saved: list[str] = []
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "personal",
            on_clear_runtime=lambda: None,
            radar=self.radar,
            set_quiet_hours=lambda v: (saved.append(v), self.cfg_dict.setdefault("delivery_gate", {}).__setitem__("quiet_hours", v)),
        )
        out_set = ctrl.handle_slash("quiet 23:00-07:00")
        self.assertIn("23:00-07:00", out_set)
        self.assertEqual(saved[-1], "23:00-07:00")
        qh = load_proactive_config(self.cfg_dict).delivery_gate.quiet_hours
        self.assertIsNotNone(qh)
        assert qh is not None
        self.assertTrue(qh.contains(23, 30))
        self.assertFalse(qh.contains(7, 15))

        out_bad = ctrl.handle_slash("quiet 99:00-10:00")
        self.assertIn("Invalid", out_bad)
        self.assertEqual(len(saved), 1)

        out_off = ctrl.handle_slash("quiet off")
        self.assertIn("disabled", out_off)
        self.assertEqual(saved[-1], "")
        self.assertIsNone(load_proactive_config(self.cfg_dict).delivery_gate.quiet_hours)

    def test_v060_event_bus_auto_resolve_unpacked_kwargs(self):
        subs: dict[str, list] = {}
        orig_home = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(self.home)
        try:
            class _FakeCtx:
                profile_name = "personal"
                def get_config(self, key, default=None):
                    return {"mode": "suggest", "background_radar": {"enabled": True, "notify_via_gateway": False}}.get(key, default)
                def set_config(self, *_a): pass
                def register_system_prompt_section(self, *_a, **_kw): pass
                def register_hook(self, *_a, **_kw): pass
                def register_command(self, *_a, **_kw): pass
                def register_cli_command(self, *_a, **_kw): pass
                def register_idle_task(self, *_a, **_kw): pass
                def subscribe(self, event, cb):
                    subs.setdefault(event, []).append(cb)
                def on_unload(self, cb):
                    self._unload = cb

            ctx = _FakeCtx()
            pkg.register(ctx)
            self.assertIn("hermes-lookout-comms:finding", subs)
            self.assertIn("hermes-lookout-comms:resolve", subs)

            subs["hermes-lookout-comms:finding"][0](
                fingerprint="mail-resolve-1",
                source="mail",
                title="Wichtige Mail: Termin Optiker",
                reason="Ungelesene Mail von Optiker",
                suggested_action="Im Kalender prüfen.",
            )
            store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-lookout")
            self.assertEqual(len(store.list_proposals(state="open")), 1)

            # Companion emits resolve event (unpacked kwargs matching plugins_dispatch.py)
            subs["hermes-lookout-comms:resolve"][0](
                fingerprints=["mail-resolve-1"],
                reason="read_or_past",
            )
            self.assertEqual(len(store.list_proposals(state="open")), 0)
            resolved_rows = store.list_proposals(state="resolved")
            self.assertEqual(len(resolved_rows), 1)
            self.assertEqual(resolved_rows[0]["fingerprint"], "mail-resolve-1")
            store.close()
            ctx._unload()
        finally:
            if orig_home is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = orig_home

    def test_v061_inbox_auto_ttl_expires_stale_preserves_active_snooze_and_never_retriggers(self):
        base = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        clock = [base]
        saved_ttl: list[int] = []

        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: clock[0],
        )
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "personal",
            on_clear_runtime=lambda: None,
            radar=radar,
            set_proposal_expire_days=lambda d: (saved_ttl.append(d), self.cfg_dict["background_radar"].__setitem__("proposal_expire_days", d)),
            now_provider=lambda: clock[0],
        )

        p_old = radar.ingest_external_finding(
            {
                "fingerprint": "ttl-old-1",
                "source": "mail",
                "title": "Wichtige Mail: Alter Vorgang",
                "reason": "Ungelesene Mail",
                "suggested_action": "Prüfen.",
            },
            allow_push=False,
        )
        p_snoozed = radar.ingest_external_finding(
            {
                "fingerprint": "ttl-snoozed-2",
                "source": "mail",
                "title": "Wichtige Mail: Später erinnern",
                "reason": "Ungelesene Mail",
                "suggested_action": "Prüfen.",
            },
            allow_push=False,
        )
        assert p_old is not None and p_snoozed is not None

        # Snooze second item for 10 days (past the 7-day default TTL)
        self.assertIn("Snoozed proposal", ctrl.handle_slash(f"inbox snooze {p_snoozed} 10d"))

        # Jump 8 days ahead -> p_old MUST expire, p_snoozed MUST stay open!
        clock[0] = base + timedelta(days=8)
        radar.flush_pending_pushes()
        open_items = self.store.list_proposals(state="open")
        expired_items = self.store.list_proposals(state="expired")
        self.assertEqual([it["id"] for it in open_items], [p_snoozed])
        self.assertEqual([it["id"] for it in expired_items], [p_old])

        # Exact same expired fingerprint MUST NEVER re-open!
        self.assertIsNone(
            radar.ingest_external_finding(
                {
                    "fingerprint": "ttl-old-1",
                    "source": "mail",
                    "title": "Wichtige Mail: Alter Vorgang",
                    "reason": "Ungelesene Mail",
                    "suggested_action": "Prüfen.",
                },
                allow_push=False,
            )
        )

        # Slash command /lookout inbox ttl 14 & off
        self.assertIn("14 days", ctrl.handle_slash("inbox ttl 14"))
        self.assertEqual(saved_ttl[-1], 14)
        self.assertIn("disabled", ctrl.handle_slash("inbox ttl off"))
        self.assertEqual(saved_ttl[-1], 0)

    def test_v061_builtin_auto_resolve_cron_health_and_markdown_tasks_failsafe(self):
        cron_dir = self.home / "cron"
        cron_dir.mkdir(exist_ok=True)
        jobs_file = cron_dir / "jobs.json"
        jobs_file.write_text(
            json.dumps({
                "jobs": [
                    {
                        "id": "job-scout",
                        "name": "Skill Scout",
                        "enabled": True,
                        "failure_streak": 3,
                        "last_error": "HTTP 502",
                    }
                ]
            }),
            encoding="utf-8",
        )

        vault = self.home / "vault"
        vault.mkdir(exist_ok=True)
        task_file = vault / "steuer.md"
        yesterday = (self.now - timedelta(days=1)).isoformat()
        task_file.write_text(
            f"---\ntitle: Steuer abgeben\nstatus: active\ndue: {yesterday}\n---\nBelege einreichen\n",
            encoding="utf-8",
        )

        self.cfg_dict["background_radar"]["sources"] = ["cron_health", "markdown_tasks"]
        self.cfg_dict["background_radar"]["markdown_vault_paths"] = [str(vault)]

        # Scan 1: creates 2 open proposals (cron_health + markdown_tasks)
        r1 = self.radar.run_scan(force=True)
        self.assertEqual(len(r1.created_ids), 2)
        self.assertEqual(r1.resolved_count, 0)

        # Scan 2: corrupt jobs.json -> MUST NOT falsely auto-resolve cron_health!
        jobs_file.write_text("{corrupt json", encoding="utf-8")
        r2 = self.radar.run_scan(force=True)
        self.assertEqual(r2.resolved_count, 0)
        self.assertEqual(len(self.store.list_proposals(state="open")), 2)

        # Scan 3: job recovered (failure_streak=0) + task completed (status: done) -> BOTH auto-resolve!
        jobs_file.write_text(
            json.dumps({
                "jobs": [
                    {
                        "id": "job-scout",
                        "name": "Skill Scout",
                        "enabled": True,
                        "failure_streak": 0,
                    }
                ]
            }),
            encoding="utf-8",
        )
        task_file.write_text(
            f"---\ntitle: Steuer abgeben\nstatus: done\ndue: {yesterday}\n---\nErledigt\n",
            encoding="utf-8",
        )
        r3 = self.radar.run_scan(force=True)
        self.assertEqual(r3.resolved_count, 2)
        self.assertEqual(len(self.store.list_proposals(state="open")), 0)
        self.assertEqual(len(self.store.list_proposals(state="resolved")), 2)

    def test_v070_adaptive_silence_backoff_high_priority_bypass_and_reset_on_user_reply(self):
        base = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)
        clock = [base]
        self.cfg_dict["background_radar"].update({
            "notify_via_gateway": True,
            "notify_channel": "both",
            "notify_platform": "telegram",
            "notify_chat_id": "123456",
            "max_pushes_per_day": 20,
            "adaptive_silence": True,
        })
        pushes: list[str] = []
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            inject_origin_provider=lambda text, _origin: (pushes.append(text) or True),
            now_provider=lambda: clock[0],
        )

        # 1. First normal mail -> pushes immediately (unanswered_pushes becomes 1)
        p1 = radar.ingest_external_finding(
            {
                "fingerprint": "ad-norm-1",
                "source": "mail",
                "title": "Important Mail: Electricity Bill Due",
                "reason": "Unread email from billing@utility.example",
                "suggested_action": "Review bill.",
            },
            allow_push=True,
        )
        self.assertIsNotNone(p1)
        self.assertEqual(len(pushes), 1)
        unanswered, _last_ts = self.store.get_adaptive_push_state()
        self.assertEqual(unanswered, 1)

        # 2. 10 minutes later: 2nd normal mail -> DEFERRED by adaptive silence (30m cooldown)
        clock[0] = base + timedelta(minutes=10)
        p2 = radar.ingest_external_finding(
            {
                "fingerprint": "ad-norm-2",
                "source": "mail",
                "title": "Important Mail: Library Book Return",
                "reason": "Unread email from library@city.example",
                "suggested_action": "Return book.",
            },
            allow_push=True,
        )
        self.assertIsNotNone(p2)
        self.assertEqual(len(pushes), 1)

        # 3. 12 minutes later: HIGH-priority VIP mail -> BYPASSES adaptive silence immediately!
        clock[0] = base + timedelta(minutes=12)
        p_vip = radar.ingest_external_finding(
            {
                "fingerprint": "ad-vip-3",
                "source": "mail",
                "title": "VIP Mail: Urgent Board Call",
                "reason": "Unread VIP email from director@company.example",
                "suggested_action": "Check immediately.",
                "priority": "high",
            },
            allow_push=True,
        )
        self.assertIsNotNone(p_vip)
        self.assertEqual(len(pushes), 2)
        self.assertIn("[HIGH]", pushes[1])
        self.assertIn("Urgent Board Call", pushes[1])

        # 4. User replies interactively -> resets unanswered_pushes to 0
        radar.on_user_interaction(platform="telegram")
        unanswered_after, _ = self.store.get_adaptive_push_state()
        self.assertEqual(unanswered_after, 0)

        # 5. Next flush immediately delivers the deferred normal item!
        clock[0] = base + timedelta(minutes=13)
        flushed, _note = radar.flush_pending_pushes()
        self.assertEqual(flushed, 1)
        self.assertEqual(len(pushes), 3)
        self.assertIn("Library Book Return", pushes[2])

        # 6. Slash command /lookout notify adaptive off|on toggles config cleanly
        saved_adaptive: list[bool] = []
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "personal",
            on_clear_runtime=lambda: None,
            radar=radar,
            set_adaptive_silence=lambda v: (
                saved_adaptive.append(v),
                self.cfg_dict["background_radar"].__setitem__("adaptive_silence", v),
            ),
            now_provider=lambda: clock[0],
        )
        self.assertIn("`off`", ctrl.handle_slash("notify adaptive off"))
        self.assertEqual(saved_adaptive[-1], False)
        self.assertIn("`on`", ctrl.handle_slash("notify adaptive on"))
        self.assertEqual(saved_adaptive[-1], True)

    def test_v070_lookout_inbox_natural_language_tool(self):
        base = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)
        saved_quiet: list[str] = []
        saved_ttl: list[int] = []
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "personal",
            on_clear_runtime=lambda: None,
            radar=self.radar,
            set_quiet_hours=lambda v: (saved_quiet.append(v), self.cfg_dict.setdefault("delivery_gate", {}).__setitem__("quiet_hours", v)),
            set_proposal_expire_days=lambda d: (saved_ttl.append(d), self.cfg_dict["background_radar"].__setitem__("proposal_expire_days", d)),
            now_provider=lambda: base,
        )
        handler = build_lookout_inbox_handler(ctrl)

        pid = self.store.upsert_proposal(
            fingerprint="nl-tool-1",
            source="mail",
            title="VIP Mail: Contract Signature",
            reason="Unread VIP email",
            suggested_action="Review contract",
            priority="high",
            now_ts=int(base.timestamp()),
        )
        assert pid is not None

        res_list = json.loads(handler({"action": "list"}))
        self.assertTrue(res_list["ok"])
        self.assertIn("[HIGH]", res_list["message"])
        self.assertIn("Contract Signature", res_list["message"])

        res_snooze = json.loads(handler({"action": "snooze", "proposal_id": pid, "duration": "2h"}))
        self.assertTrue(res_snooze["ok"])
        self.assertIn("Snoozed proposal", res_snooze["message"])

        res_quiet = json.loads(handler({"action": "set_quiet", "value": "23:00-07:00"}))
        self.assertTrue(res_quiet["ok"])
        self.assertEqual(saved_quiet[-1], "23:00-07:00")

        res_ttl = json.loads(handler({"action": "set_ttl", "value": "14"}))
        self.assertTrue(res_ttl["ok"])
        self.assertEqual(saved_ttl[-1], 14)

        res_dec = json.loads(handler({"action": "decline", "proposal_id": pid}))
        self.assertTrue(res_dec["ok"])
        self.assertEqual(len(self.store.list_declines()), 1)

        res_bad = json.loads(handler({"action": "snooze", "proposal_id": pid}))
        self.assertFalse(res_bad["ok"])
        self.assertIn("duration", res_bad["error"])


if __name__ == "__main__":
    unittest.main()
