from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands

# ---------------------------------------------------------------------------
# Environment and logging
# ---------------------------------------------------------------------------

TOKEN = os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN")
DATA_FILE = Path(os.getenv("DATA_FILE", "modbot_data.json"))
PORT = int(os.getenv("PORT", "10000"))
DEV_GUILD_ID = os.getenv("DEV_GUILD_ID")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("modbot")

REJOIN_DM_TEXT = (
    "You were removed from **{server}** because Rejoin Protection is enabled. "
    "Please contact a server moderator if you believe this was a mistake."
)

# ---------------------------------------------------------------------------
# Configuration / persistent storage
# ---------------------------------------------------------------------------

DEFAULT_NUKE_THRESHOLDS = {
    "ban": 3,
    "kick": 4,
    "member_prune": 2,
    "channel_create": 6,
    "channel_delete": 3,
    "channel_update": 8,
    "overwrite_create": 8,
    "overwrite_update": 5,
    "overwrite_delete": 8,
    "role_create": 6,
    "role_delete": 3,
    "role_update": 8,
    "member_role_update": 6,
    "webhook_create": 3,
    "webhook_update": 5,
    "webhook_delete": 3,
    "bot_add": 2,
    "guild_update": 3,
    "emoji_create": 5,
    "emoji_delete": 3,
    "sticker_create": 5,
    "sticker_delete": 3,
    "integration_create": 3,
    "integration_update": 5,
    "integration_delete": 3,
}


def default_config() -> dict[str, Any]:
    return {
        "server_active": False,
        "log_channel": 0,
        "warnings": {},
        "staff_bypass": True,
        "antispam": False,
        "spam_window": 7,
        "spam_threshold": 6,
        "spam_duplicate_threshold": 3,
        "spam_timeout_minutes": 1,
        "anti_invite": False,
        "anti_links": False,
        "anti_image": False,
        "anti_media_spam": False,
        "media_window": 8,
        "media_threshold": 4,
        "media_timeout_minutes": 1,
        "anti_msgline": False,
        "msgline_limit": 0,
        "msgline_timeout_minutes": 0,
        "anti_emoji": False,
        "emoji_limit": 0,
        "emoji_timeout_minutes": 0,
        "rejoin_protection": False,
        "rejoin_action": "ban",
        "left_members": {},
        "antinuke": False,
        "nuke_window": 10,
        "nuke_total_threshold": 8,
        "nuke_thresholds": copy.deepcopy(DEFAULT_NUKE_THRESHOLDS),
        "nuke_action": "ban",
        "nuke_timeout_minutes": 60,
        "protected_users": [],
        "protected_roles": [],
        "anti_raid": False,
        "raid_window": 10,
        "raid_threshold": 8,
        "raid_mode_minutes": 15,
        "raid_action": "alert",
        "raid_new_account_days": 7,
        "raid_timeout_minutes": 10,
    }


def load_data() -> dict[str, Any]:
    if not DATA_FILE.exists():
        return {"guilds": {}}
    try:
        with DATA_FILE.open("r", encoding="utf-8") as file:
            loaded = json.load(file)
        if not isinstance(loaded, dict):
            raise ValueError("Root data must be a JSON object")
        if not isinstance(loaded.get("guilds"), dict):
            loaded["guilds"] = {}
        return loaded
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        log.exception("Could not read %s; starting with empty configuration: %s", DATA_FILE, exc)
        return {"guilds": {}}


data = load_data()


