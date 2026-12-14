from __future__ import annotations

import os
import json
import random
import asyncio
import logging
import re
import io
import base64
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from threading import Thread
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from flask import Flask

# ============================== CONFIG ==============================
TOKEN = os.environ["DISCORD_TOKEN"]
OWNER_ID = 1176149190192152626
PANEL_CHANNEL_ID = 1559030600114118769
ANNOUNCEMENTS_CHANNEL_ID = 1559029372835467284
RESULTS_CHANNEL_ID = 1559029648795369522
TOURNAMENT_CATEGORY_ID = 1559030166414430208
TOURNAMENT_PING_ROLE_ID = 1541715118872731768
HOST_ROLE_ID = 1542739534343700500
DATA_DIR = Path(os.environ.get("DATA_DIR", "."))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATA_FILE = DATA_DIR / "tournament_data.json"
CHEST_API_URL = os.environ.get("CHEST_API_URL", "").rstrip("/")
CHEST_API_KEY = os.environ.get("CHEST_API_KEY", "")
REWARDS = {1: 40, 2: 30, 3: 25, 4: 20, 5: 15, 6: 12, 7: 10, 8: 8, 9: 5, 10: 3}

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("tournix")
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

# Lightweight health endpoint for Railway.
web = Flask(__name__)
@web.get("/")
def health():
    return "Tournament Bot is online!", 200

def run_web():
    web.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), use_reloader=False)
Thread(target=run_web, daemon=True).start()

# ============================== STORAGE ==============================
def fresh_data() -> dict[str, Any]:
    return {"next_id": 1, "tournaments": {}, "reward_transactions": [], "stats": {}, "team_invites": {},
            "linked_accounts": {}, "account_requests": {}, "account_dm_flows": {}, "account_guild_id": None,
            "profiles": {}, "creators": []}

def load_data():
    source_file = DATA_FILE
    if not source_file.exists():
        legacy_file = Path("tournament_data.json")
        if legacy_file.exists() and legacy_file.resolve() != DATA_FILE.resolve():
            source_file = legacy_file
        else:
            return fresh_data()
    try:
        with source_file.open("r", encoding="utf-8") as f:
            obj = json.load(f)
        if not isinstance(obj, dict):
            raise ValueError("Invalid data format")
        base = fresh_data()
        base.update(obj)
        return base
    except Exception:
        log.exception("Could not read tournament data; starting with empty data")
        return fresh_data()

data = load_data()
for _key, _default in (("linked_accounts", {}), ("account_requests", {}), ("account_dm_flows", {}), ("account_guild_id", None), ("profiles", {}), ("creators", [])):
    data.setdefault(_key, _default)
for _t in data.get("tournaments", {}).values():
    _t.setdefault("round_messages", {})
    _ability = str(_t.get("ability", ""))
    _t["ability"] = (_ability.replace("Double Jump", "Power Jump").replace("Slal", "Slap")
                      .replace("<:Double_Jump:1559402537268805712>", "<:Power_Jump:1559402537268805712>")
                      .replace("<:Slal:1559402472412545155>", "<:Slap:1559402472412545155>"))
data_lock = asyncio.Lock()

def save_data():
    tmp = DATA_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(DATA_FILE)

def now_ts() -> int:
    return int(datetime.now(timezone.utc).timestamp())

def get_tour(tid: str):
    return data["tournaments"].get(str(tid))

def tour_by_channel(channel_id: int):
    for tid, t in data["tournaments"].items():
        if int(t.get("channel_id", 0)) == channel_id and t.get("status") not in ("deleted",):
            return tid, t
    return None, None

def is_owner(user: discord.abc.User) -> bool:
    return user.id == OWNER_ID

def has_host_role(member: discord.abc.User) -> bool:
    return isinstance(member, discord.Member) and any(r.id == HOST_ROLE_ID for r in member.roles)

def may_host(member: discord.abc.User) -> bool:
    return is_owner(member) or has_host_role(member)

def host_allowed(member: discord.abc.User, t: dict) -> bool:
    if is_training(t) and member.id == int(t.get("training_student_id", 0)):
        return True
    if is_owner(member):
        return True
    host_ids = t.get("host_ids") or [int(t.get("host_id", 0))]
    return member.id in [int(uid) for uid in host_ids[:3]]

def is_training(t: dict) -> bool:
    return bool(t.get("training"))

# ============================== EMBEDS / VIEWS ==============================
def tournament_embed(tid: str) -> discord.Embed:
    t = get_tour(tid)
    if not t:
        return discord.Embed(title="Tournament not found", color=discord.Color.red())
    players = t.get("players", [])
    start = int(t.get("start_ts", now_ts()))
    registration_open = now_ts() >= start - 1800 and t.get("status") == "registration"
    if t.get("status") == "registration" and not registration_open:
        status = f"Registration opens in {max(0, (start - 1800 - now_ts() + 59)//60)} min"
    else:
        status = "Registration open" if registration_open else t.get("status", "Setup").replace("_", " ").title()
    em = discord.Embed(title=f"🏆 {t.get('name', 'Tournament')}", description=t.get("description") or "No description provided.", color=discord.Color.blurple())
    em.add_field(name="Region", value=t.get("region", "Global"), inline=True)
    em.add_field(name="Game version", value=t.get("version", "—"), inline=True)
    em.add_field(name="Map", value=t.get("map", "—"), inline=True)
    em.add_field(name="Format", value=t.get("format", "1v1"), inline=True)
    em.add_field(name="Ability", value=t.get("ability", "—"), inline=True)
    em.add_field(name="Start time", value=f"<t:{start}:F>\n<t:{start}:R>", inline=True)
    em.add_field(name="Status", value=status, inline=True)
    maximum = int(t.get("max_players", 0))
    em.add_field(name="Players", value=f"{len(players)}/{maximum if maximum else '∞'}", inline=True)
    em.add_field(name="Rewards", value="\n".join(f"**#{place}:** {amount} Normal Chest(s)" for place, amount in REWARDS.items()) + "\n✨ 1% chance: 1 bonus Ultra Chest for the champion", inline=False)
    em.set_footer(text=f"Tournament ID: {tid} • Registration opens 30 minutes before start")
    if t.get("image_url", "").startswith(("https://", "http://")):
        em.set_image(url=t["image_url"])
    return em

def linked_account(user_id: int):
    return data.get("linked_accounts", {}).get(str(user_id))


def nickname_for_user(user_id: int) -> str | None:
    account = linked_account(user_id)
    return str(account.get("nickname", "")).strip() if account else None


def nickname_reserved(nickname: str, exclude_user_id: int | None = None, exclude_request_id: str | None = None) -> bool:
    key = nickname.strip().casefold()
    for uid, account in data.get("linked_accounts", {}).items():
        if exclude_user_id is not None and int(uid) == int(exclude_user_id):
            continue
        if str(account.get("nickname", "")).strip().casefold() == key:
            return True
    for rid, request in data.get("account_requests", {}).items():
        if rid == exclude_request_id or request.get("status") != "pending":
            continue
        reserved = request.get("nickname") if request.get("type") == "register" else request.get("new_nickname") if request.get("type") == "change" else None
        if reserved and str(reserved).strip().casefold() == key:
            return True
    return False


async def register_linked_player(interaction: discord.Interaction, tid: str):
    t = get_tour(tid)
    if not t or t.get("status") != "registration" or now_ts() < int(t.get("start_ts", 0)) - 1800:
        await interaction.response.send_message("Registration is not open yet.", ephemeral=True); return
    if now_ts() >= int(t.get("start_ts", 0)):
        await interaction.response.send_message("Registration is closed.", ephemeral=True); return
    account = linked_account(interaction.user.id)
    if not account:
        await interaction.response.send_message("You must link your Stumble Guys account using the Link Account panel before registering.", ephemeral=True); return
    uid = interaction.user.id
    try:
        team_size = int(str(t.get("format", "1v1")).split("v", 1)[0])
    except (ValueError, IndexError):
        team_size = 1
    if team_size != 1:
        await interaction.response.send_message("This tournament requires a team. Use `!team` to create one.", ephemeral=True); return
    if any(uid in p.get("members", []) for p in t.get("players", [])):
        await interaction.response.send_message("You are already registered for this tournament.", ephemeral=True); return
    nick = str(account.get("nickname", "")).strip()
    if not nick:
        await interaction.response.send_message("Your linked account is invalid. Please contact the bot owner.", ephemeral=True); return
    if any(str(p.get("nickname", "")).casefold() == nick.casefold() for p in t.get("players", [])):
        await interaction.response.send_message("That linked nickname is already registered.", ephemeral=True); return
    cap = int(t.get("max_players", 0))
    if cap and len(t.get("players", [])) >= cap:
        await interaction.response.send_message("This tournament is full.", ephemeral=True); return
    t["players"].append({"members": [uid], "nickname": nick, "team_name": None})
    profile_for(uid)["registered"] = int(profile_for(uid).get("registered", 0)) + 1
    save_data()
    await interaction.response.send_message(f"You are registered as **{discord.utils.escape_markdown(nick)}**!", ephemeral=True)
    await refresh_panel(tid)

class AssignHostSelect(discord.ui.UserSelect):
    def __init__(self, tid: str):
        super().__init__(placeholder="Choose a member to assign as host", min_values=1, max_values=1)
        self.tid = str(tid)

    async def callback(self, interaction: discord.Interaction):
        t = get_tour(self.tid)
        if not t:
            await interaction.response.send_message(embed=discord.Embed(description="❌ Tournament not found.", color=discord.Color.red()), ephemeral=True); return
        ids = t.get("host_ids") or [int(t.get("host_id", 0))]
        if not (is_owner(interaction.user) or int(interaction.user.id) in [int(uid) for uid in ids[:3]]):
            await interaction.response.send_message(embed=discord.Embed(description="❌ Only the bot owner or an assigned host can assign hosts.", color=discord.Color.red()), ephemeral=True); return
        member = self.values[0]
        if not isinstance(member, discord.Member):
            await interaction.response.send_message(embed=discord.Embed(description="❌ Please select a server member.", color=discord.Color.red()), ephemeral=True); return
        if not has_host_role(member) and not is_owner(member):
            await interaction.response.send_message(embed=discord.Embed(description="❌ The selected member must have the Host role.", color=discord.Color.red()), ephemeral=True); return
        ids = t.setdefault("host_ids", [int(t.get("host_id", 0))])
        if member.id in [int(uid) for uid in ids]:
            await interaction.response.send_message(embed=discord.Embed(description=f"✅ {discord.utils.escape_markdown(member.display_name)} is already a host.", color=discord.Color.green()), ephemeral=True); return
        if len(ids) >= 3:
            await interaction.response.send_message(embed=discord.Embed(description="❌ This tournament already has 3 hosts.", color=discord.Color.red()), ephemeral=True); return
        ids.append(member.id)
        save_data()
        try:
            channel = interaction.guild.get_channel(int(t.get("channel_id", 0))) if interaction.guild else None
            if channel:
                await channel.set_permissions(member, view_channel=True, send_messages=False, read_message_history=True, embed_links=False, attach_files=False)
        except discord.HTTPException:
            log.exception("Could not update channel permissions for host %s", member.id)
        names = []
        for uid in ids[:3]:
            m = interaction.guild.get_member(int(uid)) if interaction.guild else None
            names.append(discord.utils.escape_markdown(m.display_name if m else f"User {uid}"))
        em = discord.Embed(title="Host Assigned", description=f"✅ **{discord.utils.escape_markdown(member.display_name)}** was assigned as a host.\n\n**Current hosts:**\n" + "\n".join(f"✅ {name}" for name in names), color=discord.Color.green())
        em.set_footer(text=f"{len(ids[:3])}/3 hosts assigned")
        await interaction.response.send_message(embed=em, ephemeral=True)

class AssignHostView(discord.ui.View):
    def __init__(self, tid: str):
        super().__init__(timeout=120)
        self.add_item(AssignHostSelect(tid))


