"""Typed configuration parsing for hermes-lookout.

All defaults are deliberately conservative: the plugin starts in ``shadow`` mode
so installing or enabling it never alters chat replies, prompts, or cron
deliveries until the user explicitly switches to ``suggest`` or ``full``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Tuple

VALID_MODES = frozenset({"off", "shadow", "suggest", "full"})

# Surfaces where interactive scheduling prompts/cards must stay passive.
PASSIVE_SURFACES = frozenset({
    "api_server",
    "api",
    "cron",
    "webhook",
    "kanban",
    "headless",
    "oneshot",
    "batch",
})


@dataclass(frozen=True)
class QuietHours:
    """Local clock window ``[start_minutes, end_minutes)`` in minutes since midnight."""

    start_minutes: int
    end_minutes: int
    raw: str

    def contains(self, hour: int, minute: int) -> bool:
        now = (hour % 24) * 60 + (minute % 60)
        if self.start_minutes == self.end_minutes:
            return False
        if self.start_minutes < self.end_minutes:
            return self.start_minutes <= now < self.end_minutes
        # Overnight window, e.g. 22:00-07:30
        return now >= self.start_minutes or now < self.end_minutes


def parse_quiet_hours(raw: Any) -> Optional[QuietHours]:
    """Parse ``"HH:MM-HH:MM"`` into a :class:`QuietHours`, or ``None`` if empty/invalid."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text.lower() in {"off", "none", "disabled"}:
        return None
    if "-" not in text:
        return None
    left, right = (part.strip() for part in text.split("-", 1))
    start = _parse_hhmm(left)
    end = _parse_hhmm(right)
    if start is None or end is None or start == end:
        return None
    return QuietHours(start_minutes=start, end_minutes=end, raw=f"{left}-{right}")


def _parse_hhmm(value: str) -> Optional[int]:
    if ":" not in value:
        return None
    parts = value.split(":", 1)
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


DEFAULT_TRUSTED_REMINDER_TOOL_PREFIXES: Tuple[str, ...] = (
    "family_brain",
    "family-brain",
    "calendar",
    "reminder",
    "todo",
    "task",
)


@dataclass(frozen=True)
class ConversationGuardConfig:
    enabled: bool = True
    inject_guidance: bool = True
    require_approval_fallback: bool = True
    duplicate_veto: bool = True
    decline_veto: bool = True
    phantom_claim_guard: bool = True
    decline_expire_days: int = 30
    similarity_threshold: float = 0.78
    trusted_reminder_tool_prefixes: Tuple[str, ...] = DEFAULT_TRUSTED_REMINDER_TOOL_PREFIXES


@dataclass(frozen=True)
class DeliveryGateConfig:
    enabled: bool = True
    daily_cap_per_target: int = 6
    quiet_hours: Optional[QuietHours] = field(default_factory=lambda: parse_quiet_hours("22:00-07:30"))
    repeat_threshold: int = 3
    ignore_numbers_in_repeats: bool = True
    max_hold_hours: int = 12
    max_digest_items: int = 5
    bypass_oneshots: bool = True


DEFAULT_RADAR_SOURCES: Tuple[str, ...] = ("cron_health", "recent_sessions", "markdown_tasks")
VALID_NOTIFY_CHANNELS = frozenset({"auto", "telegram", "desktop", "both"})
DESKTOP_SURFACES = frozenset({"desktop", "local", "tui", "cli"})


