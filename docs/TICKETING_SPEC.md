# Ticketing — v0.20.0 Spec

Status: **approved by Donovan 2026-12-11, ready to build** (planned by Claude Opus 5.5, 2026-12-11).
Implementation: Gemini 4 Neon (medium). Testing/review: GPT-6.2 Sol (medium).
Test guild: **Crimson Kaos** (`1500938456983933051`).

## 1. Goal

Let a server owner run private support tickets through Shadow. Each ticket is its own private text channel. The owner defines several ticket **types** (for example Help and Member Relations), and for each type picks which roles may **open** a ticket and which roles **manage** it. Rules and transcripts are configured by the owner or by roles they delegate. When a ticket closes, its transcript is saved to a log channel and the ticket channel is deleted. Every ticket action is recorded in the v0.19.0 audit system.

## 2. Decisions (from Donovan, 2026-12-10/11; do not change)

| # | Decision |
|---|---|
| T1 | Tickets are **private channels**, not threads. |
| T2 | **Multiple ticket types** per server. Per type: **open roles** (who can open) and **manage roles** (who can see, answer and close). |
| T3 | **Visibility** is exactly the role setup: the opener, the type's manage roles, and the bot. No other built-in viewers. (The guild owner sees everything anyway, as Discord administrator.) |
| T4 | **Rules and transcripts** are configurable by the owner or by roles holding a new `manage_tickets` capability. Server-wide defaults, with per-type overrides. |
| T5 | **On close:** post the transcript to the log, then **delete** the channel. No archive category, no hold period. |
| T6 | Channel name **`{type}-{number}`**, for example `help-0042`. |
| T7 | A new ticket gets a welcome message **inside the ticket that pings the type's manage roles**. |
| T8 | Build after audit logging (done in v0.19.0); test on Crimson Kaos. |

## 3. Small decisions (proposed by Claude, approved by Donovan 2026-12-11)

| # | Question | Proposal |
|---|---|---|
| Q1 | Is the number per type or per server? | **Per type**: `help-0001`, `relations-0001`. Numbers never reuse. |
| Q2 | Can a manager add one extra person to a ticket (for example the other member in a dispute)? | **Yes**: `/ticket add @member` and `/ticket remove @member`, managers only, logged. This is the only way to see a ticket outside the role setup. |
| Q3 | Can the opener close their own ticket? | **Yes by default**, as a per-type rule. |
| Q4 | Attachments in transcripts. Discord file links expire after about a day. | The transcript lists each file's **name and size** only. Re-uploading files is not in v0.20.0. |
| Q5 | Transcript format | One **.txt** file (Discord previews it on desktop and mobile), plus a summary embed: type, number, opener, closer, reason, opened/closed times, message count. |
| Q6 | Who can read the transcript channel? | `/tickets setup` creates a private `ticket-transcripts` channel visible to the owner and the `manage_tickets` roles. Each type can name its own transcript channel, for sensitive types such as Member Relations. |
| Q7 | What happens to an open ticket when the opener leaves the server? | It **stays open** so managers can finish up and close it. The welcome embed is updated with "opener left". |

## 4. Rules (server default plus optional per-type override)

| Rule | Default | Notes |
|---|---|---|
| `max_open_per_user` | 1 | Per type. 0 means unlimited. |
| `opener_can_close` | true | Q3 |
| `require_close_reason` | false | |
| `inactivity_close_hours` | off | When set, the bot warns in the ticket at 75 % of the window and closes it at 100 %. A message from anyone except the bot resets the clock. |
| `transcripts_enabled` | true | When false, closing deletes the channel and the audit entry notes "no transcript". |
| `transcript_channel_id` | setup channel | Q6 |
| `dm_transcript_to_opener` | false | Best effort; a DM failure does not block the close. |
| `welcome_message` | built-in text | Per type, up to 1,000 characters. |

## 5. Data model — migration `0011_ticketing`