class TournamentView(discord.ui.View):
    def __init__(self, tid: str):
        super().__init__(timeout=None)
        self.tid=str(tid); t=get_tour(self.tid) or {}
        start=int(t.get("start_ts",now_ts())); opened=now_ts() >= start-1800 and t.get("status")=="registration"
        maxp=int(t.get("max_players",0)); count=len(t.get("players",[])); locked=t.get("status")!="registration" or (maxp and count>=maxp)
        remaining=max(0,(start-1800-now_ts()+59)//60)
        reg=discord.ui.Button(label=(f"Register {count}/{maxp}" if opened else f"Opens in {remaining} min"),style=discord.ButtonStyle.success if opened and not locked else discord.ButtonStyle.secondary,custom_id=f"tour:register:{tid}",disabled=not opened or bool(locked))
        reg.callback=self.register; self.add_item(reg)
        # Removing registration stays available even when the tournament is full.
        # A player may withdraw any time after registration opens and before start.
        unreg_locked = t.get("status") != "registration" or now_ts() < start - 1800 or now_ts() >= start
        unreg=discord.ui.Button(label="Remove Registration",style=discord.ButtonStyle.danger,custom_id=f"tour:unregister:{tid}",disabled=bool(unreg_locked))
        unreg.callback=self.unregister; self.add_item(unreg)
        host_button = discord.ui.Button(label="Host", style=discord.ButtonStyle.primary, custom_id=f"tour:host:{tid}")
        host_button.callback = self.host_assign; self.add_item(host_button)
        players_button = discord.ui.Button(label=f"Players ({count})", style=discord.ButtonStyle.secondary, custom_id=f"tour:players:{tid}")
        players_button.callback = self.show_players; self.add_item(players_button)
        prizes_button = discord.ui.Button(label="Prizes Details", style=discord.ButtonStyle.secondary, custom_id=f"tour:prizes:{tid}")
        prizes_button.callback = self.prizes_details; self.add_item(prizes_button)
    async def register(self,i):
        t=get_tour(self.tid)
        if not t or t.get("status")!="registration" or now_ts()<int(t.get("start_ts",0))-1800:
            await i.response.send_message("Registration is not open yet.",ephemeral=True); return
        cap=int(t.get("max_players",0))
        if cap and len(t.get("players",[]))>=cap:
            await i.response.send_message("This tournament is full.",ephemeral=True); return
        await register_linked_player(i, self.tid)
    async def unregister(self,i):
        t=get_tour(self.tid)
        if not t or t.get("status")!="registration" or now_ts()<int(t.get("start_ts",0))-1800 or now_ts()>=int(t.get("start_ts",0)):
            await i.response.send_message("Registration changes are closed.",ephemeral=True); return
        before_players = list(t.get("players", []))
        removed_players = [p for p in before_players if i.user.id in [int(uid) for uid in p.get("members", [])]]
        if not removed_players:
            await i.response.send_message("You are not registered for this tournament.", ephemeral=True)
            return

        # Removing a team registration removes that whole team from the player list.
        removed_member_ids = {int(uid) for player in removed_players for uid in player.get("members", [])}
        t["players"] = [p for p in before_players if p not in removed_players]

        # Make any team invitation used for this tournament available again.
        for invite in data.get("team_invites", {}).values():
            if str(invite.get("registered_tournament_id", "")) == str(self.tid) and (
                removed_member_ids.intersection({int(invite.get("creator_id", 0))} | {int(uid) for uid in invite.get("invitees", [])})
            ):
                invite["status"] = "accepted"
                invite.pop("registered_tournament_id", None)

        save_data()
        await i.response.send_message("You have been removed from this tournament's registration.", ephemeral=True)
        await refresh_panel(self.tid)
    async def host_assign(self, i):
        t = get_tour(self.tid)
        if not t:
            await i.response.send_message(embed=discord.Embed(description="❌ Tournament not found.", color=discord.Color.red()), ephemeral=True); return
        if not (is_owner(i.user) or has_host_role(i.user)):
            await i.response.send_message(embed=discord.Embed(description="❌ You need the Host role to become a host of this tournament.", color=discord.Color.red()), ephemeral=True); return
        ids = [int(uid) for uid in (t.get("host_ids") or [int(t.get("host_id", 0))]) if int(uid)]
        if i.user.id in ids:
            await i.response.send_message(embed=discord.Embed(description="✅ You are already a host of this tournament.", color=discord.Color.green()), ephemeral=True); return
        if len(ids) >= 3:
            await i.response.send_message(embed=discord.Embed(description="❌ This tournament already has the maximum of 3 hosts.", color=discord.Color.red()), ephemeral=True); return
        ids.append(i.user.id)
        t["host_ids"] = ids[:3]
        save_data()
        try:
            channel = i.guild.get_channel(int(t.get("channel_id", 0))) if i.guild else None
            if channel and isinstance(i.user, discord.Member):
                await channel.set_permissions(i.user, view_channel=True, send_messages=True, read_message_history=True, embed_links=False, attach_files=False)
        except discord.HTTPException:
            log.exception("Could not grant tournament channel permissions to host %s", i.user.id)
        em = discord.Embed(title="✅ Host Assigned", description=f"{i.user.mention} is now a host of this tournament. You can use bot commands in the tournament channel.", color=discord.Color.green())
        em.set_footer(text=f"{len(ids)}/3 hosts assigned")
        await i.response.send_message(embed=em, ephemeral=True)

    async def show_players(self, i):
        t = get_tour(self.tid)
        if not t:
            await i.response.send_message(embed=discord.Embed(description="❌ Tournament not found.", color=discord.Color.red()), ephemeral=True); return
        lines = []
        for index, player in enumerate(t.get("players", []), 1):
            if t.get("training"):
                lines.append(f"**{index}.** {discord.utils.escape_markdown(player.get('nickname', 'Training Bot'))}")
            else:
                mentions = " / ".join(f"<@{int(uid)}>" for uid in player.get("members", []))
                nickname = discord.utils.escape_markdown(player.get("nickname", "Player"))
                lines.append(f"**{index}.** {mentions or 'Unknown player'}\n-# <:player_name:1558926926675054652> {nickname}")
        em = discord.Embed(title=f"👥 Registered Players — {t.get('name', 'Tournament')}", description="\n".join(lines) if lines else "No players have registered yet.", color=discord.Color.blurple())
        em.set_footer(text=f"Total: {len(t.get('players', []))}")
        await i.response.send_message(embed=em, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    async def prizes_details(self, i):
        em = discord.Embed(title="🎁 Prizes Details", description="\n".join(f"**#{place}:** {amount} Normal Chest(s)" for place, amount in REWARDS.items()) + "\n✨ Champion: 1% chance to receive 1 bonus Ultra Chest", color=discord.Color.gold())
        await i.response.send_message(embed=em, ephemeral=True)

async def refresh_panel(tid: str):
    t = get_tour(tid)
    if not t: return
    try:
        channel = bot.get_channel(int(t["channel_id"])) or await bot.fetch_channel(int(t["channel_id"]))
        msg = await channel.fetch_message(int(t["panel_message_id"]))
        await msg.edit(embed=tournament_embed(tid), view=TournamentView(tid))
    except (KeyError, discord.HTTPException, discord.NotFound, discord.Forbidden):
        log.exception("Could not refresh tournament panel %s", tid)

# ============================== CREATION FLOW ==============================
class TourDetailsModal(discord.ui.Modal, title="Classic Tournament — Details"):
    description = discord.ui.TextInput(label="Description", style=discord.TextStyle.paragraph, required=False, max_length=800)
    region = discord.ui.TextInput(label="Region", placeholder="EU / Global / ...", required=False, max_length=40)
    image_url = discord.ui.TextInput(label="Image URL (optional)", placeholder="https://...", required=False, max_length=300)
    def __init__(self, channel_id: int, creator_id: int, first: dict):
        super().__init__(); self.channel_id=channel_id; self.creator_id=creator_id; self.first=first
    async def on_submit(self, i: discord.Interaction):
        self.first["region"] = str(self.region.value).strip() or "Global"
        self.first["image_url"] = str(self.image_url.value).strip()
        description = str(self.description.value).strip()
        await i.response.send_message(
            "Choose the tournament start time. Times are shown in **Baku time (UTC+4)**.",
            view=StartTimeSelectView(self.first, self.creator_id, description),
            ephemeral=True,
        )


class StartTimeSelect(discord.ui.Select):
    def __init__(self, first: dict, creator_id: int, description: str):
        self.first, self.creator_id, self.description_text = first, creator_id, description
        now = datetime.now(ZoneInfo("Asia/Baku"))
        minute = 30 if now.minute < 30 else 60
        base = now.replace(minute=0, second=0, microsecond=0)
        if minute == 60:
            base += timedelta(hours=1)
        else:
            base = base.replace(minute=30)
        options = []
        for step in range(25):
            slot = base + timedelta(minutes=30 * step)
            stamp = int(slot.timestamp())
            options.append(discord.SelectOption(
                label=slot.strftime("%d %b • %H:%M"),
                value=str(stamp),
                description=f"Starts in about {max(1, int((stamp - now.timestamp()) // 60))} minutes",
            ))
        super().__init__(
            placeholder="Select tournament start time",
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"tour_start_time_{creator_id}",
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.creator_id:
            await interaction.response.send_message("Only the person who started this setup can choose the time.", ephemeral=True)
            return
        start_ts = int(self.values[0])
        if start_ts <= now_ts() + 1800:
            await interaction.response.send_message(
                "That time is now too close. Start the setup again to get an updated time list.",
                ephemeral=True,
            )
            return
        await interaction.response.edit_message(
            content="Choose one or more abilities. `All` replaces individual abilities.",
            view=AbilitySelectView(self.first, self.creator_id, start_ts, self.description_text),
        )


class StartTimeSelectView(discord.ui.View):
    def __init__(self, first: dict, creator_id: int, description: str):
        super().__init__(timeout=600)
        self.add_item(StartTimeSelect(first, creator_id, description))

ABILITY_OPTIONS = [
    ("Cat Splat", "<:Cat_Splat:1582004897015005266>"),
    ("Love Bomb", "<:Love_Bomb:1582004909140607107>"),
    ("Shield", "<:Shield:1559402546328764466>"),
    ("Rock Slam", "<:Rock_Slam:1559402523604033616>"),
    ("Invisible", "<:Invisible:1559402543023525888>"),
    ("Sword", "<:Sword:1559402540913664030>"),
    ("Ball", "<:Ball:1559402538829086751>"),
    ("Power Jump", "<:Power_Jump:1559402537268805712>"),
    ("Rake", "<:Rake:1559402534161088574>"),
    ("Stickybomb", "<:Stickybomb:1559402530256191528>"),
    ("Boost", "<:Boost:1559402527559131216>"),
    ("Speed Gel", "<:SpeedGeel:1559402525302456430>"),
    ("Shutdown", "<:Shutdown:1559402521544626307>"),
    ("Bumper Field", "<:Bumber_Field:1559402519241691208>"),
    ("Hat Hop", "<:Hat_Hop:1559402518180790362>"),
    ("Pollo Stick", "<:Pollo_Stick:1559402516280639508>"),
    ("Briefcase", "<:BriefCase:1559402493195059250>"),
    ("Block Throw", "<:Block_Throw:1559402476476698634>"),
    ("Hug", "<:Hug:1559402511981486180>"),
    ("Chicken Bomb", "<:Chicken_Bomb:1559402509859037214>"),
    ("Punch", "<:Punch:1559402508303073301>"),
    ("Rewind", "<:Rewind:1559402506524696636>"),
    ("Kick", "<:Kick:1559402503013933156>"),
    ("Gust", "<:Gust:1559402499943833600>"),
    ("Banane", "<:Banane:1559402496965869598>"),
    ("Glader", "<:Glader:1559402494994681898>"),
    ("Switch", "<:Switch:1559402491513413732>"),
    ("Block Wall", "<:Block_Wall:1559402486765326426>"),
    ("Dice Roll", "<:Dice_Roll:1559402488447377568>"),
    ("Bolt", "<:Bolt:1559402484135628921>"),
    ("Hook Dash", "<:Hook_Dash:1559402482495660144>"),
    ("SnowBall", "<:SnowBall:1559402480167690321>"),
    ("Spit", "<:Spit:1559402478003429396>"),
    ("Chop", "<:Chop:1559402474798841916>"),
    ("Slap", "<:Slap:1559402472412545155>"),
]
ALL_ABILITY = ("All", "All")

class AbilitySelect(discord.ui.Select):
    def __init__(self, first: dict, creator_id: int, start_ts: int, description: str, page: int = 0, selected=None):
        self.first, self.creator_id, self.start_ts, self.description_text = first, creator_id, start_ts, description
        self.page = page
        self.selected = list(selected or [])
        page_size = 22
        page_items = ABILITY_OPTIONS[page * page_size:(page + 1) * page_size]
        opts = [discord.SelectOption(label=name, value=name, emoji=discord.PartialEmoji.from_str(emoji)) for name, emoji in page_items]
        opts.append(discord.SelectOption(label="All", value="__ALL__", description="Use all 33 abilities"))
        opts.append(discord.SelectOption(label="None", value="__NONE__", description="Tournament without abilities"))
        if page < 1:
            opts.append(discord.SelectOption(label="Next Page ➜", value="__NEXT__", description="See more abilities"))
        else:
            opts.append(discord.SelectOption(label="⬅ Previous Page", value="__PREV__", description="Return to the previous page"))
        super().__init__(placeholder=f"Choose abilities — page {page + 1}/2", min_values=1, max_values=len(opts), options=opts, custom_id=f"tour_ability_select_{page}")
    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.creator_id:
            await interaction.response.send_message("Only the person who started this setup can choose abilities.", ephemeral=True); return
        values = list(self.values)
        if "__NEXT__" in values or "__PREV__" in values:
            page = 1 if "__NEXT__" in values else 0
            picked = [v for v in values if not v.startswith("__")]
            if "__ALL__" in values:
                picked = ["All"]
            elif "__NONE__" in values:
                picked = ["None"]
            elif self.selected and self.selected not in (["All"], ["None"]):
                picked = list(dict.fromkeys(self.selected + picked))
            await interaction.response.edit_message(content="Choose one or more abilities. `All` replaces individual abilities.", view=AbilitySelectView(self.first, self.creator_id, self.start_ts, self.description_text, page, picked))
            return
        if "__ALL__" in values:
            selected = ["All"]
        elif "__NONE__" in values:
            selected = ["None"]
        else:
            selected = list(dict.fromkeys(self.selected + values))
            selected = [v for v in selected if v not in ("All", "None")]
        # Keep the select to 25 visible options; submit with the Finish button.
        await interaction.response.edit_message(content="Selected: " + (", ".join(selected) if selected else "All") + "\nPress **Use selected abilities** when finished.", view=AbilitySelectView(self.first, self.creator_id, self.start_ts, self.description_text, self.page, selected))

class AbilitySelectView(discord.ui.View):
    def __init__(self, first: dict, creator_id: int, start_ts: int, description: str, page: int = 0, selected=None):
        super().__init__(timeout=300)
        self.first, self.creator_id, self.start_ts, self.description_text = first, creator_id, start_ts, description
        self.page, self.selected = page, list(selected or [])
        self.add_item(AbilitySelect(first, creator_id, start_ts, description, page, self.selected))
    @discord.ui.button(label="Use selected abilities", style=discord.ButtonStyle.success, row=1)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.creator_id:
            await interaction.response.send_message("Only the person who started this setup can finish it.", ephemeral=True); return
        selected = self.selected or ["All"]
        if "All" in selected:
            ability = "All"
        elif "None" in selected:
            ability = "None"
        else:
            ability = ", ".join(f"{dict(ABILITY_OPTIONS).get(name, '')} {name}".strip() for name in selected)
        await create_tournament(interaction, self.first, self.creator_id, self.start_ts, self.description_text, ability)

async def create_tournament(i: discord.Interaction, first: dict, creator_id: int, start_ts: int, description: str, ability: str):
    await i.response.defer(ephemeral=True, thinking=True)
    guild = i.guild
    category = guild.get_channel(TOURNAMENT_CATEGORY_ID) if guild else None
    if not isinstance(category, discord.CategoryChannel):
        await i.followup.send("The tournament category was not found. Check TOURNAMENT_CATEGORY_ID.", ephemeral=True); return
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(first.get("name", "tournament")).lower()).strip("-_")[:70] or "tournament"
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True, embed_links=True, attach_files=True),
    }
    # Read-only access role requested for tournament channels.
    viewer_role = guild.get_role(1546987754968326154)
    if viewer_role:
        overwrites[viewer_role] = discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=True, embed_links=False, attach_files=False)
    # The creator and Host role can view and manage the tournament channel.
    creator = guild.get_member(creator_id)
    if creator:
        overwrites[creator] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, embed_links=False, attach_files=False)
    host_role = guild.get_role(HOST_ROLE_ID)
    if host_role:
        # Members with the Host role can send normal messages; bot commands still check assigned host status.
        overwrites[host_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, embed_links=False, attach_files=False)
    owner_member = guild.get_member(OWNER_ID)
    if owner_member:
        overwrites[owner_member] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True, embed_links=False, attach_files=False)
    try:
        channel = await guild.create_text_channel(f"🎮┃{slug}", category=category, overwrites=overwrites, reason="Tournament created")
    except discord.HTTPException:
        log.exception("Failed creating tournament channel")
        await i.followup.send("I could not create the tournament channel. Check my channel permissions.", ephemeral=True); return
    tid = str(data["next_id"]); data["next_id"] += 1
    t = {**first, "id": tid, "guild_id": guild.id, "channel_id": channel.id,
         "host_id": creator_id, "host_ids": [creator_id], "created_by": creator_id, "start_ts": start_ts,
         "description": description, "ability": ability,
         "status": "registration", "players": [], "rounds": [], "matches": [], "qualified": [],
         "ping_30_sent": False, "ping_open_sent": False, "cancelled_compensation_sent": False,
         "rewarded": [], "training": False, "panel_message_id": None}
    data["tournaments"][tid] = t; save_data()
    await channel.send(content=f"<@&{TOURNAMENT_PING_ROLE_ID}>", allowed_mentions=discord.AllowedMentions(roles=True))
    panel = await channel.send(embed=tournament_embed(tid), view=TournamentView(tid))
    t["panel_message_id"] = panel.id; save_data()
    ann = bot.get_channel(ANNOUNCEMENTS_CHANNEL_ID)
    if ann:
        announcement = discord.Embed(title=f"🏆 {t['name']}", description=f"A new tournament is available!\n[Open tournament channel]({channel.jump_url})", color=discord.Color.blurple())
        announcement.add_field(name="Start time", value=f"<t:{start_ts}:F>\n<t:{start_ts}:R>", inline=True)
        announcement.add_field(name="Region", value=t.get("region", "Global"), inline=True)
        announcement.add_field(name="Version / Format", value=f"{t.get('version','—')} · {t.get('format','1v1')}", inline=True)
        announcement.add_field(name="Map", value=t.get("map", "—"), inline=True)
        announcement.add_field(name="Ability", value=t.get("ability", "—"), inline=False)
        announcement.add_field(name="Rewards", value="\n".join(f"**#{place}:** {amount} Normal Chest(s)" for place, amount in REWARDS.items()) + "\n✨ 1% chance: 1 bonus Ultra Chest for the champion", inline=False)
        if t.get("image_url", "").startswith(("https://", "http://")): announcement.set_image(url=t["image_url"])
        await ann.send(embed=announcement)
    await i.followup.send(f"Tournament created: {channel.mention}", ephemeral=True)

