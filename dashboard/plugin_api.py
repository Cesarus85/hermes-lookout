"""Shared Dashboard & Desktop backend API for hermes-lookout (/api/plugins/hermes-lookout/).

Safety & zero-residue invariants:
- Reads/writes ONLY ``<HERMES_HOME>/plugin-data/hermes-lookout/ledger.db`` and reads
  ``<HERMES_HOME>/plugin-data/hermes-lookout-comms/comms.db`` strictly read-only (``?mode=ro``).
- Config updates mutate ONLY ``plugins.entries.hermes-lookout.settings.*`` and
  ``plugins.entries.hermes-lookout-comms.settings.*`` inside ``<HERMES_HOME>/config.yaml``
  via atomic temp-file replacement — never touching ``SOUL.md``, ``MEMORY.md``,
  ``cron/jobs.json``, ``google_token.json``, or unrelated config keys.
- Calendar discovery (``/comms/calendars/discover``) performs strictly read-only HTTP ``GET``
  against Google Calendar API v3 (refreshing expired access tokens strictly in RAM).
- Contact warmup (``/comms/warmup``) inspects ONLY envelope ``From`` + ``Date`` headers
  (never fetches bodies, never sets ``\\Seen``, never auto-enables anything).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
from typing import Any, Callable, Mapping, Optional
import urllib.parse
import urllib.request

try:
    import yaml  # type: ignore[import-untyped]
except Exception:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

try:
    from fastapi import APIRouter, HTTPException
    from pydantic import BaseModel
except Exception:  # pragma: no cover - allows pure-stdlib unit tests without fastapi
    APIRouter = None  # type: ignore[assignment]
    HTTPException = None  # type: ignore[assignment]
    BaseModel = object  # type: ignore[assignment]

VALID_MODES = frozenset({"off", "shadow", "suggest", "full"})
VALID_CHANNELS = frozenset({"auto", "telegram", "desktop", "both"})
_DURATION_RE = re.compile(r"^(\d+)([mhd])$", re.IGNORECASE)
_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_CONFIG_LOCK = threading.RLock()


def resolve_hermes_home() -> Path:
    """Resolve the active profile's ``HERMES_HOME`` respecting Hermes dashboard scoping."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()).expanduser()
    except Exception:
        return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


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


def validate_quiet_hours(raw: str) -> Optional[str]:
    """Return canonical ``HH:MM-HH:MM`` or ``""`` (for off), or ``None`` if invalid."""
    text = (raw or "").strip()
    if not text or text.lower() in {"off", "none", "disabled"}:
        return ""
    if "-" not in text:
        return None
    left, right = (p.strip() for p in text.split("-", 1))
    s = _parse_hhmm(left)
    e = _parse_hhmm(right)
    if s is None or e is None or s == e:
        return None
    return f"{left}-{right}"


