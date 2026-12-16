import discord
import asyncio
import json
import os
import hashlib
import aiohttp
from discord.ext import commands, tasks
from discord import app_commands
from datetime import datetime, date
from zoneinfo import ZoneInfo

# Constants
CET = ZoneInfo("Europe/Paris")
FIXTURES_CONFIG_FILE = "fixtures_config.json"
EUSL_BASE = "https://euslservices.com"
EUSL_TEAM_SLUG = os.getenv("EUSL_TEAM_SLUG", "jersey-hockey-team")
CACHE_TTL_SECONDS = 600
# Discord embed field values are limited to 1024 characters; the fixtures
# dashboard trims oldest entries only when that limit would be exceeded.


# =========================
# EUSL DATA (turbo-stream)
# =========================
# The EUSL site is a React Router app. Its match data is served at
# /teams/<slug>/matches.data using the turbo-stream wire format: a flat list
# of values where objects reference other entries by index. The decoder below
# turns that back into ordinary Python data.
HOLE = -1
NAN = -2
NEG_INF = -3
NEG_ZERO = -4
NULL = -5
POS_INF = -6
UNDEFINED = -7


class _TurboStreamDecoder:
    def __init__(self, values):
        self.values = values
        self.memo = {}

    def decode(self, index):
        if index in self.memo:
            return self.memo[index]
        if index in (NULL, UNDEFINED):
            return None
        if index == HOLE:
            return None
        if index == NAN:
            return float("nan")
        if index == NEG_INF:
            return float("-inf")
        if index == POS_INF:
            return float("inf")
        if index == NEG_ZERO:
            return 0

        value = self.values[index]

        if isinstance(value, dict):
            obj = {}
            self.memo[index] = obj
            for raw_key, raw_value in value.items():
                key = self.decode(int(raw_key[1:]))
                obj[key] = self.decode(raw_value)
            return obj

        if isinstance(value, list):
            if value and isinstance(value[0], str):
                tag, rest = value[0], value[1:]
                if tag in ("D", "U", "B", "R", "E", "Y"):
                    obj = rest[0] if len(rest) == 1 else rest
                    self.memo[index] = obj
                    return obj
                if tag == "Z" or tag == "P":
                    obj = self.decode(rest[0]) if rest else None
                    self.memo[index] = obj
                    return obj
                if tag == "S":
                    obj = set()
                    self.memo[index] = obj
                    for item in rest:
                        obj.add(self.decode(item))
                    return obj
                if tag == "M":
                    obj = {}
                    self.memo[index] = obj
                    for i in range(0, len(rest) - 1, 2):
                        obj[self.decode(rest[i])] = self.decode(rest[i + 1])
                    return obj
                if tag == "N":
                    obj = {}
                    self.memo[index] = obj
                    if rest and isinstance(rest[0], dict):
                        for raw_key, raw_value in rest[0].items():
                            obj[self.decode(int(raw_key[1:]))] = self.decode(raw_value)
                    return obj
                # Unknown tag: return as a plain list so we never crash.
                return value

            result = []
            self.memo[index] = result
            for item in value:
                result.append(self.decode(item))
            return result

        self.memo[index] = value
        return value


def decode_turbo_stream(raw):
    """Decode a React Router single-fetch (turbo-stream) response body."""
    values = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        chunk = json.loads(line)
        if isinstance(chunk, list):
            values.extend(chunk)
        else:
            values.append(chunk)
    if not values:
        raise ValueError("Empty EUSL response")
    return _TurboStreamDecoder(values).decode(0)