class ClassicTourModal(discord.ui.Modal, title="Classic Tournament — Setup"):
    name = discord.ui.TextInput(label="Tournament name", placeholder="rull", max_length=80)
    version = discord.ui.TextInput(label="Game version", placeholder="0.103", max_length=20)
    map_name = discord.ui.TextInput(label="Map", placeholder="Block Dash Classic", max_length=80)
    format_name = discord.ui.TextInput(label="Format", placeholder="1v1, 2v2, 3v3", max_length=10)
    max_players = discord.ui.TextInput(label="Maximum players / teams", placeholder="16", max_length=4)
    def __init__(self, channel_id: int, creator_id: int):
        super().__init__(); self.channel_id=channel_id; self.creator_id=creator_id
    async def on_submit(self, i: discord.Interaction):
        try: maximum = int(str(self.max_players.value).strip())
        except ValueError:
            await i.response.send_message("Maximum players must be a number.", ephemeral=True); return
        if maximum < 2 or maximum > 500:
            await i.response.send_message("Maximum players must be between 2 and 500.", ephemeral=True); return
        fmt = str(self.format_name.value).strip().lower()
        if not re.fullmatch(r"([1-9][0-9]?)v\1", fmt):
            await i.response.send_message("Format must use matching team sizes, such as `1v1`, `2v2`, or `3v3`.", ephemeral=True); return
        first = {"name": str(self.name.value).strip(), "version": str(self.version.value).strip(), "map": str(self.map_name.value).strip(), "format": fmt, "max_players": maximum}
        await i.response.send_message(
            "Setup details are ready. Continue to enter the start time, description, and ability.",
            view=ContinueDetailsView(self.channel_id, self.creator_id, first), ephemeral=True
        )

