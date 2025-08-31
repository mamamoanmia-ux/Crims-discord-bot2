# main.py
# Single-file Discord bot (slash commands).
# No AI. Keep-alive server included.
# Requirements: discord.py (2.x), flask, pytz, python-dateutil

import os
import re
import json
import asyncio
import threading
from datetime import datetime, timedelta
from typing import Optional, Tuple

import pytz
from dateutil import parser as dparser
from flask import Flask

import discord
from discord import app_commands
from discord.ext import commands

# -------------------------
# Configuration (env)
# -------------------------
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
PORT = int(os.getenv("PORT", "8080"))

if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_TOKEN not set in environment variables.")
if not GUILD_ID or GUILD_ID == 0:
    raise RuntimeError("GUILD_ID not set in environment variables.")
if not OWNER_ID or OWNER_ID == 0:
    print("Warning: OWNER_ID is not set or is 0. Set OWNER_ID to restrict owner-only commands.")

# -------------------------
# Bot setup
# -------------------------
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(command_prefix="!", intents=intents)  # prefix unused, but kept safe
tree = bot.tree
GUILD = discord.Object(id=GUILD_ID)

# -------------------------
# Data persistence: trusted users
# -------------------------
TRUSTED_FILE = "trusted.json"
if not os.path.exists(TRUSTED_FILE):
    with open(TRUSTED_FILE, "w") as f:
        json.dump({"trusted": []}, f)

def load_trusted():
    with open(TRUSTED_FILE, "r") as f:
        return json.load(f)

def save_trusted(d):
    with open(TRUSTED_FILE, "w") as f:
        json.dump(d, f, indent=2)

# -------------------------
# Time parsing helpers
# -------------------------
TZ_ALIASES = {
    "IST": "Asia/Kolkata",
    "SGT": "Asia/Singapore",
    "CET": "Europe/Berlin",
    "CEST": "Europe/Berlin",
    "EST": "America/New_York",
    "EDT": "America/New_York",
    "UTC": "UTC",
    "GMT": "Etc/UTC",
}

REGION_DEFAULT_TZ = {
    "asia": "Asia/Singapore",   # SGT
    "eu": "Europe/Berlin",      # CET/CEST
    "na": "America/New_York",   # EST/EDT
}

REGION_VARIANTS = {
    "asia": ["asia", "as", "a", "asea", "asian"],
    "eu":   ["eu", "europe", "eur", "er", "e", "euro", "european"],
    "na":   ["na", "namerica", "northamerica", "noram", "noam", "north america"],
}

def normalize_region(s: str) -> Optional[str]:
    if not s:
        return None
    s_clean = re.sub(r'[^a-zA-Z]', '', s).lower()
    for key, vals in REGION_VARIANTS.items():
        if s_clean == key or s_clean in [v.lower() for v in vals]:
            return key
    return None

def find_tz_in_text(text: str) -> Optional[str]:
    toks = re.findall(r'\b([A-Za-z]{2,5})\b', text.upper())
    for tok in reversed(toks):
        if tok in TZ_ALIASES:
            return TZ_ALIASES[tok]
    return None

def parse_time_to_epoch(time_str: str, region_hint: Optional[str] = None) -> Tuple[int, str]:
    """
    Parse a time expression like '8pm', '8pm ist', '2025-08-31 20:00 CET' into epoch seconds and tz name.
    If no timezone specified, use region_hint's default timezone.
    """
    tz_name = find_tz_in_text(time_str)
    try:
        if tz_name:
            tz = pytz.timezone(tz_name)
        else:
            reg = normalize_region(region_hint) if region_hint else None
            if reg and reg in REGION_DEFAULT_TZ:
                tz = pytz.timezone(REGION_DEFAULT_TZ[reg])
                tz_name = tz.zone
            else:
                tz = pytz.UTC
                tz_name = tz.zone

        now = datetime.now(tz)
        # Try dateutil parse (relative to today)
        try:
            default_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
            dt = dparser.parse(time_str, default=default_dt)
        except Exception:
            # fallback manual parse (e.g., '8pm' or '8:30 pm')
            m = re.search(r'(\d{1,2})(?::(\d{2}))?\s*(am|pm)?', time_str.lower())
            if not m:
                raise ValueError("Could not parse time string.")
            hour = int(m.group(1))
            minute = int(m.group(2) or 0)
            ampm = m.group(3)
            if ampm:
                if ampm == "pm" and hour != 12:
                    hour += 12
                if ampm == "am" and hour == 12:
                    hour = 0
            dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)

        # localize or convert
        if dt.tzinfo is None:
            dt = tz.localize(dt)
        else:
            dt = dt.astimezone(tz)

        if dt < now:
            dt = dt + timedelta(days=1)

        epoch = int(dt.timestamp())
        return epoch, tz.zone
    except Exception as e:
        raise ValueError(f"Time parse error: {e}")