def _extract_match_data(decoded):
    """Pull the team-matches route payload out of the decoded response."""
    def _normalize(data):
        # Newer EUSL responses expose all matches in `fixtures`/`open` and no
        # `next` list. Derive `next` (upcoming, unplayed) so the rest of the cog
        # can keep using the same shape.
        if "next" not in data:
            fixtures = data.get("fixtures") or []
            open_matches = data.get("open") or []
            upcoming = []
            seen = set()
            for match in list(open_matches) + list(fixtures):
                if not isinstance(match, dict):
                    continue
                match_id = match.get("id")
                if match_id in seen:
                    continue
                seen.add(match_id)
                played = (
                    match.get("outcome") == "played"
                    or (
                        match.get("homeScore") is not None
                        and match.get("awayScore") is not None
                    )
                )
                if played:
                    continue
                upcoming.append(match)

            def sort_key(m):
                scheduled = m.get("scheduledAt") or ""
                deadline = m.get("deadlineAt") or ""
                week = m.get("week")
                # Scheduled matches first, then by soonest known date, then week.
                return (
                    0 if scheduled else 1,
                    scheduled or deadline or "9999",
                    week if isinstance(week, int) else 9999,
                    m.get("id") or 0,
                )

            upcoming.sort(key=sort_key)
            data["next"] = upcoming
        return data

    def _looks_like_match_data(value):
        return (
            isinstance(value, dict)
            and "team" in value
            and ("next" in value or "fixtures" in value)
        )

    if isinstance(decoded, dict):
        for key, value in decoded.items():
            if key.startswith("routes/") and isinstance(value, dict):
                data = value.get("data")
                if _looks_like_match_data(data):
                    return _normalize(data)
        # Fallback: sometimes the route key changes shape.
        for value in decoded.values():
            if isinstance(value, dict):
                data = value.get("data")
                if _looks_like_match_data(data):
                    return _normalize(data)
                if _looks_like_match_data(value):
                    return _normalize(value)
    raise ValueError("Could not find fixture data in the EUSL response")


