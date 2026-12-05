import asyncio, json, os, re, copy
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import discord
from discord import app_commands
from discord.ext import commands, tasks

TOKEN = os.getenv("DISCORD_TOKEN") or os.getenv("BOT_TOKEN")
DATA_FILE = "modbot_data.json"
REJOIN_CONTACT = "server moderator"

intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

def default_guild_config():
    return {
        "server_active": False,
        "log_channel": 0,
        "bad_words": [],
        "warnings": {},
        "antispam": False,
        "anti_invite": False,
        "anti_links": False,
        "anticaps": False,
        "anti_image": False,
        "anti_media_spam": False,
        "spam_window": 7,
        "spam_threshold": 6,
        "spam_timeout_minutes": 1,
        "anti_msgline": False,
        "msgline_limit": 0,
        "msgline_timeout_minutes": 0,
        "anti_emoji": False,
        "emoji_limit": 0,
        "emoji_timeout_minutes": 0,
        "rejoin_protection": False,
        "left_members": {},
        "antinuke": False,
        "protected_users": [],
        "protected_roles": [],
        "nuke_window": 10,
        "nuke_thresholds": {"ban":3,"kick":4,"channel_delete":3,"channel_create":5,"channel_update":5,"role_delete":3,"role_create":4,"role_update":5,"overwrite_create":5,"overwrite_update":5,"overwrite_delete":5,"webhook_create":3,"webhook_update":3,"webhook_delete":3,"member_role_update":5,"bot_add":1,"guild_update":3},
        "anti_raid": False,
        "raid_window": 10,
        "raid_threshold": 8,
        "security_events": 0,
    }

def load_data():
    if not os.path.exists(DATA_FILE): return {"guilds": {}}
    try:
        with open(DATA_FILE,"r",encoding="utf-8") as f: return json.load(f)
    except: return {"guilds": {}}
data=load_data()
def save_data():
    tmp=DATA_FILE+".tmp"
    with open(tmp,"w",encoding="utf-8") as f: json.dump(data,f,indent=2,ensure_ascii=False)
    os.replace(tmp,DATA_FILE)
def merge_defaults(cfg):
    defaults=default_guild_config()
    for k,v in defaults.items():
        if k not in cfg: cfg[k]=copy.deepcopy(v)
def get_config(gid):
    guilds=data.setdefault("guilds",{})
    k=str(gid)
    if k not in guilds: guilds[k]=default_guild_config(); save_data()
    merge_defaults(guilds[k])
    return guilds[k]

spam_cache=defaultdict(lambda: deque(maxlen=100))
media_cache=defaultdict(lambda: deque(maxlen=12))
raid_cache=defaultdict(lambda: deque(maxlen=50))
nuke_cache=defaultdict(lambda: deque(maxlen=30))
seen_audit_entries=deque(maxlen=5000)
rejoin_handling=set()
rejoin_locks=defaultdict(asyncio.Lock)
spam_locks=defaultdict(asyncio.Lock)
media_locks=defaultdict(asyncio.Lock)
raid_locks=defaultdict(asyncio.Lock)
nuke_action_locks=defaultdict(asyncio.Lock)
msgline_locks=defaultdict(asyncio.Lock)
emoji_locks=defaultdict(asyncio.Lock)
audit_event_locks=defaultdict(asyncio.Lock)
nuke_triggered=set()
webhook_scan_lock=defaultdict(asyncio.Lock)

def utc_now(): return datetime.now(timezone.utc)
def now_text(): return utc_now().strftime("%Y-%m-%d %H:%M:%S UTC")
def clean_reason(r): return (r or "No reason").strip()[:500]
def parse_on_off(v):
    v=v.lower().strip()
    if v in {"on","true","enable","yes","1"}: return True
    if v in {"off","false","disable","no","0"}: return False
    return None
def fmt_member(m): return f"{m.mention} (`{m.id}`)"
async def try_dm(u,msg):
    try: await u.send(msg); return True
    except: return False
async def send_log(guild,title,desc,color=None):
    if color is None: color=discord.Color.blurple()
    cfg=get_config(guild.id)
    cid=int(cfg.get("log_channel",0) or 0)
    if not cid: return
    ch=guild.get_channel(cid)
    if not isinstance(ch,discord.TextChannel): return
    if guild.me and not ch.permissions_for(guild.me).send_messages: return
    embed=discord.Embed(title=title,description=desc[:4096],color=color,timestamp=utc_now())
    try: await ch.send(embed=embed)
    except: pass

