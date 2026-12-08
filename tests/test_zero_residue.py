"""End-to-end Zero-Residue & Clean-Rollback verification test.

Simulates a full Hermes profile directory (SOUL.md, MEMORY.md, USER.md, config.yaml,
cron/jobs.json, state.db), runs hermes-lookout through register -> shadow -> suggest
-> slash commands -> cron deliveries -> disable/unload -> teardown --purge, and asserts
that EVERY pre-existing profile file is byte-for-byte identical and ZERO plugin files
remain on disk.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from tests._loader import load_plugin_package

pkg = load_plugin_package()


class FakePluginContext:
    """Minimal stand-in for Hermes PluginContext exercising the real register(ctx) path."""

    def __init__(self, profile_name: str = "personal"):
        self.profile_name = profile_name
        self.settings: dict = {"mode": "shadow"}
        self.hooks: dict[str, list] = {}
        self.prompt_sections: dict = {}
        self.commands: dict = {}
        self.cli_commands: dict = {}
        self.tools: dict = {}
        self.telegram_handlers: list = []
        self.idle_tasks: dict = {}
        self.unload_callbacks: list = []
        self.cron_exec = None
        self.surface = "telegram"

    def get_config(self, key: str, default=None):
        return self.settings.get(key, default)

    def set_config(self, key: str, value) -> None:
        self.settings[key] = value

    def current_cron_execution(self):
        return self.cron_exec

    def cron_delivery_platforms(self, _job_id=None):
        return ("telegram",)

    def session_surface(self) -> str:
        return self.surface

    def in_delegated_child(self) -> bool:
        return False

    def register_system_prompt_section(self, section_id, content, *, position="after_memory", max_chars=4000):
        self.prompt_sections[section_id] = (content, position, max_chars)

    def register_hook(self, hook_name, callback, *, hold_stream=False):
        self.hooks.setdefault(hook_name, []).append((callback, hold_stream))

    def register_command(self, name, handler, description="", args_hint=""):
        self.commands[name] = handler

    def register_cli_command(self, name, help="", setup_fn=None, handler_fn=None, description=""):
        self.cli_commands[name] = (setup_fn, handler_fn)

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools[name] = (toolset, schema, handler, kwargs)

    def register_telegram_handler(self, factory):
        self.telegram_handlers.append(factory)

    def register_idle_task(self, name, fn, *, interval_hours, min_idle_hours=2.0, first_run="defer"):
        self.idle_tasks[name] = (fn, interval_hours, min_idle_hours, first_run)

    def on_unload(self, callback):
        self.unload_callbacks.append(callback)

    def simulate_unload(self):
        for cb in reversed(self.unload_callbacks):
            cb()
        self.hooks.clear()
        self.prompt_sections.clear()
        self.commands.clear()
        self.cli_commands.clear()
        self.tools.clear()
        self.telegram_handlers.clear()
        self.idle_tasks.clear()
        self.unload_callbacks.clear()


def _snapshot_tree(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = str(path.relative_to(root))
            # Hermes core's own load_config() creates internal config backups under backups/config/
            if rel.startswith("backups/config/"):
                continue
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


class TestZeroResidueLifecycle(unittest.TestCase):
    def test_profile_files_byte_identical_after_full_lifecycle_and_teardown(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "profile_personal"
            (home / "cron").mkdir(parents=True)

            # Seed realistic pre-existing profile files
            (home / "SOUL.md").write_text("# TestAgent\nBe concise and helpful.\n", encoding="utf-8")
            (home / "MEMORY.md").write_text("- User prefers concise summaries\n", encoding="utf-8")
            (home / "USER.md").write_text("Name: Test User\n", encoding="utf-8")
            (home / "config.yaml").write_text("model:\n  default: qwen3.8-flash-next\n", encoding="utf-8")
            (home / "cron" / "jobs.json").write_text(
                json.dumps([{"id": "existing-1", "name": "Daily Briefing", "no_agent": True, "enabled": True}]),
                encoding="utf-8",
            )
            (home / "state.db").write_bytes(b"fake-sqlite-bytes-must-not-change")

            before_snapshot = _snapshot_tree(home)

            old_home = os.environ.get("HERMES_HOME")
            os.environ["HERMES_HOME"] = str(home)
            try:
                ctx = FakePluginContext(profile_name="personal")
                pkg.register(ctx)

                # Verify streaming is NOT blocked on interactive chat
                transform_entries = ctx.hooks["transform_llm_output"]
                self.assertEqual(len(transform_entries), 1)
                self.assertFalse(transform_entries[0][1], "hold_stream must be False to keep streaming intact")

                # 1. Start in shadow mode: system prompt is empty, pre_tool_call is non-intrusive
                prompt_fn = ctx.prompt_sections["hermes-lookout.scheduling-guidance"][0]
                self.assertEqual(prompt_fn({"platform": "telegram"}), "")

                pre_tool = ctx.hooks["pre_tool_call"][0][0]
                post_approval = ctx.hooks["post_approval_response"][0][0]
                transform = ctx.hooks["transform_llm_output"][0][0]
                slash = ctx.commands["lookout"]
                self.assertIn("lookout_inbox", ctx.tools)
                self.assertEqual(len(ctx.telegram_handlers), 1)
                tool_handler = ctx.tools["lookout_inbox"][2]
                tool_status = json.loads(tool_handler({"action": "status"}))
                self.assertTrue(tool_status["ok"])
                self.assertIn("hermes-lookout", tool_status["message"])

                # Trigger shadow log
                self.assertIsNone(
                    pre_tool(
                        tool_name="cronjob_manage",
                        args={"action": "create", "name": "Daily Briefing", "schedule": "0 6 * * *", "prompt": "Brief"},
                        task_id="t1",
                    )
                )

                # 2. Switch to suggest via slash command
                reply = slash("mode suggest")
                self.assertIn("suggest", reply)
                self.assertIn("Proactive scheduling rules", prompt_fn({"platform": "telegram"}))

                # Trigger approval fallback + explicit denial -> writes to plugin-data/hermes-lookout/ledger.db
                verdict = pre_tool(
                    tool_name="cronjob_manage",
                    args={"action": "create", "name": "Test Watch", "schedule": "every 1h", "prompt": "Check feed"},
                    task_id="t2",
                    tool_call_id="tc-99",
                    session_id="s-99",
                )
                self.assertEqual(verdict["action"], "approve")
                post_approval(tool_call_id="tc-99", session_id="s-99", choice="deny")

                # Trigger phantom guard
                rewritten = transform(
                    response_text="I have scheduled a reminder for tomorrow at 08:00.",
                    session_id="s-phantom",
                    platform="telegram",
                )
                self.assertIsNotNone(rewritten)
                self.assertIn("No scheduled job", rewritten)

                # Confirm plugin data exists ONLY under plugin-data/hermes-lookout
                plugin_dir = home / "plugin-data" / "hermes-lookout"
                self.assertTrue((plugin_dir / "ledger.db").is_file())

                # Verify idle task and pre_llm_call were registered cleanly in memory
                self.assertIn("radar", ctx.idle_tasks)
                self.assertIn("pre_llm_call", ctx.hooks)
                pre_llm = ctx.hooks["pre_llm_call"][0][0]
                self.assertIsNone(pre_llm(session_id="local-z1", user_message="Hallo", platform="desktop"))
                self.assertIn("Read-Only Radar Scan", slash("scan"))

                # Verify status & doctor & audit commands work
                self.assertIn("hermes-lookout", slash("status"))
                self.assertIn("foreign_files_mutated:  none", slash("doctor"))
                self.assertIn("duplicate_veto_shadow", slash("audit"))

                # 3. Switch off -> prompt immediately vanishes
                self.assertIn("off", slash("off"))
                self.assertEqual(prompt_fn({"platform": "telegram"}), "")

                # 4. Run CLI teardown --purge + simulate plugin unload
                import argparse
                setup_fn, handler_fn = ctx.cli_commands["lookout"]
                parser = argparse.ArgumentParser()
                setup_fn(parser)
                ns = parser.parse_args(["teardown", "--purge"])
                self.assertEqual(handler_fn(ns), 0)
                ctx.simulate_unload()
                self.assertEqual(ctx.tools, {})

                # Remove empty parent plugin-data dir if empty (Hermes creates plugin-data root)
                if (home / "plugin-data").is_dir() and not any((home / "plugin-data").iterdir()):
                    (home / "plugin-data").rmdir()

                after_snapshot = _snapshot_tree(home)
                self.assertEqual(
                    before_snapshot,
                    after_snapshot,
                    f"Profile state differed after teardown!\nBefore: {before_snapshot}\nAfter:  {after_snapshot}",
                )
            finally:
                if old_home is None:
                    os.environ.pop("HERMES_HOME", None)
                else:
                    os.environ["HERMES_HOME"] = old_home


if __name__ == "__main__":
    unittest.main()