def discord_ts(epoch: int, style: str = "F") -> str:
    return f"<t:{epoch}:{style}>"

# -------------------------
# Scrim state & watcher
# -------------------------
ACTIVE_SCRIMS = {}  # channel_id -> {region, epoch, claimed:bool, claimer_id, author_id, task}
SCRIM_TIMEOUT = 1800  # 30 minutes

async def start_scrim_watcher(channel: discord.abc.Messageable, channel_id: int):
    """
    Watch for 'yes' messages in the given channel to claim the scrim.
    """
    def check(m: discord.Message):
        return m.channel.id == channel_id and m.content.strip().lower() == "yes" and not m.author.bot

    try:
        while True:
            if channel_id not in ACTIVE_SCRIMS:
                return
            msg: discord.Message = await bot.wait_for("message", timeout=SCRIM_TIMEOUT, check=check)
            active = ACTIVE_SCRIMS.get(channel_id)
            if not active:
                return
            if not active.get("claimed"):
                ACTIVE_SCRIMS[channel_id]["claimed"] = True
                ACTIVE_SCRIMS[channel_id]["claimer_id"] = msg.author.id
                await channel.send(f"✅ Scrim claimed by {msg.author.mention}!")
            else:
                await channel.send("sorry, we already got a scrim")
    except asyncio.TimeoutError:
        ACTIVE_SCRIMS.pop(channel_id, None)
        try:
            await channel.send("No **yes** within 30 minutes. Scrim call expired.")
        except Exception:
            pass

# -------------------------
# Slash commands (guild-specific)
# -------------------------
@tree.command(name="help", description="Show bot help", guild=GUILD)
async def slash_help(interaction: discord.Interaction):
    embed = discord.Embed(title="Server Command Guide", description="Commands grouped by access level", color=discord.Color.blurple())
    embed.set_footer(text=f"Requested by {interaction.user}", icon_url=interaction.user.display_avatar.url)
    embed.set_image(url="https://i.imgur.com/1E8oYlB.jpeg")  # change to your banner if you want

    embed.add_field(name="Everyone", value=(
        "`/scrimnotify <region> <time>` — Create a scrim call.\n"
        "Regions: `asia`, `eu`, `na` (variants allowed).\n"
        "Example: `/scrimnotify asia 8pm`"
    ), inline=False)

    embed.add_field(name="Mods", value=(
        "`/activity <text>` — Set bot presence text (Manage Server required).\n"
        "`/cancel` — Cancel active scrim in this channel (Manage Messages required)."
    ), inline=False)

    embed.add_field(name="Trusted", value=(
        "`/trust add @user` — Add a trusted user for channel-trusted ops.\n"
        "`/trust remove @user` — Remove trusted user.\n"
        "`/trust list` — Show trusted users."
    ), inline=False)

    await interaction.response.send_message(embed=embed, ephemeral=False)

@tree.command(name="scrimnotify", description="Create a scrim call (asia/eu/na)", guild=GUILD)
@app_commands.describe(region="Region (asia/eu/na or variants)", time="Time (e.g. 8pm, 20:00 CET, '8pm ist')")
async def slash_scrim(interaction: discord.Interaction, region: str, time: str):
    await interaction.response.defer(thinking=False)
    reg = normalize_region(region)
    if not reg:
        return await interaction.followup.send("Unknown region. Use `asia`, `eu`, or `na` (case-insensitive, variants allowed).")

    try:
        epoch, tzname = parse_time_to_epoch(time, region_hint=reg)
    except Exception as e:
        return await interaction.followup.send(f"Couldn't parse time: {e}\nTry: `/scrimnotify asia 8pm` or include timezone like `CET`, `SGT`, `EST`.")

    # override existing scrim in this channel (user asked new)
    existing = ACTIVE_SCRIMS.get(interaction.channel.id)
    if existing:
        try:
            task = existing.get("task")
            if task and not task.done():
                task.cancel()
        except Exception:
            pass
        ACTIVE_SCRIMS.pop(interaction.channel.id, None)

    ACTIVE_SCRIMS[interaction.channel.id] = {
        "region": reg,
        "epoch": epoch,
        "claimed": False,
        "claimer_id": None,
        "author_id": interaction.user.id,
    }

    text = (f"**Scrim Call – {reg.upper()}**\n"
            f"Time: {discord_ts(epoch, 'F')} ({discord_ts(epoch, 'R')})\n"
            "If you can play, say **yes** in this channel.\n"
            "First **yes** gets it; later ones will be told we've already got a scrim.")
    await interaction.followup.send(text)

    # start watcher
    task = asyncio.create_task(start_scrim_watcher(interaction.channel, interaction.channel.id))
    ACTIVE_SCRIMS[interaction.channel.id]["task"] = task

