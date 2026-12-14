"""Isolated SQLite storage for hermes-lookout.

All persistent data lives strictly under ``<HERMES_HOME>/plugin-data/hermes-lookout/``.
No other profile files are ever created or modified.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import threading
import time
from typing import Any, Iterable, Optional, Sequence

from .normalize import (
    date_markers_conflict,
    decline_topic_tokens,
    extract_canonical_date_markers,
    extract_entity_anchors,
    is_redacted_placeholder_text,
    meaningful_tokens,
    normalize_text,
    shared_meaningful_token_count,
    strip_proposal_boilerplate,
    text_similarity,
    token_overlap_score,
)

PLUGIN_STORAGE_NAME = "hermes-lookout"
DB_FILENAME = "ledger.db"

_EVENT_DATED_DECLINE_RE = re.compile(
    r"(?:\b(?:upcoming\s+event|schedule\s+overlap|tight\s+schedule|mail\s*↔\s*calendar|"
    r"einladung|invitation|termin|meeting|appointment|workshop|training|konferenz|"
    r"conference|flug|flight|arzt|zahnarzt|dentist|interview|prüfung|exam|elternabend)\b"
    r"|\b\d{1,2}:\d{2}\b|\b\d{1,2}\s*uhr\b)",
    re.IGNORECASE,
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS declines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL,
    target_key TEXT NOT NULL,
    schedule_norm TEXT NOT NULL,
    prompt_norm TEXT NOT NULL,
    summary TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT 'user_denied',
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_declines_active
    ON declines (expires_at, target_key, fingerprint);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_key TEXT NOT NULL,
    job_id TEXT NOT NULL,
    job_name TEXT NOT NULL,
    state TEXT NOT NULL,          -- held | sent | expired
    reason TEXT NOT NULL,         -- ok | cap | quiet | digest_flushed | max_hold_age
    body TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    sent_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_deliveries_target_state
    ON deliveries (target_key, state, created_at);

CREATE TABLE IF NOT EXISTS repeat_streaks (
    job_id TEXT PRIMARY KEY,
    job_name TEXT NOT NULL,
    last_fingerprint TEXT NOT NULL,
    streak_count INTEGER NOT NULL,
    notice_sent INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS created_jobs_audit (
    job_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    schedule TEXT NOT NULL,
    deliver TEXT NOT NULL,
    session_id TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS shadow_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at INTEGER NOT NULL,
    kind TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    job_id TEXT NOT NULL DEFAULT '',
    target_key TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_shadow_events_time
    ON shadow_events (created_at);

CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,             -- cron_health | recent_sessions | car_sessions | markdown_tasks | mcp:<server>
    title TEXT NOT NULL,
    reason TEXT NOT NULL,             -- explicit "Why?" explanation
    suggested_action TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open', -- open | accepted | dismissed | declined | resolved | expired
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    notified_at INTEGER,
    desktop_shown_at INTEGER,
    snooze_until INTEGER,
    priority TEXT NOT NULL DEFAULT 'normal',
    sensitive INTEGER NOT NULL DEFAULT 0,
    external_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_proposals_state
    ON proposals (state, created_at);

CREATE TABLE IF NOT EXISTS proposal_members (
    proposal_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    suggested_action TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'normal',
    sensitive INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (proposal_id, fingerprint)
);
CREATE INDEX IF NOT EXISTS idx_proposal_members_fp
    ON proposal_members (fingerprint);

CREATE TABLE IF NOT EXISTS radar_pushes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_key TEXT NOT NULL,
    proposal_count INTEGER NOT NULL,
    sent_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_radar_pushes_time
    ON radar_pushes (sent_at);

CREATE TABLE IF NOT EXISTS radar_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
"""


@dataclass(frozen=True)
class HeldItem:
    id: int
    job_id: str
    job_name: str
    reason: str
    body: str
    created_at: int


@dataclass(frozen=True)
class DeliveryDecision:
    action: str               # "deliver" | "hold"
    reason: str               # "ok" | "cap" | "quiet"
    sent_today: int
    held_items: tuple[HeldItem, ...]
    expired_count: int


def resolve_default_data_dir() -> Path:
    """Resolve the official Hermes plugin data directory via public API."""
    try:
        from plugins.plugin_storage import plugin_data_dir
        path = plugin_data_dir(PLUGIN_STORAGE_NAME)
    except Exception:
        hermes_home = Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()
        path = hermes_home / "plugin-data" / PLUGIN_STORAGE_NAME
        path.mkdir(parents=True, exist_ok=True)
    _chmod_safe(path, 0o700)
    return path