def count_lines(text):
    if not text or not text.strip(): return 0
    return text.count("\n")+1

def count_emojis_fixed(text):
    if not text: return 0
    # custom discord emojis
    custom = re.findall(r'<a?:\w+:\d+>', text)
    custom_count = len(custom)
    # remove custom for unicode counting
    text_no_custom = re.sub(r'<a?:\w+:\d+>', '', text)
    unicode_count = 0
    for ch in text_no_custom:
        o = ord(ch)
        if (0x1F600 <= o <= 0x1F64F or 0x1F300 <= o <= 0x1F5FF or 0x1F680 <= o <= 0x1F6FF or 0x1F900 <= o <= 0x1F9FF or 0x1FA70 <= o <= 0x1FAFF or 0x1FA00 <= o <= 0x1FA6F or 0x2600 <= o <= 0x26FF or 0x2700 <= o <= 0x27BF or 0x1F1E0 <= o <= 0x1F1FF or o == 0x200D or 0xFE00 <= o <= 0xFE0F):
            # count ZWJ sequences as 1 emoji, skip next logic
            unicode_count += 1
    # Fix ZWJ overcount: if we have ZWJ, it combines emojis, we counted ZWJ as emoji, so subtract
    # Simple heuristic: if we counted ZWJ chars, don't count them as separate
    # Actually above we count ZWJ as emoji, let's not.
    # Recount better:
    unicode_count = 0
    i = 0
    while i < len(text_no_custom):
        ch = text_no_custom[i]
        o = ord(ch)
        is_emoji = (0x1F600 <= o <= 0x1F64F or 0x1F300 <= o <= 0x1F5FF or 0x1F680 <= o <= 0x1F6FF or 0x1F900 <= o <= 0x1F9FF or 0x1FA70 <= o <= 0x1FAFF or 0x1FA00 <= o <= 0x1FA6F or 0x2600 <= o <= 0x26FF or 0x2700 <= o <= 0x27BF or 0x1F1E0 <= o <= 0x1F1FF)
        if is_emoji:
            unicode_count += 1
            # skip variation selectors and ZWJ
            j = i+1
            while j < len(text_no_custom):
                jo = ord(text_no_custom[j])
                if jo == 0x200D or (0xFE00 <= jo <= 0xFE0F) or (0x1F3FB <= jo <= 0x1F3FF):
                    j+=1
                else:
                    break
            i = j
            continue
        i+=1
    return custom_count + unicode_count

def is_protected(guild,uid):
    cfg=get_config(guild.id)
    if bot.user and uid==bot.user.id: return True
    if uid==guild.owner_id: return True
    if uid in {int(x) for x in cfg.get("protected_users",[])}: return True
    m=guild.get_member(uid)
    if m:
        pr={int(x) for x in cfg.get("protected_roles",[])}
        if pr.intersection({r.id for r in m.roles}): return True
    return False

async def latest_audit_entry(guild,action,*,target_id=None,window=8.0):
    try:
        async for entry in guild.audit_logs(limit=10,action=action):
            created=entry.created_at
            if created.tzinfo is None: created=created.replace(tzinfo=timezone.utc)
            if (utc_now()-created).total_seconds()>window: continue
            if target_id is not None and getattr(entry.target,"id",None)!=target_id: continue
            if entry.id in seen_audit_entries: continue
            return entry
    except: return None
    return None

def schedule_nuke_reset(k,delay=120):
    async def _reset():
        await asyncio.sleep(delay)
        nuke_triggered.discard(k)
    asyncio.create_task(_reset())

async def neutralize_actor(guild,actor_id,*,reason):
    if is_protected(guild,actor_id): return False
    actor=guild.get_member(actor_id)
    if not actor:
        try: actor=await guild.fetch_member(actor_id)
        except: return False
    if guild.me is None or actor.top_role>=guild.me.top_role: return False
    try:
        await actor.ban(reason=f"Anti-Nuke | {reason}",delete_message_seconds=0)
        cfg=get_config(guild.id); cfg["security_events"]+=1; save_data(); return True
    except: return False