class ContinueDetailsView(discord.ui.View):
    def __init__(self, channel_id: int, creator_id: int, first: dict):
        super().__init__(timeout=300)
        self.channel_id = channel_id
        self.creator_id = creator_id
        self.first = first
    @discord.ui.button(label="Continue setup", style=discord.ButtonStyle.primary)
    async def continue_setup(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.creator_id:
            await interaction.response.send_message("Only the person who started this setup can continue.", ephemeral=True)
            return
        await interaction.response.send_modal(TourDetailsModal(self.channel_id, self.creator_id, self.first))

class CreationPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        b = discord.ui.Button(label="Classic Tour", style=discord.ButtonStyle.primary, emoji="🏆", custom_id="tour:create:classic")
        b.callback = self.classic; self.add_item(b)
    async def classic(self, i: discord.Interaction):
        if i.channel_id != PANEL_CHANNEL_ID:
            await i.response.send_message("Use the tournament creation panel in the designated channel.", ephemeral=True); return
        if not may_host(i.user):
            await i.response.send_message("Only the bot owner or a member with the Host role can create tournaments.", ephemeral=True); return
        await i.response.send_modal(ClassicTourModal(i.channel_id, i.user.id))

class CreateGroup(app_commands.Group):
    def __init__(self): super().__init__(name="create", description="Create bot panels")
    @app_commands.command(name="tour", description="Post the tournament creation panel")
    @app_commands.describe(channel="Channel where the creation panel should be posted")
    async def tour(self, interaction: discord.Interaction, channel: discord.TextChannel):
        if not (is_owner(interaction.user) or has_host_role(interaction.user)):
            await interaction.response.send_message("Only the bot owner or a member with the Host role can create the panel.", ephemeral=True); return
        if channel.id != PANEL_CHANNEL_ID:
            await interaction.response.send_message(f"Please select <#{PANEL_CHANNEL_ID}>.", ephemeral=True); return
        embed = discord.Embed(title="🏆 Tournament Creation", description="Choose a tournament type to begin.", color=discord.Color.blurple())
        await channel.send(embed=embed, view=CreationPanelView())
        await interaction.response.send_message("Creation panel posted.", ephemeral=True)

bot.tree.add_command(CreateGroup())

# ============================== BRACKET / RESULTS ==============================
def current_matches(t):
    return t.get("rounds", [])[-1] if t.get("rounds") else []

RANKS = [
    (60, "<:Ch_TR:1582015828755353732>"),
    (45, "<:Champion_Rank:1558927094958784706>"),
    (35, "<:Master_Rank:1558927098519748699>"),
    (25, "<:Platimum_Rank:1558927100780609578>"),
    (20, "<:Gold_Rank:1558927096796028928>"),
    (15, "<:Silver_Rank:1558927104471736361>"),
    (10, "<:Bronze_Rank:1558927093444644864>"),
    (5, "<:Wood_Rank:1558927106145263666>"),
    (1, "<:UnRank:1558927107839623341>"),
]

def profile_for(uid: int):
    return data.setdefault("profiles", {}).setdefault(str(int(uid)), {"rp": 0, "wins": 0, "registered": 0, "awarded_matches": []})

def level_cost(level: int) -> int:
    # Cost to advance from this level to the next.
    return 250 + 20 * max(0, int(level) - 1) ** 2

def level_for(rp: int):
    remaining = max(0, int(rp))
    level = 1
    while remaining >= level_cost(level):
        remaining -= level_cost(level)
        level += 1
    return level, remaining

def rank_emoji(level: int):
    for threshold, emoji in RANKS:
        if level >= threshold:
            return emoji
    return "<:UnRank:1558927107839623341>"

def decorated_name(uid: int, fallback: str = ""):
    prof = profile_for(uid)
    level, _ = level_for(prof.get("rp", 0))
    tags = []
    if int(uid) in [int(x) for x in data.get("creators", [])]:
        tags.append("<:CC:1558926935500001321>")
    tags.append(rank_emoji(level))
    return (" ".join(tags) + " " + fallback).strip()

def player_label(t, uid):
    uid = int(uid)
    guild = bot.get_guild(int(t.get("guild_id", 0))) if t else None
    member = guild.get_member(uid) if guild else None
    discord_name = member.display_name if member else f"User {uid}"
    return decorated_name(uid, discord_name)

def award_match_rp(tid: str, match: dict, winner_ids: list[int]):
    t = get_tour(tid)
    if not t or t.get("training"):
        return
    match_key = f"{tid}:{match.get('id', match.get('number', 'unknown'))}"
    awarded = set(match.get("rp_awarded_users", []))
    for raw_uid in winner_ids:
        uid = int(raw_uid)
        if uid <= 0 or uid in awarded:
            continue
        prof = profile_for(uid)
        base_amount = random.randint(30, 100)
        boost_until = int(prof.get("rp_boost_until", 0) or 0)
        boosted = boost_until > now_ts()
        amount = base_amount * (2 if boosted else 1)
        prof["rp"] = int(prof.get("rp", 0)) + amount
        match.setdefault("rp_awards", {})[str(uid)] = {"base": base_amount, "amount": amount, "boosted": boosted}
        prof["wins"] = int(prof.get("wins", 0)) + 1
        prof.setdefault("awarded_matches", []).append(match_key)
        awarded.add(uid)
    match["rp_awarded_users"] = sorted(awarded)
    save_data()

def player_record(t, uid):
    return next((p for p in t.get("players", []) if uid in p.get("members", [])), None)

def match_embed(t, match, round_no):
    status = match.get("status", "WAITING")
    emoji = {"WAITING":"<:WAITING:1558927102856921248>", "PROCESSING":"<:Search:1558926999966195783>", "FINISHED":"<:Winner:1558926977992360026>", "BYE":"<:Winner:1558926977992360026>"}.get(status, "<:WAITING:1558927102856921248>")
    label = {"WAITING":"WAITING", "PROCESSING":"PROGRESS", "FINISHED":"FINISHED", "BYE":"FINISHED"}.get(status, status)
    def side(key, nickkey):
        ids = match.get(key, [])
        if not ids: return "**EMPTY**"
        mentions = " / ".join(f"<@{uid}>" for uid in ids if int(uid) > 0)
        nick = discord.utils.escape_markdown(match.get(nickkey, "Player"))
        return (mentions + "\n-# <:player_name:1558926926675054652> " + nick).strip()
    em = discord.Embed(title=f"{emoji} MATCH #{match.get('number', 1)} {label}", color=discord.Color.green() if status == "FINISHED" else discord.Color.red() if status == "PROCESSING" else discord.Color.blurple())
    em.description = f"{side('members1','nickname1')}\n\n<:vs:1558927022321967104> **Vs**\n\n{side('members2','nickname2')}"
    em.add_field(name="Round", value=f"R{round_no}", inline=True)
    em.add_field(name="Region", value=t.get("region", "Global"), inline=True)
    em.add_field(name="Version", value=t.get("version", "—"), inline=True)
    em.add_field(name="Format", value=t.get("format", "1v1"), inline=True)
    em.add_field(name="Map", value=t.get("map", "—"), inline=True)
    em.add_field(name="Ability", value=t.get("ability", "—"), inline=False)
    em.add_field(name="Tournament starts", value=f"<t:{int(t.get('start_ts', now_ts()))}:F>", inline=False)
    if t.get("image_url", "").startswith(("https://", "http://")): em.set_image(url=t["image_url"])
    if match.get("winner"):
        winner_id = match["winner"][0]
        em.add_field(name="Qualified", value=f"⬇️➡️ <@{winner_id}> — **{discord.utils.escape_markdown(player_label(t, winner_id))}**", inline=False)
    return em

async def replace_match_message(tid, match, round_no):
    # Each !match / !qual update posts a fresh bracket message and removes the previous one.
    await update_round_bracket(tid, round_no, force_new=True)

class BracketView(discord.ui.View):
    def __init__(self, tid: str, round_no: int):
        super().__init__(timeout=None)
        self.tid = str(tid); self.round_no = int(round_no)
        q = discord.ui.Button(label="Qualified", style=discord.ButtonStyle.secondary, custom_id=f"bracket:qualified:{tid}:{round_no}")
        q.callback = self.qualified; self.add_item(q)
        code = discord.ui.Button(label="My Code", style=discord.ButtonStyle.primary, custom_id=f"bracket:mycode:{tid}:{round_no}")
        code.callback = self.mycode; self.add_item(code)
        t = get_tour(self.tid) or {}; matches = t.get("rounds", [])
        final_ready = bool(matches and len(matches[-1]) == 1 and matches[-1][0].get("status") not in ("FINISHED", "BYE"))
        if final_ready:
            win = discord.ui.Button(label="Set Winner", style=discord.ButtonStyle.success, custom_id=f"bracket:winner:{tid}:{round_no}")
            win.callback = self.set_winner; self.add_item(win)
    async def qualified(self, interaction: discord.Interaction):
        t = get_tour(self.tid)
        if not t or self.round_no > len(t.get("rounds", [])):
            await interaction.response.send_message(embed=discord.Embed(description="❌ Round not found.", color=discord.Color.red()), ephemeral=True); return
        matches = t["rounds"][self.round_no-1]
        ids=[]
        for m in matches:
            for uid in (m.get("winner") or []):
                if uid not in ids: ids.append(uid)
        desc = "\n".join(f"✅ {discord.utils.escape_markdown(player_label(t, uid))}" for uid in ids) or "No players have qualified yet."
        await interaction.response.send_message(embed=discord.Embed(title=f"Qualified — R{self.round_no}", description=desc, color=discord.Color.green()), ephemeral=True)
    async def mycode(self, interaction: discord.Interaction):
        t = get_tour(self.tid)
        if not t or not any(interaction.user.id in p.get("members", []) for p in t.get("players", [])):
            await interaction.response.send_message(embed=discord.Embed(description="❌ You are not a participant in this tournament.", color=discord.Color.red()), ephemeral=True); return
        match = next((m for rnd in t.get("rounds", []) for m in rnd if interaction.user.id in m.get("members1", []) + m.get("members2", []) and m.get("status") == "PROCESSING"), None)
        if not match or not match.get("code"):
            await interaction.response.send_message(embed=discord.Embed(description="❌ Your room code is not available right now.", color=discord.Color.red()), ephemeral=True); return
        await interaction.response.send_message(embed=discord.Embed(title="🔐 My Code", description=f"Room code: **`{match['code']}`**", color=discord.Color.blurple()), ephemeral=True)
    async def set_winner(self, interaction: discord.Interaction):
        t = get_tour(self.tid)
        if not t or not host_allowed(interaction.user, t):
            await interaction.response.send_message(embed=discord.Embed(description="❌ Only a host can set the winner.", color=discord.Color.red()), ephemeral=True); return
        matches = current_matches(t)
        if len(matches) != 1 or matches[0].get("status") in ("FINISHED", "BYE"):
            await interaction.response.send_message(embed=discord.Embed(description="❌ Set Winner is available only for an unfinished final match.", color=discord.Color.red()), ephemeral=True); return
        m = matches[0]
        options=[]
        guild = interaction.guild
        for uid in m.get("members1", []) + m.get("members2", []):
            if int(uid) > 0:
                member = guild.get_member(int(uid)) if guild else None
                if member is None and guild:
                    try:
                        member = await guild.fetch_member(int(uid))
                    except (discord.HTTPException, discord.NotFound):
                        member = None
                discord_name = member.display_name if member else f"User {uid}"
                options.append(discord.SelectOption(label=discord_name[:100], value=str(uid)))
            elif int(uid) < 0:
                options.append(discord.SelectOption(label=f"Training Bot {abs(int(uid))}", value=str(uid)))
        if not options:
            await interaction.response.send_message(embed=discord.Embed(description="❌ No final-match players found.", color=discord.Color.red()), ephemeral=True); return
        view = FinalWinnerSelect(self.tid, options)
        await interaction.response.send_message(embed=discord.Embed(title="Set Winner", description="Choose the final winner.", color=discord.Color.blurple()), view=view, ephemeral=True)

class FinalWinnerSelect(discord.ui.View):
    def __init__(self, tid: str, options):
        super().__init__(timeout=120); self.tid = str(tid)
        select = discord.ui.Select(placeholder="Select winner", min_values=1, max_values=1, options=options)
        select.callback = self.choose; self.add_item(select)
    async def choose(self, interaction: discord.Interaction):
        t = get_tour(self.tid)
        if not t or not host_allowed(interaction.user, t):
            await interaction.response.send_message(embed=discord.Embed(description="❌ You cannot set this winner.", color=discord.Color.red()), ephemeral=True); return
        matches = current_matches(t)
        if len(matches) != 1:
            await interaction.response.send_message(embed=discord.Embed(description="❌ Final match not found.", color=discord.Color.red()), ephemeral=True); return
        m = matches[0]; uid = int(interaction.data["values"][0])
        if uid not in m.get("members1", []) + m.get("members2", []):
            await interaction.response.send_message(embed=discord.Embed(description="❌ This player is not in the final match.", color=discord.Color.red()), ephemeral=True); return
        m["winner"] = list(m["members1"] if uid in m["members1"] else m["members2"]); m["status"] = "FINISHED"
        loser_ids = list(m["members2"] if uid in m["members1"] else m["members1"])
        t.setdefault("qualified", [])
        for x in m["winner"]:
            if x not in t["qualified"]: t["qualified"].append(x)
        award_match_rp(self.tid, m, m["winner"])
        save_data(); await update_round_bracket(self.tid, len(t.get("rounds", [])), force_new=True)
        await finish_tournament(self.tid)
        winner_name = f"Training Bot {abs(uid)}" if uid < 0 else player_label(t, uid)
        award = (m.get("rp_awards") or {}).get(str(uid), {})
        award_text = f"\nRP: **+{award.get('amount', 0)}**" if uid > 0 else ""
        results_embed = discord.Embed(title="<:Tournament:1558927087975534613> Match Results", description=f"<:Winner:1558926977992360026> **Winner:** <@{uid}> — {discord.utils.escape_markdown(winner_name)}{award_text}\n<:Error:1558926997789474968> **Defeated:** " + (", ".join(f"<@{x}>" for x in loser_ids if x > 0) or "—"), color=discord.Color.gold())
        results_embed.add_field(name="Tournament", value=t.get("name", "Tournament"), inline=False)
        result_channel = bot.get_channel(int(t.get("channel_id", 0)))
        if result_channel:
            await result_channel.send(embed=results_embed)
        await interaction.response.send_message(embed=discord.Embed(description=f"<:Winner:1558926977992360026> Winner set: **{discord.utils.escape_markdown(winner_name)}**. Results published.", color=discord.Color.green()), ephemeral=True)

async def update_round_bracket(tid, round_no, force_new=False):
    t=get_tour(tid); ch=bot.get_channel(int(t["channel_id"])) if t else None
    if not t or not ch or round_no < 1 or round_no > len(t.get("rounds", [])): return
    old_id=(t.get("round_messages") or {}).get(str(round_no))
    matches=t["rounds"][round_no-1]
    lines=[]; qualified=[]
    for m in matches:
        status=m.get("status", "WAITING")
        icon={"WAITING":"<:WAITING:1559395620593209374>","PROCESSING":"<:progress:1558926971331805306>","FINISHED":"<:finished:1558926985508421772>","BYE":"<:finished:1558926985508421772>"}.get(status,"⏳")
        def bracket_side(member_key, nickname_key, empty_label):
            member_ids = [int(uid) for uid in m.get(member_key, []) if int(uid) > 0]
            nickname = discord.utils.escape_markdown(m.get(nickname_key, empty_label))
            mentions = " / ".join(f"<@{uid}>" for uid in member_ids) if member_ids else f"**{empty_label}**"
            tagged = " / ".join(discord.utils.escape_markdown(player_label(t, uid)) for uid in member_ids) if member_ids else nickname
            return f"{mentions}\n-# ➜ {tagged}"
        side_a = bracket_side("members1", "nickname1", "EMPTY")
        side_b = bracket_side("members2", "nickname2", "EMPTY")
        winner=m.get("winner") or []
        line=f"{icon} **Match #{m.get('number', '?')}** * **{status}**\n\n{side_a}\n\n<:vs:1558927022321967104> **VS**\n\n{side_b}"
        if winner:
            labels=[discord.utils.escape_markdown(player_label(t, uid)) for uid in winner]
            line += "\n-# <:finished:1558926985508421772> Qualified: " + ", ".join(labels)
            qualified.extend(uid for uid in winner if uid not in qualified)
        lines.append(line)
    desc="\n\n".join(lines) or "No matches."
    if all(m.get("status") in ("FINISHED","BYE") for m in matches):
        desc += "\n\n**Qualified for the next round**\n" + ("\n".join(f"✅ {discord.utils.escape_markdown(player_label(t, uid))}" for uid in qualified) if qualified else "No qualified players.")
    em=discord.Embed(title=f"🏆 {t['name']} — Round {round_no}", description=desc[:4000], color=discord.Color.blurple())
    em.add_field(name="Game version",value=t.get("version","—"),inline=True)
    em.add_field(name="Map",value=t.get("map","—"),inline=True)
    em.add_field(name="Format",value=t.get("format","1v1"),inline=True)
    em.add_field(name="Ability",value=t.get("ability","—"),inline=True)
    view=BracketView(tid, round_no)
    old_msg = None
    if old_id:
        try:
            old_msg = await ch.fetch_message(int(old_id))
        except (discord.HTTPException, discord.NotFound):
            old_msg = None
    if old_msg and not force_new:
        await old_msg.edit(embed=em, view=view)
        return
    msg = await ch.send(embed=em, view=view)
    t.setdefault("round_messages", {})[str(round_no)] = msg.id
    save_data()
    if old_msg and force_new:
        try:
            await old_msg.delete()
        except (discord.HTTPException, discord.NotFound):
            pass

def create_round(t, players, round_no):
    pool=list(players); random.shuffle(pool); matches=[]; n=1
    while pool:
        a=pool.pop()
        if not pool:
            matches.append({"id":str(n),"number":n,"members1":list(a["members"]),"members2":[],"nickname1":a["nickname"],"nickname2":"EMPTY","status":"BYE","winner":list(a["members"]),"code":None})
            for uid in a["members"]:
                if uid not in t.setdefault("qualified",[]): t["qualified"].append(uid)
            break
        b=pool.pop()
        matches.append({"id":str(n),"number":n,"members1":list(a["members"]),"members2":list(b["members"]),"nickname1":a["nickname"],"nickname2":b["nickname"],"status":"WAITING","winner":None,"code":None})
        n+=1
    t.setdefault("rounds",[]).append(matches)
    return matches

async def start_round_one(tid):
    t=get_tour(tid)
    if not t or t.get("rounds") or len(t.get("players",[]))<2: return
    t["status"]="bracket_started"; t["registration_locked_at"]=now_ts()
    create_round(t,t["players"],1)
    # Normalize all matches to stable numeric IDs for commands and display.
    for idx,m in enumerate(t["rounds"][0],1):
        m["number"]=idx; m["id"]=str(idx)
    save_data()
    await update_round_bracket(tid,1)
    await refresh_panel(tid)

@bot.command(name="bracket")
async def bracket_cmd(ctx, round_label: str = ""):
    tid,t=tour_by_channel(ctx.channel.id)
    async def error(msg):
        try: await ctx.message.delete()
        except discord.HTTPException: pass
        m=await ctx.send(msg)
        await asyncio.sleep(1)
        try: await m.delete()
        except discord.HTTPException: pass
    try: await ctx.message.delete()
    except discord.HTTPException: pass
    if not t: await error("This command must be used in a tournament channel."); return
    if not host_allowed(ctx.author,t): await error("Only the bot owner or a Host can manage this tournament."); return
    try: rn=int(round_label.lower().replace("r",""))
    except ValueError: await error("Use `!bracket r1`, `!bracket r2`, and so on."); return
    if rn==1:
        if t.get("rounds"): await error("Round 1 has already been created."); return
        if len(t["players"])<2: await error("At least 2 registered players are required."); return
        await start_round_one(tid); return
    if rn != len(t.get("rounds",[]))+1: await error(f"The next available round is R{len(t.get('rounds',[]))+1}."); return
    prev=t["rounds"][-1]
    if any(m.get("status") not in ("FINISHED","BYE") for m in prev): await error("The previous round is not complete yet."); return
    winner_groups=[m.get("winner") for m in prev if m.get("winner")]
    roster=[]
    for members in winner_groups:
        pl=next((x for x in t["players"] if set(members).issubset(set(x["members"]))),None)
        if pl and pl not in roster: roster.append(pl)
    if len(roster)<=1:
        await finish_tournament(tid); return
    create_round(t,roster,rn)
    for idx,m in enumerate(t["rounds"][rn-1],1): m["number"]=idx; m["id"]=str(idx)
    t["qualified"]=[]; save_data()
    await update_round_bracket(tid,rn)
    if len(t["rounds"][rn-1])==1 and t["rounds"][rn-1][0].get("status")=="BYE": await finish_tournament(tid)

async def send_match_start_reminder(tid: str, match_id: str, code_sent_at: int):
    """Send the start-now notice 120 seconds after a room code is set."""
    await asyncio.sleep(120)
    t = get_tour(tid)
    if not t:
        return
    match = next((item for rnd in t.get("rounds", []) for item in rnd
                  if str(item.get("id")) == str(match_id)), None)
    if not match or match.get("status") != "PROCESSING":
        return
    if int(match.get("code_sent_at", 0) or 0) != code_sent_at or match.get("reminder_sent"):
        return
    host_ids = t.get("host_ids") or [int(t.get("host_id", 0))]
    for host_id in host_ids[:3]:
        try:
            await bot.fetch_user(int(host_id)).send(embed=discord.Embed(title="⏱️ Time's up!", description=f"Start Match #{match.get('number', match_id)} now!", color=discord.Color.gold()))
        except (discord.HTTPException, discord.NotFound):
            log.info("Could not DM host %s the match reminder", host_id)
    match["reminder_sent"] = True
    save_data()


@bot.command(name="match")
async def match_cmd(ctx, match_id: str = "", code: str = ""):
    tid, t = tour_by_channel(ctx.channel.id)
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass

    async def error(msg):
        m = await ctx.send(embed=discord.Embed(description=f"❌ {msg}", color=discord.Color.red()))
        await asyncio.sleep(3)
        try: await m.delete()
        except discord.HTTPException: pass

    if not t:
        await error("Use this command inside a tournament channel.")
        return
    if not host_allowed(ctx.author, t):
        await error("Only the bot owner or a Host can manage matches.")
        return
    m = next((item for item in current_matches(t)
              if str(item.get("number", item.get("id"))).lower().replace("m", "")
              == match_id.lower().replace("m", "")), None)
    if not m:
        await error("Match not found. Example: `!match m1 269ZWZ`.")
        return
    if m.get("status") in ("FINISHED", "BYE"):
        await error("This match has already been completed.")
        return
    # Room codes may contain letters and numbers, but never whitespace or mentions.
    if not re.fullmatch(r"[A-Za-z0-9]{4,12}", code):
        await error("Please provide a valid room code (4–12 letters or numbers).")
        return

    m["code"] = code
    m["status"] = "PROCESSING"
    m["code_sent_at"] = now_ts()
    m["reminder_sent"] = False
    m["code_author_id"] = ctx.author.id
    sent_at = int(m["code_sent_at"])
    save_data()
    rn = len(t.get("rounds", []))
    await replace_match_message(tid, m, rn)  # Public embed intentionally never includes the code.

    participant_ids = [int(uid) for uid in (m.get("members1", []) + m.get("members2", [])) if int(uid) > 0]
    dm_embed = discord.Embed(
        title=f"<:progress:1558926971331805306> MATCH #{m.get('number')} PROGRESS",
        description=(f"Tournament: **{t['name']}**\nRound: **R{rn}**\n"
                     f"Map: **{t.get('map', '—')}**\nAbility: **{t.get('ability', '—')}**\n"
                     f"Room code: **`{code}`**\n\nUse **My Code** in the bracket message if you need to view it again."),
        color=discord.Color.red()
    )
    failed_dm_ids = []
    if not t.get("training"):
        for uid in participant_ids:
            try:
                await (await bot.fetch_user(uid)).send(embed=dm_embed)
            except (discord.HTTPException, discord.NotFound, discord.Forbidden):
                failed_dm_ids.append(uid)

    # The host always receives the code privately, including in training mode.
    host_id = int(ctx.author.id)
    try:
        host_dm = discord.Embed(
            title=f"🔐 Host match details — Match #{m.get('number')}",
            description=(f"Tournament: **{t['name']}**\nRound: **R{rn}**\n"
                         f"Players: **{m.get('nickname1', 'Player 1')} vs {m.get('nickname2', 'EMPTY')}**\n"
                         f"Map: **{t.get('map', '—')}**\nAbility: **{t.get('ability', '—')}**\n"
                         f"Room code: **`{code}`**"),
            color=discord.Color.blurple()
        )
        await (await bot.fetch_user(host_id)).send(embed=host_dm)
    except (discord.HTTPException, discord.NotFound, discord.Forbidden):
        log.warning("Could not DM host %s the room code for match %s", host_id, m.get("id"))

    for uid in failed_dm_ids:
        try:
            # Plain text (not an embed) when a participant's DMs are closed.
            notice = await ctx.send(
                f"❌ <@{uid}> I couldn't send you the room code because your DMs are closed. Please enable DMs and ask the host to resend it.",
                allowed_mentions=discord.AllowedMentions(users=True),
            )
            async def delete_notice_later(message):
                await asyncio.sleep(60)
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
            asyncio.create_task(delete_notice_later(notice))
        except discord.HTTPException:
            log.exception("Could not notify participant %s that their DM failed", uid)

    await ctx.send(embed=discord.Embed(description=f"✅ Room code sent privately for Match #{m.get('number')}.", color=discord.Color.green()), delete_after=5)
    # Separate timer gives a precise 120-second reminder; scheduler is a recovery fallback.
    asyncio.create_task(send_match_start_reminder(tid, str(m.get("id")), sent_at))

@bot.command(name="qual")
async def qual_cmd(ctx, *, target: str = ""):
    tid, t = tour_by_channel(ctx.channel.id)
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass

    async def error(msg):
        message = await ctx.send(embed=discord.Embed(description=f"❌ {msg}", color=discord.Color.red()))
        await asyncio.sleep(3)
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    if not t:
        await error("Use this command inside a tournament channel.")
        return
    if not host_allowed(ctx.author, t):
        await error("Only the bot owner or a Host can qualify winners.")
        return
    matches_now = current_matches(t)
    if len(matches_now) == 1 and matches_now[0].get("status") not in ("FINISHED", "BYE"):
        await error("Use the **Set Winner** button for the final match. The `!qual` command is disabled for the final.")
        return

    # Training syntax: !qual training bot 2 (selects virtual Training Bot 2).
    training_match = re.fullmatch(r"training\s+bot\s+(\d+)", target.strip(), flags=re.IGNORECASE)
    if training_match:
        if not is_training(t):
            await error("`!qual training bot 2` can only be used in a training channel.")
            return
        bot_number = int(training_match.group(1))
        if bot_number < 1:
            await error("Training bot number must be 1 or higher.")
            return
        winner_id = -bot_number
        match = next((item for item in current_matches(t)
                      if winner_id in item.get("members1", []) + item.get("members2", [])), None)
        if not match:
            await error(f"Training Bot {bot_number} is not in a current match.")
            return
        if match.get("status") in ("FINISHED", "BYE"):
            await error("This match is already completed.")
            return
        winner_ids = list(match["members1"] if winner_id in match.get("members1", []) else match["members2"])
        match["winner"] = winner_ids
        match["status"] = "FINISHED"
        t.setdefault("qualified", []).extend(uid for uid in winner_ids if uid not in t.get("qualified", []))
        save_data()
        round_no = len(t.get("rounds", []))
        await replace_match_message(tid, match, round_no)
        await ctx.send(embed=discord.Embed(
            description=f"✅ **Training Bot {bot_number}** qualified from Match #{match.get('number', match.get('id'))}.",
            color=discord.Color.green()), delete_after=5)
        if t.get("rounds"):
            last_round = t["rounds"][-1]
            if len(last_round) == 1 and all(item.get("status") in ("FINISHED", "BYE") for item in last_round):
                await finish_tournament(tid)
        return

    # Real-player syntax: !qual @player. Do not accept virtual IDs in regular tournaments.
    winner = ctx.message.mentions[0] if ctx.message.mentions else None
    if winner is None:
        await error("Use `!qual @player` for real players, or `!qual training bot 2` in a training channel.")
        return
    if is_training(t):
        await error("This is a training channel. Use `!qual training bot 2` to qualify a training bot.")
        return

    match = next((item for item in current_matches(t)
                  if winner.id in item.get("members1", []) + item.get("members2", [])), None)
    if not match:
        await error("This player is not in a current match.")
        return
    if match.get("status") in ("FINISHED", "BYE"):
        await error("This match is already completed.")
        return
    winner_ids = list(match["members1"] if winner.id in match.get("members1", []) else match["members2"])
    match["winner"] = winner_ids
    match["status"] = "FINISHED"
    t.setdefault("qualified", []).extend(uid for uid in winner_ids if uid not in t.get("qualified", []))
    award_match_rp(tid, match, winner_ids)
    save_data()
    round_no = len(t.get("rounds", []))
    await replace_match_message(tid, match, round_no)
    await ctx.send(embed=discord.Embed(
        description=f"✅ **{discord.utils.escape_markdown(player_label(t, winner_ids[0]))}** qualified from Match #{match.get('number', match.get('id'))}.",
        color=discord.Color.green()), delete_after=5)
    if t.get("rounds"):
        last_round = t["rounds"][-1]
        if len(last_round) == 1 and all(item.get("status") in ("FINISHED", "BYE") for item in last_round):
            await finish_tournament(tid)

async def issue_chest(uid: int, amount: int, chest_type: str, key: str):
    if not CHEST_API_URL or not CHEST_API_KEY:
        log.error("Chest API is not configured; reward %s was not issued", key); return False
    if key in data["reward_transactions"]: return True
    try:
        timeout=aiohttp.ClientTimeout(total=12)
        endpoint = CHEST_API_URL if CHEST_API_URL.endswith("/api/chests/add") else CHEST_API_URL + "/api/chests/add"
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(endpoint, json={"user_id":uid,"amount":amount,"chest_type":chest_type,"transaction_id":key}, headers={"Authorization":f"Bearer {CHEST_API_KEY}"}) as resp:
                if resp.status != 200:
                    log.error("Chest API failed (%s): %s",resp.status,(await resp.text())[:300]); return False
                result=await resp.json()
                if result.get("ok"):
                    data["reward_transactions"].append(key); save_data(); return True
    except Exception:
        log.exception("Chest API request failed for %s", key)
    return False

async def finish_tournament(tid: str):
    t=get_tour(tid)
    if not t or t.get("status")=="finished": return
    t["status"]="finished"; save_data()
    if t.get("training"):
        ch = bot.get_channel(int(t.get("channel_id", 0)))
        if ch:
            await ch.send("🎓 Training completed! This practice session did not issue rewards or affect regular tournament statistics.")
        save_data()
        return
    # Single-elimination placement bands: champion #1, finalist #2, then groups
    # such as #3-4 and #5-8 for players eliminated in the same round.
    rounds = t.get("rounds", [])
    champion = []
    placement_groups: list[tuple[int, int, list[list[int]]]] = []
    if rounds and len(rounds[-1]) == 1 and rounds[-1][0].get("winner"):
        final_match = rounds[-1][0]
        champion = list(final_match["winner"])
        finalist = list(final_match["members2"] if champion == final_match["members1"] else final_match["members1"])
        placement_groups.append((1, 1, [champion]))
        if finalist:
            placement_groups.append((2, 2, [finalist]))
        next_place = 3
        for rnd in reversed(rounds[:-1]):
            losers = []
            for match in rnd:
                if match.get("status") != "FINISHED" or not match.get("winner"):
                    continue
                loser = match["members2"] if match.get("winner") == match.get("members1") else match["members1"]
                if loser:
                    losers.append(list(loser))
            if losers:
                placement_groups.append((next_place, next_place + len(losers) - 1, losers))
                next_place += len(losers)
    results=[]
    ultra_awarded = False
    ultra_roll_won = bool(champion) and random.random() < 0.01
    for start_place, end_place, slots in placement_groups:
        label_range = f"#{start_place}" if start_place == end_place else f"#{start_place}-{end_place}"
        labels = []
        for slot_index, ids in enumerate(slots):
            place = start_place + slot_index
            if place == 1:
                for champion_uid in ids:
                    if int(champion_uid) > 0:
                        champion_profile = profile_for(int(champion_uid))
                        current_boost_until = int(champion_profile.get("rp_boost_until", 0) or 0)
                        # Do not stack or refresh the weekly x2 bonus while it is active.
                        if current_boost_until > now_ts():
                            champion_profile["rp_boost_already_active"] = True
                        else:
                            champion_profile["rp_boost_until"] = now_ts() + 7 * 24 * 60 * 60
                            champion_profile["rp_boost_already_active"] = False
            label = " / ".join(f"<@{uid}>" for uid in ids)
            amount = REWARDS.get(place, 0) if place <= 10 else 0
            labels.append(label)
            if place <= 10:
                extra = ""
                if place == 1:
                    boost_states = []
                    for champion_uid in ids:
                        if int(champion_uid) > 0:
                            champion_profile = profile_for(int(champion_uid))
                            if int(champion_profile.get("rp_boost_until", 0) or 0) > now_ts():
                                # Existing bonus was already active before this tournament's award.
                                if champion_profile.get("rp_boost_already_active"):
                                    boost_states.append(f"<@{champion_uid}> already has active x2 RP")
                                else:
                                    boost_states.append(f"<@{champion_uid}> received <:Gift:1558927092027228221> x2 RP for 7 days")
                    extra = " · " + ("; ".join(boost_states) if boost_states else "<:Gift:1558927092027228221> x2 RP for 7 days")
                results.append(f"<:Tournament:1558927087975534613> **{label_range}** {label} — 🎁 {amount} Normal Chest(s){extra}")
            for uid in ids:
                if amount:
                    key=f"tournament:{tid}:place:{place}:user:{uid}:normal"
                    await issue_chest(int(uid), amount, "chest", key)
                if place == 1 and ultra_roll_won and not ultra_awarded:
                    ultra_ok = await issue_chest(int(ids[0]), 1, "ultra", f"tournament:{tid}:place:1:ultra-bonus")
                    if ultra_ok:
                        results.append(f"✨ <@{ids[0]}> won **1 Ultra Chest** (1% bonus)!")
                        ultra_awarded = True
                if place <= 10:
                    try:
                        dm = discord.Embed(title=f"🏁 Tournament Results — {t['name']}", description=f"Your placement: **#{place}**\nReward: **{amount} Normal Chest(s)**", color=discord.Color.gold())
                        dm.add_field(name="Region", value=t.get("region", "Global"), inline=True)
                        dm.add_field(name="Version / Format", value=f"{t.get('version','—')} · {t.get('format','1v1')}", inline=True)
                        dm.add_field(name="Map", value=t.get("map", "—"), inline=True)
                        dm.add_field(name="Ability", value=t.get("ability", "—"), inline=False)
                        if place == 1:
                            current_boost_until = int(profile_for(int(uid)).get("rp_boost_until", 0) or 0)
                            if current_boost_until > now_ts():
                                if profile_for(int(uid)).get("rp_boost_already_active"):
                                    dm.add_field(name="x2 RP", value="You already have an active x2 RP reward. It was not issued again and its timer was not extended.", inline=False)
                                else:
                                    dm.add_field(name="x2 RP", value="<:Gift:1558927092027228221> Your x2 RP reward is active for 7 days!", inline=False)
                        if place == 1 and ultra_awarded and ids[0] == uid:
                            dm.add_field(name="Bonus", value="✨ You also won the 1% Ultra Chest bonus!", inline=False)
                        if t.get("image_url", "").startswith(("https://", "http://")): dm.set_image(url=t["image_url"])
                        await bot.fetch_user(int(uid)).send(embed=dm)
                    except discord.HTTPException:
                        log.info("Could not DM winner %s", uid)
    channel=bot.get_channel(RESULTS_CHANNEL_ID)
    if channel:
        result_embed = discord.Embed(title=f"🏁 Results — {t['name']}", description="\n".join(results) or "No final results recorded.", color=discord.Color.gold())
        result_embed.add_field(name="Region", value=t.get("region", "Global"), inline=True)
        result_embed.add_field(name="Game version", value=t.get("version", "—"), inline=True)
        result_embed.add_field(name="Format", value=t.get("format", "1v1"), inline=True)
        result_embed.add_field(name="Map", value=t.get("map", "—"), inline=True)
        result_embed.add_field(name="Ability", value=t.get("ability", "—"), inline=False)
        result_embed.add_field(name="Start time", value=f"<t:{int(t.get('start_ts', now_ts()))}:F>", inline=True)
        if t.get("image_url", "").startswith(("https://", "http://")): result_embed.set_image(url=t["image_url"])
        await channel.send(embed=result_embed)
    save_data()


class CreatorSearchModal(discord.ui.Modal, title="Search tournament members"):
    query = discord.ui.TextInput(label="Member name or Discord ID", placeholder="Type a name or ID", max_length=80)
    def __init__(self, view):
        super().__init__(); self.parent_view = view
    async def on_submit(self, interaction: discord.Interaction):
        self.parent_view.query = str(self.query.value).casefold().strip()
        self.parent_view.page = 0
        await interaction.response.edit_message(embed=self.parent_view.make_embed(), view=self.parent_view)

class CreatorManageView(discord.ui.View):
    def __init__(self, owner_id: int, guild: discord.Guild, query: str = "", page: int = 0, selected_id: int | None = None):
        super().__init__(timeout=300)
        self.owner_id, self.guild, self.query, self.page, self.selected_id = owner_id, guild, query, page, selected_id
        members = sorted(guild.members, key=lambda m: m.display_name.casefold())
        if query:
            members = [m for m in members if query in m.display_name.casefold() or query in m.name.casefold() or query in str(m.id)]
        self.members = members
        self.pages = max(1, (len(members) + 24) // 25)
        self.page = min(max(0, page), self.pages - 1)
        current = members[self.page * 25:(self.page + 1) * 25]
        options = [discord.SelectOption(label=m.display_name[:100], value=str(m.id), description=f"@{m.name}"[:100], default=(m.id == selected_id)) for m in current]
        if options:
            select = discord.ui.Select(placeholder="Select a tournament creator", min_values=1, max_values=1, options=options)
            select.callback = self.choose
            self.add_item(select)
        for label, delta, style in (("Previous", -1, discord.ButtonStyle.secondary), ("Next", 1, discord.ButtonStyle.secondary)):
            button = discord.ui.Button(label=label, style=style, disabled=(self.page + delta < 0 or self.page + delta >= self.pages), row=1)
            async def page_callback(i, d=delta):
                if not await self.check_owner(i): return
                self.page += d
                await i.response.edit_message(embed=self.make_embed(), view=CreatorManageView(self.owner_id, self.guild, self.query, self.page, self.selected_id))
            button.callback = page_callback
            self.add_item(button)
        search = discord.ui.Button(label="Search", style=discord.ButtonStyle.primary, row=1)
        async def search_callback(i):
            if not await self.check_owner(i): return
            await i.response.send_modal(CreatorSearchModal(self))
        search.callback = search_callback; self.add_item(search)
        add = discord.ui.Button(label="Add Creator", style=discord.ButtonStyle.success, row=2)
        remove = discord.ui.Button(label="Remove Creator", style=discord.ButtonStyle.danger, row=2)
        add.callback = self.add_creator; remove.callback = self.remove_creator
        self.add_item(add); self.add_item(remove)
    async def check_owner(self, interaction):
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("Only the bot owner can use this command.", ephemeral=True); return False
        return True
    def make_embed(self):
        total = len(self.members)
        selected = f"<@{self.selected_id}>" if self.selected_id else "None"
        return discord.Embed(title="Creator Management", description=f"Selected member: {selected}\nCreators: **{len(data.get('creators', []))}**\nMembers found: **{total}**\nPage: **{self.page + 1}/{self.pages}**", color=discord.Color.blurple())
    async def choose(self, interaction):
        if not await self.check_owner(interaction): return
        self.selected_id = int(self.children[0].values[0])
        await interaction.response.edit_message(embed=self.make_embed(), view=CreatorManageView(self.owner_id, self.guild, self.query, self.page, self.selected_id))
    async def add_creator(self, interaction):
        if not await self.check_owner(interaction): return
        if not self.selected_id:
            await interaction.response.send_message("Select a member first.", ephemeral=True); return
        creators = data.setdefault("creators", [])
        if self.selected_id not in creators: creators.append(self.selected_id)
        save_data()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)
    async def remove_creator(self, interaction):
        if not await self.check_owner(interaction): return
        if not self.selected_id:
            await interaction.response.send_message("Select a member first.", ephemeral=True); return
        data["creators"] = [int(x) for x in data.get("creators", []) if int(x) != self.selected_id]
        save_data()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

@bot.command(name="creator")
async def creator_cmd(ctx):
    try: await ctx.message.delete()
    except discord.HTTPException: pass
    if ctx.author.id != OWNER_ID:
        await ctx.send("Only the bot owner can use this command.", delete_after=5); return
    if not ctx.guild:
        await ctx.send("Use this command in a server.", delete_after=5); return
    view = CreatorManageView(OWNER_ID, ctx.guild)
    await ctx.send(embed=view.make_embed(), view=view)

@bot.command(name="profile")
async def profile_cmd(ctx, member: discord.Member = None):
    try: await ctx.message.delete()
    except discord.HTTPException: pass
    member = member or ctx.author
    prof = profile_for(member.id)
    rp = max(0, int(prof.get("rp", 0)))
    level, progress = level_for(rp)
    needed = level_cost(level)
    remaining = needed - progress
    filled = min(12, int(progress / needed * 12))
    bar = "▓" * filled + "░" * (12 - filled)
    rank = rank_emoji(level)
    creator = "<:CC:1558926935500001321> " if member.id in [int(x) for x in data.get("creators", [])] else ""
    em = discord.Embed(title=f"{creator}{rank} {member.display_name} — Tournament Profile", color=discord.Color.blurple())
    em.set_thumbnail(url=member.display_avatar.url)
    boost_until = int(prof.get("rp_boost_until", 0) or 0)
    boost_line = f"\n<:Gift:1558927092027228221> **x2 RP active until** <t:{boost_until}:R>" if boost_until > now_ts() else ""
    em.description = (f"**Level {level}** · `{progress}/{needed}` <:RP:1558927014461706302>\n"
                      f"`{bar}`\n-# {remaining} RP until Level {level + 1}\n\n"
                      f"**RP:** `{rp}` <:RP:1558927014461706302>\n"
                      f"**Registered:** `{int(prof.get('registered', 0))}`\n"
                      f"**Match wins:** `{int(prof.get('wins', 0))}`" + boost_line)
    await ctx.send(embed=em)

@bot.command(name="host")
async def assign_host(ctx, member: discord.Member = None):
    tid, t = tour_by_channel(ctx.channel.id)
    try: await ctx.message.delete()
    except discord.HTTPException: pass
    async def reply_error(text):
        msg = await ctx.send(embed=discord.Embed(description=f"❌ {text}", color=discord.Color.red()))
        await asyncio.sleep(3)
        try: await msg.delete()
        except discord.HTTPException: pass
    if not t:
        await reply_error("Use this command inside a tournament channel."); return
    if not (is_owner(ctx.author) or int(ctx.author.id) in (t.get("host_ids") or [int(t.get("host_id", 0))])):
        await reply_error("Only an assigned host can manage hosts."); return
    if member is None:
        await reply_error("Use `!host @member` to add a host."); return
    if not has_host_role(member) and not is_owner(member):
        await reply_error("The selected member must have the Host role."); return
    ids = t.setdefault("host_ids", [int(t.get("host_id", 0))])
    if member.id in ids:
        await ctx.send(embed=discord.Embed(description=f"✅ {discord.utils.escape_markdown(member.display_name)} is already a host.", color=discord.Color.green())); return
    if len(ids) >= 3:
        await reply_error("This tournament already has 3 hosts."); return
    ids.append(member.id); save_data()
    await ctx.send(embed=discord.Embed(description=f"✅ {discord.utils.escape_markdown(member.display_name)} was added as a host.", color=discord.Color.green()))
    # Grant view-only access; commands are invoked by authorized host users elsewhere, not by typing in this channel.
    try: await ctx.channel.set_permissions(member, view_channel=True, send_messages=True, read_message_history=True, embed_links=False, attach_files=False)
    except discord.HTTPException: pass

@bot.command(name="delete")
async def delete_tour(ctx, target: str = ""):
    try: await ctx.message.delete()
    except discord.HTTPException: pass
    async def error(msg):
        m=await ctx.send(embed=discord.Embed(description=f"❌ {msg}", color=discord.Color.red()))
        await asyncio.sleep(3)
        try: await m.delete()
        except discord.HTTPException: pass
    if target.lower()!="tour": await error("Use `!delete tour`."); return
    tid,t=tour_by_channel(ctx.channel.id)
    if not t: await error("This is not an active tournament channel."); return
    if not host_allowed(ctx.author, t):
        await error("Only the bot owner or an assigned tournament host can delete it."); return
    t["status"]="deleted"; save_data()
    await ctx.send("<:delete:1558926983277322401> Deleting this tournament channel…")
    try: await ctx.channel.delete(reason=f"Tournament deleted by {ctx.author}")
    except discord.HTTPException: log.exception("Failed to delete tournament channel")

# ============================== TEAMS / TRAINING / QUALIFICATION EDIT ==============================
class TeamInviteView(discord.ui.View):
    def __init__(self, invite_id: str):
        super().__init__(timeout=None)
        self.invite_id = invite_id
        for child in self.children:
            if isinstance(child, discord.ui.Button) and child.custom_id:
                child.custom_id = f"{child.custom_id}:{invite_id}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        inv = data.get("team_invites", {}).get(self.invite_id)
        if not inv or inv.get("status") != "pending":
            await interaction.response.send_message("This team invitation is no longer active.", ephemeral=True)
            return False
        if interaction.user.id not in inv["invitees"]:
            await interaction.response.send_message("Only invited players can respond to this invitation.", ephemeral=True)
            return False
        if interaction.user.id in inv.get("responses", {}):
            await interaction.response.send_message("You have already responded to this invitation.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success, custom_id="team_invite_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        inv = data["team_invites"][self.invite_id]
        inv.setdefault("responses", {})[str(interaction.user.id)] = "accepted"
        if all(inv["responses"].get(str(uid)) == "accepted" for uid in inv["invitees"]):
            inv["status"] = "accepted"
            save_data()
            await interaction.response.edit_message(content="Team created successfully! Select a tournament to register your team.", embed=None, view=TeamTournamentSelectView(self.invite_id))
        else:
            save_data()
            accepted = sum(1 for value in inv["responses"].values() if value == "accepted")
            await interaction.response.send_message(f"Invitation accepted ({accepted}/{len(inv['invitees'])}). Waiting for the other invitee(s).", ephemeral=True)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger, custom_id="team_invite_decline")
    async def decline(self, interaction: discord.Interaction, button: discord.ui.Button):
        inv = data["team_invites"][self.invite_id]
        inv["responses"][str(interaction.user.id)] = "declined"
        inv["status"] = "declined"
        save_data()
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content=f"Team invitation declined by {interaction.user.mention}. The team was not created.", view=self)

