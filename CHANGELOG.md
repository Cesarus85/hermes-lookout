# Changelog

All notable changes to `hermes-lookout` are documented in this file.

## [1.2.4] - 2026-12-14

Hardening, reliability, privacy, and configuration-safety maintenance release following a comprehensive multi-round security and logic audit. Backward-compatible with existing `v1.2.x` installations and SQLite databases (see migration notes below regarding recipient-scoped delivery budgets).

### Privacy & Sensitive-Content Protection
- **Complete model-facing redaction:** Extended sensitive-content redaction (`sensitive=1` and pattern fallback on pre-upgrade rows) across all model-facing surfaces, including `lookout_inbox` `accept` / `snooze` / `list` responses, peer-profile aggregation (`CandidateProposal` and storage propagation), desktop nudges, overnight catch-up, gateway briefs, and Telegram `Handle` prompts. Local `/lookout inbox` and the local Web Dashboard retain full readability.
- **OTP & inline secret-code hardening:** Expanded inline verification/OTP/PIN/TAN detection across reversed English and German word orders (e.g., `"123456 is your verification code"`, `"123456 ist Ihr Anmeldecode"`, `"Your OTP is 123456"`) so raw codes never reach automatic model context.
- **Safe declines for redacted placeholders:** Prevented semantic decline rules built from generic redacted placeholder titles from suppressing independent future sensitive emails, while preserving exact `external_id`-based declines and full privacy redaction.

### Reliable Asynchronous Delivery & Multi-Member Grouping
- **End-to-end event-bus acknowledgements (`hermes-lookout:ack`):** Core now emits explicit asynchronous acknowledgements carrying per-operation `delivery_id` and exact status values — for finding events (`kind="finding"`): `persisted`, `grouped`, `filtered_declined`, `filtered_duplicate`, `ignored_invalid`, `deferred_off`, `stopped`, `error`; and for resolve events (`kind="resolve"`): `resolved`, `ignored_invalid`, `deferred_off`, `stopped`, `error`.
- **Atomic group-attach verification:** Verified `attach_proposal_member_status()` outcome when attaching incoming companion findings to an existing open proposal group so a target closed concurrently between lookup and attach does not emit a false positive `"grouped"` acknowledgement (re-checking declines and persisting as a standalone open proposal instead, or emitting `"error"` on unexpected storage errors).
- **Accurate multi-member auto-resolve:** Tracked companion fingerprints in `proposal_members` so reading one email in a grouped proposal resolves only the matching member rather than prematurely closing unrelated grouped items.

### Cron Digest Recipient Isolation
- **Live Home Channel & thread-ID synchronization:** Aligned cron recipient resolution in `DeliveryGate` with Hermes Agent's live Home Channel and thread-ID priority (`TELEGRAM_CRON_THREAD_ID`, `TELEGRAM_HOME_CHANNEL_THREAD_ID`, and `config.yaml`, resolving chat ID and thread ID independently via profile-scoped `agent.secret_scope`).
- **Strict recipient isolation for held digests:** Keyed held quiet-hour/budget digests strictly to verified recipient + thread identity; legacy platform-only digest entries and unverified dynamic targets are never automatically flushed to a newly switched Home Channel or topic.

### Proposal Expiration & Configuration Reliability
- **Unified partial-migration config reading:** Runtime (`read_config_from_ctx`), slash commands, background radar, and the Web Dashboard now merge modern `plugins.entries.hermes-lookout.settings` and legacy `plugins.entries.hermes-lookout.config` subtrees consistently (including `proposal_expire_days` and `decline_expire_days`) without mutating foreign or legacy keys.
- **Fail-closed TTL safety on read errors & explicit YAML `null`:** Reliably detects Hermes `FailedConfigRead` (a `dict` subclass), config exceptions, corrupt non-mapping sections, and explicit YAML `null` values on non-nullable TTL fields (`proposal_expire_days`, `decline_expire_days`) across both runtime and Web Dashboard, skipping irreversible proposal expiration whenever configuration reliability cannot be confirmed while preserving intentional nullable `quiet_hours: null`.

### Background Worker Lifecycle & Graceful Optional Dependencies
- **Permanent teardown & unload shutdown:** Unified permanent store sealing (`shutdown()`) and worker teardown across `on_unload` and `run_teardown(purge=True)` so blocked or late background flusher/radar threads cannot recreate deleted `plugin-data/hermes-lookout/` directories.
- **Graceful optional host integrations:** Clarified Dependency Policy (pure Python standard library and officially documented Hermes plugin APIs; optional host-provided `fastapi`/`pydantic` and `python-telegram-bot` permitted with no additional mandatory third-party dependencies) and verified graceful degradation to core stdlib / text-brief delivery when optional libraries are absent or under `plugins.isolation: host`.

### Backward-Compatible Database Migrations & Upgrade Notes
- **Automatic additive SQLite migrations:** Existing SQLite databases are upgraded in place through additive migrations (`sensitive`, `external_id`, `proposal_members`, and recipient-scoped digest tracking). Existing proposals, declines, and snoozes are retained. Delivery budgets now use recipient-specific keys. Legacy platform-wide delivery counters are not carried over to individual recipient budgets, and legacy held digests are not automatically forwarded to newly resolved recipients.
- **Companion recommendation:** Pair with `hermes-lookout-comms` `v1.3.2` for full bidirectional asynchronous delivery and resolve confirmations.

### Regression Coverage
- Added `tests/test_audit_regressions.py`, expanding total unit & regression coverage to **104 tests**, verified with `-B -W error` across Python 3.9, 3.11, 3.12, 3.13, and 3.14 (plus live Hermes Agent integration smoke testing).

---

## [1.2.3] - 2026-12-14
- Sharpened conversational mention-vs-request scheduling guidance, added compatibility with batched native approval cards (`#158289`), and recognized the `Watch Match` prefix from `hermes-lookout-comms`.

## [1.2.2] - 2026-12-10
- Prevented false decline-memory collisions across identical sender names, month tokens, and timezone strings.

## [1.2.1] - 2026-12-10
- Fixed decline-memory boilerplate collisions and hardened core radar/gate logic.

## [1.2.0] - 2026-12-08
- Removed direct Dashboard `config.yaml` writes and `PyYAML`, removed private context calls, and added event-bus payload sanitization.
