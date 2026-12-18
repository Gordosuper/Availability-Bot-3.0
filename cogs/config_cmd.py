import os
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands


MANAGED_ENV_KEYS = [
    "EUSL_TEAM_SLUG",
    "PING_ROLE_ID",
    "REMINDER_CHANNEL_ID",
    "PIN_CHANNEL_IDS",
    "RENEWAL_REMINDER_USER_ID",
    "RENEWAL_REMINDER_DASHBOARD_URL",
]

SENSITIVE_KEYS = {"TOKEN"}

DESCRIPTIONS = {
    "EUSL_TEAM_SLUG": "EUSL team slug used by /fixtures and /results.",
    "PING_ROLE_ID": "Role ID to ping for scheduling posts/reminders (empty = no pings).",
    "REMINDER_CHANNEL_ID": "Channel for day reminders (empty = use each game's channel).",
    "PIN_CHANNEL_IDS": "Legacy comma-separated channel IDs for /random_pin fallback.",
    "RENEWAL_REMINDER_USER_ID": "Discord user ID for renewal reminders (empty = disabled).",
    "RENEWAL_REMINDER_DASHBOARD_URL": "Dashboard URL used in renewal reminder messages.",
    "TOKEN": "Discord bot token (hidden; edit in host/.env).",
}


def _env_path() -> Path:
    # .env lives in the bot's working directory (same place main.py loads it from).
    return Path(os.getcwd()) / ".env"


def _parse_env_lines(text: str):
    lines = text.splitlines(keepends=True)
    entries = []  # (index, key, value, raw_line)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        # Remove trailing newline from value but keep content
        value = value.rstrip("\r\n")
        entries.append((i, key, value, line))
    return lines, entries


def _format_env_value(value: str) -> str:
    if value == "":
        return ""
    # Quote values containing spaces/# to keep .env readable.
    if any(ch.isspace() for ch in value) or "#" in value:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


def _read_env_value(key: str):
    path = _env_path()
    if not path.exists():
        return None
    text = path.read_text(encoding="utf-8")
    _, entries = _parse_env_lines(text)
    for _, k, value, _ in entries:
        if k == key:
            return value
    return None


def _write_env_value(key: str, value: str):
    path = _env_path()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines, entries = _parse_env_lines(text)
    new_line = f"{key}={_format_env_value(value)}\n"

    for idx, (line_index, k, _, _) in enumerate(entries):
        if k == key:
            lines[line_index] = new_line
            path.write_text("".join(lines), encoding="utf-8")
            return

    # Append new key. Keep file tidy.
    if lines and not lines[-1].endswith("\n"):
        lines[-1] = lines[-1] + "\n"
    if lines and lines[-1].strip() != "":
        lines.append("\n")
    lines.append(new_line)
    path.write_text("".join(lines), encoding="utf-8")


def _display_value(key: str):
    raw = os.getenv(key)
    if key in SENSITIVE_KEYS:
        return "set (hidden)" if raw else "not set"
    if raw is None or raw == "":
        return "(not set)"
    return raw


