# Shadow Bot

A private, multi-server Discord bot. Each guild gets a fully isolated economy,
configuration, and currency identity. `/request_movie` and `/request_tv` (Radarr/Sonarr
request features) are global across every server the bot is in, gated by a single owner id.

Deployment target: a Debian LXC container on Proxmox, talking to PostgreSQL in a
separate container over the private LAN.

---

## What works today

- Python 3.11+ on `discord.py` 2.5+, async PostgreSQL via SQLAlchemy 2.0 + psycopg 3
- Versioned schema through Alembic
- `/setup` — guild-owner modal wizard for currency name, plural, symbol, and timezone
- `/settings` — show the current configuration
- `/balance` — cash, bank, and total for yourself or another member
- `/deposit` and `/withdraw` — move money between cash and bank
- `/pay` — send cash to another member
- `/history` — paginated, filterable transaction ledger for your own account (or any member for admins)
- `/economy add`, `/economy remove`, `/economy reset`, and `/economy audit` — capability-gated currency creation/removal (with optional per-action and local-calendar-day limits), balance resets, and audit log viewer
- `/logging status|enable|disable|channel|setup|content_mode|ignore|unignore|media_channel` and `/audit search` — unified per-guild audit and server-event logging (`bot_actions`, `members`, `moderation`, `messages`, `server`, `voice`), configurable message-content storage mode (`database` vs `channel`), ignored channels, per-guild media log channel override, background outbox delivery, and fixed 15-day / 365-day retention purges
- `/tickets setup|type|rules|panel` and `/ticket open|close|add|remove` — multi-type private-channel support ticketing with per-type open/manage roles, server-wide defaults and per-type rule overrides, persistent panel buttons/select menu, `.txt` transcripts + summary embeds posted before channel deletion, throttled activity tracking, inactivity warnings/auto-close, and 5-minute crash recovery
- `/archive status|list|server|channel` — private owner-only story and server archive exporter (gated exclusively by `ARCHIVE_OWNER_ID`, ephemeral responses falling back to an owner DM only if a long archive outlives Discord's 15-minute interaction token) writing lossless UTF-8 JSON, readable Markdown story transcripts (optional turn merging, OOC filtering, Tupperbox/PluralKit speaker separation), and SSRF-hardened Discord CDN media downloads under `ARCHIVE_OUTPUT_DIR`
- `/permissions grant|revoke|list|check` — delegated role capability management per `ECONOMY_SPEC.md`; guild owners cannot be locked out, and Discord's Administrator permission no longer grants economy access on its own
- `/income add|remove|list` — attach a payout and cooldown to a Discord role
- `/collect` — members collect every income role they hold that is ready
- `/interest set|enable|disable|show` — automated weekly bank interest on positive bank balances, scheduled in each server's configured timezone with restart-safe idempotency
- `/work`, `/crime`, `/steal`, `/slut` — active income, with per-guild odds, rewards and fines
- `/activity set|enable|disable|list` — configure every number an activity uses
- `/hungrygames start|join|status|cancel` — a paced elimination game with a shared pot
- `/roulette <amount> <bet>` — European single-zero (`0`–`36`) roulette with color, parity, half, dozen, and straight-number bets, atomic row-locked wagers, and ledger entries
- `/nhie [rating]` and `/truthordare [choice] [rating] [member]` — interactive Never Have I Ever (live voting + next prompt buttons) and Truth or Dare (picker & turn buttons) with shipped mild/spicy prompt packs, NSFW-channel gating for spicy prompts, and per-guild customization via `/flavor`
- `/gameconfig show|set` — rename the game per server, set pacing, style, spoilers and card mode
- A join button on the signup message, and a generated battle card each round
- `/leaderboard` and `/gamestats` — nine statistics over every completed game
- Editable narration — global defaults live in plain text files (`EVENTS_DIR`), and each server can add, list, remove, or reset custom per-guild lines live from Discord with `/flavor add|list|remove|reset|placeholders`
- `/ping` — Discord gateway latency and PostgreSQL reachability
- `/request_movie`, `/request_tv` — search Radarr/Sonarr with live library/queue status and request with a button click; inline follow-up reports download/search progress immediately, and a daily poller replies once the download finishes
- `/media allow|revoke|list` — a single owner id controls the global allowlist of who can request
- `/media requests` — ephemeral list of pending bot-made media requests with live status and pagination (allowlisted users + media owner; requester attribution shown to `MEDIA_OWNER_ID` only)
- `/media channel set|clear|show` — per-server media broadcast channel for requests, issue reports, and download completions
- `/report_issue` — flag a problem with something already in Plex, credited back to the original
  requester when a title match is found
- A `MEDIA_LOG_CHANNEL_ID` channel logs every media request and issue report as it happens (deduped if it is the same channel as the server's media channel)
- `/store list|buy|use|additem|edititem|removeitem` and `/inventory` — a per-guild store supporting cosmetic items and active item effects (`grant_role`, `remove_role`, and channel `announce`, with optional `auto_use` on purchase)
- Immediate economy-data deletion when a member leaves; game history anonymised, not erased
- Per-role collection cooldown reset when a member loses that role
- Balance changes are row-locked and every movement writes a ledger entry
- Tested fine behavior: cash to its floor first, then bank to its floor
- Tested capability combining for members holding several administrative roles
- Hardened `systemd` unit

See `ECONOMY_SPEC.md` for the economy foundation.

### Command reference

| Command | Who | What it does |
|---|---|---|
| `/setup` | `manage_settings` (or Server owner) | Opens the configuration wizard. Must be run before anything else — accounts have a foreign key to guild settings. |
| `/settings` | Anyone | Shows currency, timezone, balance floors, media channel, and whether the economy is enabled. |
| `/balance [member]` | Anyone | Cash, bank, and total. Defaults to you. |
| `/deposit <amount>` | Anyone | Cash into bank. Accepts `all`, `half`, `2.5k`, `1,000`. |
| `/withdraw <amount>` | Anyone | Bank into cash. Same amount formats. |
| `/pay <member> <amount>` | Anyone | Sends cash. Cannot overdraft, cannot target bots or yourself. |
| `/history [member] [category] [page]` | Anyone (own) / `view_audit` (any member) | Paginated transaction history with optional category filtering (`banking`, `income`, `activities`, `games`, `store`, `admin`). |
| `/economy add <member> <amount> [cash\|bank]` | `create_currency` | Creates currency. Enforces delegated per-action and local-calendar-day limits; rejected over-limit attempts are audited. |
| `/economy remove <member> <amount> [cash\|bank]` | `remove_currency` | Removes currency, stopping at the configured floor and enforcing delegated per-action/daily limits. |
| `/economy reset <member>` | `reset_accounts` | Resets a member's cash and bank balances to zero, writing a ledger entry and `account_reset` audit event. |
| `/economy audit [member] [event_type] [page]` | `view_audit` | Paginated server audit log (`currency_created`, `currency_removed`, `account_reset`, `permission_granted`, `permission_revoked`, `interest_paid`, `game_complete`, `game_cancelled`). |
| `/logging status\|enable\|disable\|channel\|setup\|content_mode\|ignore\|unignore\|media_channel` | `manage_logging` | Configures per-guild audit and server-event logging categories, channel routing, `database`/`channel` message content mode, ignored channels, and per-guild media log channel override. |
| `/audit search [category] [member] [actor] [event_type] [days]` | `view_audit` | Searches across bot-action `audit_events` and `server_log_events` newest first with pagination and filters (1–365 days, default 7). |
| `/tickets setup` | `manage_tickets` | Creates a `Tickets` category, private `ticket-transcripts` channel, and starter `help` ticket type. |
| `/tickets type create\|edit\|delete\|list\|roles\|category` | `manage_tickets` | Manages ticket types, open/manage roles, and parent categories (deletion refused while open tickets exist). |
| `/tickets rules set\|show` | `manage_tickets` | Configures server-wide ticket rule defaults or per-type overrides (`inherit` clears an override). |
| `/tickets panel <channel>` | `manage_tickets` | Posts or refreshes the persistent "Open a ticket" button/select panel in a channel. |
| `/ticket open [type]` | Open roles for type | Opens a new private `{type}-{number}` support ticket channel. |
| `/ticket close [reason]` | Manage roles / opener (if allowed) | Posts the `.txt` transcript + summary embed, audits the close, and deletes the ticket channel. |
| `/ticket add\|remove <member>` | Manage roles | Grants or revokes one extra member's access to an open ticket channel. |
| `/archive status` | `ARCHIVE_OWNER_ID` | Shows archive configuration, output directory, and Message Content Intent status (ephemeral). |
| `/archive list` | `ARCHIVE_OWNER_ID` | Lists saved archives on disk with timestamps and counts (ephemeral). |
| `/archive server` | `ARCHIVE_OWNER_ID` | Exports the server's channels and threads to JSON, Markdown transcripts, media, `manifest.json`, and `README.md` (ephemeral; falls back to an owner DM only if a long archive outlives Discord's 15-minute interaction token). |
| `/archive channel` | `ARCHIVE_OWNER_ID` | Exports a single channel (and optionally its threads) to JSON, Markdown transcript, media, and `manifest.json` (ephemeral; falls back to an owner DM only if a long archive outlives Discord's 15-minute interaction token). |
| `/permissions grant <role> <capability> [per_action_limit] [daily_limit]` | `manage_permissions` | Grants or updates an economy capability for a Discord role (rejects `@everyone`; optional limits for currency creation/removal). |
| `/permissions revoke <role> <capability>` | `manage_permissions` | Revokes an economy capability from a Discord role and audits the change. |
| `/permissions list [role]` | `manage_permissions` | Lists delegated capabilities configured for this server (optionally filtered to one role). |
| `/permissions check [member]` | Anyone (own) / `manage_permissions` (any member) | Shows effective combined capabilities and today's daily limit usage. |
| `/interest set <rate> <weekday> [time] [enabled]` | `manage_settings` | Configures weekly bank interest (`2.5%` or `0.025`), weekday, and local time in the server's timezone. |
| `/interest enable\|disable` | `manage_settings` | Turns automated bank interest on or off without losing the schedule. |
| `/interest show` | `manage_settings` | Displays current interest settings, next payout countdown, live balance estimate, and recent runs. |
| `/income add <role> <payout> <cooldown>` | `manage_role_income` | Attaches income to a role. Cooldowns accept `30m`, `12h`, `1d`, `1d12h`. Re-running updates the rule. |
| `/income remove <role>` | `manage_role_income` | Stops a role paying and clears its cooldowns. |
| `/income list` | `manage_role_income` | Every earning role, its payout and cadence. |
| `/collect` | Anyone | Collects every ready income role at once, and shows when the rest return. |
| `/activity set <activity> <cooldown> <chance> <reward_min> <reward_max> <fine_min> <fine_max>` | `manage_activities` | Configures an activity. Nothing is hardcoded. |
| `/activity enable\|disable <activity>` | `manage_activities` | Turns one on or off. |
| `/activity list` | `manage_activities` | Every activity and how it is configured. |
| `/work`, `/crime`, `/slut` | Anyone | Attempt active income. Success pays from the reward range; failure is fined from the fine range. |
| `/steal <member>` | Anyone | Takes cash from another member, capped at what they actually hold. |
| `/hungrygames start [entry_fee] [signup] [seed] [min_players] [style] [round_time]` | `manage_activities` (+ `create_currency` if `seed > 0`) | Opens signups in the current channel. Every option defaults to the server setting, so bare `/hungrygames start` works. |
| `/hungrygames join` | Anyone | Enters as a tribute, paying the entry fee from cash. The signup message also carries an **Enter the arena** button that does the same thing. |
| `/hungrygames status` | Anyone | Current game state, tributes, and pot. |
| `/hungrygames cancel` | `manage_activities` | Cancels the game and refunds every entry fee. |
| `/roulette <amount> <bet>` | Anyone | Spins a European single-zero wheel (`red`, `black`, `odd`, `even`, `1-18`, `19-36`, `1st12`, `2nd12`, `3rd12`, or `0`–`36`) using cash (`all`, `half`, `2.5k` supported). |
| `/nhie [rating]` | Anyone | Posts a Never Have I Ever prompt (`mild`, `spicy` in NSFW channels only, or `any`) with live **I Have** / **Never** voting and **Next Prompt** buttons. |
| `/truthordare [choice] [rating] [member]` | Anyone | Starts a Truth or Dare turn (`truth`, `dare`, `random`, or interactive buttons; `spicy` in NSFW channels only), optionally targeting another member. |
| `/gameconfig show` | `manage_settings` | The server's game name, pacing, default style and spoiler chance. |
| `/gameconfig set [name] [round_time] [signup] [default_style] [spoiler_percent] [battle_cards]` | `manage_settings` | Changes any of the above. Games already running keep their own pacing. |
| `/leaderboard [stat]` | Anyone | Wins, kills, times killed, arena deaths, games played, win rate, winnings, average finish, best kill streak. |
| `/gamestats [member]` | Anyone | One member's full record. Defaults to you. |
| `/flavor add <category> <outcome> <text>` | `manage_settings` | Adds a custom per-server narration line with placeholder validation and a live preview. |
| `/flavor list [category] [outcome] [page]` | `manage_settings` | Overview of custom vs default line counts per section, or paginated custom lines for one section. |
| `/flavor remove <line>` | `manage_settings` | Removes one custom narration line by autocomplete or short ID prefix. |
| `/flavor reset <category> <outcome>` | `manage_settings` | Clears all custom lines for a section so the server uses the default library again. |
| `/flavor placeholders <category> <outcome>` | `manage_settings` | Lists valid `{placeholders}` and sample rendered values for a section. |
| `/ping` | Anyone | Connectivity check. |
| `/request_movie <title>` | On the media allowlist (guild-only) | Searches Radarr, shows up to 5 results with poster, title(year), IMDb link, and live status; a button adds picks not yet in the library and posts an inline search follow-up. |
| `/request_tv <title>` | On the media allowlist (guild-only) | Same, against Sonarr. Requests the whole series — every season monitored and searched. |
| `/media allow <member>` | The media owner | Grants a member access to `/request_movie` and `/request_tv`, in every server. |
| `/media revoke <member>` | The media owner | Removes that access. |
| `/media list` | The media owner | Everyone currently allowed to request media. |
| `/media requests` | On the media allowlist / Media owner | Shows pending bot-made media requests (ephemeral, paginated) with live Radarr/Sonarr status. Requester attribution is visible only to `MEDIA_OWNER_ID`. |
| `/media channel set <channel>` | `manage_settings` / Media owner | Sets this server's media broadcast channel for requests, issue reports, and download notifications. |
| `/media channel clear` | `manage_settings` / Media owner | Clears this server's media broadcast channel (download notices fall back to the request channel). |
| `/media channel show` | Anyone | Shows this server's configured media broadcast channel. |
| `/report_issue <title> <issue>` | On the media allowlist | Flags a problem with something already in the library (wrong audio language, a bad rip, missing subtitles). Logged to the media log channel; links back to the original requester when the title matches a past request. |
| `/store list` | Anyone | Shows what's for sale, with price, stock, description, and active effect summary. |
| `/store buy <item> [quantity]` | Anyone | Buys an item with cash (auto-applies single-unit `auto_use` effects when configured). Cannot overdraft; blocked once stock runs out. |
| `/store use <item>` | Anyone | Activates an owned item with an effect (`grant_role`, `remove_role`, or `announce`), consuming one unit from inventory. |
| `/store additem <name> <price> [description] [stock] [effect] [role] [message] [auto_use]` | `manage_settings` | Adds a new store item, optionally attaching a role or channel announcement effect. |
| `/store edititem <name> [price] [description] [stock] [unlimited_stock] [enabled] [effect] [role] [message] [auto_use]` | `manage_settings` | Changes any field or effect on an existing item. |
| `/store removeitem <name>` | `manage_settings` | Takes an item off sale. Disables rather than deletes — members who already own it keep it and can still use it. |
| `/inventory [member]` | Anyone | Shows what a member has bought from the store. Defaults to you. |

Members cannot voluntarily go negative. Balance floors exist so **fines** and administrative
removals can collect into debt; they are not an overdraft members may draw on themselves.

### Activities

Activities do nothing until an administrator configures them — a fresh server has no accidental
economy. Every number is per-guild and adjustable at any time: cooldown, success chance, reward
range, and fine range.

```
/activity set activity:work cooldown:1h success_chance:75% reward_min:100 reward_max:400 fine_min:50 fine_max:150
```

Success chance accepts `75`, `75%`, or `0.75`. A failed attempt is fined using the tested
cash-then-bank floor logic in `domain/fines.py`, and the response reports what was actually
collected versus what could not be — a member already at their floor pays less than the fine
demanded, and the message says so rather than quietly differing.

`/steal` is the only activity that moves existing currency rather than creating it. It is capped at
the target's cash, and a target already in debt has nothing takeable — stealing cannot push someone
further below a floor they did not choose.

Randomness is injected rather than generated inside the resolution logic, so every branch, boundary
and rounding rule is tested deterministically. Rolls use `random.SystemRandom`.

Missed income windows do not accumulate — a member three days late on a 12-hour income
collects one payout, not six, and the next window starts from the moment they collect.
Losing a role clears its cooldown, so regaining it grants immediate eligibility.

### The Hungry Games

An elimination game paced over real time. An administrator opens signups, members join as
tributes, and once signups close the bot posts a round every few seconds until one tribute is
left standing and takes the pot.

```
/hungrygames start entry_fee:250 signup:5m seed:5000 min_players:4
```

The pot is the admin seed plus every entry fee. **A seed creates currency** and is audited as
`currency_created`, exactly like `/economy add`; entry fees only redistribute. Cancelling — or
failing to reach `min_players` — refunds every fee.

Game state lives in the database rather than in memory, so restarting the bot mid-game resumes
it instead of stranding everyone's entry fees. A partial unique index enforces one active game
per guild, so two people starting at the same instant cannot both succeed.

Two rules keep a game finite and non-degenerate: at least one elimination whenever two or more
tributes remain, so an unlucky run cannot continue forever; and never more than `alive - 1`, so
the arena always ends with a winner rather than empty.

**A game needs at least three tributes.** Two is a coin flip with narration attached. Player
count fixes the length exactly — five tributes is always three rounds, twenty is always seven —
so the round gap is what controls how long a game actually takes.

#### Styles

The organizer picks one at start; the server sets the default with `/gameconfig set`.

| Style | What eliminations mean |
|---|---|
| `standard` | Nothing. Narration and the pot, no obligations afterwards. **Shipped default.** |
| `random_tasks` | A forfeit drawn from the event files, different every time. |
| `organizer_defined` | Three outcomes the organizer types into a modal at start. Shown in the signup embed, so nobody enters without reading the terms. |

#### Numbering and statistics

Games are numbered per server, sequentially, **and only when they finish**. A cancelled game
keeps its ledger trail — the entry fees really did move and really were refunded — but never
takes a number and never reaches a leaderboard. Numbering at completion rather than at start is
what keeps the sequence contiguous.

Every kill, arena death and survival is written to `game_events`. Statistics are queries over
that table rather than running totals, which means a new statistic later needs no migration and
is computed over games that already happened instead of starting from zero.

`/leaderboard` covers wins, kills, times killed, arena deaths, games played, win rate, total
winnings, average finish and best kill streak in a single game. Win rate requires at least three
games played, or somebody who played once and won would sit permanently at 100%.

#### Battle cards

Each round with an elimination posts a generated image: the killer and their victim side by side
with crossed swords, or a lone portrait for whoever the arena took. The eliminated face is
greyscaled and dimmed, so the outcome reads without reading.

The card is **drawn in code rather than composited onto a template**, because servers can rename
the game — a name baked into an image asset would have every server's card announcing the same
thing. Drawing it means the card says theirs.

Nothing touches disk. Cards render to memory and upload directly, which is what lets the systemd
unit keep `ProtectSystem=strict` with no `ReadWritePaths=` exception.

`/gameconfig set battle_cards:` switches between `off`, one card per `round`, and one per `kill`.
**Turning them off is a slash command, never a deploy** — the point of shipping this separately
was being able to back out of it in seconds.

Cost is recorded per game: cards drawn, milliseconds spent, bytes uploaded. Logs answer "was that
round slow"; the counters on the game row answer "what has this cost me over a month", which is
the question that decides whether it stays. Rendering is capped at three pairs per card and runs
in a worker thread so a slow draw cannot stall the game loop, and any failure posts the round
without a picture rather than dropping it.

#### Spoilers

Roughly one round in ten posts with its names hidden behind Discord spoiler bars, so it has to be
clicked to be read. The chance is per-guild (`/gameconfig set spoiler_percent:`). It is
deliberately occasional: an always-spoilered game is a chore, a rare one is a surprise.

A hidden round's card is sent as a standalone spoilered attachment rather than inside the embed —
an image pulled into an embed renders immediately and the spoiler would be lost.

#### Renaming

`/gameconfig set name:"Crimson Fields"` changes every displayed name — embed titles, recaps,
leaderboard headers. **It does not change the command.** Discord command names are global to the
bot, so `/hungrygames` is what everyone types on every server regardless of what their game is
called.

`/hungrygames join` and `status` are open to everyone; `start` and `cancel` check authority in
code. The group deliberately does **not** declare `default_member_permissions` — Discord honours
that only on top-level commands and subcommands inherit it, so gating the group would have
hidden `join` from the members who need it.

### Media requests

`/request_movie` and `/request_tv` (both guild-only) search Radarr/Sonarr's own `lookup`
endpoints — the same search those apps use internally — so no separate IMDb/TVDB API key is needed.
Results show a poster, title(year), an IMDb link built from the `imdbId` the lookup already returns,
and live status (`Not in library`, `In library`, `Searching`, `Queued for download`, `Downloading`
with progress/ETA, `Downloaded, waiting to import`, `Stalled`, `Not released yet`, `In Radarr/Sonarr (not monitored)`,
`Not found yet`, or `Status unavailable`), with request buttons enabled only for titles not yet in
the library. Picking one immediately confirms the request, adds it to Radarr/Sonarr using whichever
quality profile and root folder is configured (`RADARR_QUALITY_PROFILE_ID`/`RADARR_ROOT_FOLDER`, and
the Sonarr equivalents — or the first one returned when unset), and edits the ephemeral response
with a short post-request search follow-up.

TV requests always add the **whole series**: every season monitored, every missing episode
searched. There is no per-season picker.

**Tracking pending requests.** `/media requests` is an ephemeral, paginated view available to
everyone on the media allowlist and `MEDIA_OWNER_ID`. It is strictly scoped to pending requests
created through the bot (never unrelated items sitting in Radarr/Sonarr) and shows live status for
each item. Non-owner allowlisted users see request status with no requester mention, name, or ID;
only `MEDIA_OWNER_ID` sees who requested each title.

**Private libraries stay invisible.** `RADARR_HIDDEN_ROOT_FOLDERS` and
`SONARR_HIDDEN_ROOT_FOLDERS` (comma-separated root folder paths, e.g.
`/opt/plextnas/Movies_Private`) are excluded from search results, `/media requests`, HTTP 400
re-checks, and poller notifications — `domain.media.filter_hidden_root_folders` and
`record_is_in_hidden_folder` check both `path` and `rootFolderPath` with segment-boundary matching
(so `/opt/plextnas/Movies_Private2` is not confused with `/opt/plextnas/Movies_Private`). For any
title already in the library, if hidden folders are configured and neither `path` nor
`rootFolderPath` is present (or Radarr/Sonarr cannot be reached to verify the folder), the bot
fails closed and omits the title rather than leaking whether it exists. Leaving these unset
searches every configured library.

Access is gated by a single global allowlist (`media_allowlist` — no `guild_id` column), because
one Radarr/Sonarr pair serves every server the bot is in. Only `MEDIA_OWNER_ID` can change who is
on it, via `/media allow` and `/media revoke` — deliberately **not** `BOT_OWNER_IDS`, so economy
support access can never silently double as media-request gatekeeping.

A background loop checks Radarr/Sonarr once a day for anything still pending and, the moment a
title has a file (movie) or every monitored episode does (series), posts a completion notice — to
the server's configured media broadcast channel (`/media channel set`), or back in the channel the
request was made in when none is set — not a DM, so the requester does not have to remember which
show they asked for weeks ago.

**Per-server media channel & global logging.** Holders of `manage_settings` (or the server owner /
`MEDIA_OWNER_ID`) can set a
dedicated per-server channel with `/media channel set <channel>` (also shown in `/settings`). When
set, request confirmations, `/report_issue` alerts, and download completion notices all post there.
When `MEDIA_LOG_CHANNEL_ID` is also set in `bot.env`, every `/request_movie`, `/request_tv`, and
`/report_issue` posts to that global log channel as well (automatically deduplicated if both point
to the same channel). Leaving either unset does not break requests or reports.

**`/report_issue <title> <issue>`** lets anyone on the media allowlist flag a problem with something already in the library — wrong-language audio, a bad rip, missing subtitles — separate from requesting something new. It is free text on both fields rather than a picker, since most of the library predates this bot and was never requested through it; if the title matches a past request, the log message credits the original requester.

### Story archive

`/archive status|list|server|channel` exports channels and threads to local UTF-8 JSON, readable
Markdown transcripts (supporting optional consecutive-turn merging, OOC filtering, and
Tupperbox/PluralKit webhook speaker separation), SSRF-hardened & 100 MB-capped Discord CDN media
downloads, `manifest.json`, and a top-level `README.md` table of contents.

- **`ARCHIVE_OWNER_ID`** — the only Discord user ID permitted to run `/archive` commands. Deliberately separate from `BOT_OWNER_IDS` and `MEDIA_OWNER_ID`; when unset, all `/archive` commands fail closed and refuse everyone. Replies, defers, edits, and followups use ephemeral responses (falling back to an owner DM only if a long archive outlives Discord's 15-minute interaction token).
- **`ARCHIVE_OUTPUT_DIR`** — root directory for exported archives (default `/var/lib/shadow-bot/archives`). Setting a path outside `/var/lib/shadow-bot` also requires adding `ReadWritePaths=<dir>` to `deploy/shadow-bot.service` because of `ProtectSystem=strict`.
- **`ENABLE_MESSAGE_CONTENT_INTENT=true`** — required (along with enabling **Message Content Intent** in the Discord Developer Portal) to read and export message text.
- **`StateDirectory=shadow-bot`** — configured in `deploy/shadow-bot.service` (`StateDirectoryMode=0750`) so `/var/lib/shadow-bot/archives` stays writable while keeping `ProtectSystem=strict`.

### Store and inventory

**Adding an item** is one command:

```
/store additem name:"VIP Flex" price:500 description:"Bragging rights, cosmetic only." stock:10
```

`name` must be unique per guild (case-insensitive). `price` is whole currency. `description` is optional, shown under the item in `/store list`, and renders Discord markdown since it's placed directly in an embed field. `stock` is optional and means unlimited when left unset — set it for anything genuinely limited. `/store edititem <name> [price] [description] [stock] [unlimited_stock] [enabled]` changes any of those later; leaving a field unset keeps its current value. Both commands autocomplete `name` against the guild's existing items.

v1 *behavior* is deliberately cosmetic/inventory-only — a purchase moves cash and adds a row to a member's inventory, and nothing else happens automatically. Buying locks the buyer's account and the item row (in that order, always), so two members racing for the last unit of a limited item cannot both succeed. `/store removeitem` disables an item rather than deleting it — `/inventory` needs to keep reading correctly for whoever already owns it, and a hard delete would cascade their rows away.

**Future-proofed for items with real effects.** Every `store_items` row already carries `effect_type` (a free-text tag, always `"none"` today) and `effect_data` (a JSON blob, always `{}` today). Nothing reads or writes anything but those defaults right now — no command exposes them — but the columns exist so that a later "this item grants a role" / "unlocks an activity" / "affects a game" milestone is a dispatcher and a taxonomy to design, not a migration and a backfill to run first. `db.store.create_item` already accepts `effect_type`/`effect_data` keyword arguments for whenever a command starts passing them. The ledger and audit trail this reuses (`store_purchase` entries) already support recording whatever that effect turns out to be, too.

### Narration

Every activity and game line is read from `src/shadow_bot/data/narration/default.txt` rather than
hardcoded:

```
[work.success]
{user} pulled a double at the diner and made {amount}.
{user} sold hand-drawn portraits outside the station and earned {amount}.
```

One line per entry under a `[category.outcome]` header. Blank lines and `#` comments are ignored.
**Nothing needs quoting or escaping** — apostrophes and quotation marks are written normally,
which is the entire reason this is not TOML or JSON.

| Placeholder | Meaning |
|---|---|
| `{user}` | the member acting |
| `{amount}` | formatted money |
| `{target}` | the other member |
| `{currency}` | plural currency name |
| `{tribute}` | a games participant |
| `{killer}` | who made the kill (same as `{tribute}` in a kill line) |
| `{game}` | this server's name for the game |
| `{victim}` | who they eliminated |
| `{winner}` | the surviving tribute |
| `{pot}` | the prize pot |

Within a single game, lines are drawn **without replacement** — a line will not appear again
until its section is exhausted, and when the pool wraps it never lands on the line that just
fired. Independent random draws repeat far more than people expect: a five-player game runs three
rounds against five kill lines, and plain random selection produced two identical lines in
adjacent events during testing. It reads as a bug even though each draw was fair.

Substitution is a plain regex, **not** `str.format`. A line containing `{user.__class__.__mro__}`
renders literally instead of reaching into the object — which matters because narration is meant
to become editable from Discord. Unknown placeholders are left visible, so a typo like `{amout}`
appears in the message rather than silently vanishing.

The file ships as package data (`[tool.setuptools.package-data]`). Without that entry it would be
missing from the installed package and every line would fall back to plain wording.

#### Forfeits

Three sections attach a **social consequence** to how a tribute left the arena, posted under the
round line as `↳ *forfeit*`:

| Section | When |
|---|---|
| `hungrygames.forfeit_death` | eliminated by the arena |
| `hungrygames.forfeit_kill` | eliminated by another tribute — `{victim}` owes `{tribute}` |
| `hungrygames.reward_winner` | what the winner gets to impose |

The bot posts these and does not enforce them. That keeps the whole feature editable per guild
with no extra schema, and it composes with the currency payout rather than replacing it.

### Permissions and who sees which commands

Economy administration uses explicit **delegated role capabilities** (`ECONOMY_SPEC.md`) instead of Discord's general Administrator permission:

* **Root authority:** The **server owner** always has unlimited access to every capability and cannot be locked out. Application owners (`BOT_OWNER_IDS`) also retain emergency cross-guild support access.
* **Delegation:** Grant capabilities to Discord roles with `/permissions grant <role> <capability> [per_action_limit] [daily_limit]`. Multiple roles held by the same member combine using the most permissive limit on each axis independently (unlimited beats finite).
* **Numeric limits & auditing:** `create_currency` (covering `/economy add` and `/hungrygames start seed:...`) and `remove_currency` (`/economy remove`) enforce optional per-action and local-calendar-day caps in the server's timezone with PostgreSQL row locks (`SELECT ... FOR UPDATE`). Over-limit attempts are rejected and written to `audit_events` (`succeeded = false`).
* **Command visibility:** Slash commands do **not** declare `default_member_permissions = Administrator`, so delegated non-admin roles can see and run the commands they have been granted without extra Discord Integration overrides. Every administrative command checks the exact required capability in code and replies ephemerally if the caller lacks it. Server owners can still narrow slash command visibility per role in Server Settings → Integrations if desired.

**If members cannot see commands they should**, check `@everyone` has **Use Application Commands** in Server Settings → Roles, and that no channel overwrite denies it. That permission is enforced by Discord before any of this applies.

## 1. Create the Discord application

At <https://discord.com/developers/applications>:

1. **New Application** → name it `Shadow Bot` → accept the developer terms → **Create**.
2. **General Information** → copy the **Application ID**. This is not a secret;
   it goes in your install link.
3. **Bot** → **Reset Token** → copy the token somewhere safe.
   This *is* a secret. It never goes in this repository, in Discord, or in a chat.
4. **Bot** → **Privileged Gateway Intents** → enable **Server Members Intent**.
   **Message Content Intent** is optional for economy and games, but required if you use
   `/archive`, full-text `/logging` message capture, or ticket transcript message bodies.
   Enable it in the Developer Portal before setting `ENABLE_MESSAGE_CONTENT_INTENT=true`
   in `bot.env` (unused privileged intents complicate verification at 100 servers).
5. **Bot** → turn **Public Bot** off while this is private.

### Install link

This is the live link for application `1505387163376947340` (Shadow):

```
https://discord.com/oauth2/authorize?client_id=1505387163376947340&permissions=8&integration_type=0&scope=bot+applications.commands
```

Before using it, confirm on the **Bot** tab that **Requires OAuth2 Code Grant is
OFF**. When it is on, authorizing returns a temporary code to a redirect URI
instead of adding the bot, and since this project runs no web server the bot
silently never joins.

- `permissions=8` is Administrator. Acceptable for private servers you control.
  To tighten later, `permissions=277025508416` grants exactly what the economy
  spec needs: View Channels, Send Messages, Send in Threads, Embed Links,
  Attach Files, Read History, Add Reactions, Use External Emojis.
- `integration_type=0` installs to a server rather than to a user account.
- Both `bot` and `applications.commands` scopes are required. Without the
  second, slash commands never register and `/ping` will not appear.

Open the link, pick your private test server, authorize.

### Collect your IDs

In Discord: **User Settings → Advanced → Developer Mode** on. Then right-click
yourself → **Copy User ID**, and right-click the server → **Copy Server ID**.

---

## 2. Prepare PostgreSQL

From the PostgreSQL container, as a database administrator:

```sql
CREATE ROLE shadow_bot LOGIN;
\password shadow_bot
CREATE DATABASE shadow_bot OWNER shadow_bot;
```

`\password` prompts interactively, which keeps the password out of shell history.

Then, because PostgreSQL lives in a different container:

- Bind PostgreSQL to its private LAN address (`listen_addresses` in `postgresql.conf`).
- Add a `pg_hba.conf` line permitting only the bot container's IP for the
  `shadow_bot` user, using `scram-sha-256`.
- Allow TCP 5432 from the bot container only.
- Never expose 5432 to the internet.

Config file paths vary by Ubuntu and PostgreSQL version; `SHOW config_file;`
inside `psql` will tell you where they are.

Verify from the *bot* container before going further:

```bash
psql "postgresql://shadow_bot@192.168.1.20:5432/shadow_bot" -c "SELECT 1;"
```

If that fails, fix it now — every later step depends on it.

---

## 3. Deploy the project

Copy the repository to a staging path on the Debian container (WinSCP, `scp`,
or `git clone`), then:

```bash
sudo apt update
sudo apt install -y python3 python3-venv
sudo adduser --system --group --home /opt/shadow-bot shadowbot
sudo cp -a /tmp/shadow-bot/. /opt/shadow-bot/
sudo chown -R shadowbot:shadowbot /opt/shadow-bot
sudo -u shadowbot python3 -m venv /opt/shadow-bot/.venv
sudo -u shadowbot /opt/shadow-bot/.venv/bin/pip install /opt/shadow-bot
```

---

## 4. Create the protected configuration

```bash
sudo install -d -m 750 -o root -g shadowbot /etc/shadow-bot
sudo cp /opt/shadow-bot/.env.example /etc/shadow-bot/bot.env
sudo chown root:shadowbot /etc/shadow-bot/bot.env
sudo chmod 640 /etc/shadow-bot/bot.env
sudo nano /etc/shadow-bot/bot.env
```

Root owns it, the service account can only read it. Fill in `DISCORD_TOKEN`,
`DATABASE_URL`, `BOT_OWNER_IDS`, and `TEST_GUILD_ID`; `.env.example` documents
each one.

URL-encode reserved characters in the database password: `@` → `%40`, `#` → `%23`,
`/` → `%2F`.

---

## 5. Create the database tables

```bash
cd /opt/shadow-bot
sudo -u shadowbot bash -c \
  'set -a; source /etc/shadow-bot/bot.env; set +a; .venv/bin/alembic upgrade head'
```

Alembic records the schema version, so future milestones ship migrations rather
than asking you to rebuild the database.

---

## 6. Install and start the service

```bash
sudo cp /opt/shadow-bot/deploy/shadow-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now shadow-bot
sudo systemctl status shadow-bot
sudo journalctl -u shadow-bot -f
```

A healthy startup logs one `Loaded extension ...` line per cog, then
`Synced N command(s)`, then `Ready as Shadow Bot`. Run `/ping` in the test server
— it should report Discord and PostgreSQL both connected.

### If it does not start

| Log line | Cause |
|---|---|
| `PrivilegedIntentsRequired` | An intent is `true` in `bot.env` but off in the Developer Portal. |
| `ConfigurationError: Required environment variable ...` | `bot.env` is missing a value, or systemd cannot read it. |
| `DATABASE_URL must start with postgresql+psycopg://` | The URL is using a sync driver prefix. |
| Connection refused / timeout on 5432 | `pg_hba.conf`, `listen_addresses`, or the firewall. Retest with `psql`. |
| Slash commands never appear | `applications.commands` was missing from the install link — re-invite. |

---

## Updating

1. `sudo systemctl stop shadow-bot`
2. Copy the new files over `/opt/shadow-bot`
3. If the release changed `deploy/shadow-bot.service`, copy it to `/etc/systemd/system/` and run `sudo systemctl daemon-reload`
4. `sudo -u shadowbot /opt/shadow-bot/.venv/bin/pip install --upgrade /opt/shadow-bot`
5. `alembic upgrade head` with the environment loaded (section 5)
6. `sudo systemctl start shadow-bot` and check the logs

v0.21.0 requires no database migration, but updates `deploy/shadow-bot.service` to add
`StateDirectory=shadow-bot` (`StateDirectoryMode=0750`) for `/var/lib/shadow-bot/archives` under
`ProtectSystem=strict` — copy the unit file and run `sudo systemctl daemon-reload` before starting.
If you set `ARCHIVE_OUTPUT_DIR` to a path outside `/var/lib/shadow-bot`, also add
`ReadWritePaths=<dir>` to `deploy/shadow-bot.service` because of `ProtectSystem=strict`.
v0.7.0 adds `0005` (battle cards) and a new dependency, **Pillow** — `pip install --upgrade`
is therefore not optional either. v0.6.0 added **two** migrations: `0003` repairs CHECK constraint names created by `0001` and
`0002` (catalog-only, no table rewrite), and `0004` is the games expansion. Run both with a
single `alembic upgrade head`.

Step 5 is **not optional when a release adds a migration.** Copying files alone leaves the code
expecting tables that do not exist, and the failure surfaces later as a command error rather than
at startup. `alembic current` shows the deployed revision; `alembic heads` shows what the code
expects. If they differ, run the upgrade.

If commands look missing afterwards, **restart the Discord client** (Ctrl+R) before debugging the
bot — Discord caches the command list on the client side.

---

## Local development

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

`tests/test_extensions.py` imports every cog listed in `EXTENSIONS` in `src/shadow_bot/bot.py`.
Add a cog, add it to that tuple — otherwise the suite fails, which is deliberate. A broken cog
import is invisible to unit tests but fatal at startup, and that has already happened once here.

### Database integration tests

`tests/test_economy_db.py` runs against a real PostgreSQL instance and is **skipped unless
`TEST_DATABASE_URL` is set**. The variable is deliberately not `DATABASE_URL`, so running the
suite on the bot host can never point these at live data — they truncate tables.

```bash
TEST_DATABASE_URL=postgresql+psycopg://shadow_bot:pw@127.0.0.1:5432/shadow_bot \
    .venv/bin/python -m pytest tests/test_economy_db.py
```

These exist because row locking cannot be verified with mocks. The bug they guard against —
two concurrent transfers reading the same balance, the second overwriting the first, currency
appearing from nowhere — only reproduces when real transactions contend for real rows. Removing
`with_for_update()` makes `test_concurrent_payments_cannot_create_money` fail immediately, which
is how you know it is doing its job.

## Security notes

- `.env` and the production `bot.env` are never committed.
- The bot token, PostgreSQL password, and future ARR API keys never get pasted
  into Discord — a leaked token is full control of the bot account.
- PostgreSQL, Radarr, Sonarr, and Plex stay on the private network.
- If the token is ever exposed, **Reset Token** in the portal immediately; the
  old one dies at once.