class TeamTournamentSelect(discord.ui.Select):
    def __init__(self, invite_id: str):
        self.invite_id = invite_id
        inv = data.get("team_invites", {}).get(invite_id, {})
        members = [int(inv.get("creator_id", 0))] + [int(x) for x in inv.get("invitees", [])]
        options = []
        for tid, t in data.get("tournaments", {}).items():
            # Keep finished/deleted/cancelled tournaments out; active tournaments remain selectable
            # so the callback can explain when registration is closed.
            if t.get("status") not in ("registration", "bracket_started") or t.get("training"):
                continue
            try:
                team_size = int(str(t.get("format", "1v1")).split("v", 1)[0])
            except (ValueError, IndexError):
                team_size = 1
            start_ts = int(t.get("start_ts", 0))
            if t.get("status") == "bracket_started":
                state = "Tournament already started"
            elif now_ts() < start_ts - 1800:
                state = "Registration is not open yet"
            elif now_ts() >= start_ts:
                state = "Registration is closed"
            elif int(t.get("max_players", 0)) and len(t.get("players", [])) >= int(t.get("max_players", 0)):
                state = "Tournament is full"
            elif team_size != len(members):
                state = f"Format {t.get('format', '1v1')} needs {team_size} player(s)"
            else:
                state = "Registration open"
            options.append(discord.SelectOption(
                label=str(t.get("name", f"Tournament {tid}"))[:100],
                value=tid,
                description=f"{t.get('format', '1v1')} • {state}"[:100]
            ))
        if not options:
            options = [discord.SelectOption(label="No active tournaments", value="none", description="There are no active tournaments right now.")]
        super().__init__(placeholder="Choose a tournament…", min_values=1, max_values=1, options=options[:25], custom_id=f"team_tour_select:{invite_id}", disabled=not any(o.value != "none" for o in options))

    async def callback(self, interaction: discord.Interaction):
        inv = data.get("team_invites", {}).get(self.invite_id)
        if not inv or inv.get("status") != "accepted":
            await interaction.response.send_message("This team invitation is no longer active.", ephemeral=True); return
        tid = self.values[0]
        if tid == "none":
            await interaction.response.send_message(embed=discord.Embed(title="❌ No Active Tournaments", description="There are no active tournaments right now.", color=discord.Color.red()), ephemeral=True); return
        t = get_tour(tid)
        if not t or t.get("status") not in ("registration", "bracket_started"):
            await interaction.response.send_message("This tournament is no longer active.", ephemeral=True); return
        if t.get("status") != "registration" or now_ts() < int(t.get("start_ts", 0)) - 1800 or now_ts() >= int(t.get("start_ts", 0)):
            await interaction.response.send_message(embed=discord.Embed(title="🔒 Tournament Registration Closed", description=f"Registration for **{t.get('name', 'this tournament')}** is closed or has not opened yet.", color=discord.Color.red()), ephemeral=True); return
        members = [int(inv["creator_id"])] + [int(x) for x in inv["invitees"]]
        try:
            team_size = int(str(t.get("format", "1v1")).split("v", 1)[0])
        except (ValueError, IndexError):
            team_size = 1
        if team_size != len(members):
            await interaction.response.send_message("This tournament format does not match your team size.", ephemeral=True); return
        if any(any(uid in p.get("members", []) for p in t.get("players", [])) for uid in members):
            await interaction.response.send_message("One or more team members are already registered in this tournament.", ephemeral=True); return
        if len(t.get("players", [])) >= int(t.get("max_players", 0)):
            await interaction.response.send_message("This tournament is full.", ephemeral=True); return
        nicknames = []
        for uid in members:
            nickname = nickname_for_user(uid)
            if not nickname:
                await interaction.response.send_message(f"<@{uid}> must link their Stumble Guys account before team registration.", ephemeral=True, allowed_mentions=discord.AllowedMentions.none()); return
            nicknames.append(nickname)
        t["players"].append({"members": members, "nickname": " / ".join(nicknames), "team_name": None})
        for uid in members:
            prof = profile_for(uid)
            prof["registered"] = int(prof.get("registered", 0)) + 1
        inv["status"] = "registered"
        inv["registered_tournament_id"] = tid
        save_data()
        await interaction.response.edit_message(content=f"Your team has been registered for **{t['name']}**. The tournament selector is now disabled.", embed=None, view=TeamTournamentSelectView(self.invite_id, disabled=True))
        await refresh_panel(tid)

