"""
Vanity URL Claimer Bot
----------------------
Slash command based: use /queue <code> in Discord to tell the bot which
vanity code to watch (e.g. /queue mumbai for discord.gg/mumbai).
The bot then polls in the background and claims it the instant it's free.

Requirements:
- Your bot must be in YOUR server with "Manage Server" permission.
- YOUR server must have the vanity URL feature unlocked (Community feature
  + enough boosts, or Community-enabled). Without this, Discord rejects
  the PATCH request regardless of timing.

Install:
    pip install discord.py aiohttp

Run:
    export BOT_TOKEN="your-bot-token-here"
    python vanity_claimer.py

Usage in Discord (after inviting the bot with applications.commands scope):
    /queue code:mumbai       -> starts watching "mumbai", claims it when free
    /unqueue                 -> stops watching
    /status                  -> shows what's currently being watched
"""

import os
import time
import logging
import threading

from flask import Flask

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------

ANNOUNCE_CHANNEL_ID = 0          # fallback channel ID for status/claim messages (0 = use the channel /queue was run in)
POLL_INTERVAL_SECONDS = 3        # safe for 24/7 continuous polling without hitting Discord's rate limits
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("vanity_claimer")

intents = discord.Intents.default()


class VanityBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.target_code: str | None = None       # vanity code currently being watched
        self.target_guild_id: int | None = None    # guild that issued the /queue command
        self.watch_channel_id: int | None = None   # where to send updates

    async def setup_hook(self):
        await self.tree.sync()


client = VanityBot()
API_BASE = "https://discord.com/api/v10"


async def is_vanity_taken(session: aiohttp.ClientSession, code: str) -> bool:
    url = f"{API_BASE}/invites/{code}"
    async with session.get(url) as resp:
        if resp.status == 200:
            return True
        if resp.status == 404:
            return False
        text = await resp.text()
        log.warning(f"Unexpected status {resp.status} checking vanity: {text}")
        return True  # ambiguous -> assume taken, don't risk a bad claim


async def claim_vanity(session: aiohttp.ClientSession, guild_id: int, code: str) -> tuple[bool, str]:
    url = f"{API_BASE}/guilds/{guild_id}/vanity-url"
    headers = {"Authorization": f"Bot {BOT_TOKEN}", "Content-Type": "application/json"}
    async with session.patch(url, json={"code": code}, headers=headers) as resp:
        body = await resp.text()
        if resp.status == 200:
            return True, body
        return False, body


async def send_update(text: str):
    channel_id = client.watch_channel_id or ANNOUNCE_CHANNEL_ID
    if not channel_id:
        return
    channel = client.get_channel(channel_id)
    if channel:
        try:
            await channel.send(text)
        except discord.HTTPException as e:
            log.warning(f"Failed to send update message: {e}")


async def send_update_embed(embed: discord.Embed):
    channel_id = client.watch_channel_id or ANNOUNCE_CHANNEL_ID
    if not channel_id:
        return
    channel = client.get_channel(channel_id)
    if channel:
        try:
            await channel.send(embed=embed)
        except discord.HTTPException as e:
            log.warning(f"Failed to send update embed: {e}")


@tasks.loop(seconds=POLL_INTERVAL_SECONDS)
async def watch_loop():
    if not client.target_code or not client.target_guild_id:
        return  # nothing queued yet

    async with aiohttp.ClientSession() as session:
        taken = await is_vanity_taken(session, client.target_code)
        if taken:
            return

        log.info(f"'{client.target_code}' looks FREE. Attempting to claim...")
        claim_started = time.monotonic()
        success, body = await claim_vanity(session, client.target_guild_id, client.target_code)
        claim_ms = round((time.monotonic() - claim_started) * 1000)

        if success:
            log.info(f"Claimed discord.gg/{client.target_code} in {claim_ms}ms !")
            await send_update(f"**Successfully claimed /{client.target_code} in {claim_ms}ms**")
            client.target_code = None
            client.target_guild_id = None
        else:
            log.info(f"Claim attempt failed: {body}")


@client.event
async def on_ready():
    log.info(f"Logged in as {client.user} (id: {client.user.id})")
    if not watch_loop.is_running():
        watch_loop.start()


# ---------------------------------------------------------------------------
# SLASH COMMANDS
# ---------------------------------------------------------------------------

