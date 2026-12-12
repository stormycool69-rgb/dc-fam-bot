import os
import re
import json
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import discord
from aiohttp import web          # installed automatically with discord.py
from discord import app_commands
from discord.ext import commands, tasks

# ================= CONFIG =================
TOKEN = os.getenv("DISCORD_TOKEN", "PUT_TOKEN_HERE")           # set as env var on Render
GUILD_ID = int(os.getenv("GUILD_ID", "123456789012345678"))    # your server ID

GUILD = discord.Object(id=GUILD_ID)
SERBIA_TZ = ZoneInfo("Europe/Belgrade")                      # needs: pip install tzdata (Windows)
UTC = timezone.utc

GRACE = timedelta(minutes=15)    # how long after start the message keeps updating
CHECK_SECONDS = 15               # how often the bot checks schedules

BASE_DIR = Path(__file__).resolve().parent
# On Render with a persistent disk, set DATA_DIR=/data so events survive restarts
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DATA_FILE = DATA_DIR / "events_data.json"   # all events + bonuses are saved here
BANNER_DIR = DATA_DIR / "banners"           # banner images are saved here
BANNER_DIR.mkdir(exist_ok=True)

BONUS_COLOR = 0xF1C40F
PAGE_SIZE = 10

TIME_HELP = (
    "❌ Invalid time. Use `YYYY-MM-DD HH:MM` (24h, Serbia time), e.g. `2026-11-25 19:40`.\n"
    "For `send_time` and `close_time` you can also write just `HH:MM` (e.g. `19:10`) "
    "and it will use the start date."
)

# ================= BOT SETUP =================
intents = discord.Intents.default()
intents.members = True
intents.voice_states = True
intents.message_content = True      # needed to read the bonus logs channel (enable it in the Developer Portal too!)

bot = commands.Bot(command_prefix="!", intents=intents)


# ================= STORAGE (saved to JSON) =================
def fill_defaults(d: dict) -> dict:
    d.setdefault("next_id", 1)
    d.setdefault("schedules", {})
    b = d.setdefault("bonus", {})
    b.setdefault("logs_channel_id", None)
    b.setdefault("next_id", 1)
    b.setdefault("entries", [])
    return d


def load_data() -> dict:
    if DATA_FILE.exists():
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                return fill_defaults(json.load(f))
        except (json.JSONDecodeError, OSError):
            print("⚠️ events_data.json was unreadable, backing it up and starting fresh.")
            try:
                os.replace(DATA_FILE, DATA_FILE.with_suffix(".bak"))
            except OSError:
                pass
    return fill_defaults({})


def save_data():
    tmp = DATA_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, DATA_FILE)


data = load_data()
schedules: dict = data["schedules"]   # {"1": {...}, "2": {...}}
bonus: dict = data["bonus"]           # {"logs_channel_id", "next_id", "entries": [...]}
vc_cache: dict = {}                   # in-memory: last seen voice members per schedule


# ================= TIME UTILS (everything stored in UTC) =================
def now_utc() -> datetime:
    return datetime.now(UTC)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def from_iso(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


def local_str(dt: datetime) -> str:
    return dt.astimezone(SERBIA_TZ).strftime("%a %d %b, %H:%M %Z")


TIME_ONLY = re.compile(r"^\d{1,2}:\d{2}$")


def parse_local(text: str, ref: datetime | None = None) -> datetime:
    """Parse 'YYYY-MM-DD HH:MM' or 'HH:MM' as Serbia time, return aware UTC datetime."""
    text = text.strip()
    if TIME_ONLY.match(text):
        h, m = map(int, text.split(":"))
        if h > 23 or m > 59:
            raise ValueError("bad time")
        base = (ref or now_utc()).astimezone(SERBIA_TZ)
        return base.replace(hour=h, minute=m, second=0, microsecond=0).astimezone(UTC)
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=SERBIA_TZ).astimezone(UTC)


def add_interval(dt: datetime, hours: int) -> datetime:
    """Daily (24h multiples) keeps the same local clock time across CET/CEST changes.
    Other intervals (1h, 6h...) are exact elapsed hours."""
    if hours % 24 == 0:
        local = dt.astimezone(SERBIA_TZ)
        return (local + timedelta(hours=hours)).astimezone(UTC)
    return dt + timedelta(hours=hours)


# ================= SCHEDULE HELPERS =================
def s_start(s) -> datetime:
    return from_iso(s["next_start"])


def post_at(s, start):
    return start - timedelta(seconds=s["send_offset"])


def close_at(s, start):
    return start - timedelta(seconds=s["close_offset"])


def end_at(s, start):
    end = max(start, close_at(s, start)) + GRACE
    if s["repeat_hours"]:
        next_post = add_interval(start, s["repeat_hours"]) - timedelta(seconds=s["send_offset"])
        end = min(end, next_post)
    return end


def roll_forward(s, now, force_step=False):
    """Move next_start forward to the first occurrence that hasn't fully ended."""
    start = s_start(s)
    if force_step:
        start = add_interval(start, s["repeat_hours"])
    while end_at(s, start) <= now:
        start = add_interval(start, s["repeat_hours"])
    s["next_start"] = to_iso(start)


def remove_schedule(sid):
    s = schedules.pop(str(sid), None)
    vc_cache.pop(int(sid), None)
    if s and s.get("banner"):
        try:
            (BANNER_DIR / s["banner"]).unlink(missing_ok=True)
        except OSError:
            pass
    save_data()