class TeamTournamentSelectView(discord.ui.View):
    def __init__(self, invite_id: str, disabled: bool = False):
        super().__init__(timeout=None)
        select = TeamTournamentSelect(invite_id)
        self.add_item(select)
        if select.disabled:
            self.add_item(discord.ui.Button(label="No compatible open tournaments", style=discord.ButtonStyle.secondary, disabled=True))
        if disabled:
            for child in self.children:
                child.disabled = True

@bot.command(name="team")
async def team_cmd(ctx, *members: discord.Member):
    try: await ctx.message.delete()
    except discord.HTTPException: pass
    active_tournaments = [
        t for t in data.get("tournaments", {}).values()
        if t.get("status") in ("registration", "bracket_started")
    ]
    if not active_tournaments:
        embed = discord.Embed(
            title="❌ No Active Tournaments",
            description="There are no active tournaments right now.",
            color=discord.Color.red(),
        )
        await ctx.send(embed=embed, delete_after=10)
        return

    if len(members) not in (1, 2) or ctx.author in members or len({m.id for m in members}) != len(members):
        await ctx.reply("Use `!team @user` for a duo or `!team @user1 @user2` for a trio."); return
    all_members = [ctx.author.id] + [m.id for m in members]
    missing_accounts = [uid for uid in all_members if not nickname_for_user(uid)]
    if missing_accounts:
        try: await ctx.message.delete()
        except discord.HTTPException: pass
        msg = await ctx.send("❌ Every team member must link their Stumble Guys account before using `!team`. Missing account(s): " + ", ".join(f"<@{uid}>" for uid in missing_accounts), allowed_mentions=discord.AllowedMentions.none())
        await asyncio.sleep(6)
        try: await msg.delete()
        except discord.HTTPException: pass
        return
    if not hasattr(data, "get"):
        return
    data.setdefault("team_invites", {})
    invite_id = f"{ctx.guild.id}-{ctx.message.id}"
    data["team_invites"][invite_id] = {"creator_id": ctx.author.id, "invitees": [m.id for m in members], "responses": {}, "status": "pending", "created_at": now_ts()}
    save_data()
    mentions = " ".join(m.mention for m in members)
    embed = discord.Embed(title="Team Invitation", description=f"{ctx.author.mention} wants to create a team with {mentions}. All invited players must accept.", color=discord.Color.blurple())
    await ctx.send(embed=embed, view=TeamInviteView(invite_id), allowed_mentions=discord.AllowedMentions(users=True))

class EditQualifiedModal(discord.ui.Modal, title="Edit Qualified User"):
    wrong_user_id = discord.ui.TextInput(label="Wrong Qualified User ID", placeholder="Discord user ID", max_length=22)
    round_number = discord.ui.TextInput(label="Round", placeholder="1", max_length=3)
    new_user_id = discord.ui.TextInput(label="New Qualified User ID", placeholder="Discord user ID", max_length=22)

    def __init__(self, tid: str):
        super().__init__()
        self.tid = tid

    async def on_submit(self, interaction: discord.Interaction):
        t = get_tour(self.tid)
        if not t or not host_allowed(interaction.user, t):
            await interaction.response.send_message("You are not allowed to edit this tournament.", ephemeral=True); return
        try:
            wrong = int(str(self.wrong_user_id.value).strip())
            rn = int(str(self.round_number.value).strip())
            correct = int(str(self.new_user_id.value).strip())
        except ValueError:
            await interaction.response.send_message("Enter valid numeric Discord user IDs and a round number.", ephemeral=True); return
        if rn < 1 or rn > len(t.get("rounds", [])):
            await interaction.response.send_message("That round does not exist.", ephemeral=True); return
        previous_round = t["rounds"][rn - 1]
        wrong_match = next((m for m in previous_round if m.get("winner") and wrong in m.get("winner", [])), None)
        correct_match = next((m for m in previous_round if correct in m.get("members1", []) + m.get("members2", [])), None)
        if not wrong_match:
            await interaction.response.send_message("The wrong user is not qualified from that round.", ephemeral=True); return
        if not correct_match or correct_match.get("status") not in ("FINISHED", "WAITING", "PROCESSING"):
            await interaction.response.send_message("The replacement user did not participate in that round.", ephemeral=True); return
        if correct_match.get("status") != "FINISHED":
            await interaction.response.send_message("The replacement user's match must be completed first.", ephemeral=True); return
        correct_winner = correct_match.get("winner") or []
        if correct not in correct_winner:
            await interaction.response.send_message("The replacement user was not the winner of their match.", ephemeral=True); return
        if wrong_match is correct_match:
            await interaction.response.send_message("The selected users belong to the same match; no correction is needed.", ephemeral=True); return
        wrong_match["corrected_at"] = now_ts()
        wrong_match["corrected_by"] = interaction.user.id
        correct_group = list(correct_winner)
        # If the next round has not been published, update the qualified roster only.
        if rn == len(t["rounds"]):
            t["qualified"] = [uid for uid in t.get("qualified", []) if uid != wrong]
            for uid in correct_group:
                if uid not in t["qualified"]:
                    t["qualified"].append(uid)
        else:
            next_round = t["rounds"][rn]
            affected = [m for m in next_round if wrong in m.get("members1", []) + m.get("members2", [])]
            if any(m.get("status") == "PROCESSING" for m in affected):
                await interaction.response.send_message("Correction blocked: the affected next-round match is already processing. Correct it before starting that match.", ephemeral=True); return
            if any(m.get("status") == "FINISHED" for m in affected):
                # The result is invalidated only for the match whose participant is being replaced.
                for m in affected:
                    m["status"] = "WAITING"; m["winner"] = None; m["code"] = None; m.pop("code_sent_at", None)
            for m in affected:
                for side in ("members1", "members2"):
                    if wrong in m.get(side, []):
                        m[side] = correct_group
                        m["nickname1" if side == "members1" else "nickname2"] = next((p["nickname"] for p in t["players"] if set(correct_group).issubset(set(p["members"]))), f"Player {correct}")
                        m["status"] = "WAITING"; m["winner"] = None; m["code"] = None
                        m["corrected_at"] = now_ts()
            t["qualified"] = [uid for uid in t.get("qualified", []) if uid != wrong]
            for uid in correct_group:
                if uid not in t["qualified"]:
                    t["qualified"].append(uid)
        save_data()
        await interaction.response.send_message("Qualified player corrected. Unaffected match results were preserved.", ephemeral=True)
        await refresh_panel(self.tid)
        ch = bot.get_channel(int(t["channel_id"]))
        if ch:
            await ch.send(f"Qualification for Round {rn} was corrected by {interaction.user.mention}. Please review the affected next-round matchups.")

class EditQualifiedView(discord.ui.View):
    def __init__(self, tid: str):
        super().__init__(timeout=300)
        self.tid = tid
    @discord.ui.button(label="Edit Qualified User", style=discord.ButtonStyle.primary, emoji=discord.PartialEmoji.from_str("<:edit_qualified:1558926940638019584>"))
    async def edit_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        t = get_tour(self.tid)
        if not t or not host_allowed(interaction.user, t):
            await interaction.response.send_message("You are not allowed to edit this tournament.", ephemeral=True); return
        await interaction.response.send_modal(EditQualifiedModal(self.tid))

@bot.command(name="edit")
async def edit_cmd(ctx, what: str = ""):
    try: await ctx.message.delete()
    except discord.HTTPException: pass
    if what.lower() != "qualified":
        msg=await ctx.send("Use `!edit qualified`."); await asyncio.sleep(1)
        try: await msg.delete()
        except discord.HTTPException: pass
        return
    tid, t = tour_by_channel(ctx.channel.id)
    if not t:
        msg=await ctx.send("Use this command inside a tournament channel."); await asyncio.sleep(1)
        try: await msg.delete()
        except discord.HTTPException: pass
        return
    if not host_allowed(ctx.author, t):
        msg=await ctx.send("Only the bot owner or a Host can edit qualified players."); await asyncio.sleep(1)
        try: await msg.delete()
        except discord.HTTPException: pass
        return
    await ctx.send("Use the button below to correct a qualified player.", view=EditQualifiedView(tid))

@bot.command(name="training")
async def training_cmd(ctx, tour: str = "", member: discord.Member = None):
    if tour.lower() != "tour" or member is None:
        await ctx.reply("Use `!training tour @user` to start a training session."); return
    if not may_host(ctx.author):
        await ctx.reply("Only the bot owner or a Host can start training."); return
    guild = ctx.guild
    category = guild.get_channel(TOURNAMENT_CATEGORY_ID)
    if not isinstance(category, discord.CategoryChannel):
        await ctx.reply("The tournament category was not found."); return
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        ctx.author: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
    }
    try:
        channel = await guild.create_text_channel(f"🎓┃training-{re.sub(r"[^\w-]+", "-", member.display_name.lower()).strip("-_ ")[:45] or "host"}", category=category, overwrites=overwrites, reason="Tournament hosting training")
    except discord.HTTPException:
        await ctx.reply("I could not create the training channel. Check my channel permissions."); return
    tid = str(data["next_id"]); data["next_id"] += 1
    fake_players = [{"members": [-(i+1)], "nickname": f"Training Bot {i+1}", "team_name": None} for i in range(4)]
    t = {"id": tid, "name": "Training Tournament", "version": "Practice", "map": "Practice Map", "format": "1v1", "max_players": 4, "guild_id": guild.id, "channel_id": channel.id, "host_id": member.id, "training_student_id": member.id, "created_by": ctx.author.id, "start_ts": now_ts()+1800, "description": "Practice hosting here. This session has virtual participants and no rewards.", "ability": "Training", "status": "registration", "players": fake_players, "rounds": [], "matches": [], "qualified": [], "ping_30_sent": True, "ping_open_sent": True, "cancelled_compensation_sent": True, "rewarded": [], "training": True, "panel_message_id": None}
    data["tournaments"][tid] = t; save_data()
    await channel.send(f"Welcome {member.mention}! This is an isolated training tournament. Practice with `!bracket r1`, `!match 1 123456`, and `!qual 1 @winner`. Virtual players auto-advance; no rewards or normal tournament statistics are affected.", allowed_mentions=discord.AllowedMentions(users=True))
    panel = await channel.send(embed=tournament_embed(tid), view=TournamentView(tid))
    t["panel_message_id"] = panel.id; save_data()
    await ctx.reply(f"Training channel created for {member.mention}: {channel.mention}")

# ============================== LINK ACCOUNT (COMPONENTS V2) ==============================
def account_request_channel_name(request_id: str, request: dict) -> str:
    kind = request.get("type", "request")
    return f"account-{kind}-{request_id[-6:]}"[:90]


async def get_account_guild():
    guild_id = data.get("account_guild_id")
    if guild_id:
        guild = bot.get_guild(int(guild_id))
        if guild:
            return guild
    return bot.guilds[0] if bot.guilds else None


