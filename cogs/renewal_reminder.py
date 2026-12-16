import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands, tasks
from discord import app_commands

STATE_FILE = "renewal_reminder.json"
DEFAULT_DASHBOARD_URL = "https://bot-hosting.net/panel"


def _env_int(name: str):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


class RenewalAckButton(discord.ui.Button):
    def __init__(self, cog: "RenewalReminder"):
        super().__init__(label="I renewed ✅", style=discord.ButtonStyle.success, custom_id="renewal_ack")
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        await self.cog.acknowledge(interaction)


class RenewalView(discord.ui.View):
    def __init__(self, cog: "RenewalReminder", dashboard_url: str):
        super().__init__(timeout=None)
        self.cog = cog
        self.add_item(discord.ui.Button(label="Open Bothosting dashboard", url=dashboard_url, style=discord.ButtonStyle.link))
        self.add_item(RenewalAckButton(cog))


class RenewalReminder(commands.Cog):
    """DM reminders to renew the bot on Bothosting."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.state = self._load_state()
        if self.configured_user_id() is None:
            print("[renewal_reminder] Disabled (set RENEWAL_REMINDER_USER_ID to enable).")
        else:
            self.reminder_loop.start()

    def cog_unload(self):
        self.reminder_loop.cancel()

    def _load_state(self) -> dict:
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            data = {}
        # defaults (env vars override hardcoded defaults; state can still hold values)
        data.setdefault("user_id", _env_int("RENEWAL_REMINDER_USER_ID"))
        data.setdefault("dashboard_url", os.getenv("RENEWAL_REMINDER_DASHBOARD_URL", DEFAULT_DASHBOARD_URL))
        data.setdefault("next_due_at", None)  # ISO string
        data.setdefault("last_sent_at", None)
        # phase: 'acked_wait' (next is in 3 days), 'nagging' (sent reminder, no ack -> nag every 12h)
        data.setdefault("phase", "acked_wait")
        return data

    def configured_user_id(self):
        # Environment variable takes precedence when set.
        env_user = _env_int("RENEWAL_REMINDER_USER_ID")
        if env_user is not None:
            return env_user
        uid = self.state.get("user_id")
        try:
            return int(uid) if uid else None
        except (TypeError, ValueError):
            return None

    def configured_dashboard_url(self):
        return os.getenv("RENEWAL_REMINDER_DASHBOARD_URL") or self.state.get("dashboard_url") or DEFAULT_DASHBOARD_URL

    def _save_state(self):
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=2)

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _parse_iso(self, s: str | None) -> datetime | None:
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return None

    async def acknowledge(self, interaction: discord.Interaction):
        # Only allow the configured user to ack
        configured = self.configured_user_id()
        if configured is None or int(interaction.user.id) != int(configured):
            await interaction.response.send_message("This reminder is not for you.", ephemeral=True)
            return
        now = self._now()
        self.state["phase"] = "acked_wait"
        self.state["next_due_at"] = (now + timedelta(days=3)).isoformat()
        self._save_state()
        try:
            await interaction.response.edit_message(
                content="✅ Acknowledged! I’ll remind you again in **3 days**.",
                view=None,
            )
        except Exception:
            try:
                await interaction.response.send_message("✅ Acknowledged! I’ll remind you again in 3 days.", ephemeral=True)
            except Exception:
                pass

    async def _send_reminder_dm(self):
        user_id = self.configured_user_id()
        if user_id is None:
            print("[renewal_reminder] No RENEWAL_REMINDER_USER_ID configured; skipping DM.")
            return False
        dashboard_url = self.configured_dashboard_url()
        user = self.bot.get_user(user_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(user_id)
            except Exception as e:
                print(f"[renewal_reminder] Could not fetch user {user_id}: {e}")
                return False
        try:
            view = RenewalView(self, dashboard_url)
            await user.send(
                "⏰ **Bothosting renewal reminder**\n"
                "Time to hit the **renew** button on your Bothosting dashboard to keep the bot up.\n"
                f"Dashboard: {dashboard_url}\n\n"
                "Open the dashboard link, then click **I renewed ✅** (the bot can’t detect link clicks, so the button is your confirmation).",
                view=view,
            )
            return True
        except discord.Forbidden:
            print(f"[renewal_reminder] Cannot DM user {user_id} (DMs closed or blocked).")
            return False
        except Exception as e:
            print(f"[renewal_reminder] Failed to send DM to {user_id}: {e}")
            return False

    @tasks.loop(minutes=30)
    async def reminder_loop(self):
        await self.bot.wait_until_ready()
        now = self._now()
        next_due = self._parse_iso(self.state.get("next_due_at"))

        # If never set, schedule first reminder soon (in 1 minute) so it starts
        if next_due is None:
            self.state["next_due_at"] = (now + timedelta(minutes=1)).isoformat()
            self.state["phase"] = "acked_wait"
            self._save_state()
            return

        if now < next_due:
            return

        # Due: send reminder
        sent = await self._send_reminder_dm()
        self.state["last_sent_at"] = now.isoformat()

        phase = self.state.get("phase", "acked_wait")
        if phase == "acked_wait":
            # We sent the scheduled reminder; if they don't ack, nag every 12h
            self.state["phase"] = "nagging"
            self.state["next_due_at"] = (now + timedelta(hours=12)).isoformat()
        else:
            # nagging: keep nagging every 12h until they ack
            self.state["phase"] = "nagging"
            self.state["next_due_at"] = (now + timedelta(hours=12)).isoformat()

        self._save_state()
        if sent:
            print("[renewal_reminder] Sent renewal reminder DM.")
        else:
            print("[renewal_reminder] Reminder due but could not send DM.")

    @reminder_loop.before_loop
    async def before_reminder_loop(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="renewal_status", description="Show current Bothosting renewal reminder status.")
    async def renewal_status(self, interaction: discord.Interaction):
        next_due = self._parse_iso(self.state.get("next_due_at"))
        last_sent = self._parse_iso(self.state.get("last_sent_at"))
        phase = self.state.get("phase", "acked_wait")
        configured = self.configured_user_id()
        lines = [
            f"Configured: `{configured is not None}`",
            f"User ID: `{configured}`",
            f"Dashboard: {self.configured_dashboard_url()}",
            f"Phase: `{phase}` (acked_wait = waiting for next 3-day reminder; nagging = reminding every 12h until you click)",
        ]
        if next_due:
            lines.append(f"Next due: <t:{int(next_due.timestamp())}:F> (<t:{int(next_due.timestamp())}:R>)")
        else:
            lines.append("Next due: not set")
        if last_sent:
            lines.append(f"Last sent: <t:{int(last_sent.timestamp())}:F> (<t:{int(last_sent.timestamp())}:R>)")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @app_commands.command(name="renewal_test", description="Send a test renewal reminder DM to the configured user.")
    async def renewal_test(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        ok = await self._send_reminder_dm()
        if ok:
            await interaction.followup.send("✅ Test DM sent.", ephemeral=True)
        else:
            await interaction.followup.send("❌ Failed to send test DM (check DMs / user ID).", ephemeral=True)

    @app_commands.command(name="renewal_start", description="Start/reset the reminder cycle (sends first reminder in ~1 minute).")
    async def renewal_start(self, interaction: discord.Interaction):
        now = self._now()
        self.state["phase"] = "acked_wait"
        self.state["next_due_at"] = (now + timedelta(minutes=1)).isoformat()
        self._save_state()
        await interaction.response.send_message("✅ Renewal reminders started. First DM in ~1 minute.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(RenewalReminder(bot))