def parse_snooze_until(spec: str, now_dt: datetime) -> Optional[datetime]:
    raw = (spec or "").strip().lower()
    if not raw:
        return None
    m = _DURATION_RE.match(raw)
    if m:
        amt = int(m.group(1))
        unit = m.group(2).lower()
        if amt <= 0:
            return None
        if unit == "m":
            return now_dt + timedelta(minutes=min(amt, 10_080))
        if unit == "h":
            return now_dt + timedelta(hours=min(amt, 720))
        if unit == "d":
            return now_dt + timedelta(days=min(amt, 90))
        return None
    if raw in {"evening", "abend"}:
        target = now_dt.replace(hour=18, minute=0, second=0, microsecond=0)
        return target if target > now_dt else (target + timedelta(days=1))
    if raw in {"afternoon", "nachmittag"}:
        target = now_dt.replace(hour=14, minute=0, second=0, microsecond=0)
        return target if target > now_dt else (target + timedelta(days=1))
    if raw in {"tomorrow", "morgen"}:
        return (now_dt + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    if raw in {"week", "woche"}:
        return now_dt + timedelta(days=7)
    cm = _CLOCK_RE.match(raw)
    if cm:
        hh, mm = int(cm.group(1)), int(cm.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            target = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
            return target if target > now_dt else (target + timedelta(days=1))
    return None


def _local_day_start_ts(now_dt: datetime) -> int:
    start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp())


def _fmt_ts(ts: Optional[int]) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _read_yaml_config(home: Path) -> dict[str, Any]:
    cfg_path = home / "config.yaml"
    if not cfg_path.is_file() or yaml is None:
        return {}
    try:
        parsed = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _write_plugin_entry_settings(
    home: Path,
    plugin_name: str,
    mutator: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    """Atomically mutate ONLY ``plugins.entries.<plugin_name>.settings`` in ``config.yaml``."""
    if yaml is None:
        raise RuntimeError("PyYAML is required to update plugin settings.")
    cfg_path = home / "config.yaml"
    with _CONFIG_LOCK:
        raw = _read_yaml_config(home)
        plugins = raw.setdefault("plugins", {})
        if not isinstance(plugins, dict):
            plugins = {}
            raw["plugins"] = plugins
        entries = plugins.setdefault("entries", {})
        if not isinstance(entries, dict):
            entries = {}
            plugins["entries"] = entries
        entry = entries.setdefault(plugin_name, {})
        if not isinstance(entry, dict):
            entry = {}
            entries[plugin_name] = entry
        settings = entry.setdefault("settings", {})
        if not isinstance(settings, dict):
            settings = {}
            entry["settings"] = settings

        mutator(settings)

        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        dumped = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".config_lookout_", suffix=".yaml", dir=str(cfg_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(dumped)
            os.replace(tmp_name, cfg_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return dict(settings)


def _open_ledger_rw(home: Path) -> sqlite3.Connection:
    data_dir = home / "plugin-data" / "hermes-lookout"
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(data_dir, 0o700)
    except OSError:
        pass
    db_file = data_dir / "ledger.db"
    conn = sqlite3.connect(str(db_file), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS proposals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fingerprint TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL,
            title TEXT NOT NULL,
            reason TEXT NOT NULL,
            suggested_action TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'open',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            notified_at INTEGER,
            desktop_shown_at INTEGER,
            snooze_until INTEGER,
            priority TEXT NOT NULL DEFAULT 'normal'
        );
        CREATE TABLE IF NOT EXISTS declines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fingerprint TEXT NOT NULL,
            target_key TEXT NOT NULL,
            schedule_norm TEXT NOT NULL,
            prompt_norm TEXT NOT NULL,
            summary TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS radar_pushes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_key TEXT NOT NULL,
            proposal_count INTEGER NOT NULL,
            sent_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS radar_state (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        );
        """
    )
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(proposals)").fetchall()}
    if "snooze_until" not in cols:
        conn.execute("ALTER TABLE proposals ADD COLUMN snooze_until INTEGER")
    if "priority" not in cols:
        conn.execute("ALTER TABLE proposals ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'")
    try:
        os.chmod(db_file, 0o600)
    except OSError:
        pass
    return conn


def _count_comms_findings_ro(home: Path) -> int:
    db_file = home / "plugin-data" / "hermes-lookout-comms" / "comms.db"
    if not db_file.is_file():
        return 0
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=2.0)
        row = conn.execute("SELECT COUNT(*) FROM findings").fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _count_comms_triage_cache_ro(home: Path) -> int:
    db_file = home / "plugin-data" / "hermes-lookout-comms" / "comms.db"
    if not db_file.is_file():
        return 0
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=2.0)
        row = conn.execute("SELECT COUNT(*) FROM triage_cache").fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _load_comms_companion_module(home: Path, module_name: str) -> Any:
    """Dynamically load a read-only helper module from installed ``hermes-lookout-comms`` if present."""
    comms_root = home / "plugins" / "hermes-lookout-comms"
    if not (comms_root / "__init__.py").is_file():
        return None
    pkg_key = "_hermes_lookout_comms_dash_pkg"
    import sys

    if pkg_key not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            pkg_key,
            comms_root / "__init__.py",
            submodule_search_locations=[str(comms_root)],
        )
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[pkg_key] = mod
        spec.loader.exec_module(mod)
    sub_key = f"{pkg_key}.{module_name}"
    if sub_key in sys.modules:
        return sys.modules[sub_key]
    sub_file = comms_root / f"{module_name}.py"
    if not sub_file.is_file():
        return None
    sub_spec = importlib.util.spec_from_file_location(sub_key, sub_file)
    if sub_spec is None or sub_spec.loader is None:
        return None
    sub_mod = importlib.util.module_from_spec(sub_spec)
    sys.modules[sub_key] = sub_mod
    sub_spec.loader.exec_module(sub_mod)
    return sub_mod


def _discover_google_calendars_readonly(
    home: Path,
    *,
    token_path_override: str = "",
    now_dt: Optional[datetime] = None,
    opener: Optional[Callable[..., Any]] = None,
) -> tuple[list[dict[str, str]], Optional[str]]:
    """Strictly read-only HTTP GET Google Calendar discovery (never rewrites ``google_token.json``)."""
    token_file = Path(token_path_override).expanduser() if token_path_override else (home / "google_token.json")
    if not token_file.is_file():
        return [], "No google_token.json found in this profile."
    try:
        data = json.loads(token_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], f"google_token.json unreadable: {exc}"
    if not isinstance(data, dict):
        return [], "google_token.json has unexpected format."

    now = now_dt or datetime.now().astimezone()
    fetch = opener or urllib.request.urlopen
    access_token = str(data.get("token") or "").strip()

    # Check token expiry and refresh strictly in memory if expired
    needs_refresh = not access_token
    expiry_raw = str(data.get("expiry") or "").strip()
    if expiry_raw and not needs_refresh:
        try:
            iso = expiry_raw[:-1] + "+00:00" if expiry_raw.endswith("Z") else expiry_raw
            exp_dt = datetime.fromisoformat(iso)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt <= (now.astimezone(timezone.utc) + timedelta(seconds=90)):
                needs_refresh = True
        except ValueError:
            pass

    if needs_refresh:
        refresh_token = str(data.get("refresh_token") or "").strip()
        client_id = str(data.get("client_id") or "").strip()
        client_secret = str(data.get("client_secret") or "").strip()
        token_uri = str(data.get("token_uri") or "https://oauth2.googleapis.com/token").strip()
        if not (refresh_token and client_id and client_secret):
            return [], "Access token expired and refresh credentials are missing."
        if not token_uri.startswith("https://"):
            return [], "Invalid token_uri (must be https://)."
        body = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request(
            token_uri,
            data=body,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "hermes-lookout/0.9"},
        )
        try:
            with fetch(req, timeout=15) as resp:
                refreshed = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            return [], f"OAuth token refresh failed: {str(exc)[:140]}"
        access_token = str(refreshed.get("access_token") or "").strip()
        if not access_token:
            return [], "OAuth token refresh returned no access_token."

    url = "https://www.googleapis.com/calendar/v3/users/me/calendarList?minAccessRole=reader&maxResults=50"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Authorization": f"Bearer {access_token}", "User-Agent": "hermes-lookout/0.9"},
    )
    try:
        with fetch(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        return [], f"Calendar list GET failed: {str(exc)[:160]}"

    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return [], None
    out: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("deleted"):
            continue
        cid = str(item.get("id") or "").strip()
        if not cid:
            continue
        out.append({
            "id": cid,
            "summary": str(item.get("summaryOverride") or item.get("summary") or cid).strip(),
            "primary": "true" if item.get("primary") else "false",
            "access_role": str(item.get("accessRole") or "").strip(),
        })
    return out, None


class LookoutDashboardService:
    """Profile-scoped service powering both Web Dashboard and Desktop Panel APIs."""

    def __init__(
        self,
        *,
        home_provider: Callable[[], Path] = resolve_hermes_home,
        now_provider: Optional[Callable[[], datetime]] = None,
        calendar_discover_fn: Optional[Callable[..., tuple[list[dict[str, str]], Optional[str]]]] = None,
        warmup_fn: Optional[Callable[[Path, Mapping[str, Any]], tuple[list[dict[str, Any]], int, str, Optional[str]]]] = None,
    ) -> None:
        self._home_provider = home_provider
        self._now_provider = now_provider or (lambda: datetime.now().astimezone())
        self._calendar_discover_fn = calendar_discover_fn
        self._warmup_fn = warmup_fn

    def _home(self) -> Path:
        return self._home_provider()

    def get_overview(self) -> dict[str, Any]:
        home = self._home()
        now_dt = self._now_provider()
        now_ts = int(now_dt.timestamp())
        day_start = _local_day_start_ts(now_dt)

        raw_cfg = _read_yaml_config(home)
        plugins = raw_cfg.get("plugins") if isinstance(raw_cfg.get("plugins"), dict) else {}
        enabled_list = set(str(x) for x in (plugins.get("enabled") or []))
        entries = plugins.get("entries") if isinstance(plugins.get("entries"), dict) else {}

        l_entry = entries.get("hermes-lookout") if isinstance(entries.get("hermes-lookout"), dict) else {}
        l_set = l_entry.get("settings") if isinstance(l_entry.get("settings"), dict) else {}
        br = l_set.get("background_radar") if isinstance(l_set.get("background_radar"), dict) else {}
        dg = l_set.get("delivery_gate") if isinstance(l_set.get("delivery_gate"), dict) else {}

        ttl_days = int(br.get("proposal_expire_days", 7))
        quiet_raw = str(dg.get("quiet_hours", "22:00-07:30") if "quiet_hours" in dg else "22:00-07:30").strip()

        conn = _open_ledger_rw(home)
        try:
            # Apply the same auto-TTL housekeeping as /lookout inbox
            if ttl_days > 0:
                cutoff = now_ts - ttl_days * 86400
                conn.execute(
                    """
                    UPDATE proposals
                    SET state = 'expired', updated_at = ?
                    WHERE state = 'open'
                      AND created_at < ?
                      AND (snooze_until IS NULL OR snooze_until <= ?)
                    """,
                    (now_ts, cutoff, now_ts),
                )

            open_rows = conn.execute(
                "SELECT * FROM proposals WHERE state = 'open' ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, id DESC LIMIT 60"
            ).fetchall()
            history_rows = conn.execute(
                "SELECT * FROM proposals WHERE state IN ('resolved', 'expired', 'accepted', 'dismissed', 'declined') ORDER BY updated_at DESC LIMIT 30"
            ).fetchall()
            decline_rows = conn.execute(
                "SELECT * FROM declines WHERE expires_at > ? ORDER BY id DESC LIMIT 50",
                (now_ts,),
            ).fetchall()
            pushes_today = int(
                conn.execute("SELECT COUNT(*) FROM radar_pushes WHERE sent_at >= ?", (day_start,)).fetchone()[0]
            )
            unanswered_row = conn.execute(
                "SELECT value FROM radar_state WHERE key = 'unanswered_pushes'"
            ).fetchone()
            unanswered = int(unanswered_row["value"]) if unanswered_row and str(unanswered_row["value"]).isdigit() else 0
        finally:
            conn.close()

        open_active: list[dict[str, Any]] = []
        open_snoozed: list[dict[str, Any]] = []
        for r in open_rows:
            item = self._serialize_proposal(dict(r), now_ts=now_ts)
            if item["is_snoozed"]:
                open_snoozed.append(item)
            else:
                open_active.append(item)

        history = [self._serialize_proposal(dict(r), now_ts=now_ts) for r in history_rows]
        declines = [
            {
                "id": int(r["id"]),
                "summary": str(r["summary"]),
                "target_key": str(r["target_key"]),
                "created_at": _fmt_ts(int(r["created_at"])),
                "expires_at": _fmt_ts(int(r["expires_at"])),
            }
            for r in decline_rows
        ]

        # Companion hermes-lookout-comms snapshot (strictly read-only!)
        c_entry = entries.get("hermes-lookout-comms") if isinstance(entries.get("hermes-lookout-comms"), dict) else {}
        c_set = c_entry.get("settings") if isinstance(c_entry.get("settings"), dict) else {}
        c_mail = c_set.get("mail") if isinstance(c_set.get("mail"), dict) else {}
        c_cal = c_set.get("calendar") if isinstance(c_set.get("calendar"), dict) else {}
        comms_installed = (home / "plugins" / "hermes-lookout-comms").is_dir() or "hermes-lookout-comms" in enabled_list

        accounts_raw = c_mail.get("accounts") or []
        accounts = [str(a).strip() for a in accounts_raw if str(a).strip()]
        if not accounts and str(c_mail.get("account") or "").strip():
            accounts = [str(c_mail["account"]).strip()]
        if not accounts:
            accounts = ["default"]

        cal_ids = [str(cid).strip() for cid in (c_cal.get("calendar_ids") or ["primary"]) if str(cid).strip()] or ["primary"]

        return {
            "ok": True,
            "generated_at": _fmt_ts(now_ts),
            "lookout": {
                "mode": str(l_set.get("mode") or "shadow"),
                "radar_enabled": bool(br.get("enabled", False)),
                "notify_via_gateway": bool(br.get("notify_via_gateway", False)),
                "notify_channel": str(br.get("notify_channel") or "auto"),
                "max_pushes_per_day": int(br.get("max_pushes_per_day", 5)),
                "pushes_today": pushes_today,
                "adaptive_silence": bool(br.get("adaptive_silence", True)),
                "unanswered_pushes": unanswered,
                "telegram_inline_buttons": bool(br.get("telegram_inline_buttons", True)),
                "desktop_nudge_on_chat": bool(br.get("desktop_nudge_on_chat", True)),
                "scan_api_sessions": bool(br.get("scan_api_sessions", False)),
                "quiet_hours": quiet_raw or "off",
                "proposal_expire_days": ttl_days,
                "allow_gateway_injection": bool(l_entry.get("allow_gateway_injection", False)),
                "sources": list(br.get("sources") or ["cron_health", "recent_sessions", "markdown_tasks"]),
                "aggregate_profiles": list(br.get("aggregate_profiles") or []),
            },
            "counts": {
                "open": len(open_active),
                "snoozed": len(open_snoozed),
                "total_open": len(open_active) + len(open_snoozed),
                "declines": len(declines),
                "history": len(history),
            },
            "inbox": {
                "open": open_active,
                "snoozed": open_snoozed,
                "history": history,
            },
            "declines": declines,
            "comms": {
                "installed": comms_installed,
                "enabled": "hermes-lookout-comms" in enabled_list,
                "mode": str(c_set.get("mode") or "shadow"),
                "mail_enabled": bool(c_mail.get("enabled", True)),
                "mail_backend": str(c_mail.get("backend") or "auto"),
                "mail_accounts": accounts,
                "realtime_idle": bool(c_mail.get("realtime_idle", False)),
                "llm_triage": bool(c_mail.get("llm_triage", False)),
                "max_llm_triage_per_scan": int(c_mail.get("max_llm_triage_per_scan", 5)),
                "triage_cache_count": _count_comms_triage_cache_ro(home),
                "vip_senders": [str(s) for s in (c_mail.get("vip_senders") or [])],
                "ignore_senders": [str(s) for s in (c_mail.get("ignore_senders") or [])],
                "calendar_enabled": bool(c_cal.get("enabled", True)),
                "calendar_backend": str(c_cal.get("backend") or "auto"),
                "calendar_ids": cal_ids,
                "lookahead_hours": int(c_cal.get("lookahead_hours", 48)),
                "recorded_findings": _count_comms_findings_ro(home),
                "has_google_oauth": (home / "google_token.json").is_file(),
            },
        }

    def _serialize_proposal(self, row: dict[str, Any], *, now_ts: int) -> dict[str, Any]:
        snooze_until = row.get("snooze_until")
        is_snoozed = bool(snooze_until and int(snooze_until) > now_ts and row.get("state") == "open")
        return {
            "id": int(row["id"]),
            "source": str(row.get("source") or ""),
            "title": str(row.get("title") or ""),
            "reason": str(row.get("reason") or ""),
            "suggested_action": str(row.get("suggested_action") or ""),
            "state": str(row.get("state") or "open"),
            "priority": str(row.get("priority") or "normal").lower(),
            "created_at": _fmt_ts(row.get("created_at")),
            "updated_at": _fmt_ts(row.get("updated_at")),
            "snooze_until": _fmt_ts(int(snooze_until)) if is_snoozed else "",
            "is_snoozed": is_snoozed,
        }

    def proposal_action(self, proposal_id: int, action: str, duration: str = "") -> dict[str, Any]:
        act = (action or "").strip().lower()
        if act not in {"accept", "dismiss", "decline", "snooze"}:
            raise ValueError(f"Unsupported proposal action: {act!r}")

        home = self._home()
        now_dt = self._now_provider()
        now_ts = int(now_dt.timestamp())

        conn = _open_ledger_rw(home)
        try:
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (int(proposal_id),)).fetchone()
            if row is None:
                raise LookupError(f"Proposal #{proposal_id} not found.")
            prop = dict(row)

            # Interactive triage resets adaptive silence backoff
            conn.execute(
                "INSERT INTO radar_state (key, value, updated_at) VALUES ('unanswered_pushes', '0', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = '0', updated_at = excluded.updated_at",
                (now_ts,),
            )

            if act == "snooze":
                until_dt = parse_snooze_until(duration or "2h", now_dt)
                if until_dt is None:
                    raise ValueError(f"Invalid snooze duration: {duration!r}")
                until_ts = int(until_dt.timestamp())
                conn.execute(
                    """
                    UPDATE proposals
                    SET state = 'open', snooze_until = ?, notified_at = NULL,
                        desktop_shown_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (until_ts, now_ts, int(proposal_id)),
                )
                return {
                    "ok": True,
                    "proposal_id": int(proposal_id),
                    "action": act,
                    "message": f"Snoozed #{proposal_id} until {_fmt_ts(until_ts)}.",
                }

            state_map = {"accept": "accepted", "dismiss": "dismissed", "decline": "declined"}
            new_state = state_map[act]
            conn.execute(
                "UPDATE proposals SET state = ?, updated_at = ? WHERE id = ?",
                (new_state, now_ts, int(proposal_id)),
            )

            if act == "decline":
                raw_cfg = _read_yaml_config(home)
                cg = (
                    (raw_cfg.get("plugins") or {})
                    .get("entries", {})
                    .get("hermes-lookout", {})
                    .get("settings", {})
                    .get("conversation_guard", {})
                )
                expire_days = int(cg.get("decline_expire_days", 30)) if isinstance(cg, dict) else 30
                expires_at = now_ts + max(1, expire_days) * 86400
                prompt_norm = f"{prop['title']} {prop['reason']}".lower()[:400]
                fp = str(prop.get("fingerprint") or hashlib.sha256(prompt_norm.encode("utf-8")).hexdigest()[:32])
                conn.execute(
                    """
                    INSERT INTO declines
                        (fingerprint, target_key, schedule_norm, prompt_norm, summary, created_at, expires_at)
                    VALUES (?, '*', '', ?, ?, ?, ?)
                    """,
                    (fp, prompt_norm, str(prop["title"])[:180], now_ts, expires_at),
                )
                return {
                    "ok": True,
                    "proposal_id": int(proposal_id),
                    "action": act,
                    "message": f"Permanently declined #{proposal_id} (added to decline memory).",
                }

            return {
                "ok": True,
                "proposal_id": int(proposal_id),
                "action": act,
                "message": f"Marked #{proposal_id} as {new_state}.",
            }
        finally:
            conn.close()

    def forget_decline(self, decline_id: int) -> dict[str, Any]:
        conn = _open_ledger_rw(self._home())
        try:
            cur = conn.execute("DELETE FROM declines WHERE id = ?", (int(decline_id),))
            if cur.rowcount == 0:
                raise LookupError(f"Decline #{decline_id} not found.")
            return {"ok": True, "decline_id": int(decline_id), "message": f"Removed decline #{decline_id}."}
        finally:
            conn.close()

    def update_settings(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, Mapping):
            raise ValueError("Invalid settings payload.")

        def _apply(settings: dict[str, Any]) -> None:
            if "mode" in updates:
                mode = str(updates["mode"] or "").strip().lower()
                if mode not in VALID_MODES:
                    raise ValueError(f"Invalid mode {mode!r} (allowed: off, shadow, suggest, full).")
                settings["mode"] = mode

            dg = settings.setdefault("delivery_gate", {})
            if not isinstance(dg, dict):
                dg = {}
                settings["delivery_gate"] = dg
            if "quiet_hours" in updates:
                qh = validate_quiet_hours(str(updates["quiet_hours"] or ""))
                if qh is None:
                    raise ValueError("Invalid quiet_hours (expected HH:MM-HH:MM or off).")
                dg["quiet_hours"] = qh

            br = settings.setdefault("background_radar", {})
            if not isinstance(br, dict):
                br = {}
                settings["background_radar"] = br

            if "radar_enabled" in updates:
                br["enabled"] = bool(updates["radar_enabled"])
            if "notify_via_gateway" in updates:
                br["notify_via_gateway"] = bool(updates["notify_via_gateway"])
            if "adaptive_silence" in updates:
                br["adaptive_silence"] = bool(updates["adaptive_silence"])
            if "telegram_inline_buttons" in updates:
                br["telegram_inline_buttons"] = bool(updates["telegram_inline_buttons"])
            if "desktop_nudge_on_chat" in updates:
                br["desktop_nudge_on_chat"] = bool(updates["desktop_nudge_on_chat"])
            if "scan_api_sessions" in updates:
                br["scan_api_sessions"] = bool(updates["scan_api_sessions"])
            if "notify_channel" in updates:
                ch = str(updates["notify_channel"] or "").strip().lower()
                if ch not in VALID_CHANNELS:
                    raise ValueError(f"Invalid notify_channel {ch!r}.")
                br["notify_channel"] = ch
            if "max_pushes_per_day" in updates:
                lim = int(updates["max_pushes_per_day"])
                if lim < 0 or lim > 100:
                    raise ValueError("max_pushes_per_day must be between 0 and 100.")
                br["max_pushes_per_day"] = lim
            if "proposal_expire_days" in updates:
                days = int(updates["proposal_expire_days"])
                if days < 0 or days > 365:
                    raise ValueError("proposal_expire_days must be between 0 and 365.")
                br["proposal_expire_days"] = days

        _write_plugin_entry_settings(self._home(), "hermes-lookout", _apply)
        return {"ok": True, "message": "Lookout settings saved."}

    def update_comms_rule(self, kind: str, op: str, value: str) -> dict[str, Any]:
        k = (kind or "").strip().lower()
        operation = (op or "").strip().lower()
        val = (value or "").strip()
        if k not in {"vip", "ignore", "calendar"}:
            raise ValueError(f"Unsupported rule kind: {k!r}")
        if operation not in {"add", "remove"}:
            raise ValueError(f"Unsupported rule op: {operation!r}")
        if not val:
            raise ValueError("Rule value cannot be empty.")

        def _apply(settings: dict[str, Any]) -> None:
            if k in {"vip", "ignore"}:
                mail = settings.setdefault("mail", {})
                if not isinstance(mail, dict):
                    mail = {}
                    settings["mail"] = mail
                field_name = "vip_senders" if k == "vip" else "ignore_senders"
                pattern = val.lower()
                cur = [str(x).strip().lower() for x in (mail.get(field_name) or []) if str(x).strip()]
                if operation == "add":
                    if pattern not in cur:
                        cur.append(pattern)
                else:
                    cur = [x for x in cur if x != pattern]
                mail[field_name] = cur
            else:
                cal = settings.setdefault("calendar", {})
                if not isinstance(cal, dict):
                    cal = {}
                    settings["calendar"] = cal
                cur = [str(x).strip() for x in (cal.get("calendar_ids") or ["primary"]) if str(x).strip()] or ["primary"]
                if operation == "add":
                    if val not in cur:
                        cur.append(val)
                else:
                    cur = [x for x in cur if x != val] or ["primary"]
                cal["calendar_ids"] = cur

        _write_plugin_entry_settings(self._home(), "hermes-lookout-comms", _apply)
        return {"ok": True, "kind": k, "op": operation, "value": val, "message": f"Updated {k} rule ({operation}: {val})."}

    def update_comms_triage(
        self,
        *,
        enabled: Optional[bool] = None,
        max_per_scan: Optional[int] = None,
    ) -> dict[str, Any]:
        if enabled is None and max_per_scan is None:
            raise ValueError("Provide 'enabled' and/or 'max_per_scan'.")
        parsed_cap: Optional[int] = None
        if max_per_scan is not None:
            if isinstance(max_per_scan, bool):
                raise ValueError("max_per_scan must be an integer between 1 and 20.")
            try:
                parsed_cap = int(max_per_scan)
            except (TypeError, ValueError) as exc:
                raise ValueError("max_per_scan must be an integer between 1 and 20.") from exc
            if parsed_cap < 1 or parsed_cap > 20:
                raise ValueError("max_per_scan must be between 1 and 20.")

        def _apply(settings: dict[str, Any]) -> None:
            mail = settings.setdefault("mail", {})
            if not isinstance(mail, dict):
                mail = {}
                settings["mail"] = mail
            if enabled is not None:
                mail["llm_triage"] = bool(enabled)
            if parsed_cap is not None:
                mail["max_llm_triage_per_scan"] = parsed_cap

        updated = _write_plugin_entry_settings(self._home(), "hermes-lookout-comms", _apply)
        mail_out = updated.get("mail") if isinstance(updated.get("mail"), dict) else {}
        is_on = bool(mail_out.get("llm_triage", False))
        cap_out = int(mail_out.get("max_llm_triage_per_scan", 5))
        state_lbl = "ON (headers-only, cached)" if is_on else "OFF (0 tokens)"
        return {
            "ok": True,
            "llm_triage": is_on,
            "max_llm_triage_per_scan": cap_out,
            "message": f"Stage 2 AI header triage is now {state_lbl} (max {cap_out}/scan).",
        }

    def discover_calendars(self) -> dict[str, Any]:
        home = self._home()
        raw_cfg = _read_yaml_config(home)
        c_cal = (
            (raw_cfg.get("plugins") or {})
            .get("entries", {})
            .get("hermes-lookout-comms", {})
            .get("settings", {})
            .get("calendar", {})
        )
        token_override = str(c_cal.get("google_token_path") or "").strip() if isinstance(c_cal, dict) else ""
        active_ids = set(
            str(cid).strip()
            for cid in ((c_cal.get("calendar_ids") if isinstance(c_cal, dict) else None) or ["primary"])
            if str(cid).strip()
        )
        discover = self._calendar_discover_fn or _discover_google_calendars_readonly
        cals, err = discover(home, token_path_override=token_override, now_dt=self._now_provider())
        if err:
            return {"ok": False, "error": err, "calendars": []}
        enriched = [
            {
                **c,
                "active": c["id"] in active_ids or (c.get("primary") == "true" and "primary" in active_ids),
            }
            for c in cals
        ]
        return {"ok": True, "calendars": enriched}

    def run_contact_warmup(self) -> dict[str, Any]:
        home = self._home()
        raw_cfg = _read_yaml_config(home)
        c_set = (
            (raw_cfg.get("plugins") or {})
            .get("entries", {})
            .get("hermes-lookout-comms", {})
            .get("settings", {})
        )
        if self._warmup_fn is not None:
            cands, scanned, backend, err = self._warmup_fn(home, c_set if isinstance(c_set, dict) else {})
            if err and not cands:
                return {"ok": False, "error": err, "candidates": [], "scanned": scanned, "backend": backend}
            return {"ok": True, "candidates": cands, "scanned": scanned, "backend": backend, "note": err or ""}

        cfg_mod = _load_comms_companion_module(home, "config")
        mail_mod = _load_comms_companion_module(home, "mail_reader")
        an_mod = _load_comms_companion_module(home, "analyzer")
        if cfg_mod is None or mail_mod is None or an_mod is None:
            return {
                "ok": False,
                "error": "Install hermes-lookout-comms to run read-only contact warmup.",
                "candidates": [],
                "scanned": 0,
                "backend": "none",
            }
        comms_cfg = cfg_mod.load_comms_config(c_set if isinstance(c_set, dict) else {})
        headers, backend, err = mail_mod.read_recent_headers_for_warmup(
            comms_cfg.mail,
            limit=100,
            now_dt=self._now_provider(),
        )
        if err and not headers:
            return {"ok": False, "error": err, "candidates": [], "scanned": 0, "backend": backend}
        cands = an_mod.suggest_vip_candidates(
            headers,
            existing_vips=comms_cfg.mail.vip_senders,
            existing_ignores=comms_cfg.mail.ignore_senders,
            min_count=2,
            limit=10,
        )
        return {
            "ok": True,
            "candidates": cands,
            "scanned": len(headers),
            "backend": backend,
            "note": err or "",
        }


_service = LookoutDashboardService()


if APIRouter is not None:
    router = APIRouter()

    class _ProposalActionBody(BaseModel):
        action: str
        duration: str = ""

    class _CommsRuleBody(BaseModel):
        kind: str
        op: str
        value: str

    @router.get("/overview")
    def api_overview() -> dict[str, Any]:
        return _service.get_overview()

    @router.post("/proposals/{proposal_id}/action")
    def api_proposal_action(proposal_id: int, body: _ProposalActionBody) -> dict[str, Any]:
        try:
            return _service.proposal_action(proposal_id, body.action, body.duration)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.delete("/declines/{decline_id}")
    def api_forget_decline(decline_id: int) -> dict[str, Any]:
        try:
            return _service.forget_decline(decline_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/settings")
    def api_update_settings(body: dict[str, Any]) -> dict[str, Any]:
        try:
            return _service.update_settings(body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/comms/rules")
    def api_update_comms_rule(body: _CommsRuleBody) -> dict[str, Any]:
        try:
            return _service.update_comms_rule(body.kind, body.op, body.value)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/comms/triage")
    def api_update_comms_triage(body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Invalid triage payload.")
        raw_enabled = body.get("enabled")
        if raw_enabled is not None and not isinstance(raw_enabled, bool):
            raise HTTPException(status_code=400, detail="'enabled' must be a boolean.")
        try:
            return _service.update_comms_triage(
                enabled=raw_enabled,
                max_per_scan=body.get("max_per_scan"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/comms/calendars/discover")
    def api_discover_calendars() -> dict[str, Any]:
        return _service.discover_calendars()

    @router.post("/comms/warmup")
    def api_contact_warmup() -> dict[str, Any]:
        return _service.run_contact_warmup()
else:  # pragma: no cover
    router = None
