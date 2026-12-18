# Availability Bot 3.0

A Discord bot for managing team availability, game scheduling/confirmation, and EUSL fixtures/results.

Built with `discord.py` and slash commands.

## Features

- **Availability polls**: collect weekly/day availability and post overviews.
- **Game scheduling**: create confirmation polls, track reactions, confirm games, and send reminders/announcements.
- **Self-updating day reminders**: one batched message per day that edits when games are added, changed, or cancelled, then removes itself at midnight CET.
- **DayCal dashboard**: auto-updating day-by-day schedule/availability view.
- **EUSL season sync**: show upcoming fixtures and recent results from `euslservices.com`.
- **Fun/admin utilities**: random pinned message lookup, cog reload, command sync helpers.

## Commands

### Scheduling
- `/availability [event] [name] [date]` - Check availability for an event/day.
- `/availability_week [ping]` - Post availability check for the current week.
- `/availability_next_week [ping]` - Post availability check for next week.
- `/game_schedule [event] [team] [date] [time]` - Create a game confirmation poll.
- `/game_add [event] [team] [date]` - Add an already-confirmed game (no poll).
- `/edit_event [event_id]` - Edit an event (date/time/team/name/players). Day reminders update in place.
- `/confirm_game [game_id]` - Finalize a game and show the day overview.

### Viewing & management
- `/daycal [day]` - Show events/availability for a specific day.
- `/show_week` / `/show_next_week` - Show week availability overviews.
- `/events_list` - List active events with IDs.
- `/daycal_start` / `/daycal_stop` - Manage the auto-updating DayCal dashboard.
- `/clear [id]` - Delete a specific event.
- `/clear_all` - Delete all scheduling data.

### Season (EUSL)
- `/fixtures` - Show upcoming fixtures and recent results (synced automatically).
- `/results` - Show recent results.
- `/fixture_schedule [fixture]` - Start a confirmation poll from a real EUSL fixture.
- `/fixtures_post [channel]` - Post an auto-updating fixtures dashboard.
- `/fixtures_sync` - Refresh the fixtures dashboard.
- `/fixtures_stop` - Stop auto-updating the fixtures dashboard.

### Fun / admin
- `/random_pin` - Show a random pinned message from configured channels.
- `/pin_channel add|remove|list|clear` - Manage channels used by `/random_pin`.
- `/config [key] [value]` - View/update bot settings (token hidden; Manage Server/owner only).
- `/reload [cog]` - Reload a cog.
- `/sync_commands` - Manually sync slash commands.
- `/help` - Show command list.

## Requirements

- Python 3.10+ (recommended)
- A Discord bot token
- Discord bot permissions to read/send messages, add reactions, read message history, and manage messages (for pin features where used)
- Discord Developer Portal intents enabled for this bot: **Message Content Intent** and **Server Members Intent** (the bot enables them in `main.py`)

## Setup

1. **Clone the repo**
   ```bash
   git clone <your-repo-url>
   cd "Availability-Bot-3.0"
   ```

2. **Create a virtual environment (optional but recommended)**
   ```bash
   python -m venv .venv
   source .venv/bin/activate
   ```

3. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables**

   Copy the example file and fill it in:
   ```bash
   cp .env.example .env
   ```

   `.env` values:
   ```env
   TOKEN=your_discord_bot_token
   PIN_CHANNEL_IDS=                         # optional legacy fallback (comma-separated channel IDs)
   EUSL_TEAM_SLUG=jersey-hockey-team          # EUSL team slug for fixtures/results
   PING_ROLE_ID=                              # optional role ID to ping for scheduling posts/reminders
   REMINDER_CHANNEL_ID=                       # optional global fallback channel for day reminders
   RENEWAL_REMINDER_USER_ID=                  # optional: enables personal renewal reminders
   RENEWAL_REMINDER_DASHBOARD_URL=https://bot-hosting.net/panel
   ```

   Notes:
   - `TOKEN` is required.
   - `PIN_CHANNEL_IDS` is optional; pin channels can also be configured via `/pin_channel ...`.
   - `EUSL_TEAM_SLUG` controls which EUSL team to sync.
   - `PING_ROLE_ID` is optional. If unset, the bot still works but won’t role-ping.
   - `REMINDER_CHANNEL_ID` is optional; if unset, day reminders go to the channel where each game was created. Changes apply to future reminders; today's existing message stays put until it expires.
   - Renewal reminder is disabled unless `RENEWAL_REMINDER_USER_ID` is set (personal/optional feature).
   - You can also view/update supported settings in Discord with `/config` (Manage Server/bot owner only). The token is hidden and cannot be edited via Discord.

5. **Run the bot**
   ```bash
   python main.py
   ```

On startup, the bot loads cogs from `cogs/` and syncs slash commands when command definitions change.

## Token safety

- **Do not commit your bot token** to git.
- Keep secrets in `.env` locally or in your host's environment variable/secret settings.
- If a token is ever exposed, **reset/regenerate it in the Discord Developer Portal** and replace it everywhere the bot runs.
- If the exposed token was committed/pushed before, rotating it is the critical step. Removing it from the latest commit does not remove it from git history; use a clean-history/fresh public copy if you need the old history to be safe to publish.

## Runtime data files

The bot stores runtime state in JSON files (availability, confirmations, DayCal config, fixtures dashboard config, day reminders, reminder-channel settings, renewal reminders, etc.). These are intentionally ignored by git so deployments do not overwrite live server data.

If you deploy via GitHub (e.g. BotHosting), make sure your host uses a persistent directory/volume for these files. If the host wipes the app directory on every deploy, you’ll need a persistent data location or a host-side file-preserve setting.

## Project structure

```text
.
├── main.py              # Bot entry point / cog loading / command sync
├── cogs/
│   ├── scheduling.py    # Availability, scheduling, confirmations, DayCal
│   ├── season.py        # EUSL fixtures/results sync
│   ├── fun.py           # Random pin + pin channel config
│   ├── general.py       # Help/admin commands
│   └── renewal_reminder.py
├── requirements.txt
├── .env.example
└── .bothostingignore
```

## Development notes

- After changing commands/cogs, you can use `/reload <cog>` or `/sync_commands` in Discord.
- Use `/config` to inspect/update supported non-secret settings without editing files manually.
- The bot stores state in local JSON files in the working directory by default.