def save_data() -> None:
    """Atomically save configuration so a partial write cannot corrupt the main file."""
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = DATA_FILE.with_suffix(DATA_FILE.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(data, file, indent=2, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, DATA_FILE)


def get_config(guild_id: int) -> dict[str, Any]:
    guilds = data.setdefault("guilds", {})
    key = str(guild_id)
    if key not in guilds or not isinstance(guilds[key], dict):
        guilds[key] = default_config()
        save_data()
    cfg = guilds[key]
    changed = False
    for name, value in default_config().items():
        if name not in cfg:
            cfg[name] = copy.deepcopy(value)
            changed = True
    if not isinstance(cfg.get("nuke_thresholds"), dict):
        cfg["nuke_thresholds"] = copy.deepcopy(DEFAULT_NUKE_THRESHOLDS)
        changed = True
    else:
        for name, value in DEFAULT_NUKE_THRESHOLDS.items():
            if name not in cfg["nuke_thresholds"]:
                cfg["nuke_thresholds"][name] = value
                changed = True
    if not isinstance(cfg.get("left_members"), dict):
        cfg["left_members"] = {}
        changed = True
    if not isinstance(cfg.get("warnings"), dict):
        cfg["warnings"] = {}
        changed = True
    # Migrate the previous script's one-DM flag so old records do not send a duplicate DM.
    for record in cfg.get("left_members", {}).values():
        if isinstance(record, dict) and "dm_attempted" not in record:
            record["dm_attempted"] = bool(record.get("rejoin_dm_sent", False))
            changed = True
    if changed:
        save_data()
    return cfg


# ---------------------------------------------------------------------------
# Runtime caches
# ---------------------------------------------------------------------------

spam_cache: Dict[Tuple[int, int], Deque[Tuple[float, str]]] = defaultdict(lambda: deque(maxlen=100))
media_cache: Dict[Tuple[int, int, int], Deque[float]] = defaultdict(lambda: deque(maxlen=100))
raid_cache: Dict[int, Deque[Tuple[float, int]]] = defaultdict(lambda: deque(maxlen=250))
raid_active_until: Dict[int, float] = {}
nuke_cache: Dict[Tuple[int, int, str], Deque[float]] = defaultdict(lambda: deque(maxlen=100))
nuke_total_cache: Dict[Tuple[int, int], Deque[float]] = defaultdict(lambda: deque(maxlen=200))
nuke_cooldowns: Dict[Tuple[int, int, str], float] = {}
seen_audit_ids: set[int] = set()
seen_audit_order: Deque[int] = deque(maxlen=5000)
rejoin_locks: Dict[Tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)

CUSTOM_EMOJI_RE = re.compile(r"<a?:[A-Za-z0-9_]+:\d+>")
INVITE_RE = re.compile(r"(?:discord\.gg/|discord(?:app)?\.com/invite/)", re.IGNORECASE)
LINK_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif", ".tif", ".tiff")

NUKE_ACTION_NAMES = tuple(DEFAULT_NUKE_THRESHOLDS.keys())


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_on_off(value: str) -> Optional[bool]:
    normalized = value.strip().lower()
    if normalized in {"on", "true", "enable", "yes", "1"}:
        return True
    if normalized in {"off", "false", "disable", "no", "0"}:
        return False
    return None


def count_lines(content: str) -> int:
    return len(content.splitlines()) if content.strip() else 0


def count_emojis(content: str) -> int:
    """Count custom emoji and common Unicode emoji code points/sequences."""
    if not content:
        return 0
    custom = CUSTOM_EMOJI_RE.findall(content)
    remainder = CUSTOM_EMOJI_RE.sub("", content)
    count = len(custom)
    i = 0
    while i < len(remainder):
        point = ord(remainder[i])
        emoji_start = (
            0x1F1E6 <= point <= 0x1F1FF
            or 0x1F300 <= point <= 0x1FAFF
            or 0x2600 <= point <= 0x27BF
        )
        if not emoji_start:
            i += 1
            continue
        count += 1
        i += 1
        # Consume variation selectors, skin tones, ZWJ sequences and regional pairs.
        while i < len(remainder):
            next_point = ord(remainder[i])
            if (
                next_point == 0x200D
                or 0xFE00 <= next_point <= 0xFE0F
                or 0x1F3FB <= next_point <= 0x1F3FF
                or 0xE0020 <= next_point <= 0xE007F
            ):
                i += 1
                if next_point == 0x200D and i < len(remainder):
                    i += 1
                continue
            if 0x1F1E6 <= point <= 0x1F1FF and 0x1F1E6 <= next_point <= 0x1F1FF:
                i += 1
            break
    return count


def normalize_message(content: str) -> str:
    return " ".join(content.casefold().split())[:500]


def is_image_attachment(attachment: discord.Attachment) -> bool:
    content_type = (attachment.content_type or "").lower()
    filename = attachment.filename.lower()
    return content_type.startswith("image/") or filename.endswith(IMAGE_EXTENSIONS)


def member_is_staff(member: discord.Member) -> bool:
    perms = member.guild_permissions
    return perms.administrator or perms.manage_messages


def bot_member(guild: discord.Guild) -> Optional[discord.Member]:
    return guild.me


def member_is_higher_than_bot(member: discord.Member) -> bool:
    me = bot_member(member.guild)
    return me is None or member.id == member.guild.owner_id or member.top_role >= me.top_role


def format_member(member: discord.abc.User) -> str:
    return f"{member} (`{member.id}`)"


def short_reason(reason: str, limit: int = 450) -> str:
    cleaned = " ".join((reason or "No reason supplied").split())
    return cleaned[:limit]


async def send_log(
    guild: discord.Guild,
    title: str,
    description: str,
    *,
    color: discord.Color = discord.Color.blurple(),
) -> None:
    cfg = get_config(guild.id)
    channel_id = int(cfg.get("log_channel", 0) or 0)
    if not channel_id:
        return
    channel = guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        return
    me = bot_member(guild)
    if me is None:
        return
    permissions = channel.permissions_for(me)
    if not permissions.view_channel or not permissions.send_messages or not permissions.embed_links:
        return
    embed = discord.Embed(
        title=title[:256],
        description=description[:4000],
        color=color,
        timestamp=utc_now(),
    )
    try:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        log.exception("Could not send log to guild %s channel %s", guild.id, channel_id)


async def warn_if_bot_cannot(guild: discord.Guild, permission_name: str) -> bool:
    me = bot_member(guild)
    if me is None or not getattr(me.guild_permissions, permission_name, False):
        await send_log(
            guild,
            "⚠️ Missing Bot Permission",
            f"The bot needs `{permission_name}` for this feature to work correctly.",
            color=discord.Color.orange(),
        )
        return False
    return True


async def is_protected_actor(guild: discord.Guild, user_id: int, cfg: Optional[dict[str, Any]] = None) -> bool:
    cfg = cfg or get_config(guild.id)
    if user_id == guild.owner_id or (bot.user and user_id == bot.user.id):
        return True
    if user_id in {int(uid) for uid in cfg.get("protected_users", []) if str(uid).isdigit()}:
        return True
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return False
    protected_roles = {int(rid) for rid in cfg.get("protected_roles", []) if str(rid).isdigit()}
    return any(role.id in protected_roles for role in member.roles)


async def timeout_member(
    member: discord.Member,
    minutes: int,
    *,
    reason: str,
) -> bool:
    if minutes <= 0:
        return False
    me = bot_member(member.guild)
    if me is None or not me.guild_permissions.moderate_members:
        return False
    if member_is_higher_than_bot(member):
        return False
    try:
        await member.timeout(timedelta(minutes=minutes), reason=reason[:500])
        return True
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Failed to timeout member %s in guild %s", member.id, member.guild.id)
        return False


async def apply_message_violation(
    message: discord.Message,
    *,
    title: str,
    reason: str,
    timeout_minutes: int = 0,
) -> None:
    try:
        await message.delete()
    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
        log.debug("Could not delete offending message %s", message.id, exc_info=True)
    timed_out = False
    if timeout_minutes > 0 and isinstance(message.author, discord.Member):
        timed_out = await timeout_member(
            message.author,
            timeout_minutes,
            reason=f"AutoMod: {reason}",
        )
    action_text = "Message deleted"
    if timed_out:
        action_text += f"; member timed out for {timeout_minutes} minute(s)"
    await send_log(
        message.guild,
        title,
        f"Member: {format_member(message.author)}\nChannel: {message.channel.mention}\nReason: {reason}\nAction: {action_text}",
        color=discord.Color.red(),
    )


# ---------------------------------------------------------------------------
# Anti-Nuke: Discord audit-log gateway event
# ---------------------------------------------------------------------------

async def neutralize_nuke_actor(guild: discord.Guild, actor_id: int, reason: str) -> str:
    cfg = get_config(guild.id)
    if await is_protected_actor(guild, actor_id, cfg):
        return "Protected actor; no punishment applied"

    actor = guild.get_member(actor_id)
    if actor is None:
        try:
            actor = await guild.fetch_member(actor_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return "Actor is no longer in the server or could not be fetched"

    me = bot_member(guild)
    if me is None or member_is_higher_than_bot(actor):
        return "Could not punish: actor is above/equal to the bot or is the server owner"

    action = str(cfg.get("nuke_action", "ban")).lower()
    try:
        if action == "timeout":
            minutes = max(1, min(10080, int(cfg.get("nuke_timeout_minutes", 60))))
            if not me.guild_permissions.moderate_members:
                return "Could not punish: bot is missing Moderate Members"
            await actor.timeout(timedelta(minutes=minutes), reason=f"Anti-Nuke: {reason}"[:500])
            return f"Actor timed out for {minutes} minute(s)"

        if not me.guild_permissions.ban_members:
            return "Could not punish: bot is missing Ban Members"
        await guild.ban(actor, reason=f"Anti-Nuke: {reason}"[:500], delete_message_seconds=0)
        return "Actor banned"
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Anti-Nuke could not punish actor %s in guild %s", actor_id, guild.id)
        return "Discord rejected the punishment; check permissions and role hierarchy"


async def record_nuke_action(guild: discord.Guild, actor_id: int, action_name: str) -> None:
    cfg = get_config(guild.id)
    if not cfg.get("server_active") or not cfg.get("antinuke"):
        return
    if await is_protected_actor(guild, actor_id, cfg):
        return

    threshold = int(cfg.get("nuke_thresholds", {}).get(action_name, 0) or 0)
    if threshold <= 0:
        return

    key = (guild.id, actor_id, action_name)
    now = time.monotonic()
    total_key = (guild.id, actor_id)
    cooldown_until = max(
        nuke_cooldowns.get(key, 0.0),
        nuke_cooldowns.get((guild.id, actor_id, "__total__"), 0.0),
    )
    if now < cooldown_until:
        return

    history = nuke_cache[key]
    total_history = nuke_total_cache[total_key]
    window = max(3, min(120, int(cfg.get("nuke_window", 10))))
    while history and now - history[0] > window:
        history.popleft()
    while total_history and now - total_history[0] > window:
        total_history.popleft()
    history.append(now)
    total_history.append(now)

    total_threshold = max(2, int(cfg.get("nuke_total_threshold", 8)))
    action_triggered = len(history) >= threshold
    total_triggered = len(total_history) >= total_threshold
    if not action_triggered and not total_triggered:
        return

    history.clear()
    total_history.clear()
    nuke_cooldowns[key] = now + max(30, window * 6)
    nuke_cooldowns[(guild.id, actor_id, "__total__")] = now + max(30, window * 6)
    if action_triggered:
        trigger_reason = f"{action_name}: {threshold} actions within {window}s"
        threshold_text = f"`{threshold}` `{action_name}` actions in `{window}s`"
    else:
        trigger_reason = f"{total_threshold} total destructive actions within {window}s"
        threshold_text = f"`{total_threshold}` total destructive actions in `{window}s`"
    outcome = await neutralize_nuke_actor(guild, actor_id, trigger_reason)
    await send_log(
        guild,
        "🚨 Anti-Nuke Triggered",
        f"Actor ID: `{actor_id}`\nAction type: `{action_name}`\nThreshold: {threshold_text}\nResult: {outcome}",
        color=discord.Color.dark_red(),
    )


# ---------------------------------------------------------------------------
# Discord bot class and lifecycle
# ---------------------------------------------------------------------------

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.moderation = True       # Required for on_audit_log_entry_create.
intents.webhooks = True
intents.emojis_and_stickers = True
intents.integrations = True


class ModBot(commands.Bot):
    async def setup_hook(self) -> None:
        # Set DEV_GUILD_ID in a test environment for instant command updates.
        # Without it, commands are globally registered.
        if DEV_GUILD_ID and DEV_GUILD_ID.isdigit():
            guild_object = discord.Object(id=int(DEV_GUILD_ID))
            self.tree.copy_global_to(guild=guild_object)
            await self.tree.sync(guild=guild_object)
            log.info("Slash commands synced to development guild %s", DEV_GUILD_ID)
        else:
            await self.tree.sync()
            log.info("Global slash commands synced")


bot = ModBot(
    command_prefix="!",
    intents=intents,
    case_insensitive=True,
    allowed_mentions=discord.AllowedMentions.none(),
)


def cleanup_stale_rejoin_records() -> None:
    """Drop old leave records after seven days, matching the original bot's policy."""
    now = utc_now()
    changed = False
    for guild_data in data.get("guilds", {}).values():
        if not isinstance(guild_data, dict):
            continue
        records = guild_data.get("left_members", {})
        if not isinstance(records, dict):
            continue
        for user_id, record in list(records.items()):
            if not isinstance(record, dict):
                records.pop(user_id, None)
                changed = True
                continue
            raw = record.get("left_at") or record.get("last_attempt_at")
            if not raw:
                continue
            try:
                try:
                    left_at = datetime.fromisoformat(raw)
                except ValueError:
                    left_at = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
                if left_at.tzinfo is None:
                    left_at = left_at.replace(tzinfo=timezone.utc)
                if now - left_at > timedelta(days=7):
                    records.pop(user_id, None)
                    changed = True
            except (TypeError, ValueError):
                continue
    if changed:
        save_data()


@bot.event
async def on_ready() -> None:
    cleanup_stale_rejoin_records()
    log.info("Logged in as %s (%s) | discord.py %s", bot.user, bot.user.id if bot.user else "?", discord.__version__)
    for guild in bot.guilds:
        me = bot_member(guild)
        if me is None:
            continue
        if not me.guild_permissions.view_audit_log:
            log.warning("Guild %s (%s): bot is missing View Audit Log", guild.name, guild.id)
        if not me.guild_permissions.ban_members:
            log.warning("Guild %s (%s): bot is missing Ban Members", guild.name, guild.id)
        if not me.guild_permissions.manage_messages:
            log.warning("Guild %s (%s): bot is missing Manage Messages", guild.name, guild.id)


@bot.event
async def on_guild_join(guild: discord.Guild) -> None:
    get_config(guild.id)
    save_data()
    log.info("Joined guild %s (%s)", guild.name, guild.id)


@bot.event
async def on_guild_remove(guild: discord.Guild) -> None:
    log.info("Removed from guild %s (%s); configuration retained", guild.name, guild.id)


# ---------------------------------------------------------------------------
# Anti-Raid and Rejoin Protection
# ---------------------------------------------------------------------------

async def quarantine_raid_member(member: discord.Member, cfg: dict[str, Any], reason: str) -> None:
    age_days = max(0, int(cfg.get("raid_new_account_days", 7)))
    account_age = utc_now() - member.created_at
    if account_age > timedelta(days=age_days):
        return
    if await is_protected_actor(member.guild, member.id, cfg):
        return
    minutes = max(1, min(10080, int(cfg.get("raid_timeout_minutes", 10))))
    success = await timeout_member(
        member,
        minutes,
        reason=f"Anti-Raid: {reason}; account age {account_age.days} day(s)",
    )
    await send_log(
        member.guild,
        "🛡️ Anti-Raid Quarantine",
        f"Member: {format_member(member)}\nAccount age: {account_age.days} day(s)\nResult: {'Timed out' if success else 'Could not timeout; check bot permissions/role hierarchy'}",
        color=discord.Color.orange(),
    )


async def process_raid_join(member: discord.Member) -> None:
    guild = member.guild
    cfg = get_config(guild.id)
    if not cfg.get("server_active") or not cfg.get("anti_raid"):
        return

    now = time.monotonic()
    history = raid_cache[guild.id]
    history.append((now, member.id))
    window = max(3, min(120, int(cfg.get("raid_window", 10))))
    while history and now - history[0][0] > window:
        history.popleft()

    threshold = max(2, int(cfg.get("raid_threshold", 8)))
    until = raid_active_until.get(guild.id, 0.0)
    active = now < until

    if len(history) >= threshold and not active:
        duration = max(1, min(240, int(cfg.get("raid_mode_minutes", 15))))
        raid_active_until[guild.id] = now + duration * 60
        active = True
        await send_log(
            guild,
            "🚨 Raid Burst Detected",
            f"{len(history)} members joined within {window} seconds.\nRaid response window: {duration} minute(s).\nMode: `{cfg.get('raid_action', 'alert')}`",
            color=discord.Color.red(),
        )

        if cfg.get("raid_action") == "quarantine":
            # Quarantine only recently-created accounts from this join burst.
            for _, user_id in list(history):
                joined_member = guild.get_member(user_id)
                if joined_member is not None:
                    await quarantine_raid_member(joined_member, cfg, "join burst")
            return

    # If a burst has already been detected, apply the configured action to
    # subsequent new accounts until the temporary raid window expires.
    if active and cfg.get("raid_action") == "quarantine":
        await quarantine_raid_member(member, cfg, "active raid window")


async def recent_removal_was_moderator_action(guild: discord.Guild, user_id: int) -> Optional[bool]:
    """Return True for kick/ban, False for a likely voluntary leave, None if unknown."""
    me = bot_member(guild)
    if me is None or not me.guild_permissions.view_audit_log:
        return None
    cutoff = utc_now() - timedelta(seconds=10)
    for action in (discord.AuditLogAction.kick, discord.AuditLogAction.ban):
        try:
            async for entry in guild.audit_logs(limit=8, action=action):
                created = entry.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                target_id = getattr(entry.target, "id", None)
                if target_id == user_id and created >= cutoff:
                    return True
        except (discord.Forbidden, discord.HTTPException):
            return None
    return False


@bot.event
async def on_member_remove(member: discord.Member) -> None:
    if member.bot:
        return
    cfg = get_config(member.guild.id)
    if not cfg.get("server_active") or not cfg.get("rejoin_protection"):
        return

    await asyncio.sleep(1.0)  # Give Discord a moment to publish a kick/ban audit entry.
    moderator_action = await recent_removal_was_moderator_action(member.guild, member.id)
    if moderator_action is None:
        await send_log(
            member.guild,
            "⚠️ Rejoin Protection Not Recorded",
            "The bot needs **View Audit Log** to distinguish a voluntary leave from a moderator kick/ban. No rejoin record was created to avoid a false punishment.",
            color=discord.Color.orange(),
        )
        return
    if moderator_action:
        return

    cfg.setdefault("left_members", {})[str(member.id)] = {
        "username": str(member),
        "left_at": utc_now().isoformat(),
        "dm_attempted": False,
    }
    save_data()
    await send_log(
        member.guild,
        "↩️ Member Left",
        f"Member: {format_member(member)}\nRejoin Protection is enabled; a later rejoin will trigger `{cfg.get('rejoin_action', 'ban')}`.",
        color=discord.Color.orange(),
    )


@bot.event
async def on_member_join(member: discord.Member) -> None:
    cfg = get_config(member.guild.id)
    if not cfg.get("server_active"):
        return

    await process_raid_join(member)

    if not cfg.get("rejoin_protection"):
        return

    record = cfg.setdefault("left_members", {}).get(str(member.id))
    if not record:
        return

    lock_key = (member.guild.id, member.id)
    async with rejoin_locks[lock_key]:
        # The record may have been cleared while waiting for the lock.
        record = cfg.setdefault("left_members", {}).get(str(member.id))
        if not record:
            return

        # Persist before sending: one DM attempt only, even if Discord rejects it.
        if not record.get("dm_attempted"):
            record["dm_attempted"] = True
            record["last_attempt_at"] = utc_now().isoformat()
            save_data()
            try:
                embed = discord.Embed(
                    title="⛔ Rejoin Protection",
                    description=REJOIN_DM_TEXT.format(server=member.guild.name),
                    color=discord.Color.red(),
                )
                await member.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException):
                log.info("Could not DM rejoining member %s in guild %s", member.id, member.guild.id)

        action = str(cfg.get("rejoin_action", "ban")).lower()
        me = bot_member(member.guild)
        if me is None or member_is_higher_than_bot(member):
            result = "Could not enforce: bot role is not high enough"
        elif action == "timeout":
            minutes = 60
            success = await timeout_member(member, minutes, reason="Rejoin Protection")
            result = f"Timed out for {minutes} minute(s)" if success else "Timeout failed; check Moderate Members permission"
        elif action == "kick":
            if not me.guild_permissions.kick_members:
                result = "Could not enforce: bot is missing Kick Members"
            else:
                try:
                    await member.kick(reason="Rejoin Protection")
                    result = "Member kicked"
                except (discord.Forbidden, discord.HTTPException):
                    result = "Kick failed; check permissions and role hierarchy"
        else:
            if not me.guild_permissions.ban_members:
                result = "Could not enforce: bot is missing Ban Members"
            else:
                try:
                    await member.guild.ban(member, reason="Rejoin Protection", delete_message_seconds=0)
                    result = "Member banned"
                except (discord.Forbidden, discord.HTTPException):
                    result = "Ban failed; check permissions and role hierarchy"

        await send_log(
            member.guild,
            "⛔ Rejoin Protection Triggered",
            f"Member: {format_member(member)}\nConfigured action: `{action}`\nResult: {result}",
            color=discord.Color.red(),
        )


# ---------------------------------------------------------------------------
# Audit-log event dispatcher for Anti-Nuke
# ---------------------------------------------------------------------------

@bot.event
async def on_audit_log_entry_create(entry: discord.AuditLogEntry) -> None:
    guild = entry.guild
    if guild is None:
        return

    if entry.id in seen_audit_ids:
        return
    seen_audit_ids.add(entry.id)
    seen_audit_order.append(entry.id)
    if len(seen_audit_order) == seen_audit_order.maxlen:
        # Rebuild the set occasionally so the bounded deque stays bounded too.
        seen_audit_ids.clear()
        seen_audit_ids.update(seen_audit_order)

    action_name = getattr(entry.action, "name", str(entry.action).split(".")[-1]).lower()
    target_id = getattr(entry.target, "id", None)

    # A moderator kick/ban must not be mistaken for a voluntary departure.
    if action_name in {"kick", "ban"} and target_id is not None:
        # Rejoin Protection's own bot-issued ban/kick must not erase the record.
        actor_is_bot = bool(bot.user and entry.user_id == bot.user.id)
        cfg = get_config(guild.id)
        if not actor_is_bot and str(target_id) in cfg.get("left_members", {}):
            cfg["left_members"].pop(str(target_id), None)
            save_data()

    if action_name not in DEFAULT_NUKE_THRESHOLDS:
        return
    actor_id = entry.user_id
    if actor_id is None:
        return

    await record_nuke_action(guild, int(actor_id), action_name)


# ---------------------------------------------------------------------------
# Auto moderation message listener
# ---------------------------------------------------------------------------

@bot.listen("on_message")
async def automod_message_listener(message: discord.Message) -> None:
    if message.guild is None or message.author.bot or message.webhook_id:
        return
    if not isinstance(message.author, discord.Member):
        return

    cfg = get_config(message.guild.id)
    if not cfg.get("server_active"):
        return
    if cfg.get("staff_bypass", True) and member_is_staff(message.author):
        return

    content = message.content or ""
    member = message.author

    if cfg.get("anti_msgline"):
        limit = int(cfg.get("msgline_limit", 0) or 0)
        lines = count_lines(content)
        if limit > 0 and lines > limit:
            await apply_message_violation(
                message,
                title="📝 Message Line Limit",
                reason=f"{lines} lines exceeded the configured limit of {limit}",
                timeout_minutes=int(cfg.get("msgline_timeout_minutes", 0) or 0),
            )
            return

    if cfg.get("anti_emoji"):
        limit = int(cfg.get("emoji_limit", 0) or 0)
        emoji_total = count_emojis(content)
        if limit > 0 and emoji_total > limit:
            await apply_message_violation(
                message,
                title="😀 Emoji Spam",
                reason=f"{emoji_total} emojis exceeded the configured limit of {limit}",
                timeout_minutes=int(cfg.get("emoji_timeout_minutes", 0) or 0),
            )
            return

    if cfg.get("anti_invite") and INVITE_RE.search(content):
        await apply_message_violation(
            message,
            title="🔗 Discord Invite Blocked",
            reason="Discord invite links are not allowed",
        )
        return

    if cfg.get("anti_links") and LINK_RE.search(content):
        await apply_message_violation(
            message,
            title="🔗 Link Blocked",
            reason="External links are not allowed",
        )
        return

    if cfg.get("anti_image"):
        contains_image = any(is_image_attachment(item) for item in message.attachments) or bool(message.stickers)
        if contains_image:
            await apply_message_violation(
                message,
                title="🖼️ Image Blocked",
                reason="Image attachments and stickers are disabled in this server",
            )
            return

    if cfg.get("anti_media_spam"):
        media_count = len(message.attachments) + len(message.stickers)
        if media_count:
            key = (message.guild.id, message.channel.id, member.id)
            history = media_cache[key]
            now = time.monotonic()
            history.append(now)
            window = max(1, min(60, int(cfg.get("media_window", 8))))
            while history and now - history[0] > window:
                history.popleft()
            threshold = max(2, int(cfg.get("media_threshold", 4)))
            if len(history) >= threshold:
                history.clear()
                await apply_message_violation(
                    message,
                    title="📎 Media Spam",
                    reason=f"Too many media messages within {window} seconds",
                    timeout_minutes=int(cfg.get("media_timeout_minutes", 1) or 0),
                )
                return

    if cfg.get("antispam"):
        key = (message.guild.id, member.id)
        history = spam_cache[key]
        now = time.monotonic()
        normalized = normalize_message(content)
        window = max(1, min(60, int(cfg.get("spam_window", 7))))
        while history and now - history[0][0] > window:
            history.popleft()
        history.append((now, normalized))

        threshold = max(2, int(cfg.get("spam_threshold", 6)))
        duplicate_threshold = max(2, int(cfg.get("spam_duplicate_threshold", 3)))
        duplicate_count = sum(1 for _, previous in history if normalized and previous == normalized)
        if len(history) >= threshold or duplicate_count >= duplicate_threshold:
            history.clear()
            await apply_message_violation(
                message,
                title="🚫 Anti-Spam Triggered",
                reason=(
                    f"Message rate exceeded {threshold} messages in {window}s"
                    if duplicate_count < duplicate_threshold
                    else f"Repeated the same message {duplicate_count} times in {window}s"
                ),
                timeout_minutes=int(cfg.get("spam_timeout_minutes", 1) or 0),
            )
            return


# ---------------------------------------------------------------------------
# Slash command helpers
# ---------------------------------------------------------------------------


def guild_only_manage_guild():
    return [app_commands.guild_only(), app_commands.checks.has_permissions(manage_guild=True)]


def ensure_interaction_guild(interaction: discord.Interaction) -> discord.Guild:
    if interaction.guild is None:
        raise app_commands.NoPrivateMessage()
    return interaction.guild


async def ensure_target_manageable(
    interaction: discord.Interaction,
    target: discord.Member,
    permission: str,
) -> Optional[str]:
    guild = ensure_interaction_guild(interaction)
    if target.id == guild.owner_id:
        return "The server owner cannot be targeted by this command."
    if target.id == interaction.user.id:
        return "You cannot target yourself with this command."
    invoker = interaction.user
    if isinstance(invoker, discord.Member) and invoker.id != guild.owner_id and target.top_role >= invoker.top_role:
        return "Your highest role must be above the target's highest role."
    me = bot_member(guild)
    if me is None or not getattr(me.guild_permissions, permission, False):
        return f"The bot is missing the `{permission}` permission."
    if member_is_higher_than_bot(target):
        return "The bot's highest role must be above the target's highest role."
    return None


async def send_command_error(interaction: discord.Interaction, message: str) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        log.debug("Could not return slash-command error", exc_info=True)


# ---------------------------------------------------------------------------
# Configuration commands
# ---------------------------------------------------------------------------

@bot.tree.command(name="config", description="Show this server's moderation configuration")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def config_command(interaction: discord.Interaction) -> None:
    guild = ensure_interaction_guild(interaction)
    cfg = get_config(guild.id)
    embed = discord.Embed(title=f"⚙️ Moderation Config — {guild.name}", color=discord.Color.blurple())
    embed.add_field(name="Server", value="🟢 ACTIVE" if cfg.get("server_active") else "🔴 INACTIVE", inline=True)
    embed.add_field(name="Anti-Spam", value=f"{'ON' if cfg.get('antispam') else 'OFF'} · {cfg.get('spam_threshold')}/{cfg.get('spam_window')}s · dup {cfg.get('spam_duplicate_threshold')}", inline=True)
    embed.add_field(
        name="Anti-Nuke",
        value=(
            f"{'ON' if cfg.get('antinuke') else 'OFF'} · {cfg.get('nuke_action')}\n"
            f"Combined: {cfg.get('nuke_total_threshold')}/{cfg.get('nuke_window')}s"
        ),
        inline=True,
    )
    embed.add_field(name="Anti-Raid", value=f"{'ON' if cfg.get('anti_raid') else 'OFF'} · {cfg.get('raid_action')}", inline=True)
    embed.add_field(name="Rejoin", value=f"{'ON' if cfg.get('rejoin_protection') else 'OFF'} · {cfg.get('rejoin_action')} · records {len(cfg.get('left_members', {}))}", inline=True)
    embed.add_field(name="Filters", value=(
        f"Invites: {'ON' if cfg.get('anti_invite') else 'OFF'}\n"
        f"Links: {'ON' if cfg.get('anti_links') else 'OFF'}\n"
        f"Images: {'ON' if cfg.get('anti_image') else 'OFF'}\n"
        f"Media spam: {'ON' if cfg.get('anti_media_spam') else 'OFF'}\n"
        f"MsgLine: {'ON' if cfg.get('anti_msgline') else 'OFF'}\n"
        f"Emoji: {'ON' if cfg.get('anti_emoji') else 'OFF'}"
    ), inline=False)
    log_channel = guild.get_channel(int(cfg.get("log_channel", 0) or 0))
    embed.add_field(name="Log Channel", value=log_channel.mention if log_channel else "Not configured", inline=True)
    embed.add_field(name="Protected", value=f"Users: {len(cfg.get('protected_users', []))} · Roles: {len(cfg.get('protected_roles', []))}", inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="activate-server", description="Activate this bot's protection for this server")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def activate_server(interaction: discord.Interaction, server_id: str) -> None:
    guild = ensure_interaction_guild(interaction)
    try:
        requested_id = int(server_id.strip())
    except ValueError:
        await interaction.response.send_message("❌ Enter a numeric server ID.", ephemeral=True)
        return
    if requested_id != guild.id:
        await interaction.response.send_message("❌ The ID must match this server.", ephemeral=True)
        return
    get_config(guild.id)["server_active"] = True
    save_data()
    await interaction.response.send_message(f"✅ Protection activated for **{guild.name}** only.", ephemeral=True)


@bot.tree.command(name="set-log-channel", description="Choose the channel for moderation and security logs")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def set_log_channel(interaction: discord.Interaction, channel: discord.TextChannel) -> None:
    guild = ensure_interaction_guild(interaction)
    me = bot_member(guild)
    if me is None:
        await interaction.response.send_message("❌ Bot member is not available yet.", ephemeral=True)
        return
    perms = channel.permissions_for(me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        await interaction.response.send_message(
            "❌ The bot needs View Channel, Send Messages and Embed Links in that channel.",
            ephemeral=True,
        )
        return
    get_config(guild.id)["log_channel"] = channel.id
    save_data()
    await interaction.response.send_message(f"✅ Log channel set to {channel.mention}.", ephemeral=True)


FEATURE_CHOICES = [
    app_commands.Choice(name="anti-spam", value="antispam"),
    app_commands.Choice(name="anti-msgline", value="anti_msgline"),
    app_commands.Choice(name="anti-emoji", value="anti_emoji"),
    app_commands.Choice(name="anti-invite", value="anti_invite"),
    app_commands.Choice(name="anti-links", value="anti_links"),
    app_commands.Choice(name="anti-image", value="anti_image"),
    app_commands.Choice(name="anti-media-spam", value="anti_media_spam"),
    app_commands.Choice(name="anti-nuke", value="antinuke"),
    app_commands.Choice(name="anti-raid", value="anti_raid"),
    app_commands.Choice(name="rejoin-protection", value="rejoin_protection"),
]


@bot.tree.command(name="automod", description="Enable or disable a moderation feature")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(feature=FEATURE_CHOICES)
@app_commands.describe(feature="The feature to change", state="on or off")
async def automod_command(
    interaction: discord.Interaction,
    feature: app_commands.Choice[str],
    state: str,
) -> None:
    guild = ensure_interaction_guild(interaction)
    enabled = parse_on_off(state)
    if enabled is None:
        await interaction.response.send_message("❌ State must be `on` or `off`.", ephemeral=True)
        return
    cfg = get_config(guild.id)
    cfg[feature.value] = enabled
    save_data()
    warning = ""
    if enabled and feature.value == "antinuke":
        warning = "\n⚠️ Anti-Nuke requires the bot to have **View Audit Log** and a role above the staff it may punish."
    elif enabled and feature.value == "rejoin_protection":
        warning = "\n⚠️ Anyone who voluntarily leaves and later rejoins may be actioned. Configure `/set-rejoin-action` first."
    elif enabled and feature.value == "anti_raid":
        warning = "\nRaid mode defaults to alert-only. Use `/set-raid` to enable quarantine mode."
    await interaction.response.send_message(
        f"✅ **{feature.name}** is now **{'ON' if enabled else 'OFF'}**.{warning}",
        ephemeral=True,
    )


@bot.tree.command(name="set-msgline", description="Set the maximum lines allowed in a message")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def set_msgline(
    interaction: discord.Interaction,
    limit: app_commands.Range[int, 1, 100],
    timeout_minutes: app_commands.Range[int, 0, 10080] = 0,
) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    cfg["msgline_limit"] = int(limit)
    cfg["msgline_timeout_minutes"] = int(timeout_minutes)
    save_data()
    await interaction.response.send_message(
        f"✅ Anti-MsgLine settings saved: max **{limit}** lines; timeout **{timeout_minutes}** minute(s).",
        ephemeral=True,
    )


@bot.tree.command(name="set-antiemoji", description="Set the maximum emojis allowed in a message")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def set_antiemoji(
    interaction: discord.Interaction,
    limit: app_commands.Range[int, 1, 50],
    timeout_minutes: app_commands.Range[int, 0, 10080] = 0,
) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    cfg["emoji_limit"] = int(limit)
    cfg["emoji_timeout_minutes"] = int(timeout_minutes)
    save_data()
    await interaction.response.send_message(
        f"✅ Anti-Emoji settings saved: max **{limit}** emojis; timeout **{timeout_minutes}** minute(s).",
        ephemeral=True,
    )


@bot.tree.command(name="set-antispam", description="Configure message rate and duplicate-message detection")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def set_antispam(
    interaction: discord.Interaction,
    threshold: app_commands.Range[int, 2, 30] = 6,
    window_seconds: app_commands.Range[int, 1, 60] = 7,
    duplicate_threshold: app_commands.Range[int, 2, 20] = 3,
    timeout_minutes: app_commands.Range[int, 0, 10080] = 1,
) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    cfg["spam_threshold"] = int(threshold)
    cfg["spam_window"] = int(window_seconds)
    cfg["spam_duplicate_threshold"] = int(duplicate_threshold)
    cfg["spam_timeout_minutes"] = int(timeout_minutes)
    save_data()
    await interaction.response.send_message(
        f"✅ Anti-Spam saved: **{threshold}** messages / **{window_seconds}s**, "
        f"duplicate threshold **{duplicate_threshold}**, timeout **{timeout_minutes}m**.",
        ephemeral=True,
    )


@bot.tree.command(name="set-raid", description="Configure join-burst detection and optional new-account quarantine")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(mode=[
    app_commands.Choice(name="alert only", value="alert"),
    app_commands.Choice(name="quarantine new accounts", value="quarantine"),
])
async def set_raid(
    interaction: discord.Interaction,
    mode: app_commands.Choice[str],
    threshold: app_commands.Range[int, 2, 100] = 8,
    window_seconds: app_commands.Range[int, 3, 120] = 10,
    new_account_days: app_commands.Range[int, 1, 365] = 7,
    timeout_minutes: app_commands.Range[int, 1, 1440] = 10,
) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    cfg["raid_threshold"] = int(threshold)
    cfg["raid_window"] = int(window_seconds)
    cfg["raid_action"] = mode.value
    cfg["raid_new_account_days"] = int(new_account_days)
    cfg["raid_timeout_minutes"] = int(timeout_minutes)
    save_data()
    await interaction.response.send_message(
        f"✅ Anti-Raid saved: **{threshold} joins / {window_seconds}s**; mode **{mode.name}**; "
        f"account-age cutoff **{new_account_days} days**; timeout **{timeout_minutes}m**.",
        ephemeral=True,
    )


@bot.tree.command(name="set-nuke", description="Set the Anti-Nuke threshold for a specific destructive action")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(action=[app_commands.Choice(name=name.replace("_", " "), value=name) for name in NUKE_ACTION_NAMES])
async def set_nuke(
    interaction: discord.Interaction,
    action: app_commands.Choice[str],
    threshold: app_commands.Range[int, 1, 30],
    window_seconds: app_commands.Range[int, 3, 120] = 10,
) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    cfg.setdefault("nuke_thresholds", {})[action.value] = int(threshold)
    cfg["nuke_window"] = int(window_seconds)
    save_data()
    await interaction.response.send_message(
        f"✅ Anti-Nuke: **{action.name}** threshold is **{threshold}** within **{window_seconds}s**.",
        ephemeral=True,
    )


@bot.tree.command(name="set-nuke-total", description="Set the combined destructive-action threshold for Anti-Nuke")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def set_nuke_total(
    interaction: discord.Interaction,
    threshold: app_commands.Range[int, 2, 100] = 8,
    window_seconds: app_commands.Range[int, 3, 120] = 10,
) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    cfg["nuke_total_threshold"] = int(threshold)
    cfg["nuke_window"] = int(window_seconds)
    save_data()
    await interaction.response.send_message(
        f"✅ Anti-Nuke combined threshold: **{threshold} destructive actions / {window_seconds}s**.",
        ephemeral=True,
    )


@bot.tree.command(name="set-nuke-action", description="Choose whether Anti-Nuke bans or times out the detected actor")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(action=[
    app_commands.Choice(name="ban actor", value="ban"),
    app_commands.Choice(name="timeout actor", value="timeout"),
])
async def set_nuke_action(
    interaction: discord.Interaction,
    action: app_commands.Choice[str],
    timeout_minutes: app_commands.Range[int, 1, 10080] = 60,
) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    cfg["nuke_action"] = action.value
    cfg["nuke_timeout_minutes"] = int(timeout_minutes)
    save_data()
    await interaction.response.send_message(
        f"✅ Anti-Nuke response set to **{action.name}**. Timeout value: **{timeout_minutes}m**.",
        ephemeral=True,
    )


@bot.tree.command(name="protect-user", description="Add or remove a member from the Anti-Nuke protected list")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def protect_user(
    interaction: discord.Interaction,
    member: discord.Member,
    state: str,
) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    enabled = parse_on_off(state)
    if enabled is None:
        await interaction.response.send_message("❌ State must be `on` or `off`.", ephemeral=True)
        return
    protected = {int(uid) for uid in cfg.get("protected_users", []) if str(uid).isdigit()}
    if enabled:
        protected.add(member.id)
    else:
        protected.discard(member.id)
    cfg["protected_users"] = sorted(protected)
    save_data()
    await interaction.response.send_message(
        f"✅ {member.mention} {'added to' if enabled else 'removed from'} the Anti-Nuke protected-user list.",
        ephemeral=True,
    )


@bot.tree.command(name="protect-role", description="Add or remove a role from the Anti-Nuke protected list")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def protect_role(
    interaction: discord.Interaction,
    role: discord.Role,
    state: str,
) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    enabled = parse_on_off(state)
    if enabled is None:
        await interaction.response.send_message("❌ State must be `on` or `off`.", ephemeral=True)
        return
    protected = {int(rid) for rid in cfg.get("protected_roles", []) if str(rid).isdigit()}
    if enabled:
        protected.add(role.id)
    else:
        protected.discard(role.id)
    cfg["protected_roles"] = sorted(protected)
    save_data()
    await interaction.response.send_message(
        f"✅ {role.mention} {'added to' if enabled else 'removed from'} the Anti-Nuke protected-role list.",
        ephemeral=True,
    )


@bot.tree.command(name="rejoin-protection", description="Enable or disable leave-and-rejoin enforcement")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def rejoin_protection(interaction: discord.Interaction, state: str) -> None:
    enabled = parse_on_off(state)
    if enabled is None:
        await interaction.response.send_message("❌ State must be `on` or `off`.", ephemeral=True)
        return
    cfg = get_config(ensure_interaction_guild(interaction).id)
    cfg["rejoin_protection"] = enabled
    save_data()
    warning = (
        "\n⚠️ This feature records voluntary departures. If that person rejoins, the configured action is applied. "
        "It is not a general anti-alt detector."
        if enabled else ""
    )
    await interaction.response.send_message(
        f"✅ Rejoin Protection is now **{'ON' if enabled else 'OFF'}**. Current action: `{cfg.get('rejoin_action', 'ban')}`.{warning}",
        ephemeral=True,
    )


@bot.tree.command(name="set-rejoin-action", description="Choose the action applied when a recorded leaver rejoins")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(action=[
    app_commands.Choice(name="ban", value="ban"),
    app_commands.Choice(name="kick", value="kick"),
    app_commands.Choice(name="timeout for 60 minutes", value="timeout"),
])
async def set_rejoin_action(interaction: discord.Interaction, action: app_commands.Choice[str]) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    cfg["rejoin_action"] = action.value
    save_data()
    await interaction.response.send_message(
        f"✅ Rejoin Protection action set to **{action.name}**.",
        ephemeral=True,
    )


@bot.tree.command(name="rejoin-clear", description="Remove a member's rejoin record and optionally unban their user ID")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def rejoin_clear(
    interaction: discord.Interaction,
    user_id: str,
    unban: bool = True,
) -> None:
    guild = ensure_interaction_guild(interaction)
    try:
        uid = int(user_id.strip())
    except ValueError:
        await interaction.response.send_message("❌ User ID must be numeric.", ephemeral=True)
        return
    cfg = get_config(guild.id)
    existed = cfg.setdefault("left_members", {}).pop(str(uid), None) is not None
    save_data()
    unbanned = False
    if unban:
        try:
            await guild.unban(discord.Object(id=uid), reason=f"Rejoin record cleared by {interaction.user}")
            unbanned = True
        except discord.NotFound:
            pass
        except (discord.Forbidden, discord.HTTPException):
            log.exception("Could not unban user ID %s in guild %s", uid, guild.id)
            await interaction.response.send_message(
                f"⚠️ Record {'cleared' if existed else 'not found'}, but the unban failed. Check Ban Members permission.",
                ephemeral=True,
            )
            return
    await interaction.response.send_message(
        f"✅ Rejoin record: {'cleared' if existed else 'not found'}. Unban: {'completed' if unbanned else 'not needed/not requested'}.",
        ephemeral=True,
    )


# ---------------------------------------------------------------------------
# General moderation commands
# ---------------------------------------------------------------------------

@bot.tree.command(name="warn", description="Issue a warning to a member")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def warn_member(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str,
) -> None:
    guild = ensure_interaction_guild(interaction)
    if member.id == guild.owner_id or member.id == interaction.user.id:
        await interaction.response.send_message("❌ You cannot warn yourself or the server owner.", ephemeral=True)
        return
    cfg = get_config(guild.id)
    records = cfg.setdefault("warnings", {}).setdefault(str(member.id), [])
    records.append({
        "reason": short_reason(reason),
        "moderator_id": interaction.user.id,
        "created_at": utc_now().isoformat(),
    })
    cfg["warnings"][str(member.id)] = records[-100:]
    save_data()
    await send_log(
        guild,
        "⚠️ Member Warned",
        f"Member: {format_member(member)}\nModerator: {format_member(interaction.user)}\nReason: {short_reason(reason)}\nTotal warnings: {len(records)}",
        color=discord.Color.orange(),
    )
    await interaction.response.send_message(f"✅ Warned {member.mention}. Total warnings: **{len(records)}**.", ephemeral=True)


@bot.tree.command(name="warnings", description="View a member's stored warnings")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def view_warnings(interaction: discord.Interaction, member: discord.Member) -> None:
    cfg = get_config(ensure_interaction_guild(interaction).id)
    records = cfg.get("warnings", {}).get(str(member.id), [])
    embed = discord.Embed(title=f"Warnings — {member}", color=discord.Color.orange())
    if not records:
        embed.description = "No warnings stored for this member."
    else:
        latest = records[-10:]
        lines = []
        for index, record in enumerate(latest, start=max(1, len(records) - len(latest) + 1)):
            created_raw = record.get("created_at", "")
            try:
                created_dt = datetime.fromisoformat(created_raw)
                created_label = f"<t:{int(created_dt.timestamp())}:f>"
            except (TypeError, ValueError):
                created_label = "unknown time"
            reason = str(record.get("reason", "No reason"))[:180]
            lines.append(f"**{index}.** {reason}\n{created_label}")
        embed.description = "\n\n".join(lines)[:4000]
        embed.set_footer(text=f"Showing {len(latest)} of {len(records)} warning(s)")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="clear", description="Delete 1–100 recent messages from this channel")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_messages=True)
