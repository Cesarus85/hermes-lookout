# hermes-proactive

A modular, zero-dependency, **zero-residue proactivity layer for [Hermes Agent](https://github.com/NousResearch/hermes-agent)** implementing the architecture discussed in [NousResearch/hermes-agent#158538](https://github.com/NousResearch/hermes-agent/issues/158538) without any core patches.

Install it in one command, start safely in silent `shadow` mode, toggle every capability right from chat, and remove it cleanly without leaving a single trace in your Hermes profile.

---

## Why `hermes-proactive`?

Making an AI agent truly proactive without turning it into a spam bot is hard. Most ad-hoc cron prompts suffer from four real-world problems:

1. **Duplicate & unwanted reminders** — the model forgets you already have a similar job or said "no thanks" last week.
2. **Phantom schedules** — local or smaller models say *"I've set a reminder for tomorrow at 9 AM"* without actually calling `cronjob_manage`.
3. **Notification fatigue** — noisy cron jobs repeat the same status 10 times a day or ping you at 3 AM.
4. **Profile pollution** — editing `SOUL.md`, `MEMORY.md`, or `cron/jobs.json` makes experiments painful to roll back.

`hermes-proactive` solves all four cleanly in a single pure-Python-stdlib plugin — and pairs seamlessly with [`hermes-proactive-comms`](https://github.com/Cesarus85/hermes-proactive-comms) for strictly read-only Email (including realtime `IMAP IDLE`) and Calendar monitoring.

---

## Zero-Residue & Safety Guarantees

- **Never modifies your core profile files:** `SOUL.md`, `MEMORY.md`, `USER.md`, `cron/jobs.json`, `state.db`, and unrelated keys in `config.yaml` remain byte-for-byte untouched.
- **In-memory hooks & prompt sections:** All runtime hooks, slash commands, and system-prompt additions vanish immediately when you run `hermes plugins disable hermes-proactive`.
- **Isolated storage:** All persistent plugin data lives exclusively in `<HERMES_HOME>/plugin-data/hermes-proactive/ledger.db` (`0700`/`0600`) and is completely wiped by `hermes proactive teardown --purge`.
- **Pure Python standard library:** Zero `pip` dependencies. Passes `hermes plugins validate` with `security scan — safe` and `no core override`.
- **Safe default (`shadow` mode):** Installing and enabling the plugin changes **nothing** in your chats or cron deliveries until you explicitly switch to `suggest` or `full`.
- **Streaming-safe & voice-safe:** Never sets `hold_stream=True` on interactive chats and stays 100% passive on `api_server`/voice/CarPlay surfaces.

---

## Features Explained (`v0.6.2`)

### 1. Conversation Guard (`conversation_guard`)
Protects interactive chats whenever scheduling or reminders come up:

- **Calendar-First Guidance:** Injects a concise in-memory prompt rule (only in `suggest`/`full` mode on interactive surfaces): put concrete appointments into the user's Calendar first, tasks/notes into task vaults, and use cron jobs only for delayed nudges or watchers.
- **Pre-Flight Script Path Validation (`pre_tool_call`):** Before showing any approval card, verifies that `script` / `monitor_script` file paths actually exist on disk and blocks empty `no_agent` jobs immediately.
- **Duplicate & Decline Memory:** Checks `cronjob_manage` (`create`/`update`) against `cron/jobs.json` (read-only) for semantic or script duplicates and against your remembered declines (`/proact declines`, with entity anchors like `#158538`, normalized core topics, and 2-word subset matching).
- **Approval Card Fallback:** Forces a human-readable confirmation card showing schedule, mode, script, repeat, and delivery target whenever native schedule cards (PR `#158289`) are not yet present.
- **Phantom & Dangling Schedule Guard:** Catches both false claims (*"I scheduled your reminder"*) and cut-off announcements (*"Now creating the cron job:"*) whenever no scheduling/calendar/task write tool succeeded — while cleanly recognizing native calendar/task tools (`calendar_*`, `reminder_*`, `family_brain_*`) and CLI calendar tools (`google_api.py calendar create`, `gog`, `gcalcli`).

### 2. Read-Only Background Radar (`background_radar`, opt-in)
Scans for genuine follow-ups using **zero LLM tokens** via Hermes's native idle-task scheduler (`ctx.register_idle_task`, zero entries added to `cron/jobs.json`):

- **`cron_health`:** Flags failing cron jobs (`failure_streak >= 2`), overdue/stalled jobs (`next_run_at` missed past grace window), stalled cron scheduler heartbeats (`ticker_last_success` dead-man check), ungated agent watchers lacking a `monitor_script`, and noisy `deliver: all` broadcasts.
- **`recent_sessions`:** Opens `state.db` with SQLite `?mode=ro` to spot open commitments you mentioned in chat without a matching job (optionally also scanning `api_server`/CarPlay voice sessions via `/proact car on` while keeping voice surfaces completely passive).
- **`markdown_tasks`:** Reads Markdown/Obsidian task vaults read-only (with auto-discovery for `family-brain/config.json`) to surface overdue tasks, upcoming deadlines without reminders, and tight schedule clashes.
- **`mcp_sources` *(optional)*:** Runs only explicitly allowlisted, code-enforced read-only MCP tools (blocks mutating verbs).
- **Multi-Profile Escalation Funnel (`/proact funnel add <profile>`):** Optionally aggregates open radar findings from sibling Hermes profiles (e.g. `work`, `ops`) strictly read-only (`?mode=ro`) into one central inbox — never writing to peer profiles.
- **Companion Event-Bus (`hermes-proactive-comms:finding` & `:resolve`):** Automatically ingests Email & Calendar findings from [`hermes-proactive-comms`](https://github.com/Cesarus85/hermes-proactive-comms) through the exact same decline filter, date-aware deduplication, quiet hours, snooze, and delivery pipeline.

### 3. Proactive Delivery, Snooze, Quiet Hours & Self-Cleaning Inbox
- **Messaging Push (`auto` / `telegram` / `both`):** Sends concise briefs to your configured Home Channel (e.g. `TELEGRAM_HOME_CHANNEL`) outside quiet hours, bounded by a configurable daily push cap (`/proact notify limit <0..100>`, default `5/day`, `0` = unlimited). Requires `allow_gateway_injection: true` under `plugins.entries.hermes-proactive` in `config.yaml`.
- **Interactive Desktop / Mobile App Nudge (`desktop` / `both`):** Surfaces unseen open findings once as an interactive in-chat `pre_llm_call` context note during your next chat turn so the hint lives in real chat history and you can reply directly.
- **5-Minute Deferred & Snooze Flusher (0 tokens):** Findings parked during quiet hours or snoozed with `/proact inbox snooze <id> <30m|2h|1d|evening|tomorrow|HH:MM>` are automatically flushed within minutes once quiet hours or the snooze deadline end.
- **Live Quiet Hours (`/proact quiet`):** Adjust quiet hours directly in chat (e.g. `/proact quiet 23:00-07:00` or `/proact quiet off`) without editing YAML.
- **Automatic Inbox Housekeeping (Auto-Resolve & Auto-TTL):**
  - Open proposals close automatically (`resolved`) when a mail is read, a calendar event passes (`hermes-proactive-comms:resolve`), a Markdown task is marked done, or a failing cron job recovers (fail-safe: only when the source scanned cleanly).
  - Unattended open proposals automatically expire (`expired`) after `proposal_expire_days` (default **7 days**, adjustable via `/proact inbox ttl <days|off>`) without ever re-triggering for the same fingerprint. Actively snoozed items are protected until their snooze time passes.

### 4. Anti-Noise Delivery Gate (`delivery_gate`)
Guards agent-backed cron runs from spamming your chat:

- **Repeat Suppression:** After *N* identical normalized outputs (default `3`, ignoring changing numbers/timestamps), appends a one-time pause hint and mutes further identical runs to `[SILENT]`. Resets automatically when the output meaningfully changes.
- **Per-Target Daily Budget + Quiet Hours + Held Digest:** Atomic SQLite ledger (`BEGIN IMMEDIATE`) per destination. Overflow and quiet-hour updates (`22:00-07:30` default) are held cleanly and appended as a compact digest to the next allowed message.
- **Fail-Open Safety Bypass:** `[CRON_FAILURE]`, observed tool errors, and explicit one-shot reminders are **never** suppressed.

---

## Quick Installation

```bash
# Core proactivity plugin only
hermes plugins pack install https://raw.githubusercontent.com/Cesarus85/hermes-proactive/main/hermes-pack.yaml

# Complete Pack (Proactivity + Read-Only Email & Calendar with realtime IMAP IDLE)
hermes plugins pack install https://raw.githubusercontent.com/Cesarus85/hermes-proactive-comms/main/hermes-pack-comms.yaml

# Install into a specific Hermes profile:
hermes --profile <profile-name> plugins pack install https://raw.githubusercontent.com/Cesarus85/hermes-proactive/main/hermes-pack.yaml
```

### Quick Start in Chat

```text
/proact doctor                 # Verify setup (starts safely in shadow mode)
/proact mode suggest           # Enable Conversation Guard & Delivery Gate
/proact radar on               # Enable read-only Background Radar
/proact scan                   # Run an immediate read-only scan
/proact notify on              # Optional: active pushes (needs allow_gateway_injection: true in config.yaml)
/proact notify channel both    # Push to Telegram + interactive App nudge
/proact notify limit 10        # Optional: set daily push limit (0 = unlimited)
/proact quiet 22:30-07:30      # Optional: customize quiet hours
```

---

## Command Reference

### In-Chat Slash Commands (`/proact`)

| Command | Description |
| --- | --- |
| `/proact status` | Show active mode, modules, inbox counts, TTL, and quiet hours |
| `/proact mode <off\|shadow\|suggest\|full>` | Switch operating mode (`shadow` observes silently; `suggest` activates guards) |
| `/proact inbox [list\|clear]` | List or clear open radar proposals |
| `/proact inbox accept <id>` | Mark a proposal as accepted and show its recommended next step |
| `/proact inbox snooze <id> <spec>` | Defer a proposal (`30m`, `2h`, `1d`, `afternoon`, `evening`, `tomorrow`, `week`, `HH:MM`) |
| `/proact inbox dismiss <id>` | Hide a proposal once |
| `/proact inbox decline <id>` | Permanently decline a topic and remember it in `/proact declines` |
| `/proact inbox ttl [1..365\|off]` | Configure automatic expiration of old open inbox items (default `7` days) |
| `/proact quiet [HH:MM-HH:MM\|off]` | View or update quiet hours live |
| `/proact scan` | Trigger a read-only background radar scan immediately |
| `/proact radar <on\|off>` | Toggle the periodic idle radar scanner |
| `/proact notify <on\|off\|test\|channel\|limit\|desktop>` | Configure proactive Telegram/App delivery and send a test notification |
| `/proact car <on\|off>` | Toggle read-only radar scanning of API/voice sessions (surfaces stay passive) |
| `/proact funnel [list\|add\|remove\|clear]` | Aggregate open findings from sibling Hermes profiles read-only |
| `/proact declines [list\|forget <id>\|clear]` | Inspect or clear remembered declined topics |
| `/proact repeats [list\|reset [job_id]]` | Inspect or reset cron repeat-suppression streaks |
| `/proact budget [reset]` | View or reset today's delivery budget and held updates |
| `/proact audit [N]` | Show the last *N* shadow/audit events |
| `/proact doctor` | Run full health and seam diagnostics |

### Terminal CLI (`hermes proactive ...`)

```bash
hermes proactive status
hermes proactive doctor
hermes proactive inbox
hermes proactive scan
hermes proactive quiet 23:00-07:00
hermes proactive mode suggest
```

---

## Clean Disable & Zero-Residue Uninstall

```bash
# Soft-Off (instant rollback — profile immediately back to original behavior, history kept)
hermes plugins disable hermes-proactive

# Hard-Rollback (wipes all isolated plugin data and uninstalls the plugin)
hermes proactive teardown --purge
hermes plugins remove hermes-proactive
```

---

## Running Tests

```bash
python3 -W error -m unittest discover -s tests -v
```

*(Note: Both English and German conversational/email cues are detected seamlessly out of the box, while all user-facing docs, status output, and command help are in clean English.)*