def _chmod_safe(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


class StoreClosedError(RuntimeError):
    """Raised when a permanently shut down store is accessed by a late worker."""


class ProactiveStore:
    """Thread-safe, profile-isolated SQLite ledger for hermes-lookout."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self._explicit_dir = Path(data_dir) if data_dir is not None else None
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._active_dir: Optional[Path] = None
        self._closed_permanently: bool = False

    @property
    def is_shutdown(self) -> bool:
        with self._lock:
            return self._closed_permanently

    @property
    def data_dir(self) -> Path:
        if self._closed_permanently:
            raise StoreClosedError("ProactiveStore has been shut down.")
        if self._explicit_dir is not None:
            self._explicit_dir.mkdir(parents=True, exist_ok=True)
            _chmod_safe(self._explicit_dir, 0o700)
            return self._explicit_dir
        return resolve_default_data_dir()

    @property
    def db_path(self) -> Path:
        return self.data_dir / DB_FILENAME

    def _connect(self) -> sqlite3.Connection:
        with self._lock:
            if self._closed_permanently:
                raise StoreClosedError("ProactiveStore has been shut down.")
            target_dir = self.data_dir
            if self._conn is not None and self._active_dir == target_dir:
                return self._conn
            self.close()
            db_file = target_dir / DB_FILENAME
            conn: Optional[sqlite3.Connection] = None
            if self._explicit_dir is None:
                try:
                    from plugins.plugin_storage import plugin_db
                    conn = plugin_db(PLUGIN_STORAGE_NAME, DB_FILENAME)
                except Exception:
                    conn = None
            if conn is None:
                conn = sqlite3.connect(
                    str(db_file),
                    timeout=5.0,
                    isolation_level=None,  # explicit BEGIN IMMEDIATE control
                    check_same_thread=False,
                )
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    conn.execute("PRAGMA busy_timeout=5000")
                except sqlite3.DatabaseError:
                    pass
            else:
                conn.isolation_level = None
            conn.row_factory = sqlite3.Row
            conn.executescript(_SCHEMA_SQL)
            # Forward-compatible migrations for existing v0.2.x / v0.3.x / v1.2.x databases
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(proposals)").fetchall()}
            if "notified_at" not in cols:
                conn.execute("ALTER TABLE proposals ADD COLUMN notified_at INTEGER")
            if "desktop_shown_at" not in cols:
                conn.execute("ALTER TABLE proposals ADD COLUMN desktop_shown_at INTEGER")
            if "snooze_until" not in cols:
                conn.execute("ALTER TABLE proposals ADD COLUMN snooze_until INTEGER")
            if "priority" not in cols:
                conn.execute("ALTER TABLE proposals ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'")
            if "sensitive" not in cols:
                conn.execute("ALTER TABLE proposals ADD COLUMN sensitive INTEGER NOT NULL DEFAULT 0")
            if "external_id" not in cols:
                conn.execute("ALTER TABLE proposals ADD COLUMN external_id TEXT NOT NULL DEFAULT ''")
            dec_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(declines)").fetchall()}
            if "reason" not in dec_cols:
                conn.execute("ALTER TABLE declines ADD COLUMN reason TEXT NOT NULL DEFAULT 'user_denied'")
            _chmod_safe(db_file, 0o600)
            self._conn = conn
            self._active_dir = target_dir
            return conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
                self._active_dir = None

    def shutdown(self) -> None:
        """Permanently close the store so late workers after unload cannot reopen or recreate it."""
        with self._lock:
            self._closed_permanently = True
            self.close()

    def purge_data_dir(self) -> bool:
        """Close DB and delete the plugin's entire data directory. Returns True if removed."""
        with self._lock:
            target_dir = self._explicit_dir or self._active_dir
            if target_dir is None:
                try:
                    from hermes_constants import get_hermes_home
                    candidate = get_hermes_home() / "plugin-data" / PLUGIN_STORAGE_NAME
                except Exception:
                    candidate = Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser() / "plugin-data" / PLUGIN_STORAGE_NAME
                target_dir = candidate
            self.close()
            if target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=False)
                return True
            return False

    # ── Declines ──────────────────────────────────────────────────────────

    def record_decline(
        self,
        *,
        fingerprint: str,
        target_key: str,
        schedule_norm: str,
        prompt_norm: str,
        summary: str,
        expire_days: int = 30,
        reason: str = "user_denied",
        now_ts: Optional[int] = None,
    ) -> int:
        now = int(time.time() if now_ts is None else now_ts)
        expires = now + max(1, expire_days) * 86400
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO declines
                        (fingerprint, target_key, schedule_norm, prompt_norm, summary, reason, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (fingerprint, target_key, schedule_norm, prompt_norm, summary[:200], reason, now, expires),
                )
                conn.execute("COMMIT")
                return int(cur.lastrowid)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def find_matching_decline(
        self,
        *,
        fingerprint: str,
        prompt_text: str,
        summary_text: str = "",
        target_key: str = "",
        similarity_threshold: float = 0.78,
        semantic: bool = True,
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        now = int(time.time() if now_ts is None else now_ts)
        norm_prompt = normalize_text(prompt_text, strip_numbers=True)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT id, fingerprint, target_key, schedule_norm, prompt_norm, summary, reason, created_at, expires_at
                FROM declines
                WHERE expires_at > ?
                ORDER BY created_at DESC
                LIMIT 200
                """,
                (now,),
            ).fetchall()

        # R04: Generic redaction placeholders must NEVER trigger semantic suppression across
        # independent sensitive items; only exact fingerprint matches apply.
        allow_semantic = bool(
            semantic
            and not is_redacted_placeholder_text(summary_text)
            and not is_redacted_placeholder_text(prompt_text)
        )
        cand_summary_core = strip_proposal_boilerplate(summary_text)
        cand_prompt_core = strip_proposal_boilerplate(prompt_text)
        cand_summary_toks = decline_topic_tokens(summary_text)
        cand_prompt_toks = decline_topic_tokens(prompt_text)
        cand_all_toks = cand_summary_toks | cand_prompt_toks
        cand_dates = extract_canonical_date_markers(summary_text or prompt_text)
        candidate_anchors = extract_entity_anchors(f"{cand_summary_core} {cand_prompt_core}")
        for row in rows:
            # Match same target or wildcard/unspecified target.
            row_target = row["target_key"]
            if target_key and row_target and target_key != row_target and "*" not in {target_key, row_target}:
                continue
            if row["fingerprint"] == fingerprint or row["fingerprint"] == fingerprint[:64]:
                return dict(row)
            if not allow_semantic:
                continue
            row_summary_raw = str(row["summary"] or "")
            row_prompt_raw = str(row["prompt_norm"] or "")
            if (
                not row_prompt_raw.strip()
                or is_redacted_placeholder_text(row_summary_raw)
                or is_redacted_placeholder_text(row_prompt_raw)
            ):
                # Exact-match-only or legacy redacted-placeholder decline row (R04).
                continue
            if (
                cand_dates[0]
                and (row_summary_raw or row_prompt_raw)
                and (
                    _EVENT_DATED_DECLINE_RE.search(summary_text or prompt_text)
                    or _EVENT_DATED_DECLINE_RE.search(row_summary_raw or row_prompt_raw)
                )
            ):
                row_dates = extract_canonical_date_markers(row_summary_raw or row_prompt_raw)
                if not row_dates[0] and row_prompt_raw:
                    row_dates = extract_canonical_date_markers(row_prompt_raw)
                if date_markers_conflict(cand_dates, row_dates):
                    continue
            row_summary_core = strip_proposal_boilerplate(row_summary_raw)
            row_prompt_core = strip_proposal_boilerplate(row_prompt_raw)
            row_summary_toks = decline_topic_tokens(row_summary_raw)
            row_prompt_toks = decline_topic_tokens(row_prompt_raw)
            row_all_toks = row_summary_toks | row_prompt_toks

            if cand_summary_core and row_summary_core:
                if text_similarity(cand_summary_core, row_summary_core) >= similarity_threshold:
                    return dict(row)
                # Catch short 2-word declined topics re-proposed with extra words or swapped order
                # (e.g. declined "Termin Zahnarzt" vs new "Zahnarzt Termin Erinnerung"), while never
                # colliding distinct topics like "Termin Autohaus" or mail/transport boilerplate.
                if min(len(cand_summary_toks), len(row_summary_toks)) >= 2 and (
                    cand_summary_toks <= row_summary_toks or row_summary_toks <= cand_summary_toks
                ):
                    return dict(row)
            # High-specificity anchor match (e.g. #158538, hermes-agent, depot-check) + at least 1 shared topic token
            row_anchors = extract_entity_anchors(f"{row_summary_core} {row_prompt_core}")
            if candidate_anchors and row_anchors and (candidate_anchors & row_anchors):
                if len(cand_all_toks & row_all_toks) >= 1:
                    return dict(row)
            # If both sides have concrete topic summaries with ZERO overlapping topic tokens,
            # do not let the loose 4-token prompt fallback match purely on shared sender/metadata words.
            summaries_disjoint = bool(
                cand_summary_toks
                and row_summary_toks
                and not (cand_summary_toks & row_summary_toks)
            )
            if cand_prompt_core and row_prompt_core:
                if text_similarity(cand_prompt_core, row_prompt_core) >= similarity_threshold:
                    return dict(row)
                # Length-invariant overlap strictly over boilerplate-free topic tokens
                denom = min(len(cand_prompt_toks), len(row_prompt_toks))
                if denom >= 3 and (len(cand_prompt_toks & row_prompt_toks) / denom) >= 0.68:
                    return dict(row)
                # Many shared rare topic tokens (excluding boilerplate and disjoint titled topics)
                if not summaries_disjoint and len(cand_prompt_toks & row_all_toks) >= 4:
                    return dict(row)
        return None

    def list_declines(self, *, include_expired: bool = False, now_ts: Optional[int] = None) -> list[dict[str, Any]]:
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            if include_expired:
                rows = conn.execute(
                    "SELECT * FROM declines ORDER BY created_at DESC LIMIT 100"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM declines WHERE expires_at > ? ORDER BY created_at DESC LIMIT 100",
                    (now,),
                ).fetchall()
            return [dict(r) for r in rows]

    def forget_decline(self, decline_id: int) -> bool:
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute("DELETE FROM declines WHERE id = ?", (decline_id,))
                conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def clear_declines(self) -> int:
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute("DELETE FROM declines")
                conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    # ── Repeat streaks ────────────────────────────────────────────────────

    def record_repeat_observation(
        self,
        *,
        job_id: str,
        job_name: str,
        fingerprint: str,
        threshold: int,
        now_ts: Optional[int] = None,
    ) -> tuple[int, bool]:
        """Update the repeat streak for *job_id*.

        Returns ``(streak_count, should_append_notice)``.
        """
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT last_fingerprint, streak_count, notice_sent FROM repeat_streaks WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if row is not None and row["last_fingerprint"] == fingerprint:
                    streak = int(row["streak_count"]) + 1
                    already_notified = bool(row["notice_sent"])
                else:
                    streak = 1
                    already_notified = False
                should_notify = (streak == threshold) and not already_notified
                notice_flag = 1 if (already_notified or should_notify) else 0
                conn.execute(
                    """
                    INSERT INTO repeat_streaks (job_id, job_name, last_fingerprint, streak_count, notice_sent, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(job_id) DO UPDATE SET
                        job_name = excluded.job_name,
                        last_fingerprint = excluded.last_fingerprint,
                        streak_count = excluded.streak_count,
                        notice_sent = excluded.notice_sent,
                        updated_at = excluded.updated_at
                    """,
                    (job_id, job_name[:120], fingerprint, streak, notice_flag, now),
                )
                conn.execute("COMMIT")
                return streak, should_notify
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def reset_repeat_streak(self, job_id: Optional[str] = None) -> int:
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if job_id:
                    cur = conn.execute("DELETE FROM repeat_streaks WHERE job_id = ?", (job_id,))
                else:
                    cur = conn.execute("DELETE FROM repeat_streaks")
                conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def list_repeat_streaks(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT * FROM repeat_streaks ORDER BY streak_count DESC, updated_at DESC LIMIT 50"
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Per-target delivery budget & held digest ──────────────────────────

    def evaluate_delivery(
        self,
        *,
        target_key: str,
        job_id: str,
        job_name: str,
        body: str,
        daily_cap: int,
        is_quiet: bool,
        max_hold_hours: int,
        max_digest_items: int,
        local_day_start_ts: int,
        commit_changes: bool = True,
        allow_digest_flush: bool = True,
        now_ts: Optional[int] = None,
    ) -> DeliveryDecision:
        """Atomically evaluate daily budget and quiet hours for *target_key*.

        When ``commit_changes=False`` (used in ``shadow`` mode), evaluates the
        exact decision without mutating the ledger.
        """
        now = int(time.time() if now_ts is None else now_ts)
        expire_cutoff = now - max(1, max_hold_hours) * 3600
        # R09: Strictly isolate destination keys. Legacy pre-H01 bare platform rows (e.g. "telegram")
        # lack recipient/thread identity and MUST NEVER be flushed to a recipient-scoped target —
        # even for the same job_id, which may have been retargeted from Chat A to Chat B.
        target_where = "target_key = ?"
        target_params: tuple[Any, ...] = (target_key,)

        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if commit_changes and ":" in target_key:
                    # Housekeeping only: expire stale legacy bare-platform held rows past max_hold_hours
                    # without ever flushing them into any recipient-scoped digest.
                    conn.execute(
                        """
                        UPDATE deliveries
                        SET state = 'expired', reason = 'max_hold_age'
                        WHERE state = 'held' AND target_key NOT LIKE '%:%' AND target_key != ? AND created_at < ?
                        """,
                        (target_key, expire_cutoff),
                    )
                sent_row = conn.execute(
                    f"""
                    SELECT COUNT(*) AS c FROM deliveries
                    WHERE {target_where} AND state = 'sent' AND reason = 'ok' AND sent_at >= ?
                    """,
                    (*target_params, local_day_start_ts),
                ).fetchone()
                sent_today = int(sent_row["c"]) if sent_row else 0

                hold_reason: Optional[str] = None
                if is_quiet:
                    hold_reason = "quiet"
                elif daily_cap > 0 and sent_today >= daily_cap:
                    hold_reason = "cap"

                if hold_reason is not None:
                    expired_row = conn.execute(
                        f"SELECT COUNT(*) AS c FROM deliveries WHERE {target_where} AND state = 'held' AND created_at < ?",
                        (*target_params, expire_cutoff),
                    ).fetchone()
                    expired_count = int(expired_row["c"]) if expired_row else 0
                    if commit_changes:
                        conn.execute(
                            """
                            INSERT INTO deliveries
                                (target_key, job_id, job_name, state, reason, body, created_at, sent_at)
                            VALUES (?, ?, ?, 'held', ?, ?, ?, NULL)
                            """,
                            (target_key, job_id, job_name[:120], hold_reason, body[:2000], now),
                        )
                        conn.execute("COMMIT")
                    else:
                        conn.execute("ROLLBACK")
                    return DeliveryDecision(
                        action="hold",
                        reason=hold_reason,
                        sent_today=sent_today,
                        held_items=(),
                        expired_count=expired_count,
                    )

                expired_count = 0
                if not allow_digest_flush:
                    # A08: Unverified/dynamic targets (no confirmed recipient identity) MUST NEVER
                    # auto-flush previously held content snippets to a potentially changed destination.
                    if commit_changes:
                        conn.execute(
                            f"""
                            UPDATE deliveries
                            SET state = 'expired', reason = 'unverified_recipient'
                            WHERE {target_where} AND state = 'held'
                            """,
                            target_params,
                        )
                    held_items: tuple[HeldItem, ...] = ()
                else:
                    if commit_changes:
                        exp_cur = conn.execute(
                            f"""
                            UPDATE deliveries
                            SET state = 'expired', reason = 'max_hold_age'
                            WHERE {target_where} AND state = 'held' AND created_at < ?
                            """,
                            (*target_params, expire_cutoff),
                        )
                        expired_count = int(exp_cur.rowcount)
                    else:
                        row = conn.execute(
                            f"SELECT COUNT(*) AS c FROM deliveries WHERE {target_where} AND state = 'held' AND created_at < ?",
                            (*target_params, expire_cutoff),
                        ).fetchone()
                        expired_count = int(row["c"]) if row else 0

                    held_rows = conn.execute(
                        f"""
                        SELECT id, job_id, job_name, reason, body, created_at
                        FROM deliveries
                        WHERE {target_where} AND state = 'held' AND created_at >= ?
                        ORDER BY created_at ASC
                        LIMIT ?
                        """,
                        (*target_params, expire_cutoff, max(1, max_digest_items)),
                    ).fetchall()
                    held_items = tuple(
                        HeldItem(
                            id=int(r["id"]),
                            job_id=str(r["job_id"]),
                            job_name=str(r["job_name"]),
                            reason=str(r["reason"]),
                            body=str(r["body"]),
                            created_at=int(r["created_at"]),
                        )
                        for r in held_rows
                    )

                if commit_changes:
                    conn.execute(
                        """
                        INSERT INTO deliveries
                            (target_key, job_id, job_name, state, reason, body, created_at, sent_at)
                        VALUES (?, ?, ?, 'sent', 'ok', ?, ?, ?)
                        """,
                        (target_key, job_id, job_name[:120], body[:400], now, now),
                    )
                    if held_items:
                        ids = [item.id for item in held_items]
                        placeholders = ",".join("?" for _ in ids)
                        conn.execute(
                            f"UPDATE deliveries SET state = 'sent', reason = 'digest_flushed', sent_at = ? "
                            f"WHERE id IN ({placeholders})",
                            [now, *ids],
                        )
                    conn.execute("COMMIT")
                else:
                    conn.execute("ROLLBACK")

                return DeliveryDecision(
                    action="deliver",
                    reason="ok",
                    sent_today=sent_today + (1 if commit_changes else 0),
                    held_items=held_items,
                    expired_count=expired_count,
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def reset_budget_today(self, local_day_start_ts: int) -> int:
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "DELETE FROM deliveries WHERE (state = 'sent' AND sent_at >= ?) OR state = 'held'",
                    (local_day_start_ts,),
                )
                conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def record_delivery_suppression(
        self,
        *,
        target_key: str,
        job_id: str,
        job_name: str,
        state: str,
        reason: str,
        now_ts: Optional[int] = None,
    ) -> None:
        """Record a non-delivered cron outcome (e.g. ``muted``/``repeat`` or ``silent``/``self_silent``)."""
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO deliveries
                        (target_key, job_id, job_name, state, reason, body, created_at, sent_at)
                    VALUES (?, ?, ?, ?, ?, '', ?, NULL)
                    """,
                    (target_key[:120], job_id[:120], job_name[:120], state[:24], reason[:32], now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def cron_efficiency_stats(self, *, since_ts: int) -> dict[str, Any]:
        """Aggregate per-job and overall Delivery Gate efficiency metrics since *since_ts*."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT job_id, job_name, state, reason, COUNT(*) AS c
                FROM deliveries
                WHERE created_at >= ?
                GROUP BY job_id, job_name, state, reason
                """,
                (int(since_ts),),
            ).fetchall()

        by_job: dict[str, dict[str, Any]] = {}
        totals = {
            "novel_delivered": 0,
            "repeat_muted": 0,
            "self_silent": 0,
            "held_or_flushed": 0,
            "saved_interruptions": 0,
        }
        for r in rows:
            jid = str(r["job_id"] or "")
            jname = str(r["job_name"] or jid)
            st = str(r["state"] or "")
            rsn = str(r["reason"] or "")
            cnt = int(r["c"] or 0)
            entry = by_job.setdefault(
                jid,
                {
                    "job_id": jid,
                    "job_name": jname,
                    "novel_delivered": 0,
                    "repeat_muted": 0,
                    "self_silent": 0,
                    "held_or_flushed": 0,
                    "total_runs": 0,
                },
            )
            entry["job_name"] = jname or entry["job_name"]
            if st == "sent" and rsn == "ok":
                entry["novel_delivered"] += cnt
                totals["novel_delivered"] += cnt
            elif st == "muted" and rsn == "repeat":
                entry["repeat_muted"] += cnt
                totals["repeat_muted"] += cnt
            elif st == "silent" and rsn == "self_silent":
                entry["self_silent"] += cnt
                totals["self_silent"] += cnt
            elif st in {"held", "expired"} or rsn == "digest_flushed":
                entry["held_or_flushed"] += cnt
                totals["held_or_flushed"] += cnt
            entry["total_runs"] += cnt

        totals["saved_interruptions"] = totals["repeat_muted"] + totals["held_or_flushed"]
        return {"totals": totals, "by_job": by_job}

    def list_held_deliveries_since(self, since_ts: int, *, limit: int = 5) -> list[dict[str, Any]]:
        """Return currently held cron deliveries created after *since_ts*."""
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT id, target_key, job_id, job_name, reason, body, created_at
                FROM deliveries
                WHERE state = 'held' AND created_at > ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (int(since_ts), max(1, min(limit, 20))),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Audit & Shadow log ────────────────────────────────────────────────

    def record_created_job(
        self,
        *,
        job_id: str,
        name: str,
        schedule: str,
        deliver: str,
        session_id: str,
        now_ts: Optional[int] = None,
    ) -> None:
        if not job_id:
            return
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO created_jobs_audit
                        (job_id, name, schedule, deliver, session_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (job_id, name[:160], schedule[:120], deliver[:120], session_id[:120], now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def list_created_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT * FROM created_jobs_audit ORDER BY created_at DESC LIMIT 200"
            ).fetchall()
            return [dict(r) for r in rows]

    def log_shadow_event(
        self,
        *,
        kind: str,
        summary: str,
        session_id: str = "",
        job_id: str = "",
        target_key: str = "",
        detail: Optional[dict[str, Any]] = None,
        limit: int = 500,
        now_ts: Optional[int] = None,
    ) -> None:
        now = int(time.time() if now_ts is None else now_ts)
        detail_json = json.dumps(detail or {}, ensure_ascii=False)[:1000]
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO shadow_events
                        (created_at, kind, session_id, job_id, target_key, summary, detail_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (now, kind[:64], session_id[:120], job_id[:120], target_key[:120], summary[:300], detail_json),
                )
                conn.execute(
                    """
                    DELETE FROM shadow_events
                    WHERE id NOT IN (
                        SELECT id FROM shadow_events ORDER BY id DESC LIMIT ?
                    )
                    """,
                    (max(50, limit),),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def list_shadow_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT * FROM shadow_events ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            ).fetchall()
            return [dict(r) for r in rows]

    # ── Proposals Inbox (v0.2 Read-Only Background Scanner) ───────────────

    def upsert_proposal(
        self,
        *,
        fingerprint: str,
        source: str,
        title: str,
        reason: str,
        suggested_action: str,
        priority: str = "normal",
        sensitive: bool = False,
        external_id: str = "",
        now_ts: Optional[int] = None,
    ) -> Optional[int]:
        """Insert a new open proposal if *fingerprint* has not been seen before.

        Returns the new proposal id, or ``None`` if an identical proposal already exists
        (whether open, accepted, dismissed, declined, resolved, or expired).
        """
        now = int(time.time() if now_ts is None else now_ts)
        prio = (priority or "normal").strip().lower()
        if prio not in {"high", "normal", "low"}:
            prio = "normal"
        fp = str(fingerprint or "").strip()[:64]
        if not fp:
            return None
        sens_int = 1 if sensitive else 0
        ext_id = str(external_id or "").strip()[:160]
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT id, state FROM proposals WHERE fingerprint = ?",
                    (fp,),
                ).fetchone()
                if existing is not None:
                    if str(existing["state"] or "") == "resolved":
                        # A previously resolved condition (e.g. recovered cron job or resolved
                        # source_health alert) has genuinely recurred -> reopen cleanly.
                        pid = int(existing["id"])
                        conn.execute(
                            """
                            UPDATE proposals
                            SET source = ?, title = ?, reason = ?, suggested_action = ?,
                                state = 'open', priority = ?, sensitive = ?, external_id = ?,
                                created_at = ?, updated_at = ?,
                                notified_at = NULL, desktop_shown_at = NULL, snooze_until = NULL
                            WHERE id = ?
                            """,
                            (
                                source[:64],
                                title[:180],
                                reason[:280],
                                suggested_action[:280],
                                prio,
                                sens_int,
                                ext_id,
                                now,
                                now,
                                pid,
                            ),
                        )
                        conn.execute("DELETE FROM proposal_members WHERE proposal_id = ?", (pid,))
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO proposal_members
                                (proposal_id, fingerprint, source, title, reason, suggested_action, priority, sensitive, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (pid, fp, source[:64], title[:180], reason[:280], suggested_action[:280], prio, sens_int, now),
                        )
                        conn.execute("COMMIT")
                        return pid
                    conn.execute("ROLLBACK")
                    return None
                # Also guard against re-inserting a fingerprint currently grouped inside an open proposal.
                existing_member = conn.execute(
                    """
                    SELECT pm.proposal_id FROM proposal_members pm
                    JOIN proposals p ON p.id = pm.proposal_id
                    WHERE pm.fingerprint = ? AND p.state = 'open'
                    """,
                    (fp,),
                ).fetchone()
                if existing_member is not None:
                    conn.execute("ROLLBACK")
                    return None
                cur = conn.execute(
                    """
                    INSERT INTO proposals
                        (fingerprint, source, title, reason, suggested_action, state, created_at, updated_at, priority, sensitive, external_id)
                    VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)
                    """,
                    (
                        fp,
                        source[:64],
                        title[:180],
                        reason[:280],
                        suggested_action[:280],
                        now,
                        now,
                        prio,
                        sens_int,
                        ext_id,
                    ),
                )
                pid = int(cur.lastrowid)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO proposal_members
                        (proposal_id, fingerprint, source, title, reason, suggested_action, priority, sensitive, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (pid, fp, source[:64], title[:180], reason[:280], suggested_action[:280], prio, sens_int, now),
                )
                conn.execute("COMMIT")
                return pid
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def find_similar_proposal(
        self,
        *,
        title: str,
        reason: str,
        source: str = "",
        external_id: str = "",
        similarity_threshold: float = 0.72,
    ) -> Optional[dict[str, Any]]:
        """Return the matching open proposal row if semantically a near-duplicate, else ``None``.

        Only compares against ``state = 'open'`` proposals. Preserves distinct mail accounts
        (different leading ``[account]`` tags) and distinct non-empty ``external_id`` values
        on same-source ``mail`` items while keeping cross-source ``mail`` <-> ``calendar`` dedup.
        """
        cand_tag = _extract_bracket_tag(title)
        cand_prefix, cand_core = _split_proposal_prefix(title)
        src_norm = (source or "").strip().lower()
        ext_norm = str(external_id or "").strip()
        comms_sources = {"mail", "calendar", "mail_calendar"}
        template_sources = {
            "mail", "calendar", "mail_calendar", "source_health",
            "cron_health", "markdown_tasks",
        }
        multi_check_sources = {"cron_health", "markdown_tasks"}
        is_template_src = src_norm in template_sources or src_norm.startswith("peer:")
        cand_dates = extract_canonical_date_markers(cand_core) if is_template_src else (frozenset(), frozenset())
        cand_text = cand_core if is_template_src else f"{cand_core} {reason}".strip()
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """
                SELECT id, fingerprint, source, title, reason, priority, sensitive, external_id
                FROM proposals
                WHERE state = 'open'
                ORDER BY created_at DESC LIMIT 200
                """
            ).fetchall()
        for row in rows:
            row_src = str(row["source"] or "").strip().lower()
            if src_norm and row_src and row_src != src_norm:
                if not (src_norm in comms_sources and row_src in comms_sources):
                    continue
            ex_title = str(row["title"] or "")
            ex_tag = _extract_bracket_tag(ex_title)
            ex_prefix, ex_core = _split_proposal_prefix(ex_title)
            if not cand_core or not ex_core:
                continue
            # Preserve distinct accounts / UIDs on same-source mail items (H08).
            if src_norm == "mail" and row_src == "mail":
                if cand_tag and ex_tag and cand_tag != ex_tag:
                    continue
                row_ext = str(row["external_id"] or "").strip()
                if ext_norm and row_ext and ext_norm != row_ext:
                    continue
            # Distinct health/task check types on the same job/task (e.g. "Ungated agent watcher"
            # vs "Broadcast delivery" for "Slack Poller") are separate actionable findings.
            if src_norm in multi_check_sources and cand_prefix and ex_prefix and cand_prefix != ex_prefix:
                continue
            if is_template_src and cand_dates[0]:
                ex_dates = extract_canonical_date_markers(ex_core)
                if date_markers_conflict(cand_dates, ex_dates):
                    continue
            if text_similarity(cand_core, ex_core) >= similarity_threshold:
                return dict(row)
            if token_overlap_score(cand_core, ex_core) >= 0.80:
                return dict(row)
            if not is_template_src and row_src not in template_sources and not row_src.startswith("peer:"):
                existing = f"{ex_core} {row['reason']}".strip()
                if token_overlap_score(cand_text, existing) >= 0.75:
                    return dict(row)
        return None

    def has_similar_proposal(
        self,
        *,
        title: str,
        reason: str,
        source: str = "",
        external_id: str = "",
        similarity_threshold: float = 0.72,
    ) -> bool:
        """Return True if a currently open proposal is semantically a near-duplicate."""
        return (
            self.find_similar_proposal(
                title=title,
                reason=reason,
                source=source,
                external_id=external_id,
                similarity_threshold=similarity_threshold,
            )
            is not None
        )

    def attach_proposal_member_status(
        self,
        proposal_id: int,
        *,
        fingerprint: str,
        source: str,
        title: str,
        reason: str,
        suggested_action: str,
        priority: str = "normal",
        sensitive: bool = False,
        now_ts: Optional[int] = None,
    ) -> str:
        """Attach *fingerprint* to an open proposal and return explicit outcome status (A03).

        Returns one of ``'attached'``, ``'already_member'``, or ``'target_closed'``.
        """
        fp = str(fingerprint or "").strip()[:64]
        if not fp:
            return "target_closed"
        prio = (priority or "normal").strip().lower()
        if prio not in {"high", "normal", "low"}:
            prio = "normal"
        sens_int = 1 if sensitive else 0
        now = int(time.time() if now_ts is None else now_ts)
        rank = {"high": 0, "normal": 1, "low": 2}
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                prop = conn.execute(
                    "SELECT id, fingerprint, source, title, reason, suggested_action, priority, sensitive, created_at "
                    "FROM proposals WHERE id = ? AND state = 'open'",
                    (int(proposal_id),),
                ).fetchone()
                if prop is None:
                    conn.execute("ROLLBACK")
                    return "target_closed"
                # Ensure primary proposal itself is represented in proposal_members (legacy DB upgrade).
                conn.execute(
                    """
                    INSERT OR IGNORE INTO proposal_members
                        (proposal_id, fingerprint, source, title, reason, suggested_action, priority, sensitive, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(prop["id"]),
                        str(prop["fingerprint"]),
                        str(prop["source"]),
                        str(prop["title"]),
                        str(prop["reason"]),
                        str(prop["suggested_action"]),
                        str(prop["priority"] or "normal"),
                        int(prop["sensitive"] or 0),
                        int(prop["created_at"]),
                    ),
                )
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO proposal_members
                        (proposal_id, fingerprint, source, title, reason, suggested_action, priority, sensitive, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(prop["id"]),
                        fp,
                        source[:64],
                        title[:180],
                        reason[:280],
                        suggested_action[:280],
                        prio,
                        sens_int,
                        now,
                    ),
                )
                # Escalate priority/sensitivity if the newly grouped member is stricter.
                cur_prio = str(prop["priority"] or "normal").lower()
                new_prio = prio if rank.get(prio, 1) < rank.get(cur_prio, 1) else cur_prio
                new_sens = 1 if (int(prop["sensitive"] or 0) or sens_int) else 0
                if new_prio != cur_prio or new_sens != int(prop["sensitive"] or 0):
                    conn.execute(
                        "UPDATE proposals SET priority = ?, sensitive = ?, updated_at = ? WHERE id = ?",
                        (new_prio, new_sens, now, int(prop["id"])),
                    )
                conn.execute("COMMIT")
                return "attached" if int(cur.rowcount) > 0 else "already_member"
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def attach_proposal_member(
        self,
        proposal_id: int,
        *,
        fingerprint: str,
        source: str,
        title: str,
        reason: str,
        suggested_action: str,
        priority: str = "normal",
        sensitive: bool = False,
        now_ts: Optional[int] = None,
    ) -> bool:
        """Attach *fingerprint* as a grouped member of an open proposal so partial resolve preserves it."""
        return (
            self.attach_proposal_member_status(
                proposal_id,
                fingerprint=fingerprint,
                source=source,
                title=title,
                reason=reason,
                suggested_action=suggested_action,
                priority=priority,
                sensitive=sensitive,
                now_ts=now_ts,
            )
            == "attached"
        )

    def clear_open_proposals(self) -> int:
        """Delete all currently open proposals (preserves declined/dismissed history)."""
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "DELETE FROM proposal_members WHERE proposal_id IN (SELECT id FROM proposals WHERE state = 'open')"
                )
                cur = conn.execute("DELETE FROM proposals WHERE state = 'open'")
                conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def list_unshown_desktop_proposals(
        self,
        limit: int = 5,
        *,
        now_ts: Optional[int] = None,
        max_age_days: int = 0,
    ) -> list[dict[str, Any]]:
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            if int(max_age_days) > 0:
                cutoff = now - int(max_age_days) * 86400
                rows = conn.execute(
                    """
                    SELECT * FROM proposals
                    WHERE state = 'open'
                      AND desktop_shown_at IS NULL
                      AND (snooze_until IS NULL OR snooze_until <= ?)
                      AND COALESCE(snooze_until, created_at) >= ?
                    ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, created_at DESC
                    LIMIT ?
                    """,
                    (now, cutoff, max(1, min(limit, 25))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM proposals
                    WHERE state = 'open'
                      AND desktop_shown_at IS NULL
                      AND (snooze_until IS NULL OR snooze_until <= ?)
                    ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, created_at DESC
                    LIMIT ?
                    """,
                    (now, max(1, min(limit, 25))),
                ).fetchall()
            return [dict(r) for r in rows]

    def mark_proposals_desktop_shown(self, proposal_ids: list[int], *, now_ts: Optional[int] = None) -> None:
        if not proposal_ids:
            return
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                placeholders = ",".join("?" for _ in proposal_ids)
                conn.execute(
                    f"UPDATE proposals SET desktop_shown_at = ? WHERE id IN ({placeholders})",
                    [now, *proposal_ids],
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def list_unnotified_open_proposals(
        self,
        limit: int = 5,
        *,
        now_ts: Optional[int] = None,
        max_age_days: int = 0,
    ) -> list[dict[str, Any]]:
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            if int(max_age_days) > 0:
                cutoff = now - int(max_age_days) * 86400
                rows = conn.execute(
                    """
                    SELECT * FROM proposals
                    WHERE state = 'open'
                      AND notified_at IS NULL
                      AND (snooze_until IS NULL OR snooze_until <= ?)
                      AND COALESCE(snooze_until, created_at) >= ?
                    ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, created_at DESC
                    LIMIT ?
                    """,
                    (now, cutoff, max(1, min(limit, 25))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM proposals
                    WHERE state = 'open'
                      AND notified_at IS NULL
                      AND (snooze_until IS NULL OR snooze_until <= ?)
                    ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, created_at DESC
                    LIMIT ?
                    """,
                    (now, max(1, min(limit, 25))),
                ).fetchall()
            return [dict(r) for r in rows]

    def count_radar_pushes_since(self, since_ts: int) -> int:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT COUNT(*) FROM radar_pushes WHERE sent_at >= ?",
                (since_ts,),
            ).fetchone()
            return int(row[0]) if row else 0

    def record_radar_push(
        self,
        *,
        target_key: str,
        proposal_ids: list[int],
        now_ts: Optional[int] = None,
        escalate_backoff: bool = True,
    ) -> None:
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO radar_pushes (target_key, proposal_count, sent_at) VALUES (?, ?, ?)",
                    (target_key[:120], len(proposal_ids), now),
                )
                if proposal_ids:
                    placeholders = ",".join("?" for _ in proposal_ids)
                    conn.execute(
                        f"UPDATE proposals SET notified_at = ? WHERE id IN ({placeholders})",
                        [now, *proposal_ids],
                    )
                if escalate_backoff:
                    prev_row = conn.execute(
                        "SELECT value FROM radar_state WHERE key = 'unanswered_pushes'"
                    ).fetchone()
                    prev_unanswered = int(prev_row["value"]) if (prev_row and str(prev_row["value"]).isdigit()) else 0
                    conn.execute(
                        "INSERT OR REPLACE INTO radar_state (key, value, updated_at) VALUES ('unanswered_pushes', ?, ?)",
                        (str(prev_unanswered + 1), now),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO radar_state (key, value, updated_at) VALUES ('last_push_ts', ?, ?)",
                        (str(now), now),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def get_adaptive_push_state(self) -> tuple[int, Optional[int]]:
        """Return ``(unanswered_pushes, last_push_ts)`` for adaptive silence backoff."""
        with self._lock:
            conn = self._connect()
            rows = {
                str(r["key"]): str(r["value"])
                for r in conn.execute(
                    "SELECT key, value FROM radar_state WHERE key IN ('unanswered_pushes', 'last_push_ts')"
                ).fetchall()
            }
            unanswered = int(rows["unanswered_pushes"]) if rows.get("unanswered_pushes", "").isdigit() else 0
            last_ts = int(rows["last_push_ts"]) if rows.get("last_push_ts", "").isdigit() else None
            return unanswered, last_ts

    def reset_unanswered_pushes(self, *, now_ts: Optional[int] = None) -> int:
        """Reset adaptive silence backoff when the user interacts in chat."""
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT value FROM radar_state WHERE key = 'unanswered_pushes'"
            ).fetchone()
            prev = int(row["value"]) if (row and str(row["value"]).isdigit()) else 0
            if prev == 0:
                return 0
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO radar_state (key, value, updated_at) VALUES ('unanswered_pushes', '0', ?)",
                    (now,),
                )
                conn.execute("COMMIT")
                return prev
            except Exception:
                conn.execute("ROLLBACK")
                raise

    # ── Cross-device interactive watermark & catch-up tracking (v1.1) ─────

    def record_interactive_turn(self, *, now_ts: Optional[int] = None) -> Optional[int]:
        """Advance ``last_interactive_ts`` to *now_ts* and return the previous timestamp (or None)."""
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT value FROM radar_state WHERE key = 'last_interactive_ts'"
                ).fetchone()
                prev = int(row["value"]) if (row and str(row["value"]).isdigit()) else None
                conn.execute(
                    "INSERT OR REPLACE INTO radar_state (key, value, updated_at) VALUES ('last_interactive_ts', ?, ?)",
                    (str(now), now),
                )
                conn.execute("COMMIT")
                return prev
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def get_catchup_seen_runs(self) -> dict[str, int]:
        """Return ``{job_id: last_seen_run_ts}`` already surfaced in overnight catch-up."""
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT value FROM radar_state WHERE key = 'catchup_seen_runs'"
            ).fetchone()
            if row is None:
                return {}
            try:
                parsed = json.loads(str(row["value"]))
            except (ValueError, TypeError):
                return {}
            if not isinstance(parsed, dict):
                return {}
            out: dict[str, int] = {}
            for k, v in parsed.items():
                try:
                    out[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue
            return out

    def mark_catchup_runs_seen(self, updates: dict[str, int], *, now_ts: Optional[int] = None) -> None:
        if not updates:
            return
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT value FROM radar_state WHERE key = 'catchup_seen_runs'"
                ).fetchone()
                cur: dict[str, int] = {}
                if row is not None:
                    try:
                        parsed = json.loads(str(row["value"]))
                        if isinstance(parsed, dict):
                            cur = {str(k): int(v) for k, v in parsed.items() if str(k)}
                    except (ValueError, TypeError):
                        cur = {}
                for k, v in updates.items():
                    key = str(k).strip()
                    if key:
                        cur[key] = max(cur.get(key, 0), int(v))
                # Keep newest 100 entries so radar_state stays bounded forever
                if len(cur) > 100:
                    cur = dict(sorted(cur.items(), key=lambda kv: kv[1], reverse=True)[:100])
                conn.execute(
                    "INSERT OR REPLACE INTO radar_state (key, value, updated_at) VALUES ('catchup_seen_runs', ?, ?)",
                    (json.dumps(cur, ensure_ascii=False), now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def list_proposals(self, *, state: Optional[str] = "open", limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            if state:
                rows = conn.execute(
                    "SELECT * FROM proposals WHERE state = ? ORDER BY created_at DESC LIMIT ?",
                    (state, max(1, min(limit, 100))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM proposals ORDER BY created_at DESC LIMIT ?",
                    (max(1, min(limit, 100)),),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_proposal(self, proposal_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
            return dict(row) if row is not None else None

    def set_proposal_state(self, proposal_id: int, new_state: str, *, now_ts: Optional[int] = None) -> Optional[dict[str, Any]]:
        if new_state not in {"open", "accepted", "dismissed", "declined", "resolved", "expired"}:
            raise ValueError(f"invalid proposal state: {new_state!r}")
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return None
                conn.execute(
                    "UPDATE proposals SET state = ?, snooze_until = NULL, updated_at = ? WHERE id = ?",
                    (new_state, now, proposal_id),
                )
                if new_state != "open":
                    conn.execute("DELETE FROM proposal_members WHERE proposal_id = ?", (proposal_id,))
                conn.execute("COMMIT")
                updated = dict(row)
                updated["state"] = new_state
                updated["snooze_until"] = None
                updated["updated_at"] = now
                return updated
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def snooze_proposal(
        self,
        proposal_id: int,
        *,
        until_ts: int,
        now_ts: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Defer an open proposal until ``until_ts`` and clear notification markers so it re-notifies."""
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
                if row is None or str(row["state"]) != "open":
                    conn.execute("ROLLBACK")
                    return None
                conn.execute(
                    """
                    UPDATE proposals
                    SET snooze_until = ?, notified_at = NULL, desktop_shown_at = NULL, updated_at = ?
                    WHERE id = ? AND state = 'open'
                    """,
                    (int(until_ts), now, proposal_id),
                )
                conn.execute("COMMIT")
                updated = dict(row)
                updated["snooze_until"] = int(until_ts)
                updated["notified_at"] = None
                updated["desktop_shown_at"] = None
                updated["updated_at"] = now
                return updated
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def resolve_proposals_by_fingerprints(
        self,
        fingerprints: Sequence[str],
        *,
        now_ts: Optional[int] = None,
    ) -> int:
        """Auto-resolve open proposals whose source item was read/completed/expired.

        For grouped proposals with multiple active ``proposal_members``, resolving one
        fingerprint removes only that member and promotes a remaining member so other
        distinct emails stay visibly open until they are also resolved (H08).
        """
        unique = sorted({str(fp).strip()[:64] for fp in fingerprints if str(fp or "").strip()})
        if not unique:
            return 0
        now = int(time.time() if now_ts is None else now_ts)
        unique_set = set(unique)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                placeholders = ",".join("?" for _ in unique)
                direct_rows = conn.execute(
                    f"SELECT id, fingerprint FROM proposals WHERE state = 'open' AND fingerprint IN ({placeholders})",
                    unique,
                ).fetchall()
                member_rows = conn.execute(
                    f"""
                    SELECT DISTINCT pm.proposal_id AS id
                    FROM proposal_members pm
                    JOIN proposals p ON p.id = pm.proposal_id
                    WHERE p.state = 'open' AND pm.fingerprint IN ({placeholders})
                    """,
                    unique,
                ).fetchall()
                affected_ids = sorted(
                    {int(r["id"]) for r in direct_rows} | {int(r["id"]) for r in member_rows}
                )
                if not affected_ids:
                    conn.execute("ROLLBACK")
                    return 0

                resolved_count = 0
                for pid in affected_ids:
                    prop = conn.execute(
                        "SELECT id, fingerprint FROM proposals WHERE id = ? AND state = 'open'",
                        (pid,),
                    ).fetchone()
                    if prop is None:
                        continue
                    conn.execute(
                        f"DELETE FROM proposal_members WHERE proposal_id = ? AND fingerprint IN ({placeholders})",
                        [pid, *unique],
                    )
                    remaining = conn.execute(
                        """
                        SELECT fingerprint, source, title, reason, suggested_action, priority, sensitive
                        FROM proposal_members
                        WHERE proposal_id = ?
                        ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, created_at ASC
                        """,
                        (pid,),
                    ).fetchall()
                    if remaining:
                        # Keep proposal open and promote remaining active member if primary resolved.
                        if str(prop["fingerprint"]) in unique_set:
                            nxt = remaining[0]
                            # Avoid UNIQUE collision if another closed row already owns nxt["fingerprint"].
                            collision = conn.execute(
                                "SELECT id FROM proposals WHERE fingerprint = ? AND id != ?",
                                (str(nxt["fingerprint"]), pid),
                            ).fetchone()
                            if collision is None:
                                conn.execute(
                                    """
                                    UPDATE proposals
                                    SET fingerprint = ?, source = ?, title = ?, reason = ?,
                                        suggested_action = ?, priority = ?, sensitive = ?, updated_at = ?
                                    WHERE id = ?
                                    """,
                                    (
                                        str(nxt["fingerprint"]),
                                        str(nxt["source"]),
                                        str(nxt["title"]),
                                        str(nxt["reason"]),
                                        str(nxt["suggested_action"]),
                                        str(nxt["priority"] or "normal"),
                                        int(nxt["sensitive"] or 0),
                                        now,
                                        pid,
                                    ),
                                )
                            else:
                                conn.execute(
                                    """
                                    UPDATE proposals
                                    SET source = ?, title = ?, reason = ?,
                                        suggested_action = ?, priority = ?, sensitive = ?, updated_at = ?
                                    WHERE id = ?
                                    """,
                                    (
                                        str(nxt["source"]),
                                        str(nxt["title"]),
                                        str(nxt["reason"]),
                                        str(nxt["suggested_action"]),
                                        str(nxt["priority"] or "normal"),
                                        int(nxt["sensitive"] or 0),
                                        now,
                                        pid,
                                    ),
                                )
                    else:
                        if str(prop["fingerprint"]) in unique_set or conn.execute(
                            "SELECT 1 FROM proposal_members WHERE proposal_id = ? LIMIT 1", (pid,)
                        ).fetchone() is None:
                            cur = conn.execute(
                                """
                                UPDATE proposals
                                SET state = 'resolved', snooze_until = NULL, updated_at = ?
                                WHERE id = ? AND state = 'open'
                                """,
                                (now, pid),
                            )
                            resolved_count += int(cur.rowcount)
                conn.execute("COMMIT")
                return resolved_count
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def resolve_stale_source_proposals(
        self,
        *,
        source: str,
        active_fingerprints: Iterable[str],
        now_ts: Optional[int] = None,
    ) -> int:
        """Auto-resolve open proposals for a cleanly scanned source that are no longer active."""
        src = (source or "").strip()
        if not src:
            return 0
        active_set = {str(fp).strip()[:64] for fp in active_fingerprints if str(fp or "").strip()}
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT id, fingerprint FROM proposals WHERE state = 'open' AND source = ?",
                    (src,),
                ).fetchall()
                stale_ids = [
                    int(r["id"])
                    for r in rows
                    if str(r["fingerprint"] or "").strip() not in active_set
                ]
                if not stale_ids:
                    conn.execute("ROLLBACK")
                    return 0
                placeholders = ",".join("?" for _ in stale_ids)
                cur = conn.execute(
                    f"""
                    UPDATE proposals
                    SET state = 'resolved', snooze_until = NULL, updated_at = ?
                    WHERE state = 'open' AND id IN ({placeholders})
                    """,
                    [now, *stale_ids],
                )
                conn.execute(
                    f"DELETE FROM proposal_members WHERE proposal_id IN ({placeholders})",
                    stale_ids,
                )
                conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def expire_stale_proposals(
        self,
        *,
        max_age_days: int,
        now_ts: Optional[int] = None,
    ) -> int:
        """Auto-expire open proposals older than ``max_age_days`` (preserving active future snoozes)."""
        if int(max_age_days) <= 0:
            return 0
        now = int(time.time() if now_ts is None else now_ts)
        cutoff = now - int(max_age_days) * 86400
        with self._lock:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    UPDATE proposals
                    SET state = 'expired', snooze_until = NULL, updated_at = ?
                    WHERE state = 'open'
                      AND COALESCE(snooze_until, created_at) < ?
                      AND (snooze_until IS NULL OR snooze_until <= ?)
                    """,
                    (now, cutoff, now),
                )
                conn.execute(
                    "DELETE FROM proposal_members WHERE proposal_id IN (SELECT id FROM proposals WHERE state != 'open')"
                )
                conn.execute("COMMIT")
                return int(cur.rowcount)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def summary_stats(self, local_day_start_ts: int, now_ts: Optional[int] = None) -> dict[str, Any]:
        now = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            conn = self._connect()
            active_declines = int(
                conn.execute("SELECT COUNT(*) FROM declines WHERE expires_at > ?", (now,)).fetchone()[0]
            )
            open_proposals = int(
                conn.execute("SELECT COUNT(*) FROM proposals WHERE state = 'open'").fetchone()[0]
            )
            held_now = int(
                conn.execute("SELECT COUNT(*) FROM deliveries WHERE state = 'held'").fetchone()[0]
            )
            expired_total = int(
                conn.execute("SELECT COUNT(*) FROM deliveries WHERE state = 'expired'").fetchone()[0]
            )
            sent_by_target = {
                str(r["target_key"]): int(r["c"])
                for r in conn.execute(
                    """
                    SELECT target_key, COUNT(*) AS c FROM deliveries
                    WHERE state = 'sent' AND reason = 'ok' AND sent_at >= ?
                    GROUP BY target_key
                    """,
                    (local_day_start_ts,),
                ).fetchall()
            }
            active_streaks = int(
                conn.execute("SELECT COUNT(*) FROM repeat_streaks WHERE streak_count >= 2").fetchone()[0]
            )
            created_jobs = int(
                conn.execute("SELECT COUNT(*) FROM created_jobs_audit").fetchone()[0]
            )
            shadow_counts = {
                str(r["kind"]): int(r["c"])
                for r in conn.execute(
                    "SELECT kind, COUNT(*) AS c FROM shadow_events GROUP BY kind"
                ).fetchall()
            }
        eff_7d = self.cron_efficiency_stats(since_ts=now - 7 * 86400)["totals"]
        return {
            "active_declines": active_declines,
            "open_proposals": open_proposals,
            "held_deliveries": held_now,
            "expired_deliveries": expired_total,
            "sent_today_by_target": sent_by_target,
            "active_repeat_streaks": active_streaks,
            "tracked_created_jobs": created_jobs,
            "shadow_events_by_kind": shadow_counts,
            "delivery_stats_7d": eff_7d,
        }


def local_day_start_timestamp(now: Optional[datetime] = None) -> int:
    """Return Unix timestamp for 00:00:00 of the current local day."""
    current = now if now is not None else datetime.now().astimezone()
    midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp())


def format_timestamp(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")


_PROPOSAL_PREFIXES = (
    # English prefixes
    "watch match:",
    "watch match ",
    "ai triage mail:",
    "ai triage mail ",
    "vip mail:",
    "vip mail ",
    "important mail:",
    "important mail ",
    "mail ↔ calendar check:",
    "mail calendar check ",
    "upcoming event soon:",
    "upcoming event soon ",
    "schedule overlap:",
    "schedule overlap ",
    "tight schedule buffer:",
    "tight schedule buffer ",
    "open item from chat:",
    "open item from chat ",
    "open item from api/voice:",
    "open item from api/voice ",
    "overdue task:",
    "overdue task ",
    "upcoming task without reminder:",
    "upcoming task without reminder ",
    "possible schedule conflict:",
    "possible schedule conflict ",
    "overdue cron job:",
    "overdue cron job ",
    "failed cron job:",
    "failed cron job ",
    "low-yield cron job:",
    "low-yield cron job ",
    "ungated agent watcher:",
    "ungated agent watcher ",
    "broadcast delivery (`deliver: all`):",
    "broadcast delivery (`deliver: all`) ",
    "broadcast delivery deliver all ",
    "source degraded:",
    "source degraded ",
    # Legacy German prefixes (kept for smooth dedup with existing records)
    "vip-mail:",
    "vip-mail ",
    "wichtige mail:",
    "wichtige mail ",
    "mail ↔ kalender abgleich:",
    "mail kalender abgleich ",
    "wichtiger termin bald:",
    "wichtiger termin bald ",
    "termin-überschneidung:",
    "knapper termin-puffer:",
    "offener punkt aus chat:",
    "offener punkt aus chat ",
    "überfällige aufgabe:",
    "überfällige aufgabe ",
    "aufgabe überfällig:",
    "aufgabe bald fällig:",
    "aufgaben-konflikt:",
    "überfälliger cronjob:",
    "fehlgeschlagener cronjob:",
)


def _extract_datetime_markers(text: str) -> frozenset[str]:
    """Extract normalized date/time tokens from a title so distinct dated events stay separate."""
    markers, _years = extract_canonical_date_markers(text)
    return markers


def _extract_bracket_tag(title: str) -> str:
    """Return normalized leading ``[tag]`` (e.g. account/profile prefix), or ``""``."""
    text = (title or "").strip()
    if text.startswith("[") and "]" in text[:32]:
        tag = text[1:text.index("]")].strip().lower()
        return tag
    return ""


def _split_proposal_prefix(title: str) -> tuple[str, str]:
    text = (title or "").strip()
    # Strip optional peer-profile tag like "[jarvis] ..." before stripping topic prefix.
    if text.startswith("[") and "]" in text[:32]:
        after = text.split("]", 1)[1].strip()
        if after:
            text = after
    low = text.lower()
    for prefix in _PROPOSAL_PREFIXES:
        if low.startswith(prefix):
            stripped = text[len(prefix):].strip()
            if stripped:
                return prefix.rstrip(": ").strip(), stripped
    return "", text


def _strip_proposal_prefix(title: str) -> str:
    return _split_proposal_prefix(title)[1]
