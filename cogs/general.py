import discord
from discord.ext import commands
from discord import app_commands
import asyncio
import hashlib
import json

class General(commands.Cog):
    """
    Cog for general bot commands like help and admin utilities.
    """
    def __init__(self, bot):
        self.bot = bot

    def _tree_fingerprint(self):
        """Stable hash of the slash-command definitions.

        Used to skip a Discord command sync when a cog reload didn't actually
        change any command metadata. This avoids Discord's command-update rate
        limit, which is what made /reload appear to hang.
        """
        if hasattr(self.bot, "command_fingerprint"):
            return self.bot.command_fingerprint()
        payload = [cmd.to_dict(self.bot.tree) for cmd in self.bot.tree.get_commands()]
        payload.sort(key=lambda d: (d.get("type", 0), d.get("name", "")))
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()

    @app_commands.command(name="help", description="List all available commands")
    async def help(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="🤖 Bot Commands",
            description="Here is a list of all available commands:",
            color=discord.Color.blue()
        )
        
        # Scheduling
        embed.add_field(name="📅 Scheduling", value=(
            "`/availability [event] [name] [date]` - Check availability for a specific event/day (optional `available`/`unavailable` players, `ping` toggle).\n"
            "`/availability_week [ping]` - Post availability check for the current week.\n"
            "`/availability_next_week [ping]` - Post availability check for the next week.\n"
            "`/game_schedule [event] [team] [date] [time]` - Schedule a game and poll for confirmation (optional `available`/`maybe`/`unavailable` players, `ping` toggle).\n"
            "`/game_add [event] [team] [date]` - Add an already-confirmed game and announce it (no poll, optional player lists).\n"
            "`/edit_event [event_id]` - Change date, time, team, event name, or manually add players (optional `ping` toggle).\n"
            "`/confirm_game [game_id]` - Finalize a game, ping everyone, and show the day's overview."
        ), inline=False)

        # Viewing & Management
        embed.add_field(name="👀 Viewing & Management", value=(
            "`/daycal [day]` - Show events and availability for a specific day.\n"
            "`/show_week` - Show availability for the current week.\n"
            "`/show_next_week` - Show availability for the next week.\n"
            "`/events_list` - List all active events with IDs.\n"
            "`/daycal_start` - Start the auto-updating DayCal dashboard.\n"
            "`/daycal_stop` - Stop and remove the DayCal dashboard.\n"
            "`/edit_event [id] [date] [time]` - Edit an event's date/time.\n"
            "`/clear [id]` - Delete a specific event and its data.\n"
            "`/clear_all` - Delete ALL scheduling data (Use with caution)."
        ), inline=False)

        # Season
        embed.add_field(name="🏆 Season", value=(
            "`/fixtures` - Upcoming EUSL fixtures, synced automatically.\n"
            "`/results` - Recent EUSL results.\n"
            "`/fixture_schedule [fixture]` - Start a confirmation poll from a real fixture.\n"
            "`/fixtures_post [channel]` - Post an auto-updating fixtures message.\n"
            "`/fixtures_sync` - Refresh the fixtures message now.\n"
            "`/fixtures_stop` - Stop auto-updating the fixtures message."
        ), inline=False)

        # Fun
        embed.add_field(name="🎉 Fun", value=(
            "`/random_pin` - Show a random pinned message.\n"
            "`/pin_channel add [channel]` - Add a channel for `/random_pin` to search.\n"
            "`/pin_channel remove [channel]` - Remove a channel from the pin search.\n"
            "`/pin_channel list` - Show the configured pin channels.\n"
            "`/pin_channel clear` - Remove all configured pin channels."
        ), inline=False)

        # Admin
        embed.add_field(name="⚙️ Admin", value=(
            "`/config [key] [value]` - View/update bot settings (token hidden).\n"
            "`/reload [cog]` - Reload a specific Cog module.\n"
            "`/sync_commands` - Force a slash-command sync if commands are missing.\n"
            "`/debug_daycal_test` - Simulate a day change for DayCal testing."
        ), inline=False)

        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="reload", description="Reload a specific Cog module.")
    @app_commands.describe(cog="The name of the cog to reload (e.g., scheduling, season)")
    async def reload(self, interaction: discord.Interaction, cog: str):
        await interaction.response.defer(ephemeral=True)
        name = f"cogs.{cog.lower()}"
        try:
            before = self._tree_fingerprint()
            await self.bot.reload_extension(name)
            after = self._tree_fingerprint()

            # Only talk to Discord if the actual command definitions changed.
            # A plain code reload doesn't need a sync, and re-syncing every time
            # can hit Discord's command-update rate limit (which looks like a hang).
            if before == after:
                print(f"🔄 Reloaded {name}; command definitions unchanged, skipping sync.")
                await interaction.followup.send(
                    f"✅ Successfully reloaded `{name}`.\n"
                    "Command definitions are unchanged, so no Discord sync was needed.",
                    ephemeral=True
                )
                return

            print(f"🔄 Reloaded {name}; syncing changed command definitions...")
            try:
                synced = await asyncio.wait_for(self.bot.tree.sync(), timeout=45)
            except asyncio.TimeoutError:
                print("⚠️ Command sync timed out (Discord rate limit?).")
                await interaction.followup.send(
                    f"⚠️ Reloaded `{name}`, but Discord is rate-limiting command updates "
                    "so the sync did not finish. Try `/sync_commands` again in a few minutes.",
                    ephemeral=True
                )
                return

            print(f"✅ Synced {len(synced)} global commands after reloading {name}.")
            self.bot.synced_command_fingerprint = after
            await interaction.followup.send(
                f"✅ Successfully reloaded `{name}` and synced {len(synced)} commands!",
                ephemeral=True
            )
        except Exception as e:
            print(f"❌ Failed to reload {name}: {type(e).__name__}: {e}")
            await interaction.followup.send(f"❌ Failed to reload `{name}`: {e}", ephemeral=True)

    @app_commands.command(name="sync_commands", description="Force a slash-command sync with Discord.")
    async def sync_commands(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            synced = await asyncio.wait_for(self.bot.tree.sync(), timeout=45)
            self.bot.synced_command_fingerprint = self._tree_fingerprint()
            print(f"✅ Manual command sync: {len(synced)} global commands.")
            await interaction.followup.send(
                f"✅ Synced {len(synced)} global commands.\n"
                "If they still don't show up, refresh your Discord client with **Ctrl+R**.",
                ephemeral=True
            )
        except asyncio.TimeoutError:
            print("⚠️ Manual command sync timed out (Discord rate limit?).")
            await interaction.followup.send(
                "⚠️ Discord is rate-limiting command updates right now. "
                "Wait a few minutes and try `/sync_commands` again.",
                ephemeral=True
            )
        except Exception as e:
            print(f"❌ Manual command sync failed: {type(e).__name__}: {e}")
            await interaction.followup.send(f"❌ Command sync failed: {e}", ephemeral=True)

async def setup(bot):
    await bot.add_cog(General(bot))