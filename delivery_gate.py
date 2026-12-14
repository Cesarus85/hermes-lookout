"""Module 3: Anti-noise delivery gate for agent-backed cron runs.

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
import sys
from typing import Any, Callable, Mapping, Optional, Sequence

from .config import ProactiveConfig, _is_failed_config_read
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
        home_target_provider: Optional[Callable[[str], Optional[tuple[str, Optional[str]]]]] = None,
    ) -> None:
        self._store = store
        self._get_config = get_config
        self._cron_execution_provider = cron_execution_provider
        self._delivery_platforms_provider = delivery_platforms_provider
        self._tool_error_provider = tool_error_provider
        self._hermes_home_provider = hermes_home_provider or _default_hermes_home
        self._now_provider = now_provider or (lambda: datetime.now().astimezone())
        self._home_target_provider = home_target_provider or _default_home_target_provider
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
        target_key, target_verified = self._resolve_target_with_trust(job_id=job_id, fallback_platform=platform)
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
            allow_digest_flush=target_verified,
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
        """Resolve an isolated destination key preserving recipient and thread identity."""
        key, _verified = self._resolve_target_with_trust(job_id=job_id, fallback_platform=fallback_platform)
        return key

    def _resolve_home_key(self, platform_name: str, job_id: str) -> tuple[str, bool]:
        """Resolve dynamic home-channel recipient + thread for bare platform delivery (A08)."""
        plat = str(platform_name or "").strip().lower()
        if not plat:
            return "", False
        try:
            home = self._home_target_provider(plat)
        except Exception:
            home = None
        if home and isinstance(home, tuple) and len(home) >= 1:
            chat_id = str(home[0] or "").strip()
            thread_id = str(home[1] or "").strip() if len(home) >= 2 and home[1] is not None else ""
            if chat_id:
                key = f"{plat}:home:{chat_id}:thread:{thread_id}" if thread_id else f"{plat}:home:{chat_id}"
                return key, True
        return f"{plat}:job:{job_id}", False

    def _resolve_target_with_trust(self, *, job_id: str, fallback_platform: str) -> tuple[str, bool]:
        """Resolve ``(target_key, recipient_verified)`` for A08 dynamic home-channel safety.

        Returns ``recipient_verified=True`` only when every target resolves to a concrete chat/thread
        identity (explicit target, origin chat_id, or verified live home channel). Unverified dynamic
        fallbacks (``<platform>:job:<id>``) return ``recipient_verified=False`` so old held snippets
        can never flush across a silent dynamic recipient switch.
        """
        def _normalize_single_target(raw: str, origin_obj: Any = None) -> tuple[str, bool]:
            text = str(raw or "").strip()
            if not text:
                return "", False
            low = text.lower()
            if low in {"local", "none"}:
                return f"{low}:job:{job_id}", False
            if ":" in text:
                plat, rest = text.split(":", 1)
                plat_low = plat.strip().lower()
                rest_clean = rest.strip()
                if not plat_low:
                    return "", False
                if not rest_clean:
                    return self._resolve_home_key(plat_low, job_id)
                key = f"{plat_low}:{rest_clean}"
                # Preserve thread/topic isolation from origin if deliver omits thread suffix.
                if (
                    isinstance(origin_obj, dict)
                    and ":thread:" not in key.lower()
                    and ":topic:" not in key.lower()
                    and str(origin_obj.get("platform") or "").strip().lower() == plat_low
                ):
                    orig_chat = str(
                        origin_obj.get("chat_id")
                        or origin_obj.get("channel_id")
                        or origin_obj.get("target")
                        or ""
                    ).strip()
                    orig_thread = str(
                        origin_obj.get("thread_id")
                        or origin_obj.get("message_thread_id")
                        or origin_obj.get("topic_id")
                        or ""
                    ).strip()
                    if orig_thread and (not orig_chat or orig_chat == rest_clean):
                        key = f"{key}:thread:{orig_thread}"
                return key, True
            return self._resolve_home_key(low, job_id)

        def _origin_target_key(origin_obj: Any) -> tuple[str, bool]:
            if not isinstance(origin_obj, dict):
                return "", False
            plat = str(origin_obj.get("platform") or "").strip().lower()
            if not plat:
                return "", False
            chat = str(
                origin_obj.get("chat_id")
                or origin_obj.get("channel_id")
                or origin_obj.get("target")
                or ""
            ).strip()
            thread = str(
                origin_obj.get("thread_id")
                or origin_obj.get("message_thread_id")
                or origin_obj.get("topic_id")
                or ""
            ).strip()
            if chat:
                # F01: Mirror Hermes's stale Slack origin thread rule (scheduler_delivery.py:582-598):
                # when a Slack origin chat matches the Slack home chat, its creation-turn thread_id is
                # a session artifact; drop it in favor of the home thread (or top-level).
                if plat == "slack" and thread:
                    try:
                        slack_home = self._home_target_provider("slack")
                    except Exception:
                        slack_home = None
                    if slack_home and str(slack_home[0] or "").strip() == chat:
                        thread = str(slack_home[1] or "").strip() if len(slack_home) >= 2 and slack_home[1] else ""
                return (f"{plat}:{chat}:thread:{thread}" if thread else f"{plat}:{chat}"), True
            return f"{plat}:job:{job_id}", False

        # 1. Prefer concrete recipient/thread info from read-only cron/jobs.json when available.
        for job in read_cron_jobs_snapshot(self._hermes_home_provider()):
            if str(job.get("id") or "") == job_id:
                raw_deliver = job.get("deliver")
                origin = job.get("origin")
                if isinstance(raw_deliver, (list, tuple)):
                    resolved_pairs = [
                        _origin_target_key(origin)
                        if str(entry or "").strip().lower() in {"", "origin"}
                        else _normalize_single_target(str(entry), origin)
                        for entry in raw_deliver
                    ]
                    valid = [(k, v) for k, v in resolved_pairs if k]
                    if valid:
                        keys = sorted({k for k, _v in valid})
                        all_ok = all(v for _k, v in valid)
                        return ",".join(keys), all_ok
                else:
                    deliver = str(raw_deliver or "").strip()
                    if "," in deliver:
                        resolved_pairs = [
                            _origin_target_key(origin)
                            if entry.strip().lower() in {"", "origin"}
                            else _normalize_single_target(entry, origin)
                            for entry in deliver.split(",")
                        ]
                        valid = [(k, v) for k, v in resolved_pairs if k]
                        if valid:
                            keys = sorted({k for k, _v in valid})
                            all_ok = all(v for _k, v in valid)
                            return ",".join(keys), all_ok
                    elif deliver.lower() in {"", "origin"}:
                        orig_key, orig_ok = _origin_target_key(origin)
                        if orig_key:
                            return orig_key, orig_ok
                    else:
                        norm, norm_ok = _normalize_single_target(deliver, origin)
                        if norm:
                            return norm, norm_ok
                break

        # 2. Fall back to Hermes platform provider (resolving live home channel when bare platform).
        try:
            platforms = self._delivery_platforms_provider(job_id)
        except Exception:
            platforms = None
        if platforms:
            resolved_concrete: list[str] = []
            resolved_unverified: list[str] = []
            for p in platforms:
                raw_p = str(p or "").strip()
                if not raw_p:
                    continue
                if ":" in raw_p:
                    plat, rest = raw_p.split(":", 1)
                    if plat.strip() and rest.strip():
                        resolved_concrete.append(f"{plat.strip().lower()}:{rest.strip()}")
                    elif plat.strip():
                        hk, h_ok = self._resolve_home_key(plat.strip().lower(), job_id)
                        if h_ok:
                            resolved_concrete.append(hk)
                        else:
                            resolved_unverified.append(hk)
                else:
                    hk, h_ok = self._resolve_home_key(raw_p.lower(), job_id)
                    if h_ok:
                        resolved_concrete.append(hk)
                    else:
                        resolved_unverified.append(hk)
            if resolved_concrete and not resolved_unverified:
                return ",".join(sorted(set(resolved_concrete))), True
            if resolved_concrete or resolved_unverified:
                parts = sorted(set(resolved_concrete)) + sorted(set(resolved_unverified))
                return ",".join(parts), False

        if fallback_platform and fallback_platform.strip().lower() != "cron":
            norm_fb, fb_ok = _normalize_single_target(fallback_platform)
            if norm_fb:
                return norm_fb, fb_ok
        return f"default:job:{job_id}", False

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


_LEGACY_HOME_TARGET_ENV_VARS: dict[str, str] = {
    "QQBOT_HOME_CHANNEL": "QQ_HOME_CHANNEL",
}


def _default_home_target_provider(platform_name: str) -> Optional[tuple[str, Optional[str]]]:
    """Read-only resolver for Hermes's live platform home channel (chat_id, thread_id) (A08/F01).

    Matches ``cron.scheduler_delivery._get_home_target_chat_id`` and ``_get_home_target_thread_id``:
    - Chat ID precedence: profile-scoped ``<PLATFORM>_HOME_CHANNEL`` (plus legacy alias) ->
      read-only ``config.yaml`` ``platforms.<platform>.home_channel.chat_id``.
    - Thread ID is resolved INDEPENDENTLY of where chat_id came from:
      1. ``TELEGRAM_CRON_THREAD_ID`` (Telegram only),
      2. ``<PLATFORM>_HOME_CHANNEL_THREAD_ID`` (plus legacy alias),
      3. ``config.yaml`` ``home_channel.thread_id`` ONLY when chat_id did not come from env.
    Never reads ``.env`` directly or raw ``os.environ``; fails closed (returns ``None``) on
    broken secret_scope or ``FailedConfigRead``.
    """
    plat = str(platform_name or "").strip().lower()
    if not plat or not plat.replace("_", "").replace("-", "").isalnum():
        return None
    env_var = f"{plat.upper().replace('-', '_')}_HOME_CHANNEL"
    legacy_var = _LEGACY_HOME_TARGET_ENV_VARS.get(env_var, "")

    scope_mod = sys.modules.get("agent.secret_scope")
    get_secret = getattr(scope_mod, "get_secret", None) if scope_mod is not None else None

    def _secret_lookup(var_name: str, suffix: str = "") -> tuple[str, bool]:
        if not callable(get_secret) or not var_name:
            return "", True
        try:
            val = str(get_secret(var_name + suffix, "") or "").strip()
            if not val and var_name == env_var and legacy_var:
                val = str(get_secret(legacy_var + suffix, "") or "").strip()
            return val, True
        except Exception:
            return "", False

    # 1. Resolve chat_id: scoped secret first, then config.yaml home_channel.
    env_chat_id, ok = _secret_lookup(env_var)
    if not ok:
        return None

    cfg_chat_id = ""
    cfg_thread_id = ""
    if not env_chat_id:
        cfg_mod = sys.modules.get("hermes_cli.config")
        loader = getattr(cfg_mod, "load_config_readonly", None) if cfg_mod is not None else None
        if callable(loader):
            try:
                raw_cfg = loader()
            except Exception:
                return None
            if not isinstance(raw_cfg, Mapping) or _is_failed_config_read(raw_cfg):
                return None
            platforms = raw_cfg.get("platforms")
            if isinstance(platforms, Mapping):
                p_cfg = platforms.get(plat)
                if isinstance(p_cfg, Mapping):
                    home = p_cfg.get("home_channel")
                    if isinstance(home, Mapping):
                        cfg_chat_id = str(home.get("chat_id") or "").strip()
                        raw_tid = home.get("thread_id")
                        cfg_thread_id = str(raw_tid).strip() if raw_tid is not None else ""

    chat_id = env_chat_id or cfg_chat_id
    if not chat_id:
        return None

    # 2. Resolve thread_id INDEPENDENTLY (F01: env thread overrides apply even when chat_id came from config.yaml!).
    thread_id = ""
    if plat == "telegram":
        cron_thread, ok_ct = _secret_lookup("TELEGRAM_CRON_THREAD_ID")
        if not ok_ct:
            return None
        thread_id = cron_thread
    if not thread_id:
        env_thread, ok_et = _secret_lookup(env_var, "_THREAD_ID")
        if not ok_et:
            return None
        thread_id = env_thread
    if not thread_id and not env_chat_id:
        thread_id = cfg_thread_id

    return chat_id, (thread_id or None)


def _default_hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()
