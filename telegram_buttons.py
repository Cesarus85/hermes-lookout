"""Native One-Tap Telegram Inline Action Buttons for Hermes Lookout (0 tokens on tap).

Design invariants:
- Pure Python stdlib at module import time: ``python-telegram-bot`` is imported lazily ONLY
  inside the live Telegram factory / send helpers so unit tests and non-Telegram installs
  require zero third-party packages.
- Always scopes ``CallbackQueryHandler`` with ``pattern=r"^lookout:"`` so Hermes core
  Telegram button flows (approvals, slash pickers, etc.) remain completely untouched.
- Enforces strict fail-closed owner authorization before mutating inbox state.
- Stateless across gateway restarts: filters buttons directly off the tapped message's
  existing ``reply_markup`` and reads/writes solely ``plugin-data/hermes-lookout/ledger.db``.
- Cleanly detaches on plugin unload (zero dangling handlers or references).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import html
import threading
from typing import Any, Callable, Mapping, Optional, Sequence

from .commands import ProactiveController
from .config import ProactiveConfig
from .normalize import redact_proposal_for_llm
from .store import ProactiveStore

CALLBACK_PREFIX = "lookout:"
CALLBACK_PATTERN = r"^lookout:"
_TELEGRAM_TEXT_LIMIT = 4000
_VALID_SNOOZE_ARGS = frozenset({"2h", "evening", "tomorrow"})


@dataclass(frozen=True)
class ParsedCallback:
    action: str       # "snooze" | "dismiss" | "decline" | "handle" | "test"
    proposal_id: int
    arg: str = ""


def parse_callback_data(raw: str) -> Optional[ParsedCallback]:
    """Parse a ``lookout:...`` Telegram callback_data string strictly."""
    text = (raw or "").strip()
    if not text.startswith(CALLBACK_PREFIX):
        return None
    parts = text.split(":")
    if len(parts) == 3 and parts[1] == "test" and parts[2] == "ok":
        return ParsedCallback(action="test", proposal_id=0, arg="ok")
    if len(parts) == 3 and parts[1] in {"dismiss", "decline", "handle"} and parts[2].isdigit():
        pid = int(parts[2])
        if pid > 0:
            return ParsedCallback(action=parts[1], proposal_id=pid)
    if (
        len(parts) == 4
        and parts[1] == "snooze"
        and parts[2].isdigit()
        and parts[3] in _VALID_SNOOZE_ARGS
    ):
        pid = int(parts[2])
        if pid > 0:
            return ParsedCallback(action="snooze", proposal_id=pid, arg=parts[3])
    return None


def callback_targets_proposal(callback_data: str, proposal_id: int) -> bool:
    """Return True if *callback_data* belongs to *proposal_id*."""
    parsed = parse_callback_data(callback_data)
    return parsed is not None and parsed.proposal_id == proposal_id


def _truncate_plain(text: str, max_len: int) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_len:
        return clean
    return clean[: max(1, max_len - 1)].rstrip() + "…"


def build_card_html(proposals: Sequence[Mapping[str, Any]]) -> str:
    """Build a crisp, HTML-escaped Telegram card for up to 5 radar proposals (matching button rows)."""
    shown = list(proposals)[:5]
    count = len(shown)
    noun = "item" if count == 1 else "items"
    header = f"👁 <b>Hermes Lookout</b> ({count} new {noun})\n"
    footer = "<i>Tap an action below — or tap 💬 Handle to discuss with your assistant.</i>"
    blocks: list[str] = [header]
    budget = _TELEGRAM_TEXT_LIMIT - len(header) - len(footer) - 24
    used = 0
    for item in shown:
        pid = int(item["id"])
        source = html.escape(_truncate_plain(str(item.get("source") or "radar"), 40))
        title = html.escape(_truncate_plain(str(item.get("title") or ""), 160))
        reason = html.escape(_truncate_plain(str(item.get("reason") or ""), 220))
        suggested = html.escape(_truncate_plain(str(item.get("suggested_action") or ""), 180))
        is_high = str(item.get("priority") or "normal").lower() == "high"
        badge = f"🔴 <b>#{pid} [HIGH]</b>" if is_high else f"📌 <b>#{pid}</b>"
        entry_lines = [f"{badge} <i>[{source}]</i> {title}"]
        if reason:
            entry_lines.append(f"<i>Why:</i> {reason}")
        if suggested:
            entry_lines.append(f"<i>Next:</i> {suggested}")
        entry = "\n".join(entry_lines) + "\n"
        if used + len(entry) > budget and len(blocks) > 1:
            blocks.append("<i>(additional items truncated — see /lookout inbox)</i>\n")
            break
        blocks.append(entry)
        used += len(entry)
    blocks.append(footer)
    return "\n".join(blocks).strip()


def build_button_specs(proposals: Sequence[Mapping[str, Any]]) -> list[list[tuple[str, str]]]:
    """Build inline keyboard rows as ``[(label, callback_data), ...]`` (all <= 64 bytes)."""
    if not proposals:
        return []
    if len(proposals) == 1:
        pid = int(proposals[0]["id"])
        return [
            [
                ("💬 Handle", f"lookout:handle:{pid}"),
                ("⏰ 2h", f"lookout:snooze:{pid}:2h"),
                ("🌅 Tomorrow", f"lookout:snooze:{pid}:tomorrow"),
            ],
            [
                ("✓ Done", f"lookout:dismiss:{pid}"),
                ("🚫 Decline", f"lookout:decline:{pid}"),
            ],
        ]
    rows: list[list[tuple[str, str]]] = []
    for item in proposals[:5]:
        pid = int(item["id"])
        rows.append([
            (f"#{pid} 💬", f"lookout:handle:{pid}"),
            ("⏰ 2h", f"lookout:snooze:{pid}:2h"),
            ("🌅", f"lookout:snooze:{pid}:tomorrow"),
            ("✓", f"lookout:dismiss:{pid}"),
            ("🚫", f"lookout:decline:{pid}"),
        ])
    return rows


def build_test_card_html() -> str:
    return (
        "👁 <b>Hermes Lookout — Test Card</b>\n"
        "One-tap Telegram notifications are active for this profile. "
        "I will only reach out when something genuinely new comes up.\n\n"
        "<i>Tap the button below to verify live callback handling.</i>"
    )


def build_test_button_specs() -> list[list[tuple[str, str]]]:
    return [[("✓ Got it", "lookout:test:ok")]]


def filter_remaining_button_rows(
    rows: Sequence[Sequence[Any]],
    *,
    proposal_id: Optional[int] = None,
    clear_all: bool = False,
) -> list[list[tuple[str, str]]]:
    """Return remaining ``(label, callback_data)`` rows after removing handled items."""
    if clear_all:
        return []
    kept: list[list[tuple[str, str]]] = []
    for row in rows:
        extracted: list[tuple[str, str]] = []
        row_matches_target = False
        for btn in row:
            if isinstance(btn, tuple) and len(btn) == 2:
                label, cb_data = str(btn[0]), str(btn[1])
            else:
                label = str(getattr(btn, "text", "") or "")
                cb_data = str(getattr(btn, "callback_data", "") or "")
            if proposal_id is not None and callback_targets_proposal(cb_data, proposal_id):
                row_matches_target = True
                break
            if label and cb_data:
                extracted.append((label, cb_data))
        if not row_matches_target and extracted:
            kept.append(extracted)
    return kept


def is_authorized_callback(
    *,
    actual_chat_id: str,
    actual_user_id: str,
    expected_chat_id: str = "",
    expected_user_id: str = "",
    adapter_home_chat_id: str = "",
) -> bool:
    """Fail-closed owner check verifying the tapper matches this profile's Telegram owner.

    For Telegram group/supergroup chats (negative ``actual_chat_id``), when an owner
    ``expected_user_id`` is configured, require that the tapping user matches it so
    arbitrary group members cannot mutate inbox state or trigger agent turns.
    """
    allowed_chats = {c.strip() for c in (expected_chat_id, adapter_home_chat_id) if str(c or "").strip()}
    allowed_users = {u.strip() for u in (expected_user_id,) if str(u or "").strip()}
    if not allowed_chats and not allowed_users:
        return False
    chat = (actual_chat_id or "").strip()
    user = (actual_user_id or "").strip()
    is_group = chat.startswith("-")
    if is_group and allowed_users:
        if user not in allowed_users:
            return False
        return not allowed_chats or chat in allowed_chats
    if chat and chat in allowed_chats:
        return True
    if user and user in allowed_users:
        return True
    return False


def _to_ptb_markup(rows: Sequence[Sequence[tuple[str, str]]]) -> Any:
    if not rows:
        return None
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup([
        [InlineKeyboardButton(text=label, callback_data=cb_data) for label, cb_data in row]
        for row in rows
    ])


def _format_handle_prompt(proposal: Mapping[str, Any]) -> str:
    pid = int(proposal["id"])
    safe_title, safe_reason, safe_suggested, was_redacted = redact_proposal_for_llm(proposal)
    privacy_note = (
        "NOTE: Sensitive header details were withheld from automatic model context; ask the user "
        "to inspect `/lookout inbox` or their mail client and share only what they want to act on.\n"
        if was_redacted
        else ""
    )
    return (
        f"[hermes-lookout action — user tapped Handle on #{pid}]\n"
        "The user tapped 'Handle' on this Lookout finding in Telegram and wants to discuss or act on it now.\n"
        f"- Proposal #{pid} [{proposal.get('source', 'radar')}]: {safe_title}\n"
        f"- Why: {safe_reason}\n"
        f"- Suggested: {safe_suggested}\n\n"
        f"{privacy_note}"
        "Briefly summarize this item in the user's preferred language and ask how they would like to proceed "
        "(e.g. check/add to calendar, draft a reply, or create a reminder). "
        "IMPORTANT: Do NOT execute any write, send, or cronjob tools until the user confirms."
    )


class TelegramButtonBridge:
    """Manages native Telegram inline cards and scoped ``^lookout:`` callback handling."""

    def __init__(
        self,
        *,
        store: ProactiveStore,
        controller: ProactiveController,
        get_config: Callable[[], ProactiveConfig],
        resolve_target: Callable[[ProactiveConfig], Optional[dict[str, Any]]],
        on_user_interaction: Optional[Callable[[str], None]] = None,
        inject_origin_provider: Optional[Callable[[str, Mapping[str, Any]], bool]] = None,
    ) -> None:
        self._store = store
        self._controller = controller
        self._get_config = get_config
        self._resolve_target = resolve_target
        self._on_user_interaction = on_user_interaction
        self._inject_origin_provider = inject_origin_provider

        self._lock = threading.RLock()
        self._active = True
        self._app: Any = None
        self._bot: Any = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._adapter: Any = None
        self._handler: Any = None

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return (
                self._active
                and self._bot is not None
                and self._loop is not None
                and not self._loop.is_closed()
            )

    def build_handler_factory(self) -> Callable[[Any, Any], None]:
        """Return ``factory(app, adapter)`` for ``ctx.register_telegram_handler``."""

        def _lookout_telegram_factory(app: Any, adapter: Any = None) -> None:
            try:
                from telegram.ext import CallbackQueryHandler
            except ImportError:
                return

            loop: Optional[asyncio.AbstractEventLoop] = None
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

            handler = CallbackQueryHandler(self.handle_callback_query, pattern=CALLBACK_PATTERN)
            app.add_handler(handler)

            with self._lock:
                self._app = app
                self._bot = getattr(app, "bot", None)
                self._loop = loop
                self._adapter = adapter
                self._handler = handler

        return _lookout_telegram_factory

    def attach_for_test(
        self,
        *,
        bot: Any,
        loop: asyncio.AbstractEventLoop,
        adapter: Any = None,
        app: Any = None,
    ) -> None:
        """Attach a mock bot/loop directly in unit tests."""
        with self._lock:
            self._active = True
            self._app = app
            self._bot = bot
            self._loop = loop
            self._adapter = adapter

    def detach(self) -> None:
        """Cleanly remove callback handler and clear live references on plugin unload."""
        with self._lock:
            self._active = False
            app = self._app
            handler = self._handler
            self._app = None
            self._bot = None
            self._loop = None
            self._adapter = None
            self._handler = None
        if app is not None and handler is not None and hasattr(app, "remove_handler"):
            try:
                app.remove_handler(handler)
            except Exception:
                pass

    def _adapter_home_chat_id(self) -> str:
        with self._lock:
            adapter = self._adapter
        try:
            hc = getattr(getattr(adapter, "config", None), "home_channel", None)
            return str(getattr(hc, "chat_id", "") or "").strip()
        except Exception:
            return ""

    def _send_html_with_specs(
        self,
        chat_id: str,
        html_text: str,
        button_specs: Sequence[Sequence[tuple[str, str]]],
    ) -> bool:
        with self._lock:
            if not self._active or self._bot is None or self._loop is None or self._loop.is_closed():
                return False
            bot = self._bot
            loop = self._loop

        target_chat: Any = int(chat_id) if str(chat_id).lstrip("-").isdigit() else str(chat_id)

        async def _send() -> bool:
            markup = _to_ptb_markup(button_specs)
            kwargs: dict[str, Any] = {
                "chat_id": target_chat,
                "text": html_text,
                "parse_mode": "HTML",
                "reply_markup": markup,
            }
            try:
                await bot.send_message(disable_web_page_preview=True, **kwargs)
            except TypeError:
                await bot.send_message(**kwargs)
            return True

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        try:
            if running is loop:
                # Cannot block the running PTB loop synchronously; return False so caller
                # falls back safely rather than falsely marking unverified sends as notified.
                return False
            fut = asyncio.run_coroutine_threadsafe(_send(), loop)
            return bool(fut.result(timeout=15.0))
        except Exception:
            return False

    def send_proposals_card(self, chat_id: str, proposals: Sequence[Mapping[str, Any]]) -> bool:
        """Send a 0-token HTML Telegram card with One-Tap Inline Buttons."""
        if not proposals or not str(chat_id or "").strip():
            return False
        return self._send_html_with_specs(
            str(chat_id).strip(),
            build_card_html(proposals),
            build_button_specs(proposals),
        )

    def send_test_card(self, chat_id: str) -> bool:
        """Send an interactive 0-token Telegram test card."""
        if not str(chat_id or "").strip():
            return False
        return self._send_html_with_specs(
            str(chat_id).strip(),
            build_test_card_html(),
            build_test_button_specs(),
        )

    async def handle_callback_query(self, update: Any, _context: Any = None) -> None:
        """Handle scoped ``^lookout:`` button presses from Telegram."""
        query = getattr(update, "callback_query", None)
        if query is None:
            return

        with self._lock:
            active = self._active
        if not active:
            await self._safe_answer(query, "Hermes Lookout was unloaded.")
            return

        cfg = self._get_config()
        if cfg.is_off:
            await self._safe_answer(query, "Hermes Lookout is currently off.")
            return

        parsed = parse_callback_data(str(getattr(query, "data", "") or ""))
        if parsed is None:
            await self._safe_answer(query, "Unknown Lookout action.")
            return

        msg = getattr(query, "message", None)
        actual_chat_id = str(getattr(msg, "chat_id", "") or getattr(getattr(msg, "chat", None), "id", "") or "")
        from_user = getattr(query, "from_user", None)
        actual_user_id = str(getattr(from_user, "id", "") or "")

        raw_target = self._resolve_target(cfg) or {}
        target = raw_target if str(raw_target.get("platform") or "").lower() == "telegram" else {}
        authorized = is_authorized_callback(
            actual_chat_id=actual_chat_id,
            actual_user_id=actual_user_id,
            expected_chat_id=str(target.get("chat_id") or ""),
            expected_user_id=str(target.get("user_id") or ""),
            adapter_home_chat_id=self._adapter_home_chat_id(),
        )
        if not authorized:
            await self._safe_answer(query, "Not authorized for this Lookout inbox.", show_alert=True)
            return

        # Any authorized tap counts as active user engagement -> reset adaptive silence backoff
        if self._on_user_interaction is not None:
            try:
                self._on_user_interaction("telegram")
            except Exception:
                pass

        if parsed.action == "test":
            await self._safe_answer(query, "✓ One-tap buttons verified!")
            await self._update_card_message(
                query,
                status_line="✓ One-tap buttons verified.",
                clear_all=True,
            )
            return

        pid = parsed.proposal_id
        proposal = self._store.get_proposal(pid)
        if proposal is None:
            await self._safe_answer(query, f"Proposal #{pid} not found.")
            await self._update_card_message(query, status_line=f"#{pid}: not found", proposal_id=pid)
            return

        if parsed.action == "snooze":
            if str(proposal.get("state") or "") != "open":
                st = str(proposal.get("state") or "closed")
                await self._safe_answer(query, f"Proposal #{pid} is already {st}.")
                await self._update_card_message(query, status_line=f"#{pid}: already {st}", proposal_id=pid)
                return
            reply = self._controller.handle_slash(f"inbox snooze {pid} {parsed.arg}")
            if not reply.startswith("Snoozed proposal"):
                await self._safe_answer(query, reply[:180], show_alert=True)
                return
            label = "until tomorrow 08:00" if parsed.arg == "tomorrow" else f"for {parsed.arg}"
            await self._safe_answer(query, f"⏰ Snoozed #{pid} {label}")
            await self._update_card_message(
                query,
                status_line=f"#{pid}: ⏰ Snoozed {label}",
                proposal_id=pid,
            )
            return

        if parsed.action == "dismiss":
            self._controller.handle_slash(f"inbox dismiss {pid}")
            await self._safe_answer(query, f"✓ Dismissed #{pid}")
            await self._update_card_message(
                query,
                status_line=f"#{pid}: ✓ Done / dismissed",
                proposal_id=pid,
            )
            return

        if parsed.action == "decline":
            self._controller.handle_slash(f"inbox decline {pid}")
            days = max(1, int(self._get_config().conversation_guard.decline_expire_days))
            await self._safe_answer(query, f"🚫 Declined #{pid} (suppressed {days}d)")
            await self._update_card_message(
                query,
                status_line=f"#{pid}: 🚫 Declined (suppressed {days}d)",
                proposal_id=pid,
            )
            return

        if parsed.action == "handle":
            chat_obj = getattr(msg, "chat", None)
            raw_ctype = str(getattr(chat_obj, "type", "") or "").strip().lower()
            chat_type = "group" if raw_ctype in {"group", "supergroup"} or actual_chat_id.startswith("-") else "dm"
            origin: dict[str, Any] = {
                "platform": "telegram",
                "chat_id": actual_chat_id or str(target.get("chat_id") or ""),
                "chat_type": chat_type,
                "user_id": actual_user_id or str(target.get("user_id") or actual_chat_id),
            }
            thread_id = getattr(msg, "message_thread_id", None)
            if thread_id is not None:
                origin["thread_id"] = str(thread_id)
            injected = False
            if self._inject_origin_provider is not None and origin["chat_id"]:
                try:
                    injected = bool(self._inject_origin_provider(_format_handle_prompt(proposal), origin))
                except Exception:
                    injected = False
            if injected:
                await self._safe_answer(query, f"💬 Handed #{pid} to your assistant")
                await self._update_card_message(
                    query,
                    status_line=f"#{pid}: 💬 Handed to assistant",
                    proposal_id=pid,
                )
            else:
                await self._safe_answer(
                    query,
                    f"Could not start chat turn (enable allow_gateway_injection: true).",
                    show_alert=True,
                )

    async def _safe_answer(self, query: Any, text: str, *, show_alert: bool = False) -> None:
        try:
            await query.answer(text=text[:190], show_alert=show_alert)
        except Exception:
            pass

    async def _update_card_message(
        self,
        query: Any,
        *,
        status_line: str,
        proposal_id: Optional[int] = None,
        clear_all: bool = False,
    ) -> None:
        msg = getattr(query, "message", None)
        existing_markup = getattr(msg, "reply_markup", None) if msg is not None else None
        existing_rows = getattr(existing_markup, "inline_keyboard", None) or ()
        remaining_specs = filter_remaining_button_rows(
            existing_rows,
            proposal_id=proposal_id,
            clear_all=clear_all,
        )

        # Build updated HTML body while preserving existing message text
        base_html = ""
        if msg is not None:
            raw_html = getattr(msg, "text_html", None)
            if isinstance(raw_html, str) and raw_html.strip():
                base_html = raw_html.strip()
            else:
                base_html = html.escape(str(getattr(msg, "text", "") or "").strip())
        safe_status = html.escape(_truncate_plain(status_line, 240))
        if base_html and (len(base_html) + len(safe_status) + 4) <= _TELEGRAM_TEXT_LIMIT:
            updated_html = f"{base_html}\n• {safe_status}"
        elif base_html:
            # Never slice raw HTML tags/entities mid-token; fall back to plain escaped text if full.
            plain_base = html.escape(_truncate_plain(str(getattr(msg, "text", "") or ""), _TELEGRAM_TEXT_LIMIT - len(safe_status) - 20))
            updated_html = f"{plain_base}\n• {safe_status}" if plain_base else f"• {safe_status}"
        else:
            updated_html = f"• {safe_status}"

        try:
            new_markup = _to_ptb_markup(remaining_specs) if remaining_specs else None
        except Exception:
            # In pure-stdlib unit tests without python-telegram-bot installed, pass spec list or None
            new_markup = remaining_specs if remaining_specs else None

        try:
            await query.edit_message_text(
                text=updated_html,
                parse_mode="HTML",
                reply_markup=new_markup,
            )
        except Exception:
            try:
                await query.edit_message_reply_markup(reply_markup=new_markup)
            except Exception:
                pass
