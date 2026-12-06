"""Unit tests for config parsing, normalization, schedule canonicalization, and phantom-claim detection."""

from __future__ import annotations

import unittest

from tests._loader import load_plugin_package

pkg = load_plugin_package()
from hermes_lookout_pkg.config import load_proactive_config, parse_quiet_hours
from hermes_lookout_pkg.normalize import (
    canonicalize_schedule,
    detect_dangling_schedule_announcement,
    detect_phantom_schedule_claim,
    fingerprint_text,
    format_preview_snippet,
    is_failure_response,
    is_silent_response,
    text_similarity,
)


class TestConfigAndNormalize(unittest.TestCase):
    def test_defaults_start_in_shadow_mode(self):
        cfg = load_proactive_config({})
        self.assertEqual(cfg.mode, "shadow")
        self.assertTrue(cfg.is_shadow)
        self.assertFalse(cfg.is_active)
        self.assertFalse(cfg.background_radar.enabled)
        self.assertTrue(cfg.background_radar.adaptive_silence)

    def test_invalid_mode_falls_back_to_shadow(self):
        cfg = load_proactive_config({"mode": "yolo-destroy"})
        self.assertEqual(cfg.mode, "shadow")

    def test_quiet_hours_overnight_and_daytime(self):
        qh = parse_quiet_hours("22:00-07:30")
        assert qh is not None
        self.assertTrue(qh.contains(22, 0))
        self.assertTrue(qh.contains(23, 59))
        self.assertTrue(qh.contains(3, 15))
        self.assertFalse(qh.contains(7, 30))
        self.assertFalse(qh.contains(14, 0))

        day = parse_quiet_hours("13:00-14:30")
        assert day is not None
        self.assertTrue(day.contains(13, 30))
        self.assertFalse(day.contains(12, 59))
        self.assertFalse(day.contains(14, 30))
        self.assertIsNone(parse_quiet_hours("off"))

    def test_schedule_canonicalization(self):
        self.assertEqual(canonicalize_schedule("every 24h"), canonicalize_schedule("every 1d"))
        self.assertEqual(canonicalize_schedule("every 1440m"), "interval:86400s")
        self.assertEqual(canonicalize_schedule("0   8  * * 1-5"), "cron:0 8 * * 1-5")
        self.assertEqual(
            canonicalize_schedule({"kind": "interval", "minutes": 60}),
            canonicalize_schedule("every 1h"),
        )

    def test_fingerprint_ignores_numbers_dates_times(self):
        fp1 = fingerprint_text("12 neue Mails um 09:00 am 02.12.2026")
        fp2 = fingerprint_text("14 neue Mails um 10:30 am 03.12.2026")
        self.assertEqual(fp1, fp2)

    def test_similarity_handles_rewording(self):
        score = text_similarity(
            "Remind me about the dentist appointment on Thursday at 15:00",
            "Remind me about dentist appointment Friday at 16:00",
        )
        self.assertGreaterEqual(score, 0.78)

    def test_phantom_claim_detector_german_and_english(self):
        self.assertIsNotNone(
            detect_phantom_schedule_claim("Alles klar, ich habe eine Erinnerung für morgen 9 Uhr angelegt.")
        )
        self.assertIsNotNone(
            detect_phantom_schedule_claim("Der Cronjob wurde eingerichtet und läuft ab jetzt täglich.")
        )
        self.assertIsNotNone(
            detect_phantom_schedule_claim("I've scheduled a reminder for your dentist appointment tomorrow.")
        )
        self.assertIsNotNone(
            detect_phantom_schedule_claim("I'll remind you tomorrow at 9am to call the bank.")
        )

    def test_phantom_claim_detector_ignores_offers_and_negations(self):
        self.assertIsNone(
            detect_phantom_schedule_claim("Soll ich eine Erinnerung für morgen 9 Uhr anlegen?")
        )
        self.assertIsNone(
            detect_phantom_schedule_claim("Ich habe keine Erinnerung angelegt, da du das nicht wolltest.")
        )
        self.assertIsNone(
            detect_phantom_schedule_claim("Would you like me to schedule a reminder for Thursday?")
        )
        self.assertIsNone(
            detect_phantom_schedule_claim("I did not schedule a reminder because one already exists.")
        )

    def test_dangling_schedule_announcement_and_preview_snippet(self):
        self.assertIsNotNone(
            detect_dangling_schedule_announcement(
                "Skript läuft deterministisch unter allen Interpertern. Jetzt der Cron-Job mit Monitor-Gate:"
            )
        )
        self.assertIsNotNone(
            detect_dangling_schedule_announcement("Done testing the script. Now creating the cron job:")
        )
        self.assertIsNone(
            detect_dangling_schedule_announcement("Soll ich jetzt den Cron-Job anlegen?")
        )
        self.assertIsNone(
            detect_dangling_schedule_announcement("Ich habe den Cron-Job bewusst nicht angelegt.")
        )
        # No "...." when truncating right after a period
        raw = "A" * 155 + " still. More trailing text that exceeds the limit."
        preview = format_preview_snippet(raw, max_len=162)
        self.assertTrue(preview.endswith("…"))
        self.assertFalse(preview.endswith(".…"))
        self.assertNotIn("....", preview)

    def test_markers(self):
        self.assertTrue(is_silent_response(" [SILENT] "))
        self.assertFalse(is_silent_response("Not silent"))
        self.assertTrue(is_failure_response("[CRON_FAILURE] OAuth token expired"))


if __name__ == "__main__":
    unittest.main()