def advance(s, now):
    """Occurrence finished: repeat -> prepare the next one, once -> delete schedule."""
    if not s["repeat_hours"]:
        remove_schedule(s["id"])
        return
    roll_forward(s, now, force_step=True)
    s.update(state="waiting", message_id=None, participants=[], subs=[])
    save_data()


def find_by_message(message_id: int):
    for s in schedules.values():
        if s.get("message_id") == message_id:
            return s
    return None


# ================= EMBED =================
def format_roster(s, vc_members=None) -> str:
    if not s["participants"]:
        return "—"
    lines = []
    for i, uid in enumerate(s["participants"]):
        status = ""
        if vc_members is not None:
            status = " ✅" if uid in vc_members else " ❌"
        lines.append(f"{i + 1}. <@{uid}>{status}")
    return "\n".join(lines)


def format_subs(s) -> str:
    if not s["subs"]:
        return "──────"
    return "\n".join(f"{i + 1}. <@{uid}>" for i, uid in enumerate(s["subs"]))


def build_embed(s, vc_members=None) -> discord.Embed:
    is_open = s["state"] == "open"
    start = s_start(s)

    if is_open:
        title = f"🚀 {s['name']} - OPEN 🟢"
        status = "🟢 **Registration is open!**"
    else:
        title = f"🚀 {s['name']} - CLOSED ✅"
        status = "🔴 **Registration is closed!**"

    desc = (
        f"{status}\n\n"
        f"🔊 **Voice Channel:** <#{s['vc_id']}>\n\n"
        f"**Participants:** {len(s['participants'])}/{s['limit']}\n\n"
        f"**Main Roster:**\n{format_roster(s, vc_members)}\n\n\n"
        f"**Subs List:**\n{format_subs(s)}\n\n"
    )

    if is_open:
        desc += (
            f"🕒 **Starts:** {local_str(start)} (<t:{int(start.timestamp())}:R>)\n"
            f"🔒 **Registration closes:** <t:{int(close_at(s, start).timestamp())}:R>"
        )
    else:
        desc += "**Registration has ended have fun 🎉**"

    embed = discord.Embed(
        title=title,
        description=desc,
        color=0x2ECC71 if is_open else 0xE74C3C,
        timestamp=start,
    )

    guild = bot.get_guild(s["guild_id"])
    if guild and guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    elif bot.user:
        embed.set_thumbnail(url=bot.user.display_avatar.url)

    if s.get("banner") and (BANNER_DIR / s["banner"]).exists():
        embed.set_image(url=f"attachment://{s['banner']}")

    return embed


# ================= BUTTONS (persistent – work after restart) =================
class EventView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Join", style=discord.ButtonStyle.success, emoji="✅", custom_id="event_join")
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        s = find_by_message(interaction.message.id)
        if not s or s["state"] != "open":
            return await interaction.response.send_message("Registration is closed.", ephemeral=True)

        uid = interaction.user.id
        if uid in s["participants"] or uid in s["subs"]:
            return await interaction.response.send_message("You are already registered.", ephemeral=True)

        if len(s["participants"]) < s["limit"]:
            s["participants"].append(uid)
        else:
            s["subs"].append(uid)

        save_data()
        await interaction.response.edit_message(embed=build_embed(s))

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.danger, emoji="❌", custom_id="event_leave")
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        s = find_by_message(interaction.message.id)
        if not s or s["state"] != "open":
            return await interaction.response.send_message("Registration is closed.", ephemeral=True)

        uid = interaction.user.id
        if uid in s["participants"]:
            s["participants"].remove(uid)
            if s["subs"]:
                s["participants"].append(s["subs"].pop(0))   # promote first sub
        elif uid in s["subs"]:
            s["subs"].remove(uid)
        else:
            return await interaction.response.send_message("You are not registered.", ephemeral=True)

        save_data()
        await interaction.response.edit_message(embed=build_embed(s))