async def create_account_review(request_id: str):
    request = data.get("account_requests", {}).get(request_id)
    if not request or request.get("review_channel_id"):
        return
    guild = await get_account_guild()
    if guild is None:
        log.error("Cannot create account review channel: no guild is available")
        return
    owner = guild.get_member(OWNER_ID)
    if owner is None:
        try: owner = await guild.fetch_member(OWNER_ID)
        except (discord.HTTPException, discord.NotFound): owner = None
    bot_member = guild.me
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=False
        )
    }

    if owner:
        overwrites[owner] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True
        )

    if bot_member:
        overwrites[bot_member] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
            attach_files=True,
            embed_links=True
        )
    try:
        category = guild.get_channel(TOURNAMENT_CATEGORY_ID)
        kwargs = {"name": account_request_channel_name(request_id, request), "overwrites": overwrites, "reason": "Private Link Account review"}
        if isinstance(category, discord.CategoryChannel): kwargs["category"] = category
        channel = await guild.create_text_channel(**kwargs)
        request["review_channel_id"] = channel.id
        save_data()
        user_id = int(request["user_id"])
        user = bot.get_user(user_id)
        if user is None:
            try: user = await bot.fetch_user(user_id)
            except (discord.HTTPException, discord.NotFound): user = None
        username = f"{user} ({user_id})" if user else f"User {user_id}"
        kind = request.get("type")
        if kind == "register":
            desc = f"**Discord user:** {username}\n**Discord ID:** `{user_id}`\n**Game nickname:** `{request.get('nickname', '—')}`"
            view = AccountRegisterReviewView(request_id)
            title = "Link Account — Registration Review"
        elif kind == "change":
            desc = f"**Discord user:** {username}\n**Discord ID:** `{user_id}`\n**Old nickname:** `{request.get('old_nickname', '—')}`\n**New nickname:** `{request.get('new_nickname', '—')}`"
            view = AccountChangeReviewView(request_id)
            title = "Link Account — Change Name Review"
        else:
            desc = f"**Discord user:** {username}\n**Discord ID:** `{user_id}`\n**Linked nickname:** `{request.get('nickname', '—')}`\n\nConfirm to unlink this account, or reject to keep it linked."
            view = AccountUnregisterReviewView(request_id)
            title = "Link Account — Unregister Review"
        review_message = await channel.send(
            embed=discord.Embed(title=title, description=desc, color=discord.Color.blurple()),
            view=view,
        )
        request["review_message_id"] = review_message.id
        request["review_message_created"] = True
        save_data()
    except discord.HTTPException:
        log.exception("Failed to create private account review channel")


async def recover_pending_account_request(user_id: int) -> bool:
    """Retry channel creation for a pending request stranded by a prior Discord API error."""
    for request_id, request in data.get("account_requests", {}).items():
        if int(request.get("user_id", 0)) != int(user_id) or request.get("status") != "pending":
            continue
        if not request.get("review_channel_id"):
            await create_account_review(request_id)
            request = data.get("account_requests", {}).get(request_id, request)
        return bool(request.get("review_channel_id"))
    return False


async def account_dm(user_id: int, content: str, view=None):
    try:
        user = bot.get_user(int(user_id)) or await bot.fetch_user(int(user_id))
        await user.send(content, view=view)
        return True
    except (discord.HTTPException, discord.NotFound, discord.Forbidden):
        return False


async def finish_account_request(request_id: str, status: str, dm_text: str):
    request = data.get("account_requests", {}).get(request_id)
    if not request:
        return
    request["status"] = status
    request["decided_at"] = now_ts()
    data.get("account_dm_flows", {}).pop(str(request.get("user_id")), None)
    save_data()

    # Tell the applicant privately before cleaning up the review channel.
    await account_dm(int(request["user_id"]), f"**SG:** {dm_text}")

    channel_id = request.get("review_channel_id")
    if not channel_id:
        return
    channel = bot.get_channel(int(channel_id))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(channel_id))
        except (discord.HTTPException, discord.NotFound):
            channel = None
    if channel is None:
        return

    approved = status == "accepted"
    color = discord.Color.green() if approved else discord.Color.red()
    try:
        await channel.send(embed=discord.Embed(
            title="✅ Request Approved" if approved else "❌ Request Not Approved",
            description=f"{dm_text}\n\nThis review channel will be deleted in 5 seconds.",
            color=color,
        ))
        await asyncio.sleep(5)
        await channel.delete(reason=f"Link Account request {request_id} was {status}")
        request["review_channel_id"] = None
        request["review_message_created"] = False
        request["review_channel_deleted"] = True
        save_data()
    except (discord.HTTPException, discord.NotFound, discord.Forbidden):
        log.exception("Could not notify/delete Link Account review channel for request %s", request_id)


class AccountReviewBase(discord.ui.View):
    def __init__(self, request_id: str):
        super().__init__(timeout=None)
        self.request_id = str(request_id)
        for child in self.children:
            if isinstance(child, discord.ui.Button) and child.custom_id:
                child.custom_id = f"{child.custom_id}:{self.request_id}"
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("Only the bot owner can review account requests.", ephemeral=True)
            return False
        request = data.get("account_requests", {}).get(self.request_id)
        if not request or request.get("status") != "pending":
            await interaction.response.send_message("This request is no longer pending.", ephemeral=True)
            return False
        return True


class AccountMessageModal(discord.ui.Modal, title="Send message to applicant"):
    message_text = discord.ui.TextInput(label="Message", style=discord.TextStyle.paragraph, max_length=1800)
    def __init__(self, request_id: str):
        super().__init__(); self.request_id = str(request_id)
    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("Only the bot owner can message applicants.", ephemeral=True); return
        request = data.get("account_requests", {}).get(self.request_id)
        if not request or request.get("status") != "pending":
            await interaction.response.send_message("This request is no longer pending.", ephemeral=True); return
        sent = await account_dm(int(request["user_id"]), f"**SG:** {self.message_text.value}")
        await interaction.response.send_message("Message sent to the applicant." if sent else "Could not DM the applicant. They may have DMs disabled.", ephemeral=True)


# Skin reference images are embedded so no separate image files are needed on the host.
MR_STUMBLE_IMAGE_B64 = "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"
MS_STUMBLE_IMAGE_B64 = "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"


def skin_image_file(skin_key: str) -> discord.File:
    if skin_key == "mr":
        raw = base64.b64decode(MR_STUMBLE_IMAGE_B64)
        return discord.File(io.BytesIO(raw), filename="mr_stumble.webp")
    raw = base64.b64decode(MS_STUMBLE_IMAGE_B64)
    return discord.File(io.BytesIO(raw), filename="ms_stumble.webp")


class SkinEquippedDMView(discord.ui.View):
    """Persistent DM confirmation button for a requested skin."""
    def __init__(self, request_id: str, skin_key: str):
        super().__init__(timeout=None)
        self.request_id = str(request_id)
        self.skin_key = str(skin_key)
        button = discord.ui.Button(
            label="I equipped",
            style=discord.ButtonStyle.success,
            custom_id=f"account:skin:equipped:{self.request_id}:{self.skin_key}",
        )
        button.callback = self.confirm_equipped
        self.add_item(button)

    async def confirm_equipped(self, interaction: discord.Interaction):
        request = data.get("account_requests", {}).get(self.request_id)
        if (
            not request
            or request.get("status") != "pending"
            or int(request.get("user_id", 0)) != interaction.user.id
        ):
            await interaction.response.send_message(
                "This skin request is no longer active.", ephemeral=True
            )
            return
        if request.get("skin_choice") != self.skin_key:
            await interaction.response.send_message(
                "A different skin was requested. Please use the latest skin message.", ephemeral=True
            )
            return
        if request.get("skin_equipped_confirmed"):
            await interaction.response.send_message(
                "Your confirmation has already been sent to the owner.", ephemeral=True
            )
            return

        request["skin_equipped_confirmed"] = True
        request["skin_equipped_at"] = now_ts()
        save_data()

        channel_id = request.get("review_channel_id")
        channel = bot.get_channel(int(channel_id)) if channel_id else None
        if channel is None and channel_id:
            try:
                channel = await bot.fetch_channel(int(channel_id))
            except (discord.HTTPException, discord.NotFound):
                channel = None

        skin_name = "Mr.Stumble" if self.skin_key == "mr" else "Ms.Stumble"
        if channel:
            await channel.send(
                embed=discord.Embed(
                    title="👀 Skin equipped — verification needed",
                    description=(
                        f"<@{interaction.user.id}> says they equipped **{skin_name}**.\n"
                        f"Game nickname: **{discord.utils.escape_markdown(request.get('nickname', '—'))}**\n\n"
                        "Please check the player's in-game skin, then press **Accept** on the registration review message."
                    ),
                    color=discord.Color.gold(),
                ),
                allowed_mentions=discord.AllowedMentions(users=True),
            )
        await interaction.response.send_message(
            "Your confirmation was sent to the owner. Please wait for verification.", ephemeral=True
        )


async def send_skin_equip_request(
    interaction: discord.Interaction, request_id: str, skin_key: str
):
    request = data.get("account_requests", {}).get(str(request_id))
    if not request or request.get("status") != "pending":
        await interaction.response.send_message("This request is no longer pending.", ephemeral=True)
        return
    skin_name = "Mr.Stumble" if skin_key == "mr" else "Ms.Stumble"
    request["skin_choice"] = skin_key
    request["skin_requested_at"] = now_ts()
    request["skin_equipped_confirmed"] = False
    request.pop("skin_equipped_at", None)
    save_data()

    filename = "mr_stumble.webp" if skin_key == "mr" else "ms_stumble.webp"
    embed = discord.Embed(
        title=f"🎮 Equip {skin_name}",
        description=(
            f"Please equip **{skin_name}** in Stumble Guys.\n\n"
            "**How to equip:**\n"
            "1. Open **Stumble Guys**.\n"
            "2. Open **Locker**.\n"
            "3. Go to **Skins**.\n"
            f"4. Find **{skin_name}** and select **Equip**.\n"
            "5. Return here and press **I equipped**.\n\n"
            "The owner will check your skin before approving the account."
        ),
        color=discord.Color.green(),
    )
    embed.set_image(url=f"attachment://{filename}")
    try:
        user = bot.get_user(int(request["user_id"])) or await bot.fetch_user(int(request["user_id"]))
        await user.send(
            content="**SG:** Please equip the requested skin. The reference image is attached below.",
            embed=embed,
            file=skin_image_file(skin_key),
            view=SkinEquippedDMView(request_id, skin_key),
        )
    except (discord.HTTPException, discord.NotFound, discord.Forbidden):
        await interaction.response.send_message(
            "Could not DM the applicant. They may have DMs disabled.", ephemeral=True
        )
        return
    await interaction.response.send_message(
        f"Sent the **{skin_name}** equip instructions and image to the applicant.", ephemeral=True
    )