async def record_nuke_action(guild,actor_id,action_name):
    cfg=get_config(guild.id)
    if not cfg.get("server_active") or not cfg.get("antinuke"): return
    if is_protected(guild,actor_id): return
    thr=int(cfg.get("nuke_thresholds",{}).get(action_name,0) or 0)
    if thr<=0: return
    key=(guild.id,actor_id,action_name)
    async with nuke_action_locks[key]:
        cache=nuke_cache[key]
        cur=utc_now().timestamp(); cache.append(cur)
        win=max(3,int(cfg.get("nuke_window",10)))
        while cache and cur-cache[0]>win: cache.popleft()
        if len(cache)<thr: return
        trig=(guild.id,actor_id,action_name)
        if trig in nuke_triggered: return
        nuke_triggered.add(trig); cache.clear()
        banned=await neutralize_actor(guild,actor_id,reason=f"{action_name} {thr}/{win}s")
        if not banned: nuke_triggered.discard(trig)
        else: schedule_nuke_reset(trig,delay=win*6)

async def process_audit_event(guild,action_name,audit_action,*,target_id=None):
    cfg=get_config(guild.id)
    if not cfg.get("server_active") or not cfg.get("antinuke"): return
    async with audit_event_locks[(guild.id,action_name,int(target_id or 0))]:
        await asyncio.sleep(0.75)
        entry=await latest_audit_entry(guild,audit_action,target_id=target_id,window=max(5,int(cfg.get("nuke_window",10))))
        if entry is None or entry.user_id is None: return
        seen_audit_entries.append(entry.id)
        await record_nuke_action(guild,int(entry.user_id),action_name)

@tasks.loop(hours=6)
async def cleanup_task():
    try:
        now=utc_now()
        for _,cfg in list(data.get("guilds",{}).items()):
            left=cfg.get("left_members",{})
            if not left: continue
            to_del=[]
            for uid,rec in left.items():
                try:
                    t=rec.get("left_at") or rec.get("last_attempt_at")
                    if not t: continue
                    dt=datetime.strptime(t,"%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
                    if (now-dt).days>7: to_del.append(uid)
                except: continue
            for uid in to_del: left.pop(uid,None)
            if to_del: save_data()
    except Exception as e: print(f"Cleanup {e}")

@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"Logged in as {bot.user} - FIXED EMOJI + MSGLINE")
    if not cleanup_task.is_running(): cleanup_task.start()

@bot.event
async def on_guild_join(guild): get_config(guild.id); save_data()

@bot.event
async def on_member_remove(member):
    if member.bot: return
    cfg=get_config(member.guild.id)
    if not cfg.get("server_active") or not cfg.get("rejoin_protection"): return
    cfg.setdefault("left_members",{})[str(member.id)]={"username":str(member),"left_at":now_text(),"rejoin_dm_sent":False,"rejoin_blocked":False}
    save_data()