async def clear_messages(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100],
) -> None:
    channel = interaction.channel
    if not isinstance(channel, (discord.TextChannel, discord.Thread)):
        await interaction.response.send_message("❌ This command only works in text channels or threads.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        deleted = await channel.purge(limit=int(amount), reason=f"Bulk message clear by {interaction.user}")
        await interaction.followup.send(f"✅ Deleted **{len(deleted)}** message(s).", ephemeral=True)
        await send_log(
            interaction.guild,
            "🧹 Messages Cleared",
            f"Moderator: {format_member(interaction.user)}\nChannel: {channel.mention}\nDeleted: {len(deleted)}",
        )
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Clear command failed in channel %s", channel.id)
        await interaction.followup.send("❌ Could not delete messages. Check Manage Messages and channel permissions.", ephemeral=True)


@bot.tree.command(name="timeout", description="Timeout a member for a specified number of minutes")
@app_commands.guild_only()
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout_command(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: app_commands.Range[int, 1, 40320],
    reason: str,
) -> None:
    issue = await ensure_target_manageable(interaction, member, "moderate_members")
    if issue:
        await interaction.response.send_message(f"❌ {issue}", ephemeral=True)
        return
    try:
        await member.timeout(timedelta(minutes=int(minutes)), reason=short_reason(reason))
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Timeout command failed for member %s", member.id)
        await interaction.response.send_message("❌ Timeout failed. Check bot permissions and role hierarchy.", ephemeral=True)
        return
    await send_log(
        member.guild,
        "🔇 Member Timed Out",
        f"Member: {format_member(member)}\nModerator: {format_member(interaction.user)}\nDuration: {minutes} minute(s)\nReason: {short_reason(reason)}",
        color=discord.Color.orange(),
    )
    await interaction.response.send_message(f"✅ Timed out {member.mention} for **{minutes}** minute(s).", ephemeral=True)


@bot.tree.command(name="kick", description="Kick a member from this server")
@app_commands.guild_only()
@app_commands.checks.has_permissions(kick_members=True)
async def kick_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str,
) -> None:
    issue = await ensure_target_manageable(interaction, member, "kick_members")
    if issue:
        await interaction.response.send_message(f"❌ {issue}", ephemeral=True)
        return
    try:
        await member.kick(reason=short_reason(reason))
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Kick command failed for member %s", member.id)
        await interaction.response.send_message("❌ Kick failed. Check bot permissions and role hierarchy.", ephemeral=True)
        return
    await send_log(
        member.guild,
        "👢 Member Kicked",
        f"Member: {format_member(member)}\nModerator: {format_member(interaction.user)}\nReason: {short_reason(reason)}",
        color=discord.Color.orange(),
    )
    await interaction.response.send_message(f"✅ Kicked **{member}**.", ephemeral=True)