@tree.command(name="cancel", description="Cancel active scrim in this channel", guild=GUILD)
async def slash_cancel(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_messages:
        return await interaction.response.send_message("You need Manage Messages permission to use this.", ephemeral=True)
    if ACTIVE_SCRIMS.pop(interaction.channel.id, None):
        await interaction.response.send_message("Cancelled the active scrim request for this channel.", ephemeral=False)
    else:
        await interaction.response.send_message("No active scrim here.", ephemeral=True)

@tree.command(name="activity", description="Set the bot's activity (Mods only)", guild=GUILD)
@app_commands.describe(text="Activity text to display")
async def slash_activity(interaction: discord.Interaction, text: str):
    if not interaction.user.guild_permissions.manage_guild:
        return await interaction.response.send_message("You need Manage Server permission to set activity.", ephemeral=True)
    await bot.change_presence(activity=discord.Game(name=text))
    await interaction.response.send_message(f"Activity set to: {text}", ephemeral=True)

# trust group
trust_group = app_commands.Group(name="trust", description="Manage trusted users", guild=GUILD)

@trust_group.command(name="add")
@app_commands.describe(user="Member to add to trusted list")
async def trust_add(interaction: discord.Interaction, user: discord.Member):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
    d = load_trusted()
    if user.id not in d["trusted"]:
        d["trusted"].append(user.id)
        save_trusted(d)
    await interaction.response.send_message(f"Added {user.mention} to trusted users.", ephemeral=True)

@trust_group.command(name="remove")
@app_commands.describe(user="Member to remove from trusted list")
async def trust_remove(interaction: discord.Interaction, user: discord.Member):
    if interaction.user.id != OWNER_ID:
        return await interaction.response.send_message("Only the owner can use this command.", ephemeral=True)
    d = load_trusted()
    if user.id in d["trusted"]:
        d["trusted"].remove(user.id)
        save_trusted(d)
    await interaction.response.send_message(f"Removed {user.mention} from trusted users.", ephemeral=True)

@trust_group.command(name="list")
async def trust_list(interaction: discord.Interaction):
    d = load_trusted()
    if not d["trusted"]:
        return await interaction.response.send_message("No trusted users yet.", ephemeral=True)
    mentions = []
    for uid in d["trusted"]:
        m = interaction.guild.get_member(uid) if interaction.guild else None
        mentions.append(m.mention if m else f"`{uid}`")
    await interaction.response.send_message("Trusted: " + ", ".join(mentions), ephemeral=True)

tree.add_command(trust_group)

# -------------------------
# Message handling for 'yes' (we rely on the scrim watcher, but also accept manual claims)
# -------------------------
@bot.event
async def on_message(message: discord.Message):
    # ignore bots
    if message.author.bot:
        return

    # Let slash commands be processed as usual
    await bot.process_commands(message)

# -------------------------
# Ready: sync guild commands
# -------------------------
@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")
    try:
        await tree.sync(guild=GUILD)
        print("Slash commands synced to guild", GUILD_ID)
    except Exception as e:
        print("Error syncing commands:", e)

# -------------------------
# Keep-alive webserver (Flask) in separate thread
# -------------------------
app = Flask("keepalive")

@app.route("/")
def index():
    return "Bot is running", 200

@app.route("/ping")
def ping():
    return "pong", 200

def run_flask():
    app.run(host="0.0.0.0", port=PORT)

# -------------------------
# Run bot
# -------------------------
if __name__ == "__main__":
    t = threading.Thread(target=run_flask, daemon=True)
    t.start()
    bot.run(DISCORD_TOKEN)
