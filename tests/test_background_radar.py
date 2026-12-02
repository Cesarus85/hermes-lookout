"""Unit tests for v0.2 BackgroundRadar, Proposals Inbox, read-only MCP enforcement,
and length-invariant decline matching.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tests._loader import load_plugin_package

pkg = load_plugin_package()
from hermes_proactive_pkg.background_radar import BackgroundRadar
from hermes_proactive_pkg.commands import ProactiveController
from hermes_proactive_pkg.config import load_proactive_config
from hermes_proactive_pkg.store import ProactiveStore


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

        self.store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-proactive")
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
        self.assertTrue(any("Fehlgeschlagener Cronjob: OAuth Check" in t for t in titles))
        self.assertTrue(any("Ungated Agent-Watcher: Slack Poller" in t for t in titles))
        self.assertTrue(any("Breite Zustellung" in t and "Slack Poller" in t for t in titles))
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
            profile_name_provider=lambda: "ares",
            on_clear_runtime=lambda: None,
            radar=self.radar,
            set_radar_enabled=lambda val: self.cfg_dict["background_radar"].__setitem__("enabled", val),
        )
        out = ctrl.handle_slash(f"inbox decline {target['id']}")
        self.assertIn("dauerhaft abgelehnt", out)
        self.assertEqual(len(self.store.list_declines()), 1)

    def test_length_invariant_decline_matching_catches_short_reproposal(self):
        # Mirrors the exact real-world Ares test: verbose declined prompt vs. short re-proposal!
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

        # /proact inbox clear empties open proposals cleanly
        self.assertEqual(self.store.clear_open_proposals(), 1)
        self.assertEqual(len(self.store.list_proposals(state="open")), 0)


if __name__ == "__main__":
    unittest.main()
