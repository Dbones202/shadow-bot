# Changelog

All notable changes to Shadow Bot will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.22.0] - 2026-12-29

### Added
- **Live media request status & `/media requests`**:
  - Added `/media requests` (ephemeral, guild-only, accessible to allowlisted users and `MEDIA_OWNER_ID`) listing all pending bot-made media requests newest first with live status (`In library`, `Searching`, `Queued`, `Downloading` with progress/ETA, `Downloaded, waiting to import`, `Stalled`, `Not released yet`, `Not monitored`, `Not found yet`, `Removed from library`, `Status unavailable`), pagination (`MediaRequestsPagerView` with allowlist re-check on page turn), and owner-only requester attribution.
  - Enriched `/request_movie` and `/request_tv` search results with live Radarr/Sonarr status and enabled buttons only for titles not yet in the library.
  - Added inline post-request search follow-up (`FOLLOWUP_POLL_INTERVALS`) that updates the requester's ephemeral confirmation once Radarr/Sonarr starts downloading, confirms an unreleased title, detects a recent grab in history (avoiding false "not found" reports), or finishes searching.
  - Added `allowlist_usernames` helper in `db/media.py`, `ArrNotFoundError`/`ArrBadRequestError` and explicit `LOOKUP_TIMEOUT`/`ADD_TIMEOUT` handling in `services/_arr_client.py`, queue details (`/api/v3/queue/details`) and grabbed history (`/api/v3/history/movie|series`) methods in Radarr/Sonarr clients, and pure status resolution/formatting/escaping logic in `domain/media.py`.

### Changed
- **Hidden-folder privacy (`domain/media.py`, `cogs/media.py`)**: `candidate_is_hidden` and `record_is_in_hidden_folder` now check both `path` and `rootFolderPath` with segment-boundary matching and fail closed when hidden root folders are configured and neither path is present. `/media requests` fails closed with a neutral `"couldn't be checked right now"` message when Radarr/Sonarr is unreachable and hidden folders are configured.
- **Guild-only media commands**: `/request_movie`, `/request_tv`, and `/report_issue` now declare `guild_only=True`, with DM guards in both `_search` and `handle_selection` before any Arr API call.

### Fixed
- **Poller privacy & outage safety (`cogs/media.py`)**: Hidden downloaded titles are now marked `downloaded` silently without posting a Discord notification. HTTP 404 responses during polling only mark a request `failed` after confirming Radarr/Sonarr reachability (via another successful check or `get_system_status()`), leaving requests `pending` during outages.
- **400 handling & duplicate-click safety (`cogs/media.py`)**: `ArrBadRequestError` on add never leaks raw Arr response bodies to Discord; non-hidden existing titles show clean live status while hidden/unverifiable titles return a generic failure message. Double-clicks and duplicate title claims in `ResultView` are ignored cleanly.
- **Markdown escaping & queue aggregation (`domain/media.py`)**: Escaped Discord markdown metacharacters in untrusted titles/queries/usernames, deduplicated season-pack queue rows by `downloadId`, handled `size=0` and missing `timeleft`/`hasFile`/`statistics` safely, and matched only real search commands (ignoring `RefreshMovie`/`RefreshSeries` and `EpisodeSearch`) for search-completion detection.

## [0.21.0] - 2026-12-25