# ================= COMMANDS =================
@bot.tree.command(
    name="event_create",
    description="Create a one-time or repeating event (all times are Serbia time)",
    guild=GUILD,
)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(
    name="Event name (e.g. Informal Event)",
    start_time="When the event starts: YYYY-MM-DD HH:MM (Serbia, 24h) or just HH:MM",
    send_time="When to post the message: YYYY-MM-DD HH:MM or HH:MM (Serbia)",
    close_time="When registration closes (can be after start): YYYY-MM-DD HH:MM or HH:MM (Serbia)",
    limit="Main roster size (extra people go to Subs)",
    channel="Channel to post the event in",
    voice_channel="Voice channel to check attendance in",
    role_to_ping="Role to ping when the event is posted",
    repeat_every_hours="0 = once, 1 = every hour, 6 = every 6 hours, 24 = daily ...",
    banner="Optional banner image/GIF shown at the bottom",
)
async def event_create(
    interaction: discord.Interaction,
    name: str,
    start_time: str,
    send_time: str,
    close_time: str,
    limit: app_commands.Range[int, 1, 100],
    channel: discord.TextChannel,
    voice_channel: discord.VoiceChannel,
    role_to_ping: discord.Role,
    repeat_every_hours: app_commands.Range[int, 0, 720],
    banner: discord.Attachment | None = None,
):
    await interaction.response.defer(ephemeral=True)
    now = now_utc()
    rep = repeat_every_hours

    # ---- parse times ----
    try:
        start = parse_local(start_time)
        # "HH:MM" for a one-time event that already passed today -> tomorrow
        if TIME_ONLY.match(start_time.strip()) and start <= now and not rep:
            start = add_interval(start, 24)

        send_dt = parse_local(send_time, ref=start)
        close_dt = parse_local(close_time, ref=start)
        # "HH:MM" send time that lands after the start belongs to the previous day
        if TIME_ONLY.match(send_time.strip()) and send_dt > start:
            send_dt = add_interval(send_dt, -24)
        # "HH:MM" close time earlier than send time (e.g. crosses midnight) -> next day
        if TIME_ONLY.match(close_time.strip()) and close_dt < send_dt:
            later = add_interval(close_dt, 24)
            if later <= start + timedelta(hours=12):
                close_dt = later
    except ValueError:
        return await interaction.followup.send(TIME_HELP, ephemeral=True)

    # ---- validate ----
    if send_dt > start or send_dt > close_dt:
        return await interaction.followup.send(
            "❌ **send_time** must be before **start_time** and before **close_time**.\n"
            f"I read your times as:\n"
            f"• send: {local_str(send_dt)}\n• close: {local_str(close_dt)}\n• start: {local_str(start)}",
            ephemeral=True,
        )
    if not rep and start <= now:
        return await interaction.followup.send("❌ The start time is in the past.", ephemeral=True)

    send_off = int((start - send_dt).total_seconds())
    close_off = int((start - close_dt).total_seconds())
    if rep and send_off >= rep * 3600:
        return await interaction.followup.send(
            f"❌ The message is posted {send_off // 60} min before the start, which is longer than "
            f"the repeat interval ({rep}h). Use a later send_time.",
            ephemeral=True,
        )

    # ---- banner (saved locally so it never expires) ----
    sid = data["next_id"]
    banner_name = None
    if banner:
        if not (banner.content_type or "").startswith("image/"):
            return await interaction.followup.send("❌ The banner must be an image or GIF.", ephemeral=True)
        ext = Path(banner.filename).suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
            ext = ".png"
        banner_name = f"banner_{sid}{ext}"
        (BANNER_DIR / banner_name).write_bytes(await banner.read())

    s = {
        "id": sid,
        "guild_id": interaction.guild_id,
        "name": name,
        "channel_id": channel.id,
        "vc_id": voice_channel.id,
        "role_id": role_to_ping.id,
        "limit": limit,
        "repeat_hours": rep,
        "send_offset": send_off,
        "close_offset": close_off,
        "next_start": to_iso(start),
        "banner": banner_name,
        "state": "waiting",       # waiting -> open -> closed -> (next occurrence / deleted)
        "message_id": None,
        "participants": [],
        "subs": [],
    }
    if rep:
        roll_forward(s, now)

    data["next_id"] = sid + 1
    schedules[str(sid)] = s
    save_data()

    st = s_start(s)
    repeat_text = "once" if not rep else f"every {rep} hour(s)"
    note = ""
    if post_at(s, st) <= now:
        note = "\n⚠️ The send time has already passed, so it will be posted within seconds."
    await interaction.followup.send(
        f"✅ **Event #{sid} scheduled** — {name}\n"
        f"• Repeats: **{repeat_text}**\n"
        f"• Next start: **{local_str(st)}**\n"
        f"• Message posts: **{local_str(post_at(s, st))}** in {channel.mention}\n"
        f"• Registration closes: **{local_str(close_at(s, st))}**\n"
        f"• Voice channel: {voice_channel.mention}"
        f"{note}",
        ephemeral=True,
    )


@bot.tree.command(name="event_list", description="Show all scheduled events", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
async def event_list(interaction: discord.Interaction):
    if not schedules:
        return await interaction.response.send_message("No events scheduled.", ephemeral=True)

    lines = []
    for s in sorted(schedules.values(), key=lambda x: x["id"]):
        rep = "once" if not s["repeat_hours"] else f"every {s['repeat_hours']}h"
        lines.append(
            f"**#{s['id']} — {s['name']}** ({rep})\n"
            f"Next start: {local_str(s_start(s))} • State: `{s['state']}`\n"
            f"<#{s['channel_id']}> • 🔊 <#{s['vc_id']}> • Limit: {s['limit']}"
        )
    embed = discord.Embed(title="📅 Scheduled events", description="\n\n".join(lines), color=0x3498DB)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="event_delete", description="Delete a scheduled event by its ID", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(event_id="The # number from /event_list")
async def event_delete(interaction: discord.Interaction, event_id: int):
    s = schedules.get(str(event_id))
    if not s:
        return await interaction.response.send_message("❌ No event with that ID.", ephemeral=True)

    if s.get("message_id"):
        ch = bot.get_channel(s["channel_id"])
        if ch:
            try:
                await ch.get_partial_message(s["message_id"]).delete()
            except discord.HTTPException:
                pass

    remove_schedule(event_id)
    await interaction.response.send_message(f"🗑️ Event #{event_id} deleted.", ephemeral=True)


# ================= EVENT ENGINE =================
def get_vc_members(s) -> set:
    vc = bot.get_channel(s["vc_id"])
    return {m.id for m in vc.members} if vc else set()


async def post_event(s) -> bool:
    channel = bot.get_channel(s["channel_id"])
    if channel is None:
        try:
            channel = await bot.fetch_channel(s["channel_id"])
        except discord.HTTPException as e:
            print(f"Event #{s['id']}: cannot find channel: {e}")
            return False

    role = channel.guild.get_role(s["role_id"])
    s["participants"], s["subs"] = [], []
    s["state"] = "open"

    file = None
    if s.get("banner"):
        path = BANNER_DIR / s["banner"]
        if path.exists():
            file = discord.File(path, filename=s["banner"])

    try:
        msg = await channel.send(
            content=role.mention if role else None,
            embed=build_embed(s),
            view=EventView(),
            file=file,
            allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False),
        )
    except discord.HTTPException as e:
        print(f"Event #{s['id']}: failed to post: {e}")
        s["state"] = "waiting"
        return False

    s["message_id"] = msg.id
    save_data()
    return True