@client.tree.command(name="queue", description="Watch a vanity code and auto-claim it for a server when free")
@app_commands.describe(
    code="The vanity code to watch, e.g. 'mumbai' for discord.gg/mumbai",
    server_id="The ID of the server to claim it for (defaults to the server you ran this in)",
)
@app_commands.checks.has_permissions(manage_guild=True)
async def queue_cmd(interaction: discord.Interaction, code: str, server_id: str | None = None):
    code = code.strip().lower().lstrip("/")

    # Resolve which guild to claim for
    if server_id:
        if not server_id.isdigit():
            await interaction.response.send_message("`server_id` must be a numeric Discord server ID.", ephemeral=True)
            return
        guild_id = int(server_id)
        guild = client.get_guild(guild_id)
        if guild is None:
            await interaction.response.send_message(
                "I'm not in a server with that ID (or it's wrong). I can only claim for servers I'm already in.",
                ephemeral=True,
            )
            return
    else:
        if not interaction.guild:
            await interaction.response.send_message("Run this inside a server, or pass `server_id`.", ephemeral=True)
            return
        guild_id = interaction.guild.id
        guild = interaction.guild

    client.target_code = code
    client.target_guild_id = guild_id
    client.watch_channel_id = interaction.channel_id

    embed = discord.Embed(title="📊 Vanity Claim Queue", color=discord.Color.green())
    embed.add_field(name="🟢 Status", value="Queued — watching for release", inline=False)
    embed.add_field(name="Vanity Code", value=f"discord.gg/{code}", inline=True)
    embed.add_field(name="Target Server", value=f"{guild.name}\n`{guild_id}`", inline=True)
    embed.add_field(name="Poll Interval", value=f"Every {POLL_INTERVAL_SECONDS}s", inline=True)
    embed.set_footer(text="You'll get a message here the moment it's claimed.")

    await interaction.response.send_message(embed=embed)
    log.info(f"Queued '{code}' for guild {guild_id} by {interaction.user}")


@client.tree.command(name="unqueue", description="Stop watching the currently queued vanity code")
@app_commands.checks.has_permissions(manage_guild=True)
async def unqueue_cmd(interaction: discord.Interaction):
    if client.target_code:
        stopped = client.target_code
        client.target_code = None
        client.target_guild_id = None
        await interaction.response.send_message(f"Stopped watching **{stopped}**.")
    else:
        await interaction.response.send_message("Nothing is currently queued.", ephemeral=True)


@client.tree.command(name="status", description="Show what vanity code is currently being watched")
async def status_cmd(interaction: discord.Interaction):
    if client.target_code:
        embed = discord.Embed(title="📊 Vanity Claim Queue", color=discord.Color.blurple())
        embed.add_field(name="🟢 Status", value="Queued — watching for release", inline=False)
        embed.add_field(name="Vanity Code", value=f"discord.gg/{client.target_code}", inline=True)
        embed.add_field(name="Server ID", value=f"`{client.target_guild_id}`", inline=True)
        embed.add_field(name="Poll Interval", value=f"Every {POLL_INTERVAL_SECONDS}s", inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message("Nothing is queued right now. Use `/queue code:<name>`.", ephemeral=True)


@queue_cmd.error
@unqueue_cmd.error
async def perms_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message("You need **Manage Server** permission to use this.", ephemeral=True)
    else:
        raise error



# ---------------------------------------------------------------------------
# KEEP-ALIVE WEB SERVER (for Replit's free tier)
# UptimeRobot (or similar) pings this URL every few minutes so the Repl
# doesn't fall asleep. Harmless no-op if you're hosting elsewhere.
# ---------------------------------------------------------------------------

_keepalive_app = Flask(__name__)


@_keepalive_app.route("/")
def _keepalive_root():
    return "Vanity claimer bot is alive."


def _run_keepalive():
    _keepalive_app.run(host="0.0.0.0", port=8080)


def start_keepalive():
    t = threading.Thread(target=_run_keepalive)
    t.daemon = True
    t.start()


def main():
    if not BOT_TOKEN:
        raise SystemExit("Set the BOT_TOKEN environment variable before running.")
    start_keepalive()
    client.run(BOT_TOKEN)


if __name__ == "__main__":
    main()