1. **`ticket_settings`**: one row per guild (FK `guild_settings`, cascade). Holds the rule defaults above plus `setup_transcript_channel_id`, `transcript_overwrites_dirty` / `transcript_overwrites_version` (driving desired-state reconciliation of the setup transcript channel when `manage_tickets` roles change), `panel_channel_id`, and `panel_message_ids` `ARRAY(BigInteger)` (tracking every panel message so republishing edits in place and deletes leftover continuations).
2. **`ticket_types`**: `id` (UUID), `guild_id`, `key` (slug of 2–20 lowercase letters, digits or hyphens, unique per guild; used in the channel name), `label`, `emoji` (nullable), `description`, `parent_category_id` (the Discord category new channels go into), `open_role_ids` `ARRAY(BigInteger)` (empty means @everyone), `manage_role_ids` `ARRAY(BigInteger)` (at least one is required before the type can be enabled), `next_number` (int), `enabled`, nullable per-type rule overrides (null means inherit), and timestamps.
3. **`tickets`**: `id` (UUID), `guild_id`, `type_id` (FK, `RESTRICT`: a type with open tickets cannot be deleted), `number`, `channel_id` (unique), `opener_user_id`, `added_user_ids` `ARRAY(BigInteger)` (capped at 10 added members per ticket), `status` (`open` / `closing` / `closed`), `opened_at`, `last_activity_at`, `inactivity_warned_at`, `closed_at`, `closed_by_user_id`, `close_reason`, `close_kind` (`manual` / `auto_inactive` / `channel_missing`), `transcript_message_url`, `transcript_channel_id_used` (BigInteger, set at the first transcript batch and used for partial-upload cleanup), `transcript_message_ids` `ARRAY(BigInteger)`, `transcript_complete` (bool), `close_audited_at`, `close_claim_token` (UUID fencing token), `close_claimed_until` (120 s expiring lease), and `overwrites_dirty` / `overwrites_version` (DB-driven overwrite reconciliation). There is a unique key on (`type_id`, `number`).
   - Numbers are allocated by `UPDATE ticket_types SET next_number = next_number + 1 … RETURNING` in the same transaction as the insert, so two simultaneous opens can't get the same number.
   - **No message text is stored in our database.** The transcript lives only in Discord, and v0.19.0 server-event message logging (`message_edit`, `message_delete`, `message_bulk_delete`) skips all open and known ticket channels so ticket text never reaches the general log channel or database.
4. **Retention and privacy:** closed `tickets` rows are purged after 365 days (the existing daily purge loop). When a member leaves, null their ids on **closed** tickets, as the ECONOMY_SPEC lifecycle rule does for `audit_events`. Update ECONOMY_SPEC accordingly.

## 6. Capability

Add `Capability.MANAGE_TICKETS = "manage_tickets"` (non-currency, numeric limits rejected). It gates all `/tickets` configuration. It does **not** grant access to tickets: handling tickets comes only from a type's manage roles (T3). The guild owner always passes.

## 7. Commands and buttons

**`/tickets` (configuration; owner or `manage_tickets`)**
- `setup`: creates a "Tickets" category, a private `ticket-transcripts` channel (Q6, recorded as `setup_transcript_channel_id` and kept in sync when `/permissions grant|revoke` changes `manage_tickets` roles) and a starter `help` type that has no manage roles yet. Warns if the message-content intent is disabled. The reply tells the owner to add manage roles.
- `type create <key> <label> [emoji] [description]`, `type edit …`, `type delete <key>` (refused while the type has open tickets), `type list`.
- `type roles <key> <open|manage> <add|remove|clear> [role]`: when `manage` roles change, immediately reconciles channel overwrites on every open ticket of that type (removing dropped roles, adding new ones, retrying failures on the next recovery tick) and reports updated/failed counts. Warns if a newly added manage role is non-mentionable and the bot lacks `Mention Everyone`.
- `type category <key> <category>`.
- `rules [type] <rule> <value>` and `rules show [type]`: server defaults when no type is given, otherwise a per-type override. Use `inherit` to clear an override. Setting `transcript_channel_id` validates that `@everyone` cannot View the channel, that it is not a ticket channel, and that the bot has View/Send/Attach/Embed there. `rules show` warns when message-content intent is disabled or when manage roles are non-mentionable without `Mention Everyone`.
- `panel <channel>`: posts or refreshes the "Open a ticket" panel with a description budgeted to fit 4,096 characters. It shows one button per enabled type (up to 5), paginated select menus for 6–125 types (up to 5 selects × 25 options), and additional panel messages above 125 types so every enabled type stays reachable. Uses **persistent `DynamicItem`** custom ids with strict UUID regexes (`ticket:open:<uuid>`, `ticket:close:<uuid>`, `ticket:select:<guild_id>[:<page>]`); select callbacks verify `interaction.guild_id` matches the encoded guild ID.

**`/ticket` (inside a ticket channel)**
- `open [type]`: an alternative to the panel.
- `close [reason]`: managers, or the opener when `opener_can_close`. A **Close** button on the welcome message does the same (with a confirm step) and verifies it is pressed inside that ticket's own channel.
- `add @member` and `remove @member`: managers only (Q2). Supports multiple added members, capped at **10 added members per ticket**, serialized per ticket (DB updated first, reverted if Discord fails).
- `rename <suffix>` is not in v0.20.0.