@dataclass(frozen=True)
class BackgroundRadarConfig:
    """Opt-in read-only background scanner running via ``ctx.register_idle_task``."""

    enabled: bool = False
    interval_hours: float = 12.0
    min_idle_hours: float = 1.0
    lookback_hours: int = 48
    upcoming_hours: int = 48
    clash_window_minutes: int = 60
    max_proposals_per_scan: int = 5
    sources: Tuple[str, ...] = DEFAULT_RADAR_SOURCES
    scan_api_sessions: bool = False
    markdown_vault_paths: Tuple[str, ...] = ()
    assignee_filter: Tuple[str, ...] = ()
    mcp_allowlist: Tuple[str, ...] = ()
    notify_via_gateway: bool = False
    notify_channel: str = "auto"      # auto | telegram | desktop | both
    desktop_nudge_on_chat: bool = True
    overnight_catchup: bool = True    # One-shot cross-device note for silent finished background/held runs
    low_yield_min_runs: int = 10      # Min 7d runs before cron_health flags a high-noise/low-yield agent job
    low_yield_max_novel_ratio: float = 0.15  # Flag if <= 15% of 7d runs produced novel deliveries
    adaptive_silence: bool = True     # Back off non-high pushes when prior pushes go unanswered
    telegram_inline_buttons: bool = True  # Send 0-token Telegram cards with one-tap action buttons
    max_pushes_per_day: int = 5
    notify_platform: str = ""
    notify_chat_id: str = ""
    notify_user_id: str = ""
    stale_job_grace_hours: float = 2.0
    stale_ticker_minutes: int = 30
    proposal_expire_days: int = 7
    aggregate_profiles: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ProactiveConfig:
    mode: str = "shadow"
    conversation_guard: ConversationGuardConfig = field(default_factory=ConversationGuardConfig)
    delivery_gate: DeliveryGateConfig = field(default_factory=DeliveryGateConfig)
    background_radar: BackgroundRadarConfig = field(default_factory=BackgroundRadarConfig)
    shadow_log_limit: int = 500

    @property
    def is_off(self) -> bool:
        return self.mode == "off"

    @property
    def is_shadow(self) -> bool:
        return self.mode == "shadow"

    @property
    def is_active(self) -> bool:
        return self.mode in {"suggest", "full"}


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "on"}:
            return True
        if low in {"false", "0", "no", "off"}:
            return False
    return default


