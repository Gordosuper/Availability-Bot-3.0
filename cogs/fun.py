import discord
from discord.ext import commands
from discord import app_commands
import json
import os
import random

PIN_CONFIG_FILE = "pin_config.json"


class Fun(commands.Cog):
    """
    Cog responsible for fun and miscellaneous commands.
    """
    def __init__(self, bot):
        self.bot = bot

    # =========================
    # PIN CHANNEL CONFIG
    # =========================
    def _load_pin_config(self):
        """Returns {guild_id: [channel_ids]} from disk (empty dict if none/invalid)."""
        try:
            with open(PIN_CONFIG_FILE, "r") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (json.JSONDecodeError, OSError) as e:
            print(f"⚠️ Could not read {PIN_CONFIG_FILE}: {e}")
            return {}

        if not isinstance(data, dict):
            return {}
        guilds = data.get("guilds", {})
        if not isinstance(guilds, dict):
            return {}

        result = {}
        for guild_id, channel_ids in guilds.items():
            try:
                result[int(guild_id)] = [int(cid) for cid in channel_ids]
            except (ValueError, TypeError):
                print(f"⚠️ Ignoring invalid pin config entry for guild {guild_id}.")
        return result

    def _save_pin_config(self, config):
        with open(PIN_CONFIG_FILE, "w") as f:
            json.dump(
                {"guilds": {str(gid): ids for gid, ids in config.items()}},
                f,
                indent=4
            )

    def _env_pin_channels(self):
        """Legacy fallback: PIN_CHANNEL_IDS from the environment."""
        raw = os.getenv("PIN_CHANNEL_IDS")
        if not raw:
            return []
        try:
            return [int(part.strip()) for part in raw.split(",") if part.strip()]
        except ValueError:
            print("⚠️ PIN_CHANNEL_IDS is not a comma-separated list of channel IDs.")
            return []

    def _get_pin_channels(self, guild_id):
        """Configured channels for a guild, falling back to the env variable.
        Returns (channel_ids, source) where source is 'config' or 'env'."""
        config = self._load_pin_config()
        if guild_id in config:
            return config[guild_id], "config"
        return self._env_pin_channels(), "env"

    async def _can_manage(self, interaction: discord.Interaction):
        if interaction.guild is None:
            return False
        if interaction.user.guild_permissions.manage_guild:
            return True
        # Allow the bot owner even when they lack Manage Server in this guild.
        try:
            return await self.bot.is_owner(interaction.user)
        except Exception:
            return False

    # One-time startup check so misconfigured pin channels show up in the logs
    @commands.Cog.listener()
    async def on_ready(self):
        if getattr(self, "_pin_diag_done", False):
            return
        self._pin_diag_done = True
        seen = set()
        for guild in self.bot.guilds:
            channel_ids, source = self._get_pin_channels(guild.id)
            for channel_id in channel_ids:
                if channel_id in seen:
                    continue
                seen.add(channel_id)
                channel = self.bot.get_channel(channel_id)
                if channel is None:
                    try:
                        channel = await self.bot.fetch_channel(channel_id)
                    except Exception as e:
                        print(f"📌 Pin channel {channel_id} ({source}): inaccessible ({type(e).__name__})")
                        continue
                try:
                    pins = await channel.pins()
                    print(f"📌 Pin channel #{channel.name} ({channel_id}) ({source}): {len(pins)} pin(s)")
                except Exception as e:
                    print(f"📌 Pin channel #{channel.name} ({channel_id}) ({source}): pins error ({type(e).__name__}: {e})")

    # Randomly select and post a pinned message from the configured channels
    @app_commands.command(name="random_pin", description="Show a random pinned message from the configured pin channels.")
    async def random_pin(self, interaction: discord.Interaction):
        """
        Fetches all pinned messages from the configured channels, selects one at
        random, and sends its content in a formatted embed.
        """
        await interaction.response.defer()

        if interaction.guild is None:
            await interaction.followup.send(
                "❌ This command can only be used in a server.",
                ephemeral=True
            )
            return

        target_channel_ids, _source = self._get_pin_channels(interaction.guild.id)

        if not target_channel_ids:
            await interaction.followup.send(
                "❌ No pin channels configured yet.\n"
                "Use `/pin_channel add` to add a channel to search in.",
                ephemeral=True
            )
            return

        # Fetch pins from all channels and aggregate them
        all_pins = []
        problems = []
        for channel_id in target_channel_ids:
            target_channel = self.bot.get_channel(channel_id)
            if target_channel is None:
                try:
                    target_channel = await self.bot.fetch_channel(channel_id)
                except discord.NotFound:
                    problems.append(f"`{channel_id}` (channel not found)")
                    print(f"Warning: channel {channel_id} not found. Skipping.")
                    continue
                except discord.Forbidden:
                    problems.append(f"`{channel_id}` (missing access)")
                    print(f"Warning: no access to channel {channel_id}. Skipping.")
                    continue
                except discord.HTTPException as e:
                    problems.append(f"`{channel_id}` (error {e.status})")
                    print(f"Warning: failed to fetch channel {channel_id}: {e}")
                    continue

            try:
                pins = await target_channel.pins()
            except discord.Forbidden:
                problems.append(
                    f"{target_channel.mention} (missing **View Channel** / **Read Message History**) "
                )
                print(f"Warning: missing permissions to fetch pins from channel {channel_id}.")
                continue
            except discord.HTTPException as e:
                problems.append(f"{target_channel.mention} (error {e.status})")
                print(f"Warning: failed to fetch pins from channel {channel_id}: {e}")
                continue

            all_pins.extend(pins)

        if not all_pins:
            message = "🤷‍♂️ I couldn't find any pinned messages in the configured channels."
            if problems:
                message += "\n\n**Problems:**\n" + "\n".join(f"• {p}" for p in problems)
            message += (
                "\n\nManage channels with `/pin_channel list`, `/pin_channel add` "
                "or `/pin_channel remove`."
            )
            await interaction.followup.send(message, ephemeral=True)
            return

        # Select one random message from the combined list
        random_message = random.choice(all_pins)

        description = (random_message.content or "").strip() or "*(This pinned message has no text.)*"

        # Create a nice embed to display the message
        embed = discord.Embed(
            description=description,
            color=discord.Color.gold()
        )

        # Set the author of the embed to the original message's author
        embed.set_author(
            name=f"Pinned by {random_message.author.display_name}",
            icon_url=random_message.author.avatar.url if random_message.author.avatar else None
        )

        # If the pinned message had an image, add it to our embed
        if random_message.attachments:
            for attachment in random_message.attachments:
                if attachment.content_type and attachment.content_type.startswith("image/"):
                    embed.set_image(url=attachment.url)
                    break

        # Add a footer with the timestamp (and channel) of the original message
        channel_name = getattr(getattr(random_message, "channel", None), "name", None)
        footer = f"Originally sent on {random_message.created_at.strftime('%d %b %Y')}"
        if channel_name:
            footer += f" in #{channel_name}"
        embed.set_footer(text=footer)

        # Create a "Jump to Message" button
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Jump to Message", style=discord.ButtonStyle.link, url=random_message.jump_url))

        # Send the final embed with the button
        await interaction.followup.send(embed=embed, view=view)

    # =========================
    # /pin_channel GROUP
    # =========================
    pin_channel = app_commands.Group(
        name="pin_channel",
        description="Manage the channels used by /random_pin."
    )

    @pin_channel.command(name="add", description="Add a channel to search for pinned messages.")
    @app_commands.describe(channel="The text channel to include")
    async def pin_channel_add(self, interaction: discord.Interaction, channel: discord.TextChannel):
        if not await self._can_manage(interaction):
            await interaction.response.send_message(
                "❌ You need the **Manage Server** permission (or bot-owner access) to change pin channels.",
                ephemeral=True
            )
            return

        config = self._load_pin_config()
        channel_ids, _source = self._get_pin_channels(interaction.guild.id)
        channel_ids = list(channel_ids)

        if channel.id in channel_ids:
            await interaction.response.send_message(
                f"ℹ️ {channel.mention} is already in the pin channel list.",
                ephemeral=True
            )
            return

        me = interaction.guild.me
        permissions = channel.permissions_for(me) if me else None
        if permissions is None or not permissions.view_channel:
            await interaction.response.send_message(
                f"❌ I can't view {channel.mention}. Give me **View Channel** access first.",
                ephemeral=True
            )
            return
        if not permissions.read_message_history:
            await interaction.response.send_message(
                f"❌ I can't read message history in {channel.mention}. "
                "Give me the **Read Message History** permission first.",
                ephemeral=True
            )
            return

        # Verify the pins endpoint actually works before saving
        try:
            pins = await channel.pins()
        except discord.Forbidden:
            await interaction.response.send_message(
                f"❌ Discord denied access to pins in {channel.mention}. "
                "Check my **View Channel** and **Read Message History** permissions.",
                ephemeral=True
            )
            return
        except discord.HTTPException as e:
            await interaction.response.send_message(
                f"❌ Couldn't read pins from {channel.mention} (error {e.status}).",
                ephemeral=True
            )
            return

        channel_ids.append(channel.id)
        config[interaction.guild.id] = channel_ids
        self._save_pin_config(config)

        count_text = f"{len(pins)} pinned message{'s' if len(pins) != 1 else ''}"
        await interaction.response.send_message(
            f"✅ Added {channel.mention} ({count_text} found).",
            ephemeral=True
        )

    @pin_channel.command(name="remove", description="Remove a channel from the pin search list.")
    @app_commands.describe(channel="The channel to remove")
    async def pin_channel_remove(self, interaction: discord.Interaction, channel: discord.TextChannel):
        if not await self._can_manage(interaction):
            await interaction.response.send_message(
                "❌ You need the **Manage Server** permission (or bot-owner access) to change pin channels.",
                ephemeral=True
            )
            return

        config = self._load_pin_config()
        channel_ids, _source = self._get_pin_channels(interaction.guild.id)

        if channel.id not in channel_ids:
            await interaction.response.send_message(
                f"ℹ️ {channel.mention} is not in the pin channel list.",
                ephemeral=True
            )
            return

        channel_ids = [cid for cid in channel_ids if cid != channel.id]
        config[interaction.guild.id] = channel_ids
        self._save_pin_config(config)

        await interaction.response.send_message(
            f"✅ Removed {channel.mention} from the pin channel list.",
            ephemeral=True
        )

    @pin_channel.command(name="list", description="Show the channels /random_pin searches.")
    async def pin_channel_list(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message(
                "❌ This command can only be used in a server.",
                ephemeral=True
            )
            return

        channel_ids, source = self._get_pin_channels(interaction.guild.id)
        source_label = "saved configuration" if source == "config" else "`PIN_CHANNEL_IDS` environment variable"

        if not channel_ids:
            await interaction.response.send_message(
                "No pin channels configured.\n"
                "Use `/pin_channel add` to add one.",
                ephemeral=True
            )
            return

        lines = []
        for channel_id in channel_ids:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                lines.append(f"• `{channel_id}` — ⚠️ not accessible")
                continue
            try:
                pins = await channel.pins()
                lines.append(f"• {channel.mention} — {len(pins)} pin(s)")
            except discord.Forbidden:
                lines.append(f"• {channel.mention} — ⚠️ missing permissions")
            except discord.HTTPException as e:
                lines.append(f"• {channel.mention} — ⚠️ error {e.status}")
            except Exception as e:
                lines.append(f"• {channel.mention} — ⚠️ {type(e).__name__}")

        embed = discord.Embed(
            title="📌 Pin channels",
            description="\n".join(lines),
            color=discord.Color.gold()
        )
        if any("not accessible" in line for line in lines):
            embed.add_field(
                name="Hint",
                value=(
                    "Some entries can't be accessed by the bot. Remove them with "
                    "`/pin_channel clear`, then add the channels again with `/pin_channel add`."
                ),
                inline=False
            )
        embed.set_footer(text=f"Source: {source_label}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @pin_channel.command(name="clear", description="Remove all configured pin channels.")
    async def pin_channel_clear(self, interaction: discord.Interaction):
        if not await self._can_manage(interaction):
            await interaction.response.send_message(
                "❌ You need the **Manage Server** permission (or bot-owner access) to change pin channels.",
                ephemeral=True
            )
            return

        config = self._load_pin_config()
        config[interaction.guild.id] = []
        self._save_pin_config(config)

        await interaction.response.send_message(
            "✅ Cleared the pin channel list for this server.",
            ephemeral=True
        )


async def setup(bot):
    await bot.add_cog(Fun(bot))
