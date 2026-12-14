"""Regression tests for independent audit findings on hermes-lookout (Core).

Covers:
- H01 + Priority Group 1: DeliveryGate destination/thread isolation, independent budgets,
  conservative fallback, and legacy platform-only held rows.
- H02: Sensitive Stage 1 / cached / legacy proposals redacted before automatic LLM context
  (desktop nudge, overnight catch-up, gateway fallback brief) and explicit Telegram Handle path.
- H08: Semantic dedup preserves distinct mail accounts/UIDs and keeps remaining open mail
  visible when only one fingerprint resolves (incl. Watch Match & VIP prefixes).
- H11: Core shutdown() permanently seals store so a blocked flusher/worker outliving unload
  cannot reopen the DB, recreate purged plugin-data, or emit late pushes.
- M14: Structured jobs[] approval response is not masked by a seeded pending proposal in the
  same session; sibling aliases cleaned without touching unrelated overlapping calls.
- M17: Expired proposals are cleaned up before flusher, direct external push, desktop nudge,
  and overnight catch-up (while active snoozes and disabled TTL stay protected).
- M18: Dashboard config read failure must not irreversibly expire open proposals using fallback TTL.
- L05: Decline confirmations accurately reflect configurable decline_expire_days across slash,
  dashboard, and Telegram surfaces; new fingerprint allowed after expiry.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from tests._loader import load_plugin_package

pkg = load_plugin_package()

from hermes_lookout_pkg.background_radar import (  # noqa: E402
    BackgroundRadar,
    _format_desktop_context_nudge,
    _format_overnight_catchup,
    _format_proactive_brief,
)
from hermes_lookout_pkg.commands import ProactiveController  # noqa: E402
from hermes_lookout_pkg.config import load_proactive_config, read_config_from_ctx  # noqa: E402
from hermes_lookout_pkg.conversation_guard import PROACTIVE_GUIDANCE_TEXT, ConversationGuard  # noqa: E402
from hermes_lookout_pkg.dashboard.plugin_api import LookoutDashboardService  # noqa: E402
from hermes_lookout_pkg.delivery_gate import DeliveryGate  # noqa: E402
from hermes_lookout_pkg.normalize import fingerprint_text, is_sensitive_text  # noqa: E402
from hermes_lookout_pkg.store import ProactiveStore  # noqa: E402
from hermes_lookout_pkg.telegram_buttons import TelegramButtonBridge, _format_handle_prompt  # noqa: E402
from hermes_lookout_pkg.tools import build_lookout_inbox_handler  # noqa: E402


@dataclass
class _FakeCronExec:
    job_id: str
    job_name: str


class TestCoreAuditRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "hermes_home"
        (self.home / "cron").mkdir(parents=True, exist_ok=True)
        self.store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-lookout")
        self.now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
        self.now_ts = int(self.now.timestamp())

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    # ── H01 + Priority Group 1 ──

    def test_delivery_digest_never_crosses_chat_destinations(self) -> None:
        jobs = {
            "jobs": [
                {"id": "job-chat-a", "name": "Chat A Job", "deliver": "telegram:chatA"},
                {"id": "job-chat-a2", "name": "Chat A Sibling", "origin": {"platform": "telegram", "chat_id": "chatA"}},
                {"id": "job-chat-b", "name": "Chat B Job", "deliver": "telegram:chatB"},
                {"id": "job-thread-1", "name": "Thread 1", "origin": {"platform": "telegram", "chat_id": "chatA", "thread_id": "101"}},
                {"id": "job-thread-2", "name": "Thread 2", "origin": {"platform": "telegram", "chat_id": "chatA", "thread_id": "202"}},
                {"id": "job-unknown-1", "name": "Unknown Target 1", "origin": {"platform": "telegram"}},
                {"id": "job-unknown-2", "name": "Unknown Target 2", "origin": {"platform": "telegram"}},
            ]
        }
        (self.home / "cron" / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")

        cfg = load_proactive_config({
            "mode": "full",
            "delivery_gate": {
                "daily_cap_per_target": 1,
                "quiet_hours": "22:00-07:30",
                "repeat_threshold": 5,
                "max_hold_hours": 24,
            },
        })
        cur_exec = [_FakeCronExec("job-chat-a", "Chat A Job")]
        clock = [datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc)]

        gate = DeliveryGate(
            store=self.store,
            get_config=lambda: cfg,
            cron_execution_provider=lambda: cur_exec[0],
            # Provider returns platform-only ("telegram",) like Hermes core does
            delivery_platforms_provider=lambda _jid=None: ("telegram",),
            tool_error_provider=lambda _sid: False,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: clock[0],
        )

        # 1. Hold message for Chat A during quiet hours
        self.assertEqual(gate.transform_cron_output(response_text="Secret for Chat A"), "[SILENT]")

        # 2. Next morning: Chat B fires -> MUST NOT receive Chat A's held snippet!
        clock[0] = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)
        cur_exec[0] = _FakeCronExec("job-chat-b", "Chat B Job")
        res_b = gate.transform_cron_output(response_text="Morning report for Chat B")
        self.assertIsNone(res_b)

        # 3. Chat B exhausted its cap=1; Chat A MUST STILL have its own independent budget!
        cur_exec[0] = _FakeCronExec("job-chat-a2", "Chat A Sibling")
        res_a = gate.transform_cron_output(response_text="Morning report for Chat A")
        self.assertIsNotNone(res_a)
        self.assertIn("Secret for Chat A", res_a or "")
        self.assertNotIn("Chat B", res_a or "")

        # 4. Distinct threads inside the same chat are isolated
        clock[0] = datetime(2026, 12, 15, 23, 0, tzinfo=timezone.utc)
        cur_exec[0] = _FakeCronExec("job-thread-1", "Thread 1")
        self.assertEqual(gate.transform_cron_output(response_text="Thread 1 held note"), "[SILENT]")
        clock[0] = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
        cur_exec[0] = _FakeCronExec("job-thread-2", "Thread 2")
        self.assertIsNone(gate.transform_cron_output(response_text="Thread 2 morning"))
        cur_exec[0] = _FakeCronExec("job-thread-1", "Thread 1")
        res_t1 = gate.transform_cron_output(response_text="Thread 1 morning")
        self.assertIsNotNone(res_t1)
        self.assertIn("Thread 1 held note", res_t1 or "")

        # 5. Unknown recipients (platform-only) use conservative per-job fallback
        clock[0] = datetime(2026, 12, 16, 23, 0, tzinfo=timezone.utc)
        cur_exec[0] = _FakeCronExec("job-unknown-1", "Unknown Target 1")
        self.assertEqual(gate.transform_cron_output(response_text="Private unknown 1"), "[SILENT]")
        clock[0] = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
        cur_exec[0] = _FakeCronExec("job-unknown-2", "Unknown Target 2")
        self.assertIsNone(gate.transform_cron_output(response_text="Unknown 2 morning"))

        # 6. R09: Legacy pre-fix bare platform-only held row has NO recipient identity and must NEVER
        #    leak to any recipient-scoped destination, even for the exact same job_id!
        clock[0] = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
        conn = self.store._connect()
        conn.execute(
            "INSERT INTO deliveries (target_key, job_id, job_name, state, reason, body, created_at, sent_at) "
            "VALUES ('telegram', 'job-chat-a', 'Chat A Job', 'held', 'quiet', 'Legacy bare row for A', ?, NULL)",
            (int(clock[0].timestamp()) - 3600,),
        )
        cur_exec[0] = _FakeCronExec("job-chat-b", "Chat B Job")
        self.assertIsNone(gate.transform_cron_output(response_text="Day 4 Chat B"))
        cur_exec[0] = _FakeCronExec("job-chat-a", "Chat A Job")
        self.assertIsNone(gate.transform_cron_output(response_text="Day 4 Chat A"))

    # ── H02 (Core redaction before automatic LLM context + Handle) ──

    def test_sensitive_proposals_redacted_across_all_llm_injection_surfaces(self) -> None:
        cfg = load_proactive_config({
            "mode": "full",
            "background_radar": {
                "enabled": True,
                "notify_via_gateway": True,
                "notify_channel": "both",
                "desktop_nudge_on_chat": True,
                "overnight_catchup": True,
                "telegram_inline_buttons": False,
            },
        })
        gateway_injects: list[str] = []
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: cfg,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            origin_resolver=lambda _c: {"platform": "telegram", "chat_id": "999"},
            inject_origin_provider=lambda text, _origin: (gateway_injects.append(text) or True),
        )
        # Seed a Stage 1 VIP sensitive medical finding AND a legacy DB row without sensitive=1
        pid_new = radar.ingest_external_finding(
            {
                "fingerprint": "vip-lab-1",
                "source": "mail",
                "title": "VIP Mail: Laborergebnisse Blutwerte & Diagnose",
                "reason": "Unread email from Dr. Clinic <lab@clinic.example> (VIP sender) (via imap, left unread).",
                "suggested_action": "Review medical results.",
                "match_text": "unread mail lab@clinic.example Laborergebnisse Blutwerte",
                "priority": "high",
                "sensitive": True,
            },
            allow_push=True,
        )
        self.assertIsNotNone(pid_new)

        # Also simulate an OLD pre-upgrade row in ledger.db (sensitive=0 / absent) containing an unspaced IBAN
        legacy_pid = self.store.upsert_proposal(
            fingerprint="legacy-iban-1",
            source="mail",
            title="Watch Match: Überweisung DE89370400440532013000",
            reason="Unread email from Sparkasse <service@bank.example> — matches your watch item.",
            suggested_action="Review bank transfer.",
            priority="high",
            now_ts=self.now_ts,
        )
        self.assertIsNotNone(legacy_pid)

        props = self.store.list_proposals(state="open")
        # Local inbox preserves usefulness (still readable locally)
        self.assertTrue(any("Laborergebnisse" in p["title"] for p in props))

        # 1. Gateway fallback brief must NOT contain raw subject, sender, or IBAN
        self.assertEqual(len(gateway_injects), 1)
        self.assertNotIn("Laborergebnisse", gateway_injects[0])
        self.assertNotIn("lab@clinic.example", gateway_injects[0])

        # 2. Desktop nudge must redact BOTH new sensitive=True AND legacy row
        nudge = _format_desktop_context_nudge(props)
        for forbidden in ("Laborergebnisse", "Blutwerte", "lab@clinic.example", "DE89370400440532013000", "service@bank.example"):
            self.assertNotIn(forbidden, nudge)

        # 3. Overnight catch-up must redact titles
        catchup = _format_overnight_catchup(
            finished_jobs=[],
            held_rows=[],
            waiting_open=props,
            tz=timezone.utc,
        )
        for forbidden in ("Laborergebnisse", "Blutwerte", "DE89370400440532013000"):
            self.assertNotIn(forbidden, catchup)

        # 4. Explicit Handle prompt must redact raw sensitive content too
        for p in props:
            handle_txt = _format_handle_prompt(p)
            for forbidden in ("Laborergebnisse", "lab@clinic.example", "DE89370400440532013000", "service@bank.example"):
                self.assertNotIn(forbidden, handle_txt)

        # 5. Local /lookout inbox preserves full readability, while LLM tool lookout_inbox(list) redacts
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: cfg,
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "test",
            on_clear_runtime=lambda: None,
            now_provider=lambda: self.now,
        )
        local_inbox = ctrl.format_inbox(redact_sensitive=False)
        self.assertIn("Laborergebnisse", local_inbox)
        tool_handler = build_lookout_inbox_handler(ctrl)
        llm_inbox_resp = json.loads(tool_handler({"action": "list"}))
        self.assertTrue(llm_inbox_resp["ok"])
        for forbidden in ("Laborergebnisse", "lab@clinic.example", "DE89370400440532013000", "service@bank.example"):
            self.assertNotIn(forbidden, llm_inbox_resp["message"])

    # ── H08 (Distinct mail UIDs/accounts & Watch/VIP prefixes) ──

    def test_semantic_dedup_preserves_distinct_mail_accounts_and_uids_on_partial_resolve(self) -> None:
        cfg = load_proactive_config({"mode": "full"})
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: cfg,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )
        # 1. Two different accounts with identical subject MUST BOTH stay visible independently
        p_work = radar.ingest_external_finding(
            {
                "fingerprint": "mail-work-1",
                "source": "mail",
                "title": "[work] VIP Mail: Monthly Invoice",
                "reason": "Unread email from Billing <bill@vendor.example> (VIP sender) (via imap/work, left unread).",
                "priority": "high",
            },
            allow_push=False,
        )
        p_pers = radar.ingest_external_finding(
            {
                "fingerprint": "mail-pers-1",
                "source": "mail",
                "title": "[personal] VIP Mail: Monthly Invoice",
                "reason": "Unread email from Billing <bill@vendor.example> (VIP sender) (via imap/personal, left unread).",
                "priority": "high",
            },
            allow_push=False,
        )
        self.assertIsNotNone(p_work)
        self.assertIsNotNone(p_pers)
        self.assertNotEqual(p_work, p_pers)
        radar.resolve_external_findings({"fingerprints": ["mail-work-1"]})
        open_after_acct = self.store.list_proposals(state="open")
        self.assertEqual([p["fingerprint"] for p in open_after_acct], ["mail-pers-1"])

        # 2. Two distinct UIDs in the same account with identical subject (Watch Match / VIP Mail):
        #    resolving ONLY the first MUST keep the second visibly open!
        radar.ingest_external_finding(
            {
                "fingerprint": "watch-uid-101",
                "source": "mail",
                "title": "Watch Match: Order Confirmation",
                "reason": 'Unread email from Amazon <orders@amazon.example> — matches your watch item "Amazon" (via imap, left unread).',
                "priority": "high",
            },
            allow_push=False,
        )
        radar.ingest_external_finding(
            {
                "fingerprint": "watch-uid-102",
                "source": "mail",
                "title": "Watch Match: Order Confirmation",
                "reason": 'Unread email from Amazon <orders@amazon.example> — matches your watch item "Amazon" (via imap, left unread).',
                "priority": "high",
            },
            allow_push=False,
        )
        radar.resolve_external_findings({"fingerprints": ["watch-uid-101"]})
        open_fps = {p["fingerprint"] for p in self.store.list_proposals(state="open")}
        self.assertIn("watch-uid-102", open_fps)

        # Resolving the second UID finally closes it cleanly
        radar.resolve_external_findings({"fingerprints": ["watch-uid-102"]})
        open_fps_2 = {p["fingerprint"] for p in self.store.list_proposals(state="open")}
        self.assertNotIn("watch-uid-102", open_fps_2)

        # 3. Same-account distinct external_ids with VIP Mail prefix stay distinct & resolve independently
        radar.ingest_external_finding(
            {
                "fingerprint": "vip-uid-1",
                "external_id": "gmail:501",
                "source": "mail",
                "title": "VIP Mail: Weekly Status",
                "reason": "Unread email from Boss <boss@example.org> (VIP sender).",
                "priority": "high",
            },
            allow_push=False,
        )
        radar.ingest_external_finding(
            {
                "fingerprint": "vip-uid-2",
                "external_id": "gmail:502",
                "source": "mail",
                "title": "VIP Mail: Weekly Status",
                "reason": "Unread email from Boss <boss@example.org> (VIP sender).",
                "priority": "high",
            },
            allow_push=False,
        )
        radar.resolve_external_findings({"fingerprints": ["vip-uid-1"]})
        self.assertIn("vip-uid-2", {p["fingerprint"] for p in self.store.list_proposals(state="open")})

        # 4. Intentional decline filtering STILL blocks a declined topic even with a new external_id
        self.store.record_decline(
            fingerprint="decl-promo",
            target_key="global",
            schedule_norm="",
            prompt_norm="quarterly webinar invitation",
            summary="Important Mail: Quarterly Webinar Invitation",
            expire_days=30,
            now_ts=self.now_ts,
        )
        blocked_pid = radar.ingest_external_finding(
            {
                "fingerprint": "new-webinar-fp",
                "external_id": "gmail:999",
                "source": "mail",
                "title": "Important Mail: Quarterly Webinar Invitation",
                "reason": "Unread email about quarterly webinar invitation.",
                "match_text": "quarterly webinar invitation",
            },
            allow_push=False,
        )
        self.assertIsNone(blocked_pid)

    # ── H11 (Core flusher / shutdown permanently seals store) ──

    def test_core_shutdown_seals_store_and_blocks_late_flusher(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        pushes: list[str] = []

        cfg = load_proactive_config({
            "mode": "full",
            "background_radar": {"enabled": True, "notify_via_gateway": True, "telegram_inline_buttons": False},
        })
        self.store.upsert_proposal(
            fingerprint="late-1",
            source="mail",
            title="Important Mail: Invoice #7",
            reason="Unread email from Alice.",
            suggested_action="Review",
            now_ts=self.now_ts,
        )

        def _slow_origin(_cfg):
            entered.set()
            release.wait(timeout=5.0)
            return {"platform": "telegram", "chat_id": "123"}

        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: cfg,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            origin_resolver=_slow_origin,
            inject_origin_provider=lambda text, _origin: (pushes.append(text) or True),
        )
        worker = threading.Thread(target=radar.flush_pending_pushes, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(timeout=3.0))

        # Unload & purge while flusher is blocked mid-flight
        radar.shutdown()
        self.store.purge_data_dir()
        self.store.shutdown()
        self.assertFalse((self.home / "plugin-data" / "hermes-lookout").exists())

        release.set()
        worker.join(timeout=3.0)
        self.assertFalse(worker.is_alive())
        # Old worker must NOT emit pushes or recreate the purged data dir!
        self.assertEqual(pushes, [])
        self.assertFalse((self.home / "plugin-data" / "hermes-lookout").exists())

    # ── M14 (Pending proposal must not mask jobs[] approval response) ──

    def test_pending_proposal_does_not_mask_jobs_approval_response(self) -> None:
        self.assertLessEqual(len(PROACTIVE_GUIDANCE_TEXT), 1200)
        cfg = load_proactive_config({"mode": "full"})
        guard = ConversationGuard(
            store=self.store,
            get_config=lambda: cfg,
            hermes_home_provider=lambda: self.home,
            surface_provider=lambda: "telegram",
        )
        # Seed TWO overlapping pending calls in the same session
        guard.on_pre_tool_call(
            tool_name="cronjob_manage",
            args={"action": "create", "name": "Card Call", "schedule": "0 8 * * *", "prompt": "Card prompt"},
            tool_call_id="tc-card",
            session_id="s-overlap",
        )
        guard.on_pre_tool_call(
            tool_name="cronjob_manage",
            args={"action": "create", "name": "Unrelated Call", "schedule": "0 9 * * *", "prompt": "Unrelated prompt"},
            tool_call_id="tc-unrelated",
            session_id="s-overlap",
        )

        # Structured jobs[] response arrives while pending entries exist in the same session!
        guard.on_post_approval_response(
            tool_call_id="tc-card",
            session_id="s-overlap",
            choice="allow",
            kind="schedule",
            jobs=[
                {"name": "Flight Check-In", "prompt": "Remind before airport boarding", "schedule": "in 4h", "include": True},
                {"name": "Daily Weather Digest", "prompt": "Send daily rain forecast summary", "schedule": "0 8 * * *", "include": False},
            ],
        )
        # Daily Weather Digest MUST be recorded as declined (NOT masked by pending proposal!)
        self.assertEqual(len(self.store.list_declines()), 1)
        self.assertIsNotNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Daily Weather Digest"),
                prompt_text="Send daily rain forecast summary",
                summary_text="Daily Weather Digest",
            )
        )
        self.assertIsNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Flight Check-In"),
                prompt_text="Remind before airport boarding",
                summary_text="Flight Check-In",
            )
        )
        # Unrelated overlapping call tc-unrelated MUST still be tracked until its own response!
        guard.on_post_approval_response(
            tool_call_id="tc-unrelated",
            session_id="s-overlap",
            choice="deny",
        )
        self.assertIsNotNone(
            self.store.find_matching_decline(
                fingerprint=fingerprint_text("Unrelated Call"),
                prompt_text="Unrelated prompt",
                summary_text="Unrelated Call",
            )
        )

        # Full denial of a jobs[] schedule card records every unique job once without duplicates
        before_cnt = len(self.store.list_declines())
        guard.on_post_approval_response(
            tool_call_id="tc-full-deny",
            session_id="s-overlap",
            choice="deny",
            kind="schedule",
            jobs=[
                {"name": "Morning Stretch", "prompt": "Stretch reminder", "schedule": "0 7 * * *"},
                {"name": "Morning Stretch", "prompt": "Stretch reminder", "schedule": "0 7 * * *"},
                {"name": "Evening Journal", "prompt": "Journal reflection", "schedule": "0 21 * * *"},
            ],
        )
        self.assertEqual(len(self.store.list_declines()), before_cnt + 2)

    # ── M17 (Expired proposals must never be pushed before cleanup) ──

    def test_expired_proposals_never_pushed_by_flusher_direct_send_nudge_or_catchup(self) -> None:
        cfg = load_proactive_config({
            "mode": "full",
            "background_radar": {
                "enabled": True,
                "notify_via_gateway": True,
                "notify_channel": "both",
                "proposal_expire_days": 7,
                "desktop_nudge_on_chat": True,
                "overnight_catchup": True,
                "telegram_inline_buttons": False,
            },
        })
        pushed: list[str] = []
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: cfg,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            origin_resolver=lambda _c: {"platform": "telegram", "chat_id": "123"},
            inject_origin_provider=lambda text, _o: (pushed.append(text) or True),
        )
        # Seed an expired unnotified proposal (10 days old) + an active future-snoozed old proposal
        old_ts = self.now_ts - 10 * 86400
        self.store.upsert_proposal(
            fingerprint="stale-1",
            source="mail",
            title="Important Mail: Very Old Invoice",
            reason="Old mail.",
            suggested_action="Review",
            now_ts=old_ts,
        )
        snoozed_id = self.store.upsert_proposal(
            fingerprint="snoozed-1",
            source="mail",
            title="Important Mail: Snoozed Item",
            reason="Snoozed.",
            suggested_action="Review",
            now_ts=old_ts,
        )
        assert snoozed_id is not None
        self.store.snooze_proposal(snoozed_id, until_ts=self.now_ts + 3600, now_ts=self.now_ts - 60)

        # 1. Flusher must expire stale-1 BEFORE pushing -> 0 pushes!
        cnt, _note = radar.flush_pending_pushes()
        self.assertEqual(cnt, 0)
        self.assertEqual(pushed, [])
        self.assertEqual(self.store.get_proposal(snoozed_id)["state"], "open")

        # 2. Direct send triggered by a new external finding must NOT bundle an expired unnotified item
        self.store.upsert_proposal(
            fingerprint="stale-2",
            source="mail",
            title="Important Mail: Another Expired Item",
            reason="Old mail 2.",
            suggested_action="Review",
            now_ts=old_ts,
        )
        radar.ingest_external_finding(
            {
                "fingerprint": "fresh-1",
                "source": "mail",
                "title": "Important Mail: Fresh Item",
                "reason": "Fresh unread email.",
                "suggested_action": "Review",
            },
            allow_push=True,
        )
        self.assertEqual(len(pushed), 1)
        self.assertIn("Fresh Item", pushed[0])
        self.assertNotIn("Another Expired Item", pushed[0])

        # 3. Desktop nudge & overnight catch-up must NOT surface expired proposals
        self.store.upsert_proposal(
            fingerprint="stale-3",
            source="mail",
            title="Important Mail: Expired Desktop Item",
            reason="Old mail 3.",
            suggested_action="Review",
            now_ts=old_ts,
        )
        nudge = radar.on_pre_llm_call_desktop_nudge(session_id="s1", user_message="Hi", platform="desktop")
        if nudge:
            self.assertNotIn("Expired Desktop Item", nudge.get("context", ""))

        # 4. Overnight catch-up must NOT surface expired proposals
        self.store.upsert_proposal(
            fingerprint="stale-catchup",
            source="mail",
            title="Important Mail: Expired Catchup Item",
            reason="Old mail 4.",
            suggested_action="Review",
            now_ts=old_ts,
        )
        self.store.record_interactive_turn(now_ts=self.now_ts - 6 * 3600)
        cu = radar._build_overnight_catchup(cfg=cfg, platform="desktop", skip_waiting_proposals=False)
        self.assertNotIn("Expired Catchup Item", cu or "")

        # 5. Disabled TTL (proposal_expire_days: 0) keeps old open items untouched
        cfg_no_ttl = load_proactive_config({
            "mode": "full",
            "background_radar": {"enabled": True, "proposal_expire_days": 0},
        })
        radar_no_ttl = BackgroundRadar(
            store=self.store,
            get_config=lambda: cfg_no_ttl,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )
        keep_id = self.store.upsert_proposal(
            fingerprint="keep-no-ttl",
            source="mail",
            title="Important Mail: Keep Forever",
            reason="Old mail 5.",
            suggested_action="Review",
            now_ts=old_ts,
        )
        assert keep_id is not None
        radar_no_ttl.flush_pending_pushes()
        self.assertEqual(self.store.get_proposal(keep_id)["state"], "open")

    # ── M18 (Dashboard config read failure must not expire proposals) ──

    def test_dashboard_config_failure_does_not_expire_proposals(self) -> None:
        old_ts = self.now_ts - 30 * 86400
        pid = self.store.upsert_proposal(
            fingerprint="no-ttl-1",
            source="mail",
            title="Important Mail: Keep Without TTL",
            reason="User disabled TTL.",
            suggested_action="Review",
            now_ts=old_ts,
        )
        assert pid is not None

        def _failing_cfg():
            raise RuntimeError("transient config read error")

        svc = LookoutDashboardService(
            home_provider=lambda: self.home,
            config_provider=_failing_cfg,
            now_provider=lambda: self.now,
        )
        ov = svc.get_overview()
        self.assertEqual(ov["counts"]["open"], 1)
        self.assertEqual(self.store.get_proposal(pid)["state"], "open")

        # Legitimate default config (empty dict, no error) still applies 7-day default TTL
        svc_default = LookoutDashboardService(
            home_provider=lambda: self.home,
            config_provider=lambda: {},
            now_provider=lambda: self.now,
        )
        ov2 = svc_default.get_overview()
        self.assertEqual(ov2["counts"]["open"], 0)
        self.assertEqual(self.store.get_proposal(pid)["state"], "expired")

    # ── L05 (Decline confirmations match configurable decline_expire_days) ──

    def test_decline_confirmations_reflect_configured_ttl_and_allow_after_expiry(self) -> None:
        cfg_dict = {"mode": "full", "conversation_guard": {"decline_expire_days": 14}}
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(cfg_dict),
            set_mode=lambda m: cfg_dict.__setitem__("mode", m),
            profile_name_provider=lambda: "test",
            on_clear_runtime=lambda: None,
            now_provider=lambda: self.now,
        )
        p1 = self.store.upsert_proposal(
            fingerprint="dec-slash",
            source="mail",
            title="Important Mail: Newsletter Alpha",
            reason="Unread.",
            suggested_action="Review",
            now_ts=self.now_ts,
        )
        assert p1 is not None
        out_slash = ctrl.handle_slash(f"inbox decline {p1}")
        self.assertNotIn("permanently", out_slash.lower())
        self.assertIn("14", out_slash)

        # Dashboard surface
        p2 = self.store.upsert_proposal(
            fingerprint="dec-dash",
            source="mail",
            title="Important Mail: Newsletter Beta",
            reason="Unread.",
            suggested_action="Review",
            now_ts=self.now_ts,
        )
        assert p2 is not None
        svc = LookoutDashboardService(
            home_provider=lambda: self.home,
            config_provider=lambda: {
                "plugins": {
                    "entries": {
                        "hermes-lookout": {
                            "settings": {"conversation_guard": {"decline_expire_days": 14}}
                        }
                    }
                }
            },
            now_provider=lambda: self.now,
        )
        dash_res = svc.proposal_action(p2, "decline")
        self.assertNotIn("permanently", dash_res["message"].lower())
        self.assertIn("14", dash_res["message"])

        # Telegram surface
        p3 = self.store.upsert_proposal(
            fingerprint="dec-tg",
            source="mail",
            title="Important Mail: Newsletter Gamma",
            reason="Unread.",
            suggested_action="Review",
            now_ts=self.now_ts,
        )
        assert p3 is not None
        answers: list[str] = []
        edits: list[str] = []

        class _FakeMsg:
            chat_id = 12345
            text = f"#{p3} Newsletter Gamma"
            reply_markup = None

        class _FakeQuery:
            data = f"lookout:decline:{p3}"
            message = _FakeMsg()
            from_user = type("U", (), {"id": 12345})()
            async def answer(self, text="", **_kw):
                answers.append(text)
            async def edit_message_text(self, text="", **_kw):
                edits.append(text)

        bridge = TelegramButtonBridge(
            store=self.store,
            controller=ctrl,
            get_config=lambda: load_proactive_config(cfg_dict),
            resolve_target=lambda _c: {"platform": "telegram", "chat_id": "12345"},
        )
        asyncio.run(bridge.handle_callback_query(type("Upd", (), {"callback_query": _FakeQuery()})(), None))
        self.assertTrue(answers)
        self.assertNotIn("permanently", answers[0].lower())
        self.assertIn("14", answers[0])
        self.assertTrue(edits)
        self.assertNotIn("permanently", edits[0].lower())
        self.assertIn("14", edits[0])

        # After 14-day TTL expires, a new fingerprint for the topic is allowed again!
        after_expiry = self.now_ts + 15 * 86400
        self.assertIsNone(
            self.store.find_matching_decline(
                fingerprint="dec-slash-new",
                prompt_text="Newsletter Alpha",
                summary_text="Important Mail: Newsletter Alpha",
                now_ts=after_expiry,
            )
        )

    # ── Additive SQLite migration & repeat-open preservation ──

    def test_additive_ledger_migration_preserves_old_rows_and_repeat_open(self) -> None:
        mig_dir = self.home / "plugin-data" / "hermes-lookout-mig"
        mig_dir.mkdir(parents=True, exist_ok=True)
        db_file = mig_dir / "ledger.db"
        # Construct a legacy pre-v1.2.4 database without sensitive / external_id / proposal_members
        conn = sqlite3.connect(str(db_file))
        try:
            conn.executescript(
                """
                CREATE TABLE proposals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL UNIQUE,
                    source TEXT NOT NULL,
                    title TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    suggested_action TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'open',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    notified_at INTEGER,
                    desktop_shown_at INTEGER,
                    snooze_until INTEGER,
                    priority TEXT NOT NULL DEFAULT 'normal'
                );
                CREATE TABLE declines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    target_key TEXT NOT NULL,
                    schedule_norm TEXT NOT NULL,
                    prompt_norm TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT 'user_denied',
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO proposals (fingerprint, source, title, reason, suggested_action, state, created_at, updated_at) "
                "VALUES ('old-fp-1', 'mail', 'Old Open Proposal', 'Legacy reason', 'Review', 'open', ?, ?)",
                (self.now_ts - 300, self.now_ts - 300),
            )
            conn.execute(
                "INSERT INTO declines (fingerprint, target_key, schedule_norm, prompt_norm, summary, created_at, expires_at) "
                "VALUES ('old-dec-1', 'global', '', 'old topic', 'Old Topic', ?, ?)",
                (self.now_ts - 300, self.now_ts + 86400 * 20),
            )
            conn.commit()
        finally:
            conn.close()

        # First open performs additive migration; second open verifies idempotency & zero data loss
        for _ in range(2):
            st = ProactiveStore(data_dir=mig_dir)
            try:
                props = st.list_proposals(state="open")
                self.assertEqual(len(props), 1)
                self.assertEqual(props[0]["fingerprint"], "old-fp-1")
                self.assertEqual(props[0]["sensitive"], 0)
                self.assertEqual(props[0]["external_id"], "")
                decs = st.list_declines(now_ts=self.now_ts)
                self.assertEqual(len(decs), 1)
                self.assertEqual(decs[0]["fingerprint"], "old-dec-1")
            finally:
                st.close()

    # ── R03: Dashboard FailedConfigRead (dict subclass) must NOT expire proposals ──

    def test_r03_dashboard_failed_config_read_dict_subclass_does_not_expire_proposals(self) -> None:
        old_ts = self.now_ts - 30 * 86400
        pid = self.store.upsert_proposal(
            fingerprint="r03-keep",
            source="mail",
            title="Important Mail: Keep Open",
            reason="TTL disabled.",
            suggested_action="Review",
            now_ts=old_ts,
        )
        assert pid is not None

        class FailedConfigRead(dict):
            def __init__(self, data=(), *, error):
                super().__init__(data)
                self.read_error = error

        # 1. Exact Hermes FailedConfigRead dict subclass (default fallback dict + read_error)
        svc_fcr = LookoutDashboardService(
            home_provider=lambda: self.home,
            config_provider=lambda: FailedConfigRead({"model": {"default": "x"}}, error=OSError("EIO")),
            now_provider=lambda: self.now,
        )
        ov1 = svc_fcr.get_overview()
        self.assertEqual(ov1["counts"]["open"], 1)
        self.assertEqual(self.store.get_proposal(pid)["state"], "open")

        # 2. Any dict subclass exposing .read_error (even with a different class name)
        class _CustomErrorDict(dict):
            read_error = ValueError("yaml parse error")

        svc_err = LookoutDashboardService(
            home_provider=lambda: self.home,
            config_provider=lambda: _CustomErrorDict({}),
            now_provider=lambda: self.now,
        )
        ov2 = svc_err.get_overview()
        self.assertEqual(ov2["counts"]["open"], 1)
        self.assertEqual(self.store.get_proposal(pid)["state"], "open")

        # 3. Legitimate disabled TTL config (0) keeps item open
        svc_ttl0 = LookoutDashboardService(
            home_provider=lambda: self.home,
            config_provider=lambda: {
                "plugins": {"entries": {"hermes-lookout": {"settings": {"background_radar": {"proposal_expire_days": 0}}}}}
            },
            now_provider=lambda: self.now,
        )
        ov3 = svc_ttl0.get_overview()
        self.assertEqual(ov3["counts"]["open"], 1)
        self.assertEqual(self.store.get_proposal(pid)["state"], "open")

        # 4. Legitimate empty default config ({}) applies default 7-day TTL
        svc_ok = LookoutDashboardService(
            home_provider=lambda: self.home,
            config_provider=lambda: {},
            now_provider=lambda: self.now,
        )
        ov4 = svc_ok.get_overview()
        self.assertEqual(ov4["counts"]["open"], 0)
        self.assertEqual(self.store.get_proposal(pid)["state"], "expired")

    # ── R04: Declining a sensitive placeholder mail must NOT suppress unrelated sensitive mails ──

    def test_r04_declining_sensitive_mail_does_not_suppress_unrelated_sensitive_mail(self) -> None:
        cfg = load_proactive_config({"mode": "full"})
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: cfg,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: cfg,
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "test",
            on_clear_runtime=lambda: None,
            now_provider=lambda: self.now,
        )
        payload_a = {
            "fingerprint": "sens-mail-a",
            "external_id": "gmail:101",
            "source": "mail",
            "title": "VIP Mail: Sensitive email (view locally in /comms inbox)",
            "reason": "Unread sensitive email — raw sender and subject withheld from automatic forwarding (inspect locally in /comms inbox).",
            "suggested_action": "Inspect this email locally via `/comms inbox` or your mail client.",
            "match_text": "sensitive mail finding gmail",
            "priority": "high",
            "sensitive": True,
        }
        payload_b = dict(payload_a, fingerprint="sens-mail-b", external_id="gmail:102")

        pid_a, st_a = radar.ingest_external_finding_detailed(payload_a, allow_push=False)
        self.assertIsNotNone(pid_a)
        self.assertEqual(st_a, "persisted")

        # User declines sensitive mail A
        ctrl.handle_slash(f"inbox decline {pid_a}")

        # Same exact fingerprint A stays declined!
        pid_a2, st_a2 = radar.ingest_external_finding_detailed(payload_a, allow_push=False)
        self.assertIsNone(pid_a2)
        self.assertEqual(st_a2, "filtered_declined")

        # Unrelated sensitive mail B with identical redacted placeholder MUST NOT be suppressed!
        pid_b, st_b = radar.ingest_external_finding_detailed(payload_b, allow_push=False)
        self.assertIsNotNone(pid_b, "Declining sensitive mail A falsely suppressed independent sensitive mail B (R04)")
        self.assertEqual(st_b, "persisted")

        # Even if a legacy pre-R04 decline row stored the generic placeholder text, mail C must NOT be suppressed!
        self.store.record_decline(
            fingerprint="legacy-sens-decl",
            target_key="*",
            schedule_norm="",
            prompt_norm="sensitive email view locally in comms inbox",
            summary="VIP Mail: Sensitive email (view locally in /comms inbox)",
            expire_days=30,
            now_ts=self.now_ts,
        )
        payload_c = dict(payload_a, fingerprint="sens-mail-c", external_id="gmail:103")
        pid_c, st_c = radar.ingest_external_finding_detailed(payload_c, allow_push=False)
        self.assertIsNotNone(pid_c, "Legacy placeholder decline row suppressed independent sensitive mail C (R04)")
        self.assertEqual(st_c, "persisted")

        # Dashboard decline on sensitive mail C also records exact-match-only (never suppresses mail D!)
        svc = LookoutDashboardService(home_provider=lambda: self.home, config_provider=lambda: {}, now_provider=lambda: self.now)
        svc.proposal_action(pid_c, "decline")
        payload_d = dict(payload_a, fingerprint="sens-mail-d", external_id="gmail:104")
        pid_d, st_d = radar.ingest_external_finding_detailed(payload_d, allow_push=False)
        self.assertIsNotNone(pid_d, "Dashboard decline on sensitive mail C suppressed independent mail D (R04)")
        self.assertEqual(st_d, "persisted")

    # ── R05A + R05B: Peer aggregation sensitive propagation & all lookout_inbox tool responses ──

    def test_r05_peer_aggregation_and_model_tool_outputs_redact_sensitive_items(self) -> None:
        # Build peer profile ledger.db with BOTH sensitive=1 row and legacy unflagged IBAN row
        peer_dir = self.home / "profiles" / "work" / "plugin-data" / "hermes-lookout"
        peer_store = ProactiveStore(data_dir=peer_dir)
        try:
            peer_store.upsert_proposal(
                fingerprint="peer-sens-1",
                source="mail",
                title="VIP Mail: Private HR Bonus Notice",
                reason="Confidential HR email from hr@corp.example.",
                suggested_action="Open private HR portal secret-hr-token.",
                priority="high",
                sensitive=True,
                now_ts=self.now_ts,
            )
            peer_store.upsert_proposal(
                fingerprint="peer-iban-2",
                source="mail",
                title="Important Mail: Transfer DE89370400440532013000",
                reason="Bank transfer from billing@bank.example.",
                suggested_action="Verify IBAN DE89370400440532013000.",
                priority="high",
                sensitive=False,
                now_ts=self.now_ts,
            )
        finally:
            peer_store.close()

        cfg = load_proactive_config({
            "mode": "full",
            "background_radar": {
                "enabled": True,
                "aggregate_profiles": ["work"],
                "desktop_nudge_on_chat": True,
                "overnight_catchup": True,
            },
        })
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: cfg,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )
        radar.run_scan(allow_push=False)
        props = self.store.list_proposals(state="open")
        self.assertEqual(len(props), 2)
        # R05A: sensitive=1 MUST survive peer aggregation into parent store!
        p_hr = next(p for p in props if "Bonus Notice" in p["title"])
        self.assertEqual(int(p_hr["sensitive"]), 1, "Peer sensitive=1 was dropped during peer aggregation (R05A)")

        # Automatic LLM contexts must redact BOTH peer proposals
        for txt in (
            _format_desktop_context_nudge(props),
            _format_overnight_catchup(finished_jobs=[], held_rows=[], waiting_open=props, tz=timezone.utc),
            _format_proactive_brief(props),
        ):
            for secret in ("Bonus Notice", "hr@corp.example", "secret-hr-token", "DE89370400440532013000", "billing@bank.example"):
                self.assertNotIn(secret, txt)

        # R05B: ALL model-facing lookout_inbox tool outputs (list, snooze, accept, dismiss, decline) must redact!
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: cfg,
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "test",
            on_clear_runtime=lambda: None,
            now_provider=lambda: self.now,
        )
        tool = build_lookout_inbox_handler(ctrl)
        p_iban = next(p for p in props if "DE89370400440532013000" in p["title"])

        for action_args in (
            {"action": "list"},
            {"action": "snooze", "proposal_id": p_hr["id"], "duration": "2h"},
            {"action": "accept", "proposal_id": p_hr["id"]},
            {"action": "snooze", "proposal_id": p_iban["id"], "duration": "2h"},
            {"action": "accept", "proposal_id": p_iban["id"]},
        ):
            resp = json.loads(tool(action_args))
            self.assertTrue(resp["ok"], resp)
            msg = resp["message"]
            for secret in ("Bonus Notice", "hr@corp.example", "secret-hr-token", "DE89370400440532013000", "billing@bank.example"):
                self.assertNotIn(secret, msg, f"Tool action {action_args['action']} leaked {secret!r} (R05B)")

    # ── R09: Legacy bare-platform digest must never leak when same job changes chat or thread ──

    def test_r09_legacy_bare_platform_digest_never_leaks_on_job_retarget(self) -> None:
        jobs_path = self.home / "cron" / "jobs.json"
        jobs_path.write_text(
            json.dumps({"jobs": [{"id": "job-move", "name": "Movable Job", "deliver": "telegram:chatB"}]}),
            encoding="utf-8",
        )
        cfg = load_proactive_config({
            "mode": "full",
            "delivery_gate": {"daily_cap_per_target": 5, "quiet_hours": "22:00-07:30", "max_hold_hours": 24},
        })
        clock = [datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)]
        # Seed a legacy pre-H01 bare 'telegram' row held when job-move previously targeted Chat A
        conn = self.store._connect()
        conn.execute(
            "INSERT INTO deliveries (target_key, job_id, job_name, state, reason, body, created_at, sent_at) "
            "VALUES ('telegram', 'job-move', 'Movable Job', 'held', 'quiet', 'Confidential Chat A payload', ?, NULL)",
            (int(clock[0].timestamp()) - 3600,),
        )
        gate = DeliveryGate(
            store=self.store,
            get_config=lambda: cfg,
            cron_execution_provider=lambda: _FakeCronExec("job-move", "Movable Job"),
            delivery_platforms_provider=lambda _jid=None: ("telegram",),
            tool_error_provider=lambda _sid: False,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: clock[0],
        )
        out_b = gate.transform_cron_output(response_text="Morning report for Chat B")
        self.assertIsNone(out_b, "Legacy bare-platform digest leaked when job-move retargeted to Chat B (R09)")

        # Same job moving from thread 101 to thread 202 also stays strictly isolated
        jobs_path.write_text(
            json.dumps({"jobs": [{"id": "job-move", "name": "Movable Job", "origin": {"platform": "telegram", "chat_id": "chatA", "thread_id": "101"}}]}),
            encoding="utf-8",
        )
        clock[0] = datetime(2026, 12, 15, 23, 0, tzinfo=timezone.utc)
        self.assertEqual(gate.transform_cron_output(response_text="Secret thread 101"), "[SILENT]")
        jobs_path.write_text(
            json.dumps({"jobs": [{"id": "job-move", "name": "Movable Job", "origin": {"platform": "telegram", "chat_id": "chatA", "thread_id": "202"}}]}),
            encoding="utf-8",
        )
        clock[0] = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
        self.assertIsNone(gate.transform_cron_output(response_text="Morning thread 202"))

    # ── R15: Actual run_teardown(purge=True) permanently seals store during blocked flusher ──

    def test_r15_core_run_teardown_purge_seals_store_during_blocked_flusher(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        pushes: list[str] = []
        td_dir = self.home / "plugin-data" / "hermes-lookout-td"
        td_store = ProactiveStore(data_dir=td_dir)
        try:
            cfg = load_proactive_config({
                "mode": "full",
                "background_radar": {"enabled": True, "notify_via_gateway": True, "telegram_inline_buttons": False},
            })
            td_store.upsert_proposal(
                fingerprint="td-1",
                source="mail",
                title="Important Mail: Teardown Test",
                reason="Unread.",
                suggested_action="Review",
                now_ts=self.now_ts,
            )

            def _slow_origin(_cfg):
                entered.set()
                release.wait(timeout=5.0)
                return {"platform": "telegram", "chat_id": "123"}

            radar = BackgroundRadar(
                store=td_store,
                get_config=lambda: cfg,
                hermes_home_provider=lambda: self.home,
                now_provider=lambda: self.now,
                origin_resolver=_slow_origin,
                inject_origin_provider=lambda text, _o: (pushes.append(text) or True),
            )
            ctrl = ProactiveController(
                store=td_store,
                get_config=lambda: cfg,
                set_mode=lambda _m: None,
                profile_name_provider=lambda: "test",
                on_clear_runtime=lambda: None,
                radar=radar,
                now_provider=lambda: self.now,
            )
            worker = threading.Thread(target=radar.flush_pending_pushes, daemon=True)
            worker.start()
            self.assertTrue(entered.wait(timeout=3.0))

            # Invoke actual run_teardown(purge=True) while flusher is blocked mid-flight!
            ctrl.run_teardown(purge=True)
            self.assertFalse(td_dir.exists())

            release.set()
            worker.join(timeout=3.0)
            self.assertFalse(worker.is_alive())
            self.assertEqual(pushes, [], "Blocked flusher still pushed after run_teardown(purge=True) (R15)")
            self.assertFalse(td_dir.exists(), "Blocked flusher recreated purged data_dir after run_teardown(purge=True) (R15)")
        finally:
            td_store.close()

    # ── A03: Core must not confirm 'grouped' when target group closes between lookup and attach ──

    def test_group_target_closed_between_lookup_and_attach(self) -> None:
        cfg = load_proactive_config({"mode": "full", "background_radar": {"enabled": True}})
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: cfg,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )
        first_id, first_status = radar.ingest_external_finding_detailed(
            {
                "fingerprint": "grp-race-1",
                "source": "mail",
                "title": "Important Mail: Project Atlas deadline update",
                "reason": "Unread email from Alice <alice@example.org>.",
                "suggested_action": "Review update.",
                "priority": "normal",
            },
            allow_push=False,
        )
        self.assertIsNotNone(first_id)
        self.assertEqual(first_status, "persisted")

        orig_find_similar = self.store.find_similar_proposal

        def _find_then_close_target(*args, **kwargs):
            sim = orig_find_similar(*args, **kwargs)
            if sim is not None:
                # Simulate concurrent dismiss/resolve closing the target group right before attach!
                self.store.set_proposal_state(int(sim["id"]), "dismissed", now_ts=self.now_ts)
            return sim

        with mock.patch.object(self.store, "find_similar_proposal", side_effect=_find_then_close_target):
            second_id, second_status = radar.ingest_external_finding_detailed(
                {
                    "fingerprint": "grp-race-2",
                    "source": "mail",
                    "title": "Important Mail: Project Atlas deadline update",
                    "reason": "Unread email from Bob <bob@example.org>.",
                    "suggested_action": "Review update.",
                    "priority": "normal",
                },
                allow_push=False,
            )

        # Must NOT return fake "grouped" while losing the second finding; it must persist as a new open proposal!
        self.assertNotEqual(second_status, "grouped", "Confirmed 'grouped' even though target closed (A03)")
        self.assertEqual(second_status, "persisted")
        self.assertIsNotNone(second_id)
        open_items = self.store.list_proposals(state="open", limit=10)
        self.assertEqual([str(p["fingerprint"]) for p in open_items], ["grp-race-2"])

        # Also verify duplicate member attach on an OPEN group distinguishes 'already_member' -> 'filtered_duplicate'
        third_id, third_status = radar.ingest_external_finding_detailed(
            {
                "fingerprint": "grp-race-3",
                "source": "mail",
                "title": "Important Mail: Project Atlas deadline update",
                "reason": "Unread email from Carol <carol@example.org>.",
                "suggested_action": "Review update.",
                "priority": "normal",
            },
            allow_push=False,
        )
        self.assertEqual(third_status, "grouped")
        self.assertIsNone(third_id)
        dup_id, dup_status = radar.ingest_external_finding_detailed(
            {
                "fingerprint": "grp-race-3",
                "source": "mail",
                "title": "Important Mail: Project Atlas deadline update",
                "reason": "Unread email from Carol <carol@example.org>.",
                "suggested_action": "Review update.",
                "priority": "normal",
            },
            allow_push=False,
        )
        self.assertEqual(dup_status, "filtered_duplicate")
        self.assertIsNone(dup_id)

    # ── A04: FailedConfigRead through ctx.get_config + Dashboard legacy config subtree ──

    def test_failed_config_read_through_real_ctx_get_config(self) -> None:
        # Mirror Hermes's exact FailedConfigRead(dict) and PluginContext.get_config() semantics!
        class _FailedConfigRead(dict):
            def __init__(self, data, *, error: Exception):
                super().__init__(data)
                self.read_error = error

        _FailedConfigRead.__name__ = "FailedConfigRead"

        fake_failed = _FailedConfigRead({}, error=RuntimeError("corrupt config.yaml"))
        fake_cfg_mod = types.ModuleType("hermes_cli.config")
        fake_cfg_mod.load_config_readonly = lambda: fake_failed

        class _HermesLikePluginContext:
            """Faithful mirror of hermes_cli.plugins_context.PluginContext.get_config."""

            def get_config(self, key: str, default=None):
                # Hermes silently falls back to default when load_config_readonly() returns FailedConfigRead({})
                raw = fake_cfg_mod.load_config_readonly() or {}
                entry = (raw.get("plugins") or {}).get("entries", {}).get("hermes-lookout")
                if not isinstance(entry, dict):
                    return default
                settings = entry.get("settings")
                if isinstance(settings, dict) and key in settings:
                    return settings[key]
                legacy = entry.get("config")
                if isinstance(legacy, dict) and key in legacy:
                    return legacy[key]
                return default

        _HermesLikePluginContext.__module__ = "hermes_cli.plugins_context"

        # Seed a 20-day-old open proposal (protected because real user config has proposal_expire_days=0)
        old_ts = int((self.now - timedelta(days=20)).timestamp())
        pid = self.store.upsert_proposal(
            fingerprint="a04-old-ttl-disabled",
            source="mail",
            title="Long-running project follow-up",
            reason="Should remain open when TTL is disabled.",
            suggested_action="Review.",
            now_ts=old_ts,
        )
        self.assertIsNotNone(pid)

        with mock.patch.dict(sys.modules, {"hermes_cli.config": fake_cfg_mod}):
            ctx = _HermesLikePluginContext()
            cfg = read_config_from_ctx(ctx)
            self.assertFalse(cfg.config_reliable, "FailedConfigRead via ctx.get_config not detected (A04)")

            radar = BackgroundRadar(
                store=self.store,
                get_config=lambda: read_config_from_ctx(ctx),
                hermes_home_provider=lambda: self.home,
                now_provider=lambda: self.now,
            )
            ctrl = ProactiveController(
                store=self.store,
                get_config=lambda: read_config_from_ctx(ctx),
                set_mode=lambda _m: None,
                profile_name_provider=lambda: "test",
                on_clear_runtime=lambda: None,
                radar=radar,
                now_provider=lambda: self.now,
            )
            # Neither cleanup, flusher, nor /lookout inbox may expire proposals when config_reliable=False!
            self.assertEqual(radar.cleanup_expired_proposals(now_ts=self.now_ts), 0)
            radar.flush_pending_pushes()
            inbox_txt = ctrl.format_inbox()
            self.assertIn("Long-running project follow-up", inbox_txt)
            still_open = self.store.list_proposals(state="open", limit=10)
            self.assertEqual(len(still_open), 1, "Proposal expired despite FailedConfigRead through ctx.get_config (A04)")

        # Dashboard must ALSO respect Hermes's legacy plugins.entries.hermes-lookout.config subtree!
        legacy_only_cfg = {
            "plugins": {
                "enabled": ["hermes-lookout"],
                "entries": {
                    "hermes-lookout": {
                        "config": {
                            "mode": "full",
                            "background_radar": {"enabled": True, "proposal_expire_days": 0},
                            "conversation_guard": {"decline_expire_days": 45},
                        }
                    }
                },
            }
        }
        svc = LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            config_provider=lambda: legacy_only_cfg,
        )
        overview = svc.get_overview()
        self.assertEqual(overview["lookout"]["proposal_expire_days"], 0, "Dashboard ignored legacy config subtree (A04)")
        self.assertEqual(overview["lookout"]["mode"], "full")
        self.assertEqual(len(self.store.list_proposals(state="open", limit=10)), 1)

        # Decline via dashboard must also read decline_expire_days from legacy config subtree
        dec_res = svc.proposal_action(int(pid), action="decline")
        self.assertIn("45 day(s)", dec_res["message"])

    # ── A05: Reversed-order OTP/verification codes redacted across Core surfaces ──

    def test_a05_core_reversed_otp_redaction_across_all_surfaces(self) -> None:
        reversed_cases = [
            ("123456 is your verification code", "123456"),
            ("654321 ist Ihr Anmeldecode", "654321"),
            ("Your OTP is 789012", "789012"),
            ("Ihr Einmal-Code lautet 345678", "345678"),
            ("987654 is your login passcode", "987654"),
            ("Code zur Bestätigung: 556677", "556677"),
        ]
        for text, raw_code in reversed_cases:
            with self.subTest(text=text):
                self.assertTrue(is_sensitive_text(text), f"is_sensitive_text missed reversed OTP: {text!r} (A05)")

        # Non-sensitive controls MUST NOT be falsely treated as sensitive
        self.assertFalse(is_sensitive_text("Promo code SAVE20 for 20% off"))
        self.assertFalse(is_sensitive_text("Tracking code 123456 shipped"))
        self.assertFalse(is_sensitive_text("Rechnung #1042 bitte prüfen"))

        # Legacy unflagged DB row with reversed OTP must still be redacted across nudge, catch-up, brief, Handle & tools
        pid = self.store.upsert_proposal(
            fingerprint="a05-legacy-rev-otp",
            source="mail",
            title="VIP Mail: 123456 is your verification code",
            reason="Unread email from auth@example.org.",
            suggested_action="Review 123456 is your verification code.",
            priority="high",
            sensitive=False,
            now_ts=self.now_ts,
        )
        self.assertIsNotNone(pid)
        prop = self.store.list_proposals(state="open", limit=10)[0]

        nudge = _format_desktop_context_nudge([prop])
        catchup = _format_overnight_catchup(finished_jobs=[], held_rows=[], waiting_open=[prop], tz=timezone.utc)
        brief = _format_proactive_brief([prop])
        handle_txt = _format_handle_prompt(prop)
        for surface_name, rendered in (
            ("desktop_nudge", nudge),
            ("overnight_catchup", catchup),
            ("gateway_brief", brief),
            ("telegram_handle", handle_txt),
        ):
            self.assertNotIn("123456", rendered, f"Reversed OTP leaked in {surface_name} (A05)")

        cfg = load_proactive_config({"mode": "full", "background_radar": {"enabled": True}})
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: cfg,
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "test",
            on_clear_runtime=lambda: None,
            now_provider=lambda: self.now,
        )
        tool = build_lookout_inbox_handler(ctrl)
        for payload in (
            {"action": "list"},
            {"action": "snooze", "proposal_id": int(pid), "duration": "2h"},
            {"action": "accept", "proposal_id": int(pid)},
        ):
            out = tool(payload)
            self.assertNotIn("123456", out, f"Reversed OTP leaked in tool action {payload['action']} (A05)")

        # Peer-profile aggregation must also detect and redact reversed-order OTP from an unflagged peer DB row
        peer_root = self.home / "profiles" / "peer_a05"
        peer_store = ProactiveStore(data_dir=peer_root / "plugin-data" / "hermes-lookout")
        try:
            peer_store.upsert_proposal(
                fingerprint="peer-rev-otp-1",
                source="mail",
                title="VIP Mail: 654321 ist Ihr Anmeldecode",
                reason="Unread email from auth@peer.example.",
                suggested_action="Use 654321 to sign in.",
                priority="high",
                sensitive=False,
                now_ts=self.now_ts,
            )
        finally:
            peer_store.close()
        agg_cfg = load_proactive_config({
            "mode": "full",
            "background_radar": {
                "enabled": True,
                "sources": ["peer_profiles"],
                "aggregate_profiles": ["peer_a05"],
            },
        })
        agg_radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: agg_cfg,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )
        agg_radar.run_scan()
        agg_open = [p for p in self.store.list_proposals(state="open", limit=20) if p["source"] == "peer:peer_a05"]
        self.assertEqual(len(agg_open), 1)
        self.assertEqual(int(agg_open[0]["sensitive"]), 1, "Peer-aggregated reversed OTP was not marked sensitive (A05)")
        self.assertNotIn("654321", _format_desktop_context_nudge(agg_open))

    # ── A08: Dynamic cron home-channel & thread switches never leak held digests ──

    def test_a08_dynamic_home_channel_cron_switch_never_mixes_digests(self) -> None:
        jobs_path = self.home / "cron" / "jobs.json"
        jobs_path.write_text(
            json.dumps({
                "jobs": [
                    {"id": "job-home", "name": "Daily Digest", "deliver": "telegram"},
                    {"id": "job-unverified", "name": "Dynamic Unknown", "deliver": "telegram"},
                    {"id": "job-explicit", "name": "Fixed Chat", "deliver": "telegram:chatFixed"},
                ]
            }),
            encoding="utf-8",
        )
        cfg = load_proactive_config({
            "mode": "full",
            "delivery_gate": {"daily_cap_per_target": 5, "quiet_hours": "22:00-07:30", "max_hold_hours": 24},
        })
        clock = [datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc)]
        cur_exec = [_FakeCronExec("job-home", "Daily Digest")]
        home_target: list[tuple[str, str | None] | None] = [("chatA", None)]

        gate = DeliveryGate(
            store=self.store,
            get_config=lambda: cfg,
            cron_execution_provider=lambda: cur_exec[0],
            delivery_platforms_provider=lambda _jid=None: ("telegram",),
            tool_error_provider=lambda _sid: False,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: clock[0],
            home_target_provider=lambda plat: home_target[0] if plat == "telegram" else None,
        )

        # 1. Job X holds content during quiet hours while Home-Channel is Chat A
        self.assertEqual(gate.transform_cron_output(response_text="Confidential Chat A night note"), "[SILENT]")

        # 2. Home-Channel switches to Chat B; same Job X runs next morning -> Chat A digest MUST NOT appear!
        home_target[0] = ("chatB", None)
        clock[0] = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)
        out_b = gate.transform_cron_output(response_text="Morning report for Chat B")
        self.assertIsNone(out_b, "Held digest for Home Chat A leaked into Home Chat B on same job (A08)")

        # 3. Home-Channel thread switches within same Chat B (thread 10 -> thread 20) -> strictly isolated!
        home_target[0] = ("chatB", "10")
        clock[0] = datetime(2026, 12, 15, 23, 0, tzinfo=timezone.utc)
        self.assertEqual(gate.transform_cron_output(response_text="Thread 10 private note"), "[SILENT]")
        home_target[0] = ("chatB", "20")
        clock[0] = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
        out_t20 = gate.transform_cron_output(response_text="Morning report for thread 20")
        self.assertIsNone(out_t20, "Held digest for Home Thread 10 leaked into Thread 20 (A08)")

        # 4. Same Home Chat + same Thread still gets its own held digest cleanly!
        home_target[0] = ("chatB", "10")
        out_t10 = gate.transform_cron_output(response_text="Morning report for thread 10")
        self.assertIsNotNone(out_t10)
        self.assertIn("Thread 10 private note", out_t10 or "")

        # 5. Unverified dynamic recipient (home_target returns None) holds during quiet hours
        #    but MUST NEVER auto-flush old snippets into an unverified dynamic target!
        home_target[0] = None
        cur_exec[0] = _FakeCronExec("job-unverified", "Dynamic Unknown")
        clock[0] = datetime(2026, 12, 16, 23, 0, tzinfo=timezone.utc)
        self.assertEqual(gate.transform_cron_output(response_text="Unverified night secret"), "[SILENT]")
        clock[0] = datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc)
        out_unv = gate.transform_cron_output(response_text="Unverified morning update")
        self.assertIsNone(out_unv, "Unverified dynamic target flushed old held snippets (A08)")

        # 6. Verified explicit target preserves normal quiet-hours digest delivery!
        cur_exec[0] = _FakeCronExec("job-explicit", "Fixed Chat")
        clock[0] = datetime(2026, 12, 17, 23, 0, tzinfo=timezone.utc)
        self.assertEqual(gate.transform_cron_output(response_text="Fixed chat night note"), "[SILENT]")
        clock[0] = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
        out_exp = gate.transform_cron_output(response_text="Fixed chat morning")
        self.assertIsNotNone(out_exp)
        self.assertIn("Fixed chat night note", out_exp or "")

        # 7. Default _default_home_target_provider resolves live config.yaml home_channel and fails closed on FailedConfigRead
        from hermes_lookout_pkg.delivery_gate import _default_home_target_provider

        class _FailedCfg(dict):
            def __init__(self):
                super().__init__()
                self.read_error = RuntimeError("unreadable")

        _FailedCfg.__name__ = "FailedConfigRead"
        fake_cfg_mod = types.ModuleType("hermes_cli.config")
        fake_cfg_mod.load_config_readonly = lambda: {
            "platforms": {"telegram": {"home_channel": {"chat_id": "999888", "thread_id": "42"}}}
        }
        with mock.patch.dict(sys.modules, {"hermes_cli.config": fake_cfg_mod, "agent.secret_scope": None}):
            self.assertEqual(_default_home_target_provider("telegram"), ("999888", "42"))
            fake_cfg_mod.load_config_readonly = lambda: _FailedCfg()
            self.assertIsNone(_default_home_target_provider("telegram"))

    # ── F01: Mixed home-channel (config.yaml chat_id + secret_scope thread_id) isolation ──

    def test_f01_mixed_home_channel_config_and_secret_thread_id_isolation(self) -> None:
        from hermes_lookout_pkg.delivery_gate import _default_home_target_provider

        jobs_path = self.home / "cron" / "jobs.json"
        jobs_path.write_text(
            json.dumps({
                "jobs": [
                    {"id": "job-tg-mixed", "name": "Topic Digest", "deliver": "telegram"},
                    {"id": "job-slack-orig", "name": "Slack Origin", "deliver": "origin",
                     "origin": {"platform": "slack", "chat_id": "C123", "thread_id": "stale-ts"}},
                ]
            }),
            encoding="utf-8",
        )
        cfg = load_proactive_config({
            "mode": "full",
            "delivery_gate": {"daily_cap_per_target": 5, "quiet_hours": "22:00-07:30", "max_hold_hours": 24},
        })
        clock = [datetime(2026, 12, 14, 23, 0, tzinfo=timezone.utc)]
        cur_exec = [_FakeCronExec("job-tg-mixed", "Topic Digest")]

        secrets: dict[str, str] = {"TELEGRAM_CRON_THREAD_ID": "10"}
        fake_scope = types.ModuleType("agent.secret_scope")
        fake_scope.get_secret = lambda name, default="": secrets.get(name, default)
        fake_cfg_mod = types.ModuleType("hermes_cli.config")
        fake_cfg_mod.load_config_readonly = lambda: {
            "platforms": {
                "telegram": {"home_channel": {"chat_id": "chatA", "thread_id": "999"}},
                "slack": {"home_channel": {"chat_id": "C123", "thread_id": ""}},
            }
        }

        # Use the REAL default home_target_provider (no injected override)!
        gate = DeliveryGate(
            store=self.store,
            get_config=lambda: cfg,
            cron_execution_provider=lambda: cur_exec[0],
            delivery_platforms_provider=lambda _jid=None: ("telegram",),
            tool_error_provider=lambda _sid: False,
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: clock[0],
        )

        with mock.patch.dict(sys.modules, {"hermes_cli.config": fake_cfg_mod, "agent.secret_scope": fake_scope}):
            # 1. Exact F01 reproduction: chat_id from config.yaml + TELEGRAM_CRON_THREAD_ID=10
            self.assertEqual(_default_home_target_provider("telegram"), ("chatA", "10"))
            self.assertEqual(gate.transform_cron_output(response_text="Topic 10 night secret"), "[SILENT]")

            # 2. Switch TELEGRAM_CRON_THREAD_ID from 10 to 20 -> next morning MUST NOT flush Topic 10!
            secrets["TELEGRAM_CRON_THREAD_ID"] = "20"
            self.assertEqual(_default_home_target_provider("telegram"), ("chatA", "20"))
            clock[0] = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)
            out_20 = gate.transform_cron_output(response_text="Morning update for topic 20")
            self.assertIsNone(out_20, "Digest from Topic 10 leaked into Topic 20 under mixed config+secret setup (F01)")

            # 3. Switching back to Topic 10 still flushes Topic 10's own held digest cleanly!
            secrets["TELEGRAM_CRON_THREAD_ID"] = "10"
            out_10 = gate.transform_cron_output(response_text="Morning update for topic 10")
            self.assertIsNotNone(out_10)
            self.assertIn("Topic 10 night secret", out_10 or "")

            # 4. TELEGRAM_HOME_CHANNEL_THREAD_ID also applies when chat_id comes from config.yaml
            secrets.clear()
            secrets["TELEGRAM_HOME_CHANNEL_THREAD_ID"] = "30"
            self.assertEqual(_default_home_target_provider("telegram"), ("chatA", "30"))

            # 5. Env chat_id MUST NOT inherit config.yaml thread_id (matches Hermes scheduler_delivery.py:513)
            secrets.clear()
            secrets["TELEGRAM_HOME_CHANNEL"] = "chatEnv"
            self.assertEqual(_default_home_target_provider("telegram"), ("chatEnv", None))

            # 6. Legacy QQ_HOME_CHANNEL fallback + thread_id
            secrets.clear()
            secrets["QQ_HOME_CHANNEL"] = "qq-room-1"
            secrets["QQ_HOME_CHANNEL_THREAD_ID"] = "sub-7"
            self.assertEqual(_default_home_target_provider("qqbot"), ("qq-room-1", "sub-7"))

            # 7. Slack stale origin thread matches home chat -> dropped (matches Hermes scheduler_delivery.py:582-598)
            secrets.clear()
            self.assertEqual(gate._resolve_target_key(job_id="job-slack-orig", fallback_platform=""), "slack:C123")

            # 8. Failing secret_scope fails closed (unverified target -> no digest flush)
            def _boom(_n, _d=""):
                raise RuntimeError("secret scope unavailable")

            fake_scope.get_secret = _boom
            self.assertIsNone(_default_home_target_provider("telegram"))

    # ── F02: Unified config semantics for partially migrated legacy config + settings ──

    def test_f02_partial_migration_legacy_config_and_settings_unified_ttl(self) -> None:
        raw_host_cfg: dict = {}

        class _FailedConfigRead(dict):
            def __init__(self, data, *, error: Exception):
                super().__init__(data)
                self.read_error = error

        _FailedConfigRead.__name__ = "FailedConfigRead"

        def _nested_lookup(tree, segments, default):
            cur = tree
            for seg in segments:
                if not isinstance(cur, dict) or seg not in cur:
                    return default
                cur = cur[seg]
            return cur

        _UNSET = object()

        class _RealHermesPluginContext:
            """Faithful mirror of hermes_cli.plugins_context.PluginContext.get_config (lines 75-85)."""

            def get_config(self, key: str, default=None):
                segments = tuple(p for p in str(key).split(".") if p)
                entry = (raw_host_cfg.get("plugins") or {}).get("entries", {}).get("hermes-lookout")
                if not isinstance(entry, dict):
                    return default
                val = _nested_lookup(entry.get("settings"), segments, _UNSET)
                if val is not _UNSET:
                    return val
                return _nested_lookup(entry.get("config"), segments, default)

        _RealHermesPluginContext.__module__ = "hermes_cli.plugins_context"

        fake_cfg_mod = types.ModuleType("hermes_cli.config")
        fake_cfg_mod.load_config_readonly = lambda: raw_host_cfg

        old_ts = int((self.now - timedelta(days=20)).timestamp())
        self.store.upsert_proposal(
            fingerprint="f02-mixed-ttl-keep",
            source="mail",
            title="Important Mail: Long-term contract",
            reason="Must stay open when TTL=0 in legacy config subtree.",
            suggested_action="Review.",
            now_ts=old_ts,
        )

        ctx = _RealHermesPluginContext()
        svc = LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            config_provider=lambda: fake_cfg_mod.load_config_readonly(),
        )

        with mock.patch.dict(sys.modules, {"hermes_cli.config": fake_cfg_mod}):
            # 1. Mixed/partially migrated config: legacy config sets proposal_expire_days=0 & decline_expire_days=60,
            #    while settings sets ONLY notify_via_gateway=True & duplicate_veto=False!
            raw_host_cfg.clear()
            raw_host_cfg.update({
                "plugins": {
                    "enabled": ["hermes-lookout"],
                    "entries": {
                        "hermes-lookout": {
                            "config": {
                                "mode": "full",
                                "background_radar": {"proposal_expire_days": 0, "enabled": True},
                                "conversation_guard": {"decline_expire_days": 60},
                            },
                            "settings": {
                                "background_radar": {"notify_via_gateway": True},
                                "conversation_guard": {"duplicate_veto": False},
                            },
                        }
                    },
                }
            })
            rt_cfg = read_config_from_ctx(ctx)
            self.assertTrue(rt_cfg.config_reliable)
            self.assertEqual(rt_cfg.background_radar.proposal_expire_days, 0, "Runtime lost legacy TTL=0 under partial settings migration (F02)")
            self.assertTrue(rt_cfg.background_radar.notify_via_gateway)
            self.assertTrue(rt_cfg.background_radar.enabled)
            self.assertEqual(rt_cfg.conversation_guard.decline_expire_days, 60, "Runtime lost legacy decline_expire_days under partial migration (F02)")
            self.assertFalse(rt_cfg.conversation_guard.duplicate_veto)

            ov = svc.get_overview()
            self.assertEqual(ov["lookout"]["proposal_expire_days"], 0)
            self.assertTrue(ov["lookout"]["notify_via_gateway"])

            # Runtime cleanup, flusher, and /lookout inbox MUST preserve the 20-day-old proposal!
            radar = BackgroundRadar(
                store=self.store,
                get_config=lambda: read_config_from_ctx(ctx),
                hermes_home_provider=lambda: self.home,
                now_provider=lambda: self.now,
            )
            ctrl = ProactiveController(
                store=self.store,
                get_config=lambda: read_config_from_ctx(ctx),
                set_mode=lambda _m: None,
                profile_name_provider=lambda: "test",
                on_clear_runtime=lambda: None,
                radar=radar,
                now_provider=lambda: self.now,
            )
            self.assertEqual(radar.cleanup_expired_proposals(now_ts=self.now_ts), 0)
            radar.flush_pending_pushes()
            self.assertIn("Long-term contract", ctrl.format_inbox())
            self.assertEqual(len(self.store.list_proposals(state="open", limit=10)), 1)

            # 2. Legacy-only config
            raw_host_cfg["plugins"]["entries"]["hermes-lookout"] = {
                "config": {"mode": "suggest", "background_radar": {"proposal_expire_days": 0}}
            }
            self.assertEqual(read_config_from_ctx(ctx).background_radar.proposal_expire_days, 0)
            self.assertEqual(svc.get_overview()["lookout"]["proposal_expire_days"], 0)

            # 3. Settings-only config
            raw_host_cfg["plugins"]["entries"]["hermes-lookout"] = {
                "settings": {"mode": "full", "background_radar": {"proposal_expire_days": 14}}
            }
            self.assertEqual(read_config_from_ctx(ctx).background_radar.proposal_expire_days, 14)
            self.assertEqual(svc.get_overview()["lookout"]["proposal_expire_days"], 14)

            # 4. Explicit override in settings wins over legacy config in BOTH runtime and dashboard
            raw_host_cfg["plugins"]["entries"]["hermes-lookout"] = {
                "config": {"background_radar": {"proposal_expire_days": 0}},
                "settings": {"background_radar": {"proposal_expire_days": 10}},
            }
            self.assertEqual(read_config_from_ctx(ctx).background_radar.proposal_expire_days, 10)
            self.assertEqual(svc.get_overview()["lookout"]["proposal_expire_days"], 10)

            # 5. Ambiguous/corrupt nested section fails closed (config_reliable=False, no TTL expiry)
            self.store.upsert_proposal(
                fingerprint="f02-corrupt-keep",
                source="mail",
                title="Important Mail: Protected during corrupt config",
                reason="Must not expire when config is corrupt or FailedConfigRead.",
                suggested_action="Review.",
                now_ts=old_ts,
            )
            raw_host_cfg["plugins"]["entries"]["hermes-lookout"] = {
                "settings": {"background_radar": "corrupted-scalar"},
            }
            bad_cfg = read_config_from_ctx(ctx)
            self.assertFalse(bad_cfg.config_reliable, "Corrupt background_radar scalar must mark config_reliable=False (F02)")
            self.assertEqual(radar.cleanup_expired_proposals(now_ts=self.now_ts), 0)
            svc.get_overview()
            self.assertEqual(len(self.store.list_proposals(state="open", limit=10)), 1)

            # 6. FailedConfigRead marks unreliable in both runtime and dashboard
            fake_cfg_mod.load_config_readonly = lambda: _FailedConfigRead({}, error=RuntimeError("yaml parse error"))
            self.assertFalse(read_config_from_ctx(ctx).config_reliable)
            svc.get_overview()
            self.assertEqual(len(self.store.list_proposals(state="open", limit=10)), 1)

    # ── F05: Missing optional third-party libraries (fastapi/pydantic/telegram) degrade gracefully ──

    def test_f05_missing_optional_third_party_libraries_degrade_gracefully(self) -> None:
        import importlib.util

        orig_import = __import__
        blocked = ("fastapi", "pydantic", "telegram")

        def _block_optional(name, globals=None, locals=None, fromlist=(), level=0):
            root = str(name or "").split(".", 1)[0]
            if root in blocked:
                raise ImportError(f"simulated missing optional dependency: {name}")
            return orig_import(name, globals, locals, fromlist, level)

        with mock.patch("builtins.__import__", side_effect=_block_optional):
            # 1. Reload dashboard/plugin_api.py in isolation without fastapi/pydantic -> router=None, service works!
            api_path = Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py"
            spec = importlib.util.spec_from_file_location("lookout_api_no_deps_test", str(api_path))
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            self.assertIsNone(mod.router)
            svc = mod.LookoutDashboardService(
                home_provider=lambda: self.home,
                now_provider=lambda: self.now,
                config_provider=lambda: {},
            )
            ov = svc.get_overview()
            self.assertTrue(ov["ok"])

            # 2. TelegramButtonBridge degrades cleanly when python-telegram-bot is absent!
            cfg = load_proactive_config({
                "mode": "full",
                "background_radar": {
                    "enabled": True,
                    "notify_via_gateway": True,
                    "telegram_inline_buttons": True,
                },
            })
            ctrl = ProactiveController(
                store=self.store,
                get_config=lambda: cfg,
                set_mode=lambda _m: None,
                profile_name_provider=lambda: "test",
                on_clear_runtime=lambda: None,
                now_provider=lambda: self.now,
            )
            bridge = TelegramButtonBridge(
                store=self.store,
                controller=ctrl,
                get_config=lambda: cfg,
                resolve_target=lambda _c: {"platform": "telegram", "chat_id": "123"},
            )
            # Invoking the factory without python-telegram-bot installed MUST NOT crash host startup!
            factory = bridge.build_handler_factory()
            factory(types.SimpleNamespace(add_handler=lambda _h: None, bot=object()), None)
            self.assertFalse(bridge.is_connected)
            self.assertFalse(bridge.send_proposals_card("123", [{"id": 1, "source": "mail", "title": "Test", "reason": "Why"}]))

            # 3. BackgroundRadar gracefully falls back to text gateway injection when telegram card fails!
            injected: list[str] = []
            radar = BackgroundRadar(
                store=self.store,
                get_config=lambda: cfg,
                hermes_home_provider=lambda: self.home,
                now_provider=lambda: self.now,
                origin_resolver=lambda _c: {"platform": "telegram", "chat_id": "123"},
                inject_origin_provider=lambda text, _o: (injected.append(text) or True),
                telegram_card_sender=bridge.send_proposals_card,
            )
            pid = radar.ingest_external_finding(
                {
                    "fingerprint": "f05-fallback-1",
                    "source": "mail",
                    "title": "Important Mail: Fallback works",
                    "reason": "Unread email from alice@example.org.",
                    "suggested_action": "Review.",
                },
                allow_push=True,
            )
            self.assertIsNotNone(pid)
            self.assertEqual(len(injected), 1, "BackgroundRadar failed to fall back to text push without python-telegram-bot (F05)")

    # ── Release Edge Case 1: Explicit YAML null inside partially migrated config sections ──

    def test_release_edge_yaml_null_in_partial_migration(self) -> None:
        raw_host_cfg: dict = {}
        _UNSET = object()

        def _nested_lookup(root, segments, default):
            cur = root
            for seg in segments:
                if not isinstance(cur, dict) or seg not in cur:
                    return default
                cur = cur[seg]
            return cur

        class _RealHermesPluginContext:
            plugin_id = "hermes-lookout"

            def get_config(self, key: str, default=None):
                segments = tuple(p for p in str(key).split(".") if p)
                entry = (raw_host_cfg.get("plugins") or {}).get("entries", {}).get("hermes-lookout")
                if not isinstance(entry, dict):
                    return default
                val = _nested_lookup(entry.get("settings"), segments, _UNSET)
                if val is not _UNSET:
                    return val
                return _nested_lookup(entry.get("config"), segments, default)

        _RealHermesPluginContext.__module__ = "hermes_cli.plugins_context"

        fake_cfg_mod = types.ModuleType("hermes_cli.config")
        fake_cfg_mod.load_config_readonly = lambda: raw_host_cfg

        old_ts = int((self.now - timedelta(days=20)).timestamp())
        self.store.upsert_proposal(
            fingerprint="edge-yaml-null-keep",
            source="mail",
            title="Important Mail: Never expire on YAML null",
            reason="Must survive YAML null in partially migrated config.",
            suggested_action="Review.",
            now_ts=old_ts,
        )

        ctx = _RealHermesPluginContext()
        svc = LookoutDashboardService(
            home_provider=lambda: self.home,
            now_provider=lambda: self.now,
            config_provider=lambda: fake_cfg_mod.load_config_readonly(),
        )
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: read_config_from_ctx(ctx),
            hermes_home_provider=lambda: self.home,
            now_provider=lambda: self.now,
        )

        with mock.patch.dict(sys.modules, {"hermes_cli.config": fake_cfg_mod}):
            # 1. Explicit null leaf in settings alongside legacy config TTL=0 -> preserve 0, zero expiry!
            raw_host_cfg.clear()
            raw_host_cfg.update({
                "plugins": {
                    "entries": {
                        "hermes-lookout": {
                            "config": {
                                "mode": "full",
                                "background_radar": {"proposal_expire_days": 0},
                                "conversation_guard": {"decline_expire_days": 60},
                                "delivery_gate": {"quiet_hours": "22:00-07:30"},
                            },
                            "settings": {
                                "background_radar": {"proposal_expire_days": None, "notify_via_gateway": True},
                                "conversation_guard": {"decline_expire_days": None},
                                "delivery_gate": {"quiet_hours": None},
                            },
                        }
                    }
                }
            })
            rt_cfg = read_config_from_ctx(ctx)
            self.assertTrue(rt_cfg.config_reliable)
            self.assertEqual(rt_cfg.background_radar.proposal_expire_days, 0)
            self.assertTrue(rt_cfg.background_radar.notify_via_gateway)
            self.assertEqual(rt_cfg.conversation_guard.decline_expire_days, 60)
            # Intentional nullable field quiet_hours: null MUST disable quiet hours!
            self.assertIsNone(rt_cfg.delivery_gate.quiet_hours)

            ov = svc.get_overview()
            self.assertEqual(ov["lookout"]["proposal_expire_days"], 0)
            self.assertEqual(ov["lookout"]["quiet_hours"], "off")
            self.assertEqual(radar.cleanup_expired_proposals(now_ts=self.now_ts), 0)
            self.assertEqual(len(self.store.list_proposals(state="open", limit=10)), 1)

            # 2. Explicit null entire section in settings alongside legacy config dict -> preserve legacy dict!
            raw_host_cfg["plugins"]["entries"]["hermes-lookout"] = {
                "config": {"mode": "full", "background_radar": {"proposal_expire_days": 0}},
                "settings": {"background_radar": None},
            }
            rt_cfg2 = read_config_from_ctx(ctx)
            self.assertEqual(rt_cfg2.background_radar.proposal_expire_days, 0)
            ov2 = svc.get_overview()
            self.assertEqual(ov2["lookout"]["proposal_expire_days"], 0)
            self.assertEqual(radar.cleanup_expired_proposals(now_ts=self.now_ts), 0)
            self.assertEqual(len(self.store.list_proposals(state="open", limit=10)), 1)

            # 3. Settings-only explicit proposal_expire_days: null (no legacy fallback) -> mark unreliable, ZERO expiry!
            raw_host_cfg["plugins"]["entries"]["hermes-lookout"] = {
                "settings": {"mode": "full", "background_radar": {"proposal_expire_days": None}},
            }
            rt_cfg3 = read_config_from_ctx(ctx)
            self.assertFalse(rt_cfg3.config_reliable)
            self.assertEqual(radar.cleanup_expired_proposals(now_ts=self.now_ts), 0)
            ov3 = svc.get_overview()
            self.assertTrue(ov3["ok"])
            self.assertEqual(len(self.store.list_proposals(state="open", limit=10)), 1)


if __name__ == "__main__":
    unittest.main()
