import os
import hashlib
import json
import discord
from discord.ext import commands
from discord import app_commands
from dotenv import load_dotenv
load_dotenv()


# Bot setup
intents = discord.Intents.default()
intents.messages = True
intents.reactions = True
intents.message_content = True
intents.members = True

# Subclass Bot to use setup_hook for loading Cogs asynchronously
class MyBot(commands.Bot):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Fingerprint of the command tree that Discord currently has.
        self.synced_command_fingerprint = None

    async def setup_hook(self):
        # Load all extensions in the cogs folder
        for filename in os.listdir('./cogs'):
            if filename.endswith('.py'):
                await self.load_extension(f'cogs.{filename[:-3]}')
                print(f"✅ Loaded Cog: {filename}")

    def command_fingerprint(self):
        payload = [cmd.to_dict(self.tree) for cmd in self.tree.get_commands()]
        payload.sort(key=lambda d: (d.get("type", 0), d.get("name", "")))
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()

bot = MyBot(command_prefix="!", intents=intents)

# Sync commands to discord
@bot.event
async def on_ready():
    print(f"✅ Bot connected as {bot.user}")
    fingerprint = bot.command_fingerprint()
    if fingerprint == bot.synced_command_fingerprint:
        print("ℹ️ Command definitions unchanged; skipping global sync.")
        return
    try:
        synced = await bot.tree.sync()
        bot.synced_command_fingerprint = fingerprint
        print(f"✅ Synced {len(synced)} global commands.")
    except Exception as e:
        print(f"❌ Failed to sync commands: {e}")


token = os.getenv("TOKEN")
if not token:
    raise RuntimeError("TOKEN environment variable is not set (add it to .env or your host's environment variables)")
bot.run(token)