@bot.event
async def on_member_join(member):
    cfg=get_config(member.guild.id)
    if not cfg.get("server_active"): return
    if cfg.get("anti_raid"):
        async with raid_locks[member.guild.id]:
            now=utc_now().timestamp(); joins=raid_cache[member.guild.id]; joins.append(now)
            win=max(3,int(cfg.get("raid_window",10)))
            while joins and now-joins[0]>win: joins.popleft()
            if len(joins)>=int(cfg.get("raid_threshold",8)):
                await send_log(member.guild,"🚨 Raid Burst",f"{len(joins)} joins in {win}s - {fmt_member(member)}",color=discord.Color.red())
    left=cfg.setdefault("left_members",{})
    rk=(member.guild.id,member.id); lk=str(member.id)
    if cfg.get("rejoin_protection") and lk in left:
        async with rejoin_locks[rk]:
            if rk in rejoin_handling: return
            rejoin_handling.add(rk)
            try:
                rec=left.get(lk) or {}
                if not rec.get("rejoin_dm_sent"):
                    rec["rejoin_dm_sent"]=True; rec["last_attempt_at"]=now_text(); left[lk]=rec; save_data()
                    embed=discord.Embed(title="⛔ Rejoin Protection",description=f"You were banned from **{member.guild.name}** for rejoining.\nPlease contact with **server moderator**.",color=discord.Color.red())
                    try: await member.send(embed=embed)
                    except: await try_dm(member,f"Banned from {member.guild.name}. Contact with server moderator")
                if rec.get("rejoin_blocked"): return
                if member.guild.me and member.top_role < member.guild.me.top_role:
                    try:
                        await member.ban(reason="Rejoin Protection",delete_message_seconds=0)
                        rec["rejoin_blocked"]=True; rec["blocked_at"]=now_text(); left[lk]=rec; save_data()
                    except: pass
            finally: rejoin_handling.discard(rk)
    if member.bot and cfg.get("antinuke"):
        await asyncio.sleep(0.65)
        entry=await latest_audit_entry(member.guild,discord.AuditLogAction.bot_add,target_id=member.id,window=10)
        if entry and entry.user_id:
            seen_audit_entries.append(entry.id)
            await record_nuke_action(member.guild,int(entry.user_id),"bot_add")

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild: return
    cfg=get_config(message.guild.id)
    if not cfg.get("server_active"): 
        return
    member=message.author
    if isinstance(member,discord.Member):
        if member.id==message.guild.owner_id: return
        if bot.user and member.id==bot.user.id: return

    content=message.content or ""

    # Anti MsgLine
    if cfg.get("anti_msgline"):
        limit=int(cfg.get("msgline_limit",0) or 0)
        if limit>0:
            async with msgline_locks[(message.guild.id,member.id)]:
                lines=count_lines(content)
                print(f"[DEBUG MSGLINE] {member} lines={lines} limit={limit} content={repr(content[:100])}")
                if lines>limit:
                    try: 
                        await message.delete()
                        print(f"[MSGLINE DELETE OK] {member}")
                    except Exception as e: 
                        print(f"[MSGLINE DELETE FAIL] {e}")
                    tmo=int(cfg.get("msgline_timeout_minutes",0) or 0)
                    if tmo>0:
                        try: 
                            await member.timeout(timedelta(minutes=tmo),reason=f"MsgLine {lines}>{limit}")
                            print(f"[MSGLINE TIMEOUT OK] {member}")
                        except Exception as e: print(f"[TIMEOUT FAIL] {e}")
                    await send_log(message.guild,"📝 Too Many Lines",f"User: {fmt_member(member)}\nLines: {lines}/{limit}\nChannel: {message.channel.mention}",color=discord.Color.red())
                    return

    # Anti Emoji
    if cfg.get("anti_emoji"):
        limit=int(cfg.get("emoji_limit",0) or 0)
        if limit>0:
            async with emoji_locks[(message.guild.id,member.id)]:
                ecount=count_emojis_fixed(content)
                print(f"[DEBUG EMOJI] {member} ecount={ecount} limit={limit} content={repr(content[:100])}")
                if ecount>limit:
                    try: 
                        await message.delete()
                        print(f"[EMOJI DELETE OK]")
                    except Exception as e: print(f"[EMOJI DELETE FAIL] {e}")
                    tmo=int(cfg.get("emoji_timeout_minutes",0) or 0)
                    if tmo>0:
                        try: await member.timeout(timedelta(minutes=tmo),reason=f"Emoji {ecount}>{limit}")
                        except Exception as e: print(f"[EMOJI TIMEOUT FAIL] {e}")
                    await send_log(message.guild,"😀 Emoji Spam",f"User: {fmt_member(member)}\nEmojis: {ecount}/{limit}\nChannel: {message.channel.mention}",color=discord.Color.red())
                    return

    if cfg.get("anti_image") and message.attachments:
        if any(a.content_type and a.content_type.startswith("image/") for a in message.attachments):
            try: await message.delete()
            except: pass
            return
    if cfg.get("anti_invite") and re.search(r"(discord(?:app)?\.com/invite/|discord\.gg/)",content.lower()):
        try: await message.delete()
        except: pass
        return
    if cfg.get("anti_links") and re.search(r"https?://\S+",content.lower()):
        try: await message.delete()
        except: pass
        return
    if cfg.get("anti_media_spam") and message.attachments:
        async with media_locks[(message.guild.id,message.channel.id,member.id)]:
            key=(message.guild.id,message.channel.id,member.id)
            ts=media_cache[key]; now=utc_now().timestamp(); ts.append(now)
            recent=[t for t in ts if now-t<=8]
            if len(recent)>=4:
                ts.clear()
                try: await message.delete()
                except: pass
                try: await member.timeout(timedelta(minutes=1),reason="media spam")
                except: pass
                return
    if cfg.get("antispam"):
        async with spam_locks[(message.guild.id,member.id)]:
            key=(message.guild.id,member.id)
            ts=spam_cache[key]; now=utc_now().timestamp(); ts.append(now)
            win=max(1,int(cfg.get("spam_window",7))); thr=max(2,int(cfg.get("spam_threshold",6)))
            recent=[t for t in ts if now-t<=win]
            if len(recent)>=thr:
                ts.clear()
                try: await message.delete()
                except: pass
                tmo=int(cfg.get("spam_timeout_minutes",1))
                if tmo>0:
                    try: await member.timeout(timedelta(minutes=tmo),reason="spam")
                    except: pass
                return

