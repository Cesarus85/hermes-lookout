"""Tests for Module 1 (ConversationGuard) and Module 3 (DeliveryGate)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from tests._loader import load_plugin_package

pkg = load_plugin_package()
from hermes_lookout_pkg.config import load_proactive_config
from hermes_lookout_pkg.conversation_guard import ConversationGuard
from hermes_lookout_pkg.delivery_gate import DeliveryGate
from hermes_lookout_pkg.store import ProactiveStore


@dataclass
class FakeCronExecution:
    job_id: str
    job_name: str
    execution_id: str = "exec-1"
    source: str = "builtin"
    scheduled_instant: str | None = None
    started_at: str | None = None
    profile: str = "default"


class TestConversationGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "hermes_home"
        (self.home / "cron").mkdir(parents=True)
        self.jobs_file = self.home / "cron" / "jobs.json"
        self.jobs_file.write_text(
            json.dumps({
                "jobs": [
                    {
                        "id": "job-dentist",
                        "name": "Dentist reminder",
                        "enabled": True,
                        "schedule": {"kind": "once", "run_at": "2026-12-03T18:00:00+01:00"},
                        "prompt": "Remind about dentist appointment Thursday 15:00",
                    }
                ]
            }),
            encoding="utf-8",
        )
        self.store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-lookout")
        self.cfg_dict = {"mode": "suggest"}
        self.surface = "telegram"
        self.native_cards = False
        self.guard = ConversationGuard(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            native_cards_detector=lambda: self.native_cards,
            surface_provider=lambda: self.surface,
            in_cron_provider=lambda: False,
            delegated_child_provider=lambda: False,
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_prompt_section_gating_modes_and_surfaces(self):
        # Active on interactive telegram
        self.assertIn("Proactive scheduling rules", self.guard.build_system_prompt_section({"platform": "telegram"}))
        # Silent on api_server (Nova left out in v0.1)
        self.assertEqual("", self.guard.build_system_prompt_section({"platform": "api_server"}))
        # Silent in shadow & off modes
        self.cfg_dict["mode"] = "shadow"
        self.assertEqual("", self.guard.build_system_prompt_section({"platform": "telegram"}))
        self.cfg_dict["mode"] = "off"
        self.assertEqual("", self.guard.build_system_prompt_section({"platform": "telegram"}))
        # Yields automatically once upstream PR #158289 lands
        self.cfg_dict["mode"] = "suggest"
        self.native_cards = True
        self.assertEqual("", self.guard.build_system_prompt_section({"platform": "telegram"}))

    def test_duplicate_veto_in_suggest_and_passive_in_shadow(self):
        args = {
            "action": "create",
            "name": "Zahnarzt Erinnerung",
            "schedule": "in 24h",
            "prompt": "Remind about dentist appointment Thursday 15:00",
            "deliver": "origin",
        }
        # Shadow logs but returns None
        self.cfg_dict["mode"] = "shadow"
        self.assertIsNone(self.guard.on_pre_tool_call(tool_name="cronjob_manage", args=args, task_id="t1"))
        events = self.store.list_shadow_events()
        self.assertEqual(events[0]["kind"], "duplicate_veto_shadow")

        # Suggest vetoes cleanly
        self.cfg_dict["mode"] = "suggest"
        verdict = self.guard.on_pre_tool_call(tool_name="cronjob_manage", args=args, task_id="t1")
        assert verdict is not None
        self.assertEqual(verdict["action"], "block")
        self.assertIn("job-dentist", verdict["message"])

    def test_approval_fallback_and_decline_memory(self):
        args = {
            "action": "create",
            "name": "Politician watch",
            "schedule": "every 24h",
            "prompt": "Check social account posts daily",
            "deliver": "origin",
        }
        verdict = self.guard.on_pre_tool_call(
            tool_name="cronjob_manage",
            args=args,
            task_id="t2",
            tool_call_id="tc-42",
            session_id="s-1",
        )
        assert verdict is not None
        self.assertEqual(verdict["action"], "approve")
        self.assertIn("Schedule this job?", verdict["message"])

        # User denies -> recorded in declines table
        self.guard.on_post_approval_response(tool_call_id="tc-42", session_id="s-1", choice="deny")
        declines = self.store.list_declines()
        self.assertEqual(len(declines), 1)

        # Re-proposing with different schedule phrasing ("every 1d") is blocked!
        args2 = dict(args, name="Daily social check", schedule="every 1d")
        verdict2 = self.guard.on_pre_tool_call(
            tool_name="cronjob_manage", args=args2, task_id="t3", session_id="s-2"
        )
        assert verdict2 is not None
        self.assertEqual(verdict2["action"], "block")
        self.assertIn("previously declined", verdict2["message"])

    def test_api_server_stays_untouched(self):
        self.surface = "api_server"
        args = {"action": "create", "name": "Nova Job", "schedule": "every 1h", "prompt": "Check status"}
        self.assertIsNone(self.guard.on_pre_tool_call(tool_name="cronjob_manage", args=args, task_id="t-api"))

    def test_script_only_card_preview_and_script_duplicate(self):
        # Seed the script file under hermes_home/scripts/ so pre-flight script check passes
        gh_script = self.home / "scripts" / "gh_watch.py"
        gh_script.parent.mkdir(parents=True, exist_ok=True)
        gh_script.write_text("print('ok')\n", encoding="utf-8")
        # Card explicitly shows script-only mode, script name, repeat, and deliver=all warning
        verdict = self.guard.on_pre_tool_call(
            tool_name="cronjob_manage",
            args={
                "action": "create",
                "name": "GitHub Watcher",
                "schedule": "every 1h",
                "repeat": "forever",
                "deliver": "all",
                "no_agent": True,
                "script": "scripts/gh_watch.py",
                "prompt": "",
            },
            task_id="t-script",
            session_id="s-script",
        )
        assert verdict is not None
        self.assertEqual(verdict["action"], "approve")
        self.assertIn("script-only (no_agent) — gh_watch.py", verdict["message"])
        self.assertIn("every 1h (recurring)", verdict["message"])
        self.assertIn("all (all connected channels!)", verdict["message"])
        self.assertIn("runs script `gh_watch.py`", verdict["message"])

        # Seed existing script-only job and verify duplicate match by script basename
        existing = json.loads(self.jobs_file.read_text(encoding="utf-8"))
        existing["jobs"].append({
            "id": "job-script-1",
            "name": "Existing GH Script",
            "enabled": True,
            "no_agent": True,
            "script": "gh_watch.py",
            "prompt": "",
            "schedule": {"kind": "interval", "minutes": 60},
        })
        self.jobs_file.write_text(json.dumps(existing), encoding="utf-8")

        dup_verdict = self.guard.on_pre_tool_call(
            tool_name="cronjob_manage",
            args={
                "action": "create",
                "name": "Completely Different Name",
                "schedule": "every 30m",
                "no_agent": True,
                "script": "scripts/gh_watch.py",
                "prompt": "",
            },
            task_id="t-dup-script",
        )
        assert dup_verdict is not None
        self.assertEqual(dup_verdict["action"], "block")
        self.assertIn("job-script-1", dup_verdict["message"])

    def test_dangling_announcement_and_family_brain_exemption(self):
        # Dangling announcement without cronjob_manage triggers tailored notice
        dangling = self.guard.check_phantom_schedule(
            response_text="Skript läuft deterministisch. Jetzt der Cron-Job mit Monitor-Gate:",
            session_id="s-dangle",
            platform="desktop",
        )
        assert dangling is not None
        self.assertIn("was **not** created", dangling)

        # Successful family-brain write suppresses phantom warning
        self.guard.on_post_tool_call(
            tool_name="family_brain_create_task",
            args={"title": "Friseur Freitag 15:00"},
            result=json.dumps({"success": True, "id": "fb-1"}),
            task_id="t-fb",
            session_id="s-fb",
        )
        self.assertIsNone(
            self.guard.check_phantom_schedule(
                response_text="Ich habe eine Erinnerung für Freitag um 14:00 angelegt.",
                session_id="s-fb",
                platform="desktop",
            )
        )

        # Read-only family_brain_list does NOT suppress phantom warning
        self.guard.on_post_tool_call(
            tool_name="family_brain_list",
            args={},
            result=json.dumps({"items": []}),
            task_id="t-fblist",
            session_id="s-fblist",
        )
        warned = self.guard.check_phantom_schedule(
            response_text="Ich habe eine Erinnerung für Freitag um 14:00 angelegt.",
            session_id="s-fblist",
            platform="desktop",
        )
        self.assertIsNotNone(warned)

    def test_phantom_schedule_guard(self):
        # Without cronjob_manage call -> appends warning
        rewritten = self.guard.check_phantom_schedule(
            response_text="Ich habe eine Erinnerung für morgen um 09:00 angelegt.",
            session_id="s-local",
            platform="telegram",
        )
        assert rewritten is not None
        self.assertIn("No scheduled job was actually saved", rewritten)

        # With successful cronjob_manage call -> untouched
        self.guard.on_post_tool_call(
            tool_name="cronjob_manage",
            args={"action": "create", "name": "Bank", "schedule": "in 12h"},
            result=json.dumps({"success": True, "job_id": "job-bank", "name": "Bank", "schedule": "in 12h"}),
            task_id="t-ok",
            session_id="s-ok",
        )
        self.assertIsNone(
            self.guard.check_phantom_schedule(
                response_text="Ich habe eine Erinnerung für morgen um 09:00 angelegt.",
                session_id="s-ok",
                platform="telegram",
            )
        )
        self.assertEqual(len(self.store.list_created_jobs()), 1)

    def test_v054_pre_tool_call_validates_script_and_monitor_script_paths(self):
        # Missing script path -> blocked BEFORE approval card!
        res_missing = self.guard.on_pre_tool_call(
            tool_name="cronjob_manage",
            args={
                "action": "create",
                "name": "Ghost Script",
                "no_agent": True,
                "script": str(self.home / "scripts" / "does_not_exist.py"),
                "schedule": "every 1h",
            },
            session_id="s-script-1",
            platform="telegram",
        )
        assert res_missing is not None
        self.assertEqual(res_missing["action"], "block")
        self.assertIn("does not exist", res_missing["message"])

        # no_agent=True without script -> blocked!
        res_empty = self.guard.on_pre_tool_call(
            tool_name="cronjob_manage",
            args={"action": "create", "name": "Empty NoAgent", "no_agent": True, "schedule": "every 1h"},
            session_id="s-script-2",
            platform="telegram",
        )
        assert res_empty is not None
        self.assertEqual(res_empty["action"], "block")

        # Existing script -> proceeds cleanly to approval card!
        script_file = self.home / "scripts" / "real_check.py"
        script_file.parent.mkdir(parents=True, exist_ok=True)
        script_file.write_text("print('ok')\n", encoding="utf-8")
        res_ok = self.guard.on_pre_tool_call(
            tool_name="cronjob_manage",
            args={
                "action": "create",
                "name": "Real Script",
                "no_agent": True,
                "script": str(script_file),
                "schedule": "every 1h",
            },
            session_id="s-script-3",
            platform="telegram",
        )
        assert res_ok is not None
        self.assertEqual(res_ok["action"], "approve")

        # Inline shell command with pipe/env -> NOT falsely blocked!
        res_inline = self.guard.on_pre_tool_call(
            tool_name="cronjob_manage",
            args={
                "action": "create",
                "name": "Inline Check",
                "prompt": "Report status",
                "monitor_script": "curl -s https://example.com | grep -q ok",
                "schedule": "every 1h",
            },
            session_id="s-script-4",
            platform="telegram",
        )
        assert res_inline is not None
        self.assertEqual(res_inline["action"], "approve")


class TestDeliveryGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "hermes_home"
        (self.home / "cron").mkdir(parents=True)
        (self.home / "cron" / "jobs.json").write_text(
            json.dumps({
                "jobs": [
                    {"id": "job-rec", "name": "Inbox Watch", "deliver": "telegram:chat-rec", "schedule": {"kind": "interval", "minutes": 30}},
                    {"id": "job-once", "name": "Flight Checkin", "schedule": {"kind": "once", "run_at": "2026-12-03T10:00:00Z"}, "repeat": 1},
                ]
            }),
            encoding="utf-8",
        )
        self.store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-lookout")
        self.cfg_dict = {
            "mode": "suggest",
            "delivery_gate": {
                "daily_cap_per_target": 2,
                "quiet_hours": "22:00-07:30",
                "repeat_threshold": 3,
                "max_hold_hours": 12,
            },
        }
        self.execution: FakeCronExecution | None = FakeCronExecution(job_id="job-rec", job_name="Inbox Watch")
        self.tool_error = False
        self.now = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
        self.gate = DeliveryGate(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            cron_execution_provider=lambda: self.execution,
            delivery_platforms_provider=lambda _job_id=None: ("telegram",),
            tool_error_provider=lambda _sid: self.tool_error,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_repeat_suppression_notice_and_silent_and_reset_on_change(self):
        self.cfg_dict["delivery_gate"]["daily_cap_per_target"] = 10
        # 1st and 2nd identical (ignoring numbers/times) -> pass through unchanged
        self.assertIsNone(self.gate.transform_cron_output(response_text="12 offene Tickets um 09:00"))
        self.assertIsNone(self.gate.transform_cron_output(response_text="14 offene Tickets um 10:00"))
        # 3rd identical -> pause notice appended
        r3 = self.gate.transform_cron_output(response_text="15 offene Tickets um 11:00")
        assert r3 is not None
        self.assertIn("hermes cron pause job-rec", r3)
        # 4th identical -> suppressed to [SILENT]
        r4 = self.gate.transform_cron_output(response_text="16 offene Tickets um 12:00")
        self.assertEqual(r4, "[SILENT]")
        # Changed output -> delivered again, streak resets
        self.assertIsNone(self.gate.transform_cron_output(response_text="Neuer kritischer Ausfall auf Spark1!"))

    def test_tool_error_and_cron_failure_always_bypass(self):
        self.cfg_dict["delivery_gate"]["daily_cap_per_target"] = 1
        # Fill budget
        self.assertIsNone(self.gate.transform_cron_output(response_text="Erstes Update"))
        # Next normal run would be held, but [CRON_FAILURE] bypasses!
        self.assertIsNone(self.gate.transform_cron_output(response_text="[CRON_FAILURE] Token expired"))
        # Tool error bypasses too!
        self.tool_error = True
        self.assertIsNone(self.gate.transform_cron_output(response_text="Schreibfehler bei Backup"))

    def test_oneshot_bypasses_quiet_hours_and_cap(self):
        self.now = datetime(2026, 12, 2, 23, 30, tzinfo=timezone.utc)  # quiet hours
        self.execution = FakeCronExecution(job_id="job-once", job_name="Flight Checkin")
        self.assertIsNone(self.gate.transform_cron_output(response_text="Check-in öffnet jetzt!"))

    def test_quiet_hours_hold_and_digest_flush_on_next_allowed_run(self):
        # 23:00 (quiet) -> held as [SILENT]
        self.now = datetime(2026, 12, 2, 23, 0, tzinfo=timezone.utc)
        res_quiet = self.gate.transform_cron_output(response_text="Nacht-Update: Backup erfolgreich")
        self.assertEqual(res_quiet, "[SILENT]")

        # Next morning 08:00 -> regular message carries held digest!
        self.now = datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc)
        res_morning = self.gate.transform_cron_output(response_text="Guten Morgen, 2 neue Termine.")
        assert res_morning is not None
        self.assertIn("Guten Morgen, 2 neue Termine.", res_morning)
        self.assertIn("Also held earlier (1)", res_morning)
        self.assertIn("Nacht-Update: Backup erfolgreich", res_morning)

    def test_interactive_chat_never_touched(self):
        self.execution = None
        self.now = datetime(2026, 12, 2, 23, 30, tzinfo=timezone.utc)
        self.assertIsNone(self.gate.transform_cron_output(response_text="Normale Chat-Antwort"))


if __name__ == "__main__":
    unittest.main()