class Config(commands.Cog):
    """View and edit bot configuration (env-backed settings)."""

    def __init__(self, bot):
        self.bot = bot

    async def _can_manage(self, interaction: discord.Interaction):
        # Allow bot owner anywhere; allow server managers in guilds.
        try:
            if await self.bot.is_owner(interaction.user):
                return True
        except Exception:
            pass
        if interaction.guild is None:
            return False
        return bool(getattr(interaction.user, "guild_permissions", None) and interaction.user.guild_permissions.manage_guild)

    def _apply_runtime(self, key: str, value: str):
        """Apply supported settings to the running bot without a restart."""
        note = "Saved to .env. Restart the bot to fully apply this change."

        if key == "EUSL_TEAM_SLUG":
            season = self.bot.get_cog("Season")
            if season is not None:
                season.team_slug = value or "jersey-hockey-team"
                season._cache = None
                season._cache_at = 0.0
                note = "Applied now (EUSL cache cleared)."
            else:
                note = "Saved to .env. Season cog not loaded; restart to apply."

        elif key == "PING_ROLE_ID":
            scheduling = self.bot.get_cog("Scheduling")
            if scheduling is not None:
                role_id = value.strip()
                scheduling.role_mention = f"<@&{role_id}>" if role_id.isdigit() else ""
                note = "Applied now for scheduling pings."
            else:
                note = "Saved to .env. Scheduling cog not loaded; restart to apply."

        elif key == "REMINDER_CHANNEL_ID":
            scheduling = self.bot.get_cog("Scheduling")
            if scheduling is not None:
                scheduling.set_env_reminder_channel(value)
                note = "Applied now for future day reminders."
            else:
                note = "Saved to .env. Scheduling cog not loaded; restart to apply."

        elif key == "PIN_CHANNEL_IDS":
            # Fun cog reads env on use; no runtime object to update.
            note = "Saved to .env. Takes effect on next /random_pin use."

        elif key == "RENEWAL_REMINDER_USER_ID":
            reminder = self.bot.get_cog("RenewalReminder")
            if reminder is not None:
                reminder.state["user_id"] = int(value) if value.strip().isdigit() else None
                try:
                    reminder.reminder_loop.cancel()
                except Exception:
                    pass
                if reminder.configured_user_id() is not None:
                    if not reminder.reminder_loop.is_running():
                        reminder.reminder_loop.start()
                    note = "Applied now (renewal reminder enabled/reconfigured)."
                else:
                    note = "Applied now (renewal reminder disabled)."
            else:
                note = "Saved to .env. RenewalReminder cog not loaded; restart to apply."

        elif key == "RENEWAL_REMINDER_DASHBOARD_URL":
            reminder = self.bot.get_cog("RenewalReminder")
            default = "https://bot-hosting.net/panel"
            if reminder is not None:
                reminder.state["dashboard_url"] = value or default
                note = "Applied now for renewal reminders."
            else:
                note = "Saved to .env. RenewalReminder cog not loaded; restart to apply."

        return note

    @app_commands.command(name="config", description="Show or update bot configuration (token hidden).")
    @app_commands.describe(
        key="Setting to change (leave empty to view current settings)",
        value="New value. Use '-' to clear a value.",
    )
    @app_commands.choices(
        key=[
            app_commands.Choice(name="EUSL_TEAM_SLUG", value="EUSL_TEAM_SLUG"),
            app_commands.Choice(name="PING_ROLE_ID", value="PING_ROLE_ID"),
            app_commands.Choice(name="REMINDER_CHANNEL_ID", value="REMINDER_CHANNEL_ID"),
            app_commands.Choice(name="PIN_CHANNEL_IDS", value="PIN_CHANNEL_IDS"),
            app_commands.Choice(name="RENEWAL_REMINDER_USER_ID", value="RENEWAL_REMINDER_USER_ID"),
            app_commands.Choice(name="RENEWAL_REMINDER_DASHBOARD_URL", value="RENEWAL_REMINDER_DASHBOARD_URL"),
        ]
    )
    async def config(self, interaction: discord.Interaction, key: app_commands.Choice[str] = None, value: str = None):
        if not await self._can_manage(interaction):
            await interaction.response.send_message(
                "❌ You need Manage Server permission (or bot owner) to use /config.",
                ephemeral=True,
            )
            return

        # View mode
        if key is None:
            embed = discord.Embed(
                title="⚙️ Bot configuration",
                description=(
                    "Values shown are from the running process environment. "
                    "Use `/config key value` to update a supported setting in `.env`.\n\n"
                    "🔒 `TOKEN` is intentionally hidden and cannot be edited via Discord."
                ),
                color=discord.Color.blurple(),
            )
            for env_key in MANAGED_ENV_KEYS + ["TOKEN"]:
                shown = _display_value(env_key)
                desc = DESCRIPTIONS.get(env_key, "")
                embed.add_field(
                    name=env_key,
                    value=f"`{shown}`\n{desc}",
                    inline=False,
                )

            # Show any other keys present in .env (names only) so users can see what's set.
            extra_keys = []
            path = _env_path()
            if path.exists():
                _, entries = _parse_env_lines(path.read_text(encoding="utf-8"))
                known = set(MANAGED_ENV_KEYS) | SENSITIVE_KEYS
                for _, k, _, _ in entries:
                    if k not in known and k not in extra_keys:
                        extra_keys.append(k)
            if extra_keys:
                embed.add_field(
                    name="Other .env keys (names only)",
                    value=", ".join(f"`{k}`" for k in extra_keys),
                    inline=False,
                )

            embed.set_footer(text=f".env path: {_env_path()}")
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        # Update mode
        if value is None:
            await interaction.response.send_message(
                f"❌ Provide a value for `{key.value}` (or `-` to clear it).",
                ephemeral=True,
            )
            return

        env_key = key.value
        if env_key not in MANAGED_ENV_KEYS:
            await interaction.response.send_message("❌ That setting cannot be edited.", ephemeral=True)
            return

        new_value = "" if value.strip() == "-" else value.strip()

        # Basic validation
        if env_key in {"PING_ROLE_ID", "REMINDER_CHANNEL_ID", "RENEWAL_REMINDER_USER_ID"} and new_value and not new_value.isdigit():
            await interaction.response.send_message(f"❌ `{env_key}` must be a numeric Discord ID (or `-` to clear).", ephemeral=True)
            return
        if env_key == "PIN_CHANNEL_IDS" and new_value:
            parts = [p.strip() for p in new_value.split(",") if p.strip()]
            if not parts or any(not p.isdigit() for p in parts):
                await interaction.response.send_message(
                    "❌ `PIN_CHANNEL_IDS` must be a comma-separated list of channel IDs (or `-` to clear).",
                    ephemeral=True,
                )
                return
            new_value = ",".join(parts)

        old_value = os.getenv(env_key, "")
        _write_env_value(env_key, new_value)
        os.environ[env_key] = new_value  # update running process
        note = self._apply_runtime(env_key, new_value)

        shown_old = "(not set)" if not old_value else old_value
        shown_new = "(not set)" if not new_value else new_value
        await interaction.response.send_message(
            f"✅ Updated `{env_key}`\n- Before: `{shown_old}`\n- After: `{shown_new}`\n\n{note}",
            ephemeral=True,
        )


async def setup(bot):
    await bot.add_cog(Config(bot))
