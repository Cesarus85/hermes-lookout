"""Unit tests for Phase 3: One-Tap Telegram Inline Action Buttons (v0.8.0)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from tests._loader import load_plugin_package

pkg = load_plugin_package()
from hermes_lookout_pkg.background_radar import BackgroundRadar
from hermes_lookout_pkg.commands import ProactiveController
from hermes_lookout_pkg.config import load_proactive_config
from hermes_lookout_pkg.store import ProactiveStore
from hermes_lookout_pkg.telegram_buttons import (
    TelegramButtonBridge,
    build_button_specs,
    build_card_html,
    filter_remaining_button_rows,
    is_authorized_callback,
    parse_callback_data,
)


class _FakeQuery:
    def __init__(
        self,
        *,
        data: str,
        chat_id: str,
        user_id: str,
        text_html: str = "<b>Hermes Lookout</b>",
        rows: list[list[tuple[str, str]]] | None = None,
    ) -> None:
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        btn_rows = [
            [SimpleNamespace(text=lbl, callback_data=cb) for lbl, cb in row]
            for row in (rows or [])
        ]
        self.message = SimpleNamespace(
            chat_id=chat_id,
            text=text_html,
            text_html=text_html,
            reply_markup=SimpleNamespace(inline_keyboard=btn_rows),
        )
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[dict] = []

    async def answer(self, text: str = "", show_alert: bool = False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str, parse_mode: str = "HTML", reply_markup=None):
        self.edits.append({"text": text, "parse_mode": parse_mode, "reply_markup": reply_markup})

    async def edit_message_reply_markup(self, reply_markup=None):
        self.edits.append({"reply_markup": reply_markup})


class TestTelegramInlineButtons(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "hermes_home"
        self.home.mkdir(parents=True)
        self.now = datetime(2026, 12, 6, 11, 0, tzinfo=timezone.utc)
        self.store = ProactiveStore(data_dir=self.home / "plugin-data" / "hermes-lookout")
        self.cfg_dict = {
            "mode": "suggest",
            "background_radar": {
                "enabled": True,
                "notify_via_gateway": True,
                "notify_channel": "both",
                "notify_platform": "telegram",
                "notify_chat_id": "999001",
                "notify_user_id": "999001",
                "telegram_inline_buttons": True,
                "adaptive_silence": True,
                "max_pushes_per_day": 20,
            },
        }

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_callback_parser_html_escaping_and_64_byte_limit(self):
        self.assertEqual(parse_callback_data("lookout:snooze:12:2h").action, "snooze")
        self.assertEqual(parse_callback_data("lookout:snooze:12:tomorrow").arg, "tomorrow")
        self.assertEqual(parse_callback_data("lookout:dismiss:7").proposal_id, 7)
        self.assertEqual(parse_callback_data("lookout:decline:7").action, "decline")
        self.assertEqual(parse_callback_data("lookout:handle:7").action, "handle")
        self.assertEqual(parse_callback_data("lookout:test:ok").action, "test")

        # Strict rejection of invalid / foreign / malicious payloads
        for bad in ("other:snooze:1:2h", "lookout:snooze:1:99y", "lookout:decline:0", "lookout:decline:-3", "lookout:eval:1"):
            self.assertIsNone(parse_callback_data(bad), bad)

        sample = [
            {
                "id": 14,
                "source": "mail",
                "priority": "high",
                "title": "VIP Mail: Q&A <urgent@corp.example>",
                "reason": "Unread email from Alice <alice@example.org>",
                "suggested_action": "Review & reply.",
            }
        ]
        rendered = build_card_html(sample)
        self.assertIn("🔴 <b>#14 [HIGH]</b>", rendered)
        self.assertIn("Q&amp;A &lt;urgent@corp.example&gt;", rendered)
        self.assertNotIn("<urgent@corp.example>", rendered)

        single_rows = build_button_specs(sample)
        self.assertEqual(len(single_rows), 2)
        for row in single_rows:
            for _lbl, cb in row:
                self.assertLessEqual(len(cb.encode("utf-8")), 64)

        multi = [
            {"id": 14, "source": "mail", "priority": "high", "title": "A", "reason": "r1", "suggested_action": "s1"},
            {"id": 15, "source": "calendar", "priority": "normal", "title": "B", "reason": "r2", "suggested_action": "s2"},
        ]
        multi_rows = build_button_specs(multi)
        self.assertEqual(len(multi_rows), 2)
        remaining = filter_remaining_button_rows(multi_rows, proposal_id=14)
        self.assertEqual(len(remaining), 1)
        self.assertTrue(all(":15" in cb for _lbl, cb in remaining[0]))
        self.assertEqual(filter_remaining_button_rows(remaining, proposal_id=15), [])

    def test_owner_authorization_is_fail_closed(self):
        self.assertFalse(is_authorized_callback(actual_chat_id="999", actual_user_id="999"))
        self.assertTrue(is_authorized_callback(actual_chat_id="999001", actual_user_id="1", expected_chat_id="999001"))
        self.assertTrue(is_authorized_callback(actual_chat_id="555", actual_user_id="999001", expected_user_id="999001"))
        self.assertTrue(is_authorized_callback(actual_chat_id="777", actual_user_id="1", adapter_home_chat_id="777"))
        self.assertFalse(is_authorized_callback(actual_chat_id="123", actual_user_id="456", expected_chat_id="999001", expected_user_id="999001"))

    def test_callback_query_lifecycle_auth_snooze_dismiss_decline_handle_and_detach(self):
        injected: list[tuple[str, dict]] = []
        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            inject_origin_provider=lambda text, origin: (injected.append((text, dict(origin))) or True),
            now_provider=lambda: self.now,
        )
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "personal",
            on_clear_runtime=lambda: None,
            radar=radar,
            now_provider=lambda: self.now,
        )
        bridge = TelegramButtonBridge(
            store=self.store,
            controller=ctrl,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            resolve_target=radar.resolve_notify_target,
            on_user_interaction=lambda plat: radar.on_user_interaction(platform=plat),
            inject_origin_provider=lambda text, origin: (injected.append((text, dict(origin))) or True),
        )

        p1 = self.store.upsert_proposal(
            fingerprint="tg-p1", source="mail", title="VIP Mail: Dentist", reason="Unread", suggested_action="Calendar", priority="high", now_ts=int(self.now.timestamp())
        )
        p2 = self.store.upsert_proposal(
            fingerprint="tg-p2", source="mail", title="Important Mail: Invoice", reason="Unread", suggested_action="Pay", priority="normal", now_ts=int(self.now.timestamp())
        )
        p3 = self.store.upsert_proposal(
            fingerprint="tg-p3", source="mail", title="Important Mail: Newsletter Promo", reason="Unread", suggested_action="Check", priority="normal", now_ts=int(self.now.timestamp())
        )
        assert p1 is not None and p2 is not None and p3 is not None

        # Simulate unanswered pushes before user taps a button
        self.store.record_radar_push(target_key="telegram:999001", proposal_ids=[p1, p2], now_ts=int(self.now.timestamp()))
        self.assertEqual(self.store.get_adaptive_push_state()[0], 1)

        # 1. Unauthorized stranger tap -> rejected with alert, zero state change!
        q_unauth = _FakeQuery(data=f"lookout:decline:{p1}", chat_id="888888", user_id="888888")
        asyncio.run(bridge.handle_callback_query(SimpleNamespace(callback_query=q_unauth)))
        self.assertEqual(q_unauth.answers[0][1], True)
        self.assertIn("Not authorized", q_unauth.answers[0][0])
        self.assertEqual(self.store.get_proposal(p1)["state"], "open")
        self.assertEqual(self.store.get_adaptive_push_state()[0], 1)

        # 2. Authorized snooze on p1 in a multi-item card -> snoozes p1, resets adaptive silence, keeps p2 buttons!
        multi_rows = build_button_specs([{"id": p1}, {"id": p2}])
        q_snooze = _FakeQuery(data=f"lookout:snooze:{p1}:2h", chat_id="999001", user_id="999001", rows=multi_rows)
        asyncio.run(bridge.handle_callback_query(SimpleNamespace(callback_query=q_snooze)))
        self.assertIn("Snoozed", q_snooze.answers[0][0])
        self.assertIsNotNone(self.store.get_proposal(p1)["snooze_until"])
        self.assertEqual(self.store.get_adaptive_push_state()[0], 0)
        self.assertEqual(len(q_snooze.edits), 1)
        self.assertIn("Snoozed", q_snooze.edits[0]["text"])
        self.assertIsNotNone(q_snooze.edits[0]["reply_markup"])  # p2 row remains!

        # 3. Authorized dismiss on p2 -> marks dismissed and clears last button row
        q_dis = _FakeQuery(data=f"lookout:dismiss:{p2}", chat_id="999001", user_id="999001", rows=build_button_specs([{"id": p2}]))
        asyncio.run(bridge.handle_callback_query(SimpleNamespace(callback_query=q_dis)))
        self.assertEqual(self.store.get_proposal(p2)["state"], "dismissed")
        self.assertIsNone(q_dis.edits[0]["reply_markup"])

        # 4. Authorized decline on p3 -> marks declined + inserts into declines memory
        q_dec = _FakeQuery(data=f"lookout:decline:{p3}", chat_id="999001", user_id="999001", rows=build_button_specs([{"id": p3}]))
        asyncio.run(bridge.handle_callback_query(SimpleNamespace(callback_query=q_dec)))
        self.assertEqual(self.store.get_proposal(p3)["state"], "declined")
        self.assertEqual(len(self.store.list_declines()), 1)

        # 5. Authorized handle on p1 -> injects interactive assistant turn with strict no-write guardrail
        q_handle = _FakeQuery(data=f"lookout:handle:{p1}", chat_id="999001", user_id="999001", rows=build_button_specs([{"id": p1}]))
        asyncio.run(bridge.handle_callback_query(SimpleNamespace(callback_query=q_handle)))
        self.assertEqual(len(injected), 1)
        self.assertIn("Dentist", injected[0][0])
        self.assertIn("Do NOT execute any write, send, or cronjob tools", injected[0][0])
        self.assertEqual(injected[0][1]["chat_id"], "999001")

        # 6. Authorized test button tap -> verifies cleanly
        q_test = _FakeQuery(data="lookout:test:ok", chat_id="999001", user_id="999001", rows=[[("✓ Got it", "lookout:test:ok")]])
        asyncio.run(bridge.handle_callback_query(SimpleNamespace(callback_query=q_test)))
        self.assertIn("verified", q_test.answers[0][0].lower())
        self.assertIsNone(q_test.edits[0]["reply_markup"])

        # 7. After detach (plugin unload) -> refuses further callbacks cleanly
        bridge.detach()
        q_after = _FakeQuery(data=f"lookout:dismiss:{p1}", chat_id="999001", user_id="999001")
        asyncio.run(bridge.handle_callback_query(SimpleNamespace(callback_query=q_after)))
        self.assertIn("unloaded", q_after.answers[0][0].lower())

    def test_radar_uses_zero_token_telegram_card_fastpath_and_graceful_fallback(self):
        cards_sent: list[tuple[str, list]] = []
        test_cards_sent: list[str] = []
        injected: list[str] = []

        radar = BackgroundRadar(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            hermes_home_provider=lambda: self.home,
            inject_origin_provider=lambda text, _origin: (injected.append(text) or True),
            telegram_card_sender=lambda cid, items: (cards_sent.append((cid, list(items))) or True),
            telegram_test_card_sender=lambda cid: (test_cards_sent.append(cid) or True),
            now_provider=lambda: self.now,
        )

        # 1. With buttons=True & card sender connected -> 0-token card sent, ZERO LLM injections!
        pid = radar.ingest_external_finding(
            {
                "fingerprint": "card-fast-1",
                "source": "mail",
                "title": "VIP Mail: Urgent Flight Gate Change",
                "reason": "Unread VIP email",
                "suggested_action": "Check gate.",
                "priority": "high",
            },
            allow_push=True,
        )
        self.assertIsNotNone(pid)
        self.assertEqual(len(cards_sent), 1)
        self.assertEqual(cards_sent[0][0], "999001")
        self.assertEqual(len(injected), 0)

        # Test notification uses interactive test card too!
        ok_test, msg_test = radar.send_test_notification()
        self.assertTrue(ok_test)
        self.assertIn("Interactive Telegram test card", msg_test)
        self.assertEqual(test_cards_sent, ["999001"])

        # 2. /lookout notify buttons off -> falls back cleanly to inject_message text brief!
        saved_btn: list[bool] = []
        ctrl = ProactiveController(
            store=self.store,
            get_config=lambda: load_proactive_config(self.cfg_dict),
            set_mode=lambda _m: None,
            profile_name_provider=lambda: "personal",
            on_clear_runtime=lambda: None,
            radar=radar,
            set_telegram_buttons=lambda v: (
                saved_btn.append(v),
                self.cfg_dict["background_radar"].__setitem__("telegram_inline_buttons", v),
            ),
            telegram_buttons_connected=lambda: True,
            now_provider=lambda: self.now,
        )
        self.assertIn("`off`", ctrl.handle_slash("notify buttons off"))
        self.assertEqual(saved_btn[-1], False)

        radar.ingest_external_finding(
            {
                "fingerprint": "card-fallback-2",
                "source": "mail",
                "title": "VIP Mail: Second Urgent Item",
                "reason": "Unread VIP email",
                "suggested_action": "Check.",
                "priority": "high",
            },
            allow_push=True,
        )
        self.assertEqual(len(cards_sent), 1)   # unchanged!
        self.assertEqual(len(injected), 1)     # fell back cleanly to inject_message!


if __name__ == "__main__":
    unittest.main()
