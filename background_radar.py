"""Module 2 (v0.3): Opt-in, code-enforced READ-ONLY background scanner with
controlled proactive gateway delivery.

Runs on Hermes's built-in plugin idle-task scheduler (``ctx.register_idle_task``)
and on demand via ``/lookout scan`` / ``hermes lookout scan``.

Hard safety boundaries:
- Strictly read-only: opens ``state.db`` with SQLite ``?mode=ro``, reads
  ``cron/jobs.json`` and Markdown vaults read-only, and blocks any MCP tool name
  containing mutating verbs.
- Never creates or edits cron jobs, never mutates ``SOUL.md`` / ``MEMORY.md`` / ``state.db`` / vaults.
- Active chat nudges require BOTH ``background_radar.notify_via_gateway: true`` AND
  Hermes's explicit ``allow_gateway_injection: true`` gate, respect quiet hours and
  ``max_pushes_per_day``, and never notify the same proposal twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from .config import DESKTOP_SURFACES, PASSIVE_SURFACES, ProactiveConfig
from .conversation_guard import _is_trusted_reminder_mutation
from .normalize import (
    fingerprint_text,
    format_preview_snippet,
    is_oneshot_job_record,
    is_sensitive_proposal,
    is_sensitive_text,
    normalize_text,
    read_cron_jobs_snapshot,
    redact_proposal_for_llm,
    strip_quoted_and_forwarded_text,
    text_similarity,
    token_overlap_score,
)
from .store import ProactiveStore, StoreClosedError, local_day_start_timestamp

# Code-enforced read-only boundary for optional MCP sources.
_MUTATING_MCP_VERB_RE = re.compile(
    r"(?:^|[_\-.:/])(send|post|create|update|delete|remove|write|patch|put|buy|pay|"
    r"book|deploy|merge|exec|execute|run|edit|set|add|cancel|close|approve|submit|"
    r"transfer|charge|publish|trigger)(?:$|[_\-.:/])",
    re.IGNORECASE,
)

# Deterministic commitment / follow-up cues in recent user chat messages (DE + EN).
_COMMITMENT_PATTERNS = (
    # German
    re.compile(
        r"\b(?:ich\s+vergesse\s+(?:immer|ständig|oft)|darf\s+ich\s+nicht\s+vergessen|"
        r"muss\s+(?:ich\s+)?(?:unbedingt\s+)?(?:bis|am|spätestens)\s+(?:montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag|\d{1,2}\.)|"
        r"noch\s+(?:zurückrufen|beantworten|einreichen|überweisen|abgeben|kündigen|verlängern)|"
        r"deadline\s+(?:am|bis|ist)|flug\s+(?:am|nach)|termin\s+(?:am|bei|beim))\b",
        re.IGNORECASE,
    ),
    # English
    re.compile(
        r"\b(?:i\s+always\s+forget|don't\s+let\s+me\s+forget|must\s+not\s+forget|"
        r"i\s+(?:need|have)\s+to\s+(?:submit|reply|call|renew|cancel|pay|send)\b[^.!?\n]{0,50}\b(?:by|before|on)\s+(?:mon|tue|wed|thu|fri|sat|sun|tomorrow|\d)|"
        r"owe\s+(?:a\s+)?reply|deadline\s+(?:is|on|by)|flight\s+(?:on|next|tomorrow))\b",
        re.IGNORECASE,
    ),
)

_OPTOUT_PATTERNS = (
    re.compile(r"\b(?:nicht\s+erinnern|keine\s+erinnerung|brauch(?:e|st)\s+(?:du\s+)?nicht|hab(?:e)?\s+ich\s+im\s+griff|schon\s+erledigt)\b", re.IGNORECASE),
    re.compile(r"\b(?:don't\s+remind|no\s+reminder|i've\s+got\s+it|already\s+(?:done|handled|renewed|paid))\b", re.IGNORECASE),
)

_THIRD_PARTY_PATTERNS = (
    re.compile(r"\b(?:mein\s+kollege|meine\s+kollegin|ein\s+freund|eine\s+freundin|my\s+colleague|a\s+friend)\b", re.IGNORECASE),
)

# First-person action/obligation cues that override _THIRD_PARTY_PATTERNS when the user
# themselves must act for someone else (e.g. picking up a friend/parent, bringing a child).
_SELF_OBLIGATION_OVERRIDE_RE = re.compile(
    r"\b(?:ich\s+(?:muss|darf|werde|soll|hole|bringe|fahre|kaufe|besorge|vorbereite|schenke)|"
    r"abholen|hinbringen|mitbringen|zum\s+(?:arzt|impfen|bahnhof|flughafen)|"
    r"geschenk\s+(?:kaufen|besorgen|vorbereiten)|"
    r"i\s+(?:need|have|must)\s+to\s+(?:pick\s+up|fetch|drop\s+off|drive|bring|prepare|buy)|"
    r"pick\s+up|fetch\s+(?:my|mum|mom|dad|a\s+friend)|drop\s+off|prepare\s+(?:a\s+)?gift)\b",
    re.IGNORECASE,
)

_ACTIVE_TASK_STATUSES = frozenset({"active", "open", "todo", "pending", "in_progress", "in-progress"})
_PREFERRED_PLATFORMS = ("telegram", "whatsapp", "signal", "slack", "discord")
_MAX_VAULT_FILES = 400


@dataclass(frozen=True)
class CandidateProposal:
    fingerprint: str
    source: str
    title: str
    reason: str
    suggested_action: str
    match_text: str
    priority: str = "normal"   # high | normal | low
    sensitive: bool = False    # R05A: propagate sensitivity across peer & local scans


def adaptive_cooldown_seconds(unanswered_pushes: int) -> int:
    """Return adaptive backoff cooldown in seconds for non-high priority pushes."""
    n = int(unanswered_pushes or 0)
    if n <= 0:
        return 0
    if n == 1:
        return 1800    # 30 min
    if n == 2:
        return 7200    # 2h
    return 14400       # 4h cap


def classify_external_priority(*, source: str, title: str, explicit_priority: Any = None) -> str:
    """Infer deterministic 0-token priority tier (``high`` | ``normal`` | ``low``)."""
    exp = str(explicit_priority or "").strip().lower()
    if exp in {"high", "normal", "low"}:
        return exp
    src = (source or "").strip().lower()
    low_title = (title or "").strip().lower()
    if src in {"mail_calendar", "source_health"}:
        return "high"
    if "vip mail:" in low_title or "vip-mail:" in low_title:
        return "high"
    if src == "calendar" and ("overlap" in low_title or "überschneidung" in low_title):
        return "high"
    return "normal"


@dataclass(frozen=True)
class ScanReport:
    scanned_sources: tuple[str, ...]
    created_ids: tuple[int, ...]
    skipped_duplicates: int
    skipped_declined: int
    pushed_count: int
    push_note: str
    errors: tuple[str, ...]
    resolved_count: int = 0
    expired_count: int = 0


@dataclass(frozen=True)
class ParsedMarkdownTask:
    path: Path
    title: str
    status: str
    due: Optional[datetime]
    has_reminder: bool
    notify: bool
    assignees: tuple[str, ...]
    date_only: bool = False
    rel_key: str = ""


class BackgroundRadar:
    """Strictly read-only background scanner producing proposals and optional gentle chat nudges."""

    def __init__(
        self,
        *,
        store: ProactiveStore,
        get_config: Callable[[], ProactiveConfig],
        hermes_home_provider: Optional[Callable[[], Path]] = None,
        call_mcp_provider: Optional[Callable[[str, str, dict[str, Any]], dict[str, Any]]] = None,
        inject_origin_provider: Optional[Callable[[str, Mapping[str, Any]], bool]] = None,
        inject_session_provider: Optional[Callable[[str, str], bool]] = None,
        post_message_provider: Optional[Callable[[str], bool]] = None,
        telegram_card_sender: Optional[Callable[[str, Sequence[Mapping[str, Any]]], bool]] = None,
        telegram_test_card_sender: Optional[Callable[[str], bool]] = None,
        origin_resolver: Optional[Callable[[ProactiveConfig], Optional[dict[str, Any]]]] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._store = store
        self._get_config = get_config
        self._hermes_home_provider = hermes_home_provider or _default_hermes_home
        self._call_mcp_provider = call_mcp_provider
        self._inject_origin_provider = inject_origin_provider
        self._inject_session_provider = inject_session_provider
        self._post_message_provider = post_message_provider
        self._telegram_card_sender = telegram_card_sender
        self._telegram_test_card_sender = telegram_test_card_sender
        self._origin_resolver = origin_resolver or resolve_home_channel_origin
        self._now_provider = now_provider or (lambda: datetime.now().astimezone())
        self._lock = threading.RLock()
        self._push_lock = threading.Lock()
        self._stopped = threading.Event()
        self._last_desktop_session_id: str = ""
        self._last_desktop_seen_mono: float = 0.0

    @property
    def is_stopped(self) -> bool:
        return self._stopped.is_set() or self._store.is_shutdown

    def shutdown(self) -> None:
        """Mark radar shut down so blocked workers outliving unload perform no late writes or pushes."""
        self._stopped.set()
        self.clear_runtime_state()

    def set_telegram_senders(
        self,
        *,
        card_sender: Optional[Callable[[str, Sequence[Mapping[str, Any]]], bool]] = None,
        test_card_sender: Optional[Callable[[str], bool]] = None,
    ) -> None:
        """Attach or detach live Telegram inline-button card senders."""
        with self._lock:
            self._telegram_card_sender = card_sender
            self._telegram_test_card_sender = test_card_sender

    def clear_runtime_state(self) -> None:
        with self._lock:
            self._last_desktop_session_id = ""
            self._last_desktop_seen_mono = 0.0

    def record_desktop_session(self, *, session_id: str = "", platform: str = "") -> None:
        """Remember the most recently active Desktop/TUI session purely in memory."""
        plat = (platform or "").strip().lower()
        sid = (session_id or "").strip()
        if not sid or plat not in DESKTOP_SURFACES:
            return
        with self._lock:
            self._last_desktop_session_id = sid
            self._last_desktop_seen_mono = time.monotonic()

    def active_desktop_session_id(self, *, max_age_seconds: float = 7200.0) -> Optional[str]:
        with self._lock:
            if not self._last_desktop_session_id:
                return None
            if (time.monotonic() - self._last_desktop_seen_mono) > max_age_seconds:
                return None
            return self._last_desktop_session_id

    def on_user_interaction(self, *, platform: str = "") -> None:
        """Reset adaptive silence backoff whenever the user actively messages on a live surface."""
        plat = (platform or "").strip().lower()
        if plat in PASSIVE_SURFACES:
            return
        try:
            self._store.reset_unanswered_pushes(now_ts=int(self._now_provider().timestamp()))
        except Exception:
            pass

    def on_pre_llm_call_desktop_nudge(
        self,
        *,
        session_id: str = "",
        user_message: str = "",
        platform: str = "",
    ) -> Optional[dict[str, str]]:
        """Surface unseen open Radar proposals once inside the Hermes Desktop/iOS/TUI app.

        Never fires on ``api_server`` (CarPlay) or ``cron`` surfaces. Always returns a
        concise ``pre_llm_call`` context note (rather than out-of-band ``post_message``)
        so the assistant writes the hint into the real session history and the user can
        immediately reply and interact with it in the next turn.
        """
        plat = (platform or "").strip().lower()
        if plat not in DESKTOP_SURFACES:
            return None
        self.record_desktop_session(session_id=session_id, platform=plat)

        cfg = self._get_config()
        rcfg = cfg.background_radar
        if not cfg.is_active or not rcfg.desktop_nudge_on_chat:
            return None
        if rcfg.notify_channel == "telegram":
            return None
        if _coerce_user_message_text(user_message).lower().startswith(("/lookout", "/proact", "/comms")):
            return None

        now_ts = int(self._now_provider().timestamp())
        self.cleanup_expired_proposals(now_ts=now_ts)
        effective_ttl = rcfg.proposal_expire_days if cfg.config_reliable else 0
        unshown = self._store.list_unshown_desktop_proposals(
            limit=rcfg.max_proposals_per_scan,
            now_ts=now_ts,
            max_age_days=effective_ttl,
        )
        if not unshown:
            return None

        ids = [int(p["id"]) for p in unshown]
        self._store.mark_proposals_desktop_shown(ids, now_ts=now_ts)
        return {"context": _format_desktop_context_nudge(unshown)}

    def on_pre_llm_call_nudge(
        self,
        *,
        session_id: str = "",
        user_message: str = "",
        platform: str = "",
    ) -> Optional[dict[str, str]]:
        """Combined one-shot ``pre_llm_call`` nudge: Desktop proposals + cross-device overnight catch-up.

        Runs on all interactive surfaces (Desktop, CLI, TUI, Telegram, WhatsApp, etc.) while
        staying strictly silent on passive surfaces (cron, api_server/CarPlay, webhooks).
        """
        plat = (platform or "").strip().lower()
        if plat in PASSIVE_SURFACES:
            return None
        msg_clean = _coerce_user_message_text(user_message)
        if not msg_clean or msg_clean.startswith("[hermes-lookout"):
            return None
        if msg_clean.lower().startswith(("/lookout", "/proact", "/comms")):
            return None

        cfg = self._get_config()
        if not cfg.is_active:
            return None

        parts: list[str] = []
        desktop_shown_count = 0
        desktop_res = self.on_pre_llm_call_desktop_nudge(
            session_id=session_id,
            user_message=user_message,
            platform=plat,
        )
        if desktop_res and desktop_res.get("context"):
            parts.append(desktop_res["context"])
            desktop_shown_count = 1

        if cfg.background_radar.overnight_catchup:
            catchup = self._build_overnight_catchup(
                cfg=cfg,
                platform=plat,
                skip_waiting_proposals=bool(desktop_shown_count),
            )
            if catchup:
                parts.append(catchup)

        if not parts:
            return None
        return {"context": "\n\n".join(parts)}

    def _build_overnight_catchup(
        self,
        *,
        cfg: ProactiveConfig,
        platform: str,
        skip_waiting_proposals: bool = False,
    ) -> Optional[str]:
        """Build a one-shot context line for silent background work finished since the last chat."""
        now_dt = self._now_provider()
        now_ts = int(now_dt.timestamp())
        tz = now_dt.tzinfo or timezone.utc

        prev_ts = self._store.record_interactive_turn(now_ts=now_ts)
        if prev_ts is None or prev_ts >= now_ts:
            return None

        held_rows = self._store.list_held_deliveries_since(prev_ts, limit=5)
        held_job_ids = {str(r.get("job_id") or "") for r in held_rows}

        seen_runs = self._store.get_catchup_seen_runs()
        jobs = read_cron_jobs_snapshot(self._hermes_home_provider())
        finished_jobs: list[tuple[int, str, str, str]] = []  # (run_ts, job_id, name, tag)
        new_seen: dict[str, int] = {}

        for job in jobs:
            if not job.get("enabled", True):
                continue
            jid = str(job.get("id") or "").strip()
            name = str(job.get("name") or jid or "unnamed").strip()
            if not jid:
                continue
            if int(job.get("failure_streak") or 0) >= 2:
                continue
            last_status = str(job.get("last_status") or "").strip().lower()
            if last_status in {"error", "failed", "failure"}:
                continue
            run_dt = _parse_iso_datetime(job.get("last_run_at"), default_tz=tz)
            if run_dt is None:
                continue
            run_ts = int(run_dt.timestamp())
            if run_ts <= prev_ts or run_ts <= seen_runs.get(jid, 0):
                continue

            no_agent = bool(job.get("no_agent"))
            deliver_raw = str(job.get("deliver") or "").strip().lower()
            is_silent_deliver = deliver_raw in {"local", "none", ""}
            sched = job.get("schedule") if isinstance(job.get("schedule"), Mapping) else {}
            sched_kind = str(sched.get("kind") or "").lower()
            sched_mins = sched.get("minutes") if isinstance(sched.get("minutes"), (int, float)) else None

            # Never spam high-frequency script pollers (e.g. every 1m/2m/10m no_agent watchers)
            if no_agent:
                if sched_kind == "interval" and sched_mins is not None and sched_mins < 60:
                    continue
                if not is_silent_deliver and jid not in held_job_ids:
                    continue
                tag = "silent" if is_silent_deliver else "held"
            else:
                origin_plat = ""
                if isinstance(job.get("origin"), Mapping):
                    origin_plat = str(job["origin"].get("platform") or "").strip().lower()
                deliver_plat = deliver_raw.split(":", 1)[0]
                if deliver_plat == "all":
                    continue
                job_plat = origin_plat if deliver_plat == "origin" else deliver_plat
                # Surface silent local runs, held deliveries, or cross-device completions
                if is_silent_deliver:
                    tag = "silent"
                elif jid in held_job_ids:
                    tag = "held"
                elif job_plat and platform and job_plat != platform:
                    tag = f"delivered on {job_plat}"
                else:
                    continue

            finished_jobs.append((run_ts, jid, name, tag))

        finished_jobs.sort(key=lambda item: item[0], reverse=True)
        finished_jobs = finished_jobs[:4]
        new_seen = {jid: run_ts for run_ts, jid, _name, _tag in finished_jobs}

        waiting_open: list[dict[str, Any]] = []
        if not skip_waiting_proposals:
            self.cleanup_expired_proposals(now_ts=now_ts)
            effective_ttl = cfg.background_radar.proposal_expire_days if cfg.config_reliable else 0
            waiting_open = [
                p
                for p in self._store.list_unnotified_open_proposals(
                    limit=5,
                    now_ts=now_ts,
                    max_age_days=effective_ttl,
                )
                if int(p.get("created_at") or 0) > prev_ts
            ]

        if not finished_jobs and not held_rows and not waiting_open:
            return None

        if new_seen:
            self._store.mark_catchup_runs_seen(new_seen, now_ts=now_ts)

        return _format_overnight_catchup(
            finished_jobs=finished_jobs,
            held_rows=held_rows,
            waiting_open=waiting_open,
            tz=tz,
        )

    def discover_vault_paths(self, cfg: Optional[ProactiveConfig] = None) -> list[Path]:
        """Discover configured + Family-Brain markdown vaults strictly read-only."""
        active_cfg = cfg or self._get_config()
        seen: set[Path] = set()
        vaults: list[Path] = []
        for raw in active_cfg.background_radar.markdown_vault_paths:
            p = Path(raw).expanduser()
            if p.is_dir():
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    vaults.append(rp)

        # Auto-discover Family Brain vault if present in this Hermes home (read-only).
        fb_cfg = self._hermes_home_provider() / "family-brain" / "config.json"
        if fb_cfg.is_file():
            try:
                data = json.loads(fb_cfg.read_text(encoding="utf-8"))
                vp = data.get("vault_path") if isinstance(data, dict) else None
                if isinstance(vp, str) and vp.strip():
                    p = Path(vp).expanduser()
                    if p.is_dir():
                        rp = p.resolve()
                        if rp not in seen:
                            seen.add(rp)
                            vaults.append(rp)
            except (OSError, ValueError, TypeError):
                pass
        return vaults

    def resolve_notify_target(self, cfg: Optional[ProactiveConfig] = None) -> Optional[dict[str, Any]]:
        active_cfg = cfg or self._get_config()
        try:
            return self._origin_resolver(active_cfg)
        except Exception:
            return None

    def run_idle_tick(self, _run: Any = None) -> Optional[str]:
        """Entry point for ``ctx.register_idle_task``. Short, idempotent, fail-open."""
        if self.is_stopped:
            return None
        cfg = self._get_config()
        if cfg.is_off or not cfg.background_radar.enabled:
            return None
        try:
            report = self.run_scan(force=False, allow_push=True)
        except StoreClosedError:
            return None
        if not report.created_ids and report.pushed_count == 0:
            return f"0 new proposals ({', '.join(report.scanned_sources) or 'no sources'})"
        pushed = f", pushed {report.pushed_count}" if report.pushed_count else ""
        return f"{len(report.created_ids)} new proposal(s){pushed}"

    def cleanup_expired_proposals(self, *, now_ts: Optional[int] = None) -> int:
        """Expire stale open proposals past ``proposal_expire_days`` (0 tokens, preserves active snoozes)."""
        if self.is_stopped:
            return 0
        cfg = self._get_config()
        if cfg.is_off or not cfg.config_reliable:
            return 0
        days = int(cfg.background_radar.proposal_expire_days)
        if days <= 0:
            return 0
        now = int(self._now_provider().timestamp()) if now_ts is None else int(now_ts)
        try:
            return self._store.expire_stale_proposals(max_age_days=days, now_ts=now)
        except StoreClosedError:
            return 0

    def flush_pending_pushes(self) -> tuple[int, str]:
        """Expire stale items first, then deliver open proposals deferred earlier (0 tokens when idle)."""
        if self.is_stopped:
            return 0, ""
        cfg = self._get_config()
        if cfg.is_off:
            return 0, ""
        now_dt = self._now_provider()
        now_ts = int(now_dt.timestamp())
        try:
            self.cleanup_expired_proposals(now_ts=now_ts)
            if self.is_stopped:
                return 0, ""
            pushed = (0, "")
            if cfg.is_active and cfg.background_radar.notify_via_gateway:
                pushed = self._maybe_push_unnotified(cfg=cfg, now_dt=now_dt, now_ts=now_ts)
            return pushed
        except StoreClosedError:
            return 0, ""

    @staticmethod
    def _sanitize_event_text(raw: Any, *, max_len: int) -> str:
        """Collapse control characters/whitespace and bound length for event-bus fields."""
        if raw is None:
            return ""
        cleaned = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", str(raw))
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if len(cleaned) > max_len:
            if max_len <= 1:
                return cleaned[:max_len]
            cleaned = cleaned[: max_len - 1].rstrip() + "…"
        return cleaned

    def ingest_external_finding_detailed(
        self,
        payload: Mapping[str, Any],
        *,
        allow_push: bool = True,
    ) -> tuple[Optional[int], str]:
        """Ingest a companion finding and return ``(proposal_id_or_none, status)``.

        Status values: ``persisted`` | ``grouped`` | ``filtered_declined`` |
        ``filtered_duplicate`` | ``ignored_invalid`` | ``deferred_off`` | ``stopped``.
        """
        if self.is_stopped:
            return None, "stopped"
        cfg = self._get_config()
        if cfg.is_off:
            return None, "deferred_off"
        if not isinstance(payload, Mapping):
            return None, "ignored_invalid"
        title = self._sanitize_event_text(payload.get("title"), max_len=160)
        reason = self._sanitize_event_text(payload.get("reason"), max_len=240)
        if not title or not reason:
            return None, "ignored_invalid"

        source = self._sanitize_event_text(payload.get("source") or "external", max_len=64) or "external"
        suggested_action = (
            self._sanitize_event_text(payload.get("suggested_action"), max_len=240)
            or "Review in chat or decline."
        )
        match_text = (
            self._sanitize_event_text(payload.get("match_text"), max_len=400)
            or f"{title} {reason}"[:400]
        )
        fp = self._sanitize_event_text(payload.get("fingerprint"), max_len=128) or fingerprint_text(
            f"ext:{source}:{title}:{reason}", strip_numbers=True
        )
        ext_id = self._sanitize_event_text(
            payload.get("external_id") or payload.get("identity_key") or payload.get("source_key") or "",
            max_len=160,
        )
        is_sensitive = bool(payload.get("sensitive")) or is_sensitive_text(
            f"{title} {reason} {suggested_action} {match_text}"
        )

        now_dt = self._now_provider()
        now_ts = int(now_dt.timestamp())

        try:
            declined = self._store.find_matching_decline(
                fingerprint=fp,
                prompt_text=match_text,
                summary_text=title,
                target_key="*",
                similarity_threshold=cfg.conversation_guard.similarity_threshold,
                semantic=(not is_sensitive),
                now_ts=now_ts,
            )
            if declined is not None:
                return None, "filtered_declined"

            prio = classify_external_priority(
                source=source,
                title=title,
                explicit_priority=payload.get("priority"),
            )

            similar = self._store.find_similar_proposal(
                title=title,
                reason=reason,
                source=source,
                external_id=ext_id,
                similarity_threshold=min(0.72, cfg.conversation_guard.similarity_threshold),
            )
            if similar is not None:
                if str(similar.get("fingerprint") or "") != fp:
                    attach_status = self._store.attach_proposal_member_status(
                        int(similar["id"]),
                        fingerprint=fp,
                        source=source,
                        title=title,
                        reason=reason,
                        suggested_action=suggested_action,
                        priority=prio,
                        sensitive=is_sensitive,
                        now_ts=now_ts,
                    )
                    if attach_status == "attached":
                        return None, "grouped"
                    if attach_status == "already_member":
                        return None, "filtered_duplicate"
                    # A03: Target group closed concurrently between lookup and attach — re-check declines
                    # (in case the target was just declined), then persist as a standalone open proposal.
                    recheck_declined = self._store.find_matching_decline(
                        fingerprint=fp,
                        prompt_text=match_text,
                        summary_text=title,
                        target_key="*",
                        similarity_threshold=cfg.conversation_guard.similarity_threshold,
                        semantic=(not is_sensitive),
                        now_ts=now_ts,
                    )
                    if recheck_declined is not None:
                        return None, "filtered_declined"
                else:
                    return None, "filtered_duplicate"

            prop_id = self._store.upsert_proposal(
                fingerprint=fp,
                source=source,
                title=title,
                reason=reason,
                suggested_action=suggested_action,
                priority=prio,
                sensitive=is_sensitive,
                external_id=ext_id,
                now_ts=now_ts,
            )
            if prop_id is None:
                return None, "filtered_duplicate"

            if cfg.is_shadow:
                self._store.log_shadow_event(
                    kind="external_finding_shadow",
                    summary=f"[{source}] #{prop_id}: {title}",
                    detail={"reason": reason},
                    limit=cfg.shadow_log_limit,
                    now_ts=now_ts,
                )
                return prop_id, "persisted"

            if allow_push and not self.is_stopped:
                self._maybe_push_unnotified(cfg=cfg, now_dt=now_dt, now_ts=now_ts)
            return prop_id, "persisted"
        except StoreClosedError:
            return None, "stopped"

    def ingest_external_finding(
        self,
        payload: Mapping[str, Any],
        *,
        allow_push: bool = True,
    ) -> Optional[int]:
        """Ingest a read-only finding emitted by a companion plugin (e.g. ``hermes-lookout-comms``)."""
        prop_id, _status = self.ingest_external_finding_detailed(payload, allow_push=allow_push)
        return prop_id

    def resolve_external_findings_detailed(self, payload: Mapping[str, Any]) -> tuple[int, str]:
        """Auto-resolve open proposals and return ``(resolved_count, status)``."""
        if self.is_stopped:
            return 0, "stopped"
        cfg = self._get_config()
        if cfg.is_off:
            return 0, "deferred_off"
        if not isinstance(payload, Mapping):
            return 0, "ignored_invalid"
        fps: list[str] = []
        raw_list = payload.get("fingerprints")
        if isinstance(raw_list, (list, tuple, set)):
            for item in raw_list:
                s = str(item or "").strip()
                if s:
                    fps.append(s)
        single = str(payload.get("fingerprint") or "").strip()
        if single:
            fps.append(single)
        if not fps:
            return 0, "ignored_invalid"
        now_ts = int(self._now_provider().timestamp())
        try:
            resolved = self._store.resolve_proposals_by_fingerprints(fps, now_ts=now_ts)
            if resolved and cfg.is_shadow:
                reason = self._sanitize_event_text(payload.get("reason") or "external_resolve", max_len=120) or "external_resolve"
                self._store.log_shadow_event(
                    kind="external_resolve_shadow",
                    summary=f"Auto-resolved {resolved} open proposal(s) ({reason})",
                    detail={"count": resolved, "reason": reason},
                    limit=cfg.shadow_log_limit,
                    now_ts=now_ts,
                )
            return resolved, "resolved"
        except StoreClosedError:
            return 0, "stopped"

    def resolve_external_findings(self, payload: Mapping[str, Any]) -> int:
        """Auto-resolve open proposals when a companion plugin signals the source item is gone/done."""
        resolved, _status = self.resolve_external_findings_detailed(payload)
        return resolved

    def send_test_notification(self) -> tuple[bool, str]:
        """Send one controlled test proactive brief (or interactive Telegram button card) to the home channel."""
        cfg = self._get_config()
        origin = self.resolve_notify_target(cfg)
        if origin is None:
            return False, "No home channel found (check TELEGRAM_HOME_CHANNEL in .env or notify_platform/notify_chat_id)."
        target_label = f"{origin.get('platform')}:{_mask_id(str(origin.get('chat_id') or ''))}"
        if (
            str(origin.get("platform") or "").lower() == "telegram"
            and cfg.background_radar.telegram_inline_buttons
            and self._telegram_test_card_sender is not None
        ):
            try:
                if self._telegram_test_card_sender(str(origin.get("chat_id") or "")):
                    return True, (
                        f"Interactive Telegram test card sent to `{target_label}` (0 tokens) — "
                        "tap `✓ Got it` to verify one-tap inline buttons."
                    )
            except Exception:
                pass
        if self._inject_origin_provider is None:
            return False, "No active gateway injector available (only works inside the running gateway)."
        brief = (
            "[hermes-lookout test] Reply to the user in their preferred language with one brief sentence: "
            "\"Lookout radar notifications for this profile are working — I will only reach out when something "
            "genuinely new comes up.\" Do NOT run any tools."
        )
        ok = bool(self._inject_origin_provider(brief, origin))
        if ok:
            return True, f"Test notification handed off to `{target_label}`."
        return False, (
            f"Gateway rejected delivery to `{target_label}`. "
            "Verify that `plugins.entries.hermes-lookout.allow_gateway_injection: true` is set in `config.yaml`."
        )

    def run_scan(self, *, force: bool = False, allow_push: bool = False) -> ScanReport:
        """Run a read-only scan across configured sources.

        With ``force=True`` (used by ``/lookout scan``), scans even if
        ``background_radar.enabled`` is still ``False`` so users can preview findings safely.
        """
        cfg = self._get_config()
        radar_cfg = cfg.background_radar
        if cfg.is_off and not force:
            return ScanReport((), (), 0, 0, 0, "", ())
        if not radar_cfg.enabled and not force:
            return ScanReport((), (), 0, 0, 0, "", ())

        now_dt = self._now_provider()
        now_ts = int(now_dt.timestamp())
        expired_count = self.cleanup_expired_proposals(now_ts=now_ts)
        home = self._hermes_home_provider()
        jobs = read_cron_jobs_snapshot(home)

        scanned: list[str] = []
        candidates: list[CandidateProposal] = []
        errors: list[str] = []
        clean_source_fps: dict[str, set[str]] = {}

        for source in radar_cfg.sources:
            if source == "cron_health":
                scanned.append("cron_health")
                cron_found = self._scan_cron_health(
                    jobs,
                    home=home,
                    now_dt=now_dt,
                    stale_grace_hours=radar_cfg.stale_job_grace_hours,
                    stale_ticker_minutes=radar_cfg.stale_ticker_minutes,
                    low_yield_min_runs=radar_cfg.low_yield_min_runs,
                    low_yield_max_novel_ratio=radar_cfg.low_yield_max_novel_ratio,
                )
                candidates.extend(cron_found)
                if _cron_jobs_snapshot_clean(home, jobs):
                    clean_source_fps["cron_health"] = {c.fingerprint for c in cron_found}
            elif source == "recent_sessions":
                scanned.append("recent_sessions")
                found, err = self._scan_recent_sessions(
                    home=home,
                    jobs=jobs,
                    lookback_hours=radar_cfg.lookback_hours,
                    now_ts=now_ts,
                    similarity_threshold=cfg.conversation_guard.similarity_threshold,
                    trusted_reminder_prefixes=cfg.conversation_guard.trusted_reminder_tool_prefixes,
                    include_api_sessions=radar_cfg.scan_api_sessions,
                )
                candidates.extend(found)
                if err:
                    errors.append(err)
            elif source == "markdown_tasks":
                scanned.append("markdown_tasks")
                found, md_errors, md_truncated = self._scan_markdown_tasks(
                    cfg=cfg,
                    now_dt=now_dt,
                )
                candidates.extend(found)
                errors.extend(md_errors)
                if not md_errors and not md_truncated and self.discover_vault_paths(cfg):
                    clean_source_fps["markdown_tasks"] = {c.fingerprint for c in found}
            elif source == "mcp_sources":
                scanned.append("mcp_sources")
                found, mcp_errors = self._scan_mcp_sources(radar_cfg.mcp_allowlist)
                candidates.extend(found)
                errors.extend(mcp_errors)

        if radar_cfg.aggregate_profiles:
            scanned.append("peer_profiles")
            peer_found, peer_errors, clean_peer_sources = self._scan_peer_profiles(
                home=home,
                peers=radar_cfg.aggregate_profiles,
            )
            candidates.extend(peer_found)
            errors.extend(peer_errors)
            for src_name in clean_peer_sources:
                clean_source_fps[src_name] = {c.fingerprint for c in peer_found if c.source == src_name}

        created_ids: list[int] = []
        skipped_declined = 0
        skipped_duplicates = 0

        for cand in candidates:
            if len(created_ids) >= radar_cfg.max_proposals_per_scan:
                break
            cand_sensitive = bool(cand.sensitive) or is_sensitive_text(
                f"{cand.title} {cand.reason} {cand.suggested_action} {cand.match_text}"
            )
            declined = self._store.find_matching_decline(
                fingerprint=cand.fingerprint,
                prompt_text=cand.match_text,
                summary_text=cand.title,
                target_key="*",
                similarity_threshold=cfg.conversation_guard.similarity_threshold,
                semantic=(not cand_sensitive),
                now_ts=now_ts,
            )
            if declined is not None:
                skipped_declined += 1
                continue

            if self._store.has_similar_proposal(
                title=cand.title,
                reason=cand.reason,
                source=cand.source,
                similarity_threshold=min(0.72, cfg.conversation_guard.similarity_threshold),
            ):
                skipped_duplicates += 1
                continue

            prop_id = self._store.upsert_proposal(
                fingerprint=cand.fingerprint,
                source=cand.source,
                title=cand.title,
                reason=cand.reason,
                suggested_action=cand.suggested_action,
                priority=cand.priority,
                sensitive=cand_sensitive,
                now_ts=now_ts,
            )
            if prop_id is None:
                skipped_duplicates += 1
                continue
            created_ids.append(prop_id)
            if cfg.is_shadow:
                self._store.log_shadow_event(
                    kind="radar_proposal_shadow",
                    summary=f"[{cand.source}] #{prop_id}: {cand.title}",
                    detail={"reason": cand.reason},
                    limit=cfg.shadow_log_limit,
                    now_ts=now_ts,
                )

        resolved_count = 0
        for src_name, active_fps in clean_source_fps.items():
            resolved_count += self._store.resolve_stale_source_proposals(
                source=src_name,
                active_fingerprints=active_fps,
                now_ts=now_ts,
            )

        pushed_count = 0
        push_note = ""
        if allow_push:
            pushed_count, push_note = self._maybe_push_unnotified(cfg=cfg, now_dt=now_dt, now_ts=now_ts)

        return ScanReport(
            scanned_sources=tuple(scanned),
            created_ids=tuple(created_ids),
            skipped_duplicates=skipped_duplicates,
            skipped_declined=skipped_declined,
            pushed_count=pushed_count,
            push_note=push_note,
            errors=tuple(errors),
            resolved_count=resolved_count,
            expired_count=expired_count,
        )

    def _maybe_push_unnotified(
        self,
        *,
        cfg: ProactiveConfig,
        now_dt: datetime,
        now_ts: int,
    ) -> tuple[int, str]:
        with self._push_lock:
            return self._maybe_push_unnotified_locked(cfg=cfg, now_dt=now_dt, now_ts=now_ts)

    def _maybe_push_unnotified_locked(
        self,
        *,
        cfg: ProactiveConfig,
        now_dt: datetime,
        now_ts: int,
    ) -> tuple[int, str]:
        if self.is_stopped:
            return 0, ""
        radar_cfg = cfg.background_radar
        if not cfg.is_active or not radar_cfg.notify_via_gateway:
            return 0, ""

        # Always expire stale proposals BEFORE selecting items to push (M17).
        self.cleanup_expired_proposals(now_ts=now_ts)
        if self.is_stopped:
            return 0, ""

        pending = self._store.list_unnotified_open_proposals(
            limit=radar_cfg.max_proposals_per_scan,
            now_ts=now_ts,
            max_age_days=(radar_cfg.proposal_expire_days if cfg.config_reliable else 0),
        )
        if not pending:
            return 0, ""

        qh = cfg.delivery_gate.quiet_hours
        if qh and qh.contains(now_dt.hour, now_dt.minute):
            return 0, "deferred (quiet hours)"

        day_start = local_day_start_timestamp(now_dt)
        pushes_today = self._store.count_radar_pushes_since(day_start)
        if radar_cfg.max_pushes_per_day > 0 and pushes_today >= radar_cfg.max_pushes_per_day:
            return 0, f"deferred (daily push cap {pushes_today}/{radar_cfg.max_pushes_per_day})"

        # Adaptive silence: back off non-high pushes when earlier pushes went unanswered.
        # During the cooldown window, ONLY high-priority items bypass and push immediately;
        # normal/low items remain queued until cooldown expires or the user replies.
        high_bypass = False
        if radar_cfg.adaptive_silence:
            unanswered, last_push_ts = self._store.get_adaptive_push_state()
            cooldown_s = adaptive_cooldown_seconds(unanswered)
            if cooldown_s > 0 and last_push_ts is not None and (now_ts - last_push_ts) < cooldown_s:
                high_only = [p for p in pending if str(p.get("priority") or "normal").lower() == "high"]
                if not high_only:
                    return 0, f"deferred (adaptive silence: {unanswered} unanswered, cooldown {cooldown_s // 60}m)"
                pending = high_only
                high_bypass = True

        channel = radar_cfg.notify_channel

        if channel == "desktop":
            return 0, "queued for next desktop chat"

        origin = self.resolve_notify_target(cfg)
        if self.is_stopped:
            return 0, ""
        if origin is None:
            return 0, "no home channel configured"

        # Fast path: 0-token native Telegram card with one-tap inline action buttons (max 5/card).
        used_inline_card = False
        sent_pending = pending
        if (
            str(origin.get("platform") or "").lower() == "telegram"
            and radar_cfg.telegram_inline_buttons
            and self._telegram_card_sender is not None
        ):
            card_batch = pending[:5]
            try:
                used_inline_card = bool(self._telegram_card_sender(str(origin.get("chat_id") or ""), card_batch))
                if used_inline_card:
                    sent_pending = card_batch
            except Exception:
                used_inline_card = False

        if self.is_stopped:
            return 0, ""

        if not used_inline_card:
            if self._inject_origin_provider is None:
                return 0, "no gateway injector"
            brief = _format_proactive_brief(sent_pending)
            ok = False
            try:
                ok = bool(self._inject_origin_provider(brief, origin))
            except Exception:
                ok = False
            if not ok:
                return 0, "gateway injection refused (check allow_gateway_injection: true)"

        if self.is_stopped:
            return 0, ""

        ids = [int(p["id"]) for p in sent_pending]
        target_key = f"{origin.get('platform')}:{origin.get('chat_id')}"
        try:
            self._store.record_radar_push(
                target_key=target_key,
                proposal_ids=ids,
                now_ts=now_ts,
                escalate_backoff=not high_bypass,
            )
        except StoreClosedError:
            return 0, ""
        via_suffix = " (inline buttons)" if used_inline_card else ""
        if channel == "both":
            return len(ids), f"pushed to {origin.get('platform')}{via_suffix} + queued for next desktop chat"
        return len(ids), f"pushed to {origin.get('platform')}{via_suffix}"

    # ── Source 1: cron_health (deterministic, 0 tokens) ───────────────────

    def _scan_cron_health(
        self,
        jobs: list[dict[str, Any]],
        *,
        home: Optional[Path] = None,
        now_dt: Optional[datetime] = None,
        stale_grace_hours: float = 2.0,
        stale_ticker_minutes: int = 30,
        low_yield_min_runs: int = 10,
        low_yield_max_novel_ratio: float = 0.15,
    ) -> list[CandidateProposal]:
        results: list[CandidateProposal] = []
        now = now_dt or self._now_provider()
        tz = now.tzinfo or timezone.utc
        enabled_jobs = [j for j in jobs if j.get("enabled", True)]
        eff_by_job: dict[str, dict[str, Any]] = {}
        if low_yield_min_runs > 0:
            try:
                eff_by_job = self._store.cron_efficiency_stats(
                    since_ts=int(now.timestamp()) - 7 * 86400
                )["by_job"]
            except Exception:
                eff_by_job = {}

        # Dead-man check on Hermes cron ticker heartbeat (only when enabled jobs exist)
        if home is not None and enabled_jobs and stale_ticker_minutes > 0:
            cron_dir = home / "cron"
            ticker_file = next(
                (p for p in (cron_dir / "ticker_last_success", cron_dir / "ticker_heartbeat") if p.is_file()),
                None,
            )
            if ticker_file is not None:
                try:
                    age_min = (now.timestamp() - ticker_file.stat().st_mtime) / 60.0
                except OSError:
                    age_min = 0.0
                if age_min >= stale_ticker_minutes:
                    fp = fingerprint_text(f"cron_health:stale_ticker:{now.date().isoformat()}", strip_numbers=False)
                    results.append(CandidateProposal(
                        fingerprint=fp,
                        source="cron_health",
                        title="Cron scheduler stalled (stale heartbeat)",
                        reason=(
                            f"`cron/{ticker_file.name}` has not been updated for {int(round(age_min))} min — "
                            "scheduled jobs may not be running."
                        ),
                        suggested_action="Check `hermes gateway status` or the cron logs for a stalled scheduler.",
                        match_text="cron scheduler ticker heartbeat stale deadman",
                        priority="high",
                    ))

        for job in enabled_jobs:
            job_id = str(job.get("id") or "").strip()
            name = str(job.get("name") or job_id or "unnamed").strip()
            if not job_id:
                continue

            streak = int(job.get("failure_streak") or 0)
            last_err = str(job.get("last_delivery_error") or job.get("last_error") or "").strip()
            already_failing = streak >= 2 or bool(job.get("last_delivery_error"))
            if already_failing:
                err_snippet = format_preview_snippet(last_err, max_len=90) or "unknown error"
                fp = fingerprint_text(f"cron_health:fail:{job_id}:{streak >= 2}:{bool(job.get('last_delivery_error'))}", strip_numbers=False)
                results.append(CandidateProposal(
                    fingerprint=fp,
                    source="cron_health",
                    title=f"Failed cron job: {name}",
                    reason=f"Job `{job_id}` has failure_streak={streak} (error: {err_snippet}).",
                    suggested_action=f"Inspect with `hermes cron runs {job_id}` or pause with `hermes cron pause {job_id}`.",
                    match_text=f"cron health failure {name} {job_id}",
                    priority="high",
                ))

            # Stale scheduled job check (silent exit-0 / stuck fire-claim / missed next_run_at)
            state_str = str(job.get("state") or "scheduled").strip().lower()
            sched = job.get("schedule") if isinstance(job.get("schedule"), Mapping) else {}
            if not already_failing and state_str in {"scheduled", ""}:
                next_run_dt = _parse_iso_datetime(job.get("next_run_at"), default_tz=tz)
                if next_run_dt is not None:
                    expected_period_s = 0.0
                    if str(sched.get("kind") or "").lower() == "interval":
                        mins = sched.get("minutes")
                        if isinstance(mins, (int, float)) and mins > 0:
                            expected_period_s = float(mins) * 60.0
                    overdue_threshold_s = max(float(stale_grace_hours) * 3600.0, expected_period_s * 3.0)
                    overdue_s = (now - next_run_dt).total_seconds()
                    if overdue_s >= overdue_threshold_s:
                        overdue_h = overdue_s / 3600.0
                        when_s = next_run_dt.astimezone(tz).strftime("%Y-%m-%d %H:%M")
                        fp = fingerprint_text(
                            f"cron_health:stale:{job_id}:{next_run_dt.date().isoformat()}",
                            strip_numbers=False,
                        )
                        results.append(CandidateProposal(
                            fingerprint=fp,
                            source="cron_health",
                            title=f"Overdue cron job: {name}",
                            reason=(
                                f"Job `{job_id}` was due at {when_s} according to `next_run_at` "
                                f"(overdue by {overdue_h:.1f}h) — possible silent exit or stuck claim."
                            ),
                            suggested_action=f"Check `hermes cron runs {job_id}` or trigger/restart the job.",
                            match_text=f"stale overdue cronjob {name} {job_id}",
                            priority="high",
                        ))

            no_agent = bool(job.get("no_agent"))
            has_monitor = bool(job.get("monitor_script") or job.get("monitor_url"))
            if not no_agent and not has_monitor and str(sched.get("kind") or "").lower() == "interval":
                minutes = sched.get("minutes")
                if isinstance(minutes, (int, float)) and 0 < minutes <= 60:
                    fp = fingerprint_text(f"cron_health:ungated:{job_id}", strip_numbers=False)
                    results.append(CandidateProposal(
                        fingerprint=fp,
                        source="cron_health",
                        title=f"Ungated agent watcher: {name}",
                        reason=f"Job `{job_id}` wakes the LLM every {int(minutes)}m without a `monitor_script`/`monitor_url`.",
                        suggested_action=f"Add a change gate (`monitor_script`) to `{job_id}` so quiet ticks cost 0 tokens.",
                        match_text=f"ungated monitor script watcher {name} {job_id}",
                        priority="low",
                    ))

            deliver = str(job.get("deliver") or "").strip().lower()
            if deliver == "all":
                fp = fingerprint_text(f"cron_health:deliver_all:{job_id}", strip_numbers=False)
                results.append(CandidateProposal(
                    fingerprint=fp,
                    source="cron_health",
                    title=f"Broadcast delivery (`deliver: all`): {name}",
                    reason=f"Job `{job_id}` delivers to every connected channel simultaneously (`deliver: all`).",
                    suggested_action=f"Scope `{job_id}` to a single target channel (e.g. `telegram`) if broadcasts are noisy.",
                    match_text=f"deliver all channels {name} {job_id}",
                    priority="low",
                ))

            # Low-yield / idle-noise detector (v1.1): flag agent jobs that ran frequently
            # over the last 7d with almost all runs muted/silent and minimal novel output.
            if (
                low_yield_min_runs > 0
                and not no_agent
                and not already_failing
                and not is_oneshot_job_record(job)
                and job_id in eff_by_job
            ):
                st = eff_by_job[job_id]
                total_runs = int(st.get("total_runs") or 0)
                novel = int(st.get("novel_delivered") or 0)
                rep_muted = int(st.get("repeat_muted") or 0)
                self_silent = int(st.get("self_silent") or 0)
                non_novel = rep_muted + self_silent
                if (
                    total_runs >= low_yield_min_runs
                    and non_novel > 0
                    and (novel / total_runs) <= low_yield_max_novel_ratio
                ):
                    fp = fingerprint_text(f"cron_health:low_yield:{job_id}", strip_numbers=False)
                    results.append(CandidateProposal(
                        fingerprint=fp,
                        source="cron_health",
                        title=f"Low-yield cron job: {name}",
                        reason=(
                            f"Job `{job_id}` ran {total_runs}× in 7d with only {novel} novel delivery(s) "
                            f"({rep_muted} repeat-muted, {self_silent} silent) — high token/maintenance overhead."
                        ),
                        suggested_action=(
                            f"Add or tighten a 0-token `monitor_script` change gate or widen the schedule for `{job_id}`."
                        ),
                        match_text=f"low yield idle noise cron {name} {job_id}",
                        priority="low",
                    ))
        return results

    # ── Source 5: Multi-profile read-only escalation funnel ───────────────

    def resolve_peer_ledger_path(self, peer: str, *, home: Optional[Path] = None) -> Optional[Path]:
        """Resolve a peer profile's isolated ``ledger.db`` strictly read-only."""
        name = (peer or "").strip()
        if not name or ".." in name:
            return None
        base_home = (home or self._hermes_home_provider()).expanduser()

        candidates: list[Path] = []
        raw_path = Path(name).expanduser()
        storage_names = ("hermes-lookout", "hermes-proactive")
        if raw_path.is_absolute():
            for sname in storage_names:
                candidates.append(raw_path / "plugin-data" / sname / "ledger.db")
            if raw_path.name == "ledger.db":
                candidates.append(raw_path)
        else:
            # 1. Default profile -> <home>/profiles/<peer>/...
            for sname in storage_names:
                candidates.append(base_home / "profiles" / name / "plugin-data" / sname / "ledger.db")
            # 2. Named profile (<root>/profiles/<me>) -> sibling <root>/profiles/<peer>/...
            if base_home.parent.name == "profiles":
                for sname in storage_names:
                    if name == "default":
                        candidates.append(base_home.parent.parent / "plugin-data" / sname / "ledger.db")
                    else:
                        candidates.append(base_home.parent / name / "plugin-data" / sname / "ledger.db")

        own_ledger = (base_home / "plugin-data" / "hermes-lookout" / "ledger.db").resolve()
        for cand in candidates:
            if cand.is_file():
                try:
                    if cand.resolve() == own_ledger:
                        continue
                except OSError:
                    pass
                return cand
        return None

    def _scan_peer_profiles(
        self,
        *,
        home: Path,
        peers: tuple[str, ...],
    ) -> tuple[list[CandidateProposal], list[str], set[str]]:
        results: list[CandidateProposal] = []
        errors: list[str] = []
        clean_sources: set[str] = set()
        for peer in peers:
            label = Path(peer).name if Path(peer).is_absolute() else peer
            db_path = self.resolve_peer_ledger_path(peer, home=home)
            if db_path is None:
                errors.append(f"peer_profiles: profile `{label}` does not have a proactive inbox (`ledger.db`) yet.")
                continue
            rows, err = _read_peer_open_proposals_ro(db_path)
            if err:
                errors.append(f"peer_profiles({label}): {err}")
                continue
            src_name = f"peer:{label}"
            clean_sources.add(src_name)
            for row in rows:
                orig_title = str(row.get("title") or "").strip()
                orig_reason = str(row.get("reason") or "").strip()
                orig_fp = str(row.get("fingerprint") or "").strip() or fingerprint_text(orig_title, strip_numbers=True)
                orig_src = str(row.get("source") or "radar").strip()
                orig_action = str(row.get("suggested_action") or "Review in the peer profile.").strip()
                orig_prio = str(row.get("priority") or "normal").strip().lower()
                if orig_prio not in {"high", "normal", "low"}:
                    orig_prio = "normal"
                orig_sensitive = bool(row.get("sensitive")) or is_sensitive_proposal(row)
                if not orig_title:
                    continue
                results.append(CandidateProposal(
                    fingerprint=fingerprint_text(f"peer:{label}:{orig_fp}", strip_numbers=False),
                    source=src_name,
                    title=f"[{label}] {orig_title}",
                    reason=f"From profile `{label}` ({orig_src}): {orig_reason}",
                    suggested_action=orig_action,
                    match_text=f"{label} {orig_title} {orig_reason}",
                    priority=orig_prio,
                    sensitive=orig_sensitive,
                ))
        return results, errors, clean_sources

    # ── Source 2: recent_sessions (read-only SQLite ?mode=ro, 0 tokens) ──

    def _scan_recent_sessions(
        self,
        *,
        home: Path,
        jobs: list[dict[str, Any]],
        lookback_hours: int,
        now_ts: int,
        similarity_threshold: float,
        trusted_reminder_prefixes: tuple[str, ...] = (),
        include_api_sessions: bool = False,
    ) -> tuple[list[CandidateProposal], Optional[str]]:
        state_db = home / "state.db"
        if not state_db.is_file():
            return [], None

        cutoff = now_ts - max(1, lookback_hours) * 3600
        uri = f"file:{state_db.resolve()}?mode=ro"
        rows: list[tuple[int, str, str, str]] = []
        session_msgs: dict[str, list[tuple[int, str, str, str]]] = {}
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
            s_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            ts_filter = "COALESCE(m.timestamp, s.started_at) >= ?" if "timestamp" in m_cols else "s.started_at >= ?"
            parent_filter = "AND s.parent_session_id IS NULL" if "parent_session_id" in s_cols else ""
            cur = conn.execute(
                f"""
                SELECT m.id, s.id, COALESCE(s.source, ''), m.content
                FROM messages m
                JOIN sessions s ON s.id = m.session_id
                WHERE m.role = 'user'
                  AND {ts_filter}
                  {parent_filter}
                  AND m.content IS NOT NULL
                  AND length(trim(m.content)) >= 18
                ORDER BY m.id DESC
                LIMIT 50
                """,
                (cutoff,),
            )
            rows = [(int(r[0]), str(r[1]), str(r[2]), str(r[3])) for r in cur.fetchall()]
            session_ids = sorted({r[1] for r in rows})
            if session_ids:
                placeholders = ",".join("?" for _ in session_ids)
                try:
                    tcur = conn.execute(
                        f"""
                        SELECT id, session_id, role, COALESCE(tool_name, ''), COALESCE(content, '')
                        FROM messages
                        WHERE session_id IN ({placeholders})
                        ORDER BY id ASC
                        """,
                        session_ids,
                    )
                    for mid, sid, role, tool_name, content in tcur.fetchall():
                        session_msgs.setdefault(str(sid), []).append(
                            (int(mid), str(role), str(tool_name), str(content))
                        )
                except sqlite3.DatabaseError:
                    session_msgs = {}
        except sqlite3.DatabaseError as exc:
            return [], f"recent_sessions read-only skipped: {exc}"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        results: list[CandidateProposal] = []
        for msg_id, sid, source_label, content in rows:
            src_low = source_label.strip().lower()
            is_api = src_low in {"api_server", "api"}
            if src_low in PASSIVE_SURFACES and not (include_api_sessions and is_api):
                continue
            text = strip_quoted_and_forwarded_text(content).strip()
            if len(text) < 18 or text.startswith("/") or text.startswith("[hermes-lookout"):
                continue
            if any(p.search(text) for p in _OPTOUT_PATTERNS):
                continue
            if any(p.search(text) for p in _THIRD_PARTY_PATTERNS) and not _SELF_OBLIGATION_OVERRIDE_RE.search(text):
                continue
            if not any(p.search(text) for p in _COMMITMENT_PATTERNS):
                continue
            if _was_handled_in_turn(
                session_msgs.get(sid, ()),
                user_msg_id=msg_id,
                trusted_prefixes=trusted_reminder_prefixes,
            ):
                continue
            if _is_covered_by_existing_job(text, jobs, threshold=similarity_threshold):
                continue

            snippet = format_preview_snippet(text, max_len=110)
            fp = fingerprint_text(f"session_cue:{normalize_text(snippet, strip_numbers=True)}", strip_numbers=True)
            prop_source = "car_sessions" if is_api else "recent_sessions"
            title_prefix = "Open item from API/Voice" if is_api else "Open item from chat"
            reason_prefix = "Because you recently mentioned in an API/voice session" if is_api else "Because you recently mentioned"
            results.append(CandidateProposal(
                fingerprint=fp,
                source=prop_source,
                title=f"{title_prefix}: {format_preview_snippet(text, max_len=70)}",
                reason=f"{reason_prefix}: \"{snippet}\" — no matching scheduled job found.",
                suggested_action="If helpful, ask your assistant in chat to create a reminder or watcher.",
                match_text=text,
                priority="low",
            ))
        return results, None

    # ── Source 3: markdown_tasks (Family Brain / Obsidian vaults, 0 tokens) ──

    def _scan_markdown_tasks(
        self,
        *,
        cfg: ProactiveConfig,
        now_dt: datetime,
    ) -> tuple[list[CandidateProposal], list[str], bool]:
        vaults = self.discover_vault_paths(cfg)
        if not vaults:
            return [], [], False

        radar_cfg = cfg.background_radar
        assignees_filter = set(radar_cfg.assignee_filter)
        tasks: list[ParsedMarkdownTask] = []
        errors: list[str] = []

        scanned_files = 0
        truncated = False
        for vault in vaults:
            try:
                for path in sorted(vault.rglob("*.md")):
                    if scanned_files >= _MAX_VAULT_FILES:
                        truncated = True
                        break
                    rel_path = path.relative_to(vault)
                    if any(part.startswith(".") for part in rel_path.parts):
                        continue
                    scanned_files += 1
                    parsed = _parse_markdown_task_file(
                        path,
                        default_tz=now_dt.tzinfo or timezone.utc,
                        rel_key=f"{vault.name}/{rel_path.as_posix()}",
                    )
                    if parsed is None:
                        continue
                    if parsed.status not in _ACTIVE_TASK_STATUSES:
                        continue
                    if assignees_filter and parsed.assignees and not (assignees_filter & set(parsed.assignees)):
                        continue
                    tasks.append(parsed)
            except OSError as exc:
                errors.append(f"markdown_tasks {vault.name}: {exc}")

        results: list[CandidateProposal] = []
        overdue_floor = now_dt - timedelta(days=14)
        upcoming_horizon = now_dt + timedelta(hours=radar_cfg.upcoming_hours)

        # 3a. Overdue active tasks & upcoming tasks lacking a reminder
        timed_upcoming: list[ParsedMarkdownTask] = []
        for t in tasks:
            if t.due is None:
                continue
            due_local = t.due.astimezone(now_dt.tzinfo)
            due_str = due_local.strftime("%Y-%m-%d") if t.date_only else due_local.strftime("%Y-%m-%d %H:%M")
            effective_due = due_local.replace(hour=23, minute=59, second=59) if t.date_only else t.due
            key_id = t.rel_key or t.path.name
            if overdue_floor <= effective_due < now_dt:
                fp = fingerprint_text(f"md_overdue:{key_id}:{due_local.date().isoformat()}", strip_numbers=False)
                results.append(CandidateProposal(
                    fingerprint=fp,
                    source="markdown_tasks",
                    title=f"Overdue task: {format_preview_snippet(t.title, max_len=70)}",
                    reason=f"Active task in `{t.path.name}` was due on {due_str}.",
                    suggested_action="Mark it as done in chat or reschedule a new due date.",
                    match_text=f"overdue task {t.title} {t.path.name}",
                ))
            elif now_dt <= effective_due <= upcoming_horizon:
                if not t.date_only:
                    timed_upcoming.append(t)
                if not t.has_reminder or not t.notify:
                    fp = fingerprint_text(f"md_noremind:{key_id}:{due_local.date().isoformat()}", strip_numbers=False)
                    results.append(CandidateProposal(
                        fingerprint=fp,
                        source="markdown_tasks",
                        title=f"Upcoming task without reminder: {format_preview_snippet(t.title, max_len=65)}",
                        reason=f"Due on {due_str} (`{t.path.name}`), but has no active reminder (`remind_at`/`notify`).",
                        suggested_action="Would you like a timely reminder before this deadline?",
                        match_text=f"upcoming task without reminder {t.title} {t.path.name}",
                    ))

        # 3b. Schedule clash detection within clash_window_minutes (WIRED test pattern from #158538)
        timed_upcoming.sort(key=lambda item: item.due or now_dt)
        clash_delta = timedelta(minutes=radar_cfg.clash_window_minutes)
        for idx in range(len(timed_upcoming) - 1):
            a = timed_upcoming[idx]
            b = timed_upcoming[idx + 1]
            assert a.due is not None and b.due is not None
            a_local = a.due.astimezone(now_dt.tzinfo)
            b_local = b.due.astimezone(now_dt.tzinfo)
            diff = b.due - a.due
            if timedelta(0) <= diff <= clash_delta and a_local.date() == b_local.date():
                mins = int(diff.total_seconds() // 60)
                t_a = a_local.strftime("%Y-%m-%d %H:%M")
                t_b = b_local.strftime("%H:%M")
                pair_key = "|".join(sorted([a.rel_key or a.path.name, b.rel_key or b.path.name]))
                fp = fingerprint_text(f"md_clash:{pair_key}:{a_local.date().isoformat()}", strip_numbers=False)
                results.append(CandidateProposal(
                    fingerprint=fp,
                    source="markdown_tasks",
                    title=f"Possible schedule conflict: {format_preview_snippet(a.title, max_len=35)} & {format_preview_snippet(b.title, max_len=35)}",
                    reason=f"\"{a.title}\" ({t_a}) and \"{b.title}\" ({t_b}) are only {mins} min apart.",
                    suggested_action="Check travel buffer or move one of the two events.",
                    match_text=f"clash conflict {a.title} {b.title}",
                ))

        return results, errors, truncated

    # ── Source 4: optional read-only MCP allowlist ────────────────────────

    def _scan_mcp_sources(
        self, allowlist: tuple[str, ...],
    ) -> tuple[list[CandidateProposal], list[str]]:
        if not allowlist or self._call_mcp_provider is None:
            return [], []
        results: list[CandidateProposal] = []
        errors: list[str] = []
        for entry in allowlist:
            if ":" not in entry:
                errors.append(f"invalid mcp_allowlist entry '{entry}' (expected 'server:tool')")
                continue
            server, tool = (part.strip() for part in entry.split(":", 1))
            if not server or not tool:
                errors.append(f"invalid mcp_allowlist entry '{entry}'")
                continue
            if _MUTATING_MCP_VERB_RE.search(tool):
                errors.append(f"refused non-read-only MCP tool '{server}:{tool}'")
                continue
            try:
                raw = self._call_mcp_provider(server, tool, {})
            except Exception as exc:
                errors.append(f"mcp {server}:{tool} failed: {exc}")
                continue
            summary_text = _extract_mcp_text(raw)
            if not summary_text:
                continue
            snippet = format_preview_snippet(summary_text, max_len=140)
            fp = fingerprint_text(f"mcp:{server}:{tool}:{snippet}", strip_numbers=True)
            results.append(CandidateProposal(
                fingerprint=fp,
                source=f"mcp:{server}",
                title=f"Update from {server} ({tool})",
                reason=f"Read-only check of `{server}:{tool}` returned new entries: {snippet}",
                suggested_action=f"Review details via `{server}` in chat or dismiss this item.",
                match_text=f"{server} {tool} {snippet}",
            ))
        return results, errors


# ── Helpers ───────────────────────────────────────────────────────────────


def _cron_jobs_snapshot_clean(home: Path, jobs: list[dict[str, Any]]) -> bool:
    """Return True if ``cron/jobs.json`` either does not exist or parsed without error."""
    jobs_file = home / "cron" / "jobs.json"
    if not jobs_file.is_file():
        return True
    if jobs:
        return True
    try:
        data = json.loads(jobs_file.read_text(encoding="utf-8"))
        return isinstance(data, (dict, list))
    except (OSError, ValueError):
        return False


def resolve_home_channel_origin(cfg: ProactiveConfig) -> Optional[dict[str, Any]]:
    """Resolve a ``SessionSource.to_dict()`` origin dict for proactive gateway delivery.

    Uses explicit config overrides first, then falls back to Hermes's public
    ``gateway.config.load_gateway_config()`` home channels (e.g. ``TELEGRAM_HOME_CHANNEL``).
    """
    rcfg = cfg.background_radar
    if rcfg.notify_platform and rcfg.notify_chat_id:
        return {
            "platform": rcfg.notify_platform,
            "chat_id": rcfg.notify_chat_id,
            "chat_type": "dm",
            "user_id": rcfg.notify_user_id or rcfg.notify_chat_id,
        }

    try:
        from gateway.config import load_gateway_config
        gw = load_gateway_config()
    except Exception:
        return None

    platforms = getattr(gw, "platforms", None) or {}
    preferred = ([rcfg.notify_platform] if rcfg.notify_platform else []) + list(_PREFERRED_PLATFORMS)
    seen: set[str] = set()
    for pname in preferred:
        if not pname or pname in seen:
            continue
        seen.add(pname)
        # Platform dict may be keyed by Platform enum or str
        pconf = None
        for k, v in platforms.items():
            key_str = str(getattr(k, "value", k)).lower()
            if key_str == pname:
                pconf = v
                break
        if pconf is None or not getattr(pconf, "enabled", False):
            continue
        hc = getattr(pconf, "home_channel", None)
        chat_id = str(getattr(hc, "chat_id", "") or "").strip()
        if not chat_id:
            continue
        return {
            "platform": pname,
            "chat_id": chat_id,
            "chat_type": "dm",
            "user_id": rcfg.notify_user_id or chat_id,
        }
    return None


def _format_desktop_card(proposals: list[dict[str, Any]]) -> str:
    lines = [f"**hermes-lookout Radar ({len(proposals)} open items):**"]
    for it in proposals:
        lines.append(
            f"- `#{it['id']}` [{it['source']}] **{it['title']}**\n"
            f"  *Why:* {it['reason']}\n"
            f"  *Suggested:* {it['suggested_action']}"
        )
    lines.append("*(Reply normally in chat, snooze with `/lookout inbox snooze <id> 2h`, or suppress similar topics with `/lookout inbox decline <id>`.)*")
    return "\n".join(lines)


def _format_desktop_context_nudge(proposals: list[dict[str, Any]]) -> str:
    lines = [
        "[hermes-lookout radar — one-time interactive app note]",
        "Answer the user's message first in their preferred language. Then append a brief 2–4 line "
        "summary at the very end listing these new read-only radar findings and ask briefly if they "
        "want you to act on any of them (so they can reply naturally in the next turn). Do NOT run "
        "any write or scheduling tools yet:",
    ]
    for it in proposals:
        safe_title, safe_reason, safe_action, _redacted = redact_proposal_for_llm(it)
        action = safe_action.strip()
        suffix = f" | Suggested: {action}" if action else ""
        prio_tag = "[HIGH] " if str(it.get("priority") or "normal").lower() == "high" else ""
        lines.append(f"- #{it['id']} {prio_tag}({it['source']}): {safe_title} — Why: {safe_reason}{suffix}")
    return "\n".join(lines)


def _format_overnight_catchup(
    *,
    finished_jobs: list[tuple[int, str, str, str]],
    held_rows: list[dict[str, Any]],
    waiting_open: list[dict[str, Any]],
    tz: Any,
) -> str:
    lines = [
        "[hermes-lookout catch-up — one-time cross-device background note]",
        "Since the user's last interactive chat, background activity occurred silently:",
    ]
    if finished_jobs:
        items = []
        for run_ts, _jid, name, tag in finished_jobs:
            hhmm = datetime.fromtimestamp(run_ts, tz=timezone.utc).astimezone(tz).strftime("%H:%M")
            items.append(f"{name} ({hhmm}, {tag})")
        lines.append(f"- Background job(s) finished: {', '.join(items)}")
    if held_rows:
        held_names = [f"{r.get('job_name') or r.get('job_id')} ({r.get('reason') or 'held'})" for r in held_rows[:4]]
        lines.append(f"- Held cron delivery(s): {', '.join(held_names)}")
    if waiting_open:
        titles: list[str] = []
        for p in waiting_open[:3]:
            if is_sensitive_proposal(p):
                titles.append(f"[Sensitive finding #{p.get('id', '?')} — inspect locally]")
            else:
                titles.append(str(p.get("title") or "")[:60])
        lines.append(f"- Waiting Lookout inbox item(s) ({len(waiting_open)}): {'; '.join(titles)} (`/lookout inbox`)")
    lines.append(
        "Use this purely as awareness (mention briefly only if helpful or if the user asks what happened / what's next). "
        "Do NOT run any tools unless asked."
    )
    return "\n".join(lines)


def _format_proactive_brief(proposals: list[dict[str, Any]]) -> str:
    lines = [
        "[hermes-lookout radar — read-only brief]",
        "Send a short, friendly, concise message to the user in their preferred language covering only these new radar findings.",
        "For each item, briefly state the 'Why?' and offer to create a reminder or follow-up if wanted.",
        "IMPORTANT: Do NOT execute any write, send, or cronjob tools now — wait for the user's reply.",
        "",
    ]
    for it in proposals:
        safe_title, safe_reason, safe_action, _redacted = redact_proposal_for_llm(it)
        prio_tag = "[HIGH] " if str(it.get("priority") or "normal").lower() == "high" else ""
        lines.append(
            f"- #{it['id']} {prio_tag}[{it['source']}] {safe_title}\n"
            f"  Why: {safe_reason}\n"
            f"  Suggested: {safe_action}"
        )
    lines.append("")
    lines.append(
        "Append a single footer line: reply naturally (e.g. \"yes\", \"snooze #id until tomorrow\"), "
        "or use `/lookout inbox snooze <id> 2h` / `/lookout inbox decline <id>`."
    )
    return "\n".join(lines)


def _parse_markdown_task_file(path: Path, *, default_tz: Any, rel_key: str = "") -> Optional[ParsedMarkdownTask]:
    """Parse minimal YAML frontmatter from a Markdown file using Python stdlib only."""
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError:
        return None
    if not raw.startswith("---"):
        return None
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return None
    fm_lines = parts[1].splitlines()
    fields: dict[str, Any] = {}
    current_list_key: Optional[str] = None
    for line in fm_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key:
            val = stripped[2:].strip().strip("'\"")
            if val:
                fields.setdefault(current_list_key, []).append(val)
            continue
        if ":" in stripped:
            key, val = stripped.split(":", 1)
            k = key.strip().lower()
            v = val.strip().strip("'\"")
            if v == "":
                fields[k] = []
                current_list_key = k
            else:
                fields[k] = v
                current_list_key = None

    status = str(fields.get("status") or "").strip().lower()
    if not status:
        return None
    title = str(fields.get("title") or path.stem).strip()
    raw_due = fields.get("due")
    due = _parse_iso_datetime(raw_due, default_tz=default_tz)
    date_only = bool(isinstance(raw_due, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_due.strip()))
    remind_val = fields.get("remind_at")
    has_reminder = bool(isinstance(remind_val, str) and remind_val.strip() and remind_val.strip().lower() != "null")
    notify_raw = str(fields.get("notify", "true")).strip().lower()
    notify = notify_raw not in {"false", "0", "no", "off"}

    raw_assignees = fields.get("assigned_to")
    if isinstance(raw_assignees, list):
        assignees = tuple(str(a).strip().lower() for a in raw_assignees if str(a).strip())
    elif isinstance(raw_assignees, str) and raw_assignees.strip():
        txt = raw_assignees.strip()
        if txt.startswith("[") and txt.endswith("]"):
            assignees = tuple(
                part.strip().strip("'\"").lower()
                for part in txt[1:-1].split(",")
                if part.strip().strip("'\"")
            )
        else:
            assignees = (txt.lower(),)
    else:
        assignees = ()

    return ParsedMarkdownTask(
        path=path,
        title=title,
        status=status,
        due=due,
        has_reminder=has_reminder,
        notify=notify,
        assignees=assignees,
        date_only=date_only,
        rel_key=rel_key,
    )


def _parse_iso_datetime(raw: Any, *, default_tz: Any) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text.lower() in {"null", "none"}:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt


def _mask_id(value: str) -> str:
    if len(value) <= 4:
        return value or "?"
    return f"{value[:2]}…{value[-3:]}"


def _was_handled_in_turn(
    messages: tuple[tuple[int, str, str, str], ...] | list[tuple[int, str, str, str]],
    *,
    user_msg_id: int,
    trusted_prefixes: tuple[str, ...],
) -> bool:
    for mid, role, tool_name, content in messages:
        if mid <= user_msg_id:
            continue
        if role == "user":
            break
        if role != "tool" or not tool_name:
            continue
        low_content = content.lower()
        if '"success": false' in low_content or '"error":' in low_content or "blocked:" in low_content:
            continue
        if tool_name == "cronjob_manage":
            if '"job_id":' in low_content or '"success": true' in low_content:
                return True
        if _is_trusted_reminder_mutation(tool_name, None, trusted_prefixes):
            return True
    return False


def _coerce_user_message_text(user_message: Any) -> str:
    """Extract clean plain text from string or multimodal list-of-blocks user messages."""
    if isinstance(user_message, str):
        return user_message.strip()
    if isinstance(user_message, (list, tuple)):
        chunks: list[str] = []
        for item in user_message:
            if isinstance(item, str) and item.strip():
                chunks.append(item.strip())
            elif isinstance(item, Mapping):
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    chunks.append(txt.strip())
        return " ".join(chunks).strip()
    return ""


def _is_covered_by_existing_job(text: str, jobs: list[dict[str, Any]], *, threshold: float) -> bool:
    for job in jobs:
        if not job.get("enabled", True):
            continue
        state = str(job.get("state") or "").strip().lower()
        if state in {"completed", "expired", "retired", "deleted"}:
            continue
        job_text = f"{job.get('name') or ''} {job.get('prompt') or ''} {job.get('script') or ''}".strip()
        if not job_text:
            continue
        if text_similarity(text, job_text) >= threshold:
            return True
        if token_overlap_score(text, job_text) >= 0.65:
            return True
    return False


def _extract_mcp_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Mapping):
        if raw.get("ok") is False or raw.get("error"):
            return ""
        for key in ("text", "result", "content", "summary", "data"):
            val = raw.get(key)
            if val:
                if isinstance(val, str):
                    return val.strip()
                return json.dumps(val, ensure_ascii=False)[:400]
        return ""
    return str(raw).strip()[:400]


def _default_hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def _read_peer_open_proposals_ro(db_path: Path, *, limit: int = 20) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Read open proposals from a peer profile's ``ledger.db`` strictly read-only."""
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        return [], str(exc)
    try:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(proposals)").fetchall()}
        prio_expr = "priority" if "priority" in cols else "'normal' AS priority"
        sens_expr = "sensitive" if "sensitive" in cols else "0 AS sensitive"
        rows = conn.execute(
            f"""
            SELECT id, fingerprint, source, title, reason, suggested_action, {prio_expr}, {sens_expr}, created_at
            FROM proposals
            WHERE state = 'open'
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (max(1, min(limit, 50)),),
        ).fetchall()
        return [dict(r) for r in rows], None
    except sqlite3.Error as exc:
        return [], str(exc)
    finally:
        conn.close()