async def edit_event_message(s, vc_members=None) -> bool:
    """Returns False only if the message was deleted."""
    if not s.get("message_id"):
        return False
    channel = bot.get_channel(s["channel_id"])
    if channel is None:
        return True
    try:
        await channel.get_partial_message(s["message_id"]).edit(
            embed=build_embed(s, vc_members),
            view=discord.utils.MISSING if s["state"] == "open" else None,   # None removes buttons
        )
    except discord.NotFound:
        return False
    except discord.HTTPException as e:
        print(f"Event #{s['id']}: failed to edit message: {e}")
    return True


async def process_schedule(s, now):
    sid = s["id"]
    start = s_start(s)
    p_at, c_at, e_at = post_at(s, start), close_at(s, start), end_at(s, start)

    # 1) waiting -> post
    if s["state"] == "waiting":
        if now >= e_at:                 # occurrence was missed completely (bot was off)
            advance(s, now)
            return
        if now < p_at:
            return
        if not await post_event(s):
            return

    finishing = s["state"] in ("open", "closed") and now >= e_at

    # 2) open -> closed
    if s["state"] == "open" and (now >= c_at or finishing):
        s["state"] = "closed"
        vc_cache.pop(sid, None)
        save_data()

    # 3) closed -> keep ✅/❌ voice status updated
    if s["state"] == "closed":
        members = get_vc_members(s)
        if finishing or vc_cache.get(sid) != members:
            vc_cache[sid] = members
            if not await edit_event_message(s, members):
                finishing = True        # message was deleted by someone

    # 4) finished -> next occurrence (or delete if one-time)
    if finishing:
        vc_cache.pop(sid, None)
        advance(s, now)


@tasks.loop(seconds=CHECK_SECONDS)
async def event_watcher():
    now = now_utc()
    for s in list(schedules.values()):
        try:
            await process_schedule(s, now)
        except Exception:
            print(f"Error while processing event #{s.get('id')}:")
            traceback.print_exc()


@event_watcher.before_loop
async def before_watcher():
    await bot.wait_until_ready()


# =====================================================================
# ======================== 🎁 BONUS SYSTEM ============================
# =====================================================================
# Admins post bonus logs in ANY channel of the server, e.g.
#
#   Informal Event | 2026-11-25 | 19:40
#   @Player1 | 500k
#   @Player2 | 10 gold
#
# The bot reads them, adds them to each player's bonus and stores every
# entry (so it can be edited / deleted / reset by admins later).
# Weekly view = Monday 00:00 -> Sunday 23:59 (Serbia time).

AMOUNT_LEAD = re.compile(r"^([+-]?\d[\d,]*(?:\.\d+)?)\s*(.*)$")      # 500k | 10 gold | +5
AMOUNT_TRAIL = re.compile(r"^(.*?\D)\s*[x×]?\s*(\d[\d,]*(?:\.\d+)?)$")  # gold 10 | $5
MENTION = re.compile(r"<@!?(\d+)>")


def is_admin(interaction: discord.Interaction) -> bool:
    return isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.manage_guild


async def deny(interaction: discord.Interaction):
    await interaction.response.send_message(
        "🔐 This is for admins only (needs **Manage Server** permission).", ephemeral=True
    )


def local_date(dt: datetime) -> str:
    return dt.astimezone(SERBIA_TZ).strftime("%d %b %Y")


def local_time(dt: datetime) -> str:
    return dt.astimezone(SERBIA_TZ).strftime("%H:%M")


def week_bounds(dt: datetime | None = None) -> tuple[datetime, datetime]:
    """Monday 00:00 -> next Monday 00:00 (Serbia time), returned in UTC."""
    local = (dt or now_utc()).astimezone(SERBIA_TZ)
    monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday.astimezone(UTC), (monday + timedelta(days=7)).astimezone(UTC)


def week_label() -> str:
    start, end = week_bounds()
    return f"{start.astimezone(SERBIA_TZ):%d %b} – {(end.astimezone(SERBIA_TZ) - timedelta(days=1)):%d %b}"


def parse_amount(text: str) -> tuple[float, str]:
    """'500k' -> (500, 'k') | '10 gold' -> (10, 'gold') | 'VIP Pass' -> (1, 'vip pass')."""
    raw = text.strip()
    m = AMOUNT_LEAD.match(raw)
    if m:
        return float(m.group(1).replace(",", "")), m.group(2).strip().lower()
    m = AMOUNT_TRAIL.match(raw)
    if m:
        return float(m.group(2).replace(",", "")), m.group(1).strip().lower()
    return 1.0, raw.lower()