@bot.tree.command(name="ban", description="Ban a member from this server")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def ban_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str,
) -> None:
    issue = await ensure_target_manageable(interaction, member, "ban_members")
    if issue:
        await interaction.response.send_message(f"❌ {issue}", ephemeral=True)
        return
    try:
        await member.guild.ban(member, reason=short_reason(reason), delete_message_seconds=0)
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Ban command failed for member %s", member.id)
        await interaction.response.send_message("❌ Ban failed. Check bot permissions and role hierarchy.", ephemeral=True)
        return
    await send_log(
        member.guild,
        "🔨 Member Banned",
        f"Member: {format_member(member)}\nModerator: {format_member(interaction.user)}\nReason: {short_reason(reason)}",
        color=discord.Color.red(),
    )
    await interaction.response.send_message(f"✅ Banned **{member}**.", ephemeral=True)


@bot.tree.command(name="unban", description="Unban a user by their Discord user ID")
@app_commands.guild_only()
@app_commands.checks.has_permissions(ban_members=True)
async def unban_command(
    interaction: discord.Interaction,
    user_id: str,
    reason: str = "Appeal accepted",
) -> None:
    guild = ensure_interaction_guild(interaction)
    try:
        uid = int(user_id.strip())
    except ValueError:
        await interaction.response.send_message("❌ User ID must be numeric.", ephemeral=True)
        return
    try:
        await guild.unban(discord.Object(id=uid), reason=short_reason(reason))
    except discord.NotFound:
        await interaction.response.send_message("❌ That user ID is not currently banned.", ephemeral=True)
        return
    except (discord.Forbidden, discord.HTTPException):
        log.exception("Unban command failed for user ID %s", uid)
        await interaction.response.send_message("❌ Unban failed. Check Ban Members permission.", ephemeral=True)
        return
    await send_log(
        guild,
        "♻️ User Unbanned",
        f"User ID: `{uid}`\nModerator: {format_member(interaction.user)}\nReason: {short_reason(reason)}",
    )
    await interaction.response.send_message(f"✅ Unbanned user ID `{uid}`.", ephemeral=True)


