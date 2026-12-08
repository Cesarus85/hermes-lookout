"""Shared Dashboard & Desktop backend API for hermes-lookout (/api/plugins/hermes-lookout/).

Safety & zero-residue invariants:
- Reads/writes ONLY ``<HERMES_HOME>/plugin-data/hermes-lookout/ledger.db`` and reads
  ``<HERMES_HOME>/plugin-data/hermes-lookout-comms/comms.db`` strictly read-only (``?mode=ro``).
- Never reads or writes ``config.yaml`` directly and has zero third-party Python dependencies.
  Active plugin settings are read strictly read-only via Hermes's official public
  ``hermes_cli.config.load_config_readonly()`` API. Settings edits go through Hermes's own
  config writer (``/lookout`` commands via ``ctx.set_config``, Desktop Settings -> Plugins,
  or ``hermes-lookout-comms``'s own ``/comms`` & ``comms_rules`` interface).
- Never touches ``SOUL.md``, ``MEMORY.md``, ``cron/jobs.json``, ``auth.json``, or foreign config keys.
- Calendar discovery (``/comms/calendars/discover``) delegates to the installed
  ``hermes-lookout-comms`` companion (which uses Hermes's official ``oauth:`` grant via
  ``credentialed_provider_request`` — never reading credential files directly).
- Contact warmup (``/comms/warmup``) inspects ONLY envelope ``From`` + ``Date`` headers
  (never fetches bodies, never sets ``\\Seen``, never auto-enables anything).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Mapping, Optional

try:
    from fastapi import APIRouter, HTTPException
    from pydantic import BaseModel
except Exception:  # pragma: no cover - allows pure-stdlib unit tests without fastapi
    APIRouter = None  # type: ignore[assignment]
    HTTPException = None  # type: ignore[assignment]
    BaseModel = object  # type: ignore[assignment]

_DURATION_RE = re.compile(r"^(\d+)([mhd])$", re.IGNORECASE)
_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def resolve_hermes_home() -> Path:
    """Resolve the active profile's ``HERMES_HOME`` respecting Hermes dashboard scoping."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()).expanduser()
    except Exception:
        return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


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


def _read_readonly_config() -> Mapping[str, Any]:
    """Read the active Hermes profile config strictly read-only via Hermes's public API.

    Never mutates the returned mapping, never reads or writes ``config.yaml`` directly,
    and requires zero third-party packages.
    """
    try:
        from hermes_cli.config import load_config_readonly

        parsed = load_config_readonly()
        return parsed if isinstance(parsed, Mapping) else {}
    except Exception:
        return {}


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
        CREATE TABLE IF NOT EXISTS deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target_key TEXT NOT NULL,
            job_id TEXT NOT NULL,
            job_name TEXT NOT NULL,
            state TEXT NOT NULL,
            reason TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            sent_at INTEGER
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


