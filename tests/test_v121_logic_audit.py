"""Comprehensive v1.2.1 regression tests covering the full hermes-lookout logic audit."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _loader import load_plugin_package

load_plugin_package()

from hermes_lookout_pkg.background_radar import BackgroundRadar  # noqa: E402
from hermes_lookout_pkg.commands import ProactiveController  # noqa: E402
from hermes_lookout_pkg.config import load_proactive_config as load_config  # noqa: E402
from hermes_lookout_pkg.conversation_guard import (  # noqa: E402
    ConversationGuard,
    detect_native_schedule_cards,
)
from hermes_lookout_pkg.delivery_gate import DeliveryGate  # noqa: E402
from hermes_lookout_pkg.normalize import (  # noqa: E402
    decline_topic_tokens,
    detect_phantom_schedule_claim,
    extract_entity_anchors,
    fingerprint_text,
    normalize_text,
    strip_proposal_boilerplate,
)
from hermes_lookout_pkg.store import ProactiveStore  # noqa: E402
from hermes_lookout_pkg.telegram_buttons import (  # noqa: E402
    build_card_html,
    is_authorized_callback,
)
from hermes_lookout_pkg.tools import build_lookout_inbox_handler  # noqa: E402


class TestV121LogicAudit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.store = ProactiveStore(data_dir=self.tmp / "data")
        self.now_dt = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
        self.now_ts = int(self.now_dt.timestamp())

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _record_decline_simple(self, *, fp: str, summary: str, prompt_text: str, now_ts: int) -> int:
        return self.store.record_decline(
            fingerprint=fp,
            target_key="*",
            schedule_norm="",
            prompt_norm=normalize_text(prompt_text),
            summary=summary,
            expire_days=30,
            now_ts=now_ts,
        )

    # ── 1. Decline boilerplate & entity anchor isolation (production D#17 fix) ──

    def test_single_imap_decline_does_not_block_unrelated_emails(self) -> None:
        """Exact regression for production bug where declining ONE IMAP email blocked every later email."""
        # Simulate legacy D#17 stored with raw IMAP boilerplate in prompt_norm
        self._record_decline_simple(
            fp="d17-weihnachtsmarkt",
            summary="Important Mail: Morgen Termin am Weihnachtsmarkt",
            prompt_text=(
                "Important Mail: Morgen Termin am Weihnachtsmarkt — "
                "Unread email from Alice Example <alice@t-online.de> (via imap, left unread)."
            ),
            now_ts=self.now_ts - 3600,
        )
        # Also record legitimate topic declines that MUST keep blocking their own topics
        self._record_decline_simple(
            fp="d5-depot",
            summary="Important Mail: Depot-Check",
            prompt_text="Important Mail: Depot-Check: Jetzt Zinsen sichern",
            now_ts=self.now_ts - 86400,
        )
        self._record_decline_simple(
            fp="d9-wordfence",
            summary="Important Mail: [Wordfence Alert]",
            prompt_text="Important Mail: [Wordfence Alert] Problems found on example.org",
            now_ts=self.now_ts - 86400,
        )

        # Unrelated IMAP emails MUST pass freely!
        unrelated_cases = [
            (
                "Important Mail: Ihre Rechnung von Apple",
                "Unread email from Apple <no_reply@email.apple.com> (via imap, left unread).",
            ),
            (
                "Important Mail: Beurlaubung Schueler",
                "Unread email from School Office <office@schule.example.de> (via imap, left unread).",
            ),
            (
                "Important Mail: Weihnachtsfeier Schuetzenverein",
                "Unread email from Club <vorstand@verein.example.de> (via imap, left unread).",
            ),
        ]
        for title, reason in unrelated_cases:
            match = self.store.find_matching_decline(
                fingerprint=fingerprint_text(title),
                prompt_text=f"{title} {reason}",
                summary_text=title,
                now_ts=self.now_ts,
            )
            self.assertIsNone(match, f"Unrelated mail was falsely blocked by D#17: {title!r} -> {match}")

        # Legitimate topic declines MUST still match!
        self.assertIsNotNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Depot-Check fuer Ihr Portfolio"),
                prompt_text="Important Mail: Depot-Check fuer Ihr Portfolio (via imap, left unread).",
                summary_text="Important Mail: Depot-Check fuer Ihr Portfolio",
                now_ts=self.now_ts,
            )
        )
        self.assertIsNotNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Wordfence Alert New security warning"),
                prompt_text="Important Mail: [Wordfence Alert] New security warning on example.org (via imap, left unread).",
                summary_text="Important Mail: [Wordfence Alert] New security warning",
                now_ts=self.now_ts,
            )
        )

        # Declining one email from a family member in December (MEZ) MUST NOT block unrelated
        # emails from the SAME sender in December (MEZ)!
        self._record_decline_simple(
            fp="d15-same-sender",
            summary="Mail ↔ Kalender Abgleich: Kinderschutzbund Verkauf",
            prompt_text=(
                "mail kalender abgleich kinderschutzbund verkauf "
                "sibylle maier <sibylle@example.de> abgesagt 12 dez mez termin änderung"
            ),
            now_ts=self.now_ts - 86400,
        )
        same_sender_match = self.store.find_matching_decline(
            fingerprint=fingerprint_text("Weihnachtsfeier Schuetzen"),
            prompt_text=(
                "unread mail Sibylle Maier <sibylle@example.de> "
                "Aktualisierte Einladung: Weihnachtsfeier Schützen - So 13. Dez. 2026 14:00 - 17:00 (MEZ) (Stefan Maier)"
            ),
            summary_text="Important Mail: Aktualisierte Einladung: Weihnachtsfeier Schützen - So 13. Dez. 2026 14:00 - 17:00 (MEZ)",
            now_ts=self.now_ts,
        )
        self.assertIsNone(
            same_sender_match,
            f"Unrelated email from same sender was falsely blocked by D#15: {same_sender_match}",
        )

    def test_decline_boilerplate_stripping_and_date_conflict_and_anchors(self) -> None:
        cleaned = strip_proposal_boilerplate(
            "Important Mail: Re: Invoice 123 (via imap, left unread) — Unread email from Bob <bob@gmail.com>"
        )
        self.assertNotIn("imap", cleaned.lower())
        self.assertNotIn("left unread", cleaned.lower())

        tokens = decline_topic_tokens(
            "Important Mail: Unread email via imap left unread from user@t-online.de"
        )
        self.assertNotIn("imap", tokens)
        self.assertNotIn("unread", tokens)
        self.assertNotIn("email", tokens)
        self.assertNotIn("via", tokens)

        # Generic email domains, dates, and hyphenated boilerplate are NOT entity anchors
        anchors = extract_entity_anchors(
            "E-Mail from no-reply@t-online.de follow-up 2026-12-10 api/voice https://zoom.us/j/123"
        )
        self.assertFalse(any(a in anchors for a in ("e-mail", "no-reply", "t-online", "follow-up", "2026-12-10", "api/voice")))

        # Recurring dated report decline (Depot-Check - 07.12.2026) MUST block later dated edition (10.12.2026)!
        self._record_decline_simple(
            fp="depot-0712",
            summary="Important Mail: Depot-Check – 07.12.2026",
            prompt_text="Important Mail: Depot-Check – 07.12.2026",
            now_ts=self.now_ts - 86400,
        )
        self.assertIsNotNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Depot-Check 10.12.2026"),
                prompt_text="Important Mail: Depot-Check – 10.12.2026 (via imap, left unread).",
                summary_text="Important Mail: Depot-Check – 10.12.2026",
                now_ts=self.now_ts,
            )
        )

        # Conflicting explicit dates on scheduled events/invites MUST prevent cross-date decline suppression
        self._record_decline_simple(
            fp="cal-workshop-2912",
            summary="Upcoming Event: Team Workshop 29.12.",
            prompt_text="Upcoming Event: Team Workshop 29.12.",
            now_ts=self.now_ts - 3600,
        )
        self.assertIsNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Team Workshop 04.01."),
                prompt_text="Upcoming Event: Team Workshop 04.01.",
                summary_text="Team Workshop 04.01.",
                now_ts=self.now_ts,
            )
        )
        self.assertIsNotNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Team Workshop 29.12."),
                prompt_text="Upcoming Event: Team Workshop 29.12.",
                summary_text="Team Workshop 29.12.",
                now_ts=self.now_ts,
            )
        )

    # ── 2. has_similar_proposal, long fingerprints, reopening resolved, snooze TTL ──

    def test_has_similar_proposal_open_only_prefix_aware_and_source_scoped(self) -> None:
        # Accepted or dismissed alert MUST NOT block a fresh incident later
        pid1 = self.store.upsert_proposal(
            fingerprint="health-1",
            source="source_health",
            title="Source degraded: AI Header Triage (3× failed since 2026-12-09 10:00)",
            reason="AI Header Triage check failed 3 consecutive times.",
            suggested_action="Check model.",
            now_ts=self.now_ts - 86400,
        )
        self.assertIsNotNone(pid1)
        assert pid1 is not None
        self.store.set_proposal_state(pid1, "accepted", now_ts=self.now_ts - 80000)

        self.assertFalse(
            self.store.has_similar_proposal(
                title="Source degraded: AI Header Triage (3× failed since 2026-12-10 12:00)",
                reason="AI Header Triage check failed 3 consecutive times.",
                source="source_health",
            )
        )

        # Open cron_health checks with different check prefixes on the SAME job MUST NOT collide
        self.store.upsert_proposal(
            fingerprint="cron-ungated-slack",
            source="cron_health",
            title="Ungated Agent Watcher: Slack Poller",
            reason="Runs every 5 min without a cheap script gate.",
            suggested_action="Add a pre-check script.",
            now_ts=self.now_ts,
        )
        self.assertFalse(
            self.store.has_similar_proposal(
                title="Broadcast Delivery (`deliver: all`): Slack Poller",
                reason="Delivers to every channel.",
                source="cron_health",
            )
        )
        # Same check prefix & same job while open DOES match
        self.assertTrue(
            self.store.has_similar_proposal(
                title="Ungated Agent Watcher: Slack Poller",
                reason="Runs every 5 min.",
                source="cron_health",
            )
        )

        # Peer profile proposals stay isolated from local mail/calendar sources
        self.store.upsert_proposal(
            fingerprint="peer-jarvis-1",
            source="peer:jarvis",
            title="[jarvis] Important Mail: Quarterly Budget Review",
            reason="Peer alert.",
            suggested_action="Review.",
            now_ts=self.now_ts,
        )
        self.assertFalse(
            self.store.has_similar_proposal(
                title="Important Mail: Quarterly Budget Review",
                reason="Local alert.",
                source="mail",
            )
        )

    def test_long_fingerprint_reopen_resolved_and_snooze_ttl_protection(self) -> None:
        long_fp = "peer:jarvis:" + ("a" * 80)
        pid1 = self.store.upsert_proposal(
            fingerprint=long_fp,
            source="peer:jarvis",
            title="Peer alert 1",
            reason="Reason",
            suggested_action="Act",
            now_ts=self.now_ts - 500,
        )
        self.assertIsNotNone(pid1)
        assert pid1 is not None
        # Same >64-char fingerprint upserts cleanly without IntegrityError (returns None when already open)
        pid2 = self.store.upsert_proposal(
            fingerprint=long_fp,
            source="peer:jarvis",
            title="Peer alert 1",
            reason="Reason",
            suggested_action="Act",
            now_ts=self.now_ts - 400,
        )
        self.assertIsNone(pid2)

        # Resolve via long_fp and verify reopening on recurrence
        resolved_n = self.store.resolve_proposals_by_fingerprints([long_fp], now_ts=self.now_ts - 300)
        self.assertEqual(resolved_n, 1)
        pid3 = self.store.upsert_proposal(
            fingerprint=long_fp,
            source="peer:jarvis",
            title="Peer alert 1 recurred",
            reason="Back again",
            suggested_action="Act",
            now_ts=self.now_ts,
        )
        self.assertEqual(pid3, pid1)
        row = self.store.get_proposal(pid1)
        assert row is not None
        self.assertEqual(row["state"], "open")
        self.assertIsNone(row["notified_at"])

        # Expired proposals stay closed forever
        self.store.set_proposal_state(pid1, "expired", now_ts=self.now_ts)
        reopened_exp = self.store.upsert_proposal(
            fingerprint=long_fp,
            source="peer:jarvis",
            title="Peer alert 1",
            reason="Still expired",
            suggested_action="Act",
            now_ts=self.now_ts + 60,
        )
        self.assertIsNone(reopened_exp)

        # Snooze for 7 days MUST NOT be expired by 72h TTL when it wakes up!
        pid_snz = self.store.upsert_proposal(
            fingerprint="snoozed-week-1",
            source="mail",
            title="Important Mail: Weekly report",
            reason="Review later",
            suggested_action="Review",
            now_ts=self.now_ts - (8 * 86400),
        )
        assert pid_snz is not None
        wake_ts = self.now_ts - 600  # woke 10 minutes ago after 7d+ snooze
        self.store.snooze_proposal(pid_snz, until_ts=wake_ts, now_ts=self.now_ts - (7 * 86400))
        expired_count = self.store.expire_stale_proposals(max_age_days=3, now_ts=self.now_ts)
        self.assertEqual(expired_count, 0)
        snz_row = self.store.get_proposal(pid_snz)
        assert snz_row is not None
        self.assertEqual(snz_row["state"], "open")

    # ── 3. Priority sorting & adaptive backoff bypass ──

    def test_unnotified_priority_sorting_and_high_bypass_backoff(self) -> None:
        self.store.upsert_proposal(
            fingerprint="low-1", source="markdown_tasks", title="Low task",
            reason="r", suggested_action="a", priority="low", now_ts=self.now_ts - 30,
        )
        self.store.upsert_proposal(
            fingerprint="norm-1", source="mail", title="Normal mail",
            reason="r", suggested_action="a", priority="normal", now_ts=self.now_ts - 20,
        )
        self.store.upsert_proposal(
            fingerprint="high-1", source="mail", title="VIP urgent mail",
            reason="r", suggested_action="a", priority="high", now_ts=self.now_ts - 10,
        )
        top2 = self.store.list_unnotified_open_proposals(limit=2, now_ts=self.now_ts)
        self.assertEqual([r["priority"] for r in top2], ["high", "normal"])

        # High-priority bypass with escalate_backoff=False keeps unanswered_pushes unchanged
        self.store.record_radar_push(target_key="tg:1", proposal_ids=[1], now_ts=self.now_ts - 100, escalate_backoff=True)
        unanswered, _last_ts = self.store.get_adaptive_push_state()
        self.assertEqual(unanswered, 1)
        self.store.record_radar_push(target_key="tg:1", proposal_ids=[2], now_ts=self.now_ts, escalate_backoff=False)
        unanswered2, _last_ts2 = self.store.get_adaptive_push_state()
        self.assertEqual(unanswered2, 1)

    # ── 4. PR #158289 compatibility, duplicate jobs, German date dots ──

    def test_pr158289_schedule_cards_and_duplicate_job_precision(self) -> None:
        cfg = load_config({"mode": "full"})
        guard = ConversationGuard(
            store=self.store,
            get_config=lambda: cfg,
        )

        # Fake approval.gate with schedule_card_skip_reason -> detected as native cards active
        fake_gate = types.ModuleType("approval.gate")
        fake_gate.schedule_card_skip_reason = lambda *_a, **_kw: None  # type: ignore[attr-defined]
        fake_approval = types.ModuleType("approval")
        fake_approval.gate = fake_gate  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {"approval": fake_approval, "approval.gate": fake_gate}):
            self.assertTrue(detect_native_schedule_cards())

        # proposed=true response MUST NOT mark cron_mutated
        guard.on_post_tool_call(
            session_id="s1",
            tool_name="schedule_cronjob",
            arguments={"name": "Daily Digest"},
            result=json.dumps({"proposed": True, "approval_id": "ap-1"}),
        )
        tracker = guard._turns.get("s1")
        self.assertFalse(bool(tracker and tracker.cron_mutated))

        # Native schedule card decline stores target_key="*"
        guard.on_post_approval_response(
            session_id="s1",
            choice="deny",
            kind="schedule",
            description="Daily Digest every morning",
        )
        self.assertIsNotNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Daily Digest every morning"),
                prompt_text="Daily Digest every morning",
                target_key="telegram:99",
            )
        )

        # _find_duplicate_job skips completed jobs and distinguishes numbered names
        jobs_file = self.tmp / "cron" / "jobs.json"
        jobs_file.parent.mkdir(parents=True, exist_ok=True)
        jobs_file.write_text(
            json.dumps({
                "jobs": [
                    {"id": "j-done", "name": "Backup Job", "state": "completed", "prompt": "run backup"},
                    {"id": "j-num", "name": "Report 1", "enabled": True, "prompt": "generate report 1"},
                ]
            }),
            encoding="utf-8",
        )
        guard_with_home = ConversationGuard(
            store=self.store,
            get_config=lambda: cfg,
            hermes_home_provider=lambda: self.tmp,
        )
        self.assertIsNone(
            guard_with_home._find_duplicate_job(
                name="Backup Job", prompt="run backup", schedule_norm="", threshold=0.78
            )
        )
        self.assertIsNone(
            guard_with_home._find_duplicate_job(
                name="Report 2", prompt="generate report 2", schedule_norm="", threshold=0.78
            )
        )
        self.assertIsNotNone(
            guard_with_home._find_duplicate_job(
                name="Report 1", prompt="generate report 1", schedule_norm="", threshold=0.78
            )
        )

    def test_german_ordinal_dates_do_not_split_phantom_schedule_claim(self) -> None:
        # "12. Mai" and "12.12." contain periods that must NOT prematurely terminate the sentence!
        claim1 = detect_phantom_schedule_claim(
            "Ich habe dir die Erinnerung für den 12. Mai um 09:00 Uhr eingerichtet."
        )
        self.assertIsNotNone(claim1)
        claim2 = detect_phantom_schedule_claim(
            "Deine Erinnerung für den 12.12. um 08:00 wurde angelegt."
        )
        self.assertIsNotNone(claim2)

    # ── 5. DeliveryGate target resolution & [SILENT] repeat reset ──

    def test_delivery_gate_resolves_cron_target_and_resets_on_silent(self) -> None:
        cron_dir = self.tmp / "cron"
        cron_dir.mkdir(parents=True, exist_ok=True)
        (cron_dir / "jobs.json").write_text(
            json.dumps({
                "jobs": [
                    {"id": "job-tg", "deliver": "telegram:12345"},
                    {"id": "job-wa", "origin": {"platform": "whatsapp"}},
                ]
            }),
            encoding="utf-8",
        )
        cfg = load_config({
            "mode": "full",
            "delivery_gate": {"daily_cap_per_target": 10, "quiet_hours": "off", "repeat_threshold": 2},
        })
        cur_job = types.SimpleNamespace(job_id="job-tg", job_name="Monitor")
        gate = DeliveryGate(
            store=self.store,
            get_config=lambda: cfg,
            cron_execution_provider=lambda: cur_job,
            delivery_platforms_provider=lambda _jid: None,
            tool_error_provider=lambda _sid: False,
            hermes_home_provider=lambda: self.tmp,
            now_provider=lambda: self.now_dt,
        )
        # H01: Preserve full recipient identity for explicit deliver targets and conservative
        # per-job fallback when origin only provides a bare platform name without chat_id.
        self.assertEqual(gate._resolve_target_key(job_id="job-tg", fallback_platform=""), "telegram:12345")
        self.assertEqual(gate._resolve_target_key(job_id="job-wa", fallback_platform=""), "whatsapp:job:job-wa")

        # Repeat streak resets when job emits [SILENT] (with repeat_threshold=2: 2nd identical adds notice, 3rd suppresses!)
        r1 = gate.transform_cron_output(response_text="Disk usage 92% alert!", session_id="s1")
        self.assertIsNone(r1)  # streak 1: delivered unchanged
        r_silent = gate.transform_cron_output(response_text="[SILENT]", session_id="s2")
        self.assertIsNone(r_silent)  # [SILENT] resets streak to 0!
        # Next alert after [SILENT] is streak 1 again -> delivered unchanged!
        r2 = gate.transform_cron_output(response_text="Disk usage 92% alert!", session_id="s3")
        self.assertIsNone(r2)
        # Immediate back-to-back identical alert hits repeat_threshold=2 -> pause notice appended!
        r3 = gate.transform_cron_output(response_text="Disk usage 92% alert!", session_id="s4")
        self.assertIsNotNone(r3)
        self.assertIn("Disk usage 92% alert!", r3 or "")
        # 3rd consecutive identical alert -> suppressed!
        r4 = gate.transform_cron_output(response_text="Disk usage 92% alert!", session_id="s5")
        self.assertEqual(r4, "[SILENT]")

    # ── 6. Telegram security, HTML safety, scalar config coercion, multimodal input ──

    def test_telegram_group_auth_and_safe_html_card_truncation(self) -> None:
        # Group chat (negative chat_id): unauthorized user in allowed group MUST be rejected when expected_user_id is set
        self.assertFalse(
            is_authorized_callback(
                actual_chat_id="-100999",
                actual_user_id="99999",
                expected_chat_id="-100999",
                expected_user_id="11111",
            )
        )
        self.assertTrue(
            is_authorized_callback(
                actual_chat_id="-100999",
                actual_user_id="11111",
                expected_chat_id="-100999",
                expected_user_id="11111",
            )
        )
        # Private DM from wrong user MUST fail closed
        self.assertFalse(
            is_authorized_callback(
                actual_chat_id="99999",
                actual_user_id="99999",
                expected_chat_id="11111",
                expected_user_id="11111",
            )
        )

        # Card HTML caps at 5 items and escapes special HTML chars without broken tags
        items = [
            {
                "id": i,
                "priority": "high" if i == 1 else "normal",
                "source": "mail",
                "title": f"Alert <script>&{i}</script> " + ("x" * 120),
                "reason": "From A & B <a@b.de> " + ("y" * 180),
                "suggested_action": "Reply <now> & confirm " + ("z" * 140),
            }
            for i in range(1, 8)
        ]
        html_out = build_card_html(items)
        self.assertNotIn("<script>", html_out)
        self.assertIn("&lt;script&gt;", html_out)
        self.assertNotIn("#6", html_out)
        self.assertIn("#5", html_out)

    def test_scalar_config_coercion_and_tools_validation(self) -> None:
        cfg = load_config({
            "background_radar": {
                "sources": "cron_health",
                "markdown_vault_paths": "/tmp/vault",
                "assignee_filter": "stefan",
                "mcp_allowlist": "linear",
                "aggregate_profiles": "jarvis",
            }
        })
        self.assertEqual(cfg.background_radar.sources, ("cron_health",))
        self.assertEqual(cfg.background_radar.markdown_vault_paths, ("/tmp/vault",))
        self.assertEqual(cfg.background_radar.assignee_filter, ("stefan",))
        self.assertEqual(cfg.background_radar.mcp_allowlist, ("linear",))
        self.assertEqual(cfg.background_radar.aggregate_profiles, ("jarvis",))

        cfg_state: dict = {"mode": "full"}
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_config(cfg_state),
            set_mode=lambda m: cfg_state.__setitem__("mode", m),
            profile_name_provider=lambda: "test",
            on_clear_runtime=lambda: None,
            now_provider=lambda: self.now_dt,
        )
        handler = build_lookout_inbox_handler(ctrl)
        res_empty_quiet = json.loads(handler({"action": "set_quiet", "value": ""}))
        self.assertFalse(res_empty_quiet["ok"])
        res_missing_id = json.loads(handler({"action": "dismiss", "proposal_id": 9999}))
        self.assertFalse(res_missing_id["ok"])

        # Multimodal list user_message does not crash BackgroundRadar.on_pre_llm_call_nudge
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: cfg,
            now_provider=lambda: self.now_dt,
        )
        radar.on_pre_llm_call_nudge(
            session_id="s-mm",
            platform="desktop",
            user_message=[{"type": "text", "text": "Hello"}, {"type": "image_url", "url": "x"}],
        )

    def test_dashboard_plugin_api_declines_migration_and_german_snooze(self) -> None:
        from hermes_lookout_pkg.dashboard import plugin_api as api

        db_path = self.tmp / "plugin-data" / "hermes-lookout" / "ledger.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # Create legacy declines table WITHOUT reason column
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE proposals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                reason TEXT NOT NULL,
                suggested_action TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'normal',
                state TEXT NOT NULL DEFAULT 'open',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                notified_at INTEGER,
                desktop_shown_at INTEGER,
                snooze_until INTEGER
            );
            CREATE TABLE declines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL,
                target_key TEXT NOT NULL DEFAULT '*',
                schedule_norm TEXT NOT NULL DEFAULT '',
                prompt_norm TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO proposals (fingerprint, source, title, reason, suggested_action, state, created_at, updated_at) "
            "VALUES ('fp-1', 'mail', 'Important Mail: Dinner tonight', 'Unread email via imap left unread', 'Reply', 'open', ?, ?)",
            (self.now_ts, self.now_ts),
        )
        conn.commit()
        conn.close()

        # Verify German snooze parsing
        self.assertIsNotNone(api.parse_snooze_until("2std", self.now_dt))
        self.assertIsNotNone(api.parse_snooze_until("heuteabend", self.now_dt))

        # Decline via dashboard service migrates missing `reason` column and strips IMAP boilerplate
        svc = api.LookoutDashboardService(home_provider=lambda: self.tmp, now_provider=lambda: self.now_dt)
        res = svc.proposal_action(1, "decline")
        self.assertTrue(res.get("ok"), res)
        # Snoozing an already-declined proposal MUST raise ValueError
        with self.assertRaises(ValueError):
            svc.proposal_action(1, "snooze", duration="2h")

        conn2 = sqlite3.connect(str(db_path))
        conn2.row_factory = sqlite3.Row
        drow = conn2.execute("SELECT * FROM declines LIMIT 1").fetchone()
        conn2.close()
        assert drow is not None
        self.assertIn("reason", drow.keys())
        self.assertNotIn("imap", drow["prompt_norm"].lower())

    def test_v123_batched_schedule_card_declines_and_watch_match_boilerplate(self) -> None:
        from hermes_lookout_pkg.conversation_guard import PROACTIVE_GUIDANCE_TEXT

        # Guidance explicitly guards casual mentions vs real scheduling requests
        self.assertIn("mention is NOT a scheduling request", PROACTIVE_GUIDANCE_TEXT)

        cfg = load_config({"mode": "full"})
        guard = ConversationGuard(store=self.store, get_config=lambda: cfg)

        # Batched #158289 card: user keeps Job A (include=True) and unchecks Job B (include=False)
        guard.on_post_approval_response(
            session_id="s-batch",
            choice="allow",
            kind="schedule",
            jobs=[
                {"name": "Flight Check-In", "prompt": "Remind before flight", "schedule": "in 12h", "include": True},
                {"name": "Weather Digest", "prompt": "Send daily rain forecast", "schedule": "0 8 * * *", "include": False},
            ],
        )
        # Job B recorded as declined; Job A NOT declined!
        self.assertIsNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Flight Check-In"),
                prompt_text="Remind before flight",
                summary_text="Flight Check-In",
            )
        )
        self.assertIsNotNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Weather Digest"),
                prompt_text="Send daily rain forecast",
                summary_text="Weather Digest",
            )
        )

        # Watch Match boilerplate stripped cleanly so declining one watch email doesn't block another
        self._record_decline_simple(
            fp="watch-1",
            summary="Watch Match: Fully signed Dana contract",
            prompt_text='Watch Match: Fully signed Dana contract — Unread email from Dana — matches your watch item "Dana contract" (via imap, left unread).',
            now_ts=self.now_ts - 3600,
        )
        self.assertIsNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Watch Match: Notary appointment"),
                prompt_text='Watch Match: Notary appointment — Unread email from Notary — matches your watch item "@notar.de" (via imap, left unread).',
                summary_text="Watch Match: Notary appointment",
                now_ts=self.now_ts,
            )
        )


if __name__ == "__main__":
    unittest.main()
