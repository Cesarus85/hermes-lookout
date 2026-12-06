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
            return json.dumps({"ok": True, "action": action, "message": controller.format_inbox()})

        if action in {"accept", "dismiss", "decline"}:
            if pid_raw is None or isinstance(pid_raw, bool) or not str(pid_raw).isdigit():
                return json.dumps({"ok": False, "error": f"action='{action}' requires an integer proposal_id."})
            msg = controller.handle_slash(f"inbox {action} {int(pid_raw)}")
            ok = "not found" not in msg.lower()
            return json.dumps({"ok": ok, "action": action, "proposal_id": int(pid_raw), "message": msg})

        if action == "snooze":
            if pid_raw is None or isinstance(pid_raw, bool) or not str(pid_raw).isdigit():
                return json.dumps({"ok": False, "error": "action='snooze' requires an integer proposal_id."})
            if not duration:
                return json.dumps({"ok": False, "error": "action='snooze' requires a duration (e.g. '2h', 'tomorrow')."})
            msg = controller.handle_slash(f"inbox snooze {int(pid_raw)} {duration}")
            ok = msg.startswith("Snoozed proposal")
            return json.dumps({
                "ok": ok,
                "action": action,
                "proposal_id": int(pid_raw),
                "duration": duration,
                "message": msg,
            })

        if action == "set_quiet":
            cmd = f"quiet {value}".strip()
            msg = controller.handle_slash(cmd)
            ok = "invalid" not in msg.lower() and "not available" not in msg.lower()
            return json.dumps({"ok": ok, "action": action, "value": value, "message": msg})

        if action == "set_ttl":
            cmd = f"inbox ttl {value}".strip()
            msg = controller.handle_slash(cmd)
            ok = "please provide" not in msg.lower() and "not available" not in msg.lower()
            return json.dumps({"ok": ok, "action": action, "value": value, "message": msg})

        return json.dumps({"ok": False, "error": f"Unsupported action: {action!r}"})

    return _handle
