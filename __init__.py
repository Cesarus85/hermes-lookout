"""hermes-lookout — Zero-residue, 0-token proactivity guard, anti-noise delivery gate,
and read-only background radar for Hermes Agent.

Zero-residue contract:
- Never mutates SOUL.md, MEMORY.md, USER.md, cron/jobs.json, state.db, or foreign config keys.
- All runtime hooks, tools, commands, and system-prompt sections live purely in memory and are
  torn down automatically on plugin disable/unload.
- All persistent plugin data lives exclusively under ``<HERMES_HOME>/plugin-data/hermes-lookout/``.
"""

from __future__ import annotations

import contextvars
import threading
from typing import Any, Optional

from .background_radar import BackgroundRadar, _coerce_user_message_text
from .commands import ProactiveController
from .config import ProactiveConfig, read_config_from_ctx
from .conversation_guard import PROACTIVE_GUIDANCE_SECTION_ID, ConversationGuard
from .delivery_gate import DeliveryGate
from .store import ProactiveStore, resolve_default_data_dir
from .telegram_buttons import TelegramButtonBridge
from .tools import (
    LOOKOUT_INBOX_SCHEMA,
    LOOKOUT_INBOX_TOOL_NAME,
    LOOKOUT_TOOLSET_NAME,
    build_lookout_inbox_handler,
)

__version__ = "1.2.4"


def _start_deferred_push_flusher(
    radar: BackgroundRadar,
    stop_event: threading.Event,
    *,
    interval_seconds: float = 300.0,
    reg_ctx: Optional[contextvars.Context] = None,
) -> threading.Thread:
    """Lightweight daemon thread flushing quiet-hours-deferred and snoozed pushes promptly (0 tokens).

    Replays the registration ``contextvars.Context`` on each tick so multi-profile
    gateways (``gateway.multiplex_profiles: true``) stay strictly scoped to this profile.
    """
    def _loop() -> None:
        while not stop_event.wait(max(30.0, float(interval_seconds))):
            if stop_event.is_set() or radar.is_stopped:
                return
            try:
                if reg_ctx is not None:
                    reg_ctx.copy().run(radar.flush_pending_pushes)
                else:
                    radar.flush_pending_pushes()
            except Exception:
                pass

    t = threading.Thread(target=_loop, name="hermes-lookout-push-flusher", daemon=True)
    t.start()
    return t