def fmt_num(n: float) -> str:
    return f"{int(n):,}" if n == int(n) else f"{n:,.2f}".rstrip("0").rstrip(".")


def fmt_amount(num: float, unit: str) -> str:
    if not unit:
        return fmt_num(num)
    return f"{fmt_num(num)}{'' if len(unit) <= 2 else ' '}{unit}"


def totals(entries: list) -> dict:
    t: dict = {}
    for e in entries:
        t[e["unit"]] = t.get(e["unit"], 0) + e["num"]
    return t


def fmt_totals(t: dict) -> str:
    return " + ".join(fmt_amount(n, u) for u, n in t.items() if n != 0) or "0"


def nick(guild: discord.Guild | None, uid: int) -> str:
    """Server nickname (NOT the global profile name)."""
    m = guild.get_member(uid) if guild else None
    return discord.utils.escape_markdown(m.display_name) if m else f"Left server ({uid})"


def entries_for(uid: int | None = None, scope: str = "all") -> list:
    start, end = week_bounds()
    out = []
    for e in bonus["entries"]:
        if uid is not None and e["uid"] != uid:
            continue
        if scope == "week" and not (start <= from_iso(e["ts"]) < end):
            continue
        out.append(e)
    return out


def add_entry(uid, event, date_s, time_s, raw, ts, msg_id=None, by=None) -> dict:
    num, unit = parse_amount(raw)
    e = {
        "id": bonus["next_id"], "uid": uid, "event": event or "Event",
        "date": date_s, "time": time_s, "raw": raw.strip(),
        "num": num, "unit": unit, "ts": to_iso(ts), "msg_id": msg_id, "by": by,
    }
    bonus["next_id"] += 1
    bonus["entries"].append(e)
    return e


def entry_line(e: dict, show_id: bool = False) -> str:
    prefix = f"`#{e['id']}`" if show_id else "🎟️"
    return f"{prefix} **{e['event'][:40]}** • {e['date']} {e['time']} • 🎁 **{fmt_amount(e['num'], e['unit'])}**"


def chunk(seq: list, n: int) -> list:
    return [seq[i:i + n] for i in range(0, len(seq), n)]


# ---------- embeds ----------
def build_list_pages(guild: discord.Guild, scope: str) -> list[discord.Embed]:
    by_user: dict = {}
    for e in entries_for(scope=scope):
        by_user.setdefault(e["uid"], []).append(e)

    rows = []
    for uid, es in by_user.items():
        t = totals(es)
        rows.append((sum(t.values()), nick(guild, uid), t, len(es)))
    rows.sort(key=lambda r: (-r[0], r[1].lower()))

    title = "🎁 Bonus List — " + (f"This Week 📅 ({week_label()})" if scope == "week" else "All Time 🏆")
    if not rows:
        return [discord.Embed(title=title, description="*No bonuses recorded yet.*", color=BONUS_COLOR)]

    medals = ["🥇", "🥈", "🥉"]
    pages = []
    chunks = chunk(rows, PAGE_SIZE)
    for pi, part in enumerate(chunks):
        lines = []
        for i, (_, name, t, count) in enumerate(part):
            rank = pi * PAGE_SIZE + i
            badge = medals[rank] if rank < 3 else f"`#{rank + 1}`"
            lines.append(f"{badge} **{name}** — 🎁 **{fmt_totals(t)}** ({count} entr{'y' if count == 1 else 'ies'})")
        embed = discord.Embed(title=title, description="\n".join(lines), color=BONUS_COLOR)
        embed.set_footer(text=f"Page {pi + 1}/{len(chunks)} • {len(rows)} player(s)")
        if guild and guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        pages.append(embed)
    return pages


def build_history_pages(guild: discord.Guild, uid: int, scope: str) -> list[discord.Embed]:
    es = sorted(entries_for(uid, scope), key=lambda e: e["ts"], reverse=True)
    title = f"🧾 Bonus History — {nick(guild, uid)} ({'This Week' if scope == 'week' else 'All Time'})"
    if not es:
        return [discord.Embed(title=title, description="*No entries.*", color=BONUS_COLOR)]
    chunks = chunk(es, 8)
    pages = []
    for pi, part in enumerate(chunks):
        embed = discord.Embed(title=title, description="\n".join(entry_line(e, True) for e in part), color=BONUS_COLOR)
        embed.set_footer(text=f"Page {pi + 1}/{len(chunks)} • Total: {fmt_totals(totals(es))} • use the # with /bonus_edit or /bonus_remove")
        pages.append(embed)
    return pages


def build_my_embed(member: discord.Member) -> discord.Embed:
    wk = sorted(entries_for(member.id, "week"), key=lambda e: e["ts"], reverse=True)
    al = entries_for(member.id, "all")

    embed = discord.Embed(title=f"🎁 Your Bonus — {member.display_name}", color=BONUS_COLOR)
    embed.add_field(
        name=f"📅 This Week ({week_label()})",
        value=f"## {fmt_totals(totals(wk))}\n{len(wk)} entr{'y' if len(wk) == 1 else 'ies'}",
        inline=True,
    )
    embed.add_field(
        name="🏆 All Time",
        value=f"## {fmt_totals(totals(al))}\n{len(al)} entr{'y' if len(al) == 1 else 'ies'}",
        inline=True,
    )
    lines = [entry_line(e) for e in wk[:8]]
    if len(wk) > 8:
        lines.append(f"*…and {len(wk) - 8} more*")
    embed.add_field(
        name="🧾 This week's bonuses",
        value="\n".join(lines) or "No bonus yet this week — see you at the next event! 🚀",
        inline=False,
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text="🔄 Weekly count resets every Monday 00:00 (Serbia time)")
    return embed


