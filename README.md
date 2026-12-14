![Hermes Lookout](docs/banner.png)

# hermes-lookout

A modular, **zero-residue proactivity guard, anti-noise delivery gate, and 0-token read-only background radar for [Hermes Agent](https://github.com/NousResearch/hermes-agent)** with zero mandatory third-party dependencies.

`hermes-lookout` keeps a quiet eye ahead without burning background LLM tokens, spamming your chat, or ever mutating your core Hermes profile files. Install it in one command, start safely in silent `shadow` mode, control everything in natural language or `/lookout`, and remove it cleanly without leaving a single trace.

---

## Why `hermes-lookout`?

Making an AI agent truly proactive without turning it into a spam bot is hard. Most ad-hoc cron prompts or heavy LLM loops suffer from five real-world problems:

1. **Duplicate & unwanted reminders** — the model forgets you already have a similar job or said "no thanks" last week.
2. **Phantom schedules** — local or smaller models say *"I've set a reminder for tomorrow at 9 AM"* without actually calling `cronjob_manage`.
3. **Notification fatigue** — noisy cron jobs repeat the same status 10 times a day or keep pinging you while you're busy.
4. **Background LLM burn** — continuous LLM-driven polling loops waste API credits or local GPU cycles when nothing happened.
5. **Profile pollution** — editing `SOUL.md`, `MEMORY.md`, or `cron/jobs.json` makes experiments painful to roll back.

`hermes-lookout` solves all five cleanly using the Python standard library and official Hermes plugin APIs — and pairs seamlessly with [`hermes-lookout-comms`](https://github.com/Cesarus85/hermes-lookout-comms) for strictly read-only Email (including near-real-time `IMAP IDLE`) and Calendar monitoring.

---

## Zero-Residue & Safety Guarantees

- **Never modifies your core profile files:** `SOUL.md`, `MEMORY.md`, `USER.md`, `cron/jobs.json`, `state.db`, and unrelated keys in `config.yaml` remain byte-for-byte untouched. Plugin settings are stored only under `plugins.entries.hermes-lookout.settings` via Hermes's own config writer (`ctx.set_config` from `/lookout` or Desktop **Settings → Plugins**); the Web Dashboard & Desktop API never rewrites `config.yaml` directly and never modifies sibling plugin settings.
- **In-memory hooks, tools & prompt sections:** All runtime hooks, tools, slash commands, and system-prompt additions vanish immediately when you run `hermes plugins disable hermes-lookout`.
- **Isolated storage:** All persistent plugin data lives exclusively in `<HERMES_HOME>/plugin-data/hermes-lookout/ledger.db` (`0700`/`0600`) and is completely wiped by `hermes lookout teardown --purge`.
- **Dependency Policy & Execution Model:** Pure Python standard library and officially documented Hermes plugin APIs, with **no mandatory third-party `pip` dependencies** (Dashboard config reads use Hermes's public `hermes_cli.config.load_config_readonly()`). Optional integration-specific libraries provided by the Hermes host (`fastapi` / `pydantic` for the Web Dashboard API router and `python-telegram-bot` lazy-imported inside `ctx.register_telegram_handler()` for Telegram inline buttons) degrade gracefully when absent. Passes `hermes plugins validate` with `security scan — safe` and `no core override`. *(Full Telegram inline buttons run under Hermes's default `plugins.isolation: in_process`; under `plugins.isolation: host`, `hermes-lookout` skips only native Telegram button registration while all core guard, delivery gate, radar, inbox, and event-bus features continue operating.)*
- **Safe default (`shadow` mode):** Installing and enabling the plugin changes **nothing** in your chats or cron deliveries until you explicitly switch to `suggest` or `full`.
- **Streaming-safe & voice-safe:** Never sets `hold_stream=True` on interactive chats and stays 100% passive on `api_server`/voice/CarPlay surfaces.

---

## Features Explained (`v1.2.4`)

*(See [CHANGELOG.md](CHANGELOG.md) for full release notes and upgrade details.)*

### 1. Conversation Guard (`conversation_guard`)
Protects interactive chats whenever scheduling or reminders come up:

- **Calendar-First Guidance:** Injects a concise in-memory prompt rule (only in `suggest`/`full` mode on interactive surfaces): put concrete appointments into the user's Calendar first, tasks/notes into task vaults, and use cron jobs only for delayed nudges or watchers.
- **Pre-Flight Script Path Validation (`pre_tool_call`):** Before showing any approval card, verifies that `script` / `monitor_script` file paths actually exist on disk and blocks empty `no_agent` jobs immediately.
- **Duplicate & Decline Memory:** Checks `cronjob_manage` (`create`/`update`) against `cron/jobs.json` (read-only) for semantic or script duplicates and against your remembered declines (`/lookout declines`, with entity anchors like `#158538`, normalized core topics, and 2-word subset matching).
- **Approval Card Fallback:** Forces a human-readable confirmation card showing schedule, mode, script, repeat, and delivery target whenever native schedule cards (PR `#158289`) are not yet present.
- **Phantom & Dangling Schedule Guard:** Catches both false claims (*"I scheduled your reminder"*) and cut-off announcements (*"Now creating the cron job:"*) whenever no scheduling/calendar/task write tool succeeded — while cleanly recognizing native calendar/task tools (`calendar_*`, `reminder_*`, `family_brain_*`) and CLI calendar tools (`google_api.py calendar create`, `gog`, `gcalcli`).

### 2. Read-Only 0-Token Background Radar (`background_radar`, opt-in)
Scans for genuine follow-ups using **zero LLM tokens** via Hermes's native idle-task scheduler (`ctx.register_idle_task`, zero entries added to `cron/jobs.json`):

- **`cron_health`:** Flags failing cron jobs (`failure_streak >= 2`), overdue/stalled jobs (`next_run_at` missed past grace window), stalled cron scheduler heartbeats (`ticker_last_success` dead-man check), ungated agent watchers lacking a `monitor_script`, noisy `deliver: all` broadcasts, and **low-yield / idle-noise agent jobs** (`>= 10` runs in 7 days with `<= 15 %` novel deliveries — auto-resolving once improved or paused).
- **`recent_sessions`:** Opens `state.db` with SQLite `?mode=ro` to spot open commitments you mentioned in chat without a matching job (stripping quoted lines `>`, forwarded email blocks, and fenced code blocks; distinguishing user-owned obligations for family/others from third-party gossip; optionally scanning `api_server`/CarPlay voice sessions via `/lookout car on` while keeping voice surfaces completely passive).
- **Cross-Device Overnight / Silent Background Catch-up (`/lookout notify catchup on|off`, default `on`):** Injects a single one-shot awareness note into your next interactive chat (Desktop, CLI, TUI, or Telegram) when silent local cron jobs finished, cross-device jobs delivered elsewhere, or updates were held during quiet hours since your last chat — zero extra push notifications, ignoring high-frequency script pollers.
- **International Date-Aware Deduplication:** Canonicalizes cross-format dates and times (`2026-12-12`, `12.12.`, `12/12`, `12. Dezember`, `Dec 12`, `09:30`, `9.30am`, `14 Uhr`) so matching Mail & Calendar items collapse cleanly while distinct dates or years stay separate.
- **Saved-Interruptions Telemetry (7d):** Tracks Delivery Gate repeat-mutes and quiet/cap holds locally in SQLite and displays your 7-day saved interruptions count in `/lookout status`, Web Dashboard, and Hermes Desktop (plus read-only companion `source_health` status when `hermes-lookout-comms` is installed).
- **`markdown_tasks`:** Reads Markdown/Obsidian task vaults read-only (with auto-discovery for `family-brain/config.json`) to surface overdue tasks, upcoming deadlines without reminders, and tight schedule clashes.
- **`mcp_sources` *(optional)*:** Runs only explicitly allowlisted, code-enforced read-only MCP tools (blocks mutating verbs).
- **Multi-Profile Escalation Funnel (`/lookout funnel add <profile>`):** Optionally aggregates open radar findings from sibling Hermes profiles (e.g. `work`, `ops`) strictly read-only (`?mode=ro`) into one central inbox — never writing to peer profiles.
- **Companion Event-Bus (`hermes-lookout-comms:finding`, `:resolve` & `hermes-lookout:ack`):** Automatically ingests Email & Calendar findings from [`hermes-lookout-comms`](https://github.com/Cesarus85/hermes-lookout-comms) (sanitizing control characters/whitespace, preserving multi-member group links, and emitting asynchronous delivery/resolve acknowledgements) through the exact same decline filter (protecting distinct sensitive redacted items via stable `external_id`), date-aware deduplication, quiet hours, snooze, adaptive silence, and delivery pipeline.

### 3. Natural-Language Control, Adaptive Silence & Self-Cleaning Inbox
- **Natural-Language Agent Tool (`lookout_inbox`):** No need to memorize slash commands — just say *"Show my Lookout inbox"*, *"Snooze #12 until tomorrow"*, *"Decline proposal 5"*, or *"Set quiet hours to 23:00-07:00"* in normal chat. Strictly bounded to local `plugin-data/` and plugin config.
- **Priority Tiers & Adaptive Silence (`/lookout notify adaptive on|off`):**
  - Deterministic 0-token priority classification (`high`: VIP mail, Mail↔Calendar clash, failed/stalled cron; `normal`: actionable mail, upcoming event, overdue task; `low`: chat follow-up cue).
  - If previous pushes go unanswered, non-high pushes automatically back off (`30m → 2h → 4h`) until you reply in chat — keeping Lookout calm when you're busy, while `high` priority alerts still come through promptly.
- **Hermes Web Dashboard & Native Desktop Triage Panel (`dashboard/` + `desktop/plugin.js`, zero build step):**
  - **Web Dashboard (`hermes dashboard`):** Adds a native **Lookout** sidebar tab (`/lookout`) with summary metrics, 1-click Inbox triage (**Accept**, **2h**, **Evening**, **Tomorrow**, **Done**, **Decline**), Remembered Declines cleanup, a read-only Settings & Mail/Calendar overview (including 7-day saved interruptions and companion `source_health`), plus read-only Google Calendar Discovery and read-only VIP Contact Warmup. Never rewrites `config.yaml` — edit settings via `/lookout`, `/comms`, `comms_rules`, or **Settings → Plugins**.
  - **Native Desktop App (`hermes desktop`):** Ships as a unified package (`desktop/plugin.js` via `@hermes/plugin-sdk`) adding a **Lookout** sidebar route, a compact status-bar counter chip (`Lookout · N`), and a `⌘K` Command Palette shortcut (*"Open Hermes Lookout"*) backed by the exact same isolated `/api/plugins/hermes-lookout/` routes.
- **One-Tap Telegram Inline Action Buttons (`/lookout notify buttons on|off`, default `on`):**
  - Sends a crisp **0-token** HTML alert card directly to Telegram with 5 inline buttons underneath, uses Hermes's native scoped callback API (`pattern=r"^lookout:"`, zero interference with core buttons), enforces fail-closed owner verification, resets Adaptive Silence on tap, updates the card cleanly in place (even after a gateway restart), and falls back automatically to standard text briefs on non-Telegram platforms or when disabled.

#### Telegram Inline Buttons Explained

| Button | Token Cost | What It Does |
| --- | --- | --- |
| **`💬 Handle`** | 1 chat turn | Hands the finding to your assistant in chat. The assistant summarizes the item and asks how you want to act — e.g. **create a calendar event**, read the full email, create a task/reminder, or draft a reply. **Never executes any write/send/cron tool until you confirm.** |
| **`⏰ 2h`** | 0 tokens | Snoozes this alert silently and brings it back automatically in **2 hours**. |
| **`🌅 Tomorrow`** | 0 tokens | Snoozes this alert until **tomorrow at 08:00 local time**. |
| **`✓ Done`** | 0 tokens | Marks only this single item as `dismissed` without blocking future similar alerts. |
| **`🚫 Decline`** | 0 tokens | Closes the item **and remembers the topic** for 30 days in `/lookout declines` so Lookout suppresses similar alerts automatically (reversible anytime via `/lookout declines forget <id>`). |

**Example — turning an email alert into a Calendar appointment:**
1. An alert card arrives in Telegram (e.g., *`AI Triage Mail: Can you take care of the garden?`* or *`Important Mail: Dentist appointment Thursday`*).
2. Tap **`💬 Handle`** — your assistant replies immediately with the item's context and asks what you want to do.
3. Reply naturally, e.g. *"Put that on my calendar for Saturday at 10:00"* (or *"Read the full email for the exact time and add it to my calendar"*). Your assistant then uses your regular Calendar tool after your confirmation. *(You can also reply directly in chat without tapping a button — `💬 Handle` just passes the exact context with one tap.)*
- **Messaging Push (`auto` / `telegram` / `both`):** Sends concise cards/briefs to your configured Home Channel (e.g. `TELEGRAM_HOME_CHANNEL`) outside quiet hours, bounded by a configurable daily push cap (`/lookout notify limit <0..100>`, default `5/day`, `0` = unlimited). Requires `allow_gateway_injection: true` under `plugins.entries.hermes-lookout` in `config.yaml` for conversational fallback & `💬 Handle` turns.
- **Interactive Desktop / Mobile App Nudge (`desktop` / `both`):** Surfaces unseen open findings once as an interactive in-chat `pre_llm_call` context note during your next chat turn so the hint lives in real chat history and you can reply directly.
- **5-Minute Deferred & Snooze Flusher (0 tokens):** Findings parked during quiet hours or snoozed with `/lookout inbox snooze <id> <30m|2h|1d|evening|tomorrow|HH:MM>` are automatically flushed within minutes once quiet hours or the snooze deadline end.
- **Live Quiet Hours (`/lookout quiet`):** Adjust quiet hours directly in chat (e.g. `/lookout quiet 23:00-07:00` or `/lookout quiet off`) without editing YAML.
- **Automatic Inbox Housekeeping (Auto-Resolve & Auto-TTL):**
  - Open proposals close automatically (`resolved`) when a mail is read, a calendar event passes (`hermes-lookout-comms:resolve`), a Markdown task is marked done, or a failing cron job recovers (fail-safe: only when the source scanned cleanly).
  - Unattended open proposals automatically expire (`expired`) after `proposal_expire_days` (default **7 days**, adjustable via `/lookout inbox ttl <days|off>`) without ever re-triggering for the same fingerprint. Actively snoozed items are protected until their snooze time passes, and TTL expiration fails closed (skipping cleanup) whenever host config reads fail (`FailedConfigRead`) or leave TTL ambiguously unset (`null`), while merging legacy `config` and modern `settings` subtrees consistently across runtime, slash commands, background tasks, and Web Dashboard.

### 4. Anti-Noise Delivery Gate (`delivery_gate`)
Guards agent-backed cron runs from spamming your chat:

- **Repeat Suppression:** After *N* identical normalized outputs (default `3`, ignoring changing numbers/timestamps), appends a one-time pause hint and mutes further identical runs to `[SILENT]`. Resets automatically when the output meaningfully changes.
- **Per-Recipient Daily Budget + Quiet Hours + Held Digest:** Atomic SQLite ledger (`BEGIN IMMEDIATE`) keyed to the verified live recipient and thread/topic (matching Hermes's live Home Channel and thread-ID resolution). Overflow and quiet-hour updates (`22:00-07:30` default) are held cleanly and appended as a compact digest only to the same verified recipient — never leaking held items across a Home Channel or topic change, and refusing digest flush when a dynamic recipient cannot be verified unambiguously.
- **Fail-Open Safety Bypass:** `[CRON_FAILURE]`, observed tool errors, and explicit one-shot reminders are **never** suppressed.

---

## Quick Installation

```bash
# Install from the official Hermes Plugin Catalog
hermes plugins install hermes-lookout

# Or install the Complete Pack (Lookout + Read-Only Email & Calendar) with pinned SHAs
hermes plugins pack install https://raw.githubusercontent.com/Cesarus85/hermes-lookout-comms/main/hermes-pack-comms.yaml

# Or install into a specific Hermes profile:
hermes --profile <profile-name> plugins install hermes-lookout
```

### Quick Start in Chat

```text
/lookout doctor                 # Verify setup (starts safely in shadow mode)
/lookout mode suggest           # Enable Conversation Guard & Delivery Gate
/lookout radar on               # Enable read-only Background Radar
/lookout scan                   # Run an immediate read-only scan
/lookout notify on              # Optional: active pushes (needs allow_gateway_injection: true in config.yaml)
/lookout notify channel both    # Push to Telegram + interactive App nudge
/lookout notify limit 10        # Optional: set daily push limit (0 = unlimited)
/lookout quiet 22:30-07:30      # Optional: customize quiet hours
```

---

## Command Reference

### In-Chat Slash Commands (`/lookout`)

| Command | Description |
| --- | --- |
| `/lookout status` | Show active mode, modules, inbox counts, TTL, adaptive silence, and quiet hours |
| `/lookout mode <off\|shadow\|suggest\|full>` | Switch operating mode (`shadow` observes silently; `suggest` activates guards) |
| `/lookout inbox [list\|clear]` | List or clear open radar proposals |
| `/lookout inbox accept <id>` | Mark a proposal as accepted and show its recommended next step |
| `/lookout inbox snooze <id> <spec>` | Defer a proposal (`30m`, `2h`, `1d`, `afternoon`, `evening`, `tomorrow`, `week`, `HH:MM`) |
| `/lookout inbox dismiss <id>` | Hide a proposal once |
| `/lookout inbox decline <id>` | Decline a proposal and suppress similar topics for `decline_expire_days` (default 30d) in `/lookout declines` |
| `/lookout inbox ttl [1..365\|off]` | Configure automatic expiration of old open inbox items (default `7` days) |
| `/lookout quiet [HH:MM-HH:MM\|off]` | View or update quiet hours live |
| `/lookout scan` | Trigger a read-only background radar scan immediately |
| `/lookout radar <on\|off>` | Toggle the periodic idle radar scanner |
| `/lookout notify <on\|off\|test\|channel\|limit\|desktop\|catchup\|adaptive\|buttons>` | Configure proactive Telegram/App delivery, cross-device overnight catch-up, inline buttons, adaptive silence & send an interactive test card |
| `/lookout car <on\|off>` | Toggle read-only radar scanning of API/voice sessions (surfaces stay passive) |
| `/lookout funnel [list\|add\|remove\|clear]` | Aggregate open findings from sibling Hermes profiles read-only |
| `/lookout declines [list\|forget <id>\|clear]` | Inspect or clear remembered declined topics |
| `/lookout repeats [list\|reset [job_id]]` | Inspect or reset cron repeat-suppression streaks |
| `/lookout budget [reset]` | View or reset today's delivery budget and held updates |
| `/lookout audit [N]` | Show the last *N* shadow/audit events |
| `/lookout doctor` | Run full health and seam diagnostics |

### Terminal CLI (`hermes lookout ...`)

```bash
hermes lookout status
hermes lookout doctor
hermes lookout inbox
hermes lookout scan
hermes lookout quiet 23:00-07:00
hermes lookout mode suggest
```

---

## Security & Data Disclosure

| Surface | Scope & Guarantees |
| --- | --- |
| **Local files written** | Strictly `<HERMES_HOME>/plugin-data/hermes-lookout/ledger.db` (`0700`/`0600`) and `plugins.entries.hermes-lookout.settings` via Hermes's own config writer (`ctx.set_config` / `config_schema`). The dashboard API never writes `config.yaml` and never modifies sibling plugins. Never mutates `SOUL.md`, `MEMORY.md`, `USER.md`, `cron/jobs.json`, `state.db`, or `auth.json`. |
| **Local files read (read-only)** | `cron/jobs.json`, `state.db` (`?mode=ro`), optional Markdown task vaults, optional sibling profile `ledger.db` (`?mode=ro`), optional `hermes-lookout-comms/comms.db` (`?mode=ro`), and active config via Hermes's public `hermes_cli.config.load_config_readonly()`. Never reads `.env`, `auth.json`, keychains, or third-party token files directly. |
| **External network calls** | None during core scanning/gating. Optional Telegram inline cards use your already-configured Hermes Telegram adapter; optional Dashboard Google Calendar discovery delegates to `hermes-lookout-comms` via Hermes's managed `oauth:` grant (`credentialed_provider_request`). |
| **Sensitive content redaction** | Proposals flagged `sensitive` (or matching banking/IBAN, PIN/OTP, password-reset, medical/lab, or payroll patterns — including pre-upgrade DB rows and peer-profile aggregations) are redacted before any automatic LLM prompt injection or model-facing tool response (desktop context nudge, overnight catch-up, gateway fallback brief, peer-profile aggregation, Telegram `Handle` prompt, and all `lookout_inbox` actions including `list`, `accept`, and `snooze`). Local `/lookout inbox` and the local Web Dashboard preserve full readability; direct 0-token Telegram Bot API cards bypass the LLM (and `hermes-lookout-comms` already redacts sensitive payloads before emitting on the event bus). |
| **Safe default** | Starts in `shadow` mode (0 user-facing messages, 0 background LLM tokens). Cleanly removable via `hermes lookout teardown --purge`. |

---

## Upgrade & Backward Compatibility

- **In-place SQLite upgrades:** Existing SQLite databases are upgraded in place through additive migrations (`sensitive`, `external_id`, `proposal_members`, and recipient-scoped digest tracking). Existing proposals, declines, and snoozes are retained. Delivery budgets now use recipient-specific keys. Legacy platform-wide delivery counters are not carried over to individual recipient budgets, and legacy held digests are not automatically forwarded to newly resolved recipients.
- **Configuration compatibility:** Both modern `plugins.entries.hermes-lookout.settings` and legacy `plugins.entries.hermes-lookout.config` subtrees (including partially migrated configurations) are read consistently across runtime, slash commands, background tasks, and the Web Dashboard without mutating foreign or legacy keys.
- **Companion pairing:** Fully compatible with `hermes-lookout-comms` (`v1.3.2` recommended for end-to-end asynchronous `hermes-lookout:ack` delivery confirmation).

---

## Clean Disable & Zero-Residue Uninstall

```bash
# Soft-Off (instant rollback — profile immediately back to original behavior, history kept)
hermes plugins disable hermes-lookout

# Hard-Rollback (wipes all isolated plugin data and uninstalls the plugin)
hermes lookout teardown --purge
hermes plugins remove hermes-lookout
```

---

## Running Tests

```bash
python3 -W error -m unittest discover -s tests -v
```

*(Note: Both English and German conversational/email cues are detected seamlessly out of the box, while all user-facing docs, status output, and command help are in clean English.)*
