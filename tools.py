"""Natural-language agent tool (``lookout_inbox``) for Hermes Lookout.

Allows users to manage their Lookout inbox, snoozes, declines, quiet hours, and
inbox TTL conversationally (e.g. "snooze #12 until tomorrow" or "set quiet hours
to 23:00-07:00") without memorizing slash commands.

Hard safety boundary:
- Strictly local to ``plugin-data/hermes-lookout/`` and plugin config keys.
- Never sends email, never modifies calendars, never creates/edits cron jobs,
  and never mutates ``SOUL.md``, ``MEMORY.md``, or foreign config sections.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from .commands import ProactiveController

LOOKOUT_INBOX_TOOL_NAME = "lookout_inbox"
LOOKOUT_TOOLSET_NAME = "lookout"

LOOKOUT_INBOX_SCHEMA: dict[str, Any] = {
    "name": LOOKOUT_INBOX_TOOL_NAME,
    "description": (
        "Inspect or manage Hermes Lookout's read-only proactive inbox, snoozes, "
        "declines, quiet hours, and inbox TTL when the user asks in natural language "
        "(for example: 'show my lookout inbox', 'snooze #12 until tomorrow', "
        "'decline proposal 5', 'set quiet hours to 23:00-07:00', or 'turn quiet hours off'). "
        "Strictly local to plugin-data — never sends email, edits calendars, or creates cron jobs."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "status",
                    "list",
                    "snooze",
                    "accept",
                    "dismiss",
                    "decline",
                    "set_quiet",
                    "set_ttl",
                ],
                "description": "Operation to perform on the Lookout inbox or settings.",
            },
            "proposal_id": {
                "type": "integer",
                "description": "Numeric proposal ID (required for snooze, accept, dismiss, decline).",
            },
            "duration": {
                "type": "string",
                "description": "Snooze duration or keyword (e.g. '30m', '2h', '1d', 'afternoon', 'evening', 'tomorrow', 'week', '18:30').",
            },
            "value": {
                "type": "string",
                "description": "Value for set_quiet (e.g. '23:00-07:00' or 'off') or set_ttl (e.g. '7' or 'off').",
            },
        },
        "required": ["action"],
    },
}


def build_lookout_inbox_handler(controller: ProactiveController):
    """Build a bounded Hermes tool handler delegating to :class:`ProactiveController`."""

    def _handle(args: Mapping[str, Any], **_kwargs: Any) -> str:
        if not isinstance(args, Mapping):
            return json.dumps({"ok": False, "error": "Invalid arguments object."})

        action = str(args.get("action") or "").strip().lower()
        pid_raw = args.get("proposal_id")
        duration = str(args.get("duration") or "").strip()
        value = str(args.get("value") or "").strip()

        if action == "status":
            return json.dumps({"ok": True, "action": action, "message": controller.format_status()})

        if action == "list":
            return json.dumps({"ok": True, "action": action, "message": controller.format_inbox(redact_sensitive=True)})

        def _parse_pid(raw: Any) -> int | None:
            if raw is None or isinstance(raw, bool):
                return None
            if isinstance(raw, int):
                return raw if raw > 0 else None
            if isinstance(raw, float) and raw.is_integer() and raw > 0:
                return int(raw)
            s = str(raw).strip()
            return int(s) if s.isdigit() and int(s) > 0 else None

        if action in {"accept", "dismiss", "decline"}:
            pid = _parse_pid(pid_raw)
            if pid is None:
                return json.dumps({"ok": False, "error": f"action='{action}' requires an integer proposal_id."})
            msg = controller.handle_slash(f"inbox {action} {pid}", redact_sensitive=True)
            ok = msg.startswith(f"Proposal `#{pid}` ") and not msg.endswith("not found.")
            return json.dumps({"ok": ok, "action": action, "proposal_id": pid, "message": msg})

        if action == "snooze":
            pid = _parse_pid(pid_raw)
            if pid is None:
                return json.dumps({"ok": False, "error": "action='snooze' requires an integer proposal_id."})
            if not duration:
                return json.dumps({"ok": False, "error": "action='snooze' requires a duration (e.g. '2h', 'tomorrow')."})
            msg = controller.handle_slash(f"inbox snooze {pid} {duration}", redact_sensitive=True)
            ok = msg.startswith("Snoozed proposal")
            return json.dumps({
                "ok": ok,
                "action": action,
                "proposal_id": pid,
                "duration": duration,
                "message": msg,
            })

        if action == "set_quiet":
            if not value:
                return json.dumps({"ok": False, "error": "action='set_quiet' requires a non-empty value (e.g. '23:00-07:00' or 'off')."})
            cmd = f"quiet {value}".strip()
            msg = controller.handle_slash(cmd)
            ok = "invalid" not in msg.lower() and "not available" not in msg.lower()
            return json.dumps({"ok": ok, "action": action, "value": value, "message": msg})

        if action == "set_ttl":
            if not value:
                return json.dumps({"ok": False, "error": "action='set_ttl' requires a non-empty value (e.g. '7' or 'off')."})
            cmd = f"inbox ttl {value}".strip()
            msg = controller.handle_slash(cmd)
            ok = "please provide" not in msg.lower() and "not available" not in msg.lower()
            return json.dumps({"ok": ok, "action": action, "value": value, "message": msg})

        return json.dumps({"ok": False, "error": f"Unsupported action: {action!r}"})

    return _handle
