"""Modul 4: In-session slash command (/proactive) and CLI subcommand (hermes proactive),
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
from .normalize import fingerprint_text, normalize_text
from .store import ProactiveStore, format_timestamp, local_day_start_timestamp


_DURATION_RE = re.compile(r"^(\d+)(m|min|h|std|d|t)$", re.IGNORECASE)
_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_snooze_until(spec: str, now_dt: datetime) -> Optional[datetime]:
    """Parse a human-friendly snooze duration or keyword into a future local datetime.

    Supported formats: ``30m``, ``2h``, ``1d``, ``abend``/``evening``, ``nachmittag``/``afternoon``,
    ``morgen``/``tomorrow``, ``woche``/``week``, or ``HH:MM``.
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
    if raw in {"abend", "heuteabend", "evening"}:
        target = now_dt.replace(hour=18, minute=0, second=0, microsecond=0)
        if target <= now_dt:
            target = target + timedelta(days=1)
        return target
    if raw in {"nachmittag", "afternoon"}:
        target = now_dt.replace(hour=14, minute=0, second=0, microsecond=0)
        if target <= now_dt:
            target = target + timedelta(days=1)
        return target
    if raw in {"morgen", "tomorrow"}:
        return (now_dt + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    if raw in {"woche", "week"}:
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
    """Handles ``/proact`` slash commands and ``hermes proactive`` CLI subcommands."""

    def __init__(
        self,
        *,
        store: ProactiveStore,
        get_config: Callable[[], ProactiveConfig],
        set_mode: Callable[[str], None],
        profile_name_provider: Callable[[], str],
        on_clear_runtime: Callable[[], None],
        radar: Optional[BackgroundRadar] = None,
        set_radar_enabled: Optional[Callable[[bool], None]] = None,
        set_notify_enabled: Optional[Callable[[bool], None]] = None,
        set_notify_channel: Optional[Callable[[str], None]] = None,
        set_notify_limit: Optional[Callable[[int], None]] = None,
        set_quiet_hours: Optional[Callable[[str], None]] = None,
        set_proposal_expire_days: Optional[Callable[[int], None]] = None,
        set_desktop_nudge: Optional[Callable[[bool], None]] = None,
        set_car_scan: Optional[Callable[[bool], None]] = None,
        set_aggregate_profiles: Optional[Callable[[list[str]], None]] = None,
        gateway_injection_allowed: Optional[Callable[[], bool]] = None,
        native_cards_detector: Callable[[], bool] = detect_native_schedule_cards,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._store = store
        self._get_config = get_config
        self._set_mode = set_mode
        self._profile_name_provider = profile_name_provider
        self._on_clear_runtime = on_clear_runtime
        self._radar = radar
        self._set_radar_enabled = set_radar_enabled
        self._set_notify_enabled = set_notify_enabled
        self._set_notify_channel = set_notify_channel
        self._set_notify_limit = set_notify_limit
        self._set_quiet_hours = set_quiet_hours
        self._set_proposal_expire_days = set_proposal_expire_days
        self._set_desktop_nudge = set_desktop_nudge
        self._set_car_scan = set_car_scan
        self._set_aggregate_profiles = set_aggregate_profiles
        self._gateway_injection_allowed = gateway_injection_allowed or (lambda: False)
        self._native_cards_detector = native_cards_detector
        self._now_provider = now_provider or (lambda: datetime.now().astimezone())

    # ── Slash command (/proactive) ────────────────────────────────────────

    def handle_slash(self, raw_args: str = "", **_kwargs: Any) -> str:
        tokens = [t for t in (raw_args or "").strip().split() if t]
        sub = tokens[0].lower() if tokens else "status"

        if sub == "status":
            return self.format_status()

        if sub in {"off", "shadow", "suggest", "full"}:
            return self._switch_mode(sub)

        if sub == "mode":
            if len(tokens) < 2:
                return f"Aktueller Modus: `{self._get_config().mode}` (erlaubt: `off | shadow | suggest | full`)"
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
            return self._handle_inbox(tokens[1:])

        if sub == "scan":
            return self.run_scan_command()

        if sub == "radar":
            return self._handle_radar_toggle(tokens[1:])

        if sub == "notify":
            return self._handle_notify(tokens[1:])

        if sub == "car":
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
            return f"Unbekannter Modus `{new_mode}`. Erlaubt: `off`, `shadow`, `suggest`, `full`."
        self._set_mode(new_mode)
        if new_mode == "off":
            self._on_clear_runtime()
            return (
                "hermes-proactive ist jetzt im Modus **`off`** (alle Hooks inaktiv, Profil unberührt). "
                "Für vollständiges Entfernen: `hermes proactive teardown --purge` + `hermes plugins remove hermes-proactive`."
            )
        return f"hermes-proactive Modus für Profil `{self._profile_name_provider()}` gesetzt auf: **`{new_mode}`**."

    def _handle_declines(self, args: list[str]) -> str:
        if not args or args[0].lower() == "list":
            rows = self._store.list_declines()
            if not rows:
                return "Keine aktiven gemerkten Ablehnungen."
            lines = ["**Gemerkte Ablehnungen:**"]
            for r in rows:
                lines.append(
                    f"- `#{r['id']}` ({format_timestamp(int(r['created_at']))}, "
                    f"bis {format_timestamp(int(r['expires_at']))}): {r['summary']}"
                )
            return "\n".join(lines)
        action = args[0].lower()
        if action == "forget" and len(args) >= 2 and args[1].isdigit():
            removed = self._store.forget_decline(int(args[1]))
            return f"Ablehnung `#{args[1]}` entfernt." if removed else f"Ablehnung `#{args[1]}` nicht gefunden."
        if action == "clear":
            count = self._store.clear_declines()
            return f"{count} gemerkte Ablehnung(en) gelöscht."
        return "Nutzung: `/proact declines [list | forget <id> | clear]`"

    def _handle_repeats(self, args: list[str]) -> str:
        if not args or args[0].lower() == "list":
            rows = self._store.list_repeat_streaks()
            if not rows:
                return "Keine gespeicherten Repeat-Streaks."
            lines = ["**Cron Repeat-Streaks:**"]
            for r in rows:
                flag = " (Hinweis gesendet)" if r["notice_sent"] else ""
                lines.append(f"- `{r['job_id']}` ({r['job_name']}): {r['streak_count']}×{flag}")
            return "\n".join(lines)
        if args[0].lower() == "reset":
            job_id = args[1] if len(args) >= 2 else None
            count = self._store.reset_repeat_streak(job_id)
            return f"Repeat-Streak zurückgesetzt ({count} Eintrag/Einträge)."
        return "Nutzung: `/proact repeats [list | reset [job_id]]`"

    def _handle_budget(self, args: list[str]) -> str:
        day_start = local_day_start_timestamp()
        if args and args[0].lower() == "reset":
            count = self._store.reset_budget_today(day_start)
            return f"Tagesbudget und geparkte Updates für heute zurückgesetzt ({count} Einträge entfernt)."
        stats = self._store.summary_stats(day_start)
        cfg = self._get_config()
        lines = [
            f"**Delivery-Budget (Profil `{self._profile_name_provider()}`):**",
            f"- Limit pro Ziel/Tag: `{cfg.delivery_gate.daily_cap_per_target}`",
            f"- Quiet Hours: `{cfg.delivery_gate.quiet_hours.raw if cfg.delivery_gate.quiet_hours else 'aus'}`",
            f"- Aktuell zurückgestellt (held): `{stats['held_deliveries']}`",
            f"- Abgelaufen (> {cfg.delivery_gate.max_hold_hours}h): `{stats['expired_deliveries']}`",
        ]
        sent = stats["sent_today_by_target"]
        if sent:
            for target, count in sorted(sent.items()):
                lines.append(f"- Gesendet heute `{target}`: `{count}/{cfg.delivery_gate.daily_cap_per_target}`")
        else:
            lines.append("- Gesendet heute: `0`")
        return "\n".join(lines)

    def _handle_quiet(self, args: list[str]) -> str:
        cfg = self._get_config().delivery_gate
        if not args:
            cur = cfg.quiet_hours.raw if cfg.quiet_hours else "aus"
            return (
                f"Aktuelle Ruhezeiten (Quiet Hours): **`{cur}`**.\n"
                "Nutzung: `/proact quiet <HH:MM-HH:MM>` (z. B. `23:00-07:00`) oder `/proact quiet off`."
            )
        if self._set_quiet_hours is None:
            return "Quiet-Hours-Konfiguration ist in dieser Laufzeitumgebung nicht verfügbar."
        raw = args[0].strip()
        if raw.lower() in {"off", "aus", "none", "disabled"}:
            self._set_quiet_hours("")
            return "Ruhezeiten (Quiet Hours) wurden **ausgeschaltet** — Meldungen werden rund um die Uhr zugestellt."
        parsed = parse_quiet_hours(raw)
        if parsed is None:
            return (
                f"Ungültiges Zeitfenster `{raw}`. Erwartet wird `HH:MM-HH:MM` (z. B. `22:00-07:30`) oder `off`."
            )
        self._set_quiet_hours(parsed.raw)
        return (
            f"Ruhezeiten (Quiet Hours) gesetzt auf **`{parsed.raw}`** "
            "(Funde in diesem Fenster werden geparkt und direkt danach zugestellt)."
        )

    def _handle_radar_toggle(self, args: list[str]) -> str:
        if not args or args[0].lower() not in {"on", "off"}:
            cfg = self._get_config().background_radar
            return (
                f"Background-Radar: `{'an' if cfg.enabled else 'aus'}` "
                f"(Quellen: `{', '.join(cfg.sources) or '-'}`, Intervall: `{cfg.interval_hours}h`). "
                "Nutzung: `/proact radar on|off` oder `/proact scan`."
            )
        if self._set_radar_enabled is None:
            return "Radar-Schalter ist in dieser Laufzeitumgebung nicht konfiguriert."
        enabled = args[0].lower() == "on"
        self._set_radar_enabled(enabled)
        return (
            f"Background-Radar (read-only Idle-Scanner) für Profil `{self._profile_name_provider()}` "
            f"ist jetzt **`{'an' if enabled else 'aus'}`**."
        )

    def _handle_car_toggle(self, args: list[str]) -> str:
        cfg = self._get_config().background_radar
        if not args or args[0].lower() not in {"on", "off"}:
            return (
                f"Auto/API-Sessions (`ares-car`) im Background-Radar: `{'an' if cfg.scan_api_sessions else 'aus'}`.\n"
                "CarPlay bleibt im Auto immer 100 % passiv (keine Cards/Unterbrechungen); bei `an` liest nur "
                "der Read-Only-Radar laut gedachte Punkte mit und meldet sie später ruhig in Telegram/Desktop.\n"
                "Nutzung: `/proact car on|off`"
            )
        if self._set_car_scan is None:
            return "Car-Scan-Schalter ist in dieser Laufzeitumgebung nicht konfiguriert."
        enabled = args[0].lower() == "on"
        self._set_car_scan(enabled)
        return (
            f"Read-Only Radar-Scan für Auto/API-Sessions (`ares-car`) ist jetzt **`{'an' if enabled else 'aus'}`** "
            "(CarPlay selbst bleibt weiter komplett unberührt)."
        )

    def _handle_funnel(self, args: list[str]) -> str:
        cfg = self._get_config().background_radar
        current = list(cfg.aggregate_profiles)
        if not args or args[0].lower() == "list":
            if not current:
                return (
                    "Kein Multi-Profil-Trichter aktiv (es wird nur dieses Profil gescannt).\n"
                    "Nutzung: `/proact funnel add <profil>` | `remove <profil>` | `clear` "
                    "(z. B. `/proact funnel add jarvis` — streng read-only, keine Schreibzugriffe auf andere Profile)."
                )
            lines = [f"**Multi-Profil-Trichter (read-only → Profil `{self._profile_name_provider()}`):**"]
            for peer in current:
                found = self._radar.resolve_peer_ledger_path(peer) if self._radar else None
                status = "verbunden (`ledger.db` gefunden)" if found else "noch keine `ledger.db` vorhanden"
                lines.append(f"- `{peer}` — {status}")
            return "\n".join(lines)

        action = args[0].lower()
        if self._set_aggregate_profiles is None:
            return "Multi-Profil-Trichter-Konfiguration ist in dieser Laufzeit nicht verfügbar."

        if action == "clear":
            self._set_aggregate_profiles([])
            return "Multi-Profil-Trichter geleert (nur noch dieses Profil wird gescannt)."

        if action == "add" and len(args) >= 2:
            peer = args[1].strip()
            if not peer or ".." in peer or peer == self._profile_name_provider():
                return f"Ungültiger Profilname `{peer}` (darf nicht `..` enthalten oder dieses eigene Profil sein)."
            if peer not in current:
                current.append(peer)
                self._set_aggregate_profiles(current)
            return (
                f"Profil **`{peer}`** zum Read-Only-Trichter hinzugefügt "
                f"(aktiv: `{', '.join(current)}`). Tipp: Auf `{peer}` einfach `notify` aus lassen, "
                f"dann meldet zentral nur `{self._profile_name_provider()}`."
            )

        if action == "remove" and len(args) >= 2:
            peer = args[1].strip()
            if peer not in current:
                return f"Profil `{peer}` war nicht im Trichter."
            updated = [p for p in current if p != peer]
            self._set_aggregate_profiles(updated)
            return f"Profil **`{peer}`** aus dem Trichter entfernt."

        return "Nutzung: `/proact funnel [list | add <profil> | remove <profil> | clear]`"

    def _handle_notify(self, args: list[str]) -> str:
        cfg = self._get_config().background_radar
        sub = args[0].lower() if args else ""
        if sub == "test":
            if self._radar is None:
                return "Background-Radar ist nicht initialisiert."
            _ok, msg = self._radar.send_test_notification()
            return msg
        if sub == "channel":
            if len(args) < 2 or args[1].lower() not in VALID_NOTIFY_CHANNELS:
                return (
                    f"Aktueller Notify-Kanal: `{cfg.notify_channel}` "
                    "(erlaubt: `auto | telegram | desktop | both`)."
                )
            if self._set_notify_channel is None:
                return "Notify-Kanal-Schalter ist nicht konfiguriert."
            val = args[1].lower()
            self._set_notify_channel(val)
            return f"Radar-Benachrichtigungskanal gesetzt auf: **`{val}`**."
        if sub == "limit":
            if len(args) < 2 or not args[1].isdigit():
                cur_label = "unbegrenzt" if cfg.max_pushes_per_day == 0 else f"{cfg.max_pushes_per_day}/Tag"
                return (
                    f"Aktuelles Radar-Push-Limit: `{cur_label}` "
                    "(Nutzung: `/proact notify limit <0..100>`, wobei `0` = unbegrenzt)."
                )
            if self._set_notify_limit is None:
                return "Push-Limit-Schalter ist nicht konfiguriert."
            val = int(args[1])
            if val < 0 or val > 100:
                return "Erlaubter Bereich für Push-Limit: `0` (unbegrenzt) bis `100` pro Tag."
            self._set_notify_limit(val)
            label = "unbegrenzt" if val == 0 else f"{val}/Tag"
            return f"Radar-Push-Limit gesetzt auf: **`{label}`**."
        if sub == "desktop":
            if len(args) < 2 or args[1].lower() not in {"on", "off"}:
                return f"Desktop-App-Hinweis beim nächsten Chat: `{'an' if cfg.desktop_nudge_on_chat else 'aus'}` (Nutzung: `/proact notify desktop on|off`)."
            if self._set_desktop_nudge is None:
                return "Desktop-Nudge-Schalter ist nicht konfiguriert."
            enabled = args[1].lower() == "on"
            self._set_desktop_nudge(enabled)
            return f"Desktop-App-Hinweis für offene Radar-Funde ist jetzt **`{'an' if enabled else 'aus'}`**."
        if sub not in {"on", "off"}:
            target = self._radar.resolve_notify_target() if self._radar else None
            target_str = f"{target['platform']}" if target else "nicht erkannt"
            perm = "erlaubt" if self._gateway_injection_allowed() else "noch nicht freigegeben"
            limit_label = "unbegrenzt" if cfg.max_pushes_per_day == 0 else f"{cfg.max_pushes_per_day}/Tag"
            return (
                f"Aktive Radar-Benachrichtigungen: `{'an' if cfg.notify_via_gateway else 'aus'}` "
                f"(Kanal: `{cfg.notify_channel}`, Home-Channel: `{target_str}`, "
                f"Desktop-Hinweis: `{'an' if cfg.desktop_nudge_on_chat else 'aus'}`, "
                f"Limit: `{limit_label}`, Gateway-Recht: `{perm}`).\n"
                "Nutzung: `/proact notify on | off | test | channel <auto|telegram|desktop|both> | limit <0..100> | desktop <on|off>`"
            )
        if self._set_notify_enabled is None:
            return "Notify-Schalter ist in dieser Laufzeitumgebung nicht konfiguriert."
        enabled = sub == "on"
        self._set_notify_enabled(enabled)
        if not enabled:
            return f"Aktive Radar-Benachrichtigungen für Profil `{self._profile_name_provider()}` sind jetzt **`aus`** (Funde bleiben still in `/proact inbox`)."
        if not self._gateway_injection_allowed():
            return (
                f"Aktive Radar-Benachrichtigungen sind jetzt **`an`** — damit Hermes proaktiv in deinen Chat schreiben darf, "
                "muss einmalig in `config.yaml` unter `plugins.entries.hermes-proactive` das Recht "
                "`allow_gateway_injection: true` gesetzt sein."
            )
        return (
            f"Aktive Radar-Benachrichtigungen für Profil `{self._profile_name_provider()}` sind jetzt **`an`** "
            f"(Kanal: `{cfg.notify_channel}`, max. `{cfg.max_pushes_per_day}/Tag`, außerhalb der Ruhezeiten). "
            "Teste optional mit `/proact notify test`."
        )

    def _handle_inbox(self, args: list[str]) -> str:
        if not args or args[0].lower() == "list":
            return self.format_inbox()
        action = args[0].lower()
        if action == "clear":
            count = self._store.clear_open_proposals()
            return f"{count} offene(r) Inbox-Vorschlag/Vorschläge geleert (gemerkte Ablehnungen bleiben erhalten)."
        if action == "ttl":
            cfg_days = int(self._get_config().background_radar.proposal_expire_days)
            if len(args) < 2:
                cur = "aus" if cfg_days <= 0 else f"{cfg_days} Tage"
                return (
                    f"Automatischer Inbox-Ablauf (TTL): **`{cur}`** "
                    "(Nutzung: `/proact inbox ttl <1..365>` oder `/proact inbox ttl off`)."
                )
            if self._set_proposal_expire_days is None:
                return "Inbox-TTL-Konfiguration ist in dieser Laufzeitumgebung nicht verfügbar."
            raw = args[1].strip().lower()
            if raw in {"off", "aus", "0", "none"}:
                self._set_proposal_expire_days(0)
                return "Automatischer Inbox-Ablauf (TTL) wurde **ausgeschaltet**."
            if not raw.isdigit() or not (1 <= int(raw) <= 365):
                return "Bitte gib eine Zahl zwischen `1` und `365` Tagen an (oder `off`)."
            days = int(raw)
            self._set_proposal_expire_days(days)
            expired_now = self._store.expire_stale_proposals(
                max_age_days=days,
                now_ts=int(self._now_provider().timestamp()),
            )
            extra = f" ({expired_now} abgelaufene(r) Eintrag/Einträge direkt bereinigt)" if expired_now else ""
            return f"Automatischer Inbox-Ablauf (TTL) gesetzt auf **`{days} Tage`**{extra}."
        if action == "snooze":
            if len(args) < 3 or not args[1].isdigit():
                return (
                    "Nutzung: `/proact inbox snooze <id> <30m|2h|1d|abend|morgen|HH:MM>` "
                    "(z. B. `/proact inbox snooze 12 2h` oder `/proact inbox snooze 12 morgen`)."
                )
            pid = int(args[1])
            now_dt = self._now_provider()
            until_dt = parse_snooze_until(args[2], now_dt)
            if until_dt is None:
                return (
                    f"Ungültige Snooze-Angabe `{args[2]}`. "
                    "Erlaubt: `30m`, `2h`, `1d`, `abend`, `nachmittag`, `morgen`, `woche` oder `HH:MM`."
                )
            until_ts = int(until_dt.timestamp())
            updated = self._store.snooze_proposal(pid, until_ts=until_ts, now_ts=int(now_dt.timestamp()))
            if updated is None:
                return f"Offener Vorschlag `#{pid}` nicht gefunden."
            return (
                f"Vorschlag `#{pid}` (**{updated['title']}**) bis **{format_timestamp(until_ts)}** verschoben — "
                "wird danach automatisch wieder gemeldet."
            )
        if action in {"accept", "dismiss", "decline"} and len(args) >= 2 and args[1].isdigit():
            pid = int(args[1])
            state_map = {"accept": "accepted", "dismiss": "dismissed", "decline": "declined"}
            updated = self._store.set_proposal_state(pid, state_map[action])
            if updated is None:
                return f"Vorschlag `#{pid}` nicht gefunden."
            if action == "decline":
                cfg = self._get_config()
                self._store.record_decline(
                    fingerprint=updated["fingerprint"],
                    target_key="*",
                    schedule_norm="",
                    prompt_norm=normalize_text(f"{updated['title']} {updated['reason']}", strip_numbers=True),
                    summary=updated["title"],
                    expire_days=cfg.conversation_guard.decline_expire_days,
                    reason="inbox_declined",
                )
                return f"Vorschlag `#{pid}` dauerhaft abgelehnt und in `/proact declines` gemerkt."
            if action == "dismiss":
                return f"Vorschlag `#{pid}` ausgeblendet."
            return (
                f"Vorschlag `#{pid}` als angenommen markiert: **{updated['title']}**\n"
                f"Empfohlener nächster Schritt: {updated['suggested_action']}"
            )
        return "Nutzung: `/proact inbox [list | accept <id> | snooze <id> <2h|morgen> | dismiss <id> | decline <id> | ttl <tage|off> | clear]`"

    def format_inbox(self) -> str:
        now_ts = int(self._now_provider().timestamp())
        ttl_days = int(self._get_config().background_radar.proposal_expire_days)
        if ttl_days > 0:
            self._store.expire_stale_proposals(max_age_days=ttl_days, now_ts=now_ts)
        items = self._store.list_proposals(state="open", limit=20)
        if not items:
            return "Keine offenen Vorschläge in der Inbox. Starte bei Bedarf einen Read-Only-Scan mit `/proact scan`."
        lines = [f"**Proactive Inbox ({len(items)} offen):**"]
        for it in items:
            ts = format_timestamp(int(it["created_at"]))
            snooze_ts = it.get("snooze_until")
            snooze_tag = (
                f" *(gesnoozed bis {format_timestamp(int(snooze_ts))})*"
                if snooze_ts and int(snooze_ts) > now_ts
                else ""
            )
            lines.append(
                f"- `#{it['id']}` [{it['source']}, {ts}] **{it['title']}**{snooze_tag}\n"
                f"  - *Warum:* {it['reason']}\n"
                f"  - *Vorschlag:* {it['suggested_action']}"
            )
        lines.append(
            "Aktionen: `/proact inbox accept <id>` | `snooze <id> <30m|2h|1d|abend|morgen>` | `dismiss <id>` | `decline <id>`"
        )
        return "\n".join(lines)

    def run_scan_command(self) -> str:
        if self._radar is None:
            return "Background-Radar ist nicht initialisiert."
        report = self._radar.run_scan(force=True)
        cleanup_parts: list[str] = []
        if report.resolved_count:
            cleanup_parts.append(f"Auto-erledigt: `{report.resolved_count}`")
        if report.expired_count:
            cleanup_parts.append(f"Abgelaufen (TTL): `{report.expired_count}`")
        cleanup_suffix = (" | " + " | ".join(cleanup_parts)) if cleanup_parts else ""
        lines = [
            f"**Read-Only Radar-Scan abgeschlossen** (Quellen: `{', '.join(report.scanned_sources) or 'keine'}`)",
            f"- Neue Vorschläge: `{len(report.created_ids)}` | Übersprungen (Duplikat): `{report.skipped_duplicates}` "
            f"| Übersprungen (Declined): `{report.skipped_declined}`{cleanup_suffix}",
        ]
        if report.errors:
            lines.append("- Hinweise: " + "; ".join(report.errors))
        if report.created_ids:
            lines.append("")
            lines.append(self.format_inbox())
        return "\n".join(lines)

    # ── Status / Audit / Doctor / Teardown ────────────────────────────────

    def format_status(self) -> str:
        cfg = self._get_config()
        stats = self._store.summary_stats(local_day_start_timestamp())
        qh = cfg.delivery_gate.quiet_hours.raw if cfg.delivery_gate.quiet_hours else "aus"
        radar_sources = ", ".join(cfg.background_radar.sources) or "-"
        funnel_part = (
            f", Trichter=[{', '.join(cfg.background_radar.aggregate_profiles)}]"
            if cfg.background_radar.aggregate_profiles
            else ""
        )
        return "\n".join([
            f"**hermes-proactive** (Profil `{self._profile_name_provider()}`)",
            f"- Modus: `{cfg.mode}`",
            f"- Gesprächs-Guard: `{'an' if cfg.conversation_guard.enabled else 'aus'}` "
            f"(Guidance={cfg.conversation_guard.inject_guidance}, "
            f"PhantomGuard={cfg.conversation_guard.phantom_claim_guard})",
            f"- Delivery-Gate (Agent-Cron): `{'an' if cfg.delivery_gate.enabled else 'aus'}` "
            f"(Cap={cfg.delivery_gate.daily_cap_per_target}/Tag, Quiet={qh}, Repeat={cfg.delivery_gate.repeat_threshold}×)",
            f"- Background-Radar (read-only): `{'an' if cfg.background_radar.enabled else 'aus'}` "
            f"(Quellen={radar_sources}{funnel_part}, Auto/API={'an' if cfg.background_radar.scan_api_sessions else 'aus'}, "
            f"Intervall={cfg.background_radar.interval_hours}h, "
            f"Inbox-TTL={'aus' if cfg.background_radar.proposal_expire_days <= 0 else f'{cfg.background_radar.proposal_expire_days}d'}, "
            f"Aktiv-Push={'an' if cfg.background_radar.notify_via_gateway else 'aus'}/{cfg.background_radar.notify_channel}, "
            f"Desktop-Hinweis={'an' if cfg.background_radar.desktop_nudge_on_chat else 'aus'})",
            f"- Inbox offen: `{stats['open_proposals']}` | Gemerkte Ablehnungen: `{stats['active_declines']}` "
            f"| Zurückgestellt: `{stats['held_deliveries']}` | Repeat-Streaks (≥2): `{stats['active_repeat_streaks']}`",
            f"- Auditierte Nutzer-Jobs: `{stats['tracked_created_jobs']}`",
        ])

    def format_audit(self, *, limit: int = 15) -> str:
        events = self._store.list_shadow_events(limit=limit)
        if not events:
            return "Noch keine Shadow-/Audit-Einträge vorhanden."
        lines = [f"**Letzte {len(events)} Shadow-/Audit-Einträge:**"]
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
        gw_perm = "allowed" if self._gateway_injection_allowed() else "not granted (set allow_gateway_injection: true)"
        desktop_sid = self._radar.active_desktop_session_id() if self._radar else None
        lines = [
            f"hermes-proactive doctor (Profil: {self._profile_name_provider()})",
            f"  mode:                   {cfg.mode}",
            f"  data_dir:               {data_dir} (isolated plugin-data)",
            f"  native_schedule_cards:  {'detected (PR #158289)' if native_cards else 'not present (using plugin approval fallback)'}",
            f"  radar_vaults_readonly:  {', '.join(vaults) if vaults else 'none'}",
            f"  scan_api_sessions:      {'on (ares-car read-only)' if cfg.background_radar.scan_api_sessions else 'off'}",
            f"  notify_via_gateway:     {'on' if cfg.background_radar.notify_via_gateway else 'off'} (channel={cfg.background_radar.notify_channel}, target={target_desc}, max={cfg.background_radar.max_pushes_per_day}/day)",
            f"  desktop_on_chat_nudge:  {'on' if cfg.background_radar.desktop_nudge_on_chat else 'off'} (active_desktop_session={'yes' if desktop_sid else 'none'})",
            f"  gateway_injection:      {gw_perm}",
            f"  api_server_surface:     passive by design (zero cards/nudges in CarPlay)",
            f"  no_agent_cron_coverage: awaiting upstream Step 6 hooks (#57971 / #74546); agent-backed cron runs covered",
            f"  foreign_files_mutated:  none (SOUL.md, MEMORY.md, cron/jobs.json untouched)",
        ]
        return "\n".join(lines)

    def run_teardown(self, *, purge: bool = False) -> str:
        """Reset runtime state and optionally purge ``plugin-data/hermes-proactive/``.

        Never modifies ``cron/jobs.json``, ``SOUL.md``, ``MEMORY.md``, or foreign config keys.
        """
        created_jobs: list[dict[str, Any]] = []
        try:
            if self._store.db_path.is_file():
                created_jobs = self._store.list_created_jobs()
        except Exception:
            created_jobs = []

        self._on_clear_runtime()
        self._store.close()

        lines = [f"Teardown für Profil `{self._profile_name_provider()}`:"]
        if created_jobs:
            lines.append(
                f"- Hinweis: Während der Laufzeit wurden {len(created_jobs)} nutzerbestätigte Cronjob(s) protokolliert "
                "(cron/jobs.json bleibt unangetastet; bei Bedarf manuell per `hermes cron remove <id>` entfernen):"
            )
            for j in created_jobs:
                lines.append(f"  - {j['job_id']} | {j['name']} ({j['schedule']})")
        else:
            lines.append("- Keine während der Laufzeit angelegten Cronjobs protokolliert.")

        if purge:
            removed = self._store.purge_data_dir()
            if removed:
                lines.append("- Isoliertes Datenverzeichnis `plugin-data/hermes-proactive/` vollständig gelöscht.")
            else:
                lines.append("- Datenverzeichnis `plugin-data/hermes-proactive/` war bereits nicht vorhanden.")
        else:
            lines.append(
                "- Datenverzeichnis belassen (nutze `--purge`, um `plugin-data/hermes-proactive/` restlos zu löschen)."
            )

        lines.append(
            "- Nächste Schritte für spurloses Entfernen: "
            "`hermes plugins disable hermes-proactive` oder `hermes plugins remove hermes-proactive`."
        )
        return "\n".join(lines)

    def _format_help(self) -> str:
        return "\n".join([
            "**`/proact` Befehle:**",
            "- `/proact status` — aktueller Status & Zähler",
            "- `/proact mode <off|shadow|suggest|full>` — Modus umschalten",
            "- `/proact inbox [list|accept <id>|snooze <id> <2h|morgen>|dismiss <id>|decline <id>|ttl <tage|off>]` — Radar-Vorschläge",
            "- `/proact quiet [HH:MM-HH:MM|off]` — Ruhezeiten (Quiet Hours) live anpassen",
            "- `/proact scan` — Read-Only Radar-Scan sofort ausführen",
            "- `/proact radar <on|off>` — periodischen Idle-Scanner an-/abschalten",
            "- `/proact notify <on|off|test|channel|limit|desktop>` — aktives Anstupsen (Telegram & App)",
            "- `/proact car <on|off>` — Auto/API-Sessions (`ares-car`) lesend im Radar mitscannen",
            "- `/proact funnel [list|add <profil>|remove <profil>|clear]` — Multi-Profil-Trichter (read-only)",
            "- `/proact declines [list|forget <id>|clear]` — gemerkte Ablehnungen",
            "- `/proact repeats [list|reset [job_id]]` — Cron Repeat-Streaks",
            "- `/proact budget [reset]` — Tagesbudget & zurückgestellte Updates",
            "- `/proact audit [N]` — letzte Shadow-Einträge",
            "- `/proact doctor` — Diagnose & Core-Seams",
        ])

    # ── CLI subcommand (hermes proactive ...) ─────────────────────────────

    def setup_cli(self, parser: argparse.ArgumentParser) -> None:
        sub = parser.add_subparsers(dest="proactive_cmd")
        sub.add_parser("status", help="Show current hermes-proactive status")
        sub.add_parser("doctor", help="Check active seams, isolation, and configuration")
        p_inbox = sub.add_parser("inbox", help="Manage read-only background radar proposals (list | accept | snooze | dismiss | decline | clear)")
        p_inbox.add_argument("args", nargs="*")
        p_quiet = sub.add_parser("quiet", help="Show or update quiet hours (HH:MM-HH:MM | off)")
        p_quiet.add_argument("args", nargs="*")
        sub.add_parser("scan", help="Run a read-only background radar scan immediately")
        p_radar = sub.add_parser("radar", help="Toggle periodic read-only idle scanner (on | off)")
        p_radar.add_argument("state", choices=["on", "off"])
        p_notify = sub.add_parser("notify", help="Control active notifications (on | off | test | channel | desktop)")
        p_notify.add_argument("args", nargs="+")
        p_car = sub.add_parser("car", help="Toggle read-only radar scanning of Auto/API (ares-car) sessions (on | off)")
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
            help="Delete <HERMES_HOME>/plugin-data/hermes-proactive/ completely",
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