def build_panel_embed(guild: discord.Guild | None) -> discord.Embed:
    embed = discord.Embed(
        title="🎁 BONUS CENTER",
        description=(
            "Track your event bonuses in real time! ✨\n\n"
            "🎁 **My Bonus** — see your bonus for this week & all time\n"
            "*(only you can see it)*\n\n"
            "🔐 **Admin lists** — full player lists *(admins only)*\n\n"
            f"📅 **Current week:** {week_label()}\n"
            "🔄 Weekly count resets every **Monday 00:00 (Serbia)**"
        ),
        color=BONUS_COLOR,
    )
    if guild and guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    elif bot.user:
        embed.set_thumbnail(url=bot.user.display_avatar.url)
    return embed


# ---------- views ----------
class PagerView(discord.ui.View):
    def __init__(self, pages: list[discord.Embed]):
        super().__init__(timeout=300)
        self.pages = pages
        self.i = 0
        self._sync()

    def _sync(self):
        self.prv.disabled = self.i == 0
        self.nxt.disabled = self.i >= len(self.pages) - 1

    @discord.ui.button(emoji="⬅️", style=discord.ButtonStyle.secondary)
    async def prv(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.i -= 1
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.i], view=self)

    @discord.ui.button(emoji="➡️", style=discord.ButtonStyle.secondary)
    async def nxt(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.i += 1
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.i], view=self)


async def send_pages(interaction: discord.Interaction, pages: list[discord.Embed], ephemeral: bool = True):
    if len(pages) == 1:
        await interaction.response.send_message(embed=pages[0], ephemeral=ephemeral)
    else:
        await interaction.response.send_message(embed=pages[0], view=PagerView(pages), ephemeral=ephemeral)


