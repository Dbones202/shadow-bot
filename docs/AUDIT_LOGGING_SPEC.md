# Audit & Logging System — v0.19.0 Spec

Status: **approved scope, ready to build** (planned by Claude Opus 5.5 with Donovan, 2026-12-11).
Implementation: Gemini 4 Neon (medium). Testing/review: GPT-6.2 Sol (medium).
Test guild: **Crimson Kaos** (`1500938456983933051`).

## 1. Goal

Give each server owner one audit and logging system:

1. **Bot-action audit.** Always on and always stored. Every action the bot takes on a server's behalf (economy, permissions, games, store, media requests, logging config) is recorded in the database and can be posted to a log channel.
2. **Server-event logging.** Opt-in per category. Discord events (member joins and leaves, moderation, message edits and deletes, server structure, voice) are captured, stored for a short time, and posted to log channels.
3. **Search** across both by role (`view_audit`), and **configuration** by role (new `manage_logging`). The guild owner always has both.

Ticketing (v0.20.0) will log into this system as an additional category, so keep the category registry extensible.

## 2. Decisions (from Donovan, 2026-12-11; do not change)

| # | Decision |
|---|---|
| D1 | Categories **on by default** for a guild that has never configured logging: `bot_actions`, `members`, `moderation`. `messages`, `server` and `voice` are **off** by default. |
| D2 | **Message content** (text of edited and deleted messages) is complete in both modes. The owner picks **one mode** per guild: **`channel`**: full content is posted to a Discord log channel (default name `audit-logs`) and the DB stores **metadata only**; or **`database`**: full content is stored in the DB (with the 15-day retention below) and channel posts show metadata only (content is viewable through `/audit search`). Default mode: `database`. |
| D3 | **Retention in our DB:** server-event rows are purged after **15 days**. Bot-action audit rows are kept **365 days**. These are fixed constants, not per-guild settings (it is Donovan's database). |
| D4 | **Messages from bots** are logged, but **abbreviated**: content truncated to 100 characters plus `…`, attachments reduced to a count. Per-guild **ignored channels** list as well. |
| D5 | **Media log channel:** each guild may set its own media log channel through logging config. It stays **separate** from audit logs by default. When unset, fall back to the existing global `MEDIA_LOG_CHANNEL_ID` behaviour (no regression). |

## 3. Categories

Registry in `src/shadow_bot/domain/logging.py` (new): a `LogCategory` StrEnum plus labels and default-enabled flags.

| Category | Events (event_type values) | Source |
|---|---|---|
| `bot_actions` | all existing `audit_events.event_type` values plus new `logging_config_changed`, `media_requested`, `media_issue_reported` | existing `_audit` writers, new writers |
| `members` | `member_join`, `member_leave`, `member_nick_change`, `member_roles_change` (added/removed role ids) | `on_member_join`, `on_raw_member_remove`, `on_member_update` |
| `moderation` | `member_ban`, `member_unban`, `member_kick`, `member_timeout`, `member_timeout_removed` (actor and reason from Discord's audit log) | `on_audit_log_entry_create` (requires `intents.moderation`, which is on by default, and the bot's View Audit Log permission; if that permission is missing, log the event without an actor and note `actor_unknown`) |
| `messages` | `message_edit`, `message_delete`, `message_bulk_delete` (count + channel; content per mode) | `on_raw_message_edit`, `on_raw_message_delete`, `on_raw_bulk_message_delete`; use the cached message when present, otherwise mark `content_unavailable`. Raise the client `max_messages` to 5000. |
| `server` | `channel_create/delete/update`, `role_create/delete/update` (name/permission diffs, compact) | guild channel/role listeners |
| `voice` | `voice_join`, `voice_leave`, `voice_move` | `on_voice_state_update` |

Never log events from ignored channels. Never log the bot's own log-channel posts (avoid loops). Skip DMs.

## 4. Data model — migration `0010_audit_logging`

1. **`guild_log_settings`**, one row per guild (create on first use with defaults). FK to `guild_settings.guild_id`, `ON DELETE CASCADE`.
   - `guild_id` BigInteger PK
   - `enabled_categories` `ARRAY(String)` (default: D1 set)
   - `category_channels` JSONB `{category: channel_id}` (default `{}`)
   - `message_content_mode` String CHECK IN (`'channel'`, `'database'`), default `'database'`
   - `ignored_channel_ids` `ARRAY(BigInteger)` default `{}`
   - `media_log_channel_id` BigInteger NULL (D5)
   - timestamps (`TimestampMixin`)
2. **`server_log_events`**, server-event rows (15-day retention).
   - `id` UUID PK; `guild_id` BigInteger indexed (FK cascade as above); `category` String(20) indexed; `event_type` String(50) indexed
   - `actor_user_id` BigInteger NULL; `subject_user_id` BigInteger NULL indexed; `channel_id` BigInteger NULL
   - `details` JSONB (column name `metadata`, matching `AuditEvent`); `content` JSONB NULL (only in `database` mode: `{"before":…, "after":…}` or `{"content":…, "attachments":[urls]}`)
   - `created_at` timestamptz `server_default now()` indexed
3. **`audit_events`** additions:
   - `actor_user_id` BigInteger NULL and `subject_user_id` BigInteger NULL, so actors without an economy account (media requesters, config changers) can be audited. Backfill from `economy_accounts` in the migration.
   - `posted_at` timestamptz NULL (outbox marker, §6). Backfill existing rows to `now()` so history is not re-posted.
   - **Anonymization rule (ECONOMY_SPEC "Lifecycle and auditing"):** when a member leaves, set `actor_user_id`/`subject_user_id` to NULL where they equal that user in that guild, alongside the existing account cascade. `server_log_events` keep ids for their 15-day life (a `member_leave` log entry must name who left).
4. Leave `guild_settings.audit_channel_id` untouched (unused legacy column); do not reuse it.

The downgrade must reverse cleanly. Update `ECONOMY_SPEC.md` "Lifecycle and auditing" with the new anonymization line.

## 5. Capabilities

- Add `Capability.MANAGE_LOGGING = "manage_logging"` (label "Manage logging") to `domain/permissions.py`. It is a non-currency capability, so numeric limits are rejected, exactly like `manage_settings`. It must appear in `/permissions grant` choices, `list`, and `check`.
- `view_audit` (existing) gates `/audit search` and the existing `/economy audit`.
- The guild owner always passes both checks (existing `Authority` path). Re-check capabilities on pager button presses, as `AuditPagerView.interaction_check` does today.

## 6. Delivery (DB + channel posting)

A new service `src/shadow_bot/services/audit_log.py` with:

- `async record_server_event(guild, category, event_type, *, actor_id, subject_id, channel_id, details, content)` → checks the guild's settings (enabled category, ignored channel), writes the `server_log_events` row (content only if mode=`database`), then posts an embed to the category channel if one is set. In mode=`channel` the embed includes full content; in mode=`database` it shows metadata plus "content stored, see `/audit search`".
- **Bot-action outbox:** a background loop (`tasks.loop(seconds=15)`) selects `audit_events` with `posted_at IS NULL` per guild where `bot_actions` has a channel, posts them oldest first, and sets `posted_at`. If a guild has no channel, mark rows posted without sending. This avoids touching every existing `_audit` call site and survives restarts. Use `FOR UPDATE SKIP LOCKED` and batches of ≤ 25, draining up to 10 batches per tick. Delivery is **at-least-once**: each event is marked posted in its own short transaction immediately after its Discord send succeeds, so a crash mid-batch replays at most one post. Claims take a 2-minute lease (`outbox_claimed_until`); immediately before each send the worker re-verifies and extends its own lease, and skips the event if the lease expired and another worker reclaimed it. A duplicate is possible only if a single send outlives a fresh lease.
- **D2 is enforced at write time:** whether message text is stored is decided by the committed `message_content_mode`, read with `FOR SHARE` inside the insert transaction, never by the in-memory settings cache (which may be stale, or belong to another bot process).
- Respect Discord limits: embed description ≤ 4096 and field ≤ 1024; truncate with `…`. Send `message_bulk_delete` as one summary embed. All posts use `allowed_mentions=AllowedMentions.none()`.
- Channel send failures (missing permissions, deleted channel) never raise into listeners. Log a warning, keep the DB row, and for the outbox still set `posted_at` after 3 failed attempts (track the attempt count in memory per run).
- **Retention purge:** a daily loop deletes `server_log_events` older than 15 days and `audit_events` older than 365 days, in batches (≤ 5000 per statement).

New audit writers (bot_actions):
- `logging_config_changed` on every `/logging` mutation (details: what changed, old → new).
- `media_requested` and `media_issue_reported` from the media cog's existing success paths, actor = requester's user id. Keep the existing media log channel post (D5); this is in addition.

## 7. Commands

New cog `src/shadow_bot/cogs/logging_cog.py` (add to `EXTENSIONS`; update `tests/test_extensions.py` expectations).

`/logging` (guild_only; owner or `manage_logging`):
- `status`: categories on/off, channel per category, content mode, ignored channels, media log channel, retention note (15 days / 365 days, fixed).
- `enable <category>` / `disable <category>` (autocomplete from the registry; `bot_actions` cannot be disabled for storage, since disabling it only stops channel posts. Say so in the reply.)
- `channel <category> [channel]`: set or clear a category's log channel. Validate that the bot can View/Send/Embed in it.
- `setup [category_channel_name="audit-logs"]`: convenience. Create a private text channel visible to the owner, the bot, and every role that currently holds `view_audit`, then route all enabled categories to it. The reply notes that later `view_audit` grants do not change channel overwrites.
- `content_mode <channel|database>`: D2. The reply explains both modes in one line each.
- `ignore <channel>` / `unignore <channel>`.
- `media_channel [channel]`: D5 per-guild media log channel; clearing it restores the global fallback.

`/audit search` (guild_only; owner or `view_audit`): options `category`, `member`, `actor`, `event_type` (autocomplete), `days` (1–365, default 7). Results merge `audit_events` and `server_log_events` newest first, paged with the same Prev/Next pager pattern as `/economy audit` (PAGE_SIZE, locked to the invoker, capability re-check). Lines use Discord timestamps. In `database` mode a message event line includes truncated content (≤ 200 chars).

`/economy audit` stays as is, reading `audit_events` only.

## 8. Code guidance

- Follow existing patterns: domain logic pure in `domain/`, DB access in `db/` (new `db/logging.py`), cogs thin. Use `async with bot.database.sessions.begin()`.
- Group-level visibility: no `default_permissions` on groups (v0.15.0 rule). Authorization happens inside the handlers through the capability helpers in `cogs/_permissions.py`.
- Listeners must be cheap: read guild settings through a small in-memory cache (TTL 60 s, invalidated on `/logging` writes) so a busy server doesn't query settings on every message.
- Feature flags: if `ENABLE_MESSAGE_CONTENT_INTENT` is false, message events still log metadata, with content marked unavailable. If `ENABLE_MEMBERS_INTENT` is false, `/logging status` warns that member events won't arrive and that member-leave anonymization and timeout fallback depend on it. If the bot lacks View Audit Log, `/logging status` warns that kicks will appear as member leaves and moderation actors are unknown (accepted limitation; kicks are not inferred).
- Type hints throughout. `ruff check .` and `ruff format --check .` must pass.

## 9. Tests (minimum)

Pure (`tests/test_logging.py`): category registry defaults (D1), bot-message abbreviation (D4), embed truncation, content-mode rendering (D2) for both modes, ignored-channel filtering, retention cutoff arithmetic.

DB integration (`tests/test_logging_db.py`, skipped unless `TEST_DATABASE_URL`): settings row created with defaults; `record_server_event` stores content only in `database` mode; outbox selects unposted rows and marks posted; purge deletes only rows past cutoff (15 d / 365 d); member-leave anonymization nulls `audit_events` user ids; `/audit search` query merges both tables, newest first, with filters.

Cog/permission tests: `manage_logging` grant/list/check; non-owner without the capability is refused; numeric limits are rejected for `manage_logging`.

Migration: `alembic upgrade head` → `downgrade -1` → `upgrade head` clean on PostgreSQL 16.

## 10. Release checklist

- `VERSION` → `0.19.0`; `CHANGELOG.md` entry in the house style; README command list updated; `ECONOMY_SPEC.md` lifecycle line.
- Feature branch `feat/audit-logging` → PR → CI green (lint, migrations, 3.11/3.12/3.13) → Sol review/test pass → fixes → merge → tag `v0.19.0` → deploy to LXC 107 (`alembic upgrade head`, restart `shadow-bot.service`) → verify on Crimson Kaos.