@bot.event
async def on_member_ban(guild,user): await process_audit_event(guild,"ban",discord.AuditLogAction.ban,target_id=user.id)
@bot.event
async def on_guild_channel_create(c): await process_audit_event(c.guild,"channel_create",discord.AuditLogAction.channel_create,target_id=c.id)
@bot.event
async def on_guild_channel_delete(c): await process_audit_event(c.guild,"channel_delete",discord.AuditLogAction.channel_delete,target_id=c.id)
@bot.event
async def on_guild_channel_update(b,a): await process_audit_event(a.guild,"channel_update",discord.AuditLogAction.channel_update,target_id=a.id)
@bot.event
async def on_guild_role_create(r): await process_audit_event(r.guild,"role_create",discord.AuditLogAction.role_create,target_id=r.id)
@bot.event
async def on_guild_role_delete(r): await process_audit_event(r.guild,"role_delete",discord.AuditLogAction.role_delete,target_id=r.id)
@bot.event
async def on_guild_role_update(b,a): await process_audit_event(a.guild,"role_update",discord.AuditLogAction.role_update,target_id=a.id)
@bot.event
async def on_member_update(b,a):
    if b.roles==a.roles: return
    await process_audit_event(a.guild,"member_role_update",discord.AuditLogAction.member_role_update,target_id=a.id)
@bot.event
async def on_guild_update(b,a): await process_audit_event(a,"guild_update",discord.AuditLogAction.guild_update,target_id=a.id)

@bot.tree.command(name="help",description="Show commands")
async def help_command(interaction: discord.Interaction):
    embed=discord.Embed(title="🛡 Mod Bot - Fixed",color=discord.Color.blurple())
    embed.add_field(name="Setup",value="`/activate-server`\n`/set-msgline limit:5 timeout:1`\n`/set-antiemoji limit:4 timeout:1`\n`/automod feature:anti-msgline state:on`",inline=False)
    await interaction.response.send_message(embed=embed,ephemeral=True)

@bot.tree.command(name="config",description="Show config")
@app_commands.checks.has_permissions(manage_guild=True)
async def config_command(interaction: discord.Interaction):
    cfg=get_config(interaction.guild.id)
    embed=discord.Embed(title="⚙ Config",color=discord.Color.blurple())
    embed.add_field(name="Server",value="🟢 ACTIVE" if cfg.get("server_active") else "🔴 INACTIVE")
    embed.add_field(name="MsgLine",value=f"{'ON' if cfg.get('anti_msgline') else 'OFF'} limit={cfg.get('msgline_limit',0)} t={cfg.get('msgline_timeout_minutes',0)}")
    embed.add_field(name="Emoji",value=f"{'ON' if cfg.get('anti_emoji') else 'OFF'} limit={cfg.get('emoji_limit',0)} t={cfg.get('emoji_timeout_minutes',0)}")
    embed.add_field(name="AntiSpam",value=f"{'ON' if cfg.get('antispam') else 'OFF'} {cfg.get('spam_threshold',0)}/{cfg.get('spam_window',0)}s")
    await interaction.response.send_message(embed=embed,ephemeral=True)

@bot.tree.command(name="activate-server",description="Activate")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(server_id="Server ID")
async def activate_server(interaction: discord.Interaction, server_id: str):
    try: sid=int(server_id)
    except: await interaction.response.send_message("❌ ID number",ephemeral=True); return
    if sid!=interaction.guild.id: await interaction.response.send_message("❌ Must match this server",ephemeral=True); return
    cfg=get_config(sid); cfg["server_active"]=True; save_data()
    await interaction.response.send_message(f"✅ ACTIVE",ephemeral=True)

