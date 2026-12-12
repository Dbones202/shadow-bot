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

1. **`ticket_settings`**: one row per guild (FK `guild_settings`, cascade). Holds the rule defaults above plus `panel_channel_id` and `panel_message_id`.
2. **`ticket_types`**: `id` (UUID), `guild_id`, `key` (slug of 2–20 lowercase letters, digits or hyphens, unique per guild; used in the channel name), `label`, `emoji` (nullable), `description`, `parent_category_id` (the Discord category new channels go into), `open_role_ids` `ARRAY(BigInteger)` (empty means @everyone), `manage_role_ids` `ARRAY(BigInteger)` (at least one is required before the type can be enabled), `next_number` (int), `enabled`, nullable per-type rule overrides (null means inherit), and timestamps.
3. **`tickets`**: `id` (UUID), `guild_id`, `type_id` (FK, `RESTRICT`: a type with open tickets cannot be deleted), `number`, `channel_id` (unique), `opener_user_id`, `added_user_ids` `ARRAY(BigInteger)`, `status` (`open` / `closing` / `closed`), `opened_at`, `last_activity_at`, `closed_at`, `closed_by_user_id`, `close_reason`, `transcript_message_url`. There is a unique key on (`type_id`, `number`).
   - Numbers are allocated by `UPDATE ticket_types SET next_number = next_number + 1 … RETURNING` in the same transaction as the insert, so two simultaneous opens can't get the same number.
   - **No message text is stored in our database.** The transcript lives only in Discord.
4. **Retention and privacy:** closed `tickets` rows are purged after 365 days (the existing daily purge loop). When a member leaves, null their ids on **closed** tickets, as the ECONOMY_SPEC lifecycle rule does for `audit_events`. Update ECONOMY_SPEC accordingly.

## 6. Capability

Add `Capability.MANAGE_TICKETS = "manage_tickets"` (non-currency, numeric limits rejected). It gates all `/tickets` configuration. It does **not** grant access to tickets: handling tickets comes only from a type's manage roles (T3). The guild owner always passes.

## 7. Commands and buttons

**`/tickets` (configuration; owner or `manage_tickets`)**
- `setup`: creates a "Tickets" category, a `ticket-transcripts` channel (Q6) and a starter `help` type that has no manage roles yet. The reply tells the owner to add manage roles.
- `type create <key> <label> [emoji] [description]`, `type edit …`, `type delete <key>` (refused while the type has open tickets), `type list`.
- `type roles <key> <open|manage> <add|remove|clear> [role]`.
- `type category <key> <category>`.
- `rules [type] <rule> <value>` and `rules show [type]`: server defaults when no type is given, otherwise a per-type override. Use `inherit` to clear an override.
- `panel <channel>`: posts or refreshes the "Open a ticket" panel. It shows one button per enabled type (up to 5) or a select menu when there are more. It uses **persistent `DynamicItem`** custom ids (`ticket:open:<type_id>`), following the existing pattern in `cogs/games.py`, so the panel works after restarts.

**`/ticket` (inside a ticket channel)**
- `open [type]`: an alternative to the panel.
- `close [reason]`: managers, or the opener when `opener_can_close`. A **Close** button on the welcome message does the same, with a confirm step.
- `add @member` and `remove @member`: managers only (Q2).
- `rename <suffix>` is not in v0.20.0.

**Every check is re-done on each press.** A button press checks the presser's roles at that moment. A role removed after a ticket opened means that person loses manage rights at once. Channel permission overwrites are role-based, so Discord enforces visibility the same way.

## 8. Lifecycle

1. **Open.** Check: the type is enabled, the member holds an open role, they are under `max_open_per_user`, and the bot has **Manage Channels**, **Manage Roles** and **Attach Files** in the parent category. Then:
   - allocate a number;
   - create `{key}-{number:04d}` with these overwrites: @everyone deny View; opener allow View/Send/Read History/Attach; each manage role allow View/Send/Read History/Attach/Manage Messages; bot allow all needed;
   - insert the row, post the welcome embed with a Close button, ping the manage roles (`allowed_mentions` limited to those roles), and write the `ticket_opened` audit event;
   - if channel creation fails, roll back the row and tell the member why.
2. **Activity.** `on_message` in ticket channels updates `last_activity_at`, throttled to at most one write per ticket per minute, through a small in-memory set of ticket channel ids.
3. **Close.** Set status `open → closing` atomically; a second close press is refused. Then:
   - read the full channel history oldest first and build the .txt: a header, then `[time] name (id): content`, plus attachment names and sizes and embed titles;
   - post the summary embed with the .txt to the transcript channel, then write the `ticket_closed` audit event with the transcript message URL;
   - **only then** delete the channel and set status `closed`.
   - If the transcript post fails, go back to `open`, keep the channel, and tell the closer what is wrong. Nothing is lost.
4. **Recovery.** A background loop (every 5 minutes):
   - resumes tickets stuck in `closing` (left by a crash);
   - runs the inactivity warnings and auto-closes;
   - marks tickets `closed` with "channel deleted manually" when their channel no longer exists. `on_guild_channel_delete` does the same at once.
5. **Audit events** (bot_actions, 365 days, visible in `/audit search`): `ticket_opened`, `ticket_closed`, `ticket_member_added`, `ticket_member_removed`, `ticket_config_changed` (with old → new values), `ticket_auto_closed`.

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
