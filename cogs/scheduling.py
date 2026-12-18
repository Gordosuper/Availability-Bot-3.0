import discord
import asyncio
from discord.ext import commands, tasks
from discord import app_commands
import json
import os
import re
import uuid
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo

# Constants
CET = ZoneInfo("Europe/Paris")
AVAILABILITY_FILE = "availability.json"
CONFIRMING_FILE = "confirming.json"
DAYCAL_CONFIG_FILE = "daycal_config.json"
DAY_REMINDERS_FILE = "day_reminders.json"
ROLE_ID = os.getenv("PING_ROLE_ID")  # Optional: role ID to ping for scheduling posts
# Message IDs recorded on events. Shared IDs (e.g. one weekly ping) are only
# deleted once nothing else references them. Day reminders are managed by the
# dedicated day_reminders registry so they can outlive individual games.
TRACKED_MESSAGE_KEYS = (
    "message_id", "ping_message_id", "reminder_message_id",
    "announcement_message_ids",
)

class Scheduling(commands.Cog):
    """
    Main Cog for handling event scheduling, game confirmations, and the DayCal dashboard.
    """

    def _ping_text(self, content: str = "") -> str:
        """Prefix content with the configured role mention, if any."""
        mention = (self.role_mention or "").strip()
        content = (content or "").strip()
        if mention and content:
            return f"{mention} {content}"
        return mention or content

    async def _post_ping(self, channel, content: str, enabled: bool = True):
        """Post an optional role-ping message, returning it (or None)."""
        if not enabled:
            return None
        text = self._ping_text(content)
        if not text:
            return None
        return await channel.send(text)
    def __init__(self, bot):
        self.bot = bot
        self.availability = {}
        self.confirming = {}
        self.daycal_config = {}
        self.day_reminders = {}
        self.set_env_reminder_channel(os.getenv("REMINDER_CHANNEL_ID"))
        role_id = str(ROLE_ID).strip() if ROLE_ID else ""
        self.role_mention = f"<@&{role_id}>" if role_id.isdigit() else ""

        # Rate limit handling
        self.dashboard_dirty = False
        self.dashboard_task = None

        # One-time full embed refresh (e.g. after a layout change)
        self._force_refresh_done = False

        # Emoji mappings
        self.emoji_mapping = {
            "🔵": "19:00", "🟠": "20:00", "🔴": "21:00", "⚫": "22:00",
            "❌": "Unavailable"
        }
        self.emoji_mapping_reverse = {v: k for k, v in self.emoji_mapping.items()}
        self.game_emoji_mapping = {
            "🟢": "Available", "🟡": "Not Sure", "🔴": "Not Available"
        }

        # Load data
        self.load_data()
        self.load_confirming()
        self.load_daycal_config()
        self.load_day_reminders()
        self._migrate_legacy_day_reminders()

        # Start tasks
        self.check_reminders.start()
        self.daycal_loop.start()
        self.sync_reactions_loop.start()

    def cog_unload(self):
        self.check_reminders.cancel()
        self.daycal_loop.cancel()
        self.sync_reactions_loop.cancel()

    # =========================
    # DATA MANAGEMENT
    # =========================
    # Load availability data from JSON
    def load_data(self):
        try:
            with open(AVAILABILITY_FILE, "r") as f:
                self.availability = json.load(f)

            # Migration: Ensure all keys in emoji_mapping (like 'Unavailable') exist in loaded data
            data_dirty = False
            for event in self.availability.values():
                if "availability" in event:
                    for time_key in self.emoji_mapping.values():
                        if time_key not in event["availability"]:
                            event["availability"][time_key] = []
                            data_dirty = True
            if data_dirty:
                self.save_data()
        except (FileNotFoundError, json.JSONDecodeError):
            self.availability = {}
            self.save_data()

    # Save availability data and trigger dashboard update
    def save_data(self):
        with open(AVAILABILITY_FILE, "w") as f:
            json.dump(self.availability, f, indent=4)
        if self.bot.is_ready():
            self.request_dashboard_update()

    # Load game confirmation data from JSON
    def load_confirming(self):
        try:
            with open(CONFIRMING_FILE, "r") as f:
                self.confirming = json.load(f)

            # Migration: Ensure all keys in game_emoji_mapping exist in loaded data
            data_dirty = False
            for game in self.confirming.values():
                if "availability" in game:
                    for status in self.game_emoji_mapping.values():
                        if status not in game["availability"]:
                            game["availability"][status] = []
                            data_dirty = True
            if data_dirty:
                self.save_confirming()
        except (FileNotFoundError, json.JSONDecodeError):
            self.confirming = {}
            self.save_confirming()

    # Save game confirmation data and trigger dashboard update
    def save_confirming(self):
        with open(CONFIRMING_FILE, "w") as f:
            json.dump(self.confirming, f, indent=4)
        if self.bot.is_ready():
            self.request_dashboard_update()

    # Load DayCal configuration (message ID, channel ID)
    def load_daycal_config(self):
        try:
            with open(DAYCAL_CONFIG_FILE, "r") as f:
                self.daycal_config = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            self.daycal_config = {"channel_id": None, "message_id": None, "last_date": None}
            self.save_daycal_config()

    def save_daycal_config(self):
        with open(DAYCAL_CONFIG_FILE, "w") as f:
            json.dump(self.daycal_config, f, indent=4)

    # Load the per-day batched reminder messages. Keys are "YYYY-MM-DD:channel_id".
    def load_day_reminders(self):
        try:
            with open(DAY_REMINDERS_FILE, "r") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("expected an object")
            data = {key: entry for key, entry in data.items() if isinstance(entry, dict)}
            for entry in data.values():
                if not isinstance(entry.get("games"), dict):
                    entry["games"] = {}
            self.day_reminders = data
        except (FileNotFoundError, json.JSONDecodeError, ValueError, OSError):
            self.day_reminders = {}
            self.save_day_reminders()

    def save_day_reminders(self):
        with open(DAY_REMINDERS_FILE, "w") as f:
            json.dump(self.day_reminders, f, indent=4)

    # ---------- tracked messages ----------
    def _tracked_message_ids(self, entry, message_key=None):
        ids = set()
        if message_key:
            ids.add(str(message_key))
        for key in TRACKED_MESSAGE_KEYS:
            value = entry.get(key)
            if isinstance(value, list):
                ids.update(str(item) for item in value if item)
            elif value:
                ids.add(str(value))
        return ids

    def _message_reference_counts(self):
        counts = {}
        for entry in list(self.availability.values()) + list(self.confirming.values()):
            for message_id in self._tracked_message_ids(entry):
                counts[message_id] = counts.get(message_id, 0) + 1
        return counts

    def _record_announcement(self, entry, message):
        if message is None:
            return
        ids = entry.setdefault("announcement_message_ids", [])
        if not isinstance(ids, list):
            ids = [ids]
        ids.append(message.id)
        entry["announcement_message_ids"] = ids

    # ---------- day reminders ----------
    def _day_reminder_key(self, day, channel_id):
        return f"{day.isoformat()}:{channel_id}"

    def _game_start_datetime(self, game):
        """Return the game's start as an aware CET datetime, if fully specified."""
        day = self._stored_event_date(game)
        time_str = game.get("time")
        if not day or not time_str:
            return None
        try:
            game_time = datetime.strptime(time_str, "%H:%M").time()
        except (TypeError, ValueError):
            return None
        return datetime.combine(day, game_time).replace(tzinfo=CET)

    def _snapshot_from_game(self, game):
        """Store what the reminder shows so it survives game cleanup/cancellation."""
        start = self._game_start_datetime(game)
        if start is None:
            return None
        return {
            "event": game.get("event", "Game"),
            "team": game.get("team", "Unknown"),
            "timestamp": int(start.timestamp()),
            "cancelled": False,
        }

    def _game_guild_id(self, game):
        stored_guild_id = game.get("guild_id")
        if stored_guild_id:
            try:
                return int(stored_guild_id)
            except (TypeError, ValueError):
                pass
        channel_id = game.get("channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        guild = getattr(channel, "guild", None)
        return guild.id if guild else None

    def set_env_reminder_channel(self, value):
        """Set the bot-wide fallback channel used by /config and startup."""
        raw = str(value).strip() if value else ""
        self.env_reminder_channel_id = int(raw) if raw.isdigit() else None

    def _resolve_reminder_channel(self, game, guild_id=None):
        """Prefer REMINDER_CHANNEL_ID, then the game's own channel."""
        fallback_id = game.get("channel_id")
        env_id = getattr(self, "env_reminder_channel_id", None)
        for channel_id in (env_id, fallback_id):
            if not channel_id:
                continue
            try:
                channel = self.bot.get_channel(int(channel_id))
            except (TypeError, ValueError):
                continue
            if channel is None:
                continue
            channel_guild = getattr(channel, "guild", None)
            if guild_id and channel_guild and channel_guild.id != guild_id:
                # A single env channel must not receive other servers' reminders.
                continue
            return channel
        return None

    def _migrate_legacy_day_reminders(self):
        """Fold old per-game day_reminder_message_id values into the registry."""
        grouped = {}
        for game_id, game in self.confirming.items():
            message_id = game.get("day_reminder_message_id")
            if not message_id:
                continue
            day = self._stored_event_date(game)
            channel_id = game.get("channel_id")
            if not day or not channel_id:
                continue
            try:
                message_id = int(message_id)
            except (TypeError, ValueError):
                continue
            grouped.setdefault((day.isoformat(), channel_id, message_id), []).append(
                (game_id, game)
            )

        if not grouped:
            return
        for (date_iso, channel_id, message_id), games in grouped.items():
            key = self._day_reminder_key(date.fromisoformat(date_iso), channel_id)
            entry = self.day_reminders.setdefault(key, {
                "date": date_iso,
                "channel_id": channel_id,
                "message_id": message_id,
                "games": {},
            })
            if not entry.get("message_id"):
                entry["message_id"] = message_id
            for game_id, game in games:
                snapshot = self._snapshot_from_game(game)
                if snapshot and game_id not in entry["games"]:
                    entry["games"][game_id] = snapshot
        self.save_day_reminders()

    def _find_day_reminder(self, game_id):
        for key, entry in list(self.day_reminders.items()):
            if game_id in (entry.get("games") or {}):
                return key, entry
        return None, None

    def _build_day_reminder_content(self, entry):
        active = []
        cancelled = []
        for snapshot in (entry.get("games") or {}).values():
            if not isinstance(snapshot, dict):
                continue
            timestamp = snapshot.get("timestamp")
            if timestamp is None:
                continue
            item = (
                int(timestamp),
                snapshot.get("event", "Game"),
                snapshot.get("team", "Unknown"),
            )
            (cancelled if snapshot.get("cancelled") else active).append(item)

        if not active and not cancelled:
            return None
        active.sort()
        cancelled.sort()
        mention = f" {self.role_mention}" if self.role_mention else ""

        if active and not cancelled:
            if len(active) == 1:
                timestamp, event, team = active[0]
                return (
                    f"☀️ **DAY REMINDER:** The **{event} vs {team}** is today at "
                    f"<t:{timestamp}:f>!{mention}"
                )
            lines = "\n".join(
                f"• **{event} vs {team}** at <t:{timestamp}:t>"
                for timestamp, event, team in active
            )
            return f"☀️ **DAY REMINDER:** {len(active)} games today!{mention}\n{lines}"

        lines = [
            f"• **{event} vs {team}** at <t:{timestamp}:t>"
            for timestamp, event, team in active
        ]
        lines.extend(
            f"• ~~**{event} vs {team}** at <t:{timestamp}:t>~~ (cancelled)"
            for timestamp, event, team in cancelled
        )
        if active:
            label = "game" if len(active) == 1 else "games"
            header = f"☀️ **DAY REMINDER:** {len(active)} {label} today!{mention}"
        else:
            header = f"☀️ **DAY REMINDER:** All games cancelled{mention}"
        return header + "\n" + "\n".join(lines)

    async def _sync_day_reminder_message(self, key, entry):
        """Send or edit the batched reminder, or remove it when nothing is left."""
        content = self._build_day_reminder_content(entry)
        channel_id = entry.get("channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None

        if content is None:
            if channel and entry.get("message_id"):
                try:
                    message = await channel.fetch_message(int(entry["message_id"]))
                    await message.delete()
                except (discord.NotFound, ValueError):
                    pass
                except (discord.Forbidden, discord.HTTPException) as e:
                    print(f"⚠️ Could not delete day reminder {entry['message_id']}: {e}")
            self.day_reminders.pop(key, None)
            self.save_day_reminders()
            return True

        if channel is None:
            return False

        message_id = entry.get("message_id")
        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
                # Edits keep the mention visible without pinging the role again.
                await message.edit(
                    content=content,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                self.save_day_reminders()
                return True
            except (discord.NotFound, ValueError):
                entry["message_id"] = None
            except (discord.Forbidden, discord.HTTPException) as e:
                print(f"⚠️ Could not edit day reminder {message_id}: {e}")
                self.save_day_reminders()
                return False

        try:
            message = await channel.send(content)
        except (discord.Forbidden, discord.HTTPException) as e:
            print(f"⚠️ Could not send day reminder in channel {channel_id}: {e}")
            self.save_day_reminders()
            return False
        entry["message_id"] = message.id
        for game_id in (entry.get("games") or {}):
            game = self.confirming.get(game_id)
            if game is not None:
                game["day_reminder_message_id"] = message.id
        self.save_confirming()
        self.save_day_reminders()
        return True

    async def _ensure_day_reminder(self, game_id, now=None, guild_id=None):
        """Create/update the day-of reminder for a confirmed game happening today."""
        game = self.confirming.get(game_id)
        if not game or not game.get("confirmed"):
            return False
        now = now or datetime.now(CET)
        start = self._game_start_datetime(game)
        snapshot = self._snapshot_from_game(game)
        if start is None or snapshot is None:
            return False
        # Day reminders are a day-of thing, and editing shouldn't ping for a game
        # that has already started or is about to start.
        if start.date() != now.date() or now.hour < 10 or start <= now:
            return False

        if guild_id is None:
            guild_id = self._game_guild_id(game)
        channel = self._resolve_reminder_channel(game, guild_id)
        if channel is None:
            return False

        key = self._day_reminder_key(start.date(), channel.id)
        entry = self.day_reminders.get(key)
        if entry is None:
            entry = {
                "date": start.date().isoformat(),
                "channel_id": channel.id,
                "message_id": None,
                "games": {},
            }
            self.day_reminders[key] = entry

        entry.setdefault("games", {})[game_id] = snapshot
        self.save_day_reminders()
        ok = await self._sync_day_reminder_message(key, entry)
        if ok:
            game["reminded_day_of"] = True
            game["day_reminder_message_id"] = entry.get("message_id")
            self.save_confirming()
        return ok

    async def _refresh_day_reminder_for_game(self, game_id):
        """Push an edited game's new details into its existing day reminder."""
        key, entry = self._find_day_reminder(game_id)
        if entry is None:
            return False
        game = self.confirming.get(game_id)
        if game is not None:
            snapshot = self._snapshot_from_game(game)
            if snapshot:
                snapshot["cancelled"] = entry["games"][game_id].get("cancelled", False)
                entry["games"][game_id] = snapshot
                game["day_reminder_message_id"] = entry.get("message_id")
                self.save_confirming()
        self.save_day_reminders()
        return await self._sync_day_reminder_message(key, entry)

    async def _cancel_game_in_day_reminders(self, game_id, game=None):
        """Keep a cancelled game in the reminder as struck-through text."""
        key, entry = self._find_day_reminder(game_id)
        if entry is None:
            return False
        snapshot = entry["games"].get(game_id)
        if snapshot is None and game is not None:
            snapshot = self._snapshot_from_game(game)
        if snapshot is None:
            snapshot = {"event": "Game", "team": "Unknown", "timestamp": None}
        snapshot["cancelled"] = True
        entry["games"][game_id] = snapshot
        self.save_day_reminders()
        return await self._sync_day_reminder_message(key, entry)

    async def _remove_game_from_day_reminders(self, game_id):
        """Drop a game from its reminder (used when it moves to another day)."""
        key, entry = self._find_day_reminder(game_id)
        if entry is None:
            return False
        entry["games"].pop(game_id, None)
        game = self.confirming.get(game_id)
        if game is not None:
            game["day_reminder_message_id"] = None
            game["reminded_day_of"] = False
            self.save_confirming()
        self.save_day_reminders()
        return await self._sync_day_reminder_message(key, entry)

    async def _cleanup_expired_day_reminders(self, now=None):
        """Delete reminders once the day they cover has passed (midnight CET)."""
        now = now or datetime.now(CET)
        changed_games = False
        changed_reminders = False
        for key, entry in list(self.day_reminders.items()):
            try:
                reminder_day = datetime.strptime(entry["date"], "%Y-%m-%d").date()
            except (KeyError, TypeError, ValueError):
                self.day_reminders.pop(key, None)
                changed_reminders = True
                continue
            if reminder_day >= now.date():
                continue

            channel = self.bot.get_channel(entry.get("channel_id"))
            if channel and entry.get("message_id"):
                try:
                    message = await channel.fetch_message(int(entry["message_id"]))
                    await message.delete()
                except (discord.NotFound, ValueError):
                    pass
                except (discord.Forbidden, discord.HTTPException) as e:
                    print(f"⚠️ Could not delete expired day reminder {entry['message_id']}: {e}")
            for game_id in (entry.get("games") or {}):
                game = self.confirming.get(game_id)
                if game and game.get("day_reminder_message_id") == entry.get("message_id"):
                    game["day_reminder_message_id"] = None
                    game["reminded_day_of"] = False
                    changed_games = True
            self.day_reminders.pop(key, None)
            changed_reminders = True

        if changed_games:
            self.save_confirming()
        if changed_reminders:
            self.save_day_reminders()

    async def _delete_tracked_messages(self, entry, counts, channel_id=None, message_key=None):
        """Delete an event's messages, leaving shared ones until the last use.

        Returns False when a message still needs deleting (e.g. the channel
        isn't in the bot's cache yet), so the caller can keep the event and retry.
        """
        message_ids = self._tracked_message_ids(entry, message_key)
        if not message_ids:
            return True
        if channel_id is None:
            channel_id = entry.get("channel_id")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is None:
            return False

        handled = True
        for message_id in message_ids:
            if counts.get(message_id, 0) > 1:
                counts[message_id] -= 1
                continue
            counts.pop(message_id, None)
            try:
                message = await channel.fetch_message(int(message_id))
                await message.delete()
            except (discord.NotFound, ValueError):
                pass  # Already gone or an invalid ID: nothing left to delete.
            except (discord.Forbidden, discord.HTTPException) as e:
                handled = False
                print(f"⚠️ Could not delete message {message_id}: {e}")
        return handled

    # Debounced dashboard update to prevent rate limits
    def request_dashboard_update(self):
        self.dashboard_dirty = True
        if self.dashboard_task is None or self.dashboard_task.done():
            self.dashboard_task = self.bot.loop.create_task(self.process_dashboard_updates())

    async def process_dashboard_updates(self):
        # Initial buffer to catch rapid consecutive updates (e.g. multiple people reacting at once)
        await asyncio.sleep(3)

        while self.dashboard_dirty:
            self.dashboard_dirty = False
            try:
                await self.update_daycal_dashboard()
            except discord.HTTPException as e:
                if e.status == 429:
                    print("⚠️ Rate limited on DayCal update. Backing off for 10s.")
                    await asyncio.sleep(10)
                    self.dashboard_dirty = True # Retry
                else:
                    print(f"⚠️ Error updating DayCal: {e}")
            except Exception as e:
                print(f"⚠️ Unexpected error updating DayCal: {e}")

            # If dirty was set again while we were updating, wait a bit before next loop
            if self.dashboard_dirty:
                await asyncio.sleep(2)

    # =========================
    # HELPERS
    # =========================
    # flexible date parser handling "today", "tomorrow", "DD", "DD-MM"
    def parse_date_input(self, date_str):
        if not date_str:
            return None

        now = datetime.now(CET)
        today = now.date()
        date_str = date_str.lower().strip()

        if date_str in ["today", "hoy"]:
            return now

        if date_str in ["tomorrow", "tmrw", "mañana"]:
            return now + timedelta(days=1)

        current_year = now.year

        if date_str.isdigit():
            day = int(date_str)
            try:
                candidate_date = date(current_year, now.month, day)
                if candidate_date < today:
                    month = now.month + 1
                    year = current_year
                    if month > 12:
                        month = 1
                        year += 1
                    candidate_date = date(year, month, day)
                return datetime.combine(candidate_date, datetime.min.time())
            except ValueError:
                pass

        for fmt in ["%d-%m", "%d/%m", "%d.%m"]:
            try:
                dt = datetime.strptime(f"{date_str}-{current_year}", f"{fmt}-%Y")
                candidate_date = dt.date()
                if candidate_date < today:
                    try:
                        candidate_date = date(current_year + 1, candidate_date.month, candidate_date.day)
                    except ValueError:
                        pass
                return datetime.combine(candidate_date, datetime.min.time())
            except ValueError:
                continue

        raise ValueError("Invalid date format")

    # Turns a comma/semicolon/newline separated list of mentions, IDs or plain
    # names into a clean list of names. Mentions are stored the same way as
    # reaction names (Discord username), so manual and reaction data match.
    async def parse_player_list(self, guild, raw):
        if not raw:
            return []

        async def resolve(user_id):
            member = guild.get_member(user_id) if guild else None
            if member is not None:
                return member.name
            try:
                user = await self.bot.fetch_user(user_id)
                return user.name
            except Exception:
                return None

        names = []
        seen = set()

        def add(name):
            name = (name or "").lstrip("@").strip()
            key = name.casefold()
            if name and key not in seen:
                seen.add(key)
                names.append(name)

        tokens = [t.strip() for t in re.split(r"[,;\n]", raw) if t.strip()]
        for token in tokens:
            mention_ids = re.findall(r"<@!?(\d+)>", token)
            if mention_ids:
                for user_id in mention_ids:
                    resolved = await resolve(int(user_id))
                    add(resolved or user_id)
                # Anything typed next to the mention (e.g. "<@123> bob")
                remainder = re.sub(r"<@!?\d+>", " ", token)
                if remainder.strip():
                    add(remainder)
                continue

            if token.isdigit():
                resolved = await resolve(int(token))
                add(resolved or token)
                continue

            add(token)

        return names

    # ---------- manually added players ----------
    # Manual entries live in their own "manual" key and are only merged in for
    # display. Reactions always win: as soon as a player reacts, their manual
    # entry is removed, so they can override an organizer at any time.
    def merge_manual(self, entry):
        """Return availability with manual entries merged in for non-reactors."""
        availability = {
            key: list(users) for key, users in (entry.get("availability") or {}).items()
        }
        manual = entry.get("manual") or {}
        if not manual:
            return availability

        reacted = {
            name.casefold()
            for users in availability.values()
            for name in users
        }

        for category, users in manual.items():
            bucket = availability.setdefault(category, [])
            existing = {name.casefold() for name in bucket}
            for name in users:
                key = name.casefold()
                if key in reacted or key in existing:
                    continue
                bucket.append(name)
                existing.add(key)

        return availability

    def _drop_manual(self, entry, username):
        """Remove a player from the manual lists (any reaction overrides them)."""
        manual = entry.get("manual")
        if not manual:
            return False
        key = username.casefold()
        removed = False
        for users in manual.values():
            for name in list(users):
                if name.casefold() == key:
                    users.remove(name)
                    removed = True
        return removed

    def _merge_manual_lists(self, manual, additions):
        """Add players to a manual dict, moving them between categories."""
        # Collect every category a player is being added to in this update, so a
        # player listed in several hour slots isn't moved repeatedly.
        targets = {}
        for category, names in additions.items():
            for name in names:
                key = name.casefold()
                display, categories = targets.get(key, (name, set()))
                categories.add(category)
                targets[key] = (display, categories)

        for key, (name, categories) in targets.items():
            # A player can only be in the categories given in this update.
            for category, users in manual.items():
                if category in categories:
                    continue
                for existing in list(users):
                    if existing.casefold() == key:
                        users.remove(existing)
            for category in categories:
                bucket = manual.setdefault(category, [])
                if not any(existing.casefold() == key for existing in bucket):
                    bucket.append(name)

    async def build_manual_lists(self, guild, raw_lists):
        """Resolve raw player-list inputs, de-duplicating across categories.

        Categories are processed in insertion order, so the first list a player
        appears in wins. Returns (manual dict, duplicate names).
        """
        manual = {}
        assigned = set()
        duplicates = []

        for category, raw in raw_lists.items():
            names = []
            for name in await self.parse_player_list(guild, raw):
                key = name.casefold()
                if key in assigned:
                    duplicates.append(name)
                    continue
                assigned.add(key)
                names.append(name)
            manual[category] = names

        return manual, list(dict.fromkeys(duplicates))

    # Helper to create and send the initial scheduling embed
    async def post_schedule(self, interaction: discord.Interaction, event: str, name: str, date: str = None, event_data: dict = None):
        title = f"Availability for" + (f" {event} vs" if event else "") + f" {name}" + (f" | {date}" if date else "")
        embed = discord.Embed(
            title=title,
            description="React to indicate your availability:\n\n"
                        "🔵 = 19:00\n"
                        "🟠 = 20:00\n"
                        "🔴 = 21:00\n"
                        "⚫ = 22:00\n"
                        "🌟 = Available at all times\n"
                        "❌ = Unavailable\n",
            color=discord.Color.blue()
        )
        try:
            message = await interaction.channel.send(embed=embed)

            # Register the message BEFORE adding the reactions. Reactions can arrive
            # while we are still adding them (especially when posting a whole week),
            # and those events would otherwise be ignored because the message was
            # not tracked yet.
            if event_data is not None:
                self.availability[str(message.id)] = event_data

            for emoji in self.emoji_mapping:
                if emoji == "❌": continue # Skip X to add it after Star
                await message.add_reaction(emoji)
            await message.add_reaction("🌟")
            await message.add_reaction("❌")
            return message
        except Exception as e:
            print(f"Error posting schedule for {event} vs {name}: {e}")
            return None

    # Rebuild the stored reaction data from the live messages.
    # Gateway events are only delivered while the bot is connected, so reactions
    # added/removed while the bot was offline (or during a restart) would otherwise
    # stay missing or stale forever.
    async def sync_reactions_from_messages(self, force_update=False):
        # Avoid overlapping runs (startup + periodic loop)
        if getattr(self, "_syncing", False):
            print("ℹ️ Reaction sync already running, skipping this run.")
            return
        self._syncing = True
        try:
            await self._sync_reactions(force_update)
        except Exception as e:
            print(f"❌ Reaction sync failed: {type(e).__name__}: {e}")
        finally:
            self._syncing = False

    async def _sync_reactions(self, force_update=False):
        await asyncio.sleep(2)  # Let the bot finish connecting
        print(f"🔄 Starting reaction sync (force_update={force_update}, tracked={len(self.availability)} availability / {len(self.confirming)} confirming).")
        changed_messages = set()

        if force_update:
            # Refresh every tracked embed once, so layout changes apply
            # to existing messages too.
            for message_id in self.availability:
                changed_messages.add(int(message_id))
            for game_data in self.confirming.values():
                if game_data.get("message_id"):
                    changed_messages.add(int(game_data["message_id"]))

        # Scheduling / availability
        for message_id, data in list(self.availability.items()):
            try:
                channel = self.bot.get_channel(data.get("channel_id"))
                if channel is None:
                    continue
                message = await channel.fetch_message(int(message_id))

                new_availability = {time: [] for time in self.emoji_mapping.values()}
                # Keep legacy keys (e.g. the old 18:00 slot) that are no longer mapped
                for key, value in data.get("availability", {}).items():
                    if key not in new_availability:
                        new_availability[key] = list(value)

                users_by_emoji = {}
                for reaction in message.reactions:
                    emoji = reaction.emoji
                    emoji_name = emoji.name if hasattr(emoji, "name") else str(emoji)
                    if emoji_name != "🌟" and emoji_name not in self.emoji_mapping:
                        continue
                    async for user in reaction.users():
                        if user.bot:
                            continue
                        users_by_emoji.setdefault(user.name, set()).add(emoji_name)

                # Anyone who reacted has overridden their manual entry.
                manual_changed = False
                for username in users_by_emoji:
                    if self._drop_manual(data, username):
                        manual_changed = True

                for username, emojis in users_by_emoji.items():
                    is_star = "🌟" in emojis
                    times = [self.emoji_mapping[e] for e in emojis
                             if e in self.emoji_mapping and self.emoji_mapping[e] != "Unavailable"]

                    if is_star or times:
                        for time in (self.emoji_mapping.values() if is_star else times):
                            if time != "Unavailable":
                                new_availability[time].append(username)
                    elif "❌" in emojis:
                        new_availability["Unavailable"].append(username)

                if manual_changed or {k: set(v) for k, v in new_availability.items()} != {k: set(v) for k, v in data.get("availability", {}).items()}:
                    data["availability"] = new_availability
                    changed_messages.add(int(message_id))
            except Exception as e:
                print(f"Failed to sync availability message {message_id}: {e}")

        # Game confirmations
        for game_id, game_data in list(self.confirming.items()):
            # Manually added games have no poll message; keep their availability as-is.
            if not game_data.get("message_id"):
                continue
            try:
                channel = self.bot.get_channel(game_data.get("channel_id"))
                if channel is None:
                    continue
                message = await channel.fetch_message(int(game_data["message_id"]))

                new_availability = {status: [] for status in self.game_emoji_mapping.values()}
                user_statuses = {}
                for reaction in message.reactions:
                    emoji = reaction.emoji
                    emoji_name = emoji.name if hasattr(emoji, "name") else str(emoji)
                    status = self.game_emoji_mapping.get(emoji_name)
                    if status is None:
                        continue
                    async for user in reaction.users():
                        if not user.bot:
                            user_statuses.setdefault(user.name, set()).add(status)

                # Statuses are mutually exclusive: Not Available > Not Sure > Available.
                priority = {"Not Available": 3, "Not Sure": 2, "Available": 1}
                manual_changed = False
                for username, statuses in user_statuses.items():
                    chosen = max(statuses, key=lambda s: priority.get(s, 0))
                    new_availability[chosen].append(username)
                    if self._drop_manual(game_data, username):
                        manual_changed = True

                if manual_changed or {k: set(v) for k, v in new_availability.items()} != {k: set(v) for k, v in game_data.get("availability", {}).items()}:
                    game_data["availability"] = new_availability
                    if len(new_availability.get("Available", [])) < 4:
                        game_data["notified"] = False
                    changed_messages.add(int(game_data["message_id"]))
            except Exception as e:
                print(f"Failed to sync confirmation {game_id}: {e}")

        if changed_messages:
            self.save_data()
            self.save_confirming()
            for message_id in changed_messages:
                await self.update_message(message_id)
            print(f"🔄 Synced reactions from {len(changed_messages)} message(s).")

        if force_update:
            self._force_refresh_done = True
            # Re-render the dashboard too so it picks up the new layout.
            self.request_dashboard_update()

    @commands.Cog.listener()
    async def on_ready(self):
        # Reconnect-safe: run the reconciliation after every (re)connect.
        if getattr(self, "_sync_task", None) is not None and not self._sync_task.done():
            return
        force_update = not self._force_refresh_done
        print(f"✅ on_ready: scheduling reaction sync (force_update={force_update}).")
        self._sync_task = asyncio.create_task(
            self.sync_reactions_from_messages(force_update=force_update)
        )
        self._sync_task.add_done_callback(self._log_sync_task_result)

    def _log_sync_task_result(self, task):
        if task.cancelled():
            return
        exc = task.exception()
        if exc:
            print(f"❌ Reaction sync task raised: {type(exc).__name__}: {exc}")

    # Updates an existing message embed based on current data (reactions)
    async def update_message(self, message_id):
        # Scheduling
        for message, data in self.availability.items():
            if int(message) == message_id:
                try:
                    channel = self.bot.get_channel(data["channel_id"])
                    original_message = await channel.fetch_message(message_id)

                    event_part = f" {data['event']} vs" if data.get("event") else ""
                    title = f"Availability for{event_part} {data['name']}"
                    if data.get("date"):
                        title += f" | {data['date']}"

                    # Compact layout: one line per hour, and only show hours
                    # that actually have at least one reaction.
                    merged = self.merge_manual(data)
                    lines = []
                    for emoji, time in self.emoji_mapping.items():
                        users = merged.get(time, [])
                        if users:
                            lines.append(f"{emoji} {time} — {', '.join(users)}")

                    embed = discord.Embed(
                        title=title,
                        description="\n".join(lines) if lines else "No reactions yet.",
                        color=discord.Color.blue()
                    )

                    await original_message.edit(embed=embed)
                except Exception as e:
                    print(f"Failed to update scheduling message {message_id}: {e}")
                return

        # Game Confirming
        for game_id, game_data in self.confirming.items():
            if not game_data.get("message_id"):
                continue
            if int(game_data["message_id"]) == message_id:
                try:
                    channel = self.bot.get_channel(game_data["channel_id"])
                    original_message = await channel.fetch_message(message_id)

                    date_display = game_data.get('date')
                    if date_display:
                        try:
                            dt = self.parse_date_input(date_display)
                            date_display = f"{dt.strftime('%A')} ({date_display})"
                        except:
                            pass

                    embed = discord.Embed(
                        title=f"Confirmation for {game_data['event']} VS {game_data['team']} " +
                          (f"| {date_display}" if date_display else '') +
                          (f" at {game_data['time']}" if game_data.get('time') else ''),
                        description="",
                        color=discord.Color.red()
                    )

                    merged = self.merge_manual(game_data)
                    for emoji, status in self.game_emoji_mapping.items():
                        field_name = f"{status} = {emoji}"
                        users = merged.get(status, [])
                        field_value = ", ".join(users) if users else "No one"
                        embed.add_field(name=field_name, value=field_value, inline=False)

                    await original_message.edit(embed=embed)
                except Exception as e:
                    print(f"Failed to update game confirmation message {message_id}: {e}")
                return

    # Generates the DayCal dashboard embed for a specific day
    def get_daycal_embed(self, day: str):
        embed = discord.Embed(title=f"📅 Day overview | {day}", color=discord.Color.blurple())

        # Availability
        found_availability = False
        for entry in self.availability.values():
            if entry.get("date") != day:
                continue
            found_availability = True
            event = entry.get("event", "").strip()
            name = entry.get("name", "").strip()
            title = f"🕒 {event.capitalize()} vs {name.capitalize()}" if event and name else f"🕒 {name} | {day}"
            # Compact layout: one line per hour, skipping empty hours.
            merged = self.merge_manual(entry)
            lines = []
            for emoji, hour in self.emoji_mapping.items():
                users = merged.get(hour, [])
                if users:
                    lines.append(f"{emoji} {hour} — {', '.join(users)}")
            embed.add_field(name=title, value="\n".join(lines) if lines else "No reactions yet.", inline=False)

        if not found_availability:
            embed.add_field(name="🟢 Availability", value="No availability data for this day.", inline=False)

        # Events
        events = []
        for ev in self.confirming.values():
            if ev.get("date") != day:
                continue
            time = ev.get("time") or "99:99"
            events.append((time, ev))
        events.sort(key=lambda x: x[0])

        if events:
            event_lines = []
            for time, ev in events:
                event_name = ev.get("event", "")
                team_name = ev.get("team", "")
                game_availability = self.merge_manual(ev)
                green = game_availability.get("Available", [])
                yellow = game_availability.get("Not Sure", [])
                red = game_availability.get("Not Available", [])
                status_icon = "✅" if ev.get("confirmed", False) else "⏳"

                event_lines.append(
                    f"{status_icon} **{event_name} vs {team_name} | {day} at {time if time != '99:99' else '?'}**\n"
                    f"{len(green)}🟢 ({', '.join(green)}) {len(yellow)}🟡 ({', '.join(yellow)}) {len(red)}🔴 ({', '.join(red)})"
                )
            embed.add_field(name="📅 Events", value="\n\n".join(event_lines), inline=False)
        else:
            embed.add_field(name="📅 Events", value="No events for this day.", inline=False)

        embed.set_footer(text="Legend: ✅ = Confirmed | ⏳ = Pending")
        return embed

    # Updates the persistent DayCal dashboard message
    async def update_daycal_dashboard(self):
        if not self.daycal_config.get("channel_id") or not self.daycal_config.get("message_id"):
            return
        today_str = datetime.now(CET).strftime("%d-%m")
        if self.daycal_config.get("last_date") != today_str:
            self.daycal_config["last_date"] = today_str
            self.save_daycal_config()
        embed = self.get_daycal_embed(today_str)
        channel = self.bot.get_channel(self.daycal_config["channel_id"])
        if channel:
            try:
                msg = await channel.fetch_message(self.daycal_config["message_id"])
                await msg.edit(embed=embed)
            except discord.HTTPException as e:
                if e.code == 30046:
                    try:
                        await msg.delete()
                    except (discord.NotFound, discord.HTTPException):
                        pass
                    new_msg = await channel.send(embed=embed)
                    self.daycal_config["message_id"] = new_msg.id
                    self.save_daycal_config()
                else:
                    raise e
            except discord.NotFound:
                pass

    # =========================
    # EVENTS
    # =========================
    # Handles adding reactions to update availability
    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload):
        if payload.user_id == self.bot.user.id:
            return
        message_id = payload.message_id
        emoji = payload.emoji.name
        # Guild reaction events already contain the member. Using it avoids an
        # extra API call that can fail/rate-limit during reaction bursts.
        user = payload.member
        if user is None:
            try:
                user = await self.bot.fetch_user(payload.user_id)
            except Exception as e:
                print(f"Failed to fetch user {payload.user_id} for reaction add: {e}")
                return

        # Scheduling
        for msg_id, data in self.availability.items():
            if int(msg_id) == message_id:
                # Reacting always overrides a manually added entry.
                manual_removed = self._drop_manual(data, user.name)

                if emoji in self.emoji_mapping:
                    time = self.emoji_mapping[emoji]

                    # If Unavailable is selected, clear other times
                    if time == "Unavailable":
                        for t in data["availability"]:
                            if t != "Unavailable" and user.name in data["availability"][t]:
                                data["availability"][t].remove(user.name)
                    # If a time is selected, clear Unavailable
                    else:
                        if "Unavailable" in data["availability"] and user.name in data["availability"]["Unavailable"]:
                            data["availability"]["Unavailable"].remove(user.name)

                    changed = manual_removed
                    if user.name not in data["availability"][time]:
                        data["availability"][time].append(user.name)
                        changed = True
                    if changed:
                        self.save_data()
                elif emoji == "🌟":
                    # Clear Unavailable if present
                    if "Unavailable" in data["availability"] and user.name in data["availability"]["Unavailable"]:
                        data["availability"]["Unavailable"].remove(user.name)
                    for time in data["availability"]:
                        if time != "Unavailable" and user.name not in data["availability"][time]:
                            data["availability"][time].append(user.name)
                    self.save_data()
                await self.update_message(message_id)
                return

        # Game Confirmation
        for game_id, game_data in self.confirming.items():
            if game_data["message_id"] == message_id and emoji in self.game_emoji_mapping:
                status = self.game_emoji_mapping[emoji]

                # Reacting always overrides a manually added entry.
                changed = self._drop_manual(game_data, user.name)

                # Statuses are mutually exclusive.
                for other in self.game_emoji_mapping.values():
                    if other != status and user.name in game_data["availability"][other]:
                        game_data["availability"][other].remove(user.name)
                        changed = True

                if user.name not in game_data["availability"][status]:
                    game_data["availability"][status].append(user.name)
                    changed = True

                    # DM Notification logic
                    if status == "Available" and len(game_data["availability"][status]) >= 4:
                        if not game_data.get("notified", False):
                            creator_id = game_data.get("creator_id")
                            if creator_id:
                                try:
                                    creator = await self.bot.fetch_user(creator_id)
                                    evt = game_data.get('event', 'Game')
                                    team = game_data.get('team', 'Unknown')
                                    date = game_data.get('date', 'Unknown Date')
                                    await creator.send(f"🚀 **Heads up!** 4 or more players are available for **{evt} vs {team}** ({date})!")
                                    game_data["notified"] = True
                                except (discord.Forbidden, discord.HTTPException):
                                    pass

                if changed:
                    self.save_confirming()
                await self.update_message(message_id)
                return

    # Handles removing reactions to update availability
    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload):
        if payload.user_id == self.bot.user.id:
            return
        message_id = payload.message_id
        emoji = payload.emoji.name
        try:
            user = await self.bot.fetch_user(payload.user_id)
        except Exception as e:
            print(f"Failed to fetch user {payload.user_id} for reaction remove: {e}")
            return

        # Scheduling
        for msg_id, data in self.availability.items():
            if int(msg_id) == message_id:
                manual_removed = self._drop_manual(data, user.name)
                changed = manual_removed
                if emoji in self.emoji_mapping:
                    time = self.emoji_mapping[emoji]
                    if user.name in data["availability"][time]:
                        data["availability"][time].remove(user.name)
                        changed = True
                elif emoji == "🌟":
                    for time in data["availability"]:
                        if time != "Unavailable" and user.name in data["availability"][time]:
                            data["availability"][time].remove(user.name)
                            changed = True
                if changed:
                    self.save_data()
                await self.update_message(message_id)
                return

        # Game Confirmation
        for game_id, game_data in self.confirming.items():
            if game_data["message_id"] == message_id and emoji in self.game_emoji_mapping:
                status = self.game_emoji_mapping[emoji]
                changed = self._drop_manual(game_data, user.name)
                if user.name in game_data["availability"][status]:
                    game_data["availability"][status].remove(user.name)
                    if status == "Available" and len(game_data["availability"][status]) < 4:
                        game_data["notified"] = False
                    changed = True
                if changed:
                    self.save_confirming()
                await self.update_message(message_id)
                return

    # =========================
    # TASKS
    # =========================
    # Checks every minute for games starting in <30 mins
    def _stored_event_date(self, entry):
        """Resolve a stored dd-mm date, including events saved before years were tracked."""
        value = entry.get("date")
        if not value:
            return None
        try:
            parsed = self.parse_date_input(value).date()
        except Exception:
            return None
        year = entry.get("year")
        if year:
            try:
                return datetime.strptime(value, "%d-%m").date().replace(year=int(year))
            except (ValueError, TypeError):
                return parsed
        # Legacy entries with a past date look ~1 year in the future because
        # parse_date_input rolls them forward. Correct those for cleanup only.
        if parsed > datetime.now(CET).date() + timedelta(days=180):
            try:
                return datetime.strptime(value, "%d-%m").date().replace(year=parsed.year - 1)
            except ValueError:
                pass
        return parsed

    def _game_finished_at(self, game):
        """When a game's messages should disappear: start + 30 minutes."""
        if not game.get("date"):
            return None
        try:
            game_date = self._stored_event_date(game)
        except Exception:
            return None
        if game.get("time"):
            try:
                game_time = datetime.strptime(game["time"], "%H:%M").time()
            except ValueError:
                return None
        else:
            # No time chosen: treat the end of that day as the finish time.
            game_time = time(23, 59)
        start = datetime.combine(game_date, game_time).replace(tzinfo=CET)
        return start + timedelta(minutes=30)

    def _availability_finished_at(self, data):
        """Day-long availability posts expire at the end of their date."""
        if not data.get("date"):
            return None
        try:
            day = self._stored_event_date(data)
        except Exception:
            return None
        return datetime.combine(day, time(23, 59)).replace(tzinfo=CET)

    async def cleanup_finished_events(self, now=None):
        """Remove finished events and every Discord message tied to them."""
        # Tasks start before the gateway is connected; without the cache we
        # can't resolve channels, and we'd drop the event before deleting its
        # messages. Leave it for the next tick instead.
        if not self.bot.is_ready():
            return
        now = now or datetime.now(CET)
        refs = self._message_reference_counts()
        removed_availability = 0
        removed_games = 0

        for message_id, data in list(self.availability.items()):
            finished_at = self._availability_finished_at(data)
            if finished_at is None or now < finished_at:
                continue
            deleted = await self._delete_tracked_messages(
                data, refs,
                channel_id=data.get("channel_id"),
                message_key=message_id,
            )
            if not deleted:
                continue
            del self.availability[message_id]
            removed_availability += 1

        for game_id, game in list(self.confirming.items()):
            finished_at = self._game_finished_at(game)
            if finished_at is None or now < finished_at:
                continue
            deleted = await self._delete_tracked_messages(
                game, refs, channel_id=game.get("channel_id")
            )
            if not deleted:
                continue
            del self.confirming[game_id]
            removed_games += 1

        if removed_availability:
            self.save_data()
        if removed_games:
            self.save_confirming()
        if removed_availability or removed_games:
            print(
                f"🧹 Cleaned up {removed_availability} availability event(s) "
                f"and {removed_games} game(s)."
            )

    @tasks.loop(minutes=1)
    async def check_reminders(self):
        if not self.bot.is_ready():
            return
        now = datetime.now(CET)
        await self._cleanup_expired_day_reminders(now)
        changed = False

        for game_id, game in list(self.confirming.items()):
            if not game.get("confirmed") or game.get("reminded"):
                continue
            if not game.get("date") or not game.get("time"):
                continue
            try:
                game_dt = self._game_start_datetime(game)
                if game_dt is None:
                    continue
                diff = game_dt - now
                # Discord renders these in each viewer's language and timezone,
                # and the relative form keeps counting down on its own.
                timestamp = int(game_dt.timestamp())
                event = game.get("event", "Game")
                team = game.get("team", "Unknown")

                # Day-of reminder (10 AM). The batched message is tracked in
                # day_reminders.json so later changes can edit it in place.
                if (
                    game_dt.date() == now.date()
                    and now.hour >= 10
                    and diff > timedelta(minutes=30)
                    and (
                        not game.get("reminded_day_of")
                        or self._find_day_reminder(game_id)[1] is None
                    )
                ):
                    await self._ensure_day_reminder(game_id, now=now)

                if timedelta(minutes=0) < diff <= timedelta(minutes=30):
                    channel_id = game.get("channel_id")
                    if channel_id:
                        channel = self.bot.get_channel(channel_id)
                        if channel:
                            content = (
                                f"⏰ **REMINDER:** The game **{event} vs {team}** starts "
                                f"<t:{timestamp}:R> (<t:{timestamp}:f>" + (f" {self.role_mention}" if self.role_mention else "") + ")"
                            )
                            reminder = await channel.send(content)
                            game["reminder_message_id"] = reminder.id
                            game["reminded"] = True
                            changed = True
            except Exception as e:
                print(f"Error checking reminder for game {game_id}: {e}")

        if changed:
            self.save_confirming()

        await self.cleanup_finished_events(now)

    # Updates the DayCal dashboard periodically
    @tasks.loop(minutes=10)
    async def daycal_loop(self):
        self.request_dashboard_update()

    # Self-healing pass for reactions missed due to restarts/races
    @tasks.loop(minutes=30)
    async def sync_reactions_loop(self):
        # tasks.loop runs immediately when started (still during setup), so wait
        # for the gateway before touching messages/channels.
        await self.bot.wait_until_ready()
        await self.sync_reactions_from_messages(
            force_update=not self._force_refresh_done
        )

    # =========================
    # COMMANDS
    # =========================
    @app_commands.command(name="availability", description="Check availability for a specific day or event.")
    @app_commands.describe(
        event="Event or competition name",
        name="Day or event label",
        date="Date (today, tomorrow, DD or DD-MM)",
        available="Players available at every time (mentions or names)",
        unavailable="Players who can't make it (mentions or names)",
        ping="Post the role ping message (default: yes)",
    )
    async def availability_cmd(self, interaction: discord.Interaction, event: str, name: str, date: str = None,
                               available: str = None, unavailable: str = None, ping: bool = True):
        await interaction.response.send_message(f"Scheduling event: {event} '{name}'... Please wait.", ephemeral=True)
        formatted_date = ""
        display_date = ""
        current_week = datetime.today().isocalendar()[1]

        if date:
            try:
                parsed_date = self.parse_date_input(date)
                formatted_date = parsed_date.strftime("%d-%m")
                current_week = parsed_date.isocalendar()[1]
                display_date = formatted_date
                if parsed_date.date() == datetime.now(CET).date():
                    display_date += " (Today)"
            except ValueError:
                await interaction.followup.send("Invalid date format!", ephemeral=True)
                return

        parsed, duplicates = await self.build_manual_lists(
            interaction.guild,
            {"Available": available, "Unavailable": unavailable},
        )
        available_names = parsed.get("Available", [])
        unavailable_names = parsed.get("Unavailable", [])

        # "Available" for a day event means every time slot, like 🌟.
        manual = {
            time: list(available_names)
            for time in self.emoji_mapping.values()
            if time != "Unavailable"
        }
        manual["Unavailable"] = list(unavailable_names)

        event_id = str(uuid.uuid4())[:8]
        event_data = {
            "id": event_id, "event": event, "name": name, "date": formatted_date,
            "year": parsed_date.year if date else None,
            "week": current_week, "availability": {time: [] for time in self.emoji_mapping.values()},
            "manual": manual,
            "channel_id": interaction.channel.id, "creator_id": interaction.user.id, "notified_slots": []
        }
        message = await self.post_schedule(interaction, event, name, display_date if date else None, event_data=event_data)
        if message is None:
            await interaction.followup.send("Failed to post schedule.", ephemeral=True)
            return

        if ping:
            ping_msg = await self._post_ping(interaction.channel, "", enabled=ping)
            if ping_msg:
                event_data["ping_message_id"] = ping_msg.id
        else:
            event_data["ping_message_id"] = None
        self.save_data()

        if available_names or unavailable_names:
            await self.update_message(message.id)

        lines = [f"Event scheduled with ID `{event_id}`!"]
        if available_names or unavailable_names:
            lines.append(
                f"👥 Added {len(available_names)} available and {len(unavailable_names)} unavailable player(s). "
                "Anyone who reacts will override their manual entry."
            )
        if duplicates:
            lines.append(f"⚠️ Ignored duplicate player(s): {', '.join(duplicates)}")
        if not ping:
            lines.append("🤫 No role ping was sent.")
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @app_commands.command(name="availability_week", description="Check availability for the entire week.")
    @app_commands.describe(ping="Post the role ping message (default: yes)")
    async def availability_week(self, interaction: discord.Interaction, ping: bool = True):
        await interaction.response.send_message("Scheduling availability for the entire week...", ephemeral=True)
        days_of_week = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        today = date.today()
        start_of_week = today - timedelta(days=today.weekday())

        posted = []
        for i, day in enumerate(days_of_week):
            day_date = (start_of_week + timedelta(days=i)).strftime("%d-%m")
            event_data = {
                "event": "", "name": day, "date": day_date, "week": today.isocalendar().week,
                "year": (start_of_week + timedelta(days=i)).year,
                "availability": {time: [] for time in self.emoji_mapping.values()},
                "channel_id": interaction.channel.id, "creator_id": interaction.user.id,
                "notified_slots": [], "ping_message_id": None,
            }
            await self.post_schedule(interaction, "", day, day_date, event_data=event_data)
            posted.append(event_data)
        self.save_data()
        await interaction.followup.send("Weekly availability posted!", ephemeral=True)
        if ping:
            ping_msg = await self._post_ping(interaction.channel, "", enabled=ping)
            if ping_msg:
                for data in posted:
                    data["ping_message_id"] = ping_msg.id
                self.save_data()

    @app_commands.command(name="availability_next_week", description="Check availability for the next week")
    @app_commands.describe(ping="Post the role ping message (default: yes)")
    async def availability_next_week(self, interaction: discord.Interaction, ping: bool = True):
        await interaction.response.send_message("Posting schedule for next week...", ephemeral=True)
        days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        today = date.today()
        start_of_next_week = today + timedelta(days=-today.weekday() + 7)
        next_week = (today.isocalendar().week + 1) % 52

        posted = []
        for i, day in enumerate(days):
            event_date = (start_of_next_week + timedelta(days=i)).strftime("%d-%m")
            event_data = {
                "event": "", "name": day, "date": event_date, "week": next_week,
                "year": (start_of_next_week + timedelta(days=i)).year,
                "availability": {time: [] for time in self.emoji_mapping.values()},
                "channel_id": interaction.channel.id, "creator_id": interaction.user.id,
                "notified_slots": [], "ping_message_id": None,
            }
            await self.post_schedule(interaction, "", day, f"{day} ({event_date})", event_data=event_data)
            posted.append(event_data)
        self.save_data()
        if ping:
            ping_msg = await self._post_ping(interaction.channel, "", enabled=ping)
            if ping_msg:
                for data in posted:
                    data["ping_message_id"] = ping_msg.id
                self.save_data()
        await interaction.followup.send("Next week's schedule posted!", ephemeral=True)

    def _parse_sort_dt(self, date_str, time_str=None, year=None):
        date_part = (date_str or "99-99").strip()
        time_part = (time_str or "00:00").strip()
        try:
            dt = datetime.strptime(f"{date_part} {time_part}", "%d-%m %H:%M")
            if year:
                dt = dt.replace(year=int(year))
            return dt
        except ValueError:
            return datetime.max

    async def _confirm_game_choices(self, interaction: discord.Interaction, current: str):
        needle = (current or "").lower().strip()
        games = list(self.confirming.values())

        def sort_key(g):
            return (
                1 if g.get("confirmed") else 0,
                self._parse_sort_dt(g.get("date"), g.get("time"), g.get("year")),
            )

        games.sort(key=sort_key)
        choices = []
        for g in games:
            gid = str(g.get("id") or "")
            if not gid:
                continue
            status = "✅" if g.get("confirmed") else "⏳"
            event = g.get("event") or "Game"
            team = g.get("team") or "?"
            when = g.get("date") or "no date"
            if g.get("time"):
                when += f" {g['time']}"
            label = f"{status} {event} vs {team} · {when} [{gid}]"
            if needle and needle not in label.lower() and needle not in gid.lower():
                continue
            choices.append(app_commands.Choice(name=label[:100], value=gid[:100]))
            if len(choices) >= 25:
                break
        return choices

    async def _event_id_choices(self, interaction: discord.Interaction, current: str):
        needle = (current or "").lower().strip()
        items = []

        for g in self.confirming.values():
            gid = str(g.get("id") or "")
            if not gid:
                continue
            status = "✅" if g.get("confirmed") else "⏳"
            event = g.get("event") or "Game"
            team = g.get("team") or "?"
            when = g.get("date") or "no date"
            if g.get("time"):
                when += f" {g['time']}"
            label = f"[Game] {status} {event} vs {team} · {when} [{gid}]"
            sort_dt = self._parse_sort_dt(g.get("date"), g.get("time"), g.get("year"))
            items.append(((1 if g.get("confirmed") else 0, sort_dt, label.lower()), label, gid))

        for s in self.availability.values():
            sid = str(s.get("id") or "")
            if not sid:
                continue
            name = s.get("name") or "Schedule"
            event = s.get("event") or ""
            when = s.get("date") or "no date"
            prefix = f"{event} vs {name}".strip() if event else name
            label = f"[Avail] {prefix} · {when} [{sid}]"
            sort_dt = self._parse_sort_dt(s.get("date"), None, s.get("year"))
            items.append(((2, sort_dt, label.lower()), label, sid))

        items.sort(key=lambda x: x[0])
        choices = []
        for _, label, value in items:
            if needle and needle not in label.lower() and needle not in value.lower():
                continue
            choices.append(app_commands.Choice(name=label[:100], value=value[:100]))
            if len(choices) >= 25:
                break
        return choices

    async def post_confirmation(self, channel, event, team, formatted_date="", display_date="",
                                formatted_time="", creator_id=None, footer=None,
                                ping=True, manual=None):
        """Create a game-confirmation poll (plus optional hidden ping) and store it.

        Shared by /game_schedule, /fixture_schedule and /game_schedule edits so
        all of them behave identically.
        Returns the new game ID.
        """
        title = f"Confirming {event} VS {team}"
        if display_date:
            title += f" | {display_date}"
        if formatted_time:
            title += f" at {formatted_time}"

        embed = discord.Embed(
            title=title,
            description="React to confirm your availability:\n\n🟢 = Yes\n🟡 = Maybe\n🔴 = No",
            color=discord.Color.red()
        )
        if footer:
            embed.set_footer(text=footer)

        message = await channel.send(embed=embed)
        for emoji in self.game_emoji_mapping:
            await message.add_reaction(emoji)

        game_id = str(uuid.uuid4())[:8]
        ping_message = None
        if ping:
            ping_message = await self._post_ping(channel, f"||Confirmation for {event} vs {team} is now available!||", enabled=ping)

        event_year = None
        if formatted_date:
            try:
                event_year = self.parse_date_input(formatted_date).year
            except ValueError:
                pass

        self.confirming[game_id] = {
            "id": game_id, "event": event, "team": team, "message_id": message.id,
            "ping_message_id": ping_message.id if ping_message else None,
            "availability": {status: [] for status in self.game_emoji_mapping.values()},
            "manual": manual or {},
            "date": formatted_date, "time": formatted_time, "year": event_year,
            "channel_id": channel.id,
            "guild_id": getattr(getattr(channel, "guild", None), "id", None),
            "creator_id": creator_id, "notified": False
        }
        self.save_confirming()

        # Show the manually added players right away.
        if manual and any(manual.values()):
            await self.update_message(message.id)

        return game_id

    @app_commands.command(name="game_schedule", description="Schedule a game and poll for confirmation.")
    @app_commands.describe(
        event="Event or competition name",
        team="Opponent team",
        date="Game date (today, tomorrow, DD or DD-MM)",
        time="Game time (HH or HH:mm)",
        available="Available players (mentions or names)",
        maybe="Maybe-available players (mentions or names)",
        unavailable="Unavailable players (mentions or names)",
        ping="Post the role ping message (default: yes)",
    )
    async def game_schedule(self, interaction: discord.Interaction, event: str, team: str, date: str = None, time: str = None,
                            available: str = None, maybe: str = None, unavailable: str = None, ping: bool = True):
        await interaction.response.defer(ephemeral=True)
        formatted_date = ""
        display_date = ""
        if date:
            try:
                parsed_date = self.parse_date_input(date)
                formatted_date = parsed_date.strftime("%d-%m")
                display_date = f"{parsed_date.strftime('%A')} ({formatted_date})"
                if parsed_date.date() == datetime.now(CET).date():
                    display_date += " (Today)"
            except ValueError:
                await interaction.followup.send("Invalid date format!", ephemeral=True)
                return

        formatted_time = ""
        if time:
            if time.isdigit() and len(time) <= 2:
                time = f"{time}:00"

            try:
                datetime.strptime(time, "%H:%M")
                formatted_time = time
            except ValueError:
                await interaction.followup.send("Invalid time format! Use HH or HH:mm", ephemeral=True)
                return

        manual, duplicates = await self.build_manual_lists(
            interaction.guild,
            {"Available": available, "Not Sure": maybe, "Not Available": unavailable},
        )

        game_id = await self.post_confirmation(
            interaction.channel, event, team, formatted_date, display_date,
            formatted_time, interaction.user.id, ping=ping, manual=manual
        )

        lines = [f"✅ Game confirmation posted with ID `{game_id}`!"]
        added = {status: names for status, names in manual.items() if names}
        if added:
            lines.append(
                "👥 " + " · ".join(f"{status}: {', '.join(names)}" for status, names in added.items())
            )
            lines.append("Anyone who reacts will override their manual entry.")
        if duplicates:
            lines.append(f"⚠️ Ignored duplicate player(s): {', '.join(duplicates)}")
        if not ping:
            lines.append("🤫 No role ping was sent.")
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @app_commands.command(name="game_add", description="Add an already-confirmed game without posting a poll or pinging.")
    @app_commands.describe(
        event="Event or competition name",
        team="Opponent team",
        date="Game date (today, tomorrow, DD or DD-MM)",
        time="Game time (HH or HH:mm)",
        available="Available players (mentions or names, comma-separated)",
        maybe="Maybe-available players (mentions or names, comma-separated)",
        unavailable="Unavailable players (mentions or names, comma-separated)",
        announce="Post a public game-confirmed message with a role ping (default: yes)",
    )
    async def game_add(self, interaction: discord.Interaction, event: str, team: str, date: str,
                       time: str = None, available: str = None, maybe: str = None,
                       unavailable: str = None, announce: bool = True):
        await interaction.response.defer(ephemeral=True)

        if interaction.guild is None:
            await interaction.followup.send("❌ This command can only be used in a server.", ephemeral=True)
            return

        try:
            parsed_date = self.parse_date_input(date)
        except ValueError:
            await interaction.followup.send("❌ Invalid date format! Use today, tomorrow, DD or DD-MM.", ephemeral=True)
            return

        formatted_date = parsed_date.strftime("%d-%m")

        formatted_time = ""
        if time:
            if time.isdigit() and len(time) <= 2:
                time = f"{time}:00"
            try:
                datetime.strptime(time, "%H:%M")
                formatted_time = time
            except ValueError:
                await interaction.followup.send("❌ Invalid time format! Use HH or HH:mm", ephemeral=True)
                return

        # Resolve the optional player lists (mentions, IDs or plain names).
        # These are manual entries, so a later reaction can override them.
        manual, duplicates = await self.build_manual_lists(
            interaction.guild,
            {"Available": available, "Not Sure": maybe, "Not Available": unavailable},
        )
        available_names = manual.get("Available", [])
        maybe_names = manual.get("Not Sure", [])
        unavailable_names = manual.get("Not Available", [])

        now = datetime.now(CET)
        game_id = str(uuid.uuid4())[:8]

        game_data = {
            "id": game_id,
            "event": event,
            "team": team,
            "message_id": None,
            "ping_message_id": None,
            "availability": {
                "Available": [],
                "Not Sure": [],
                "Not Available": [],
            },
            "manual": manual,
            "date": formatted_date,
            "time": formatted_time,
            "year": parsed_date.year,
            "channel_id": interaction.channel.id,
            "guild_id": interaction.guild.id,
            "creator_id": interaction.user.id,
            "notified": True,
            "confirmed": True,
            "silent": True,
        }

        # Don't fire the 30-minute reminder for a game already starting soon.
        # The day reminder is handled by the registry so it can keep updating.
        if formatted_time:
            try:
                game_dt = datetime.combine(
                    parsed_date.date(),
                    datetime.strptime(formatted_time, "%H:%M").time()
                ).replace(tzinfo=CET)
                if game_dt - now <= timedelta(minutes=30):
                    game_data["reminded"] = True
                    game_data["reminded_day_of"] = True
            except ValueError:
                pass

        self.confirming[game_id] = game_data
        self.save_confirming()
        if not game_data.get("reminded"):
            await self._ensure_day_reminder(game_id, now=now, guild_id=interaction.guild.id)

        date_display = f"{parsed_date.strftime('%A')} ({formatted_date})"
        if parsed_date.date() == now.date():
            date_display += " (Today)"
        if formatted_time:
            date_display += f" at {formatted_time}"

        if announce:
            try:
                announcement = await interaction.channel.send(
                    f"🚨 **GAME CONFIRMED!** **{event} vs {team}** on "
                    f"**{date_display}**!" + (f" {self.role_mention}" if self.role_mention else "")
                )
                self._record_announcement(game_data, announcement)
                self.save_confirming()
            except discord.HTTPException as e:
                print(f"Failed to announce manually added game {game_id}: {e}")

        lines = [
            f"✅ Added confirmed game `{game_id}`",
            f"🆚 **{event} vs {team}** | **{date_display}**",
            "",
            f"🟢 Available ({len(available_names)}): {', '.join(available_names) if available_names else '—'}",
            f"🟡 Not sure ({len(maybe_names)}): {', '.join(maybe_names) if maybe_names else '—'}",
            f"🔴 Not available ({len(unavailable_names)}): {', '.join(unavailable_names) if unavailable_names else '—'}",
            "",
        ]
        if announce:
            lines.append("📣 A public confirmation message was posted.")
        else:
            lines.append("🤫 No poll was posted and no one was pinged.")
        if duplicates:
            unique_dupes = list(dict.fromkeys(duplicates))
            lines.append(f"⚠️ Ignored duplicate player(s): {', '.join(unique_dupes)}")
        lines.append("Use `/events_list` to see IDs, `/edit_event` to change it, or `/clear` to remove it.")

        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @app_commands.command(name="show_week", description="Show the weekly availability schedule.")
    async def show_week(self, interaction: discord.Interaction, ephemeral: bool = False):
        today = date.today()
        current_week = today.isocalendar().week
        start_of_week = today - timedelta(days=today.weekday())
        embed = discord.Embed(title="Weekly Availability", color=discord.Color.blue())

        for i, day_name in enumerate(["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]):
            current_day = start_of_week + timedelta(days=i)
            date_str = current_day.strftime("%d-%m")
            entries = [e for e in self.availability.values() if e.get("name", "").lower() == day_name.lower() and e.get("week") == current_week]

            if not entries:
                embed.add_field(name=f"{day_name} ({date_str})", value="No data available.", inline=False)
                continue

            availability_str = ""
            for entry in entries:
                for time, users in self.merge_manual(entry).items():
                    emoji = self.emoji_mapping_reverse.get(time, "")
                    availability_str += f"{time} = {emoji}: {', '.join(users) if users else 'No one'}\n"
            embed.add_field(name=f"{day_name} ({date_str})", value=availability_str.strip(), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=ephemeral)

    @app_commands.command(name="show_next_week", description="Show availability for the next week.")
    async def show_next_week(self, interaction: discord.Interaction):
        await interaction.response.send_message("Fetching availability for next week...", ephemeral=True)
        today = date.today()
        next_week = today.isocalendar().week + 1
        matching = [s for s in self.availability.values() if s.get("week") == next_week]

        if not matching:
            await interaction.followup.send("No availability data found for next week.", ephemeral=True)
            return

        embed = discord.Embed(title="Weekly Availability for Next Week", color=discord.Color.blue())
        for schedule in matching:
            day_with_date = f"{schedule['name']} ({schedule.get('date', 'No date')})"
            details = "\n".join(f"{time} = {self.emoji_mapping_reverse.get(time, '')}: {', '.join(users) if users else 'No one'}" for time, users in self.merge_manual(schedule).items())
            embed.add_field(name=day_with_date, value=details, inline=False)
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="daycal", description="Show availability and events for a given day.")
    async def daycal(self, interaction: discord.Interaction, day: str, ephemeral: bool = False):
        await interaction.response.defer(ephemeral=ephemeral)
        try:
            parsed_date = self.parse_date_input(day)
            day = parsed_date.strftime("%d-%m")
        except ValueError:
            await interaction.followup.send("Invalid date format!", ephemeral=True)
            return
        embed = self.get_daycal_embed(day)
        await interaction.followup.send(embed=embed, ephemeral=ephemeral)

    @app_commands.command(name="daycal_start", description="Start the auto-updating DayCal dashboard.")
    async def daycal_start(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        today_str = datetime.now(CET).strftime("%d-%m")
        embed = self.get_daycal_embed(today_str)
        msg = await interaction.channel.send(embed=embed)
        self.daycal_config.update({"channel_id": interaction.channel.id, "message_id": msg.id, "last_date": today_str})
        self.save_daycal_config()
        await interaction.followup.send("✅ DayCal dashboard started!", ephemeral=True)

    @app_commands.command(name="daycal_stop", description="Stop and remove the DayCal dashboard.")
    async def daycal_stop(self, interaction: discord.Interaction):
        if self.daycal_config.get("channel_id") and self.daycal_config.get("message_id"):
            try:
                channel = self.bot.get_channel(self.daycal_config["channel_id"])
                if channel:
                    msg = await channel.fetch_message(self.daycal_config["message_id"])
                    await msg.delete()
            except:
                pass
        self.daycal_config.update({"channel_id": None, "message_id": None, "last_date": None})
        self.save_daycal_config()
        await interaction.response.send_message("🛑 DayCal dashboard stopped.", ephemeral=True)

    @app_commands.command(name="events_list", description="Show all events with their IDs.")
    async def events_list(self, interaction: discord.Interaction, ephemeral: bool = True):
        await interaction.response.defer(ephemeral=ephemeral)
        lines = ["📅 **Scheduled Availabilities**"]
        if self.availability:
            sorted_schedules = sorted(self.availability.values(), key=lambda x: datetime.strptime(x['date'], "%d-%m") if x.get('date') else datetime.min)
            for data in sorted_schedules:
                lines.append(f"  ID: `{data.get('id', 'N/A')}` | **{data.get('name', 'N/A')}** ({data.get('date', 'No Date')})")
        else:
            lines.append("  *No scheduled availabilities.*")

        lines.append("\n" + "-"*40 + "\n")
        lines.append("🏒 **Game Confirmations**")
        if self.confirming:
            def game_sort_key(game):
                date_part = game.get('date') or "01-01"
                time_part = game.get('time') or "00:00"
                try:
                    return datetime.strptime(f"{date_part} {time_part}", "%d-%m %H:%M")
                except ValueError:
                    return datetime.min

            sorted_games = sorted(self.confirming.values(), key=game_sort_key)
            for data in sorted_games:
                icon = "✅" if data.get("confirmed") else "⏳"
                time_part = f" {data['time']}" if data.get('time') else ""
                silent_part = " · no poll" if data.get("silent") else ""
                lines.append(f"  {icon} ID: `{data.get('id', 'N/A')}` | **{data.get('event', 'N/A')} vs {data.get('team', 'N/A')}** ({data.get('date', 'No Date')}{time_part}){silent_part}")
        else:
            lines.append("  *No game confirmations.*")

        full_message = "\n".join(lines)
        if len(full_message) > 2000:
            full_message = full_message[:1990] + "..."
        await interaction.followup.send(full_message, ephemeral=ephemeral)

    @app_commands.command(name="confirm_game", description="Finalize a game and ping players.")
    @app_commands.describe(game_id="Pick a game confirmation (type to filter), or paste an ID")
    @app_commands.autocomplete(game_id=_confirm_game_choices)
    async def confirm_game(self, interaction: discord.Interaction, game_id: str):
        await interaction.response.defer(ephemeral=True)
        if game_id not in self.confirming:
            await interaction.followup.send(f"❌ Game ID `{game_id}` not found.", ephemeral=True)
            return
        game_data = self.confirming[game_id]
        game_data["confirmed"] = True

        self.save_confirming()
        # Confirming a same-day game after the reminder went out should add it
        # to the existing message instead of silently suppressing it.
        await self._ensure_day_reminder(
            game_id,
            now=datetime.now(CET),
            guild_id=interaction.guild.id if interaction.guild else None,
        )

        # Prepare display date with Day Name
        date_display = game_data.get('date')
        if date_display:
            try:
                dt = self.parse_date_input(date_display)
                date_display = f"{dt.strftime('%A')} ({date_display})"
            except:
                pass

        # Notify users via DM
        channel_id = game_data.get("channel_id")
        message_id = game_data.get("message_id")
        if channel_id and message_id:
            try:
                channel = self.bot.get_channel(channel_id)
                if channel:
                    msg = await channel.fetch_message(message_id)
                    users_to_notify = set()
                    for reaction in msg.reactions:
                        async for user in reaction.users():
                            if not user.bot:
                                users_to_notify.add(user)

                    day_embed = None
                    if game_data.get("date"):
                        day_embed = self.get_daycal_embed(game_data["date"])

                    dm_content = (
                        f"🚨 **GAME CONFIRMED!** 🚨\n"
                        f"🆚 **{game_data.get('event')} vs {game_data.get('team')}**\n"
                        f"📅 **{date_display}**\n"
                        f"⏰ **{game_data.get('time')}**"
                    )

                    for user in users_to_notify:
                        try:
                            await user.send(content=dm_content, embed=day_embed)
                        except discord.Forbidden:
                            pass
                        except Exception as e:
                            print(f"Failed to DM {user}: {e}")
            except Exception as e:
                print(f"Error during confirmation DM process: {e}")

        announcement = await interaction.channel.send(self._ping_text(f"🚨 **GAME CONFIRMED!** **{game_data.get('event')} vs {game_data.get('team')}** on **{date_display}** at **{game_data.get('time')}**!"))
        self._record_announcement(game_data, announcement)
        self.save_confirming()
        await interaction.followup.send(f"✅ Game confirmed for **{date_display}**!", ephemeral=True)

    @app_commands.command(name="clear", description="Clear an event by ID.")
    @app_commands.describe(event_id="Pick an event (type to filter), or paste an ID")
    @app_commands.autocomplete(event_id=_event_id_choices)
    async def clear(self, interaction: discord.Interaction, event_id: str):
        await interaction.response.defer(ephemeral=True)
        # Check Availability
        target_msg_id = next((k for k, v in self.availability.items() if v.get("id") == event_id), None)
        if target_msg_id:
            data = self.availability[target_msg_id]
            await self._delete_tracked_messages(
                data, self._message_reference_counts(),
                channel_id=data.get("channel_id"), message_key=target_msg_id,
            )
            del self.availability[target_msg_id]
            self.save_data()
            await interaction.followup.send(f"✅ Scheduled event `{event_id}` cleared.", ephemeral=True)
            return

        # Check Confirming
        if event_id in self.confirming:
            data = self.confirming[event_id]
            # Keep a visible cancellation note if the day reminder is already out.
            await self._cancel_game_in_day_reminders(event_id, data)
            await self._delete_tracked_messages(
                data, self._message_reference_counts(),
                channel_id=data.get("channel_id"),
            )
            del self.confirming[event_id]
            self.save_confirming()
            await interaction.followup.send(f"✅ Game confirmation `{event_id}` cleared.", ephemeral=True)
            return

        await interaction.followup.send(f"❌ Event ID `{event_id}` not found.", ephemeral=True)

    @app_commands.command(name="edit_event", description="Edit the date, time, team, event name, or manually added players of an existing event.")
    @app_commands.describe(
        event_id="Pick an event (type to filter), or paste an ID (see /events_list)",
        date="New date (today, tomorrow, DD or DD-MM)",
        time="New time (HH or HH:mm)",
        team="New opponent team",
        event="New event or competition name",
        available="Players to add as available (mentions or names)",
        maybe="Players to add as maybe (game confirmations only)",
        unavailable="Players to add as unavailable (mentions or names)",
        ping="Post the role ping message (default: yes)",
    )
    @app_commands.autocomplete(event_id=_event_id_choices)
    async def edit_event(self, interaction: discord.Interaction, event_id: str, date: str = None, time: str = None,
                         team: str = None, event: str = None,
                         available: str = None, maybe: str = None, unavailable: str = None,
                         ping: bool = True):
        await interaction.response.defer(ephemeral = True)
        old_day = self._stored_event_date(self.confirming[event_id]) if event_id in self.confirming else None
        formatted_date = None
        formatted_year = None
        if date:
            try:
                parsed = self.parse_date_input(date)
                formatted_date = parsed.strftime("%d-%m")
                formatted_year = parsed.year
            except ValueError:
                await interaction.followup.send("❌ Invalid date format!", ephemeral=True)
                return
        formatted_time = None
        if time:
            if time.isdigit() and len(time) <= 2:
                time = f"{time}:00"

            try:
                datetime.strptime(time, "%H:%M")
                formatted_time = time
            except ValueError:
                await interaction.followup.send("❌ Invalid time format! Use HH or HH:mm", ephemeral=True)
                return

        has_manual = bool(available or maybe or unavailable)

        if not formatted_date and not formatted_time and not team and not event and not has_manual:
            await interaction.followup.send("❌ Provide a new date, time, team, event name, or player list.", ephemeral=True)
            return

        # Check Availability
        target_msg_id = next((k for k, v in self.availability.items() if v.get("id") == event_id), None)
        if target_msg_id:
            data = self.availability[target_msg_id]
            warnings = []
            if formatted_time:
                warnings.append("⚠️ Scheduling events do not support specific times.")

            changes = []
            if formatted_date:
                data["date"] = formatted_date
                data["year"] = formatted_year
                changes.append(f"Date: {formatted_date}")
            if event:
                data["event"] = event
                changes.append(f"Event: {event}")

            if has_manual:
                if maybe:
                    warnings.append("⚠️ `maybe` isn't supported for day availability events and was ignored.")
                parsed, duplicates = await self.build_manual_lists(
                    interaction.guild,
                    {"Available": available, "Unavailable": unavailable},
                )
                available_names = parsed.get("Available", [])
                unavailable_names = parsed.get("Unavailable", [])

                # For day events, "available" means every time slot (like 🌟).
                additions = {
                    slot: list(available_names)
                    for slot in self.emoji_mapping.values()
                    if slot != "Unavailable"
                }
                additions["Unavailable"] = list(unavailable_names)

                data.setdefault("manual", {})
                self._merge_manual_lists(data["manual"], additions)
                added_count = len(available_names) + len(unavailable_names)
                if added_count:
                    changes.append(
                        f"Manual players: +{len(available_names)} available, +{len(unavailable_names)} unavailable"
                    )
                if duplicates:
                    warnings.append(f"⚠️ Ignored duplicate player(s): {', '.join(duplicates)}")

            if changes:
                self.save_data()
                await self.update_message(int(target_msg_id))
                channel = self.bot.get_channel(data["channel_id"])
                if channel and ping:
                    if data.get("ping_message_id"):
                        try:
                            ping_msg = await channel.fetch_message(data["ping_message_id"])
                            await ping_msg.edit(content=self._ping_text(f"{data.get('event', '')} '{data.get('name', '')}' scheduled for {data.get('date', '')}!"))
                        except: pass
                    change_msg = await channel.send(self._ping_text(f"**{data.get('event', '')} {data.get('name', '')}** updated! {', '.join(changes)}."))
                    self._record_announcement(data, change_msg)
                    self.save_data()
                lines = [f"✅ Event `{event_id}` updated."] + warnings
                if not ping:
                    lines.append("🤫 No role ping was sent.")
                await interaction.followup.send("\n".join(lines), ephemeral=True)
            else:
                lines = ["⚠️ No valid changes provided for this event type."] + warnings
                await interaction.followup.send("\n".join(lines), ephemeral=True)
            return

        # Check Confirming
        if event_id in self.confirming:
            data = self.confirming[event_id]
            warnings = []
            changes = []
            if formatted_date:
                data["date"] = formatted_date
                data["year"] = formatted_year
                changes.append(f"Date: {formatted_date}")
            if formatted_time:
                data["time"] = formatted_time
                changes.append(f"Time: {formatted_time}")
            if team:
                data["team"] = team
                changes.append(f"Team: {team}")
            if event:
                data["event"] = event
                changes.append(f"Event: {event}")

            if has_manual:
                additions, duplicates = await self.build_manual_lists(
                    interaction.guild,
                    {"Available": available, "Not Sure": maybe, "Not Available": unavailable},
                )
                data.setdefault("manual", {})
                self._merge_manual_lists(data["manual"], additions)

                added_count = sum(len(names) for names in additions.values())
                if added_count:
                    summary = " · ".join(
                        f"{status}: +{len(names)}"
                        for status, names in additions.items()
                        if names
                    )
                    changes.append(f"Manual players ({summary})")
                if duplicates:
                    warnings.append(f"⚠️ Ignored duplicate player(s): {', '.join(duplicates)}")

            if changes:
                self.save_confirming()
                new_day = self._stored_event_date(data)
                if new_day and old_day != new_day:
                    # The game moved to another day: take it off the old reminder
                    # and let the usual day-of logic create it on the new day.
                    await self._remove_game_from_day_reminders(event_id)
                    await self._ensure_day_reminder(
                        event_id,
                        guild_id=interaction.guild.id if interaction.guild else None,
                    )
                else:
                    await self._refresh_day_reminder_for_game(event_id)
                    if self._find_day_reminder(event_id)[1] is None:
                        await self._ensure_day_reminder(
                            event_id,
                            guild_id=interaction.guild.id if interaction.guild else None,
                        )
                if data.get("message_id"):
                    await self.update_message(data["message_id"])
                # Silent (manually added) games and ping=False don't post public pings.
                if not data.get("silent") and ping:
                    channel = self.bot.get_channel(data["channel_id"])
                    if channel:
                        change_msg = await channel.send(self._ping_text(f"**{data.get('event', '')} vs {data.get('team', '')}** changed! {', '.join(changes)}."))
                        self._record_announcement(data, change_msg)
                        self.save_confirming()
                lines = [f"✅ Game `{event_id}` updated."] + warnings
                if not ping:
                    lines.append("🤫 No role ping was sent.")
                await interaction.followup.send("\n".join(lines), ephemeral=True)
            else:
                lines = ["⚠️ No valid changes provided for this event type."] + warnings
                await interaction.followup.send("\n".join(lines), ephemeral=True)
            return

        await interaction.followup.send(f"❌ Event ID `{event_id}` not found.", ephemeral=True)

    @app_commands.command(name="clear_all", description="Clear all data.")
    async def clear_all(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        self.availability.clear()
        self.confirming.clear()
        for key, entry in list(self.day_reminders.items()):
            empty_entry = dict(entry)
            empty_entry["games"] = {}
            await self._sync_day_reminder_message(key, empty_entry)
        self.save_data()
        self.save_confirming()
        await interaction.followup.send("All data cleared.", ephemeral=True)

    @app_commands.command(name="debug_daycal_test", description="Simulate a day change to test auto-update.")
    async def debug_daycal_test(self, interaction: discord.Interaction):
        if not self.daycal_config.get("channel_id") or not self.daycal_config.get("message_id"):
            await interaction.response.send_message("❌ DayCal is not running.", ephemeral=True)
            return
        await interaction.response.send_message("🔄 Simulating day change...", ephemeral=True)
        tomorrow = (datetime.now(CET) + timedelta(days=1)).strftime("%d-%m")
        self.daycal_config["last_date"] = tomorrow
        self.save_daycal_config()
        channel = self.bot.get_channel(self.daycal_config["channel_id"])
        if channel:
            try:
                msg = await channel.fetch_message(self.daycal_config["message_id"])
                embed = self.get_daycal_embed(tomorrow)
                await msg.edit(embed=embed)
            except discord.NotFound: pass
        await asyncio.sleep(5)
        await self.update_daycal_dashboard()

async def setup(bot):
    await bot.add_cog(Scheduling(bot))
