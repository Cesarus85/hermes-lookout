"""Module 4: In-session slash command (/lookout) and CLI subcommand (hermes lookout),
including clean zero-residue teardown.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path
import re
from typing import Any, Callable, Optional

from .background_radar import BackgroundRadar
from .config import VALID_MODES, VALID_NOTIFY_CHANNELS, ProactiveConfig, parse_quiet_hours
from .conversation_guard import detect_native_schedule_cards
from .normalize import (
    fingerprint_text,
    is_redacted_placeholder_text,
    is_sensitive_proposal,
    normalize_text,
    redact_proposal_for_llm,
    strip_proposal_boilerplate,
)
from .store import ProactiveStore, format_timestamp, local_day_start_timestamp


_DURATION_RE = re.compile(r"^(\d+)(m|min|h|std|d|t)$", re.IGNORECASE)
_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_snooze_until(spec: str, now_dt: datetime) -> Optional[datetime]:
    """Parse a human-friendly snooze duration or keyword into a future local datetime.

    Supported formats: ``30m``, ``2h``, ``1d``, ``evening``/``abend``,
    ``afternoon``/``nachmittag``, ``tomorrow``/``morgen``, ``week``/``woche``, or ``HH:MM``.
    """
    raw = (spec or "").strip().lower()
    if not raw:
        return None
    m = _DURATION_RE.match(raw)
    if m:
        val = int(m.group(1))
        unit = m.group(2).lower()
        if val <= 0:
            return None
        if unit in {"m", "min"}:
            return now_dt + timedelta(minutes=min(val, 10_080))
        if unit in {"h", "std"}:
            return now_dt + timedelta(hours=min(val, 336))
        if unit in {"d", "t"}:
            return now_dt + timedelta(days=min(val, 30))
        return None
    if raw in {"evening", "abend", "heuteabend"}:
        target = now_dt.replace(hour=18, minute=0, second=0, microsecond=0)
        if target <= now_dt:
            target = target + timedelta(days=1)
        return target
    if raw in {"afternoon", "nachmittag"}:
        target = now_dt.replace(hour=14, minute=0, second=0, microsecond=0)
        if target <= now_dt:
            target = target + timedelta(days=1)
        return target
    if raw in {"tomorrow", "morgen"}:
        return (now_dt + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    if raw in {"week", "woche"}:
        return now_dt + timedelta(days=7)
    cm = _CLOCK_RE.match(raw)
    if cm:
        hh, mm = int(cm.group(1)), int(cm.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            target = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if target <= now_dt:
                target = target + timedelta(days=1)
            return target
    return None


class ProactiveController:
    """Handles ``/lookout`` slash commands and ``hermes lookout`` CLI subcommands."""

    def __init__(
        self,
        *,
        store: ProactiveStore,
        get_config: Callable[[], ProactiveConfig],
        set_mode: Callable[[str], None],
        profile_name_provider: Callable[[], str],
        on_clear_runtime: Callable[[], None],
        on_shutdown_runtime: Optional[Callable[[], None]] = None,
        radar: Optional[BackgroundRadar] = None,
        set_radar_enabled: Optional[Callable[[bool], None]] = None,
        set_notify_enabled: Optional[Callable[[bool], None]] = None,
        set_notify_channel: Optional[Callable[[str], None]] = None,
        set_notify_limit: Optional[Callable[[int], None]] = None,
        set_adaptive_silence: Optional[Callable[[bool], None]] = None,
        set_telegram_buttons: Optional[Callable[[bool], None]] = None,
        telegram_buttons_connected: Optional[Callable[[], bool]] = None,
        set_quiet_hours: Optional[Callable[[str], None]] = None,
        set_proposal_expire_days: Optional[Callable[[int], None]] = None,
        set_desktop_nudge: Optional[Callable[[bool], None]] = None,
        set_overnight_catchup: Optional[Callable[[bool], None]] = None,
        set_car_scan: Optional[Callable[[bool], None]] = None,
        set_aggregate_profiles: Optional[Callable[[list[str]], None]] = None,
        gateway_injection_allowed: Optional[Callable[[], Optional[bool]]] = None,
        native_cards_detector: Callable[[], bool] = detect_native_schedule_cards,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._store = store
        self._get_config = get_config
        self._set_mode = set_mode
        self._profile_name_provider = profile_name_provider
        self._on_clear_runtime = on_clear_runtime
        self._on_shutdown_runtime = on_shutdown_runtime
        self._radar = radar
        self._set_radar_enabled = set_radar_enabled
        self._set_notify_enabled = set_notify_enabled
        self._set_notify_channel = set_notify_channel
        self._set_notify_limit = set_notify_limit
        self._set_adaptive_silence = set_adaptive_silence
        self._set_telegram_buttons = set_telegram_buttons
        self._telegram_buttons_connected = telegram_buttons_connected or (lambda: False)
        self._set_quiet_hours = set_quiet_hours
        self._set_proposal_expire_days = set_proposal_expire_days
        self._set_desktop_nudge = set_desktop_nudge
        self._set_overnight_catchup = set_overnight_catchup
        self._set_car_scan = set_car_scan
        self._set_aggregate_profiles = set_aggregate_profiles
        self._gateway_injection_status = gateway_injection_allowed or (lambda: None)
        self._native_cards_detector = native_cards_detector
        self._now_provider = now_provider or (lambda: datetime.now().astimezone())

    # ── Slash command (/lookout) ──────────────────────────────────────────

    def handle_slash(self, raw_args: str = "", *, redact_sensitive: bool = False, **_kwargs: Any) -> str:
        tokens = [t for t in (raw_args or "").strip().split() if t]
        sub = tokens[0].lower() if tokens else "status"

        if sub == "status":
            return self.format_status()

        if sub in {"off", "shadow", "suggest", "full"}:
            return self._switch_mode(sub)

        if sub == "mode":
            if len(tokens) < 2:
                return f"Current mode: `{self._get_config().mode}` (allowed: `off | shadow | suggest | full`)"
            return self._switch_mode(tokens[1].lower())

        if sub == "declines":
            return self._handle_declines(tokens[1:])

        if sub == "repeats":
            return self._handle_repeats(tokens[1:])

        if sub == "budget":
            return self._handle_budget(tokens[1:])

        if sub in {"quiet", "quiet-hours"}:
            return self._handle_quiet(tokens[1:])

        if sub == "inbox":
            return self._handle_inbox(tokens[1:], redact_sensitive=redact_sensitive)

        if sub == "scan":
            return self.run_scan_command()

        if sub == "radar":
            return self._handle_radar_toggle(tokens[1:])

        if sub == "notify":
            return self._handle_notify(tokens[1:])

        if sub in {"car", "api"}:
            return self._handle_car_toggle(tokens[1:])

        if sub == "funnel":
            return self._handle_funnel(tokens[1:])

        if sub in {"shadow-log", "audit"}:
            limit = 15
            if len(tokens) >= 2 and tokens[1].isdigit():
                limit = int(tokens[1])
            return self.format_audit(limit=limit)

        if sub == "doctor":
            return self.format_doctor()

        return self._format_help()

    def _switch_mode(self, new_mode: str) -> str:
        if new_mode not in VALID_MODES:
            return f"Unknown mode `{new_mode}`. Allowed: `off`, `shadow`, `suggest`, `full`."
        self._set_mode(new_mode)
        if new_mode == "off":
            self._on_clear_runtime()
            return (
                "hermes-lookout is now **`off`** (all hooks inactive, profile untouched). "
                "For full removal: `hermes lookout teardown --purge` + `hermes plugins remove hermes-lookout`."
            )
        return f"hermes-lookout mode for profile `{self._profile_name_provider()}` set to: **`{new_mode}`**."

    def _handle_declines(self, args: list[str]) -> str:
        if not args or args[0].lower() == "list":
            rows = self._store.list_declines()
            if not rows:
                return "No active remembered declines."
            lines = ["**Remembered Declines:**"]
            for r in rows:
                lines.append(
                    f"- `#{r['id']}` ({format_timestamp(int(r['created_at']))}, "
                    f"until {format_timestamp(int(r['expires_at']))}): {r['summary']}"
                )
            return "\n".join(lines)
        action = args[0].lower()
        if action == "forget" and len(args) >= 2 and args[1].isdigit():
            removed = self._store.forget_decline(int(args[1]))
            return f"Decline `#{args[1]}` removed." if removed else f"Decline `#{args[1]}` not found."
        if action == "clear":
            count = self._store.clear_declines()
            return f"Cleared {count} remembered decline(s)."
        return "Usage: `/lookout declines [list | forget <id> | clear]`"

    def _handle_repeats(self, args: list[str]) -> str:
        if not args or args[0].lower() == "list":
            rows = self._store.list_repeat_streaks()
            if not rows:
                return "No recorded cron repeat streaks."
            lines = ["**Cron Repeat Streaks:**"]
            for r in rows:
                flag = " (notice sent)" if r["notice_sent"] else ""
                lines.append(f"- `{r['job_id']}` ({r['job_name']}): {r['streak_count']}×{flag}")
            return "\n".join(lines)
        if args[0].lower() == "reset":
            job_id = args[1] if len(args) >= 2 else None
            count = self._store.reset_repeat_streak(job_id)
            return f"Reset repeat streak ({count} entry/entries)."
        return "Usage: `/lookout repeats [list | reset [job_id]]`"

    def _handle_budget(self, args: list[str]) -> str:
        day_start = local_day_start_timestamp(self._now_provider())
        if args and args[0].lower() == "reset":
            count = self._store.reset_budget_today(day_start)
            return f"Reset today's delivery budget and held updates ({count} entry/entries removed)."
        stats = self._store.summary_stats(day_start)
        cfg = self._get_config()
        lines = [
            f"**Delivery Budget (profile `{self._profile_name_provider()}`):**",
            f"- Daily cap per target: `{cfg.delivery_gate.daily_cap_per_target}`",
            f"- Quiet hours: `{cfg.delivery_gate.quiet_hours.raw if cfg.delivery_gate.quiet_hours else 'off'}`",
            f"- Currently held: `{stats['held_deliveries']}`",
            f"- Expired (> {cfg.delivery_gate.max_hold_hours}h): `{stats['expired_deliveries']}`",
        ]
        sent = stats["sent_today_by_target"]
        if sent:
            for target, count in sorted(sent.items()):
                lines.append(f"- Sent today `{target}`: `{count}/{cfg.delivery_gate.daily_cap_per_target}`")
        else:
            lines.append("- Sent today: `0`")
        return "\n".join(lines)

    def _handle_quiet(self, args: list[str]) -> str:
        cfg = self._get_config().delivery_gate
        if not args:
            cur = cfg.quiet_hours.raw if cfg.quiet_hours else "off"
            return (
                f"Current quiet hours: **`{cur}`**.\n"
                "Usage: `/lookout quiet <HH:MM-HH:MM>` (e.g. `23:00-07:00`) or `/lookout quiet off`."
            )
        if self._set_quiet_hours is None:
            return "Quiet hours configuration is not available in this runtime."
        raw = args[0].strip()
        if raw.lower() in {"off", "aus", "none", "disabled"}:
            self._set_quiet_hours("")
            return "Quiet hours are now **disabled** — notifications will be delivered around the clock."
        parsed = parse_quiet_hours(raw)
        if parsed is None:
            return (
                f"Invalid time window `{raw}`. Expected `HH:MM-HH:MM` (e.g. `22:00-07:30`) or `off`."
            )
        self._set_quiet_hours(parsed.raw)
        return (
            f"Quiet hours set to **`{parsed.raw}`** "
            "(findings during this window are parked and delivered promptly once quiet hours end)."
        )

    def _handle_radar_toggle(self, args: list[str]) -> str:
        if not args or args[0].lower() not in {"on", "off"}:
            cfg = self._get_config().background_radar
            return (
                f"Background Radar: `{'on' if cfg.enabled else 'off'}` "
                f"(sources: `{', '.join(cfg.sources) or '-'}`, interval: `{cfg.interval_hours}h`). "
                "Usage: `/lookout radar on|off` or `/lookout scan`."
            )
        if self._set_radar_enabled is None:
            return "Radar toggle is not configured in this runtime."
        enabled = args[0].lower() == "on"
        self._set_radar_enabled(enabled)
        return (
            f"Background Radar (read-only idle scanner) for profile `{self._profile_name_provider()}` "
            f"is now **`{'on' if enabled else 'off'}`**."
        )

    def _handle_car_toggle(self, args: list[str]) -> str:
        cfg = self._get_config().background_radar
        if not args or args[0].lower() not in {"on", "off"}:
            return (
                f"API/Voice session scanning (e.g. CarPlay / `api_server`) in Background Radar: `{'on' if cfg.scan_api_sessions else 'off'}`.\n"
                "API/voice surfaces themselves stay 100% passive (zero cards or interruptions); when `on`, "
                "only the read-only radar scans open commitments from those sessions and surfaces them calmly later.\n"
                "Usage: `/lookout car on|off`"
            )
        if self._set_car_scan is None:
            return "API session scan toggle is not configured in this runtime."
        enabled = args[0].lower() == "on"
        self._set_car_scan(enabled)
        return (
            f"Read-only radar scanning for API/Voice sessions is now **`{'on' if enabled else 'off'}`** "
            "(API/voice surfaces themselves remain completely passive)."
        )

    def _handle_funnel(self, args: list[str]) -> str:
        cfg = self._get_config().background_radar
        current = list(cfg.aggregate_profiles)
        if not args or args[0].lower() == "list":
            if not current:
                return (
                    "No multi-profile funnel active (only this profile is scanned).\n"
                    "Usage: `/lookout funnel add <profile>` | `remove <profile>` | `clear` "
                    "(e.g. `/lookout funnel add work` — strictly read-only, never writes to peer profiles)."
                )
            lines = [f"**Multi-Profile Funnel (read-only → profile `{self._profile_name_provider()}`):**"]
            for peer in current:
                found = self._radar.resolve_peer_ledger_path(peer) if self._radar else None
                status = "connected (`ledger.db` found)" if found else "no `ledger.db` yet"
                lines.append(f"- `{peer}` — {status}")
            return "\n".join(lines)

        action = args[0].lower()
        if self._set_aggregate_profiles is None:
            return "Multi-profile funnel configuration is not available in this runtime."

        if action == "clear":
            self._set_aggregate_profiles([])
            return "Cleared multi-profile funnel (only this profile will be scanned)."

        if action == "add" and len(args) >= 2:
            peer = args[1].strip()
            if not peer or ".." in peer or peer == self._profile_name_provider():
                return f"Invalid profile name `{peer}` (cannot contain `..` or be the current profile)."
            if peer not in current:
                current.append(peer)
                self._set_aggregate_profiles(current)
            return (
                f"Added profile **`{peer}`** to the read-only triage funnel "
                f"(active: `{', '.join(current)}`). Tip: leave `notify` off on `{peer}` so "
                f"only `{self._profile_name_provider()}` sends notifications."
            )

        if action == "remove" and len(args) >= 2:
            peer = args[1].strip()
            if peer not in current:
                return f"Profile `{peer}` was not in the funnel."
            updated = [p for p in current if p != peer]
            self._set_aggregate_profiles(updated)
            return f"Removed profile **`{peer}`** from the funnel."

        return "Usage: `/lookout funnel [list | add <profile> | remove <profile> | clear]`"

    def _handle_notify(self, args: list[str]) -> str:
        cfg = self._get_config().background_radar
        sub = args[0].lower() if args else ""
        if sub == "test":
            if self._radar is None:
                return "Background Radar is not initialized."
            _ok, msg = self._radar.send_test_notification()
            return msg
        if sub == "channel":
            if len(args) < 2 or args[1].lower() not in VALID_NOTIFY_CHANNELS:
                return (
                    f"Current notify channel: `{cfg.notify_channel}` "
                    "(allowed: `auto | telegram | desktop | both`)."
                )
            if self._set_notify_channel is None:
                return "Notify channel setting is not configured."
            val = args[1].lower()
            self._set_notify_channel(val)
            return f"Radar notification channel set to: **`{val}`**."
        if sub == "limit":
            if len(args) < 2 or not args[1].isdigit():
                cur_label = "unlimited" if cfg.max_pushes_per_day == 0 else f"{cfg.max_pushes_per_day}/day"
                return (
                    f"Current radar push limit: `{cur_label}` "
                    "(usage: `/lookout notify limit <0..100>`, where `0` = unlimited)."
                )
            if self._set_notify_limit is None:
                return "Push limit setting is not configured."
            val = int(args[1])
            if val < 0 or val > 100:
                return "Allowed range for push limit: `0` (unlimited) to `100` per day."
            self._set_notify_limit(val)
            label = "unlimited" if val == 0 else f"{val}/day"
            return f"Radar push limit set to: **`{label}`**."
        if sub == "adaptive":
            if len(args) < 2 or args[1].lower() not in {"on", "off"}:
                unanswered, _ = self._store.get_adaptive_push_state()
                return (
                    f"Adaptive silence backoff: `{'on' if cfg.adaptive_silence else 'off'}` "
                    f"(unanswered pushes: `{unanswered}`). Usage: `/lookout notify adaptive on|off`"
                )
            if self._set_adaptive_silence is None:
                return "Adaptive silence setting is not configured."
            enabled = args[1].lower() == "on"
            self._set_adaptive_silence(enabled)
            return f"Adaptive silence backoff is now **`{'on' if enabled else 'off'}`**."
        if sub == "buttons":
            if len(args) < 2 or args[1].lower() not in {"on", "off"}:
                live = "connected" if self._telegram_buttons_connected() else "standby"
                return (
                    f"One-tap Telegram inline buttons: `{'on' if cfg.telegram_inline_buttons else 'off'}` "
                    f"(bridge: `{live}`). Usage: `/lookout notify buttons on|off`"
                )
            if self._set_telegram_buttons is None:
                return "Telegram inline button setting is not configured."
            enabled = args[1].lower() == "on"
            self._set_telegram_buttons(enabled)
            return f"One-tap Telegram inline buttons are now **`{'on' if enabled else 'off'}`**."
        if sub == "desktop":
            if len(args) < 2 or args[1].lower() not in {"on", "off"}:
                return f"Interactive Desktop/App nudge on next chat: `{'on' if cfg.desktop_nudge_on_chat else 'off'}` (usage: `/lookout notify desktop on|off`)."
            if self._set_desktop_nudge is None:
                return "Desktop nudge setting is not configured."
            enabled = args[1].lower() == "on"
            self._set_desktop_nudge(enabled)
            return f"Interactive Desktop/App nudge for open radar findings is now **`{'on' if enabled else 'off'}`**."
        if sub == "catchup":
            if len(args) < 2 or args[1].lower() not in {"on", "off"}:
                return f"Cross-device overnight/silent background catch-up: `{'on' if cfg.overnight_catchup else 'off'}` (usage: `/lookout notify catchup on|off`)."
            if self._set_overnight_catchup is None:
                return "Overnight catch-up setting is not configured."
            enabled = args[1].lower() == "on"
            self._set_overnight_catchup(enabled)
            return f"Cross-device overnight/silent background catch-up is now **`{'on' if enabled else 'off'}`**."
        if sub not in {"on", "off"}:
            target = self._radar.resolve_notify_target() if self._radar else None
            target_str = f"{target['platform']}" if target else "not detected"
            gw_state = self._gateway_injection_status()
            if gw_state is True:
                perm = "verified (last inject succeeded)"
            elif gw_state is False:
                perm = "not granted (last inject returned False; set allow_gateway_injection: true)"
            else:
                perm = "unverified (run /lookout notify test)"
            limit_label = "unlimited" if cfg.max_pushes_per_day == 0 else f"{cfg.max_pushes_per_day}/day"
            unanswered, _ = self._store.get_adaptive_push_state()
            btn_live = "connected" if self._telegram_buttons_connected() else "standby"
            return (
                f"Active radar notifications: `{'on' if cfg.notify_via_gateway else 'off'}` "
                f"(channel: `{cfg.notify_channel}`, home channel: `{target_str}`, "
                f"telegram buttons: `{'on' if cfg.telegram_inline_buttons else 'off'}` [{btn_live}], "
                f"desktop nudge: `{'on' if cfg.desktop_nudge_on_chat else 'off'}`, "
                f"catch-up: `{'on' if cfg.overnight_catchup else 'off'}`, "
                f"adaptive silence: `{'on' if cfg.adaptive_silence else 'off'}` [unanswered={unanswered}], "
                f"limit: `{limit_label}`, gateway permission: `{perm}`).\n"
                "Usage: `/lookout notify on | off | test | channel <auto|telegram|desktop|both> | limit <0..100> | desktop <on|off> | catchup <on|off> | adaptive <on|off> | buttons <on|off>`"
            )
        if self._set_notify_enabled is None:
            return "Notify toggle is not configured in this runtime."
        enabled = sub == "on"
        self._set_notify_enabled(enabled)
        if not enabled:
            return f"Active radar notifications for profile `{self._profile_name_provider()}` are now **`off`** (findings stay quietly in `/lookout inbox`)."
        gw_state = self._gateway_injection_status()
        if gw_state is False:
            return (
                "Active radar notifications are now **`on`** — last gateway injection was not allowed. "
                "Set `allow_gateway_injection: true` under `plugins.entries.hermes-lookout` in `config.yaml`, "
                "then run `/lookout notify test`."
            )
        limit_str = "unlimited" if cfg.max_pushes_per_day == 0 else f"max {cfg.max_pushes_per_day}/day"
        perm_hint = (
            " Run `/lookout notify test` to verify delivery (requires `allow_gateway_injection: true` under `plugins.entries.hermes-lookout`)."
            if gw_state is None
            else " Run `/lookout notify test` to verify delivery."
        )
        return (
            f"Active radar notifications for profile `{self._profile_name_provider()}` are now **`on`** "
            f"(channel: `{cfg.notify_channel}`, {limit_str}, respecting quiet hours).{perm_hint}"
        )

    def _handle_inbox(self, args: list[str], *, redact_sensitive: bool = False) -> str:
        if not args or args[0].lower() == "list":
            return self.format_inbox(redact_sensitive=redact_sensitive)
        action = args[0].lower()
        if action == "clear":
            count = self._store.clear_open_proposals()
            return f"Cleared {count} open inbox proposal(s) (remembered declines are preserved)."
        if action == "ttl":
            cfg_days = int(self._get_config().background_radar.proposal_expire_days)
            if len(args) < 2:
                cur = "off" if cfg_days <= 0 else f"{cfg_days} days"
                return (
                    f"Automatic inbox expiration (TTL): **`{cur}`** "
                    "(usage: `/lookout inbox ttl <1..365>` or `/lookout inbox ttl off`)."
                )
            if self._set_proposal_expire_days is None:
                return "Inbox TTL configuration is not available in this runtime."
            raw = args[1].strip().lower()
            if raw in {"off", "aus", "0", "none"}:
                self._set_proposal_expire_days(0)
                return "Automatic inbox expiration (TTL) is now **disabled**."
            if not raw.isdigit() or not (1 <= int(raw) <= 365):
                return "Please provide a number of days between `1` and `365` (or `off`)."
            days = int(raw)
            self._set_proposal_expire_days(days)
            expired_now = self._store.expire_stale_proposals(
                max_age_days=days,
                now_ts=int(self._now_provider().timestamp()),
            )
            extra = f" (cleaned up {expired_now} expired item(s) immediately)" if expired_now else ""
            return f"Automatic inbox expiration (TTL) set to **`{days} days`**{extra}."
        if action == "snooze":
            if len(args) < 3 or not args[1].isdigit():
                return (
                    "Usage: `/lookout inbox snooze <id> <30m|2h|1d|evening|tomorrow|HH:MM>` "
                    "(e.g. `/lookout inbox snooze 12 2h` or `/lookout inbox snooze 12 tomorrow`)."
                )
            pid = int(args[1])
            now_dt = self._now_provider()
            until_dt = parse_snooze_until(args[2], now_dt)
            if until_dt is None:
                return (
                    f"Invalid snooze duration `{args[2]}`. "
                    "Allowed: `30m`, `2h`, `1d`, `afternoon`, `evening`, `tomorrow`, `week`, or `HH:MM`."
                )
            until_ts = int(until_dt.timestamp())
            now_ts = int(now_dt.timestamp())
            updated = self._store.snooze_proposal(pid, until_ts=until_ts, now_ts=now_ts)
            if updated is None:
                return f"Open proposal `#{pid}` not found."
            self._store.reset_unanswered_pushes(now_ts=now_ts)
            if redact_sensitive:
                title_display, _, _, _ = redact_proposal_for_llm(updated)
            else:
                title_display = str(updated["title"])
            return (
                f"Snoozed proposal `#{pid}` (**{title_display}**) until **{format_timestamp(until_ts)}** — "
                "it will automatically resurface once the snooze expires."
            )
        if action in {"accept", "dismiss", "decline"} and len(args) >= 2 and args[1].isdigit():
            pid = int(args[1])
            state_map = {"accept": "accepted", "dismiss": "dismissed", "decline": "declined"}
            now_ts = int(self._now_provider().timestamp())
            updated = self._store.set_proposal_state(pid, state_map[action], now_ts=now_ts)
            if updated is None:
                return f"Proposal `#{pid}` not found."
            self._store.reset_unanswered_pushes(now_ts=now_ts)
            if action == "decline":
                cfg = self._get_config()
                days = max(1, int(cfg.conversation_guard.decline_expire_days))
                raw_title = str(updated["title"] or "")
                # R04: Sensitive / placeholder-titled proposals use exact fingerprint-only declines
                # so declining one sensitive email NEVER suppresses unrelated sensitive emails.
                if is_sensitive_proposal(updated) or is_redacted_placeholder_text(raw_title):
                    self._store.record_decline(
                        fingerprint=updated["fingerprint"],
                        target_key="*",
                        schedule_norm="",
                        prompt_norm="",
                        summary="[Sensitive item — exact match only]",
                        expire_days=days,
                        reason="inbox_declined",
                        now_ts=now_ts,
                    )
                    return (
                        f"Proposal `#{pid}` declined (exact sensitive item suppressed for {days} day(s) "
                        "in `/lookout declines`; unrelated sensitive items remain unaffected)."
                    )
                core_topic = strip_proposal_boilerplate(raw_title) or raw_title
                self._store.record_decline(
                    fingerprint=updated["fingerprint"],
                    target_key="*",
                    schedule_norm="",
                    prompt_norm=normalize_text(core_topic, strip_numbers=True),
                    summary=raw_title,
                    expire_days=days,
                    reason="inbox_declined",
                    now_ts=now_ts,
                )
                return (
                    f"Proposal `#{pid}` declined; similar topics suppressed for {days} day(s) "
                    "in `/lookout declines`."
                )
            if action == "dismiss":
                return f"Proposal `#{pid}` dismissed."
            if redact_sensitive:
                title_display, _, action_display, _ = redact_proposal_for_llm(updated)
            else:
                title_display = str(updated["title"])
                action_display = str(updated["suggested_action"])
            return (
                f"Proposal `#{pid}` marked as accepted: **{title_display}**\n"
                f"Recommended next step: {action_display}"
            )
        return "Usage: `/lookout inbox [list | accept <id> | snooze <id> <2h|tomorrow> | dismiss <id> | decline <id> | ttl <days|off> | clear]`"

    def format_inbox(self, *, redact_sensitive: bool = False) -> str:
        now_ts = int(self._now_provider().timestamp())
        cfg = self._get_config()
        ttl_days = int(cfg.background_radar.proposal_expire_days)
        if cfg.config_reliable and ttl_days > 0:
            self._store.expire_stale_proposals(max_age_days=ttl_days, now_ts=now_ts)
        items = self._store.list_proposals(state="open", limit=20)
        if not items:
            return "No open proposals in the inbox. Run `/lookout scan` to trigger a read-only scan on demand."
        lines = [f"**Lookout Inbox ({len(items)} open):**"]
        for it in items:
            ts = format_timestamp(int(it["created_at"]))
            snooze_ts = it.get("snooze_until")
            snooze_tag = (
                f" *(snoozed until {format_timestamp(int(snooze_ts))})*"
                if snooze_ts and int(snooze_ts) > now_ts
                else ""
            )
            prio = str(it.get("priority") or "normal").lower()
            prio_tag = " [HIGH]" if prio == "high" else ""
            if redact_sensitive:
                title, reason, suggested, _ = redact_proposal_for_llm(it)
            else:
                title = str(it["title"])
                reason = str(it["reason"])
                suggested = str(it["suggested_action"])
            lines.append(
                f"- `#{it['id']}` [{it['source']}, {ts}]{prio_tag} **{title}**{snooze_tag}\n"
                f"  - *Why:* {reason}\n"
                f"  - *Suggested:* {suggested}"
            )
        lines.append(
            "Actions: `/lookout inbox accept <id>` | `snooze <id> <30m|2h|1d|evening|tomorrow>` | `dismiss <id>` | `decline <id>`"
        )
        return "\n".join(lines)

    def run_scan_command(self) -> str:
        if self._radar is None:
            return "Background Radar is not initialized."
        report = self._radar.run_scan(force=True)
        cleanup_parts: list[str] = []
        if report.resolved_count:
            cleanup_parts.append(f"Auto-resolved: `{report.resolved_count}`")
        if report.expired_count:
            cleanup_parts.append(f"Expired (TTL): `{report.expired_count}`")
        cleanup_suffix = (" | " + " | ".join(cleanup_parts)) if cleanup_parts else ""
        lines = [
            f"**Read-Only Radar Scan complete** (sources: `{', '.join(report.scanned_sources) or 'none'}`)",
            f"- New proposals: `{len(report.created_ids)}` | Skipped (duplicate): `{report.skipped_duplicates}` "
            f"| Skipped (declined): `{report.skipped_declined}`{cleanup_suffix}",
        ]
        if report.errors:
            lines.append("- Notes: " + "; ".join(report.errors))
        if report.created_ids:
            lines.append("")
            lines.append(self.format_inbox())
        return "\n".join(lines)

    # ── Status / Audit / Doctor / Teardown ────────────────────────────────

    def format_status(self) -> str:
        cfg = self._get_config()
        stats = self._store.summary_stats(local_day_start_timestamp(self._now_provider()), now_ts=int(self._now_provider().timestamp()))
        qh = cfg.delivery_gate.quiet_hours.raw if cfg.delivery_gate.quiet_hours else "off"
        radar_sources = ", ".join(cfg.background_radar.sources) or "-"
        funnel_part = (
            f", funnel=[{', '.join(cfg.background_radar.aggregate_profiles)}]"
            if cfg.background_radar.aggregate_profiles
            else ""
        )
        ttl_label = "off" if cfg.background_radar.proposal_expire_days <= 0 else f"{cfg.background_radar.proposal_expire_days}d"
        eff7 = stats.get("delivery_stats_7d") or {}
        saved_7d = int(eff7.get("saved_interruptions", 0))
        rep_7d = int(eff7.get("repeat_muted", 0))
        held_7d = int(eff7.get("held_or_flushed", 0))
        return "\n".join([
            f"**hermes-lookout** (profile `{self._profile_name_provider()}`)",
            f"- Mode: `{cfg.mode}`",
            f"- Conversation Guard: `{'on' if cfg.conversation_guard.enabled else 'off'}` "
            f"(guidance={cfg.conversation_guard.inject_guidance}, "
            f"phantom_guard={cfg.conversation_guard.phantom_claim_guard})",
            f"- Delivery Gate (agent cron): `{'on' if cfg.delivery_gate.enabled else 'off'}` "
            f"(cap={cfg.delivery_gate.daily_cap_per_target}/day, quiet={qh}, repeat={cfg.delivery_gate.repeat_threshold}×)",
            f"- Background Radar (read-only): `{'on' if cfg.background_radar.enabled else 'off'}` "
            f"(sources={radar_sources}{funnel_part}, api_sessions={'on' if cfg.background_radar.scan_api_sessions else 'off'}, "
            f"interval={cfg.background_radar.interval_hours}h, inbox_ttl={ttl_label}, "
            f"adaptive={'on' if cfg.background_radar.adaptive_silence else 'off'}, "
            f"buttons={'on' if cfg.background_radar.telegram_inline_buttons else 'off'}, "
            f"push={'on' if cfg.background_radar.notify_via_gateway else 'off'}/{cfg.background_radar.notify_channel}, "
            f"desktop_nudge={'on' if cfg.background_radar.desktop_nudge_on_chat else 'off'}, "
            f"catchup={'on' if cfg.background_radar.overnight_catchup else 'off'})",
            f"- Open inbox items: `{stats['open_proposals']}` | Remembered declines: `{stats['active_declines']}` "
            f"| Held deliveries: `{stats['held_deliveries']}` | Repeat streaks (≥2): `{stats['active_repeat_streaks']}`",
            f"- Saved interruptions (7d): `{saved_7d}` ({rep_7d} repeat-muted, {held_7d} quiet/cap-held) | Audited user jobs: `{stats['tracked_created_jobs']}`",
        ])

    def format_audit(self, *, limit: int = 15) -> str:
        events = self._store.list_shadow_events(limit=limit)
        if not events:
            return "No shadow/audit entries recorded yet."
        lines = [f"**Last {len(events)} Shadow/Audit Entries:**"]
        for ev in events:
            ts = format_timestamp(int(ev["created_at"]))
            lines.append(f"- `{ts}` [{ev['kind']}] {ev['summary']}")
        return "\n".join(lines)

    def format_doctor(self) -> str:
        cfg = self._get_config()
        native_cards = self._native_cards_detector()
        data_dir = self._store.data_dir
        vaults = [v.name for v in self._radar.discover_vault_paths(cfg)] if self._radar else []
        target = self._radar.resolve_notify_target(cfg) if self._radar else None
        target_desc = f"{target['platform']}" if target else "none"
        gw_state = self._gateway_injection_status()
        if gw_state is True:
            gw_perm = "allowed (verified via ctx.inject_message)"
        elif gw_state is False:
            gw_perm = "not granted (last ctx.inject_message returned False; set allow_gateway_injection: true)"
        else:
            gw_perm = "unverified (run /lookout notify test; requires allow_gateway_injection: true)"
        desktop_sid = self._radar.active_desktop_session_id() if self._radar else None
        ttl_label = "off" if cfg.background_radar.proposal_expire_days <= 0 else f"{cfg.background_radar.proposal_expire_days}d"
        unanswered, _ = self._store.get_adaptive_push_state()
        lines = [
            f"hermes-lookout doctor (profile: {self._profile_name_provider()})",
            f"  mode:                   {cfg.mode}",
            f"  data_dir:               {data_dir} (isolated plugin-data)",
            f"  native_schedule_cards:  {'detected (PR #158289)' if native_cards else 'not present (using plugin approval fallback)'}",
            f"  radar_vaults_readonly:  {', '.join(vaults) if vaults else 'none'}",
            f"  scan_api_sessions:      {'on (read-only)' if cfg.background_radar.scan_api_sessions else 'off'}",
            f"  inbox_auto_ttl:         {ttl_label}",
            f"  adaptive_silence:       {'on' if cfg.background_radar.adaptive_silence else 'off'} (unanswered_pushes={unanswered})",
            f"  telegram_inline_buttons:{' on' if cfg.background_radar.telegram_inline_buttons else ' off'} (bridge={'connected' if self._telegram_buttons_connected() else 'standby'})",
            f"  notify_via_gateway:     {'on' if cfg.background_radar.notify_via_gateway else 'off'} (channel={cfg.background_radar.notify_channel}, target={target_desc}, max={cfg.background_radar.max_pushes_per_day}/day)",
            f"  desktop_on_chat_nudge:  {'on' if cfg.background_radar.desktop_nudge_on_chat else 'off'} (active_desktop_session={'yes' if desktop_sid else 'none'})",
            f"  overnight_catchup:      {'on' if cfg.background_radar.overnight_catchup else 'off'} (cross-device one-shot silent background awareness)",
            f"  gateway_injection:      {gw_perm}",
            f"  api_server_surface:     passive by design (zero cards/nudges on voice/API surfaces)",
            f"  no_agent_cron_coverage: awaiting upstream Step 6 hooks (#57971 / #74546); agent-backed cron runs covered",
            f"  foreign_files_mutated:  none (SOUL.md, MEMORY.md, cron/jobs.json untouched)",
        ]
        return "\n".join(lines)

    def run_teardown(self, *, purge: bool = False) -> str:
        """Reset runtime state and optionally purge ``plugin-data/hermes-lookout/``.

        Never modifies ``cron/jobs.json``, ``SOUL.md``, ``MEMORY.md``, or foreign config keys.
        """
        created_jobs: list[dict[str, Any]] = []
        try:
            if self._store.db_path.is_file():
                created_jobs = self._store.list_created_jobs()
        except Exception:
            created_jobs = []

        if purge:
            # R15: Stop background workers/radar BEFORE purging, then permanently seal the store
            # so no blocked background flusher can reopen ledger.db or recreate the deleted dir.
            if self._on_shutdown_runtime is not None:
                try:
                    self._on_shutdown_runtime()
                except Exception:
                    pass
            elif self._radar is not None:
                try:
                    self._radar.shutdown()
                except Exception:
                    pass
            self._on_clear_runtime()
            self._store.close()
        else:
            self._on_clear_runtime()
            self._store.close()

        lines = [f"Teardown for profile `{self._profile_name_provider()}`:"]
        if created_jobs:
            lines.append(
                f"- Note: {len(created_jobs)} user-approved cron job(s) were logged during runtime "
                "(cron/jobs.json stays untouched; remove manually via `hermes cron remove <id>` if desired):"
            )
            for j in created_jobs:
                lines.append(f"  - {j['job_id']} | {j['name']} ({j['schedule']})")
        else:
            lines.append("- No user-created cron jobs recorded during runtime.")

        if purge:
            removed = self._store.purge_data_dir()
            self._store.shutdown()
            if removed:
                lines.append("- Isolated data directory `plugin-data/hermes-lookout/` deleted completely.")
            else:
                lines.append("- Data directory `plugin-data/hermes-lookout/` was already absent.")
        else:
            lines.append(
                "- Data directory kept (pass `--purge` to delete `plugin-data/hermes-lookout/` completely)."
            )

        lines.append(
            "- Next steps for zero-residue removal: "
            "`hermes plugins disable hermes-lookout` or `hermes plugins remove hermes-lookout`."
        )
        return "\n".join(lines)

    def _format_help(self) -> str:
        return "\n".join([
            "**`/lookout` Commands:**",
            "- `/lookout status` — current status, counters & active settings",
            "- `/lookout mode <off|shadow|suggest|full>` — switch operating mode",
            "- `/lookout inbox [list|accept <id>|snooze <id> <2h|tomorrow>|dismiss <id>|decline <id>|ttl <days|off>|clear]` — manage radar proposals",
            "- `/lookout quiet [HH:MM-HH:MM|off]` — view or change quiet hours live",
            "- `/lookout scan` — run a read-only radar scan immediately",
            "- `/lookout radar <on|off>` — toggle periodic idle radar scanner",
            "- `/lookout notify <on|off|test|channel|limit|desktop|adaptive|buttons>` — configure proactive notifications",
            "- `/lookout car <on|off>` — toggle read-only scanning of API/voice sessions",
            "- `/lookout funnel [list|add <profile>|remove <profile>|clear]` — read-only multi-profile triage funnel",
            "- `/lookout declines [list|forget <id>|clear]` — inspect or clear remembered declines",
            "- `/lookout repeats [list|reset [job_id]]` — inspect or reset cron repeat streaks",
            "- `/lookout budget [reset]` — view or reset daily delivery budget & held updates",
            "- `/lookout audit [N]` — show recent shadow/audit log entries",
            "- `/lookout doctor` — run diagnostics & inspect active seams",
        ])

    # ── CLI subcommand (hermes lookout ...) ─────────────────────────────

    def setup_cli(self, parser: argparse.ArgumentParser) -> None:
        sub = parser.add_subparsers(dest="proactive_cmd")
        sub.add_parser("status", help="Show current hermes-lookout status")
        sub.add_parser("doctor", help="Check active seams, isolation, and configuration")
        p_inbox = sub.add_parser("inbox", help="Manage read-only background radar proposals (list | accept | snooze | dismiss | decline | ttl | clear)")
        p_inbox.add_argument("args", nargs="*")
        p_quiet = sub.add_parser("quiet", help="Show or update quiet hours (HH:MM-HH:MM | off)")
        p_quiet.add_argument("args", nargs="*")
        sub.add_parser("scan", help="Run a read-only background radar scan immediately")
        p_radar = sub.add_parser("radar", help="Toggle periodic read-only idle scanner (on | off)")
        p_radar.add_argument("state", choices=["on", "off"])
        p_notify = sub.add_parser("notify", help="Control active notifications (on | off | test | channel | limit | desktop | adaptive | buttons)")
        p_notify.add_argument("args", nargs="+")
        p_car = sub.add_parser("car", help="Toggle read-only radar scanning of API/voice sessions (on | off)")
        p_car.add_argument("state", choices=["on", "off"])
        p_funnel = sub.add_parser("funnel", help="Manage read-only multi-profile triage funnel (list | add | remove | clear)")
        p_funnel.add_argument("args", nargs="*")
        p_audit = sub.add_parser("audit", help="Show recent shadow/audit log entries")
        p_audit.add_argument("--limit", type=int, default=20, help="Number of entries to show")
        p_mode = sub.add_parser("mode", help="Switch operating mode (off | shadow | suggest | full)")
        p_mode.add_argument("value", choices=sorted(VALID_MODES))
        p_td = sub.add_parser("teardown", help="Cleanly reset runtime state and optionally purge plugin data")
        p_td.add_argument(
            "--purge",
            action="store_true",
            help="Delete <HERMES_HOME>/plugin-data/hermes-lookout/ completely",
        )

    def handle_cli(self, args: argparse.Namespace) -> int:
        cmd = getattr(args, "proactive_cmd", None) or "status"
        if cmd == "status":
            print(self.format_status())
            return 0
        if cmd == "doctor":
            print(self.format_doctor())
            return 0
        if cmd == "inbox":
            print(self._handle_inbox([str(a) for a in getattr(args, "args", [])]))
            return 0
        if cmd == "quiet":
            print(self._handle_quiet([str(a) for a in getattr(args, "args", [])]))
            return 0
        if cmd == "scan":
            print(self.run_scan_command())
            return 0
        if cmd == "radar":
            print(self._handle_radar_toggle([str(args.state)]))
            return 0
        if cmd == "notify":
            print(self._handle_notify([str(a) for a in getattr(args, "args", [])]))
            return 0
        if cmd == "car":
            print(self._handle_car_toggle([str(args.state)]))
            return 0
        if cmd == "funnel":
            print(self._handle_funnel([str(a) for a in getattr(args, "args", [])]))
            return 0
        if cmd == "audit":
            print(self.format_audit(limit=int(getattr(args, "limit", 20))))
            return 0
        if cmd == "mode":
            print(self._switch_mode(str(args.value)))
            return 0
        if cmd == "teardown":
            print(self.run_teardown(purge=bool(getattr(args, "purge", False))))
            return 0
        print(self._format_help())
        return 0