def _read_comms_source_health_ro(home: Path) -> list[dict[str, Any]]:
    db_file = home / "plugin-data" / "hermes-lookout-comms" / "comms.db"
    if not db_file.is_file():
        return []
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT source_name, consecutive_failures, last_error, last_ok_at, alert_fingerprint
            FROM source_health
            ORDER BY source_name ASC
            """
        ).fetchall()
        return [
            {
                "source": str(r["source_name"]),
                "consecutive_failures": int(r["consecutive_failures"] or 0),
                "degraded": int(r["consecutive_failures"] or 0) > 0,
                "alerted": bool(str(r["alert_fingerprint"] or "").strip()),
                "last_error": str(r["last_error"] or ""),
                "last_ok_at": _fmt_ts(r["last_ok_at"]),
            }
            for r in rows
        ]
    except Exception:
        return []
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


class LookoutDashboardService:
    """Profile-scoped service powering both Web Dashboard and Desktop Panel APIs."""

    def __init__(
        self,
        *,
        home_provider: Callable[[], Path] = resolve_hermes_home,
        now_provider: Optional[Callable[[], datetime]] = None,
        config_provider: Optional[Callable[[], Mapping[str, Any]]] = None,
        calendar_discover_fn: Optional[Callable[..., tuple[list[dict[str, str]], Optional[str]]]] = None,
        warmup_fn: Optional[Callable[[Path, Mapping[str, Any]], tuple[list[dict[str, Any]], int, str, Optional[str]]]] = None,
    ) -> None:
        self._home_provider = home_provider
        self._now_provider = now_provider or (lambda: datetime.now().astimezone())
        self._config_provider = config_provider
        self._calendar_discover_fn = calendar_discover_fn
        self._warmup_fn = warmup_fn

    def _home(self) -> Path:
        return self._home_provider()

    def _read_config(self) -> Mapping[str, Any]:
        if self._config_provider is not None:
            try:
                cfg = self._config_provider()
                return cfg if isinstance(cfg, Mapping) else {}
            except Exception:
                return {}
        return _read_readonly_config()

    def get_overview(self) -> dict[str, Any]:
        home = self._home()
        now_dt = self._now_provider()
        now_ts = int(now_dt.timestamp())
        day_start = _local_day_start_ts(now_dt)

        raw_cfg = self._read_config()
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
            deliv_rows = conn.execute(
                """
                SELECT state, reason, COUNT(*) AS c
                FROM deliveries
                WHERE created_at >= ?
                GROUP BY state, reason
                """,
                (now_ts - 7 * 86400,),
            ).fetchall()
            deliv_7d = {
                "novel_delivered": 0,
                "repeat_muted": 0,
                "self_silent": 0,
                "held_or_flushed": 0,
                "saved_interruptions": 0,
            }
            for dr in deliv_rows:
                st = str(dr["state"] or "")
                rsn = str(dr["reason"] or "")
                cnt = int(dr["c"] or 0)
                if st == "sent" and rsn == "ok":
                    deliv_7d["novel_delivered"] += cnt
                elif st == "muted" and rsn == "repeat":
                    deliv_7d["repeat_muted"] += cnt
                elif st == "silent" and rsn == "self_silent":
                    deliv_7d["self_silent"] += cnt
                elif st in {"held", "expired"} or rsn == "digest_flushed":
                    deliv_7d["held_or_flushed"] += cnt
            deliv_7d["saved_interruptions"] = deliv_7d["repeat_muted"] + deliv_7d["held_or_flushed"]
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
                "overnight_catchup": bool(br.get("overnight_catchup", True)),
                "scan_api_sessions": bool(br.get("scan_api_sessions", False)),
                "quiet_hours": quiet_raw or "off",
                "proposal_expire_days": ttl_days,
                "allow_gateway_injection": bool(l_entry.get("allow_gateway_injection", False)),
                "sources": list(br.get("sources") or ["cron_health", "recent_sessions", "markdown_tasks"]),
                "aggregate_profiles": list(br.get("aggregate_profiles") or []),
                "delivery_stats_7d": deliv_7d,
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
                "source_health": _read_comms_source_health_ro(home),
                "has_google_oauth": comms_installed,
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
                raw_cfg = self._read_config()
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

    def discover_calendars(self) -> dict[str, Any]:
        home = self._home()
        raw_cfg = self._read_config()
        c_set = (
            (raw_cfg.get("plugins") or {})
            .get("entries", {})
            .get("hermes-lookout-comms", {})
            .get("settings", {})
        )
        c_cal = c_set.get("calendar") if isinstance(c_set, dict) and isinstance(c_set.get("calendar"), dict) else {}
        active_ids = set(
            str(cid).strip()
            for cid in (c_cal.get("calendar_ids") or ["primary"])
            if str(cid).strip()
        )
        if self._calendar_discover_fn is not None:
            cals, err = self._calendar_discover_fn(home, now_dt=self._now_provider())
        else:
            cfg_mod = _load_comms_companion_module(home, "config")
            cal_mod = _load_comms_companion_module(home, "calendar_reader")
            if cfg_mod is None or cal_mod is None or not hasattr(cal_mod, "list_google_calendars"):
                return {
                    "ok": False,
                    "error": (
                        "Install hermes-lookout-comms and sign in via "
                        "`hermes auth add hermes-lookout-comms:google-calendar` to discover Google Calendars."
                    ),
                    "calendars": [],
                }
            comms_cfg = cfg_mod.load_comms_config(c_set if isinstance(c_set, dict) else {})
            cals, err = cal_mod.list_google_calendars(comms_cfg.calendar, now_dt=self._now_provider())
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
        raw_cfg = self._read_config()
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

    @router.post("/comms/calendars/discover")
    def api_discover_calendars() -> dict[str, Any]:
        return _service.discover_calendars()

    @router.post("/comms/warmup")
    def api_contact_warmup() -> dict[str, Any]:
        return _service.run_contact_warmup()
else:  # pragma: no cover
    router = None
