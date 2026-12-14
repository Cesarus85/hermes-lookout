"""Typed configuration parsing for hermes-lookout.

All defaults are deliberately conservative: the plugin starts in ``shadow`` mode
so installing or enabling it never alters chat replies, prompts, or cron
deliveries until the user explicitly switches to ``suggest`` or ``full``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
import sys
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
    config_reliable: bool = True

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


def load_proactive_config(
    raw: Optional[Mapping[str, Any]] = None,
    *,
    config_reliable: bool = True,
) -> ProactiveConfig:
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
        config_reliable=bool(config_reliable),
    )


def _is_failed_config_read(obj: Any) -> bool:
    """Detect Hermes ``FailedConfigRead`` dict subclasses without depending on host internals (A04)."""
    if obj is None:
        return False
    if getattr(obj, "read_error", None) is not None:
        return True
    return type(obj).__name__ == "FailedConfigRead"


def _read_host_config_checked(ctx: Any) -> tuple[Optional[Mapping[str, Any]], bool]:
    """Read host config readonly (if loaded) and detect silent ``FailedConfigRead`` behind ``ctx.get_config()`` (A04).

    Hermes's ``PluginContext.get_config()`` converts a ``FailedConfigRead`` into default values
    without raising, which would otherwise expose default ``proposal_expire_days=7`` and
    irreversibly expire proposals when the user disabled TTL.
    """
    is_hermes_ctx = type(ctx).__module__.startswith("hermes_cli")
    checked_fns: set[int] = set()
    first_valid: Optional[Mapping[str, Any]] = None

    for mod_name in ("hermes_cli.plugins", "hermes_cli.config"):
        mod = sys.modules.get(mod_name)
        if mod is None and is_hermes_ctx and mod_name == "hermes_cli.config":
            try:
                import importlib
                mod = importlib.import_module(mod_name)
            except Exception:
                mod = None
        if mod is None:
            continue
        loader = getattr(mod, "load_config_readonly", None)
        if not callable(loader) or id(loader) in checked_fns:
            continue
        checked_fns.add(id(loader))
        try:
            host_cfg = loader()
        except Exception:
            return None, False
        if not isinstance(host_cfg, Mapping) or _is_failed_config_read(host_cfg):
            return None, False
        if first_valid is None:
            first_valid = host_cfg
    return first_valid, True


def _extract_legacy_plugin_config(host_cfg: Optional[Mapping[str, Any]], ctx: Any) -> Mapping[str, Any]:
    """Return the read-only legacy ``plugins.entries.<id>.config`` mapping when present."""
    if not isinstance(host_cfg, Mapping):
        return {}
    plugins_sec = host_cfg.get("plugins")
    if not isinstance(plugins_sec, Mapping):
        return {}
    entries = plugins_sec.get("entries")
    if not isinstance(entries, Mapping):
        return {}
    candidates: list[str] = []
    ctx_pid = getattr(ctx, "plugin_id", None)
    if isinstance(ctx_pid, str) and ctx_pid.strip():
        candidates.append(ctx_pid.strip())
    if "hermes-lookout" not in candidates:
        candidates.append("hermes-lookout")
    for key in candidates:
        entry = entries.get(key)
        if isinstance(entry, Mapping):
            legacy = entry.get("config")
            if isinstance(legacy, Mapping):
                return legacy
    return {}


_CONFIG_UNSET = object()
_NULLABLE_SECTION_LEAVES: frozenset[tuple[str, str]] = frozenset({
    ("delivery_gate", "quiet_hours"),
})
_EXPIRY_SENSITIVE_LEAVES: frozenset[tuple[str, str]] = frozenset({
    ("background_radar", "proposal_expire_days"),
    ("conversation_guard", "decline_expire_days"),
})
_NESTED_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "conversation_guard": tuple(f.name for f in fields(ConversationGuardConfig)),
    "delivery_gate": tuple(f.name for f in fields(DeliveryGateConfig)),
    "background_radar": tuple(f.name for f in fields(BackgroundRadarConfig)),
}


def read_config_from_ctx(ctx: Any) -> ProactiveConfig:
    """Read live plugin settings from a Hermes ``PluginContext`` without mutating anything.

    Merges partial ``settings.<section>`` subtrees with leaf fallbacks from Hermes's legacy
    ``config.<section>.<leaf>`` subtree via official dotted ``ctx.get_config()`` lookups so
    partially migrated configs behave identically in runtime, slash commands, background tasks,
    and dashboard (F02). Explicit YAML ``null`` values on non-nullable leaves fall back to any
    non-null legacy ``config`` value; explicit ``null`` on expiry TTL fields without a legacy
    value marks ``config_reliable=False`` so TTL expiry never runs on fallback defaults (A04/F02).
    """
    host_cfg, reliable = _read_host_config_checked(ctx)
    legacy_cfg = _extract_legacy_plugin_config(host_cfg, ctx)
    raw: dict[str, Any] = {}

    for scalar_key, default in (("mode", "shadow"), ("shadow_log_limit", 500)):
        try:
            val = ctx.get_config(scalar_key, default)
        except Exception:
            reliable = False
            val = default
        if _is_failed_config_read(val):
            reliable = False
            val = default
        if val is None and legacy_cfg.get(scalar_key) is not None:
            val = legacy_cfg.get(scalar_key)
        raw[scalar_key] = val

    for sec_key, leaf_names in _NESTED_SECTION_KEYS.items():
        try:
            sec_val = ctx.get_config(sec_key, _CONFIG_UNSET)
        except Exception:
            reliable = False
            sec_val = _CONFIG_UNSET
        if _is_failed_config_read(sec_val):
            reliable = False
            sec_val = _CONFIG_UNSET

        raw_legacy_sec = legacy_cfg.get(sec_key)
        legacy_sec: Mapping[str, Any] = raw_legacy_sec if isinstance(raw_legacy_sec, Mapping) else {}
        if raw_legacy_sec is not None and not isinstance(raw_legacy_sec, Mapping):
            reliable = False

        merged_sec: dict[str, Any] = {}
        if sec_val is _CONFIG_UNSET or sec_val is None:
            pass
        elif isinstance(sec_val, Mapping):
            merged_sec = dict(sec_val)
        else:
            # Corrupt/ambiguous non-mapping value for a structured config block -> fail closed.
            reliable = False

        # F02: Fill any leaf missing from a partially migrated settings.<sec> dict via dotted
        # ctx.get_config("<sec>.<leaf>"), which Hermes resolves with settings -> legacy config fallback.
        for leaf in leaf_names:
            if leaf not in merged_sec:
                try:
                    leaf_val = ctx.get_config(f"{sec_key}.{leaf}", _CONFIG_UNSET)
                except Exception:
                    reliable = False
                    continue
                if _is_failed_config_read(leaf_val):
                    reliable = False
                    continue
                if leaf_val is not _CONFIG_UNSET:
                    merged_sec[leaf] = leaf_val

            # Handle explicit YAML null values on non-nullable leaves inside partial migrations.
            if leaf in merged_sec and merged_sec[leaf] is None and (sec_key, leaf) not in _NULLABLE_SECTION_LEAVES:
                leg_leaf = legacy_sec.get(leaf)
                if leg_leaf is not None:
                    merged_sec[leaf] = leg_leaf
                elif (sec_key, leaf) in _EXPIRY_SENSITIVE_LEAVES:
                    reliable = False

        raw[sec_key] = merged_sec

    return load_proactive_config(raw, config_reliable=reliable)