@bot.tree.command(name="automod",description="Turn features on/off")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(feature="feature",state="on/off")
@app_commands.choices(feature=[
    app_commands.Choice(name="anti-spam",value="antispam"),
    app_commands.Choice(name="anti-msgline",value="anti_msgline"),
    app_commands.Choice(name="anti-emoji",value="anti_emoji"),
    app_commands.Choice(name="anti-invite",value="anti_invite"),
    app_commands.Choice(name="anti-links",value="anti_links"),
    app_commands.Choice(name="anti-image",value="anti_image"),
    app_commands.Choice(name="anti-media-spam",value="anti_media_spam"),
    app_commands.Choice(name="anti-nuke",value="antinuke"),
    app_commands.Choice(name="rejoin-protection",value="rejoin_protection"),
    app_commands.Choice(name="anti-raid",value="anti_raid"),
])
async def automod_command(interaction: discord.Interaction, feature: app_commands.Choice[str], state: str):
    en=parse_on_off(state)
    if en is None: await interaction.response.send_message("on/off only",ephemeral=True); return
    cfg=get_config(interaction.guild.id); cfg[feature.value]=en; save_data()
    await interaction.response.send_message(f"✅ {feature.name} {'ON' if en else 'OFF'}",ephemeral=True)

@bot.tree.command(name="set-msgline",description="Set max lines YOU SET")
@app_commands.checks.has_permissions(manage_guild=True)
async def set_msgline(interaction: discord.Interaction, limit: app_commands.Range[int,1,100], timeout_minutes: app_commands.Range[int,0,10080]=1):
    cfg=get_config(interaction.guild.id)
    cfg["msgline_limit"]=int(limit); cfg["msgline_timeout_minutes"]=int(timeout_minutes); save_data()
    await interaction.response.send_message(f"✅ MsgLine YOU SET: {limit} lines, {timeout_minutes}m",ephemeral=True)

@bot.tree.command(name="set-antiemoji",description="Set max emojis YOU SET")
@app_commands.checks.has_permissions(manage_guild=True)
async def set_antiemoji(interaction: discord.Interaction, limit: app_commands.Range[int,1,50], timeout_minutes: app_commands.Range[int,0,10080]=1):
    cfg=get_config(interaction.guild.id)
    cfg["emoji_limit"]=int(limit); cfg["emoji_timeout_minutes"]=int(timeout_minutes); save_data()
    await interaction.response.send_message(f"✅ Emoji YOU SET: {limit} emojis, {timeout_minutes}m",ephemeral=True)

@bot.tree.command(name="set-log-channel",description="Set log channel")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(channel_id="Channel ID")
async def set_log_channel(interaction: discord.Interaction, channel_id: str):
    try: cid=int(channel_id)
    except: await interaction.response.send_message("❌ number",ephemeral=True); return
    ch=interaction.guild.get_channel(cid)
    if not isinstance(ch,discord.TextChannel): await interaction.response.send_message("❌ not text",ephemeral=True); return
    cfg=get_config(interaction.guild.id); cfg["log_channel"]=cid; save_data()
    await interaction.response.send_message(f"✅ Log {ch.mention}",ephemeral=True)

@bot.tree.command(name="clear",description="Clear")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear_command(interaction: discord.Interaction, amount: app_commands.Range[int,1,100]):
    if not isinstance(interaction.channel,discord.TextChannel): await interaction.response.send_message("text only",ephemeral=True); return
    await interaction.response.defer(ephemeral=True)
    deleted=await interaction.channel.purge(limit=amount)
    await interaction.followup.send(f"Deleted {len(deleted)}",ephemeral=True)

@bot.tree.error
async def on_app_command_error(interaction,error):
    try:
        if interaction.response.is_done(): await interaction.followup.send(f"❌ {error}",ephemeral=True)
        else: await interaction.response.send_message(f"❌ {error}",ephemeral=True)
    except: pass

async def health_check(reader,writer):
    try:
        await reader.readline()
        while True:
            line=await reader.readline()
            if not line or line==b"\r\n": break
        body=b"Bot running FIXED"
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        await writer.drain()
    except: pass
    finally: writer.close()

async def main():
    if not TOKEN: raise SystemExit("Set DISCORD_TOKEN")
    port=int(os.getenv("PORT","10000"))
    srv=await asyncio.start_server(health_check,host="0.0.0.0",port=port)
    print(f"Health on {port}")
    try: await bot.start(TOKEN)
    finally: srv.close(); await srv.wait_closed()

if __name__=="__main__": asyncio.run(main())