### Added
- **Private owner-only Story & Server Archive (`/archive status|list|server|channel`)**:
  - Gated exclusively by `ARCHIVE_OWNER_ID` (never falls back to `BOT_OWNER_IDS`, `MEDIA_OWNER_ID`, guild owner, or Administrator; fails closed when unset) with ephemeral responses, defers, edits, and followups (falling back to an owner DM only if a long archive outlives Discord's 15-minute interaction token).
  - Exports lossless UTF-8 JSON (including forwarded `message_snapshots` and `poll` payloads), readable Markdown story transcripts (optional consecutive-turn merging, OOC filtering, Tupperbox/PluralKit webhook speaker separation, forwarded snapshots, and polls), SSRF-hardened and 100 MB-capped Discord CDN media downloads, `manifest.json`, and a top-level `README.md` table of contents.
  - Resilient handling of transient network errors and malformed media URLs, plus non-blocking `defer` on `/archive status` and `/archive list`.
  - No database migration required. `deploy/shadow-bot.service` adds `StateDirectory=shadow-bot` (`StateDirectoryMode=0750`) so `/var/lib/shadow-bot/archives` is writable under `ProtectSystem=strict` (paths outside `/var/lib/shadow-bot` also require `ReadWritePaths=<dir>`).

### Changed
- **Performance optimizations**:
  - Bounded concurrent media archiving (`asyncio.Semaphore(6)`), >= 512 KB buffered executor writes, and per-channel pre-resolved media paths in `services/archive.py`.
  - Skipped the redundant `FOR SHARE` `read_content_mode_for_insert` query and row lock on non-message server events (`content is None`) in `services/audit_log.py`, preserving the committed-mode D2 guarantee whenever content is present.
  - Cached 4x-supersampled battle-card circular alpha masks (`@lru_cache`) with eager `mask.load()` in `domain/cards.py`, and added deduplicated concurrent + per-game cached avatar fetching (invalidated on URL change, new game, cancel, or finish) in `cogs/games.py`.

### Fixed
- **Resilient battle-card avatar fetching (`cogs/games.py`)**: `_avatar` now degrades cleanly to `None` on `aiohttp.ClientError`, `TimeoutError`, and `OSError` in addition to Discord HTTP errors, and `_fetch_avatars_for_round` isolates per-fighter unexpected exceptions via `asyncio.gather(..., return_exceptions=True)` (logging a warning and keeping other resolved/cached avatars) while re-raising non-`Exception` `BaseException`s such as `asyncio.CancelledError`.
- **Expired date in `tests/test_tickets_db.py`**: `test_conditional_inactivity_updates_respect_last_activity_cutoff` now derives `t0` from `datetime.now(UTC) + timedelta(days=1)` instead of a hardcoded `2026-12-11` timestamp that aged past `now()` on PostgreSQL 16 CI.

## [0.20.0] - 2026-12-11

### Added
- **Private support ticketing (`/tickets`, `/ticket`)**:
  - Database migration `0011_ticketing` adding `ticket_settings` (including `setup_transcript_channel_id`, `panel_message_ids`, and `transcript_overwrites_dirty`/`transcript_overwrites_version`), `ticket_types`, and `tickets` (including fenced close state-machine columns `close_claim_token`, `close_claimed_until`, `close_kind`, `transcript_channel_id_used`, `transcript_message_ids`, `transcript_complete`, `close_audited_at`, and `overwrites_dirty`/`overwrites_version`) with atomic per-type ticket numbering (`UPDATE ticket_types SET next_number = next_number + 1 ... RETURNING`) and unique `(type_id, number)` keys (`{type}-{number:04d}`). No ticket message text is stored in the database, and v0.19.0 server-event logging skips `message_edit`, `message_delete`, and `message_bulk_delete` in all open and known ticket channels.
  - New `manage_tickets` delegated capability (`Capability.MANAGE_TICKETS`) configurable via `/permissions grant|revoke|list|check` (non-currency, numeric limits rejected). Gates `/tickets` configuration without granting visibility into ticket channels, and marks the `/tickets setup`-created transcript channel dirty in the same DB transaction on grant/revoke for immediate desired-state reconciliation (reporting pending sync and retrying automatically in the recovery loop on failure).
  - `/tickets setup`, `/tickets type create|edit|delete|list|roles|category`, `/tickets rules set|show`, and `/tickets panel <channel>` for multi-type ticketing with per-type open/manage roles (DB-driven desired-state overwrite reconciliation serialized per channel with fresh `fetch_channel` snapshots and versioned dirty flags, skipping departed members without passing `discord.Object`, and non-mentionable role warnings), server-wide defaults plus per-type rule overrides, strict transcript-channel validation (private to `@everyone`, not a ticket channel, bot View/Send/Attach/Embed), budgeted panel embeds (≤ 4,096 chars), and persistent `DynamicItem` panel buttons (≤ 5 types), paginated select menus (6–125 types), or multi-message panels (> 125 types) storing all `panel_message_ids` (replacing pages only on confirmed `NotFound`, persisting each new page ID immediately, and retaining stale IDs until deleted or confirmed `NotFound`).
  - `/ticket open [type]` (revalidating config/roles under lock, enforcing Discord's 50-channel category limit, and wrapping channel creation in a 15 s timeout with late-channel cleanup), `/ticket close [reason]`, `/ticket add <member>` (multiple added members up to 10 per ticket, serialized with `open → closing` via `SELECT ... FOR UPDATE` and synced through the desired-state reconciler), and `/ticket remove <member>`, plus a channel-bound persistent Close button and manage-role pings restricted via `AllowedMentions`.
  - Durable, fenced `open → closing → closed` close state machine (`close_claim_token` + 120 s `close_claimed_until` lease): claims return the full fresh row, every DB write is fenced on the token, and lease renewal requires `close_claim_token = :token AND close_claimed_until > now()`. Every individual Discord mutation in the close path (overwrite writes, partial deletes, transcript sends, opener DM batches, channel delete) is bounded by a 15 s timeout and renews the lease first (stopping immediately with no rollback on lost ownership); confirms read-only overwrites at ≥ the closing version with no remaining dirty state before reading history (aborting and rolling back otherwise), tracks partial transcript uploads in `transcript_message_ids` + `transcript_channel_id_used` (removing IDs only on delete or confirmed `NotFound`, skipping repost and releasing the lease if any cleanup fails) and sets `transcript_complete=true` + `transcript_message_url` atomically on the last batch, writes `ticket_closed`/`ticket_auto_closed` (from persisted `close_kind`) at most once in one transaction guarded by `close_audited_at IS NULL`, and only marks `closed` after a successful delete or confirmed `404` (`discord.NotFound`).
  - Throttled activity tracking buffering the latest timestamp and flushing before conditional inactivity warnings (75%) and auto-closes (100%) (`WHERE last_activity_at <= cutoff`), manual channel-delete cleanup (`on_guild_channel_delete`, never overwriting `closing` tickets or tickets with `transcript_complete`), opener-leave handling keeping open tickets open, and a 5-minute background recovery loop with per-ticket exception isolation that reconciles every dirty ticket (both `open` and `closing`) before close resume.
  - Bot-action audit events (`ticket_opened`, `ticket_closed`, `ticket_member_added`, `ticket_member_removed`, `ticket_config_changed`, `ticket_auto_closed`) visible in `/audit search`, 365-day retention purge of closed tickets in the daily purge loop, and member-leave anonymization of user IDs on closed tickets.

## [0.19.0] - 2026-12-11

### Added
- **Unified audit & server-event logging (`/logging`, `/audit search`)**:
  - New extensible category registry (`domain/logging.py`) covering `bot_actions`, `members`, `moderation`, `messages`, `server`, and `voice` — with `bot_actions`, `members`, and `moderation` enabled by default and `messages`, `server`, and `voice` opt-in per server.
  - Database migration `0010_audit_logging` adding `guild_log_settings`, `server_log_events`, and `actor_user_id`/`subject_user_id`/`posted_at` columns on `audit_events` (backfilled from `economy_accounts` and existing history marked posted).
  - New `manage_logging` delegated capability (`Capability.MANAGE_LOGGING`) configurable through `/permissions grant|revoke|list|check` (non-currency, numeric limits rejected).
  - `/logging status|enable|disable|channel|setup|content_mode|ignore|unignore|media_channel` for per-guild configuration: private `audit-logs` channel setup, per-category routing with bot permission validation, `database` vs `channel` message-content storage modes, ignored channels, and per-guild media log channel overrides (falling back to global `MEDIA_LOG_CHANNEL_ID` when unset).
  - `/audit search [category] [member] [actor] [event_type] [days]` merging `audit_events` and `server_log_events` newest first with Prev/Next pagination and `view_audit` re-checks.
  - Background outbox (`15s` loop, `FOR UPDATE SKIP LOCKED`, batches of ≤ 25, max 3 attempts) posting `audit_events` to configured `bot_actions` channels, and daily batched retention purge (`15 days` for `server_log_events`, `365 days` for `audit_events`).
  - Bot-action audit writers for `logging_config_changed`, `media_requested`, and `media_issue_reported`, plus bot-message abbreviation (100 chars + `…`, attachment count) and raised client `max_messages=5000`.
  - Member-leave anonymization now also nulls `audit_events.actor_user_id` and `audit_events.subject_user_id` for the departed user in that guild, while `server_log_events` keep user IDs for their 15-day retention window.
  - `/logging status` warns when `View Audit Log` is missing (kicks appear as member leaves and moderation actors are unknown) or when `ENABLE_MEMBERS_INTENT` is off (which member events, member-leave anonymization, and timeout fallback depend on).

## [0.18.0] - 2026-12-06

### Added
- **Party games — Never Have I Ever (`/nhie`) & Truth or Dare (`/truthordare`)**:
  - Shipped bundled prompt packs (`data/narration/nhie.md` and `data/narration/truthordare.md`) with mild and spicy tiers, overlaid cleanly by optional `EVENTS_DIR` files and per-guild `/flavor` overrides (`nhie.mild`, `nhie.spicy`, `truthordare.truth`, `truthordare.dare`, `truthordare.spicy_truth`, `truthordare.spicy_dare`).
  - `/nhie [rating]` posts interactive cards with live **I Have** / **Never** voting (toggle/switch supported) and **Next Prompt** buttons backed by a per-guild non-repeating prompt deck.
  - `/truthordare [choice] [rating] [member]` supports direct picks or interactive **Truth / Dare / Random** picker buttons locked to the targeted player, plus **Done / Skip / New Turn** controls.
  - Strict NSFW channel gating ensures `spicy` prompts can only run in age-restricted channels (including threads whose parent channel is NSFW). No database migration required.

## [0.17.0] - 2026-12-06

### Added
- **Roulette (`/roulette`)**: European single-zero (`0`–`36`) roulette game using each server's configured currency:
  - Supports color (`red`, `black`, `green`), parity (`odd`, `even`), half (`1-18`/`low`, `19-36`/`high`), dozen (`1st12`, `2nd12`, `3rd12`), and straight-number (`0`–`36`) bets with autocomplete and exact 1:1 / 2:1 / 35:1 payouts.
  - Uses `random.SystemRandom` with deterministic roll injection for testing, parses `all`/`half`/`2.5k` amounts inside the row-locked account transaction to prevent concurrent overdraft races, and guards against `BIGINT` payout overflows.
  - Writes `roulette_win` and `roulette_loss` ledger entries visible under `/history category:games`. No database migration required.

## [0.16.0] - 2026-12-06

### Added
- **Store item effects (`/store use` + effect dispatcher)**: Wires up the `effect_type` / `effect_data` columns on `store_items` (no database migration required):
  - Supports cosmetic (`none`), `grant_role`, `remove_role`, and `announce` (channel announcement supporting `{user}`, `{name}`, `{item}` with `@everyone`/role pings disabled) items via `/store additem` and `/store edititem`.
  - Optional `auto_use` flag triggers single-unit purchases automatically while safely retaining the item in inventory if Discord rejects the action.
  - `/store use <item>` (with autocomplete over owned usable items) validates role state and permissions, atomically locks and consumes one inventory unit (`SELECT ... FOR UPDATE`), executes the Discord action, refunds the unit on Discord HTTP failure, and logs a `store_use` ledger entry visible in `/history category:store`.
  - Privilege-escalation guards block `@everyone`, managed/bot roles, roles with Administrator/Manage Roles/Manage Server permissions, roles above the bot or delegated staff member, and capability-holding roles bound by delegated staff.

## [0.15.0] - 2026-12-06

### Added
- **Delegated role capabilities (`/permissions`)**: Full implementation of `ECONOMY_SPEC.md` role-based delegation, retiring the interim `Authority.GUILD_ADMIN` seam:
  - `/permissions grant <role> <capability> [per_action_limit] [daily_limit]`, `/permissions revoke <role> <capability>`, `/permissions list [role]`, and `/permissions check [member]` manage the 8 capabilities (`manage_settings`, `manage_permissions`, `manage_role_income`, `manage_activities`, `create_currency`, `remove_currency`, `reset_accounts`, `view_audit`).
  - Rejects `@everyone` grants and numeric limits on non-currency capabilities; combines multiple roles using the most permissive limit on each axis independently.
  - Enforces per-action and local-calendar-day limits (in each server's IANA timezone) atomically via `SELECT ... FOR UPDATE` on `capability_usage`, and audits rejected over-limit attempts (`succeeded=False`).
  - `/economy reset <member>` resets a member's cash and bank balances to zero (gated by `reset_accounts`, writing an `admin_reset` ledger entry and `account_reset` audit event).
  - `/hungrygames start` now enforces `create_currency` (and its per-action/daily limits) whenever a non-zero pot `seed` is provided.
  - `/economy audit` now supports filtering and rendering `account_reset`, `permission_granted`, `permission_revoked`, and denied currency creation/removal attempts.
  - No database migration required — uses the `economy_role_permissions` and `capability_usage` tables introduced in `0001_initial_economy`.

### Changed
- **Retired `Authority.GUILD_ADMIN`**: Discord's general Administrator permission no longer grants economy authority on its own. Guild owners always retain unlimited access and cannot be locked out; staff access is granted explicitly to roles via `/permissions grant`. Removed `default_permissions=discord.Permissions(administrator=True)` from administrative command groups so delegated non-admin roles can see and run their granted commands directly.

## [0.14.0] - 2026-12-06

### Added
- **Automated weekly bank interest (`/interest`)**:
  - `/interest set <rate> <weekday> [time] [enabled]`, `/interest enable`, `/interest disable`, and `/interest show` configure per-guild weekly interest in the server's IANA timezone, with a live payout estimate and recent run history.
  - Background scheduler (`InterestCog`, every 5 minutes) pays positive bank balances only, using half-up whole-integer rounding (`ROUND_HALF_UP`) and BIGINT overflow headroom protection.
  - Idempotent and concurrent-safe via `interest_runs`'s unique `(guild_id, period_start_utc)` constraint (`INSERT ... ON CONFLICT DO NOTHING RETURNING id`) and `policy.updated_at` anti-retroactive guard, so restarts or mid-week edits never double-pay or retroactively fire prior weeks.
  - Writes `LedgerEntry(category="interest")` rows sharing the run's correlation ID and records an `AuditEvent(event_type="interest_paid")` visible in `/economy audit`.
  - No database migration required — uses the `interest_policies` and `interest_runs` tables introduced in `0001_initial_economy`.

## [0.13.0] - 2026-12-05

### Added
- **Per-guild narration editing (`/flavor`)**: Administrators can customize narration lines per server directly from Discord without touching files or restarting the bot:
  - `/flavor add <category> <outcome> <text>` validates sections, single-line length, duplicates, and `{placeholder}` names, returning a live preview in the server's currency style.
  - `/flavor list [category] [outcome] [page]` shows an overview of custom vs default counts across all 16 sections, or paginated custom lines (with Prev/Next buttons) for a chosen section.
  - `/flavor remove <line>` removes a line via autocomplete or short UUID prefix, automatically restoring defaults when the last custom line is removed.
  - `/flavor reset <category> <outcome>` clears all custom overrides for a section so it falls back to the shipped / `EVENTS_DIR` defaults.
  - `/flavor placeholders <category> <outcome>` lists every valid placeholder and sample values for that section.
  - No database migration required — writes to the existing `flavor_texts` table already read by `NarrationLibrary`.

## [0.12.0] - 2026-12-05

### Added
- **Transaction history (`/history`)**: Paginated, filterable ledger viewer reading `ledger_entries` with Prev/Next navigation buttons. Members can browse their own transaction history (filtered by `banking`, `income`, `activities`, `games`, `store`, or `admin`); economy administrators can also inspect another member's history. Handles split cash/bank fines, uncollected shortfalls, and anonymized departed counterparties cleanly.
- **Economy audit log (`/economy audit`)**: Administrator-only paginated viewer over `audit_events`, filterable by affected member and event type (`currency_created`, `currency_removed`, `game_complete`, `game_cancelled`). No new database migration required — both commands read tables introduced in `0001_initial_economy`.

### Fixed
- **Timezone validation on Ubuntu 24.04+ (`tzdata`)**: Explicitly detect legacy fixed-offset abbreviations (`MST`, `EST`, `HST`, `CET`, `EET`, `WET`, `MET`) in `validate_timezone` so guild owners always receive the daylight-saving explanation even on Linux hosts without `tzdata-legacy`.

## [0.11.0] - 2026-12-05

### Added
- **Store and inventory (M11)**: `/store list|buy|additem|edititem|removeitem` and `/inventory`. Per-guild items, optional finite stock, cosmetic/inventory-only in this pass — purchases move cash and add to a member's inventory, nothing else. New tables `store_items` and `inventory_items` (migration `0007_store`); purchases write a `store_purchase` ledger entry through the existing `LedgerEntry.category` column.
- **Plex request logging**: when `MEDIA_LOG_CHANNEL_ID` is set, every `/request_movie` and `/request_tv` posts a "who requested what" line to that channel.
- **`/report_issue <title> <issue>`**: lets anyone on the media allowlist flag a problem with something already in the library (wrong audio language, a bad rip, missing subtitles), logged to the same channel and linked back to the original requester when the title matches a past request. New table `media_issue_reports` (migration `0008_media_issue_reports`).
- **Per-guild media broadcast channel**: `/media channel set|clear|show` configures a per-server channel (`guild_settings.media_channel_id`, migration `0009_media_channel`) where media requests, `/report_issue` alerts, and download completion notices are posted (deduplicated against `MEDIA_LOG_CHANNEL_ID` when both point to the same channel). Also displayed in `/settings`.
- **Private library filtering**: `RADARR_HIDDEN_ROOT_FOLDERS`/`SONARR_HIDDEN_ROOT_FOLDERS` (comma-separated root folder paths) drop matching titles from `/request_movie`/`/request_tv` search results entirely, rather than showing them with a disabled "already in library" button.
- **Store items future-proofed for real effects**: `store_items` now carries `effect_type`/`effect_data` columns, unused by any code path yet (always `"none"`/`{}`), so a later "items can grant a role/unlock an activity" milestone needs a dispatcher, not another migration.

## [0.10.0] - 2026-09-01

### Added
- **Expanded Narratives Library**: Substantially expanded the bundled flavor text and narration scenarios across `crime.md`, `hungrygames.md`, `slut.md`, and `work.md` with hundreds of new unique narrative outcomes.

## [0.9.0] - 2026-08-28

### Added
- **Media Requests System**: Sonarr and Radarr service integrations with `/request` commands for movies and TV shows, tracking requests, quotas, and approvals.

## [0.8.0] - 2026-08-28

### Added
- **Event file library (M9)**: narration text moved off the single bundled `default.txt` into
  five per-category files (`hungrygames.md`, `work.md`, `crime.md`, `steal.md`, `slut.md`), plus
  an optional `EVENTS_DIR` env var pointing at an external copy outside the installed package —
  edits there survive `pip install --upgrade`, with a fallback to the packaged copy if it's
  unset, missing, empty, or has an invalid file. No live reload; a restart picks up an edit.
- **`/work`, `/crime`, `/steal`, `/slut` now narrate**: these previously rendered no flavor text
  at all. They now pull the guild's narration library per outcome, falling back to the original
  hardcoded sentence until the corresponding `.md` file has lines.

### Changed
- `GamesCog` and `ActivitiesCog` now share one narration-assembly path (`cogs._narration`,
  `db.narration`) instead of `GamesCog` alone owning the bundled defaults.

## [0.4.0] - 2026-08-21

### Added
- **Active Income System (Activities)**:
  - `/activity set <activity> <cooldown> <chance> <reward_min> <reward_max> <fine_min> <fine_max>`: Guild-scoped configuration for active commands with support for single and compound cooldowns, flexible percentages (`75`, `75%`, `0.75`), and min/max reward and fine ranges.
  - `/activity enable <activity>` & `/activity disable <activity>`: Administrative toggles to activate or deactivate individual activities without deleting their configurations.
  - `/activity list`: Overview of all configured server activities, displaying odds, reward and fine ranges, cooldown intervals, and statuses.
  - `/work`, `/crime`, `/slut`: Active earning commands resolving outcomes deterministically with half-up scaling and cryptographic randomness (`random.SystemRandom`).
  - `/steal <member>`: Peer-to-peer cash theft capped at the target's positive cash balance, preserving total server currency and preventing unconsented debt accumulation.
- **Administrator Permission Integration**:
  - Discord command group permissions (`default_permissions=discord.Permissions(administrator=True)`) applied to `/setup`, `/economy`, `/income`, and `/activity`.
  - Interim `Authority.GUILD_ADMIN` classification in `domain.authority` enabling members with Discord's Administrator permission to manage economy settings and income.
  - Safe `has_admin_permission(user)` helper ensuring strict type-safe guild permission checks.
- **Concurrency & Database Protection**:
  - Deadlock-free account and cooldown row-level locking in `db.activities`.
  - Paired ledger entries with shared correlation IDs for steal transactions.
  - Dual floor fine enforcement (cash down to cash floor, then bank down to bank floor) reporting exact collected amounts vs uncollected shortfalls.
- **Test Suites**:
  - New test suite in `tests/test_activities.py` covering activity resolution, range scaling, probability edge cases, and half-up rounding.
  - Database integration tests in `tests/test_economy_db.py` for activity CRUD, concurrent attempts, and steal currency conservation.
  - Authority resolution tests in `tests/test_authority.py`.

## [0.3.0] - 2026-08-19

### Added
- **Role Income System**:
  - `/income add <role> <payout> <cooldown>`: Attaches recurring payout with custom cooldowns to Discord roles. Re-running updates the existing rule.
  - `/income remove <role>`: Removes income from a role and purges associated cooldowns.
  - `/income list`: Displays all configured role income rules, payouts, intervals, and statuses.
  - `/collect`: Allows members to claim all currently eligible role payouts in a single transaction and reports cooldown countdowns for pending roles.
- **Duration Parsing and Formatting**:
  - Human-readable duration parser supporting single and compound time spans (e.g., `30m`, `12h`, `1d`, `1d12h`, `1w`).
  - Cooldown formatter and Discord relative timestamp generator (`<t:TIMESTAMP:R>`) for localized time representations.
- **Collection Engine & Concurrency Control**:
  - Pure domain collection planner (`domain.income`) enforcing non-accumulating missed windows and deterministic output sorting.
  - Row-locked database execution in `db.income` preventing race conditions during concurrent collection attempts.
  - Correlation-ID tagged ledger entries for every paid role within a collection run.
- **Continuous Integration**:
  - GitHub Actions CI workflow running across Python 3.11, 3.12, and 3.13.
  - PostgreSQL 16 container service with UTF-8 encoding and C locale verification.
  - Bidirectional Alembic migration validation (`upgrade head` -> `downgrade base` -> `upgrade head`).
  - Automated linting and formatting enforcement via `ruff`.
- **Test Suites**:
  - New test suites in `tests/test_durations.py`, `tests/test_income.py`, and `tests/test_version.py`.
  - Expanded `tests/test_economy_db.py` covering role income CRUD, collection cooldown expiration, and concurrent collection stress tests.

## [0.2.0] - 2026-08-19

### Added
- **Member Banking & Commands**:
  - `/balance [member]`: View cash, bank, and total net worth.
  - `/deposit <amount>` & `/withdraw <amount>`: Move funds between cash and bank balances with flexible amount strings (`all`, `half`, `2.5k`, `1,000`).
  - `/pay <member> <amount>`: Peer-to-peer cash transfers with overdraft prevention.
- **Guild Configuration & Administration**:
  - `/setup`: Guild-owner modal configuration wizard for currency naming, symbols, and timezone.
  - `/settings`: Display server economy configuration.
  - `/economy add` and `/economy remove`: Owner currency minting and removal with floor constraints.
- **Data Protection & Lifecycle Events**:
  - Automatic purging of member economy data upon guild leave, kick, or ban.
  - Automatic cooldown reset when a member loses a role.
  - Audited ledger logging with row-level locking for all balance operations.
- **Deployment Hardening**:
  - Systemd service unit for Debian LXC environments.
  - Single source of truth version management via `VERSION` file.

## [0.1.0] - 2026-08-19

### Added
- Initial project structure with `discord.py` 2.5+, SQLAlchemy 2.0 (asyncio), and PostgreSQL (`psycopg`).
- Alembic database migration pipeline.
- Base bot skeleton, environment configuration, privacy policy, and terms of service.
