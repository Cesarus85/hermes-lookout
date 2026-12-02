"""Modul 2 (v0.2): Opt-in, code-enforced READ-ONLY background scanner.

Runs on Hermes's built-in plugin idle-task scheduler (``ctx.register_idle_task``)
and on demand via ``/proact scan`` / ``hermes proactive scan``.

Hard safety boundaries:
- Strictly read-only: opens ``state.db`` with SQLite ``?mode=ro``, reads
  ``cron/jobs.json`` read-only, and blocks any MCP tool name containing mutating verbs.
- Never creates or edits cron jobs, never mutates ``SOUL.md`` / ``MEMORY.md`` / ``state.db``.
- Produces only traceable proposals in ``plugin-data/hermes-proactive/ledger.db``
  (each carrying an explicit ``reason`` — "Warum?").
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Mapping, Optional

from .config import PASSIVE_SURFACES, ProactiveConfig
from .conversation_guard import _is_trusted_reminder_mutation
from .normalize import (
    fingerprint_text,
    format_preview_snippet,
    normalize_text,
    read_cron_jobs_snapshot,
    text_similarity,
    token_overlap_score,
)
from .store import ProactiveStore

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


@dataclass(frozen=True)
class CandidateProposal:
    fingerprint: str
    source: str
    title: str
    reason: str
    suggested_action: str
    match_text: str


@dataclass(frozen=True)
class ScanReport:
    scanned_sources: tuple[str, ...]
    created_ids: tuple[int, ...]
    skipped_duplicates: int
    skipped_declined: int
    errors: tuple[str, ...]


class BackgroundRadar:
    """Strictly read-only background scanner producing proposals for ``/proact inbox``."""

    def __init__(
        self,
        *,
        store: ProactiveStore,
        get_config: Callable[[], ProactiveConfig],
        hermes_home_provider: Optional[Callable[[], Path]] = None,
        call_mcp_provider: Optional[Callable[[str, str, dict[str, Any]], dict[str, Any]]] = None,
        notify_provider: Optional[Callable[[str], bool]] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._store = store
        self._get_config = get_config
        self._hermes_home_provider = hermes_home_provider or _default_hermes_home
        self._call_mcp_provider = call_mcp_provider
        self._notify_provider = notify_provider
        self._now_provider = now_provider or (lambda: datetime.now().astimezone())

    def run_idle_tick(self, _run: Any = None) -> Optional[str]:
        """Entry point for ``ctx.register_idle_task``. Short, idempotent, fail-open."""
        cfg = self._get_config()
        if cfg.is_off or not cfg.background_radar.enabled:
            return None
        report = self.run_scan(force=False)
        if not report.created_ids:
            return f"0 new proposals ({', '.join(report.scanned_sources) or 'no sources'})"
        return f"{len(report.created_ids)} new proposal(s) filed to /proact inbox"

    def run_scan(self, *, force: bool = False) -> ScanReport:
        """Run a read-only scan across configured sources.

        With ``force=True`` (used by ``/proact scan``), scans even if
        ``background_radar.enabled`` is still ``False`` so users can preview findings safely.
        """
        cfg = self._get_config()
        radar_cfg = cfg.background_radar
        if cfg.is_off and not force:
            return ScanReport((), (), 0, 0, ())
        if not radar_cfg.enabled and not force:
            return ScanReport((), (), 0, 0, ())

        now_dt = self._now_provider()
        now_ts = int(now_dt.timestamp())
        home = self._hermes_home_provider()
        jobs = read_cron_jobs_snapshot(home)

        scanned: list[str] = []
        candidates: list[CandidateProposal] = []
        errors: list[str] = []

        for source in radar_cfg.sources:
            if source == "cron_health":
                scanned.append("cron_health")
                candidates.extend(self._scan_cron_health(jobs))
            elif source == "recent_sessions":
                scanned.append("recent_sessions")
                found, err = self._scan_recent_sessions(
                    home=home,
                    jobs=jobs,
                    lookback_hours=radar_cfg.lookback_hours,
                    now_ts=now_ts,
                    similarity_threshold=cfg.conversation_guard.similarity_threshold,
                    trusted_reminder_prefixes=cfg.conversation_guard.trusted_reminder_tool_prefixes,
                )
                candidates.extend(found)
                if err:
                    errors.append(err)
            elif source == "mcp_sources":
                scanned.append("mcp_sources")
                found, mcp_errors = self._scan_mcp_sources(radar_cfg.mcp_allowlist)
                candidates.extend(found)
                errors.extend(mcp_errors)

        created_ids: list[int] = []
        skipped_declined = 0
        skipped_duplicates = 0

        for cand in candidates:
            if len(created_ids) >= radar_cfg.max_proposals_per_scan:
                break
            declined = self._store.find_matching_decline(
                fingerprint=cand.fingerprint,
                prompt_text=cand.match_text,
                summary_text=cand.title,
                target_key="*",
                similarity_threshold=cfg.conversation_guard.similarity_threshold,
                now_ts=now_ts,
            )
            if declined is not None:
                skipped_declined += 1
                continue

            if self._store.has_similar_proposal(
                title=cand.title,
                reason=cand.reason,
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

        # Optional digest notification only when explicitly opted in, active, and outside quiet hours.
        if (
            created_ids
            and cfg.is_active
            and radar_cfg.notify_via_gateway
            and self._notify_provider is not None
        ):
            qh = cfg.delivery_gate.quiet_hours
            is_quiet = bool(qh and qh.contains(now_dt.hour, now_dt.minute))
            if not is_quiet:
                digest = self._format_notification_digest(created_ids)
                if digest:
                    try:
                        self._notify_provider(digest)
                    except Exception:
                        pass

        return ScanReport(
            scanned_sources=tuple(scanned),
            created_ids=tuple(created_ids),
            skipped_duplicates=skipped_duplicates,
            skipped_declined=skipped_declined,
            errors=tuple(errors),
        )

    # ── Source 1: cron_health (deterministic, 0 tokens) ───────────────────

    def _scan_cron_health(self, jobs: list[dict[str, Any]]) -> list[CandidateProposal]:
        results: list[CandidateProposal] = []
        for job in jobs:
            if not job.get("enabled", True):
                continue
            job_id = str(job.get("id") or "").strip()
            name = str(job.get("name") or job_id or "unnamed").strip()
            if not job_id:
                continue

            # 1a. Repeated failures or delivery errors
            streak = int(job.get("failure_streak") or 0)
            last_err = str(job.get("last_delivery_error") or job.get("last_error") or "").strip()
            if streak >= 2 or job.get("last_delivery_error"):
                err_snippet = format_preview_snippet(last_err, max_len=90) or "unbekannter Fehler"
                fp = fingerprint_text(f"cron_health:fail:{job_id}:{streak >= 2}:{bool(job.get('last_delivery_error'))}", strip_numbers=False)
                results.append(CandidateProposal(
                    fingerprint=fp,
                    source="cron_health",
                    title=f"Fehlgeschlagener Cronjob: {name}",
                    reason=f"Job `{job_id}` hat failure_streak={streak} (Fehler: {err_snippet}).",
                    suggested_action=f"Prüfe `hermes cron runs {job_id}` oder pausiere mit `hermes cron pause {job_id}`.",
                    match_text=f"cron health failure {name} {job_id}",
                ))

            # 1b. Frequent ungated agent-backed watcher (token burn risk from #158538 Step 3)
            no_agent = bool(job.get("no_agent"))
            has_monitor = bool(job.get("monitor_script") or job.get("monitor_url"))
            sched = job.get("schedule") if isinstance(job.get("schedule"), Mapping) else {}
            if not no_agent and not has_monitor and str(sched.get("kind") or "").lower() == "interval":
                minutes = sched.get("minutes")
                if isinstance(minutes, (int, float)) and 0 < minutes <= 60:
                    fp = fingerprint_text(f"cron_health:ungated:{job_id}", strip_numbers=False)
                    results.append(CandidateProposal(
                        fingerprint=fp,
                        source="cron_health",
                        title=f"Ungated Agent-Watcher: {name}",
                        reason=f"Job `{job_id}` weckt alle {int(minutes)}m das LLM ohne `monitor_script`/`monitor_url`.",
                        suggested_action=f"Ergänze ein Change-Gate (`monitor_script`) für `{job_id}`, damit ruhige Ticks 0 Tokens kosten.",
                        match_text=f"ungated monitor script watcher {name} {job_id}",
                    ))

            # 1c. Broad deliver: "all"
            deliver = str(job.get("deliver") or "").strip().lower()
            if deliver == "all":
                fp = fingerprint_text(f"cron_health:deliver_all:{job_id}", strip_numbers=False)
                results.append(CandidateProposal(
                    fingerprint=fp,
                    source="cron_health",
                    title=f"Breite Zustellung (`deliver: all`): {name}",
                    reason=f"Job `{job_id}` liefert an alle verbundenen Kanäle gleichzeitig (`deliver: all`).",
                    suggested_action=f"Grenze das Ziel von `{job_id}` ggf. auf einen einzelnen Kanal (z. B. `telegram`) ein.",
                    match_text=f"deliver all channels {name} {job_id}",
                ))
        return results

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
            cur = conn.execute(
                """
                SELECT m.id, s.id, COALESCE(s.source, ''), m.content
                FROM messages m
                JOIN sessions s ON s.id = m.session_id
                WHERE m.role = 'user'
                  AND s.started_at >= ?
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
                # Inspect tool results in those sessions (read-only) to skip turns already handled
                # by cronjob_manage or a trusted reminder/task tool (e.g. family-brain).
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
                    # Minimal test schemas without tool_name column degrade gracefully.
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
            if source_label.strip().lower() in PASSIVE_SURFACES:
                continue
            text = content.strip()
            if text.startswith("/"):
                continue
            if any(p.search(text) for p in _OPTOUT_PATTERNS):
                continue
            if any(p.search(text) for p in _THIRD_PARTY_PATTERNS):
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
            results.append(CandidateProposal(
                fingerprint=fp,
                source="recent_sessions",
                title=f"Offener Punkt aus Chat: {format_preview_snippet(text, max_len=70)}",
                reason=f"Weil du kürzlich sagtest: „{snippet}“ — kein passender Cronjob gefunden.",
                suggested_action="Falls gewünscht, bitte Ares im Chat um eine passende Erinnerung oder einen Watcher.",
                match_text=text,
            ))
        return results, None

    # ── Source 3: optional read-only MCP allowlist ────────────────────────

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
                title=f"Hinweis aus {server} ({tool})",
                reason=f"Read-only Abruf von `{server}:{tool}` lieferte neue Einträge: {snippet}",
                suggested_action=f"Prüfe die Details über `{server}` im Chat oder ignoriere den Eintrag.",
                match_text=f"{server} {tool} {snippet}",
            ))
        return results, errors

    def _format_notification_digest(self, created_ids: list[int]) -> str:
        items = [self._store.get_proposal(pid) for pid in created_ids]
        valid = [it for it in items if it is not None]
        if not valid:
            return ""
        lines = [f"**hermes-proactive Radar ({len(valid)} neue Vorschläge):**"]
        for it in valid:
            lines.append(f"- `#{it['id']}` **{it['title']}** — {it['reason']}")
        lines.append("Nutze `/proact inbox` zum Prüfen, Annehmen oder dauerhaft Ablehnen.")
        return "\n".join(lines)


def _was_handled_in_turn(
    messages: tuple[tuple[int, str, str, str], ...] | list[tuple[int, str, str, str]],
    *,
    user_msg_id: int,
    trusted_prefixes: tuple[str, ...],
) -> bool:
    """Return True if the assistant turn right after *user_msg_id* successfully scheduled or
    saved a reminder via ``cronjob_manage`` or a trusted reminder tool (e.g. ``family-brain``).
    """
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


def _is_covered_by_existing_job(text: str, jobs: list[dict[str, Any]], *, threshold: float) -> bool:
    for job in jobs:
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
