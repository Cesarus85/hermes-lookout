"""Modul 3: Anti-noise delivery gate for agent-backed cron runs.

Applies exclusively when ``ctx.current_cron_execution()`` is active:
1. Repeat suppression (N identical normalized outputs -> one pause notice, then ``[SILENT]``).
2. Quiet hours + per-target daily budget with atomic ``BEGIN IMMEDIATE`` reservation.
3. Held-update digest appended to the next allowed delivery (nothing silently lost).

Interactive chat turns are never touched, and failure/error/one-shot runs always bypass.
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from .config import ProactiveConfig
from .normalize import (
    fingerprint_text,
    is_failure_response,
    is_oneshot_job_record,
    is_silent_response,
    read_cron_jobs_snapshot,
)
from .store import HeldItem, ProactiveStore, format_timestamp, local_day_start_timestamp


class DeliveryGate:
    """Anti-noise gate for agent-backed cron deliveries."""

    def __init__(
        self,
        *,
        store: ProactiveStore,
        get_config: Callable[[], ProactiveConfig],
        cron_execution_provider: Callable[[], Any],
        delivery_platforms_provider: Callable[[Optional[str]], Optional[Sequence[str]]],
        tool_error_provider: Callable[[str], bool],
        hermes_home_provider: Optional[Callable[[], Path]] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._store = store
        self._get_config = get_config
        self._cron_execution_provider = cron_execution_provider
        self._delivery_platforms_provider = delivery_platforms_provider
        self._tool_error_provider = tool_error_provider
        self._hermes_home_provider = hermes_home_provider or _default_hermes_home
        self._now_provider = now_provider or (lambda: datetime.now().astimezone())
        self._shadow_streaks: dict[str, tuple[str, int]] = {}

    def transform_cron_output(
        self,
        *,
        response_text: str,
        session_id: str = "",
        platform: str = "",
    ) -> Optional[str]:
        """Rewrite or pass through a finished cron run reply.

        Returns ``None`` to keep the original text unchanged, or a replacement string
        (such as ``"[SILENT]"`` or the text plus pause/digest footer).
        """
        execution = self._cron_execution_provider()
        if execution is None:
            return None

        cfg = self._get_config()
        if cfg.is_off or not cfg.delivery_gate.enabled:
            return None

        if not response_text or not response_text.strip():
            return None

        job_id = str(getattr(execution, "job_id", "") or "")
        job_name = str(getattr(execution, "job_name", "") or job_id or "cron-job")
        if not job_id:
            return None

        if is_silent_response(response_text):
            if not cfg.is_shadow:
                self._store.reset_repeat_streak(job_id)
                target_key = self._resolve_target_key(job_id=job_id, fallback_platform=platform)
                if not (cfg.delivery_gate.bypass_oneshots and self._is_oneshot_job(job_id)):
                    self._store.record_delivery_suppression(
                        target_key=target_key,
                        job_id=job_id,
                        job_name=job_name,
                        state="silent",
                        reason="self_silent",
                        now_ts=int(self._now_provider().timestamp()),
                    )
            else:
                self._shadow_streaks.pop(job_id, None)
            return None

        # Hard fail-open bypasses: never suppress failures or turns with observed tool errors.
        if is_failure_response(response_text) or self._tool_error_provider(session_id):
            self._store.reset_repeat_streak(job_id)
            return None

        gate_cfg = cfg.delivery_gate
        now_dt = self._now_provider()
        now_ts = int(now_dt.timestamp())
        day_start = local_day_start_timestamp(now_dt)
        target_key = self._resolve_target_key(job_id=job_id, fallback_platform=platform)
        is_oneshot = gate_cfg.bypass_oneshots and self._is_oneshot_job(job_id)

        output = response_text
        modified = False

        # ── Step 1: Repeat suppression (skipped for one-shot jobs) ────────
        repeat_notice = ""
        if not is_oneshot:
            fp = fingerprint_text(response_text, strip_numbers=gate_cfg.ignore_numbers_in_repeats)
            if cfg.is_shadow:
                prev_fp, prev_cnt = self._shadow_streaks.get(job_id, ("", 0))
                if prev_fp != fp:
                    current = next((r for r in self._store.list_repeat_streaks() if r["job_id"] == job_id), None)
                    prev_cnt = int(current["streak_count"]) if (current and current["last_fingerprint"] == fp) else 0
                projected = prev_cnt + 1
                self._shadow_streaks[job_id] = (fp, projected)
                if projected >= gate_cfg.repeat_threshold:
                    self._store.log_shadow_event(
                        kind="repeat_guard_shadow",
                        session_id=session_id,
                        job_id=job_id,
                        target_key=target_key,
                        summary=f"Would apply repeat guard for '{job_name}' (streak {projected}/{gate_cfg.repeat_threshold})",
                        limit=cfg.shadow_log_limit,
                        now_ts=now_ts,
                    )
            else:
                streak, should_notify = self._store.record_repeat_observation(
                    job_id=job_id,
                    job_name=job_name,
                    fingerprint=fp,
                    threshold=gate_cfg.repeat_threshold,
                    now_ts=now_ts,
                )
                if streak > gate_cfg.repeat_threshold:
                    self._store.record_delivery_suppression(
                        target_key=target_key,
                        job_id=job_id,
                        job_name=job_name,
                        state="muted",
                        reason="repeat",
                        now_ts=now_ts,
                    )
                    return "[SILENT]"
                if should_notify:
                    repeat_notice = (
                        f"— *hermes-lookout:* `{job_name}` returned the same result {streak}× in a row. "
                        f"Further identical updates will be muted (`hermes cron pause {job_id}`)."
                    )
                    output = f"{output}\n\n{repeat_notice}"
                    modified = True

        # ── Step 2: Quiet hours & per-target daily budget ─────────────────
        if is_oneshot:
            return output if modified else None

        is_quiet = bool(gate_cfg.quiet_hours and gate_cfg.quiet_hours.contains(now_dt.hour, now_dt.minute))
        decision = self._store.evaluate_delivery(
            target_key=target_key,
            job_id=job_id,
            job_name=job_name,
            body=output if repeat_notice else response_text,
            daily_cap=gate_cfg.daily_cap_per_target,
            is_quiet=is_quiet,
            max_hold_hours=gate_cfg.max_hold_hours,
            max_digest_items=gate_cfg.max_digest_items,
            local_day_start_ts=day_start,
            commit_changes=not cfg.is_shadow,
            now_ts=now_ts,
        )

        if decision.action == "hold":
            if cfg.is_shadow:
                self._store.log_shadow_event(
                    kind=f"delivery_hold_{decision.reason}_shadow",
                    session_id=session_id,
                    job_id=job_id,
                    target_key=target_key,
                    summary=(
                        f"Would hold '{job_name}' for {target_key} "
                        f"(reason={decision.reason}, sent_today={decision.sent_today}/{gate_cfg.daily_cap_per_target})"
                    ),
                    limit=cfg.shadow_log_limit,
                    now_ts=now_ts,
                )
                return None
            return "[SILENT]"

        if not cfg.is_shadow and (decision.held_items or decision.expired_count > 0):
            digest_block = _format_held_digest(decision.held_items, decision.expired_count)
            if digest_block:
                output = f"{output}\n\n{digest_block}"
                modified = True

        return output if modified else None

    def _resolve_target_key(self, *, job_id: str, fallback_platform: str) -> str:
        try:
            platforms = self._delivery_platforms_provider(job_id)
        except Exception:
            platforms = None
        if platforms:
            cleaned = sorted({str(p).strip().lower() for p in platforms if str(p).strip()})
            if cleaned:
                return ",".join(cleaned)
        # Resolve target from read-only cron/jobs.json when PluginContext has no delivery helper.
        for job in read_cron_jobs_snapshot(self._hermes_home_provider()):
            if str(job.get("id") or "") == job_id:
                deliver = str(job.get("deliver") or "").strip().lower()
                if deliver in {"", "origin"}:
                    origin = job.get("origin")
                    if isinstance(origin, dict) and str(origin.get("platform") or "").strip():
                        return str(origin["platform"]).strip().lower()
                elif deliver:
                    return deliver.split(":", 1)[0]
                break
        if fallback_platform and fallback_platform.strip().lower() != "cron":
            return fallback_platform.strip().lower()
        return f"default:{job_id}"

    def _is_oneshot_job(self, job_id: str) -> bool:
        jobs = read_cron_jobs_snapshot(self._hermes_home_provider())
        for job in jobs:
            if str(job.get("id") or "") == job_id:
                return is_oneshot_job_record(job)
        return False


def _format_held_digest(items: Sequence[HeldItem], expired_count: int) -> str:
    lines: list[str] = []
    if items:
        lines.append(f"---\n**Also held earlier ({len(items)}):**")
        for item in items:
            ts = format_timestamp(item.created_at)
            snippet = " ".join(item.body.split())
            if len(snippet) > 160:
                snippet = snippet[:157] + "…"
            lines.append(f"- **{item.job_name}** ({ts}, {item.reason}): {snippet}")
    if expired_count > 0:
        lines.append(f"*(Note: {expired_count} older held update(s) expired before delivery.)*")
    return "\n".join(lines)


def _default_hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()