def register(ctx: Any) -> None:
    """Hermes plugin entry point."""
    reg_ctx = contextvars.copy_context()
    store = ProactiveStore(data_dir=resolve_default_data_dir())

    def _get_config() -> ProactiveConfig:
        return read_config_from_ctx(ctx)

    def _set_mode(new_mode: str) -> None:
        ctx.set_config("mode", new_mode)

    def _set_radar_enabled(enabled: bool) -> None:
        ctx.set_config("background_radar.enabled", bool(enabled))

    def _set_notify_enabled(enabled: bool) -> None:
        ctx.set_config("background_radar.notify_via_gateway", bool(enabled))

    def _set_notify_channel(channel: str) -> None:
        ctx.set_config("background_radar.notify_channel", str(channel))

    def _set_notify_limit(limit: int) -> None:
        ctx.set_config("background_radar.max_pushes_per_day", int(limit))

    def _set_adaptive_silence(enabled: bool) -> None:
        ctx.set_config("background_radar.adaptive_silence", bool(enabled))

    def _set_telegram_buttons(enabled: bool) -> None:
        ctx.set_config("background_radar.telegram_inline_buttons", bool(enabled))

    def _set_quiet_hours(raw: str) -> None:
        ctx.set_config("delivery_gate.quiet_hours", str(raw))

    def _set_proposal_expire_days(days: int) -> None:
        ctx.set_config("background_radar.proposal_expire_days", int(days))

    def _set_desktop_nudge(enabled: bool) -> None:
        ctx.set_config("background_radar.desktop_nudge_on_chat", bool(enabled))

    def _set_overnight_catchup(enabled: bool) -> None:
        ctx.set_config("background_radar.overnight_catchup", bool(enabled))

    def _set_car_scan(enabled: bool) -> None:
        ctx.set_config("background_radar.scan_api_sessions", bool(enabled))

    def _set_aggregate_profiles(profiles: list[str]) -> None:
        ctx.set_config("background_radar.aggregate_profiles", list(profiles))

    last_injection_allowed: list[Optional[bool]] = [None]

    def _gateway_injection_status() -> Optional[bool]:
        """Report gateway injection permission observed from ``ctx.inject_message`` results."""
        return last_injection_allowed[0]

    def _in_cron() -> bool:
        try:
            return ctx.current_cron_execution() is not None
        except Exception:
            return False

    def _surface() -> str:
        try:
            return str(ctx.session_surface() or "")
        except Exception:
            return ""

    def _delegated_child() -> bool:
        try:
            checker = getattr(ctx, "in_delegated_child", None)
            if callable(checker):
                return bool(checker())
        except Exception:
            pass
        return False

    def _profile_name() -> str:
        try:
            return str(ctx.profile_name or "default")
        except Exception:
            return "default"

    def _call_mcp_safe(server: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return ctx.call_mcp(server, tool, arguments)

    def _inject_origin_safe(text: str, origin: dict[str, Any]) -> bool:
        try:
            ok = bool(ctx.inject_message(text, origin=origin))
            last_injection_allowed[0] = ok
            return ok
        except Exception:
            last_injection_allowed[0] = False
            return False

    def _inject_session_safe(text: str, session_key: str) -> bool:
        try:
            ok = bool(ctx.inject_message(text, session_key=session_key))
            last_injection_allowed[0] = ok
            return ok
        except Exception:
            last_injection_allowed[0] = False
            return False

    guard = ConversationGuard(
        store=store,
        get_config=_get_config,
        surface_provider=_surface,
        in_cron_provider=_in_cron,
        delegated_child_provider=_delegated_child,
    )

    gate = DeliveryGate(
        store=store,
        get_config=_get_config,
        cron_execution_provider=lambda: ctx.current_cron_execution(),
        delivery_platforms_provider=lambda job_id=None: ctx.cron_delivery_platforms(job_id),
        tool_error_provider=lambda session_id: guard.has_observed_tool_error(session_id=session_id),
    )

    radar = BackgroundRadar(
        store=store,
        get_config=_get_config,
        call_mcp_provider=_call_mcp_safe if hasattr(ctx, "call_mcp") else None,
        inject_origin_provider=_inject_origin_safe if hasattr(ctx, "inject_message") else None,
        inject_session_provider=_inject_session_safe if hasattr(ctx, "inject_message") else None,
    )

    def _clear_all_runtime() -> None:
        guard.clear_runtime_state()
        radar.clear_runtime_state()

    stop_event = threading.Event()
    flusher_holder: list[threading.Thread] = []
    tg_bridge_holder: list[TelegramButtonBridge] = []
    shutdown_lock = threading.Lock()
    runtime_shut_down = [False]

    def _shutdown_runtime(*, seal_store: bool) -> None:
        """Shared idempotent shutdown used by both ctx.on_unload and run_teardown(purge=True) (R15)."""
        with shutdown_lock:
            already = runtime_shut_down[0]
            runtime_shut_down[0] = True
        stop_event.set()
        radar.shutdown()
        if tg_bridge_holder:
            try:
                tg_bridge_holder[0].detach()
            except Exception:
                pass
        radar.set_telegram_senders(card_sender=None, test_card_sender=None)
        if flusher_holder:
            ft = flusher_holder[0]
            if ft.is_alive() and ft is not threading.current_thread():
                try:
                    ft.join(timeout=2.0)
                except Exception:
                    pass
        if not already:
            _clear_all_runtime()
        if seal_store:
            store.shutdown()

    controller = ProactiveController(
        store=store,
        get_config=_get_config,
        set_mode=_set_mode,
        profile_name_provider=_profile_name,
        on_clear_runtime=_clear_all_runtime,
        on_shutdown_runtime=lambda: _shutdown_runtime(seal_store=False),
        radar=radar,
        set_radar_enabled=_set_radar_enabled,
        set_notify_enabled=_set_notify_enabled,
        set_notify_channel=_set_notify_channel,
        set_notify_limit=_set_notify_limit,
        set_adaptive_silence=_set_adaptive_silence,
        set_telegram_buttons=_set_telegram_buttons,
        telegram_buttons_connected=lambda: bool(tg_bridge_holder and tg_bridge_holder[0].is_connected),
        set_quiet_hours=_set_quiet_hours,
        set_proposal_expire_days=_set_proposal_expire_days,
        set_desktop_nudge=_set_desktop_nudge,
        set_overnight_catchup=_set_overnight_catchup,
        set_car_scan=_set_car_scan,
        set_aggregate_profiles=_set_aggregate_profiles,
        gateway_injection_allowed=_gateway_injection_status,
    )

    tg_bridge = TelegramButtonBridge(
        store=store,
        controller=controller,
        get_config=_get_config,
        resolve_target=radar.resolve_notify_target,
        on_user_interaction=lambda plat: radar.on_user_interaction(platform=plat),
        inject_origin_provider=_inject_origin_safe if hasattr(ctx, "inject_message") else None,
    )
    tg_bridge_holder.append(tg_bridge)
    radar.set_telegram_senders(
        card_sender=tg_bridge.send_proposals_card,
        test_card_sender=tg_bridge.send_test_card,
    )

    # 1. System-prompt section (in-memory only; empty string in off/shadow/passive surfaces)
    ctx.register_system_prompt_section(
        PROACTIVE_GUIDANCE_SECTION_ID,
        guard.build_system_prompt_section,
        position="after_memory",
        max_chars=1200,
    )

    # 2. Lifecycle hooks — NEVER use hold_stream=True so interactive chat streaming stays untouched
    def _on_transform_llm_output(
        *,
        response_text: str = "",
        session_id: str = "",
        task_id: str = "",
        platform: str = "",
        **_kwargs: Any,
    ) -> Optional[str]:
        try:
            if _in_cron():
                result = gate.transform_cron_output(
                    response_text=response_text,
                    session_id=session_id,
                    platform=platform,
                )
                guard.reset_turn_flags(session_id=session_id, task_id=task_id)
                return result
            return guard.check_phantom_schedule(
                response_text=response_text,
                session_id=session_id,
                task_id=task_id,
                platform=platform,
            )
        except Exception:
            return None

    def _on_session_start(*, session_id: str = "", platform: str = "", **kwargs: Any) -> None:
        guard.on_session_start(session_id=session_id, platform=platform, **kwargs)
        if not kwargs.get("parent_session_id"):
            radar.record_desktop_session(session_id=session_id, platform=platform or _surface())

    def _on_pre_llm_call(
        *,
        session_id: str = "",
        user_message: Any = "",
        platform: str = "",
        **kwargs: Any,
    ) -> Optional[dict[str, str]]:
        try:
            if _in_cron() or _delegated_child() or kwargs.get("parent_session_id"):
                return None
            eff_platform = platform or _surface()
            msg_text = _coerce_user_message_text(user_message)
            # Any real user turn (text or multimodal attachment) resets adaptive silence backoff
            is_real_turn = bool(msg_text or (isinstance(user_message, (list, tuple)) and len(user_message) > 0))
            if is_real_turn and not msg_text.startswith("[hermes-lookout"):
                radar.on_user_interaction(platform=eff_platform)
            return radar.on_pre_llm_call_nudge(
                session_id=session_id,
                user_message=user_message,
                platform=eff_platform,
            )
        except Exception:
            return None

    ctx.register_hook("on_session_start", _on_session_start)
    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("pre_tool_call", guard.on_pre_tool_call)
    ctx.register_hook("post_tool_call", guard.on_post_tool_call)
    ctx.register_hook("post_approval_response", guard.on_post_approval_response)
    ctx.register_hook("transform_llm_output", _on_transform_llm_output, hold_stream=False)
    ctx.register_hook("on_session_end", guard.on_session_end)

    # 3. Natural-language agent tool (strictly local to plugin-data & plugin config)
    if hasattr(ctx, "register_tool"):
        ctx.register_tool(
            name=LOOKOUT_INBOX_TOOL_NAME,
            toolset=LOOKOUT_TOOLSET_NAME,
            schema=LOOKOUT_INBOX_SCHEMA,
            handler=build_lookout_inbox_handler(controller),
            description=LOOKOUT_INBOX_SCHEMA["description"],
        )

    # 4. Interactive slash command (/lookout) & CLI subcommand (hermes lookout)
    ctx.register_command(
        "lookout",
        controller.handle_slash,
        description="Control hermes-lookout (status, mode, inbox, quiet, scan, radar, notify, car, funnel, declines, repeats, budget, audit, doctor)",
        args_hint="[status|mode|inbox|quiet|scan|radar|notify|car|funnel|declines|repeats|budget|audit|doctor]",
    )
    ctx.register_cli_command(
        "lookout",
        help="Manage hermes-lookout (status, mode, inbox, quiet, scan, radar, notify, car, funnel, doctor, audit, teardown)",
        setup_fn=controller.setup_cli,
        handler_fn=controller.handle_cli,
    )

    # 4b. Native Telegram one-tap inline button handler (gracefully skipped in host-isolation / non-Telegram)
    if hasattr(ctx, "register_telegram_handler"):
        try:
            ctx.register_telegram_handler(tg_bridge.build_handler_factory())
        except Exception:
            pass

    # 5. Opt-in read-only background radar via Hermes's native idle-task scheduler (zero cron/jobs.json mutation)
    if hasattr(ctx, "register_idle_task"):
        init_cfg = _get_config().background_radar
        ctx.register_idle_task(
            "radar",
            radar.run_idle_tick,
            interval_hours=max(1.0, float(init_cfg.interval_hours)),
            min_idle_hours=max(0.25, float(init_cfg.min_idle_hours)),
            first_run="defer",
        )
        flusher_holder.append(
            _start_deferred_push_flusher(
                radar,
                stop_event,
                interval_seconds=300.0,
                reg_ctx=reg_ctx,
            )
        )

    # 5b. Subscribe to companion plugin findings & auto-resolve events.
    if hasattr(ctx, "subscribe"):
        def _extract_payload(args: tuple[Any, ...], kwargs: dict[str, Any], keys: tuple[str, ...]) -> Optional[dict[str, Any]]:
            if kwargs and any(k in kwargs for k in keys):
                return dict(kwargs)
            if isinstance(kwargs.get("payload"), dict):
                return kwargs["payload"]
            for arg in reversed(args):
                if isinstance(arg, dict):
                    return arg
            return None

        def _emit_ack(ack_payload: dict[str, Any]) -> None:
            if stop_event.is_set() or not hasattr(ctx, "emit"):
                return
            try:
                ctx.emit("ack", ack_payload)
            except Exception:
                pass

        def _on_external_finding(*args: Any, **kwargs: Any) -> None:
            if stop_event.is_set() or radar.is_stopped:
                return
            payload = _extract_payload(args, kwargs, ("title", "fingerprint"))
            if isinstance(payload, dict):
                delivery_id = str(payload.get("delivery_id") or "").strip()
                try:
                    prop_id, status = radar.ingest_external_finding_detailed(payload, allow_push=True)
                    fp = str(payload.get("fingerprint") or "").strip()
                    if fp:
                        ack_msg: dict[str, Any] = {
                            "kind": "finding",
                            "fingerprint": fp,
                            "status": status,
                            "proposal_id": prop_id,
                        }
                        if delivery_id:
                            ack_msg["delivery_id"] = delivery_id
                        _emit_ack(ack_msg)
                except Exception:
                    fp = str(payload.get("fingerprint") or "").strip()
                    if fp:
                        ack_err: dict[str, Any] = {"kind": "finding", "fingerprint": fp, "status": "error"}
                        if delivery_id:
                            ack_err["delivery_id"] = delivery_id
                        _emit_ack(ack_err)

        def _on_external_resolve(*args: Any, **kwargs: Any) -> None:
            if stop_event.is_set() or radar.is_stopped:
                return
            payload = _extract_payload(args, kwargs, ("fingerprints", "fingerprint"))
            if isinstance(payload, dict):
                delivery_id = str(payload.get("delivery_id") or "").strip()
                try:
                    count, status = radar.resolve_external_findings_detailed(payload)
                    fps = list(payload.get("fingerprints") or ())
                    single = str(payload.get("fingerprint") or "").strip()
                    if single and single not in fps:
                        fps.append(single)
                    if fps:
                        ack_msg_r: dict[str, Any] = {
                            "kind": "resolve",
                            "fingerprints": [str(f) for f in fps if str(f or "").strip()],
                            "status": status,
                            "count": count,
                        }
                        if delivery_id:
                            ack_msg_r["delivery_id"] = delivery_id
                        _emit_ack(ack_msg_r)
                except Exception:
                    fps = list(payload.get("fingerprints") or ())
                    if fps:
                        ack_err_r: dict[str, Any] = {
                            "kind": "resolve",
                            "fingerprints": [str(f) for f in fps if str(f or "").strip()],
                            "status": "error",
                        }
                        if delivery_id:
                            ack_err_r["delivery_id"] = delivery_id
                        _emit_ack(ack_err_r)

        ctx.subscribe("hermes-lookout-comms:finding", _on_external_finding)
        ctx.subscribe("hermes-lookout-comms:resolve", _on_external_resolve)

    # 6. Clean teardown hook on plugin unload/disable
    def _cleanup() -> None:
        _shutdown_runtime(seal_store=True)

    ctx.on_unload(_cleanup)