class AccountRegisterReviewView(AccountReviewBase):
    @discord.ui.button(label="Send Message", style=discord.ButtonStyle.primary, custom_id="account:register:message")
    async def send_message(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AccountMessageModal(self.request_id))

    @discord.ui.button(label="Equip Skin Mr.Stumble", style=discord.ButtonStyle.success, emoji="🟢", custom_id="account:register:skin_mr")
    async def equip_mr_stumble(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_skin_equip_request(interaction, self.request_id, "mr")

    @discord.ui.button(label="Equip Skin Ms.Stumble", style=discord.ButtonStyle.success, emoji="🟢", custom_id="account:register:skin_ms")
    async def equip_ms_stumble(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_skin_equip_request(interaction, self.request_id, "ms")

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success, custom_id="account:register:accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        request = data["account_requests"][self.request_id]
        uid = int(request["user_id"]); nickname = str(request.get("nickname", "")).strip()
        if nickname_reserved(nickname, exclude_user_id=uid, exclude_request_id=self.request_id):
            await interaction.response.send_message("This nickname is already linked or reserved by another request.", ephemeral=True); return
        if linked_account(uid):
            await interaction.response.send_message("This user already has a linked account.", ephemeral=True); return
        data["linked_accounts"][str(uid)] = {"nickname": nickname, "linked_at": now_ts(), "linked_by": OWNER_ID}
        save_data()
        await interaction.response.send_message("Account approved. The review channel will be deleted shortly.", ephemeral=True)
        await finish_account_request(self.request_id, "accepted", f"Your Stumble Guys account `{nickname}` has been linked successfully.")
        for child in self.children: child.disabled = True
    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, custom_id="account:register:close")
    async def close_request(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Request closed. The review channel will be deleted shortly.", ephemeral=True)
        await finish_account_request(self.request_id, "closed", "Your account registration request was closed and not approved.")
        for child in self.children: child.disabled = True


class AccountChangeReviewView(AccountReviewBase):
    @discord.ui.button(label="Send Message", style=discord.ButtonStyle.primary, custom_id="account:change:message")
    async def send_message(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AccountMessageModal(self.request_id))
    @discord.ui.button(label="Change", style=discord.ButtonStyle.success, custom_id="account:change:accept")
    async def accept_change(self, interaction: discord.Interaction, button: discord.ui.Button):
        request = data["account_requests"][self.request_id]; uid = int(request["user_id"])
        old = linked_account(uid); new_nick = str(request.get("new_nickname", "")).strip()
        if not old:
            await interaction.response.send_message("This user no longer has a linked account.", ephemeral=True); return
        if nickname_reserved(new_nick, exclude_user_id=uid, exclude_request_id=self.request_id):
            await interaction.response.send_message("This nickname is already linked or reserved by another request.", ephemeral=True); return
        old_nick = old.get("nickname", "")
        old["nickname"] = new_nick; old["changed_at"] = now_ts(); old["changed_by"] = OWNER_ID
        save_data()
        await interaction.response.send_message("Nickname change approved. The review channel will be deleted shortly.", ephemeral=True)
        await finish_account_request(self.request_id, "accepted", f"Your Stumble Guys nickname was changed from `{old_nick}` to `{new_nick}`.")
        for child in self.children: child.disabled = True
    @discord.ui.button(label="Reject", style=discord.ButtonStyle.danger, custom_id="account:change:reject")
    async def reject_change(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Request rejected. The review channel will be deleted shortly.", ephemeral=True)
        await finish_account_request(self.request_id, "rejected", "Your nickname change was rejected. Your previous nickname remains linked. You can submit a new request.")
        for child in self.children: child.disabled = True


class AccountUnregisterReviewView(AccountReviewBase):
    @discord.ui.button(label="Send Message", style=discord.ButtonStyle.primary, custom_id="account:unregister:message")
    async def send_message(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AccountMessageModal(self.request_id))
    @discord.ui.button(label="Confirm Unregister", style=discord.ButtonStyle.danger, custom_id="account:unregister:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        request = data["account_requests"][self.request_id]; uid = str(request["user_id"])
        data.get("linked_accounts", {}).pop(uid, None)
        save_data()
        await interaction.response.send_message("Unlink approved. The review channel will be deleted shortly.", ephemeral=True)
        await finish_account_request(self.request_id, "accepted", "Your Stumble Guys account has been unlinked.")
        for child in self.children: child.disabled = True
    @discord.ui.button(label="Reject", style=discord.ButtonStyle.secondary, custom_id="account:unregister:reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Unlink request rejected. The review channel will be deleted shortly.", ephemeral=True)
        await finish_account_request(self.request_id, "rejected", "Your unlink request was rejected. Your account remains linked.")
        for child in self.children: child.disabled = True


class StartAccountRegistrationView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
    @discord.ui.button(label="Start Registration", style=discord.ButtonStyle.success, custom_id="account:registration:start")
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = str(interaction.user.id)
        if linked_account(interaction.user.id):
            await interaction.response.send_message("Your account is already linked.", ephemeral=True); return
        pending = any(r.get("user_id") == interaction.user.id and r.get("status") == "pending" for r in data.get("account_requests", {}).values())
        if pending:
            recovered = await recover_pending_account_request(interaction.user.id)
            if recovered:
                await interaction.response.send_message("Your previous request has been recovered and sent for review. You do not need to register again.", ephemeral=True)
            else:
                await interaction.response.send_message("Your previous request is still pending, but its review channel could not be recovered yet. Please try again later or contact the bot owner.", ephemeral=True)
            return
        data.setdefault("account_dm_flows", {})[uid] = {"type": "register", "step": "nickname", "started_at": now_ts()}
        save_data()
        await interaction.response.send_message("Please send your exact Stumble Guys nickname as a message in this DM. You can send evidence/photos after submitting it.", ephemeral=True)


class AccountPanelV2(discord.ui.LayoutView):
    def __init__(self):
        super().__init__(timeout=None)
        container = discord.ui.Container(accent_colour=discord.Colour.blurple())
        container.add_item(discord.ui.TextDisplay("# 🔗 Link Account\nLink your Stumble Guys account to your Discord profile. Account registrations and changes are reviewed by the bot owner."))
        row = discord.ui.ActionRow()
        register = discord.ui.Button(label="Register", style=discord.ButtonStyle.success, custom_id="account:panel:register", emoji="📝")
        unregister = discord.ui.Button(label="Unregister", style=discord.ButtonStyle.danger, custom_id="account:panel:unregister", emoji="🔓")
        change = discord.ui.Button(label="Change Name", style=discord.ButtonStyle.primary, custom_id="account:panel:change", emoji="✏️")
        register.callback = self.register_click; unregister.callback = self.unregister_click; change.callback = self.change_click
        row.add_item(register); row.add_item(unregister); row.add_item(change)
        container.add_item(row); self.add_item(container)
    async def register_click(self, interaction: discord.Interaction):
        uid = interaction.user.id
        if linked_account(uid):
            await interaction.response.send_message("Your Stumble Guys account is already linked.", ephemeral=True); return
        pending = any(r.get("user_id") == uid and r.get("status") == "pending" for r in data.get("account_requests", {}).values())
        if pending:
            recovered = await recover_pending_account_request(uid)
            if recovered:
                await interaction.response.send_message("Your previous request has been recovered and sent for review.", ephemeral=True)
            else:
                await interaction.response.send_message("Your previous request is still pending, but its review channel could not be recovered yet. Please try again later or contact the bot owner.", ephemeral=True)
            return
        sent = await account_dm(uid, "Press the button below to start.", StartAccountRegistrationView())
        await interaction.response.send_message("Check your DMs to start account registration." if sent else "I could not DM you. Enable DMs from server members and try again.", ephemeral=True)
    async def unregister_click(self, interaction: discord.Interaction):
        uid = interaction.user.id; account = linked_account(uid)
        if not account:
            await interaction.response.send_message("You do not have a linked account.", ephemeral=True); return
        if any(r.get("user_id") == uid and r.get("status") == "pending" for r in data.get("account_requests", {}).values()):
            await interaction.response.send_message("You already have a pending account request.", ephemeral=True); return
        rid = f"unreg-{uid}-{now_ts()}"
        data["account_requests"][rid] = {"type":"unregister", "user_id":uid, "nickname":account.get("nickname", ""), "status":"pending", "created_at":now_ts()}
        save_data(); await create_account_review(rid)
        await interaction.response.send_message("Your unlink request has been sent for owner review. Your account remains linked until it is approved.", ephemeral=True)
    async def change_click(self, interaction: discord.Interaction):
        uid = interaction.user.id; account = linked_account(uid)
        if not account:
            await interaction.response.send_message("Link your Stumble Guys account before changing its nickname.", ephemeral=True); return
        if any(r.get("user_id") == uid and r.get("status") == "pending" for r in data.get("account_requests", {}).values()):
            await interaction.response.send_message("You already have a pending account request.", ephemeral=True); return
        data.setdefault("account_dm_flows", {})[str(uid)] = {"type":"change", "step":"nickname", "old_nickname":account.get("nickname", ""), "started_at":now_ts()}
        save_data()
        sent = await account_dm(uid, "**SG:** Send your new Stumble Guys nickname in this DM. After that, send any text or photo as evidence for the owner to review.")
        await interaction.response.send_message("I sent you a DM with the next steps." if sent else "I could not DM you. Enable DMs and try again.", ephemeral=True)


@bot.command(name="account")
async def account_cmd(ctx, subcommand: str = ""):
    try: await ctx.message.delete()
    except discord.HTTPException: pass
    if subcommand.lower() != "panel":
        try: await ctx.author.send("**SG:** Use `!account panel` to post the Link Account panel.")
        except discord.HTTPException: pass
        return
    if ctx.author.id != OWNER_ID:
        try: await ctx.author.send("**SG:** You are not allowed to use this command.")
        except discord.HTTPException:
            try: await ctx.send("You are not allowed to use this command.", delete_after=5)
            except discord.HTTPException: pass
        return
    if not ctx.guild:
        try: await ctx.author.send("**SG:** Run this command in the server where the panel should be posted.")
        except discord.HTTPException: pass
        return
    data["account_guild_id"] = ctx.guild.id; save_data()
    await ctx.send(view=AccountPanelV2())
    try: await ctx.author.send("**SG:** Link Account panel posted.")
    except discord.HTTPException: pass


async def process_account_dm(message: discord.Message) -> bool:
    if message.guild is not None or message.author.bot:
        return False
    uid = str(message.author.id)
    flow = data.get("account_dm_flows", {}).get(uid)
    if not flow:
        return False
    request_type = flow.get("type")
    if flow.get("step") == "nickname":
        nickname = (message.content or "").strip()
        if not nickname or len(nickname) > 32 or message.attachments:
            await account_dm(int(uid), "**SG:** Please send only your Stumble Guys nickname as text (1–32 characters).")
            return True
        if nickname_reserved(nickname, exclude_user_id=int(uid)):
            await account_dm(int(uid), "**SG:** That nickname is already linked or reserved. Please send a different nickname.")
            return True
        if request_type == "register" and linked_account(int(uid)):
            data["account_dm_flows"].pop(uid, None); save_data()
            await account_dm(int(uid), "**SG:** Your account is already linked.")
            return True
        if request_type == "change":
            account = linked_account(int(uid))
            if not account:
                data["account_dm_flows"].pop(uid, None); save_data()
                await account_dm(int(uid), "**SG:** You do not have a linked account. Please register first.")
                return True
            if nickname.casefold() == str(account.get("nickname", "")).casefold():
                await account_dm(int(uid), "**SG:** That is already your linked nickname. Please send a different nickname.")
                return True
        rid = f"{request_type}-{uid}-{now_ts()}"
        request = {"type":request_type, "user_id":int(uid), "status":"pending", "created_at":now_ts()}
        if request_type == "register": request["nickname"] = nickname
        else:
            request["old_nickname"] = flow.get("old_nickname", "")
            request["new_nickname"] = nickname
        data["account_requests"][rid] = request
        flow["step"] = "evidence"; flow["request_id"] = rid; flow["nickname"] = nickname
        save_data()
        await create_account_review(rid)
        await account_dm(int(uid), "**SG:** Your request is pending review. You can now send any text or photos as evidence. The owner will review your request.")
        return True
    if flow.get("step") == "evidence":
        rid = flow.get("request_id"); request = data.get("account_requests", {}).get(rid)
        if not request or request.get("status") != "pending":
            data["account_dm_flows"].pop(uid, None); save_data(); return True
        channel_id = request.get("review_channel_id")
        channel = bot.get_channel(int(channel_id)) if channel_id else None
        if channel is None and channel_id:
            try: channel = await bot.fetch_channel(int(channel_id))
            except discord.HTTPException: channel = None
        if channel:
            content = message.content.strip() if message.content else ""
            embed = discord.Embed(description=f"**Evidence from <@{uid}>**\n{discord.utils.escape_mentions(content) if content else '*Attachment(s) received.*'}", color=discord.Color.blurple())
            try: await channel.send(embed=embed, files=[await a.to_file() for a in message.attachments] if message.attachments else [])
            except (discord.HTTPException, discord.Forbidden): log.exception("Could not forward account evidence from %s", uid)
        return True
    return False

# ============================== SCHEDULER / STARTUP ==============================
@tasks.loop(seconds=30)
async def tournament_scheduler():
    ts = now_ts()
    for tid, t in list(data.get("tournaments", {}).items()):
        try:
            if t.get("training") or t.get("status") in ("deleted", "finished", "cancelled"):
                continue

            start = int(t.get("start_ts", 0) or 0)
            if not start:
                continue

            # Do not rely only on the gateway cache: after a restart the
            # tournament channel may not be cached yet.
            channel_id = int(t.get("channel_id", 0) or 0)
            channel = bot.get_channel(channel_id) if channel_id else None
            if channel is None and channel_id:
                try:
                    channel = await bot.fetch_channel(channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    log.warning("Tournament channel %s is unavailable for %s", channel_id, tid)

            # The registration opening moment is 30 minutes before start_ts.
            opens_at = start - 1800
            if t.get("status") == "registration":
                if ts < opens_at:
                    remaining_minute = max(0, (opens_at - ts + 59) // 60)
                    if t.get("last_countdown_minute") != remaining_minute:
                        t["last_countdown_minute"] = remaining_minute
                        save_data()
                        await refresh_panel(tid)
                else:
                    # Always refresh the panel at the opening boundary, even
                    # if a previous process already set the notification flag.
                    newly_opened = not bool(t.get("registration_opened_at"))
                    if newly_opened:
                        t["registration_opened_at"] = ts
                        save_data()
                    if not t.get("ping_open_sent"):
                        if channel is not None:
                            await channel.send(
                                f"<@&{TOURNAMENT_PING_ROLE_ID}> Registration is now open!",
                                allowed_mentions=discord.AllowedMentions(roles=True),
                            )
                        t["ping_open_sent"] = True
                        save_data()
                    if newly_opened or t.get("last_countdown_minute") != 0:
                        t["last_countdown_minute"] = 0
                        save_data()
                        await refresh_panel(tid)

            if channel is None:
                continue

            if ts >= start - 2400 and not t.get("ping_30_sent"):
                await channel.send(
                    f"<@&{TOURNAMENT_PING_ROLE_ID}> Registration opens in 10 minutes, at <t:{opens_at}:t>.",
                    allowed_mentions=discord.AllowedMentions(roles=True),
                )
                t["ping_30_sent"] = True
                save_data()

            for rnd in t.get("rounds", []):
                for match in rnd:
                    sent_at = int(match.get("code_sent_at", 0) or 0)
                    if match.get("status") == "PROCESSING" and sent_at and ts >= sent_at + 120 and not match.get("reminder_sent"):
                        for host_id in (t.get("host_ids") or [int(t.get("host_id", 0))])[:3]:
                            try:
                                await bot.fetch_user(int(host_id)).send(embed=discord.Embed(
                                    title="⏱️ Time's up!",
                                    description=f"Start Match #{match.get('number', match.get('id'))} now!",
                                    color=discord.Color.gold(),
                                ))
                            except (discord.HTTPException, discord.NotFound):
                                pass
                        match["reminder_sent"] = True
                        save_data()

            if ts >= start + 3600 and not t.get("rounds") and not t.get("cancelled_compensation_sent"):
                t["status"] = "cancelled"
                t["cancelled_compensation_sent"] = True
                save_data()
                for player in t.get("players", []):
                    for uid in player.get("members", []):
                        await issue_chest(int(uid), 10, "chest", f"tournament:{tid}:cancel-compensation:user:{uid}")
                        try:
                            await bot.fetch_user(int(uid)).send(
                                f"Tournament **{t['name']}** was cancelled because Round 1 did not start within one hour of the scheduled start. You received 10 Normal Chests as compensation."
                            )
                        except discord.HTTPException:
                            pass
                try:
                    await bot.fetch_user(int(t["host_id"])).send(
                        f"Tournament **{t['name']}** was cancelled because Round 1 was not started within one hour of the scheduled start."
                    )
                except discord.HTTPException:
                    pass
                await channel.send("This tournament was cancelled because Round 1 did not start within one hour of the scheduled start.")
                try:
                    await channel.delete(reason="Tournament cancelled after start-time grace period")
                except discord.HTTPException:
                    pass
        except Exception:
            # One broken tournament must not stop the scheduler for all others.
            log.exception("Tournament scheduler failed for tournament %s", tid)

@tournament_scheduler.before_loop
async def before_scheduler(): await bot.wait_until_ready()

@bot.event
async def on_ready():
    for tid in data.get("tournaments",{}):
        bot.add_view(TournamentView(tid))
    for invite_id, invite in data.get("team_invites", {}).items():
        if invite.get("status") == "pending":
            bot.add_view(TeamInviteView(invite_id))
        elif invite.get("status") == "accepted":
            bot.add_view(TeamTournamentSelectView(invite_id))
    bot.add_view(CreationPanelView())
    bot.add_view(AccountPanelV2())
    bot.add_view(StartAccountRegistrationView())
    for request_id, request in data.get("account_requests", {}).items():
        if request.get("status") == "pending" and request.get("review_channel_id"):
            if request.get("type") == "register":
                bot.add_view(AccountRegisterReviewView(request_id))
                skin_choice = request.get("skin_choice")
                if skin_choice in ("mr", "ms"):
                    bot.add_view(SkinEquippedDMView(request_id, skin_choice))
            elif request.get("type") == "change": bot.add_view(AccountChangeReviewView(request_id))
            elif request.get("type") == "unregister": bot.add_view(AccountUnregisterReviewView(request_id))
    # Recover pending Link Account requests that have no review channel ID.
    for request_id, request in list(data.get("account_requests", {}).items()):
        if request.get("status") == "pending" and not request.get("review_channel_id"):
            await create_account_review(request_id)
    try:
        synced=await bot.tree.sync(); log.info("Synced %s slash commands",len(synced))
    except discord.HTTPException: log.exception("Command sync failed")
    if not tournament_scheduler.is_running(): tournament_scheduler.start()
    log.info("Logged in as %s (%s)",bot.user,bot.user.id)

@bot.event
async def on_command_error(ctx,error):
    if isinstance(error,commands.CommandNotFound): return
    if isinstance(error,commands.MissingRequiredArgument):
        m=await ctx.send("Missing information. Check the command format."); await asyncio.sleep(1)
        try: await m.delete()
        except discord.HTTPException: pass
        return
    if isinstance(error,commands.BadArgument):
        m=await ctx.send("Invalid user or argument."); await asyncio.sleep(1)
        try: await m.delete()
        except discord.HTTPException: pass
        return
    log.error("Command error",exc_info=error)
    await ctx.reply("An unexpected error occurred. The bot owner can check Railway logs.")


@bot.command(name="h")
async def h_cmd(ctx, section: str = ""):
    try: await ctx.message.delete()
    except discord.HTTPException: pass
    if section.lower() != "tour":
        msg=await ctx.send("Use `!h tour`."); await asyncio.sleep(1)
        try: await msg.delete()
        except discord.HTTPException: pass
        return
    em=discord.Embed(title="Tournament Bot — Commands", description="""`/create tour channel:#channel` — post the creation panel
`!bracket r1` — create Round 1
`!bracket r2` — create the next round
`!match 1 CODE` — set a match code and mark PROGRESS
`!qual @player` — qualify the player from their current match
`!host @member` — add a Host (maximum 3)\n`!profile [@member]` — view tournament profile\n`!creator` — manage Creator badges (owner only)
`!edit qualified` — correct a qualified player
`!delete tour` — delete this tournament
`!training tour @user` — create a practice tournament""", color=discord.Color.blurple())
    await ctx.send(embed=em)

@bot.tree.command(name="tournament_help", description="Show tournament commands")
async def tournament_help(i: discord.Interaction):
    if not is_owner(i.user):
        await i.response.send_message("Only the bot owner can use this command.", ephemeral=True)
        return
    e=discord.Embed(title="Tournament Bot — Help", description="""`/create tour channel:#channel` — post the creation panel
`!bracket r1` — create Round 1
`!bracket r2` — create next round
`!match 1 267899` — send a room code
`!qual @winner` — qualify the player from their current match
`!host @member` — add a Host (maximum 3)\n`!profile [@member]` — view tournament profile\n`!creator` — manage Creator badges (owner only)
`!delete tour` — delete this tournament
`!training tour @user` — training mode
`!team @user` — create a duo
`!team @user1 @user2` — create a trio
`!edit qualified` — correct a qualified player""", color=discord.Color.blurple())
    await i.response.send_message(embed=e,ephemeral=True)


@bot.event
async def on_message(message: discord.Message):
    # Tournament channels allow normal chat for participants and hosts.
    # Commands are still processed normally; each command enforces its own permissions.
    if message.author.bot:
        return
    if message.guild is None:
        handled = await process_account_dm(message)
        if handled:
            return
    # Delete every prefix-command message globally before command dispatch.
    if message.content.startswith("!"):
        try: await message.delete()
        except discord.HTTPException: pass
    await bot.process_commands(message)

if __name__ == "__main__":
    bot.run(TOKEN)
