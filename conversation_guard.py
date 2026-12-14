"""Module 1: Conversational proactivity, duplicate/decline guard, approval fallback,
and local-model phantom-schedule detection.

All behaviour is strictly gated by ``ProactiveConfig.mode`` and never mutates
``SOUL.md``, ``MEMORY.md``, or ``cron/jobs.json``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import sys
import threading
import time
from typing import Any, Callable, Mapping, Optional

from .config import PASSIVE_SURFACES, ProactiveConfig
from .normalize import (
    canonicalize_schedule,
    date_markers_conflict,
    detect_dangling_schedule_announcement,
    detect_phantom_schedule_claim,
    extract_canonical_date_markers,
    fingerprint_text,
    format_preview_snippet,
    normalize_text,
    read_cron_jobs_snapshot,
    text_similarity,
)
from .store import ProactiveStore, format_timestamp

PROACTIVE_GUIDANCE_SECTION_ID = "hermes-lookout.scheduling-guidance"

# Evaluated guidance derived from NousResearch/hermes-agent#158538 (AtlasOmnia / Cesarus85 findings).
PROACTIVE_GUIDANCE_TEXT = (
    "Proactive scheduling rules:\n"
    "- Source-of-truth hierarchy: for fixed-time appointments (date + time/location: doctor, haircut, "
    "training, meetings, travel), prefer the user's Calendar FIRST whenever a calendar tool/skill is "
    "available. Use Family Brain / notes / task vaults for unscheduled tasks or projects, and "
    "`cronjob_manage` only for proactive reminders or recurring watchers.\n"
    "- Before creating a cron reminder/watcher, call `cronjob_manage(action='list')` and update any "
    "matching job instead of creating a duplicate.\n"
    "- Do NOT create jobs for casual mentions, hypotheticals, other people's plans, finished items, "
    "existing routines, general questions, or opted-out topics — a mention is NOT a scheduling request "
    "unless the user asks or needs follow-up on their own obligation.\n"
    "- Recurring watchers must include a `[SILENT]` no-change rule and end condition, preferring "
    "`monitor_script` / `monitor_url` for zero-token idle ticks.\n"
    "- Never claim you scheduled or created a reminder unless the tool succeeded in this turn."
)

_EXPLICIT_DENY_CHOICES = frozenset({
    "deny", "denied", "reject", "rejected", "no", "decline", "declined", "user_deny",
})
_TOOL_ERROR_MARKERS = ("\"success\": false", "\"error\":", "traceback (most recent call last)", "error:")


@dataclass
class PendingProposal:
    fingerprint: str
    target_key: str
    schedule_norm: str
    prompt_norm: str
    summary: str
    action: str
    created_at: float
    tool_call_id: str = ""
    session_id: str = ""


_READ_ONLY_TOOL_SUFFIXES = (
    "_list", "_get", "_read", "_search", "_find", "_query", "_status", "_view", "_show", "_info",
)


@dataclass
class TurnTracker:
    cron_mutated: bool = False
    external_reminder_mutated: bool = False
    has_tool_error: bool = False
    updated_at: float = field(default_factory=time.monotonic)


class ConversationGuard:
    """Implements Module 1 hooks and prompt section with zero external state writes."""

    def __init__(
        self,
        *,
        store: ProactiveStore,
        get_config: Callable[[], ProactiveConfig],
        hermes_home_provider: Optional[Callable[[], Path]] = None,
        native_cards_detector: Optional[Callable[[], bool]] = None,
        surface_provider: Optional[Callable[[], str]] = None,
        in_cron_provider: Optional[Callable[[], bool]] = None,
        delegated_child_provider: Optional[Callable[[], bool]] = None,
    ) -> None:
        self._store = store
        self._get_config = get_config
        self._hermes_home_provider = hermes_home_provider or _default_hermes_home
        self._native_cards_detector = native_cards_detector or detect_native_schedule_cards
        self._surface_provider = surface_provider or (lambda: "")
        self._in_cron_provider = in_cron_provider or (lambda: False)
        self._delegated_child_provider = delegated_child_provider or (lambda: False)
        self._lock = threading.RLock()
        self._pending: dict[str, PendingProposal] = {}
        self._turns: dict[str, TurnTracker] = {}

    def clear_runtime_state(self) -> None:
        with self._lock:
            self._pending.clear()
            self._turns.clear()

    # ── System prompt section ─────────────────────────────────────────────

    def build_system_prompt_section(self, session_info: Mapping[str, Any]) -> str:
        cfg = self._get_config()
        if not cfg.is_active or not cfg.conversation_guard.enabled or not cfg.conversation_guard.inject_guidance:
            return ""
        if self._in_cron_provider() or self._delegated_child_provider():
            return ""
        if session_info.get("parent_session_id"):
            return ""
        if not self._is_interactive_surface(session_info):
            return ""
        if self._native_cards_detector():
            # Upstream PR #158289 already injects its own gated proactive prompt line.
            return ""
        return PROACTIVE_GUIDANCE_TEXT

    # ── Turn lifecycle tracking ───────────────────────────────────────────

    def on_session_start(self, *, session_id: str = "", **kwargs: Any) -> None:
        if session_id:
            with self._lock:
                self._turns[session_id] = TurnTracker()
                self._prune_caches()

    def on_session_end(self, *, session_id: str = "", **kwargs: Any) -> None:
        if session_id:
            with self._lock:
                self._turns.pop(session_id, None)

    def has_observed_tool_error(self, session_id: str = "", task_id: str = "") -> bool:
        with self._lock:
            for key in (session_id, task_id):
                if key and key in self._turns and self._turns[key].has_tool_error:
                    return True
        return False

    def reset_turn_flags(self, session_id: str = "", task_id: str = "") -> None:
        with self._lock:
            for key in (session_id, task_id):
                if key:
                    self._turns.pop(key, None)

    # ── pre_tool_call ─────────────────────────────────────────────────────

    def on_pre_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Optional[Mapping[str, Any]] = None,
        task_id: str = "",
        **kwargs: Any,
    ) -> Optional[dict[str, str]]:
        cfg = self._get_config()
        if cfg.is_off or not cfg.conversation_guard.enabled:
            return None
        if tool_name != "cronjob_manage":
            return None
        if self._in_cron_provider() or self._delegated_child_provider():
            return None

        payload = args if isinstance(args, Mapping) else {}
        action = str(payload.get("action") or "").strip().lower()
        if action not in {"create", "update"}:
            return None

        session_id = str(kwargs.get("session_id") or task_id or "")
        tool_call_id = str(kwargs.get("tool_call_id") or "")
        platform = str(kwargs.get("platform") or self._surface_provider() or "").strip().lower()
        if platform in PASSIVE_SURFACES:
            return None

        name = str(payload.get("name") or "").strip()
        prompt = str(payload.get("prompt") or "").strip()
        script = str(payload.get("script") or "").strip()
        monitor_script = str(payload.get("monitor_script") or "").strip()
        monitor_url = str(payload.get("monitor_url") or "").strip()
        workdir = str(payload.get("workdir") or "").strip()
        no_agent = bool(payload.get("no_agent"))
        repeat_raw = payload.get("repeat")
        schedule_raw = payload.get("schedule") or ""
        schedule_norm = canonicalize_schedule(schedule_raw)
        deliver = str(payload.get("deliver") or "origin").strip().lower()
        target_key = f"{platform}:{deliver}" if platform else deliver
        material_text = f"{name}\n{prompt}\n{script}".strip() or str(schedule_raw)
        prompt_norm = normalize_text(material_text, strip_numbers=True)
        fp = fingerprint_text(f"{schedule_norm}|{material_text}", strip_numbers=True)
        summary = (name or prompt[:80] or script or schedule_norm or "scheduled job").strip()

        # 0. Pre-flight validation of referenced script / monitor_script paths (read-only)
        script_err = _validate_cron_script_fields(
            no_agent=no_agent,
            script=script,
            monitor_script=monitor_script,
            workdir=workdir,
            hermes_home=self._hermes_home_provider(),
            action=action,
        )
        if script_err is not None:
            if cfg.is_shadow:
                self._store.log_shadow_event(
                    kind="invalid_script_shadow",
                    session_id=session_id,
                    target_key=target_key,
                    summary=f"Would block cronjob {action} due to invalid script: {script_err}",
                    detail={"script": script, "monitor_script": monitor_script},
                    limit=cfg.shadow_log_limit,
                )
                return None
            return {
                "action": "block",
                "message": (
                    f"{script_err} Verify or create the script file first before calling "
                    "cronjob_manage, and do not claim the job was scheduled."
                ),
            }

        # 1. Duplicate check against read-only cron/jobs.json
        if cfg.conversation_guard.duplicate_veto and action == "create":
            duplicate = self._find_duplicate_job(
                name=name,
                prompt=prompt,
                script=script,
                schedule_norm=schedule_norm,
                threshold=cfg.conversation_guard.similarity_threshold,
            )
            if duplicate is not None:
                dup_id = str(duplicate.get("id") or "?")
                dup_name = str(duplicate.get("name") or dup_id)
                dup_state = "active" if duplicate.get("enabled", True) else "paused"
                if cfg.is_shadow:
                    self._store.log_shadow_event(
                        kind="duplicate_veto_shadow",
                        session_id=session_id,
                        job_id=dup_id,
                        target_key=target_key,
                        summary=f"Would veto duplicate of {dup_state} job '{dup_name}' ({dup_id})",
                        detail={"proposed_name": name, "schedule": schedule_norm},
                        limit=cfg.shadow_log_limit,
                    )
                    return None
                return {
                    "action": "block",
                    "message": (
                        f"A matching {dup_state} job already exists: '{dup_name}' (id: {dup_id}). "
                        "Do not create a duplicate or retry this create call; briefly tell the user "
                        "about the existing job or ask if they want to update or resume it."
                    ),
                }

        # 2. Decline memory check (only block creating new jobs; edits to existing jobs stay allowed)
        if cfg.conversation_guard.decline_veto and action == "create":
            declined = self._store.find_matching_decline(
                fingerprint=fp,
                prompt_text=material_text,
                summary_text=summary,
                target_key=target_key,
                similarity_threshold=cfg.conversation_guard.similarity_threshold,
            )
            if declined is not None:
                when = format_timestamp(int(declined["created_at"]))
                if cfg.is_shadow:
                    self._store.log_shadow_event(
                        kind="decline_veto_shadow",
                        session_id=session_id,
                        target_key=target_key,
                        summary=f"Would veto previously declined proposal '{summary}' (declined {when})",
                        detail={"decline_id": declined["id"]},
                        limit=cfg.shadow_log_limit,
                    )
                    return None
                return {
                    "action": "block",
                    "message": (
                        f"The user previously declined a matching scheduled job on {when} "
                        f"('{declined['summary']}'). Do not re-propose or retry it unless the user "
                        "explicitly asks to schedule it now; end your turn cleanly."
                    ),
                }

        # 3. Fallback approval gate (only when Core does not yet ship native #158289 schedule cards)
        if cfg.conversation_guard.require_approval_fallback and not self._native_cards_detector():
            if cfg.is_shadow:
                self._store.log_shadow_event(
                    kind="approval_gate_shadow",
                    session_id=session_id,
                    target_key=target_key,
                    summary=f"Would request approval before {action}: '{summary}' ({schedule_norm or schedule_raw})",
                    detail={"action": action, "deliver": deliver},
                    limit=cfg.shadow_log_limit,
                )
                return None

            proposal = PendingProposal(
                fingerprint=fp,
                target_key=target_key,
                schedule_norm=schedule_norm,
                prompt_norm=prompt_norm,
                summary=summary,
                action=action,
                created_at=time.monotonic(),
                tool_call_id=tool_call_id,
                session_id=session_id,
            )
            with self._lock:
                for key in filter(None, (tool_call_id, task_id, session_id)):
                    self._pending[key] = proposal
                self._prune_caches()

            verb = "Schedule this job?" if action == "create" else "Change this job?"
            mode_line = _format_job_mode(
                no_agent=no_agent,
                script=script,
                monitor_script=monitor_script,
                monitor_url=monitor_url,
            )
            sched_line = _format_schedule_line(schedule_raw, repeat_raw)
            deliver_line = f"{deliver} (all connected channels!)" if deliver == "all" else deliver
            preview_prompt = format_preview_snippet(prompt, max_len=160)
            if not preview_prompt:
                preview_prompt = f"runs script `{Path(script).name}`" if script else "(unchanged)"
            return {
                "action": "approve",
                "message": (
                    f"{verb}\n"
                    f"- Name: {summary}\n"
                    f"- Mode: {mode_line}\n"
                    f"- Schedule: {sched_line}\n"
                    f"- Delivery: {deliver_line}\n"
                    f"- Task: {preview_prompt}"
                ),
            }

        return None

    # ── post_approval_response ────────────────────────────────────────────

    def on_post_approval_response(self, **kwargs: Any) -> None:
        cfg = self._get_config()
        if cfg.is_off or not cfg.conversation_guard.enabled or not cfg.conversation_guard.decline_veto:
            return

        choice = str(kwargs.get("choice") or "").strip().lower()
        tool_call_id = str(kwargs.get("tool_call_id") or "")
        session_id = str(kwargs.get("session_id") or kwargs.get("session_key") or "")

        proposal: Optional[PendingProposal] = None
        with self._lock:
            if tool_call_id and tool_call_id in self._pending:
                proposal = self._pending.pop(tool_call_id)
                for k in [k for k, v in self._pending.items() if v is proposal]:
                    self._pending.pop(k, None)
            elif session_id and session_id in self._pending:
                candidate = self._pending[session_id]
                # Avoid popping an unrelated overlapping call whose tool_call_id differs.
                if not tool_call_id or not candidate.tool_call_id or candidate.tool_call_id == tool_call_id:
                    proposal = self._pending.pop(session_id)
                    for k in [k for k, v in self._pending.items() if v is proposal]:
                        self._pending.pop(k, None)

        # Support structured single/batched schedule cards even when a pending proposal was
        # also tracked for this tool call or session (M14).
        raw_jobs = kwargs.get("jobs")
        if isinstance(raw_jobs, (list, tuple)) and raw_jobs:
            kind = str(kwargs.get("kind") or "").lower()
            pattern_key = str(kwargs.get("pattern_key") or "").lower()
            if kind in {"", "schedule", "schedule_edit"} or "cron" in pattern_key or proposal is not None:
                declined_items: list[PendingProposal] = []
                seen_batch_keys: set[tuple[str, str]] = set()
                for entry in raw_jobs:
                    if not isinstance(entry, Mapping):
                        continue
                    explicitly_unchecked = (
                        entry.get("include") is False
                        or entry.get("selected") is False
                        or entry.get("approved") is False
                    )
                    if choice not in _EXPLICIT_DENY_CHOICES and not explicitly_unchecked:
                        continue
                    jname = str(entry.get("name") or entry.get("title") or "").strip()
                    jprompt = str(entry.get("prompt") or entry.get("description") or "").strip()
                    jdesc = f"{jname}: {jprompt}".strip(": ") if (jname and jprompt) else (jname or jprompt)
                    if not jdesc:
                        continue
                    jfp = fingerprint_text(jdesc, strip_numbers=True)
                    jsched = canonicalize_schedule(entry.get("schedule"))
                    dedup_key = (jfp, jsched)
                    if dedup_key in seen_batch_keys:
                        continue
                    seen_batch_keys.add(dedup_key)
                    declined_items.append(PendingProposal(
                        fingerprint=jfp,
                        target_key="*",
                        schedule_norm=jsched,
                        prompt_norm=normalize_text(jprompt or jdesc, strip_numbers=True),
                        summary=(jname or jdesc)[:120],
                        action="create",
                        created_at=time.monotonic(),
                    ))
                for item in declined_items:
                    if cfg.is_shadow:
                        self._store.log_shadow_event(
                            kind="decline_recorded_shadow",
                            session_id=session_id,
                            target_key=item.target_key,
                            summary=f"Would remember decline for '{item.summary}'",
                            limit=cfg.shadow_log_limit,
                        )
                    else:
                        self._store.record_decline(
                            fingerprint=item.fingerprint,
                            target_key=item.target_key,
                            schedule_norm=item.schedule_norm,
                            prompt_norm=item.prompt_norm,
                            summary=item.summary,
                            expire_days=cfg.conversation_guard.decline_expire_days,
                            reason=f"denied:{choice or 'unchecked'}",
                        )
                return

        if choice not in _EXPLICIT_DENY_CHOICES:
            return

        if proposal is None:
            pattern_key = str(kwargs.get("pattern_key") or "").lower()
            kind = str(kwargs.get("kind") or "").lower()
            if kind not in {"schedule", "schedule_edit"} and "cron" not in pattern_key:
                return
            desc = str(kwargs.get("description") or kwargs.get("command") or "").strip()
            if not desc:
                return
            proposal = PendingProposal(
                fingerprint=fingerprint_text(desc, strip_numbers=True),
                target_key="*",
                schedule_norm="",
                prompt_norm=normalize_text(desc, strip_numbers=True),
                summary=desc[:120],
                action="create",
                created_at=time.monotonic(),
            )

        if cfg.is_shadow:
            self._store.log_shadow_event(
                kind="decline_recorded_shadow",
                session_id=session_id,
                target_key=proposal.target_key,
                summary=f"Would remember decline for '{proposal.summary}'",
                limit=cfg.shadow_log_limit,
            )
            return

        self._store.record_decline(
            fingerprint=proposal.fingerprint,
            target_key=proposal.target_key,
            schedule_norm=proposal.schedule_norm,
            prompt_norm=proposal.prompt_norm,
            summary=proposal.summary,
            expire_days=cfg.conversation_guard.decline_expire_days,
            reason=f"denied:{choice}",
        )

    # ── post_tool_call ────────────────────────────────────────────────────

    def on_post_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Optional[Mapping[str, Any]] = None,
        result: Any = "",
        task_id: str = "",
        **kwargs: Any,
    ) -> None:
        session_id = str(kwargs.get("session_id") or "")
        result_str = result if isinstance(result, str) else json.dumps(result, default=str)
        low = result_str.lower()
        errored = _looks_like_tool_error(result_str, low)

        with self._lock:
            keys = [k for k in (session_id, task_id) if k] or ["__default__"]
            for key in keys:
                tracker = self._turns.setdefault(key, TurnTracker())
                tracker.updated_at = time.monotonic()
                if errored:
                    tracker.has_tool_error = True

        if errored:
            return

        # Recognize legitimate external reminder/task tools (e.g. family-brain) so the
        # phantom-schedule guard does not false-positive when a real reminder was saved there.
        cfg = self._get_config()
        if tool_name != "cronjob_manage":
            if _is_trusted_reminder_mutation(tool_name, args, cfg.conversation_guard.trusted_reminder_tool_prefixes):
                with self._lock:
                    for key in ([k for k in (session_id, task_id) if k] or ["__default__"]):
                        tracker = self._turns.setdefault(key, TurnTracker())
                        tracker.external_reminder_mutated = True
                        tracker.updated_at = time.monotonic()
            return

        payload = args if isinstance(args, Mapping) else {}
        action = str(payload.get("action") or "").strip().lower()
        if action not in {"create", "update"}:
            return

        parsed = _safe_json_dict(result_str)
        if parsed is not None and (parsed.get("success") is False or parsed.get("proposed") is True):
            return

        with self._lock:
            for key in ([k for k in (session_id, task_id) if k] or ["__default__"]):
                tracker = self._turns.setdefault(key, TurnTracker())
                tracker.cron_mutated = True
                tracker.updated_at = time.monotonic()

        # Audit user-confirmed created jobs inside plugin-data only (never touches cron/jobs.json)
        if action == "create":
            if not cfg.is_off:
                job_id = str((parsed or {}).get("job_id") or "")
                job_name = str((parsed or {}).get("name") or payload.get("name") or job_id)
                sched = str((parsed or {}).get("schedule") or payload.get("schedule") or "")
                deliver = str((parsed or {}).get("deliver") or payload.get("deliver") or "origin")
                if job_id:
                    self._store.record_created_job(
                        job_id=job_id,
                        name=job_name,
                        schedule=sched,
                        deliver=deliver,
                        session_id=session_id or task_id,
                    )

    # ── Phantom-schedule guard (interactive turns only) ───────────────────

    def check_phantom_schedule(
        self,
        *,
        response_text: str,
        session_id: str = "",
        task_id: str = "",
        platform: str = "",
    ) -> Optional[str]:
        cfg = self._get_config()
        if cfg.is_off or not cfg.conversation_guard.enabled or not cfg.conversation_guard.phantom_claim_guard:
            return None
        if self._in_cron_provider() or self._delegated_child_provider():
            return None
        if (platform or self._surface_provider() or "").strip().lower() in PASSIVE_SURFACES:
            return None

        mutated = False
        with self._lock:
            for key in filter(None, (session_id, task_id, "__default__")):
                tracker = self._turns.get(key)
                if tracker is not None and (tracker.cron_mutated or tracker.external_reminder_mutated):
                    mutated = True
                    break
            # Clear turn tracker after inspecting the finished turn
            if session_id:
                self._turns.pop(session_id, None)
            if task_id:
                self._turns.pop(task_id, None)
            self._turns.pop("__default__", None)

        if mutated:
            return None

        claimed_sentence = detect_phantom_schedule_claim(response_text)
        dangling_sentence = None if claimed_sentence is not None else detect_dangling_schedule_announcement(response_text)
        matched = claimed_sentence or dangling_sentence
        if matched is None:
            return None

        is_dangling = claimed_sentence is None
        if cfg.is_shadow:
            self._store.log_shadow_event(
                kind="dangling_schedule_shadow" if is_dangling else "phantom_claim_shadow",
                session_id=session_id,
                target_key=platform,
                summary=(
                    f"Detected dangling schedule announcement: {matched}"
                    if is_dangling
                    else f"Detected unbacked schedule claim: {matched}"
                ),
                limit=cfg.shadow_log_limit,
            )
            return None

        if is_dangling:
            notice = (
                "\n\n> **Note (hermes-lookout):** The announced job was **not** created in "
                "this turn (the model stopped before calling `cronjob_manage`). Reply "
                "\"continue\" or retry the step."
            )
        else:
            notice = (
                "\n\n> **Note (hermes-lookout):** No scheduled job was actually saved in Hermes "
                "during this turn (`cronjob_manage` was not executed). Check `/cron list` or ask "
                "again if you want me to create it."
            )
        return response_text + notice

    # ── Helpers ───────────────────────────────────────────────────────────

    def _is_interactive_surface(self, session_info: Mapping[str, Any]) -> bool:
        for key in ("surface", "platform", "source"):
            val = str(session_info.get(key) or "").strip().lower()
            if val in PASSIVE_SURFACES:
                return False
        live_surface = str(self._surface_provider() or "").strip().lower()
        if live_surface in PASSIVE_SURFACES:
            return False
        return True

    def _find_duplicate_job(
        self,
        *,
        name: str,
        prompt: str,
        script: str = "",
        schedule_norm: str,
        threshold: float,
    ) -> Optional[dict[str, Any]]:
        hermes_home = self._hermes_home_provider()
        jobs = read_cron_jobs_snapshot(hermes_home)
        candidate_text = f"{name}\n{prompt}".strip()
        candidate_dates = extract_canonical_date_markers(candidate_text)
        candidate_script = _normalize_script_cmd(script, hermes_home=hermes_home)
        for job in jobs:
            if _is_completed_job(job):
                continue
            existing_name = str(job.get("name") or "")
            existing_prompt = str(job.get("prompt") or "")
            existing_script = _normalize_script_cmd(str(job.get("script") or ""), hermes_home=hermes_home)
            existing_sched = canonicalize_schedule(job.get("schedule"))
            existing_text = f"{existing_name}\n{existing_prompt}".strip()

            if name and existing_name:
                name_exact = normalize_text(name, strip_numbers=False)
                exist_exact = normalize_text(existing_name, strip_numbers=False)
                if name_exact == exist_exact:
                    return job
                # Explicitly numbered sibling jobs (e.g. "Report 1" vs "Report 2") are distinct jobs
                if normalize_text(name, strip_numbers=True) == normalize_text(existing_name, strip_numbers=True):
                    continue
            if candidate_script and existing_script and candidate_script == existing_script:
                return job
            if candidate_dates[0] and existing_text:
                existing_dates = extract_canonical_date_markers(existing_text)
                if date_markers_conflict(candidate_dates, existing_dates):
                    continue
            if prompt and existing_prompt:
                sim = text_similarity(prompt, existing_prompt)
                if sim >= threshold:
                    return job
                if schedule_norm and existing_sched and schedule_norm == existing_sched and sim >= max(0.60, threshold - 0.15):
                    return job
            if candidate_text and existing_text and text_similarity(candidate_text, existing_text) >= threshold:
                return job
        return None

    def _prune_caches(self) -> None:
        cutoff = time.monotonic() - 1800.0
        for mapping in (self._pending, self._turns):
            stale = [k for k, v in mapping.items() if getattr(v, "created_at", getattr(v, "updated_at", 0.0)) < cutoff]
            for k in stale:
                mapping.pop(k, None)


def _default_hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def detect_native_schedule_cards() -> bool:
    """Return True if Hermes core already ships PR #158289 native schedule cards.

    Checks ``approval.gate`` / ``tools.cronjob_consent`` (PR #158289) as well as legacy
    ``tools.approval`` without importing private core modules.
    """
    for mod_name in ("approval.gate", "tools.approval"):
        mod = sys.modules.get(mod_name)
        if mod is not None and callable(getattr(mod, "schedule_card_skip_reason", None)):
            return True
    if "tools.cronjob_consent" in sys.modules:
        return True
    try:
        if importlib.util.find_spec("tools.cronjob_consent") is not None:
            return True
    except Exception:
        pass
    return False


def _normalize_script_cmd(raw: str, *, hermes_home: Optional[Path] = None) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    candidate = _extract_script_candidate_path(text)
    if candidate:
        p = Path(candidate).expanduser()
        if hermes_home is not None and not p.is_absolute():
            for base in (hermes_home, hermes_home / "scripts"):
                resolved = base / p
                if resolved.is_file():
                    try:
                        return str(resolved.resolve()).lower()
                    except OSError:
                        return str(resolved).lower()
        if p.is_absolute() and p.is_file():
            try:
                return str(p.resolve()).lower()
            except OSError:
                pass
        return str(p).lower()
    return " ".join(text.split()).lower()


def _is_completed_job(job: Mapping[str, Any]) -> bool:
    state = str(job.get("state") or "").strip().lower()
    if state in {"completed", "expired", "retired", "deleted"}:
        return True
    repeat = job.get("repeat")
    if isinstance(repeat, Mapping):
        times = repeat.get("times")
        completed = repeat.get("completed")
        if isinstance(times, int) and isinstance(completed, int) and times > 0 and completed >= times:
            return True
    return False


def _safe_json_dict(raw: str) -> Optional[dict[str, Any]]:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        return None


def _format_job_mode(*, no_agent: bool, script: str, monitor_script: str, monitor_url: str) -> str:
    if no_agent:
        script_name = Path(script).name if script else "script"
        return f"script-only (no_agent) — {script_name}"
    if monitor_script:
        return f"agent + monitor_script ({Path(monitor_script).name})"
    if monitor_url:
        return f"agent + monitor_url ({format_preview_snippet(monitor_url, max_len=60)})"
    if script:
        return f"agent + script ({Path(script).name})"
    return "agent"


def _format_schedule_line(schedule_raw: Any, repeat_raw: Any) -> str:
    base = str(schedule_raw or "(unchanged)").strip()
    if repeat_raw is None or repeat_raw == "":
        return base
    if isinstance(repeat_raw, int):
        if repeat_raw == 1:
            return f"{base} (once)"
        if repeat_raw > 1:
            return f"{base} ({repeat_raw}×)"
        return base
    rep = str(repeat_raw).strip().lower()
    if rep in {"1", "once"}:
        return f"{base} (once)"
    if rep == "forever":
        return f"{base} (recurring)"
    if rep.isdigit():
        return f"{base} ({rep}×)"
    return f"{base} ({rep})"


_TERMINAL_CALENDAR_MUTATION_RE = re.compile(
    r"(?:google_api\.py|gws_bridge\.py|\bgog\b|\bgcalcli\b)[^\n]{0,160}"
    r"\b(?:calendar|cal|events?)\b[^\n]{0,120}\b(?:create|add|insert|update|quick|new|set)\b",
    re.IGNORECASE,
)


def _is_trusted_reminder_mutation(
    tool_name: str,
    args: Optional[Mapping[str, Any]],
    prefixes: tuple[str, ...],
) -> bool:
    name = (tool_name or "").strip().lower()
    if not name:
        return False
    # Recognize skill-backed calendar/reminder CLIs invoked through terminal/execute_code
    # (e.g. google-workspace skill: `google_api.py calendar create ...`).
    if name in {"terminal", "execute_code", "bash", "shell"} and isinstance(args, Mapping):
        cmd_text = str(args.get("command") or args.get("code") or args.get("cmd") or "")
        if cmd_text and _TERMINAL_CALENDAR_MUTATION_RE.search(cmd_text):
            return True
        return False
    if not prefixes:
        return False
    if not any(name.startswith(p) or f"__{p}" in name for p in prefixes):
        return False
    if any(name.endswith(sfx) for sfx in _READ_ONLY_TOOL_SUFFIXES):
        return False
    if isinstance(args, Mapping):
        act = str(args.get("action") or args.get("operation") or "").strip().lower()
        if act in {"list", "get", "read", "search", "status", "view", "show"}:
            return False
    return True


_SHELL_META_RE = re.compile(r"[|;&><$`\n]")
_SCRIPT_EXTENSIONS = (".py", ".sh", ".bash", ".zsh", ".js", ".ts", ".mjs", ".rb", ".pl")
_INTERPRETER_PREFIXES = ("python", "python3", "bash", "sh", "zsh", "node", "ruby", "perl")


def _extract_script_candidate_path(raw: str) -> Optional[str]:
    """Return a filesystem path candidate if ``raw`` references a script file, else None."""
    text = (raw or "").strip()
    if not text or _SHELL_META_RE.search(text):
        return None
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = text.split()
    if not parts:
        return None
    if len(parts) == 1:
        tok = parts[0].strip("'\"")
        if tok.startswith(("/", "~/", "./", "../")) or tok.lower().endswith(_SCRIPT_EXTENSIONS):
            return tok
        return None
    first = Path(parts[0].strip("'\"")).name.lower()
    if any(first == p or first.startswith(p + "3") for p in _INTERPRETER_PREFIXES):
        second = parts[1].strip("'\"")
        if not second.startswith("-") and (
            second.startswith(("/", "~/", "./", "../")) or second.lower().endswith(_SCRIPT_EXTENSIONS)
        ):
            return second
    return None


def _validate_cron_script_fields(
    *,
    no_agent: bool,
    script: str,
    monitor_script: str,
    workdir: str,
    hermes_home: Path,
    action: str,
) -> Optional[str]:
    """Validate script & monitor_script paths strictly read-only before scheduling."""
    if no_agent and action == "create" and not script:
        return "Cronjob with `no_agent=true` requires a `script` path or command."

    for field_name, raw_val in (("script", script), ("monitor_script", monitor_script)):
        if not raw_val:
            continue
        candidate = _extract_script_candidate_path(raw_val)
        if not candidate:
            continue
        p = Path(candidate).expanduser()
        checked_paths: list[Path] = []
        if p.is_absolute():
            checked_paths.append(p)
        else:
            if workdir:
                checked_paths.append(Path(workdir).expanduser() / p)
            checked_paths.append(hermes_home / p)
            checked_paths.append(hermes_home / "scripts" / p)
            checked_paths.append(p)
        if any(cp.is_file() for cp in checked_paths):
            continue
        if any(cp.is_dir() for cp in checked_paths):
            return f"The referenced `{field_name}` path is a directory, not a file: `{candidate}`."
        return f"The referenced `{field_name}` file does not exist: `{candidate}`."
    return None


def _looks_like_tool_error(raw: str, lowered: str) -> bool:
    parsed = _safe_json_dict(raw)
    if parsed is not None:
        if parsed.get("success") is False or parsed.get("error"):
            return True
        return False
    return any(marker in lowered for marker in _TOOL_ERROR_MARKERS)