# =========================
# COG
# =========================
class Season(commands.Cog):
    """EUSL fixtures and results, synced automatically from euslservices.com."""

    def __init__(self, bot):
        self.bot = bot
        self.team_slug = EUSL_TEAM_SLUG
        self._cache = None
        self._cache_at = 0.0
        self.fixtures_config = self.load_fixtures_config()
        self.fixtures_loop.start()

    def cog_unload(self):
        self.fixtures_loop.cancel()

    async def cog_load(self):
        # Warm the cache and print a clear line so deployment logs show whether
        # the bot host can reach EUSL.
        asyncio.get_running_loop().create_task(self._warm_cache())

    async def _warm_cache(self):
        try:
            await self.bot.wait_until_ready()
            data = await self.get_data(force=True)
            team = (data.get("team") or {}).get("name", "team")
            print(
                f"🏒 EUSL fixtures loaded for {team}: "
                f"{len(data.get('next') or [])} upcoming / {len(self._played_matches(data))} played."
            )
        except Exception as e:
            print(f"❌ EUSL fixtures prefetch failed: {type(e).__name__}: {e}")

    # ---------- config ----------
    def load_fixtures_config(self):
        if not os.path.exists(FIXTURES_CONFIG_FILE):
            with open(FIXTURES_CONFIG_FILE, "w") as f:
                json.dump({}, f, indent=4)
            return {}
        try:
            with open(FIXTURES_CONFIG_FILE, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}

    def save_fixtures_config(self):
        with open(FIXTURES_CONFIG_FILE, "w") as f:
            json.dump(self.fixtures_config, f, indent=4)

    # ---------- permissions ----------
    async def _can_manage(self, interaction: discord.Interaction):
        if interaction.guild is None:
            return False
        try:
            if interaction.user.guild_permissions.manage_guild:
                return True
        except AttributeError:
            pass
        try:
            return await self.bot.is_owner(interaction.user)
        except Exception:
            return False

    # ---------- fetching ----------
    async def _fetch_data(self):
        url = f"{EUSL_BASE}/teams/{self.team_slug}/matches.data"
        headers = {
            "User-Agent": "AvailabilityBot/2.0 (+Discord)",
            "Accept": "text/x-script",
        }
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers) as response:
                if response.status != 200:
                    raise RuntimeError(f"EUSL returned HTTP {response.status}")
                raw = await response.text()
        return _extract_match_data(decode_turbo_stream(raw))

    async def get_data(self, force=False):
        """Return cached fixture data, refreshing it when stale."""
        import time

        now = time.monotonic()
        if not force and self._cache and (now - self._cache_at) < CACHE_TTL_SECONDS:
            return self._cache
        data = await self._fetch_data()
        self._cache = data
        self._cache_at = now
        return data

    # ---------- formatting ----------
    @staticmethod
    def _short_date(value):
        return f"{value:%a} {value.day} {value:%b}"

    def _deadline(self, match):
        raw = match.get("deadlineAt")
        if not raw:
            return None
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None

    def _scheduled(self, match):
        raw = match.get("scheduledAt")
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(CET)
        except ValueError:
            return None

    @staticmethod
    def _as_cet(raw):
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(CET)
        except ValueError:
            return None

    def _played_on(self, match):
        """Date the match was played (confirmation time, else scheduled date)."""
        return self._as_cet(match.get("confirmedAt")) or self._scheduled(match)

    def _is_home(self, match, slug):
        home = (match.get("home") or {}).get("team") or {}
        return home.get("slug") == slug

    def _played_matches(self, data):
        """Played matches, from either the old or the new EUSL payload shape."""
        played = data.get("played")
        if isinstance(played, list):
            return list(played)
        # Newer EUSL responses expose "played" as a count and put every match
        # (played and upcoming) in "fixtures".
        fixtures = data.get("fixtures")
        if isinstance(fixtures, list):
            matches = [
                match for match in fixtures
                if isinstance(match, dict)
                and (
                    match.get("outcome") == "played"
                    or (
                        match.get("homeScore") is not None
                        and match.get("awayScore") is not None
                    )
                )
            ]
            matches.sort(key=lambda m: self._played_on(m) or datetime.min.replace(tzinfo=CET))
            return matches
        return []

    def _opponent(self, match, slug):
        side = match.get("away") if self._is_home(match, slug) else match.get("home")
        side = side or {}
        return side.get("displayName") or (side.get("team") or {}).get("name") or "Unknown"

    def _competition(self, match):
        stage = match.get("stage") or {}
        return stage.get("competition") or "EUSL"

    def _match_sort_date(self, match):
        """Date used for ordering: played date for results, scheduled/deadline for fixtures."""
        is_played = (
            match.get("outcome") == "played"
            or (
                match.get("homeScore") is not None
                and match.get("awayScore") is not None
            )
        )
        if is_played:
            played = self._played_on(match)
            return played.date() if played else date.max
        scheduled = self._scheduled(match)
        if scheduled:
            return scheduled.date()
        return self._deadline(match) or date.max

    def _fixture_line(self, match, slug):
        home = self._is_home(match, slug)
        opponent = self._opponent(match, slug)
        venue = "Home vs" if home else "Away at"

        scheduled = self._scheduled(match)
        if scheduled:
            when = f"✅ **{self._short_date(scheduled)} {scheduled:%H:%M}**"
        elif match.get("outcome") == "played":
            when = "🏁 match played"
        else:
            deadline = self._deadline(match)
            when = f"⏳ schedule by **{self._short_date(deadline)}**" if deadline else "⏳ not scheduled"

        return f"{when} · {venue} {opponent}"

    def _fixture_label(self, match, slug):
        """Compact one-line label for autocomplete."""
        home = self._is_home(match, slug)
        opponent = self._opponent(match, slug)
        venue = "Home vs" if home else "Away at"
        scheduled = self._scheduled(match)
        if scheduled:
            when = f"{self._short_date(scheduled)} {scheduled:%H:%M}"
        else:
            deadline = self._deadline(match)
            when = f"by {self._short_date(deadline)}" if deadline else "date TBD"
        return f"{venue} {opponent} · {when} · {self._competition(match)}"

    def _score_line(self, match, slug):
        home_score = match.get("homeScore")
        away_score = match.get("awayScore")
        if home_score is None or away_score is None:
            return None
        home = self._is_home(match, slug)
        ours = home_score if home else away_score
        theirs = away_score if home else home_score
        if ours > theirs:
            marker = "✅ **W**"
        elif ours < theirs:
            marker = "❌ **L**"
        else:
            marker = "➖ **D**"
        played = self._played_on(match)
        when = f"{self._short_date(played)}" if played else ""
        opponent = self._opponent(match, slug)
        venue = "vs" if home else "at"
        line = f"{marker} **{ours}–{theirs}** {venue} {opponent}"
        if when:
            line += f" · {when}"
        return line

    def _result_line(self, match, slug):
        """Result entry kept in the fixtures dashboard once a match is played."""
        home_score = match.get("homeScore")
        away_score = match.get("awayScore")
        if home_score is None or away_score is None:
            return None
        home = self._is_home(match, slug)
        ours = home_score if home else away_score
        theirs = away_score if home else home_score
        if ours > theirs:
            marker = "✅ **W**"
        elif ours < theirs:
            marker = "❌ **L**"
        else:
            marker = "➖ **D**"
        opponent = self._opponent(match, slug)
        venue = "vs" if home else "at"
        played = self._played_on(match)
        suffix = f" · played {self._short_date(played)}" if played else ""
        return f"🏁 {marker} **{ours}–{theirs}** {venue} {opponent}{suffix}"

    def build_fixtures_embed(self, data):
        team = data.get("team") or {}
        slug = team.get("slug") or self.team_slug
        team_name = team.get("name") or "Our team"
        embed = discord.Embed(
            title=f"🏒 {team_name} · Fixtures & Results",
            url=f"{EUSL_BASE}/teams/{slug}/matches",
            color=discord.Color.blue(),
        )

        record = data.get("record") or {}
        played_count = sum(int(record.get(k) or 0) for k in ("W", "L", "D"))
        if played_count:
            embed.description = (
                f"Record: **{record.get('W', 0)}W – {record.get('L', 0)}L – {record.get('D', 0)}D**"
            )

        upcoming = data.get("next") or []
        played = self._played_matches(data)

        groups = {}
        for match in played:
            groups.setdefault(self._competition(match), []).append(match)
        for match in upcoming:
            groups.setdefault(self._competition(match), []).append(match)

        if not groups:
            embed.add_field(
                name="Upcoming",
                value="No fixtures left this season.",
                inline=False,
            )
        for competition, entries in groups.items():
            # Order by played date / deadline (or scheduled date) so the
            # timeline reads chronologically instead of results-then-fixtures.
            entries.sort(key=self._match_sort_date)

            lines = []
            for match in entries:
                is_played = (
                    match.get("outcome") == "played"
                    or (
                        match.get("homeScore") is not None
                        and match.get("awayScore") is not None
                    )
                )
                line = self._result_line(match, slug) if is_played else self._fixture_line(match, slug)
                if line:
                    lines.append(line)

            # Discord embed fields cap at 1024 chars. Trim oldest entries first
            # (keep the most recent/relevant end of the timeline) if needed.
            hidden = 0
            value = "\n".join(lines)
            while len(value) > 1024 and len(lines) > 1:
                hidden += 1
                lines = lines[1:]
                note = f"… +{hidden} earlier match(es) omitted"
                value = note + "\n" + "\n".join(lines)
            if len(value) > 1024:
                value = value[:1020] + "…"

            embed.add_field(name=f"🏆 {competition}", value=value, inline=False)

        embed.set_footer(
            text=f"EUSL · {team_name} · updated {datetime.now(CET):%H:%M} CET"
        )
        return embed

    def build_results_embed(self, data, limit=10):
        team = data.get("team") or {}
        slug = team.get("slug") or self.team_slug
        team_name = team.get("name") or "Our team"
        embed = discord.Embed(
            title=f"🏒 {team_name} · Results",
            url=f"{EUSL_BASE}/teams/{slug}/matches",
            color=discord.Color.green(),
        )

        played = self._played_matches(data)
        played.reverse()

        lines = []
        for match in played[:limit]:
            line = self._score_line(match, slug)
            if line:
                lines.append(line)

        if not lines:
            embed.description = "No results yet — the season's first match hasn't been played."
        else:
            embed.description = "\n".join(lines)

        record = data.get("record") or {}
        if any(int(record.get(k) or 0) for k in ("W", "L", "D")):
            embed.set_footer(
                text=f"Record: {record.get('W', 0)}W – {record.get('L', 0)}L – {record.get('D', 0)}D"
            )
        return embed

    @staticmethod
    def _embed_hash(embed):
        return hashlib.sha256(
            json.dumps(embed.to_dict(), sort_keys=True, default=str).encode()
        ).hexdigest()

    # ---------- commands ----------
    @app_commands.command(name="fixtures", description="Show upcoming EUSL fixtures (synced automatically).")
    @app_commands.describe(
        ephemeral="Only show the fixtures to you",
        refresh="Ignore the cache and fetch the latest data",
    )
    async def fixtures(self, interaction: discord.Interaction, ephemeral: bool = False, refresh: bool = False):
        await interaction.response.defer(ephemeral=ephemeral)
        try:
            data = await self.get_data(force=refresh)
        except Exception as e:
            print(f"❌ EUSL fixtures fetch failed: {type(e).__name__}: {e}")
            await interaction.followup.send(
                "❌ Couldn't reach EUSL right now. Try again in a minute.", ephemeral=True
            )
            return
        await interaction.followup.send(embed=self.build_fixtures_embed(data), ephemeral=ephemeral)

    @app_commands.command(name="results", description="Show recent EUSL results (synced automatically).")
    @app_commands.describe(
        count="How many recent results to show (default 10)",
        ephemeral="Only show the results to you",
    )
    async def results(self, interaction: discord.Interaction, count: int = 10, ephemeral: bool = False):
        await interaction.response.defer(ephemeral=ephemeral)
        try:
            data = await self.get_data()
        except Exception as e:
            print(f"❌ EUSL results fetch failed: {type(e).__name__}: {e}")
            await interaction.followup.send(
                "❌ Couldn't reach EUSL right now. Try again in a minute.", ephemeral=True
            )
            return
        await interaction.followup.send(
            embed=self.build_results_embed(data, limit=max(1, min(count, 25))),
            ephemeral=ephemeral,
        )

    async def _fixture_choices(self, interaction: discord.Interaction, current: str):
        try:
            data = await self.get_data()
        except Exception:
            return []
        slug = (data.get("team") or {}).get("slug") or self.team_slug
        choices = []
        for match in data.get("next") or []:
            label = self._fixture_label(match, slug)
            choices.append(
                app_commands.Choice(name=label[:100], value=str(match.get("id")))
            )
        needle = (current or "").lower().strip()
        if needle:
            choices = [c for c in choices if needle in c.name.lower()]
        return choices[:25]

    @app_commands.command(
        name="fixture_schedule",
        description="Start a confirmation poll from a real EUSL fixture.",
    )
    @app_commands.describe(
        fixture="Pick one of the upcoming EUSL fixtures",
        date="Game date (today, tomorrow, DD or DD-MM)",
        time="Game time (HH or HH:mm)",
        ping="Post the role ping message (default: yes)",
    )
    @app_commands.autocomplete(fixture=_fixture_choices)
    async def fixture_schedule(
        self,
        interaction: discord.Interaction,
        fixture: str,
        date: str = None,
        time: str = None,
        ping: bool = True,
    ):
        await interaction.response.defer(ephemeral=True)
        if interaction.guild is None:
            await interaction.followup.send("❌ This command can only be used in a server.", ephemeral=True)
            return

        scheduling = self.bot.get_cog("Scheduling")
        if scheduling is None:
            await interaction.followup.send("❌ The scheduling cog isn't loaded.", ephemeral=True)
            return

        try:
            data = await self.get_data()
        except Exception as e:
            print(f"❌ EUSL fixture lookup failed: {type(e).__name__}: {e}")
            await interaction.followup.send(
                "❌ Couldn't reach EUSL right now. Try again in a minute.", ephemeral=True
            )
            return

        slug = (data.get("team") or {}).get("slug") or self.team_slug
        match = next(
            (m for m in (data.get("next") or []) if str(m.get("id")) == str(fixture)),
            None,
        )
        if match is None:
            await interaction.followup.send(
                "❌ That fixture wasn't found. It may already be played or rescheduled — run `/fixtures` to refresh.",
                ephemeral=True,
            )
            return

        formatted_date = ""
        display_date = ""
        if date:
            try:
                parsed_date = scheduling.parse_date_input(date)
                formatted_date = parsed_date.strftime("%d-%m")
                display_date = f"{parsed_date.strftime('%A')} ({formatted_date})"
                if parsed_date.date() == datetime.now(CET).date():
                    display_date += " (Today)"
            except ValueError:
                await interaction.followup.send("❌ Invalid date format! Use today, tomorrow, DD or DD-MM.", ephemeral=True)
                return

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

        event = f"EUSL {self._competition(match)}"
        opponent = self._opponent(match, slug)
        deadline = self._deadline(match)
        footer = f"EUSL · Week {match.get('week')}"
        if deadline:
            footer += f" · schedule by {self._short_date(deadline)}"

        game_id = await scheduling.post_confirmation(
            interaction.channel,
            event,
            opponent,
            formatted_date,
            display_date,
            formatted_time,
            interaction.user.id,
            footer=footer,
            ping=ping,
        )

        message = f"✅ Confirmation posted for **{event} vs {opponent}** with ID `{game_id}`."
        if not ping:
            message += "\n🤫 No role ping was sent."
        if deadline:
            message += f"\n📅 EUSL deadline for this match: **{self._short_date(deadline)}**."
        await interaction.followup.send(message, ephemeral=True)

    @app_commands.command(
        name="fixtures_post",
        description="Post a permanently auto-updating EUSL fixtures message.",
    )
    @app_commands.describe(channel="Channel to post in (defaults to this channel)")
    async def fixtures_post(self, interaction: discord.Interaction, channel: discord.TextChannel = None):
        if not await self._can_manage(interaction):
            await interaction.response.send_message(
                "❌ You need the **Manage Server** permission (or bot-owner access) to set this up.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)

        target = channel or interaction.channel
        try:
            data = await self.get_data(force=True)
        except Exception as e:
            print(f"❌ EUSL dashboard fetch failed: {type(e).__name__}: {e}")
            await interaction.followup.send(
                "❌ Couldn't reach EUSL right now. Try again in a minute.", ephemeral=True
            )
            return

        embed = self.build_fixtures_embed(data)
        try:
            message = await target.send(embed=embed)
        except discord.Forbidden:
            await interaction.followup.send(
                f"❌ I can't post in {target.mention}. Check my channel permissions.", ephemeral=True
            )
            return

        self.fixtures_config[str(interaction.guild.id)] = {
            "channel_id": target.id,
            "message_id": message.id,
            "hash": self._embed_hash(embed),
        }
        self.save_fixtures_config()
        await interaction.followup.send(
            f"✅ Fixtures dashboard posted in {target.mention}. It refreshes automatically every 24 hours; use `/fixtures_sync` to update it now.",
            ephemeral=True,
        )

    @app_commands.command(
        name="fixtures_stop",
        description="Stop auto-updating the fixtures message for this server.",
    )
    @app_commands.describe(delete_message="Also delete the fixtures message")
    async def fixtures_stop(self, interaction: discord.Interaction, delete_message: bool = False):
        if not await self._can_manage(interaction):
            await interaction.response.send_message(
                "❌ You need the **Manage Server** permission (or bot-owner access) to change this.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)

        config = self.fixtures_config.pop(str(interaction.guild.id), None)
        if not config:
            await interaction.followup.send(
                "ℹ️ No auto-updating fixtures message is configured for this server.",
                ephemeral=True,
            )
            return

        self.save_fixtures_config()

        if delete_message and config.get("message_id"):
            channel = self.bot.get_channel(config.get("channel_id"))
            if channel:
                try:
                    message = await channel.fetch_message(config["message_id"])
                    await message.delete()
                except (discord.NotFound, discord.Forbidden):
                    pass

        await interaction.followup.send(
            "✅ Fixtures message will no longer update automatically.", ephemeral=True
        )

    # ---------- refresh ----------
    async def _refresh_dashboards(self, guild_ids=None, force_edit=False):
        """Fetch EUSL once and update the configured fixtures messages.

        Returns a stats dict, or None if EUSL couldn't be reached.
        """
        targets = [
            guild_id
            for guild_id in (guild_ids or list(self.fixtures_config))
            if guild_id in self.fixtures_config
        ]
        if not targets:
            return {"updated": 0, "unchanged": 0, "failed": 0}

        try:
            data = await self.get_data(force=True)
        except Exception as e:
            print(f"❌ EUSL dashboard refresh failed: {type(e).__name__}: {e}")
            return None

        embed = self.build_fixtures_embed(data)
        fingerprint = self._embed_hash(embed)
        stats = {"updated": 0, "unchanged": 0, "failed": 0}
        changed = False

        for guild_id in targets:
            config = self.fixtures_config[guild_id]
            if not force_edit and config.get("hash") == fingerprint:
                stats["unchanged"] += 1
                continue

            channel = self.bot.get_channel(config.get("channel_id"))
            if channel is None:
                stats["failed"] += 1
                continue

            message = None
            if config.get("message_id"):
                try:
                    message = await channel.fetch_message(config["message_id"])
                except discord.NotFound:
                    message = None
                except discord.Forbidden:
                    stats["failed"] += 1
                    continue

            try:
                if message is None:
                    message = await channel.send(embed=embed)
                    config["message_id"] = message.id
                else:
                    await message.edit(embed=embed)
                config["hash"] = fingerprint
                changed = True
                stats["updated"] += 1
            except discord.HTTPException as e:
                print(f"⚠️ Could not update fixtures message in guild {guild_id}: {e}")
                stats["failed"] += 1

        if changed:
            self.save_fixtures_config()
        if stats["updated"]:
            print(f"🔄 Synced EUSL fixtures dashboard(s): {stats['updated']} updated.")
        return stats

    @app_commands.command(
        name="fixtures_sync",
        description="Refresh the auto-updating fixtures message right now.",
    )
    async def fixtures_sync(self, interaction: discord.Interaction):
        if not await self._can_manage(interaction):
            await interaction.response.send_message(
                "❌ You need the **Manage Server** permission (or bot-owner access) to do this.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)

        guild_id = str(interaction.guild.id)
        if guild_id not in self.fixtures_config:
            await interaction.followup.send(
                "ℹ️ No auto-updating fixtures message is set up here. Use `/fixtures_post` first.",
                ephemeral=True,
            )
            return

        stats = await self._refresh_dashboards(guild_ids=[guild_id], force_edit=True)
        if stats is None:
            await interaction.followup.send(
                "❌ Couldn't reach EUSL right now. Try again in a minute.", ephemeral=True
            )
            return
        if stats["failed"] and not stats["updated"]:
            await interaction.followup.send(
                "⚠️ Couldn't update the fixtures message. Check that I can see and edit it in that channel.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            "✅ Fixtures message synced with EUSL.", ephemeral=True
        )

    # ---------- background refresh ----------
    @tasks.loop(hours=24)
    async def fixtures_loop(self):
        await self.bot.wait_until_ready()
        await self._refresh_dashboards()


async def setup(bot):
    await bot.add_cog(Season(bot))