class ConfirmView(discord.ui.View):
    def __init__(self, owner_id: int, action):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.action = action

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Confirm", emoji="⚠️", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content=self.action(), embed=None, view=None)

    @discord.ui.button(label="Cancel", emoji="✖️", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Cancelled.", embed=None, view=None)


class BonusPanelView(discord.ui.View):
    """Persistent panel – buttons keep working after a restart."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="My Bonus", emoji="🎁", style=discord.ButtonStyle.success, custom_id="bonus_my")
    async def my_bonus(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(embed=build_my_embed(interaction.user), ephemeral=True)

    @discord.ui.button(label="Weekly List", emoji="🔐", style=discord.ButtonStyle.primary, custom_id="bonus_list_week")
    async def list_week(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_admin(interaction):
            return await deny(interaction)
        await send_pages(interaction, build_list_pages(interaction.guild, "week"))

    @discord.ui.button(label="All-Time List", emoji="🔐", style=discord.ButtonStyle.secondary, custom_id="bonus_list_all")
    async def list_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_admin(interaction):
            return await deny(interaction)
        await send_pages(interaction, build_list_pages(interaction.guild, "all"))


# ---------- log channel parsing ----------
def parse_event_dt(date_s: str | None, time_s: str | None) -> datetime | None:
    """Best-effort: turn the DATE / TIME from the log header into a UTC datetime."""
    if not date_s:
        return None
    d = None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y"):
        try:
            d = datetime.strptime(date_s.strip(), fmt)
            break
        except ValueError:
            continue
    if d is None:
        return None
    hh, mm = 12, 0
    if time_s and TIME_ONLY.match(time_s.strip()):
        hh, mm = map(int, time_s.strip().split(":"))
    try:
        return d.replace(hour=hh, minute=mm, tzinfo=SERBIA_TZ).astimezone(UTC)
    except ValueError:
        return None


def parse_log(content: str) -> list[tuple]:
    """Returns [(event, date, time, uid, amount), ...]."""
    event = date_s = time_s = None
    out = []
    for line in content.splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        left, right = line.split("|", 1)
        uids = MENTION.findall(left)
        if uids:                                           # person line:  @name | amount
            amount = right.strip().strip("*_~`> ")
            if amount:
                for uid in uids:
                    out.append((event, date_s, time_s, int(uid), amount))
        else:                                              # header line:  EVENT | DATE | TIME
            parts = [p.strip().strip("*_~`> ") for p in line.split("|")]
            event = parts[0] or None
            date_s = parts[1] if len(parts) > 1 and parts[1] else None
            time_s = parts[2] if len(parts) > 2 and parts[2] else None
    return out


async def ingest_log_message(message: discord.Message, notify: bool = True):
    author = message.author
    if (
        not isinstance(author, discord.Member)
        or author.bot
        or message.guild is None
        or message.guild.id != GUILD_ID
        or not author.guild_permissions.manage_guild
    ):
        return

    # edited message -> remove what it added before, then re-read it
    old = len(bonus["entries"])
    bonus["entries"] = [e for e in bonus["entries"] if e.get("msg_id") != message.id]
    changed = len(bonus["entries"]) != old

    added = []
    for event, d, t, uid, amount in parse_log(message.content):
        ts = parse_event_dt(d, t) or message.created_at
        e = add_entry(uid, event, d or local_date(ts), t or local_time(ts), amount, ts, message.id, author.id)
        added.append(e)

    if added or changed:
        save_data()

    try:
        if added:
            await message.add_reaction("✅")
        elif "|" in message.content and message.channel.id == bonus.get("logs_channel_id"):
            await message.add_reaction("⚠️")      # bad format warning only in the optional logs channel
    except discord.HTTPException:
        pass

    if added and notify:
        lines = [
            f"🎁 **{nick(message.guild, e['uid'])}** • +**{fmt_amount(e['num'], e['unit'])}** ➜ "
            f"week: **{fmt_totals(totals(entries_for(e['uid'], 'week')))}**"
            for e in added[:25]
        ]
        if len(added) > 25:
            lines.append(f"*…and {len(added) - 25} more*")
        events = {e["event"] for e in added}
        embed = discord.Embed(
            title="✅ Bonus logged" + (f" — {next(iter(events))}" if len(events) == 1 else ""),
            description="\n".join(lines),
            color=0x2ECC71,
        )
        embed.set_footer(text=f"{len(added)} entr{'y' if len(added) == 1 else 'ies'} added")
        try:
            await message.reply(embed=embed, mention_author=False)
        except discord.HTTPException:
            pass


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    c = message.content
    in_logs = message.channel.id == bonus.get("logs_channel_id")
    # any channel counts, as long as it looks like a bonus log: "@someone | amount"
    if ("|" in c and "<@" in c) or (in_logs and "|" in c):
        await ingest_log_message(message)


@bot.event
async def on_raw_message_edit(payload: discord.RawMessageUpdateEvent):
    content = (payload.data or {}).get("content") or ""
    known = any(e.get("msg_id") == payload.message_id for e in bonus["entries"])
    if not known and not ("|" in content and "<@" in content):
        return
    channel = bot.get_channel(payload.channel_id)
    if channel is None:
        return
    try:
        msg = await channel.fetch_message(payload.message_id)
    except discord.HTTPException:
        return
    await ingest_log_message(msg, notify=False)


@bot.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent):
    before = len(bonus["entries"])
    bonus["entries"] = [e for e in bonus["entries"] if e.get("msg_id") != payload.message_id]
    if len(bonus["entries"]) != before:
        save_data()


# ---------- bonus commands ----------
@bot.tree.command(name="bonus_setup", description="(Optional) Channel where the bot also warns about badly formatted logs", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(logs_channel="Optional main logs channel (logs work in ANY channel anyway)")
async def bonus_setup(interaction: discord.Interaction, logs_channel: discord.TextChannel):
    if not is_admin(interaction):
        return await deny(interaction)
    bonus["logs_channel_id"] = logs_channel.id
    save_data()
    await interaction.response.send_message(
        f"✅ Main logs channel set to {logs_channel.mention} (there the bot also warns about badly formatted logs).\n\n"
        "Bonus logs work in **any channel** of the server, like this (admins only):\n"
        "```\nInformal Event | 2026-11-25 | 19:40\n@Player1 | 500k\n@Player2 | 10 gold\n```\n"
        "• Amount can be a number, number + text (`5k`, `10 gold`) or just text (`VIP Pass` = 1).\n"
        "• Same unit adds up automatically (`5k` + `3k` = `8k`).\n"
        "• Editing or deleting a log message updates the bonuses too.",
        ephemeral=True,
    )


@bot.tree.command(name="bonus_panel", description="Post the Bonus Center panel (players click a button to see their bonus)", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(channel="Channel to post the Bonus Center in")
async def bonus_panel(interaction: discord.Interaction, channel: discord.TextChannel):
    if not is_admin(interaction):
        return await deny(interaction)
    await interaction.response.defer(ephemeral=True)
    try:
        await channel.send(embed=build_panel_embed(interaction.guild), view=BonusPanelView())
    except discord.HTTPException as e:
        return await interaction.followup.send(f"❌ Couldn't post there: {e}", ephemeral=True)
    await interaction.followup.send(f"✅ Bonus Center posted in {channel.mention}", ephemeral=True)


@bot.tree.command(name="mybonus", description="See your own bonus (only you can see it)", guild=GUILD)
async def mybonus(interaction: discord.Interaction):
    await interaction.response.send_message(embed=build_my_embed(interaction.user), ephemeral=True)


@bot.tree.command(name="bonus_list", description="Full bonus list with server nicknames (admins)", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(scope="week = current week, all = everything", public="Post it visibly in this channel")
async def bonus_list(interaction: discord.Interaction, scope: Literal["week", "all"] = "week", public: bool = False):
    if not is_admin(interaction):
        return await deny(interaction)
    await send_pages(interaction, build_list_pages(interaction.guild, scope), ephemeral=not public)


@bot.tree.command(name="bonus_history", description="Show every bonus entry of a player (with IDs)", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(member="Player", scope="week = current week, all = everything")
async def bonus_history(interaction: discord.Interaction, member: discord.Member, scope: Literal["week", "all"] = "all"):
    if not is_admin(interaction):
        return await deny(interaction)
    await send_pages(interaction, build_history_pages(interaction.guild, member.id, scope))


@bot.tree.command(name="bonus_add", description="Manually add bonus to a player", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(member="Player", amount="e.g. 500k, 10 gold, VIP Pass (use -5k to subtract)", event="Event name (optional)")
async def bonus_add(interaction: discord.Interaction, member: discord.Member, amount: str, event: str = "Manual"):
    if not is_admin(interaction):
        return await deny(interaction)
    ts = now_utc()
    e = add_entry(member.id, event, local_date(ts), local_time(ts), amount, ts, None, interaction.user.id)
    save_data()
    wk = fmt_totals(totals(entries_for(member.id, "week")))
    await interaction.response.send_message(
        f"✅ Added **{fmt_amount(e['num'], e['unit'])}** to **{member.display_name}** (entry `#{e['id']}`)\n"
        f"📅 This week: **{wk}**",
        ephemeral=True,
    )


@bot.tree.command(name="bonus_edit", description="Edit a bonus entry (get the # from /bonus_history)", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(entry_id="Entry number", amount="New amount", event="New event name (optional)")
async def bonus_edit(interaction: discord.Interaction, entry_id: int, amount: str, event: str | None = None):
    if not is_admin(interaction):
        return await deny(interaction)
    e = next((x for x in bonus["entries"] if x["id"] == entry_id), None)
    if not e:
        return await interaction.response.send_message("❌ No entry with that ID.", ephemeral=True)
    old = fmt_amount(e["num"], e["unit"])
    e["num"], e["unit"] = parse_amount(amount)
    e["raw"] = amount.strip()
    if event:
        e["event"] = event
    save_data()
    await interaction.response.send_message(
        f"✏️ Entry `#{entry_id}` ({nick(interaction.guild, e['uid'])}) changed: **{old}** ➜ **{fmt_amount(e['num'], e['unit'])}**",
        ephemeral=True,
    )


@bot.tree.command(name="bonus_remove", description="Delete a single bonus entry", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(entry_id="Entry number from /bonus_history")
async def bonus_remove(interaction: discord.Interaction, entry_id: int):
    if not is_admin(interaction):
        return await deny(interaction)
    e = next((x for x in bonus["entries"] if x["id"] == entry_id), None)
    if not e:
        return await interaction.response.send_message("❌ No entry with that ID.", ephemeral=True)
    bonus["entries"].remove(e)
    save_data()
    await interaction.response.send_message(
        f"🗑️ Entry `#{entry_id}` removed ({nick(interaction.guild, e['uid'])} • {fmt_amount(e['num'], e['unit'])}).",
        ephemeral=True,
    )


@bot.tree.command(name="bonus_reset", description="Reset bonuses (asks for confirmation, a backup file is saved)", guild=GUILD)
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(
    scope="week = only this week's entries, all = everything",
    member="Only reset this player (leave empty for everyone)",
)
async def bonus_reset(interaction: discord.Interaction, scope: Literal["week", "all"], member: discord.Member | None = None):
    if not is_admin(interaction):
        return await deny(interaction)

    uid = member.id if member else None
    start, end = week_bounds()

    def hit(e: dict) -> bool:
        if uid is not None and e["uid"] != uid:
            return False
        return scope == "all" or start <= from_iso(e["ts"]) < end

    count = sum(1 for e in bonus["entries"] if hit(e))
    if not count:
        return await interaction.response.send_message("Nothing to reset.", ephemeral=True)

    def action() -> str:
        removed = [e for e in bonus["entries"] if hit(e)]
        backup = DATA_DIR / f"bonus_backup_{now_utc():%Y%m%d_%H%M%S}.json"
        try:
            with open(backup, "w", encoding="utf-8") as f:
                json.dump(removed, f, indent=2)
        except OSError:
            pass
        bonus["entries"] = [e for e in bonus["entries"] if not hit(e)]
        save_data()
        return f"♻️ Reset done — **{len(removed)}** entr{'y' if len(removed) == 1 else 'ies'} removed. Backup: `{backup.name}`"

    who = f"**{member.display_name}**" if member else "**everyone**"
    what = "this week's" if scope == "week" else "ALL"
    await interaction.response.send_message(
        f"⚠️ Reset {what} bonus entries for {who}? That's **{count}** entr{'y' if count == 1 else 'ies'}.",
        view=ConfirmView(interaction.user.id, action),
        ephemeral=True,
    )


# ================= WEB SERVER (for Render) =================
async def start_web_server():
    """Render Web Services must listen on $PORT. UptimeRobot can ping this to keep the bot awake."""
    port = int(os.getenv("PORT", "0"))
    if not port:
        return   # running locally, no web server needed

    async def ok(request):
        return web.Response(text="Event bot is running ✅")

    app = web.Application()
    app.router.add_get("/", ok)
    app.router.add_get("/health", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    print(f"🌐 Web server listening on port {port}")


# ================= LIFECYCLE =================
@bot.event
async def setup_hook():
    await start_web_server()
    bot.add_view(EventView())                 # makes old buttons work after a restart
    bot.add_view(BonusPanelView())            # same for the Bonus Center buttons

    bot.tree.clear_commands(guild=None)       # remove stale global commands
    await bot.tree.sync()
    await bot.tree.sync(guild=GUILD)          # register commands for your server

    event_watcher.start()


@bot.event
async def on_ready():
    print(f"🤖 Logged in as {bot.user}")
    print(f"📂 Loaded {len(schedules)} saved event(s) and {len(bonus['entries'])} bonus entr(ies) from {DATA_FILE.name}")


if TOKEN == "PUT_TOKEN_HERE":
    raise SystemExit("Set your bot token first (DISCORD_TOKEN env var or TOKEN in the file).")

bot.run(TOKEN)