# ---------------------------------------------------------------------------
# App command error handling
# ---------------------------------------------------------------------------

@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    if isinstance(error, app_commands.MissingPermissions):
        message = "❌ You do not have the Discord permissions required for this command."
    elif isinstance(error, app_commands.BotMissingPermissions):
        message = "❌ The bot is missing one or more required permissions. Check its role and channel permissions."
    elif isinstance(error, app_commands.NoPrivateMessage):
        message = "❌ This command can only be used inside a server."
    elif isinstance(error, app_commands.CommandOnCooldown):
        message = f"⏳ Try again in {error.retry_after:.1f} seconds."
    elif isinstance(error, app_commands.CommandInvokeError):
        original = error.original
        log.error("Slash command failed: %s", original, exc_info=(type(original), original, original.__traceback__))
        message = "❌ The command failed unexpectedly. Check the bot logs for details."
    else:
        log.error("Unhandled application command error: %s", error, exc_info=(type(error), error, error.__traceback__))
        message = "❌ An unexpected command error occurred."
    await send_command_error(interaction, message)


# ---------------------------------------------------------------------------
# Lightweight HTTP health check for Render-like hosting
# ---------------------------------------------------------------------------

async def health_check(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        request_line = await asyncio.wait_for(reader.readline(), timeout=5)
        path = "/"
        try:
            parts = request_line.decode("latin-1", errors="ignore").split()
            if len(parts) >= 2:
                path = parts[1]
        except (UnicodeDecodeError, IndexError):
            pass

        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            if not line or line in (b"\r\n", b"\n"):
                break

        if path not in {"/", "/health"}:
            status = "404 Not Found"
            body = b"Not found"
        else:
            status = "200 OK"
            body = b"Discord moderation bot is running"

        response = (
            f"HTTP/1.1 {status}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + body
        writer.write(response)
        await writer.drain()
    except (asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


async def main() -> None:
    if not TOKEN:
        raise SystemExit("Missing DISCORD_TOKEN (or BOT_TOKEN) environment variable.")

    server = await asyncio.start_server(health_check, host="0.0.0.0", port=PORT)
    log.info("Health endpoint listening on port %s", PORT)
    try:
        async with server:
            await bot.start(TOKEN)
    finally:
        server.close()
        await server.wait_closed()
        if not bot.is_closed():
            await bot.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Bot stopped by keyboard interrupt")