def _as_int(value: Any, default: int, *, minimum: int = 0, maximum: int = 10_000) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _as_float(value: Any, default: float, *, minimum: float = 0.0, maximum: float = 1.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def load_proactive_config(raw: Optional[Mapping[str, Any]] = None) -> ProactiveConfig:
    """Build a validated :class:`ProactiveConfig` from raw plugin settings."""
    data = _as_mapping(raw)
    raw_mode = str(data.get("mode", "shadow") or "shadow").strip().lower()
    mode = raw_mode if raw_mode in VALID_MODES else "shadow"

    cg = _as_mapping(data.get("conversation_guard"))
    raw_prefixes = cg.get("trusted_reminder_tool_prefixes")
    if isinstance(raw_prefixes, (list, tuple)):
        trusted_prefixes = tuple(str(p).strip().lower() for p in raw_prefixes if str(p).strip())
    else:
        trusted_prefixes = DEFAULT_TRUSTED_REMINDER_TOOL_PREFIXES
    conv = ConversationGuardConfig(
        enabled=_as_bool(cg.get("enabled"), True),
        inject_guidance=_as_bool(cg.get("inject_guidance"), True),
        require_approval_fallback=_as_bool(cg.get("require_approval_fallback"), True),
        duplicate_veto=_as_bool(cg.get("duplicate_veto"), True),
        decline_veto=_as_bool(cg.get("decline_veto"), True),
        phantom_claim_guard=_as_bool(cg.get("phantom_claim_guard"), True),
        decline_expire_days=_as_int(cg.get("decline_expire_days"), 30, minimum=1, maximum=365),
        similarity_threshold=_as_float(cg.get("similarity_threshold"), 0.78, minimum=0.5, maximum=0.99),
        trusted_reminder_tool_prefixes=trusted_prefixes,
    )

    dg = _as_mapping(data.get("delivery_gate"))
    raw_qh = dg.get("quiet_hours", "22:00-07:30")
    quiet_hours = parse_quiet_hours(raw_qh) if raw_qh is not None else None
    gate = DeliveryGateConfig(
        enabled=_as_bool(dg.get("enabled"), True),
        daily_cap_per_target=_as_int(dg.get("daily_cap_per_target"), 6, minimum=0, maximum=500),
        quiet_hours=quiet_hours,
        repeat_threshold=_as_int(dg.get("repeat_threshold"), 3, minimum=2, maximum=50),
        ignore_numbers_in_repeats=_as_bool(dg.get("ignore_numbers_in_repeats"), True),
        max_hold_hours=_as_int(dg.get("max_hold_hours"), 12, minimum=1, maximum=168),
        max_digest_items=_as_int(dg.get("max_digest_items"), 5, minimum=1, maximum=25),
        bypass_oneshots=_as_bool(dg.get("bypass_oneshots"), True),
    )

    br = _as_mapping(data.get("background_radar"))
    def _str_tuple(val: Any, *, lower: bool = False) -> tuple[str, ...]:
        if isinstance(val, str):
            s = val.strip().lower() if lower else val.strip()
            return (s,) if s else ()
        if isinstance(val, (list, tuple)):
            items = [str(x).strip().lower() if lower else str(x).strip() for x in val]
            return tuple(x for x in items if x)
        return ()

    raw_sources = br.get("sources")
    if isinstance(raw_sources, (list, tuple, str)):
        sources = _str_tuple(raw_sources, lower=True)
    else:
        sources = DEFAULT_RADAR_SOURCES
    vault_paths = _str_tuple(br.get("markdown_vault_paths"))
    assignees = _str_tuple(br.get("assignee_filter"), lower=True)
    allowlist = _str_tuple(br.get("mcp_allowlist"))
    raw_nchan = str(br.get("notify_channel") or "auto").strip().lower()
    notify_channel = raw_nchan if raw_nchan in VALID_NOTIFY_CHANNELS else "auto"
    agg_profiles = _str_tuple(br.get("aggregate_profiles"))
    radar = BackgroundRadarConfig(
        enabled=_as_bool(br.get("enabled"), False),
        interval_hours=_as_float(br.get("interval_hours"), 12.0, minimum=1.0, maximum=168.0),
        min_idle_hours=_as_float(br.get("min_idle_hours"), 1.0, minimum=0.25, maximum=48.0),
        lookback_hours=_as_int(br.get("lookback_hours"), 48, minimum=1, maximum=336),
        upcoming_hours=_as_int(br.get("upcoming_hours"), 48, minimum=1, maximum=336),
        clash_window_minutes=_as_int(br.get("clash_window_minutes"), 60, minimum=5, maximum=360),
        max_proposals_per_scan=_as_int(br.get("max_proposals_per_scan"), 5, minimum=1, maximum=25),
        sources=sources,
        scan_api_sessions=_as_bool(br.get("scan_api_sessions"), False),
        markdown_vault_paths=vault_paths,
        assignee_filter=assignees,
        mcp_allowlist=allowlist,
        notify_via_gateway=_as_bool(br.get("notify_via_gateway"), False),
        notify_channel=notify_channel,
        desktop_nudge_on_chat=_as_bool(br.get("desktop_nudge_on_chat"), True),
        overnight_catchup=_as_bool(br.get("overnight_catchup"), True),
        low_yield_min_runs=_as_int(br.get("low_yield_min_runs"), 10, minimum=0, maximum=500),
        low_yield_max_novel_ratio=_as_float(br.get("low_yield_max_novel_ratio"), 0.15, minimum=0.0, maximum=0.5),
        adaptive_silence=_as_bool(br.get("adaptive_silence"), True),
        telegram_inline_buttons=_as_bool(br.get("telegram_inline_buttons"), True),
        max_pushes_per_day=_as_int(br.get("max_pushes_per_day"), 5, minimum=0, maximum=100),
        notify_platform=str(br.get("notify_platform") or "").strip().lower(),
        notify_chat_id=str(br.get("notify_chat_id") or "").strip(),
        notify_user_id=str(br.get("notify_user_id") or "").strip(),
        stale_job_grace_hours=_as_float(br.get("stale_job_grace_hours"), 2.0, minimum=0.25, maximum=168.0),
        stale_ticker_minutes=_as_int(br.get("stale_ticker_minutes"), 30, minimum=5, maximum=1440),
        proposal_expire_days=_as_int(br.get("proposal_expire_days"), 7, minimum=0, maximum=365),
        aggregate_profiles=agg_profiles,
    )

    shadow_log_limit = _as_int(data.get("shadow_log_limit"), 500, minimum=50, maximum=10_000)

    return ProactiveConfig(
        mode=mode,
        conversation_guard=conv,
        delivery_gate=gate,
        background_radar=radar,
        shadow_log_limit=shadow_log_limit,
    )


def read_config_from_ctx(ctx: Any) -> ProactiveConfig:
    """Read live plugin settings from a Hermes ``PluginContext`` without mutating anything."""
    raw = {
        "mode": ctx.get_config("mode", "shadow"),
        "conversation_guard": ctx.get_config("conversation_guard", {}),
        "delivery_gate": ctx.get_config("delivery_gate", {}),
        "background_radar": ctx.get_config("background_radar", {}),
        "shadow_log_limit": ctx.get_config("shadow_log_limit", 500),
    }
    return load_proactive_config(raw)