**Every check is re-done on each press.** A button press checks the presser's roles at that moment. A role removed after a ticket opened means that person loses manage rights at once. Channel permission overwrites are role-based, so Discord enforces visibility the same way.

## 8. Lifecycle

1. **Open.** Pre-check outside the lock, then under the row lock on `ticket_types`, revalidate the type's enabled state, roles, `max_open_per_user`, parent category existence, bot permissions (**Manage Channels**, **Manage Roles**, **Attach Files**), and Discord's 50-channel category limit (also handling error code `30013`). Then:
   - allocate a number;
   - create `{key}-{number:04d}` (wrapped in a 15 s timeout, with best-effort cleanup if a timed-out create eventually returns a channel) with these overwrites: @everyone deny View; opener allow View/Send/Read History/Attach; each manage role allow View/Send/Read History/Attach/Manage Messages; bot allow all needed;
   - insert the row, post the welcome embed with a Close button, ping the manage roles (`allowed_mentions` limited to those roles), and write the `ticket_opened` audit event;
   - if channel creation fails or times out, roll back the row and tell the member why.
2. **Activity.** `on_message` in ticket channels updates `last_activity_at`, throttled to at most one write per ticket per minute via an in-memory channel set. Throttled timestamps are buffered (keeping the latest) and flushed before inactivity decisions; inactivity warn and auto-close updates are conditional on `last_activity_at <= cutoff`.
3. **Close (Design A — durable, fenced state machine).** `open → closing` takes the ticket row lock (`SELECT ... FOR UPDATE`, serializing with member add/remove), persists `close_kind` (`manual` / `auto_inactive` / `channel_missing`), marks `overwrites_dirty=true`, generates a fresh random `close_claim_token` with a 120 s `close_claimed_until` lease, and returns the full fresh row. Recovery claims likewise generate a fresh token and return the full fresh row (never reusing a pre-claim snapshot). Every DB write is fenced on `WHERE id = :id AND close_claim_token = :token`, and lease renewal requires `close_claim_token = :token AND close_claimed_until > now()`. Every individual Discord mutation in the close path (including each overwrite write inside a close-triggered reconcile, each partial-message delete, each transcript batch send, each opener DM batch, and channel delete) is bounded by a 15 s timeout and preceded by a fenced lease renew; if renew returns no row, the worker stops immediately without further sends, audit, delete, or rollback. Order:
   - validate the transcript channel (private to `@everyone`, not a ticket channel, bot has View/Send/Attach/Embed);
   - reconcile channel overwrites to read-only via Design B (`send_messages=False` for opener and added members) and confirm the reconciled version is ≥ the closing version with no remaining dirty state; otherwise abort without reading history and perform a fenced rollback to `open` (marking `overwrites_dirty=true` and reconciling back to writable);
   - if resuming with leftover `transcript_message_ids` and `transcript_complete=false`, delete those old partial messages from `transcript_channel_id_used` (falling back to the current transcript channel), removing each id from `transcript_message_ids` only after a successful delete or confirmed `discord.NotFound`. If any partial delete fails, do not repost on this attempt — keep the ticket `closing`, release the lease, and retry on the next recovery tick. Once clean, read history oldest first and render complete `.txt` parts under `guild.filesize_limit` (noting when message-content intent is off);
   - renew before every batch send (≤ 10 files per message), record `transcript_channel_id_used` at the first batch, append each sent message id to `transcript_message_ids` (fenced) before sending the next, and on the last batch atomically set `transcript_complete=true` and `transcript_message_url` in one fenced update (known limitation: a hard crash/restart in the brief window between Discord accepting a send and the DB id commit can leave an untracked message in the transcript channel);
   - the transcripts rule is snapshotted into `tickets.transcript_required` when the close begins; a resumed close (or one with partial transcript messages) still requires the transcript even if staff turned transcripts off meanwhile, so the source channel is never deleted untranscribed. The requirement is sticky: rollback keeps it and a later close of the same ticket inherits it. Rollback also keeps `transcript_channel_id_used` while partial ids remain. Each history page fetch is bounded (15 s) and the lease is renewed every 100 messages;
   - write the `ticket_closed` / `ticket_auto_closed` audit event (using persisted `close_kind`) and set `close_audited_at` in ONE fenced transaction guarded by `close_audited_at IS NULL` (preventing duplicate audits across retries, including with transcripts disabled);
   - renew and delete the channel (only a successful delete or confirmed `discord.NotFound` counts), then perform a fenced finalize to `closed`. Transient delete errors release the claim so recovery retries without re-uploading or re-auditing.
