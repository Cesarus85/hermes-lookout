"""Modul 4: In-session slash command (/proactive) and CLI subcommand (hermes proactive),
including clean zero-residue teardown.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Callable, Optional

from .config import VALID_MODES, ProactiveConfig
from .conversation_guard import detect_native_schedule_cards
from .store import ProactiveStore, format_timestamp, local_day_start_timestamp


class ProactiveController:
    """Handles ``/proactive`` slash commands and ``hermes proactive`` CLI subcommands."""

    def __init__(
        self,
        *,
        store: ProactiveStore,
        get_config: Callable[[], ProactiveConfig],
        set_mode: Callable[[str], None],
        profile_name_provider: Callable[[], str],
        on_clear_runtime: Callable[[], None],
        native_cards_detector: Callable[[], bool] = detect_native_schedule_cards,
    ) -> None:
        self._store = store
        self._get_config = get_config
        self._set_mode = set_mode
        self._profile_name_provider = profile_name_provider
        self._on_clear_runtime = on_clear_runtime
        self._native_cards_detector = native_cards_detector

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
        return "Nutzung: `/proactive declines [list | forget <id> | clear]`"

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
        return "Nutzung: `/proactive repeats [list | reset [job_id]]`"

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

    # ── Status / Audit / Doctor / Teardown ────────────────────────────────

    def format_status(self) -> str:
        cfg = self._get_config()
        stats = self._store.summary_stats(local_day_start_timestamp())
        qh = cfg.delivery_gate.quiet_hours.raw if cfg.delivery_gate.quiet_hours else "aus"
        return "\n".join([
            f"**hermes-proactive** (Profil `{self._profile_name_provider()}`)",
            f"- Modus: `{cfg.mode}`",
            f"- Gesprächs-Guard: `{'an' if cfg.conversation_guard.enabled else 'aus'}` "
            f"(Guidance={cfg.conversation_guard.inject_guidance}, "
            f"PhantomGuard={cfg.conversation_guard.phantom_claim_guard})",
            f"- Delivery-Gate (Agent-Cron): `{'an' if cfg.delivery_gate.enabled else 'aus'}` "
            f"(Cap={cfg.delivery_gate.daily_cap_per_target}/Tag, Quiet={qh}, Repeat={cfg.delivery_gate.repeat_threshold}×)",
            f"- Background-Radar (v0.2): `{'reserviert/aus' if not cfg.background_radar.enabled else 'reserviert (v0.2)'}`",
            f"- Gemerkte Ablehnungen: `{stats['active_declines']}` | Zurückgestellt: `{stats['held_deliveries']}` "
            f"| Repeat-Streaks (≥2): `{stats['active_repeat_streaks']}`",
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
        lines = [
            f"hermes-proactive doctor (Profil: {self._profile_name_provider()})",
            f"  mode:                   {cfg.mode}",
            f"  data_dir:               {data_dir} (isolated plugin-data)",
            f"  native_schedule_cards:  {'detected (PR #158289)' if native_cards else 'not present (using plugin approval fallback)'}",
            f"  api_server_surface:     passive by design",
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
            "**`/proactive` Befehle:**",
            "- `/proactive status` — aktueller Status & Zähler",
            "- `/proactive mode <off|shadow|suggest|full>` — Modus umschalten",
            "- `/proactive declines [list|forget <id>|clear]` — gemerkte Ablehnungen",
            "- `/proactive repeats [list|reset [job_id]]` — Cron Repeat-Streaks",
            "- `/proactive budget [reset]` — Tagesbudget & zurückgestellte Updates",
            "- `/proactive audit [N]` — letzte Shadow-Einträge",
            "- `/proactive doctor` — Diagnose & Core-Seams",
        ])

    # ── CLI subcommand (hermes proactive ...) ─────────────────────────────

    def setup_cli(self, parser: argparse.ArgumentParser) -> None:
        sub = parser.add_subparsers(dest="proactive_cmd")
        sub.add_parser("status", help="Show current hermes-proactive status")
        sub.add_parser("doctor", help="Check active seams, isolation, and configuration")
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