4. **Desired-state overwrite reconciliation (Design B) & Recovery.** One reconciler (`reconcile_ticket_overwrites(ticket_id)`) serializes per channel via an `asyncio.Lock` on `TicketService`, reloads the ticket, its type's current `manage_role_ids`, `added_user_ids`, and `overwrites_version` from the DB inside the lock, takes a fresh Discord overwrite snapshot via `fetch_channel` (never cache), computes desired overwrites via `build_ticket_overwrite_plan` (read-only while `closing`, writable while `open`), and applies the full diff (adding missing, updating changed, removing undesired role/member overwrites while preserving `@everyone` deny and the bot's overwrite). Members are resolved via `get_member` → `fetch_member`; departed members (`NotFound`) are skipped and `discord.Object` is never passed to `set_permissions`. Any DB change affecting desired overwrites (type manage roles, member add/remove, `open → closing`, rollback to `open`) sets `overwrites_dirty=true` and bumps `overwrites_version` in the same transaction; the reconciler runs immediately after commit, clears the flag conditionally `WHERE overwrites_version = <version read inside the lock>`, loops up to 3 passes inside the lock if the version changed meanwhile, and returns the applied version and dirty-cleared state. The setup transcript channel uses the same per-channel lock and fresh-fetch pattern (`transcript_overwrites_dirty` / `transcript_overwrites_version` on `ticket_settings`), replying `"Discord channel sync pending; will retry automatically."` when immediate `/permissions` sync fails. Every 5 minutes, the recovery loop (with per-ticket exception isolation):
   - flushes buffered activity timestamps;
   - reconciles dirty setup transcript channels;
   - reconciles EVERY dirty ticket (`open` or `closing`) first, on its own, before close resume (so revoked roles lose access even when transcript/audit are done and channel deletion keeps failing);
   - claims and resumes `closing` tickets using the fresh claimed row;
   - runs conditional inactivity warnings and auto-closes on `open` tickets;
   - marks `open` tickets `closed` (`close_kind='channel_missing'`) on confirmed `404` (`on_guild_channel_delete` does the same for `open` tickets without `transcript_complete`).
5. **Audit & logging isolation** (bot_actions, 365 days, visible in `/audit search`): `ticket_opened`, `ticket_closed`, `ticket_member_added`, `ticket_member_removed`, `ticket_config_changed` (with old → new values), `ticket_auto_closed`. v0.19.0 message-event listeners (`message_edit`, `message_delete`, `message_bulk_delete`) skip all open and known ticket channels via `TicketService.is_ticket_channel`.

## 9. Code layout

- `domain/tickets.py`: pure helpers. Key validation, channel-name formatting, rule resolution (type override → server default → built-in), transcript text rendering, and the permission-overwrite plan as plain data.
- `db/tickets.py`: queries and the number allocator.
- `services/tickets.py`: the open and close workflows, the transcript upload and the recovery loop.
- `cogs/tickets.py`: commands, the persistent buttons and listeners. Add it to `EXTENSIONS` and update `tests/test_extensions.py`.
- No `default_permissions` on groups (v0.15.0 rule). Authorization happens in the handlers. Type hints throughout; `ruff check .` and `ruff format --check .` clean.

## 10. Tests (minimum)

- **Pure:** key validation, name formatting, rule-resolution precedence, transcript rendering (attachments, embeds, long content, 0 messages), overwrite plan (opener, manage roles, bot, @everyone deny, added members).
- **DB (`TEST_DATABASE_URL`):** concurrent number allocation gives unique numbers; the `max_open_per_user` count; the `open → closing` transition happens only once; a type with open tickets cannot be deleted; the purge and member-leave anonymization of closed tickets.
- **Service with mocked Discord:** a failed transcript post keeps the channel and reopens the ticket; a closing ticket resumes after a restart; a manually deleted channel is marked closed; the inactivity warning and close happen at the right times.
- **Permissions:** `manage_tickets` grant/list/check; a non-manager cannot close; the opener close rule is honoured; a role removed mid-ticket loses close rights.
- **Migration:** upgrade → downgrade -1 → upgrade, clean.

## 11. Release checklist

- Set `VERSION` to `0.20.0`. Update CHANGELOG, the README command list and the ECONOMY_SPEC lifecycle line.
- Branch `feat/ticketing` → PR → CI green → Sol review → fixes → merge → tag `v0.20.0`.
- Deploy to LXC 107: DB backup first, then `alembic upgrade head`, then restart.
- On Crimson Kaos, grant the bot Manage Channels, Manage Roles and Attach Files. Then run `/tickets setup`, add manage roles, post the panel, and test open → talk → close → transcript.
