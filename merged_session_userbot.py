                      
import asyncio
import hashlib
import json
import os
import random
import re
import shutil
import threading
import time
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo
from telethon import TelegramClient, events, functions, types
from telethon.sessions import StringSession
from telethon.tl.custom import Button
try:
    from config import API_ID, API_HASH
except Exception:
    API_ID = 0
    API_HASH = ""
def clean_value(value) -> str:
    text = "" if value is None else str(value)
    text = "".join(text.split())
    while len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = "".join(text[1:-1].split())
    return text.strip("'\"")


def clean_api_id(value) -> int:
    digits = "".join(ch for ch in clean_value(value) if ch.isdigit())
    return int(digits) if digits else 0


API_ID = clean_api_id(os.environ.get("TG_API_ID")) or clean_api_id(API_ID)
API_HASH = clean_value(os.environ.get("TG_API_HASH")) or clean_value(API_HASH)
BASE = Path(__file__).resolve().parent
DATA_DIR = Path("/data/merged-session-userbot") if Path("/data").is_dir() and os.access("/data", os.W_OK) else BASE
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    DATA_DIR = BASE
TOKEN_PATH = BASE / "bot_token_session.txt"
STORE_PATH = DATA_DIR / "session_bot_store.json"
OWNER_FALLBACK = DATA_DIR / "profile_owner.txt"
TZ = ZoneInfo("Africa/Casablanca")
CHANGE_NOTE = "نسخة مدمجة: إضافة سيشن من البوت + اليوزربوت الكامل بأوامرو كاملين."
ARCHIVE_ALL = os.environ.get("TG_ARCHIVE_ALL", "1") == "1"
REPORT_HOUR = int(os.environ.get("TG_REPORT_HOUR", "23"))

def prune(data: dict) -> dict:
    cutoff = time.time() - 24 * 3600
    return {k: v for k, v in data.items() if v >= cutoff}

TRAFFIC_FILE = DATA_DIR / "traffic_usage.json"
TRAFFIC_LIMIT = 1024 * 1024 * 1024


def network_bytes() -> int:
    total = 0
    for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
        name, _, values = line.partition(":")
        if name.strip() == "lo":
            continue
        fields = values.split()
        total += int(fields[0]) + int(fields[8])
    return total


def traffic_used() -> int:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        state = json.loads(TRAFFIC_FILE.read_text())
    except Exception:
        state = {}
    current = network_bytes()
    if state.get("date") != today:
        state = {"date": today, "last": current, "used": 0}
    else:
        last = int(state.get("last", current))
        delta = current - last if current >= last else current
        state["used"] = int(state.get("used", 0)) + delta
        state["last"] = current
    TRAFFIC_FILE.write_text(json.dumps(state))
    return int(state["used"])


async def traffic_loop() -> None:
    while True:
        try:
            traffic_used()
        except Exception:
            pass
        await asyncio.sleep(60)

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "2")
        self.end_headers()

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"health server on port {port}", flush=True)

def load_store():
    try:
        data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
    except Exception:
        data = {}
    data.setdefault("owner_id", 0)
    data.setdefault("sessions", [])
    data.setdefault("file_hash", "")
    admins = []
    for item in data.get("admins") or []:
        if isinstance(item, dict) and str(item.get("id", "")).isdigit():
            admins.append({"id": int(item["id"]), "username": str(item.get("username") or ""), "label": str(item.get("label") or item["id"])})
        elif str(item).isdigit():
            admins.append({"id": int(item), "username": "", "label": str(item)})
    data["admins"] = admins
    return data


store = load_store()


def save_store():
    STORE_PATH.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")


def load_token():
    token = clean_value(os.environ.get("BOT_TOKEN"))
    if token:
        return token
    try:
        return clean_value(TOKEN_PATH.read_text(encoding="utf-8"))
    except Exception:
        return ""


def load_owner():
    try:
        return int(OWNER_FALLBACK.read_text(encoding="utf-8").strip())
    except Exception:
        return 0


def is_owner(uid):
    owner = store.get("owner_id") or 0
    return bool(owner) and uid == owner


def admin_ids():
    return [int(item["id"]) for item in store.get("admins", [])]


def is_admin(uid):
    return is_owner(uid) or uid in admin_ids()


pending_admin_input = {}


def entry_for(key):
    for item in store["sessions"]:
        if item["key"] == key:
            return item
    return None


running = {}
running_state = {}
bot = None


async def notify(text, buttons=None):
    owner = store.get("owner_id") or load_owner()
    if not owner:
        return None
    try:
        return await bot.send_message(owner, text, buttons=buttons, link_preview=False)
    except Exception as exc:
        print(f"notify failed {type(exc).__name__}", flush=True)
        return None


def register_full_userbot(client, entry, me):
    account_dir = DATA_DIR / "accounts" / str(entry["key"])
    account_dir.mkdir(parents=True, exist_ok=True)
    counts_file = account_dir / "senders_24h.json"
    def load_senders():
        try:
            return json.loads(counts_file.read_text())
        except Exception:
            return {}
    def save_senders(data):
        counts_file.write_text(json.dumps(data))
    bot_enabled = {"on": True}
    print(f"userbot started for user id {me.id}", flush=True)

    async def resolve_entity(spec):
        if isinstance(spec, str):
            spec = spec.strip()
        if isinstance(spec, int) or (isinstance(spec, str) and spec.lstrip("-").isdigit()):
            raw = int(spec)
            text = str(raw)
            if text.startswith("-100") and len(text) > 4:
                bare = int(text[4:])
            else:
                bare = abs(raw)
            candidates = []
            for candidate in (
                raw,
                int(f"-100{bare}"),
                -bare,
                types.PeerChannel(bare),
                types.PeerChat(bare),
                types.PeerUser(bare),
            ):
                key = (type(candidate).__name__, getattr(candidate, "channel_id", getattr(candidate, "chat_id", getattr(candidate, "user_id", candidate))))
                if key not in [item[0] for item in candidates]:
                    candidates.append((key, candidate))
            last_exc = None
            for _, candidate in candidates:
                try:
                    return await client.get_entity(candidate)
                except Exception as exc:
                    last_exc = exc
            raise last_exc
        return await client.get_entity(spec)

    senders = prune(load_senders())
    save_senders(senders)
    known_chats: set[int] = set()

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.(?:تعطيل|disable)$"))
    async def on_disable(event):
        bot_enabled["on"] = False
        await event.respond("⛔ البوت معطل دابا. باش تشغلو: `.تشغيل`")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.(?:تشغيل|enable)$"))
    async def on_enable(event):
        bot_enabled["on"] = True
        await event.respond("✅ البوت خدام دابا.")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.جيغا$"))
    async def on_traffic(event):
        try:
            used = traffic_used()
        except Exception as exc:
            await event.respond(f"ما قدرتش نحسب الترافيك ({type(exc).__name__}).")
            return
        remaining = max(TRAFFIC_LIMIT - used, 0)
        await event.respond(
            "📊 الترافيك التقريبي ديال اليوم\n"
            f"Used: {used / 1024 / 1024:.1f} MB / 1024 MB\n"
            f"Remaining: {remaining / 1024 / 1024:.1f} MB ({remaining / 1024 / 1024 / 1024:.2f} GB)\n"
            "Reset: 00:00 UTC"
        )

    COMMAND_CATEGORIES = {
        "مراقبة": "👀 أوامر المراقبة\n━━━━━━━━━━━━━━\n\n`.add @username`\nزيد شخص للائحة المراقبة.\n\n`.unwatch @username`\nحيد شخص من اللائحة.\n\n`.watchlist`\nشوف لائحة المراقبين، وكتبقى تتعدل كل 10 دقائق.\n\n`.admins @group`\nجبد روابط أدمنز كروب عام.\n\n`.groups @group`\nاللي تكلمو في مجموعة محددة في آخر 24 ساعة.\n\n`.groups -1001234567890`\nنفس الأمر باستعمال ID ديال الكروب.",
        "رسائل": "📜 أوامر الرسائل\n━━━━━━━━━━━━━━\n\n`.history @username @group`\nرسائل شخص من مجموعة.\n\n`.history @username @group\n15/11`\nنهار محدد.\n\n`.history @username @group\n15/11 20/11`\nمن نهار حتى نهار.\n\n`.historyall @username`\nرسائل شخص من الكروبات كاملين.\n\n`.historyall @username\n15/11`\nنهار محدد.\n\n`.chk @username`\nشحال كتب شخص في كل كروب عندك.",
        "بحث": "🔎 أوامر البحث\n━━━━━━━━━━━━━━\n\n`.addword كلمة`\nإضافة كلمة بحث.\n\n`.delword كلمة`\nحذف كلمة بحث.\n\n`.words`\nكلمات البحث والمستثنين.\n\n`.search كلمة\n10/12 20/12`\nالبحث بكلمة من نهار إلى نهار.\n\n`.searchall 10/12 20/12`\nالبحث بكل الكلمات.\n\n`.exclude @username`\nاستثناء شخص من البحث.\n\n`.include @username`\nإلغاء استثناء شخص.\n\n`.setgroup @groupusername`\nتحديد كروب البحث.\n\n`.group`\nالكروب المحدد.\n\n`.cleargroup`\nالبحث في كل الكروبات.\n\n`.count كلمة\n10/12 20/12`\nشحال تكررات الكلمة في كل نهار.\n\n`.dedup on` / `.dedup off`\nمنع تكرار نفس الشخص ونفس الرسالة.\n\n`.del 500`\nحذف آخر 500 رسالة من الشات الحالي.",
        "أرشيف": "🗂️ أوامر الأرشيف\n━━━━━━━━━━━━━━\n\n`.archive @username @group\n15/11`\nمجموعة أرشيف وحدة، وكل شخص عندو Topic ديالو فيها. جلب رسائلو من الكروب اللي اخترتي في نهار محدد، من القديم إلى الجديد. إلا نفس الشخص ونفس النهار ونفس الكروب ديجا مؤرشفين، ما كيتعاودش الأرشيف. كل رسالة فيها التاريخ والرابط والنص.\n\n`.archiveall @username\n15/11`\nأرشيف رسائل شخص من الكروبات المشتركة كاملين في نهار محدد، كل كروب بوحدو في Topic ديال الشخص. الكروبات الخاويين ما كيتكتبوش، واللي ديجا مؤرشفين ما كيتعاودوش.",
        "تحكم": "⚙️ أوامر التحكم\n━━━━━━━━━━━━━━\n\n`.تعطيل`\nتعطيل البوت.\n\n`.تشغيل`\nتشغيل البوت.\n\n`.جيغا`\nشحال بقى من ترافيك اليوم، تقريبي.\n\n`.اوامر`\nلائحة الأقسام.",
    }

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.(?:اوامر|commands)(?:\s+(\S+))?$"))
    async def on_commands(event):
        category = event.pattern_match.group(1)
        if category and category in COMMAND_CATEGORIES:
            await event.respond(COMMAND_CATEGORIES[category])
            return
        await event.respond(
            "🤖 أوامر اليوزربوت\n━━━━━━━━━━━━━━\n\n"
            "👀 `.اوامر مراقبة`\n"
            "📜 `.اوامر رسائل`\n"
            "🔎 `.اوامر بحث`\n"
            "🗂️ `.اوامر أرشيف`\n"
            "⚙️ `.اوامر تحكم`"
        )


    admin_watch = {}

    def admin_status_mark(admin):
        from telethon.tl.types import UserStatusOnline, UserStatusRecently, UserStatusOffline
        status = getattr(admin, "status", None)
        if isinstance(status, UserStatusOnline):
            return "🟩"
        if isinstance(status, UserStatusOffline) and status.was_online:
            if datetime.now(timezone.utc) - status.was_online <= timedelta(hours=1):
                return "🟩"
        if isinstance(status, UserStatusRecently):
            return "🟩"
        return "🔴"

    async def build_admins_text(chat):
        from telethon.tl.types import ChannelParticipantsAdmins
        admins = await client.get_participants(chat, filter=ChannelParticipantsAdmins)
        title = getattr(chat, "title", None) or str(chat.id)
        usernames = [f"{admin_status_mark(a)} @{a.username}" for a in admins if getattr(a, "username", None)]
        id_admins = [a for a in admins if not getattr(a, "username", None)]
        lines = [f"أدمنز {title}: {len(admins)}", "🟩 أونلاين ولا كان أونلاين قبل ساعة | 🔴 أوفلاين", "", f"اليوزرنيمات: {len(usernames)}"] + usernames + ["", f"اللي عندهم غير ID: {len(id_admins)}"]
        id_links = [f"{admin_status_mark(a)} tg://user?id={a.id}" for a in id_admins]
        return chr(10).join(lines + id_links)[:4000], []

    async def watch_admins(chat, message):
        import asyncio
        while True:
            await asyncio.sleep(600)
            try:
                text, entities = await build_admins_text(chat)
                if text != message.text:
                    await message.edit(text, formatting_entities=entities)
            except Exception:
                pass

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.admins\s+(\S+)$"))
    async def on_admins(event):
        if not bot_enabled["on"]:
            return
        chat_spec = event.pattern_match.group(1)
        spec = int(chat_spec) if chat_spec.lstrip("-").isdigit() else chat_spec
        try:
            chat = await resolve_entity(spec)
            text, entities = await build_admins_text(chat)
        except Exception as exc:
            await event.respond(f"ما قدرتش نجبد الأدمنز ({type(exc).__name__}).")
            return
        try:
            message = await client.send_message(event.chat_id, text, formatting_entities=entities)
        except Exception:
            message = await client.send_message(event.chat_id, text)
        old = admin_watch.pop(chat.id, None)
        if old:
            old.cancel()
        import asyncio
        admin_watch[chat.id] = asyncio.create_task(watch_admins(chat, message))


    import os as _os
    watch_file = str(account_dir / "watchlist.json")
    watch_state = {"users": [], "message": None, "task": None, "chat": "me"}
    try:
        with open(watch_file) as _f:
            watch_state["users"] = json.load(_f)
    except Exception:
        pass

    def save_watch():
        with open(watch_file, "w") as _f:
            json.dump(watch_state["users"], _f)

    async def build_watch_text():
        entities = []
        online = []
        offline = []
        for spec in watch_state["users"]:
            try:
                user = await resolve_entity(spec)
                line = f"@{user.username}" if getattr(user, "username", None) else f"tg://user?id={user.id}"
                (online if admin_status_mark(user) == "🟩" else offline).append(line)
            except Exception:
                offline.append(spec)
        text = "👀 لائحة المراقبين"
        text += "\n\n🟩 أونلاين (" + str(len(online)) + ")"
        text += "".join("\n" + line for line in online) or "\n—"
        text += "\n\n🔴 أوفلاين (" + str(len(offline)) + ")"
        text += "".join("\n" + line for line in offline) or "\n—"
        if not watch_state["users"]:
            text += "\n\nاللائحة خاوية. زيد بـ .add @username"
        return text[:4000], entities
    async def refresh_watch_message():
        text, entities = await build_watch_text()
        if watch_state["message"] is None:
            watch_state["message"] = await client.send_message(watch_state["chat"], text, formatting_entities=entities)
        else:
            try:
                if text != watch_state["message"].text:
                    await watch_state["message"].edit(text, formatting_entities=entities)
            except Exception:
                watch_state["message"] = await client.send_message(watch_state["chat"], text, formatting_entities=entities)

    async def watch_loop():
        import asyncio
        while True:
            await asyncio.sleep(600)
            try:
                await refresh_watch_message()
            except Exception:
                pass

    def ensure_watch_loop():
        import asyncio
        if watch_state["task"] is None or watch_state["task"].done():
            watch_state["task"] = asyncio.create_task(watch_loop())

    @client.on(events.NewMessage(outgoing=True, pattern=r"(?s)^\.(?:watch|add)\s+(.+)$"))
    async def on_watch(event):
        if not bot_enabled["on"]:
            return
        specs = event.pattern_match.group(1).replace(",", " ").split()
        for spec in specs:
            if spec.lower() not in [u.lower() for u in watch_state["users"]]:
                watch_state["users"].append(spec)
        save_watch()
        watch_state["chat"] = event.chat_id
        await refresh_watch_message()
        ensure_watch_loop()

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.unwatch\s+(\S+)$"))
    async def on_unwatch(event):
        if not bot_enabled["on"]:
            return
        spec = event.pattern_match.group(1)
        watch_state["users"] = [u for u in watch_state["users"] if u.lower() != spec.lower()]
        save_watch()
        watch_state["chat"] = event.chat_id
        await refresh_watch_message()
        ensure_watch_loop()

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.watchlist$"))
    async def on_watchlist(event):
        if not bot_enabled["on"]:
            return
        watch_state["chat"] = event.chat_id
        watch_state["message"] = None
        await refresh_watch_message()
        ensure_watch_loop()

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.groups\s+(\S+)$"))
    async def on_groups24(event):
        if not bot_enabled["on"]:
            return
        chat_spec = event.pattern_match.group(1)
        spec = int(chat_spec) if chat_spec.lstrip("-").isdigit() else chat_spec
        try:
            chat = await resolve_entity(spec)
        except Exception as exc:
            await event.respond(f"Group not found ({type(exc).__name__}).")
            return
        title = getattr(chat, "title", None) or chat_spec
        await event.respond(f"Collecting speakers in {title} for last 24h...")
        cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
        counts = Counter()
        names = {}
        try:
            async for msg in client.iter_messages(chat, limit=5000):
                if msg.date < cutoff:
                    break
                if not msg.sender_id or msg.action is not None:
                    continue
                counts[msg.sender_id] += 1
                sender = msg.sender
                if sender is not None and msg.sender_id not in names:
                    username = getattr(sender, "username", None)
                    name = " ".join(
                        part for part in [
                            getattr(sender, "first_name", "") or "",
                            getattr(sender, "last_name", "") or "",
                        ] if part
                    ).strip()
                    names[msg.sender_id] = (
                        f"@{username}" if username else (name or str(msg.sender_id))
                    )
        except Exception as exc:
            await event.respond(f"Could not read group ({type(exc).__name__}).")
            return
        if not counts:
            await event.respond(f"Nobody spoke in {title} in last 24h.")
            return
        lines = [f"{title} - {len(counts)} people in last 24h:"]
        for sender_id, count in counts.most_common():
            lines.append(f"- {names.get(sender_id, sender_id)}: {count}")
        text = "\n".join(lines)
        for i in range(0, len(text), 3500):
            await client.send_message(event.chat_id, text[i:i + 3500])


    def dedup_history(rows):
        if not search_config.get("dedup", True):
            return rows
        grouped = {}
        order = []
        for key, row in rows:
            if key not in grouped:
                grouped[key] = [row, 0]
                order.append(key)
            grouped[key][1] += 1
            grouped[key][0] = row
        return [grouped[key][0] + (f" ×{grouped[key][1]}" if grouped[key][1] > 1 else "") for key in order]

    pending_history = {}

    async def run_history(event, target_spec, chat_spec, start_day=None, end_day=None):
        await event.respond("كنجبد الرسائل القديمة، صبر شوية...")
        def spec_value(spec):
            return int(spec) if isinstance(spec, str) and spec.lstrip("-").isdigit() else spec
        try:
            chat = await resolve_entity(spec_value(chat_spec))
            target = await resolve_entity(spec_value(target_spec))
        except Exception as exc:
            await event.respond(f"ما لقيتش الشخص أو المجموعة ({type(exc).__name__}).")
            return
        rows = []
        chat_username = getattr(chat, "username", None)
        from datetime import datetime, timedelta, timezone
        end_day = end_day or start_day
        date_from = date_to = None
        if start_day:
            def parse_day(value):
                if value.count("/") == 1:
                    return datetime.strptime(value, "%d/%m").replace(year=datetime.now().year, tzinfo=timezone.utc)
                fmt = "%d/%m/%Y" if len(value.rsplit("/", 1)[-1]) == 4 else "%d/%m/%y"
                return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
            date_from = parse_day(start_day)
            date_to = parse_day(end_day) + timedelta(days=1)
        try:
            async for msg in client.iter_messages(chat, from_user=target, limit=10000, offset_date=date_to):
                if date_from and msg.date < date_from:
                    break
                if msg.action is not None:
                    continue
                if date_from and not (date_from <= msg.date < date_to):
                    continue
                link = f"https://t.me/{chat_username}/{msg.id}" if chat_username else f"https://t.me/c/{chat.id}/{msg.id}"
                rows.append((" ".join((msg.message or "[media]").split()).lower(), f"{link}\n{(msg.message or '[media]')[:120]}"))
        except Exception as exc:
            await event.respond(f"History failed ({type(exc).__name__}).")
            return
        rows.reverse()
        rows = dedup_history(rows)
        if not rows:
            await event.respond("No messages found for this person in this group.")
            return
        batches = [rows[index:index + 10] for index in range(0, len(rows), 10)]
        for batch in batches:
            await client.send_message(event.chat_id, (chr(10) * 2).join(batch), link_preview=False)
        await event.respond(f"عدد الصفحات: {len(batches)} (10 في كل صفحة)" + chr(10) + f"مجموع الرسائل: {len(rows)}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.history\s+(\S+)(?:\s+(\d{1,2}/\d{1,2}(?:/\d{2,4})?)(?:(?:\s*:\s*|\s+)(\d{1,2}/\d{1,2}(?:/\d{2,4})?))?)?$"))
    async def on_history_choose(event):
        if not bot_enabled["on"]:
            return
        target_spec = event.pattern_match.group(1)
        try:
            target = await resolve_entity(int(target_spec) if target_spec.lstrip("-").isdigit() else target_spec)
        except Exception as exc:
            await event.respond(f"ما لقيتش الشخص ({type(exc).__name__}).")
            return
        groups = []
        try:
            common = await client(functions.messages.GetCommonChatsRequest(user_id=target, max_id=0, limit=100))
            for chat in common.chats:
                groups.append((getattr(chat, "title", str(chat.id)), -1000000000000 - chat.id if getattr(chat, "megagroup", False) or getattr(chat, "broadcast", False) else -chat.id))
        except Exception:
            async for dialog in client.iter_dialogs():
                if dialog.is_group:
                    groups.append((dialog.name, dialog.id))
        if not groups:
            await event.respond("ما كاين حتى كروب.")
            return
        pending_history[event.chat_id] = (target_spec, groups, event.pattern_match.group(2), event.pattern_match.group(3))
        lines = ["اختار الكروب بالرقم:"]
        for i, (name, gid) in enumerate(groups, 1):
            lines.append(f"{i}. {name}")
        text = "\n".join(lines)
        for i in range(0, len(text), 3500):
            await client.send_message(event.chat_id, text[i:i + 3500])

    @client.on(events.NewMessage(outgoing=True, pattern=r"^(\d+)$"))
    async def on_history_number(event):
        if not bot_enabled["on"] or event.chat_id not in pending_history:
            return
        state = pending_history.pop(event.chat_id)
        if state[0] == "dates":
            _, target_spec, chat_id = state
            if event.pattern_match.group(1) == "0":
                await run_history(event, target_spec, chat_id)
            return
        target_spec, groups, start_day, end_day = state
        number = int(event.pattern_match.group(1))
        if not 1 <= number <= len(groups):
            await event.respond("رقم غلط.")
            return
        pending_history[event.chat_id] = ("dates", target_spec, groups[number - 1][1])
        await event.respond("كتب الأيام بحال: 15/11 20/11\nولا كتب 0 إلا بغيتي الرسائل كاملين.")


    @client.on(events.NewMessage(outgoing=True, pattern=r"^(\d{1,2}/\d{1,2}(?:/\d{2,4})?)(?:(?:\s*:\s*|\s+)(\d{1,2}/\d{1,2}(?:/\d{2,4})?))?$"))
    async def on_history_dates(event):
        if not bot_enabled["on"] or event.chat_id not in pending_history:
            return
        state = pending_history.get(event.chat_id)
        if not state or state[0] != "dates":
            return
        pending_history.pop(event.chat_id, None)
        _, target_spec, chat_id = state
        await run_history(event, target_spec, chat_id, event.pattern_match.group(1), event.pattern_match.group(2))

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.history\s+(\S+)\s+(\S+)(?:\s+(\d{1,2}/\d{1,2}(?:/\d{2,4})?)(?:(?:\s*:\s*|\s+)(\d{1,2}/\d{1,2}(?:/\d{2,4})?))?)?$"))
    async def on_history(event):
        if not bot_enabled["on"]:
            return
        target_spec, chat_spec = event.pattern_match.group(1), event.pattern_match.group(2)
        await event.respond("كنجبد الرسائل القديمة، صبر شوية...")
        def spec_value(spec):
            return int(spec) if spec.lstrip("-").isdigit() else spec

        try:
            chat = await resolve_entity(spec_value(chat_spec))
            target = await resolve_entity(spec_value(target_spec))
        except Exception as exc:
            await event.respond(f"ما لقيتش الشخص أو المجموعة ({type(exc).__name__}).")
            return
        rows = []
        chat_username = getattr(chat, "username", None)
        from datetime import datetime, timedelta, timezone
        start_day = event.pattern_match.group(3)
        end_day = event.pattern_match.group(4) or start_day
        date_from = date_to = None
        if start_day:
            def parse_day(value):
                if value.count("/") == 1:
                    return datetime.strptime(value, "%d/%m").replace(year=datetime.now().year, tzinfo=timezone.utc)
                fmt = "%d/%m/%Y" if len(value.rsplit("/", 1)[-1]) == 4 else "%d/%m/%y"
                return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
            date_from = parse_day(start_day)
            date_to = parse_day(end_day) + timedelta(days=1)
        try:
            async for msg in client.iter_messages(
                chat, from_user=target, limit=10000,
                offset_date=date_to,
            ):
                if date_from and msg.date < date_from:
                    break
                if msg.action is not None:
                    continue
                if date_from and not (date_from <= msg.date < date_to):
                    continue
                if chat_username:
                    link = f"https://t.me/{chat_username}/{msg.id}"
                else:
                    link = f"https://t.me/c/{chat.id}/{msg.id}"
                date = msg.date.strftime("%Y-%m-%d %H:%M")
                text = (msg.message or "[media]")[:200]
                rows.append((" ".join((msg.message or "[media]").split()).lower(), f"{link}\n{text[:120]}"))
        except Exception as exc:
            await event.respond(f"History failed ({type(exc).__name__}).")
            return
        rows.reverse()
        rows = dedup_history(rows)
        if not rows:
            await event.respond("No messages found for this person in this group.")
            return
        batches = [rows[index:index + 10] for index in range(0, len(rows), 10)]
        for batch in batches:
            await client.send_message(event.chat_id, (chr(10) * 2).join(batch), link_preview=False)
        await event.respond(f"عدد الصفحات: {len(batches)} (10 في كل صفحة)" + chr(10) + f"مجموع الرسائل: {len(rows)}")


    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.(?:chk|check)\s+(\S+)$"))
    async def on_check(event):
        if not bot_enabled["on"]:
            return
        target_spec = event.pattern_match.group(1)
        spec = int(target_spec) if target_spec.lstrip("-").isdigit() else target_spec
        try:
            target = await resolve_entity(spec)
        except Exception as exc:
            await event.respond(f"Person not found ({type(exc).__name__}).")
            return
        label = getattr(target, "username", None)
        label = f"@{label}" if label else target_spec
        await event.respond(f"Checking {label} in all your groups...")
        lines = []
        total = 0
        async for dialog in client.iter_dialogs():
            if not dialog.is_group:
                continue
            try:
                result = await client(
                    functions.messages.SearchRequest(
                        peer=dialog.entity,
                        q="",
                        filter=types.InputMessagesFilterEmpty(),
                        min_date=None,
                        max_date=None,
                        offset_id=0,
                        add_offset=0,
                        limit=1,
                        max_id=0,
                        min_id=0,
                        hash=0,
                        from_id=target,
                    )
                )
                count = getattr(result, "count", None)
                if count is None:
                    count = len(getattr(result, "messages", []) or [])
            except Exception:
                continue
            if count:
                total += count
                lines.append((count, f"- {dialog.name}: {count}"))
        if not lines:
            await event.respond(f"{label} has no messages in your groups.")
            return
        lines.sort(reverse=True)
        text = f"{label} - {total} messages in {len(lines)} groups:\n" + "\n".join(
            line for _, line in lines
        )
        for i in range(0, len(text), 3500):
            await client.send_message(event.chat_id, text[i:i + 3500])

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.historyall\s+(\S+)(?:\s+(\d{1,2}/\d{1,2}(?:/\d{2,4})?)(?:(?:\s*:\s*|\s+)(\d{1,2}/\d{1,2}(?:/\d{2,4})?))?)?$"))
    async def on_history_all(event):
        if not bot_enabled["on"]:
            return
        target_spec = event.pattern_match.group(1)
        spec = int(target_spec) if target_spec.lstrip("-").isdigit() else target_spec
        try:
            target = await resolve_entity(spec)
        except Exception as exc:
            await event.respond(f"Person not found ({type(exc).__name__}).")
            return
        await event.respond("Collecting this person messages from all your groups...")
        from datetime import datetime, timedelta, timezone
        start_day = event.pattern_match.group(2)
        end_day = event.pattern_match.group(3) or start_day
        date_from = date_to = None
        if start_day:
            def parse_day(value):
                if value.count("/") == 1:
                    return datetime.strptime(value, "%d/%m").replace(year=datetime.now().year, tzinfo=timezone.utc)
                fmt = "%d/%m/%Y" if len(value.rsplit("/", 1)[-1]) == 4 else "%d/%m/%y"
                return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
            date_from = parse_day(start_day)
            date_to = parse_day(end_day) + timedelta(days=1)
        rows = []
        async for dialog in client.iter_dialogs():
            if not dialog.is_group:
                continue
            chat = dialog.entity
            chat_username = getattr(chat, "username", None)
            try:
                async for msg in client.iter_messages(
                    chat, from_user=target, limit=1000,
                    offset_date=date_to,
                ):
                    if date_from and msg.date < date_from:
                        break
                    if msg.action is not None:
                        continue
                    if date_from and not (date_from <= msg.date < date_to):
                        continue
                    if chat_username:
                        link = f"https://t.me/{chat_username}/{msg.id}"
                    else:
                        link = f"https://t.me/c/{chat.id}/{msg.id}"
                    date = msg.date.strftime("%Y-%m-%d %H:%M")
                    text = (msg.message or "[media]")[:200]
                    rows.append((msg.date, " ".join((msg.message or "[media]").split()).lower(), f"{link}\n{text[:120]}"))
            except Exception:
                continue
        if not rows:
            await event.respond("No messages found for this person in your groups.")
            return
        rows.sort(key=lambda item: item[0])
        rows = dedup_history([(key, row) for _, key, row in rows])
        batches = [rows[index:index + 10] for index in range(0, len(rows), 10)]
        for batch in batches:
            await client.send_message(event.chat_id, (chr(10) * 2).join(batch), link_preview=False)
        await event.respond(f"عدد الصفحات: {len(batches)} (10 في كل صفحة)" + chr(10) + f"مجموع الرسائل: {len(rows)}")


    ARCHIVE_STATE_PATH = account_dir / "archive_topics.json"
    archive_lock = asyncio.Lock()

    def load_archive_state():
        try:
            data = json.loads(ARCHIVE_STATE_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        data.setdefault("group_id", None)
        data.setdefault("topics", {})
        data.setdefault("archived", {})
        return data

    def save_archive_state(state):
        ARCHIVE_STATE_PATH.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    async def ensure_archive_group(state):
        group = None
        if state.get("group_id"):
            try:
                group = await resolve_entity(int(state["group_id"]))
            except Exception:
                group = None
        if group is None:
            try:
                result = await client(functions.channels.CreateChannelRequest(
                    title="🗂️ الأرشيف",
                    about="أرشيف الرسائل، كل شخص عندو Topic ديالو",
                    megagroup=True,
                    forum=True,
                ))
            except TypeError:
                result = await client(functions.channels.CreateChannelRequest(
                    title="🗂️ الأرشيف",
                    about="أرشيف الرسائل، كل شخص عندو Topic ديالو",
                    megagroup=True,
                ))
            group = result.chats[0]
            state["group_id"] = group.id
            state["topics"] = {}
            save_archive_state(state)
        if not getattr(group, "forum", False):
            try:
                await client(functions.channels.ToggleForumRequest(
                    channel=group, enabled=True, tabs=False,
                ))
            except TypeError:
                await client(functions.channels.ToggleForumRequest(
                    channel=group, enabled=True, tabs=False, sidebar=False,
                ))
            group = await resolve_entity(group.id)
        return group

    def topic_id_from_result(result):
        fallback = None
        for update in getattr(result, "updates", []) or []:
            if type(update).__name__ == "UpdateMessageID":
                return update.id
            message = getattr(update, "message", None)
            if message is not None:
                if type(getattr(message, "action", None)).__name__ == "MessageActionTopicCreate":
                    return message.id
                if fallback is None:
                    fallback = message.id
        return fallback

    async def get_or_create_person_topic(state, group, target, label):
        saved = state["topics"].get(str(target.id))
        if saved and saved.get("topic_id"):
            return int(saved["topic_id"])
        request = getattr(functions.messages, "CreateForumTopicRequest", None)
        if request is not None:
            try:
                result = await client(request(
                    peer=group, title=label, random_id=random.getrandbits(63),
                ))
            except TypeError:
                result = await client(request(peer=group, title=label))
        else:
            result = await client(functions.channels.CreateForumTopicRequest(
                channel=group, title=label, random_id=random.getrandbits(63),
            ))
        topic_id = topic_id_from_result(result)
        if not topic_id:
            raise RuntimeError("topic_id_missing")
        state["topics"][str(target.id)] = {"topic_id": topic_id, "label": label}
        save_archive_state(state)
        return topic_id

    async def send_archive_message(group, topic_id, text):
        while True:
            try:
                return await client.send_message(
                    group, text, link_preview=False, reply_to=topic_id,
                )
            except Exception as exc:
                seconds = getattr(exc, "seconds", None)
                if seconds is None:
                    raise
                await asyncio.sleep(seconds + 1)

    async def archive_person_day(event):
        if not bot_enabled["on"]:
            return
        target_spec, chat_spec, day_spec = event.pattern_match.groups()
        try:
            from zoneinfo import ZoneInfo
            local_tz = ZoneInfo("Africa/Casablanca")
        except Exception:
            local_tz = timezone.utc
        try:
            if day_spec.count("/") == 1:
                day = datetime.strptime(f"{day_spec}/{datetime.now(local_tz).year}", "%d/%m/%Y")
            else:
                fmt = "%d/%m/%Y" if len(day_spec.rsplit("/", 1)[-1]) == 4 else "%d/%m/%y"
                day = datetime.strptime(day_spec, fmt)
            date_from = day.replace(tzinfo=local_tz)
            date_to = date_from + timedelta(days=1)
        except Exception:
            await event.respond("التاريخ غلط. مثال: `.archive @username @group 15/11`")
            return
        def spec_value(spec):
            return int(spec) if spec.lstrip("-").isdigit() else spec
        try:
            target = await resolve_entity(spec_value(target_spec))
            chat = await resolve_entity(spec_value(chat_spec))
        except Exception as exc:
            await event.respond(f"ما لقيتش الشخص أو الكروب ({type(exc).__name__}).")
            return
        label = f"@{target.username}" if getattr(target, "username", None) else target_spec
        chat_title = getattr(chat, "title", None) or chat_spec
        chat_username = getattr(chat, "username", None)
        archive_state = load_archive_state()
        archive_key = f"{target.id}|{chat.id}|{date_from.strftime('%Y-%m-%d')}"
        done = archive_state["archived"].get(archive_key)
        await event.respond(f"كنجبد رسائل {label} من {chat_title} ديال {date_from.strftime('%d/%m/%Y')}...")
        rows = []
        try:
            async for msg in client.iter_messages(chat, from_user=target, limit=None, offset_date=date_to):
                if msg.date < date_from:
                    break
                if msg.action is not None or not (date_from <= msg.date < date_to):
                    continue
                link = f"https://t.me/{chat_username}/{msg.id}" if chat_username else f"https://t.me/c/{chat.id}/{msg.id}"
                rows.append((msg.date, link, msg.message or "[media]", msg.id))
        except Exception as exc:
            await event.respond(f"ما قدرتش نجبد الرسائل من الكروب ({type(exc).__name__}).")
            return
        rows.sort(key=lambda item: item[0])
        if done:
            known_ids = set(done.get("msg_ids") or [])
            if known_ids:
                new_rows = [row for row in rows if row[3] not in known_ids]
            else:
                new_rows = rows[int(done.get("count") or 0):]
            if not new_rows:
                link = ""
                if archive_state.get("group_id") and done.get("topic_id") and done.get("header_id"):
                    link = f"\nhttps://t.me/c/{archive_state['group_id']}/{done['topic_id']}/{done['header_id']}"
                await event.respond(f"✅ هاد النهار ديجا مؤرشف: {label} من {chat_title} ديال {date_from.strftime('%d/%m/%Y')}، ما عاودتش الكتابة.{link}")
                return
        else:
            new_rows = rows
        try:
            group = await ensure_archive_group(archive_state)
            topic_id = await get_or_create_person_topic(archive_state, group, target, label)
            entries = []
            for msg_date, link, text, msg_id in new_rows:
                stamp = msg_date.astimezone(local_tz).strftime("%d/%m/%Y %H:%M:%S")
                entries.append(f"📅 {stamp}\n{link}\n{text}")
            pages = [entries[i:i + 10] for i in range(0, len(entries), 10)]
            header = await send_archive_message(
                group, topic_id,
                f"🗂️ أرشيف {label}\n💬 {chat_title}\n📅 {date_from.strftime('%d/%m/%Y')}\nعدد الصفحات: {len(pages)} (10 في كل صفحة)\nمجموع الرسائل: {len(new_rows)}",
            )
            for page in pages:
                page_text = (chr(10) * 2).join(page)
                chunks = [page_text[i:i + 3500] for i in range(0, len(page_text), 3500)]
                for chunk in chunks:
                    await send_archive_message(group, topic_id, chunk)
            archive_state["archived"][archive_key] = {
                "target_id": target.id, "chat_id": chat.id,
                "day": date_from.strftime("%Y-%m-%d"), "label": label,
                "topic_id": topic_id, "header_id": header.id, "count": len(rows),
                "msg_ids": [row[3] for row in rows],
            }
            save_archive_state(archive_state)
        except Exception as exc:
            await event.respond(f"ما قدرتش نكمل الأرشيف ({type(exc).__name__}).")
            return
        topic_link = f"https://t.me/c/{group.id}/{topic_id}/{header.id}"
        await event.respond(f"✅ ساليت. {len(new_rows)} رسالة في Topic أرشيف {label}:\n{topic_link}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.(?:archive|أرشيف)\s+(\S+)\s+(\S+)\s+(\d{1,2}/\d{1,2}(?:/\d{2,4})?)$"))
    async def on_archive_person_day(event):
        async with archive_lock:
            await archive_person_day(event)

    async def archive_person_common_groups(event):
        if not bot_enabled["on"]:
            return
        target_spec, day_spec = event.pattern_match.groups()
        try:
            from zoneinfo import ZoneInfo
            local_tz = ZoneInfo("Africa/Casablanca")
        except Exception:
            local_tz = timezone.utc
        try:
            if day_spec.count("/") == 1:
                day = datetime.strptime(f"{day_spec}/{datetime.now(local_tz).year}", "%d/%m/%Y")
            else:
                fmt = "%d/%m/%Y" if len(day_spec.rsplit("/", 1)[-1]) == 4 else "%d/%m/%y"
                day = datetime.strptime(day_spec, fmt)
            date_from = day.replace(tzinfo=local_tz)
            date_to = date_from + timedelta(days=1)
        except Exception:
            await event.respond("التاريخ غلط. مثال: `.archiveall @username 15/11`")
            return
        spec = int(target_spec) if target_spec.lstrip("-").isdigit() else target_spec
        try:
            target = await resolve_entity(spec)
        except Exception as exc:
            await event.respond(f"ما لقيتش الشخص ({type(exc).__name__}).")
            return
        label = f"@{target.username}" if getattr(target, "username", None) else target_spec
        chats = []
        seen = set()
        max_id = 0
        try:
            while True:
                common = await client(functions.messages.GetCommonChatsRequest(
                    user_id=target, max_id=max_id, limit=100,
                ))
                new = [chat for chat in common.chats if chat.id not in seen]
                if not new:
                    break
                for chat in new:
                    seen.add(chat.id)
                    chats.append(chat)
                if len(common.chats) < 100:
                    break
                max_id = common.chats[-1].id
        except Exception as exc:
            await event.respond(f"ما قدرتش نجبد الكروبات المشتركة ({type(exc).__name__}).")
            return
        if not chats:
            await event.respond(f"ما كاين حتى كروب مشترك مع {label}.")
            return
        archive_state = load_archive_state()
        archived_groups = 0
        skipped_groups = 0
        empty_groups = 0
        failed_groups = 0
        total_messages = 0
        archive_links = []
        try:
            group = await ensure_archive_group(archive_state)
            topic_id = await get_or_create_person_topic(archive_state, group, target, label)
        except Exception as exc:
            await event.respond(f"ما قدرتش نكمل الأرشيف ({type(exc).__name__}).")
            return
        for chat in chats:
            chat_title = getattr(chat, "title", None) or str(chat.id)
            chat_username = getattr(chat, "username", None)
            archive_key = f"{target.id}|{chat.id}|{date_from.strftime('%Y-%m-%d')}"
            done = archive_state["archived"].get(archive_key)
            rows = []
            try:
                async for msg in client.iter_messages(chat, from_user=target, limit=None, offset_date=date_to):
                    if msg.date < date_from:
                        break
                    if msg.action is not None or not (date_from <= msg.date < date_to):
                        continue
                    link = f"https://t.me/{chat_username}/{msg.id}" if chat_username else f"https://t.me/c/{chat.id}/{msg.id}"
                    rows.append((msg.date, link, msg.message or "[media]", msg.id))
            except Exception:
                failed_groups += 1
                continue
            if not rows:
                empty_groups += 1
                continue
            rows.sort(key=lambda item: item[0])
            if done:
                known_ids = set(done.get("msg_ids") or [])
                if known_ids:
                    new_rows = [row for row in rows if row[3] not in known_ids]
                else:
                    new_rows = rows[int(done.get("count") or 0):]
                if not new_rows:
                    skipped_groups += 1
                    continue
            else:
                new_rows = rows
            try:
                entries = []
                for msg_date, link, text, msg_id in new_rows:
                    stamp = msg_date.astimezone(local_tz).strftime("%d/%m/%Y %H:%M:%S")
                    entries.append(f"📅 {stamp}\n{link}\n{text}")
                pages = [entries[i:i + 10] for i in range(0, len(entries), 10)]
                header = await send_archive_message(
                    group, topic_id,
                    f"🗂️ أرشيف {label}\n💬 {chat_title}\n📅 {date_from.strftime('%d/%m/%Y')}\nعدد الصفحات: {len(pages)} (10 في كل صفحة)\nمجموع الرسائل: {len(new_rows)}",
                )
                for page in pages:
                    page_text = (chr(10) * 2).join(page)
                    chunks = [page_text[i:i + 3500] for i in range(0, len(page_text), 3500)]
                    for chunk in chunks:
                        await send_archive_message(group, topic_id, chunk)
            except Exception:
                failed_groups += 1
                continue
            archive_state["archived"][archive_key] = {
                "target_id": target.id, "chat_id": chat.id,
                "day": date_from.strftime("%Y-%m-%d"), "label": label,
                "topic_id": topic_id, "header_id": header.id, "count": len(rows),
                "msg_ids": [row[3] for row in rows],
            }
            save_archive_state(archive_state)
            archived_groups += 1
            total_messages += len(new_rows)
            archive_links.append(f"💬 {chat_title}: https://t.me/c/{group.id}/{topic_id}/{header.id}")
        summary = (
            f"✅ ساليت أرشيف {label} ديال {date_from.strftime('%d/%m/%Y')}.\n"
            f"الكروبات المشتركة: {len(chats)}\n"
            f"تأرشفو: {archived_groups} كروب، {total_messages} رسالة\n"
            f"ديجا مؤرشفين: {skipped_groups}\n"
            f"خاويين: {empty_groups}\n"
            f"فشلو: {failed_groups}"
        )
        if archive_links:
            summary += "\n" + "\n".join(archive_links)
        await event.respond(summary)

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.archiveall\s+(\S+)\s+(\d{1,2}/\d{1,2}(?:/\d{2,4})?)$"))
    async def on_archive_person_common_groups(event):
        async with archive_lock:
            await archive_person_common_groups(event)

    SEARCH_CONFIG_PATH = account_dir / "search_userbot_config.json"

    def load_search_config():
        try:
            data = json.loads(SEARCH_CONFIG_PATH.read_text(encoding="utf-8"))
            return {"keywords": list(data.get("keywords", [])), "excluded": [str(x) for x in data.get("excluded", [])], "group": data.get("group", ""), "dedup": data.get("dedup", True)}
        except Exception:
            return {"keywords": [], "excluded": [], "group": "", "dedup": True}

    def save_search_config():
        SEARCH_CONFIG_PATH.write_text(json.dumps(search_config, ensure_ascii=False, indent=2), encoding="utf-8")

    search_config = load_search_config()

    def parse_search_day(value):
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
            try:
                return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
        parsed = datetime.strptime(value, "%d/%m")
        return parsed.replace(year=datetime.now().year, tzinfo=timezone.utc)

    async def resolve_search_target(value):
        value = value.strip()
        if value.lstrip("-").isdigit():
            return str(abs(int(value)))
        entity = await resolve_entity(value)
        return str(entity.id)

    async def run_keyword_search(event, words, start_day, end_day, chat_ref=None):
        excluded = {str(x).lower().lstrip("@") for x in search_config["excluded"]}
        entities = []
        chat_ref = chat_ref or search_config.get("group") or None
        if chat_ref:
            entities = [await resolve_entity(int(chat_ref) if str(chat_ref).lstrip("-").isdigit() else chat_ref)]
        else:
            async for dialog in client.iter_dialogs():
                if isinstance(dialog.entity, (types.Chat, types.Channel)):
                    entities.append(dialog.entity)
        results = []
        end_exclusive = end_day + timedelta(days=1) if end_day else None
        for entity in entities:
            for word in words:
                try:
                    async for message in client.iter_messages(entity, search=word, offset_date=end_exclusive, limit=200):
                        if not message.text:
                            continue
                        if start_day and message.date < start_day:
                            continue
                        if end_day and message.date >= end_exclusive:
                            continue
                        sender = await message.get_sender()
                        username = (getattr(sender, "username", "") or "").lower()
                        if str(message.sender_id or "") in excluded or username in excluded:
                            continue
                        name = " ".join(part for part in [getattr(sender, "first_name", "") or "", getattr(sender, "last_name", "") or ""] if part) or getattr(sender, "title", "") or "بلا اسم"
                        entity_username = getattr(entity, "username", "") or ""
                        if entity_username:
                            link = f"\n🔗 https://t.me/{entity_username}/{message.id}"
                        else:
                            internal_id = str(abs(entity.id))
                            if internal_id.startswith("100"):
                                internal_id = internal_id[3:]
                            link = f"\n🔗 https://t.me/c/{internal_id}/{message.id}"
                        stamp = message.date.strftime("%Y-%m-%d %H:%M")
                        short_text = " ".join(message.text.split())[:120]
                        clean_link = link.strip().removeprefix(chr(128279) + chr(32)).strip()
                        results.append((message.date, str(message.sender_id or ""), " ".join(message.text.split()).lower(), clean_link, short_text))
                except Exception:
                    continue
        grouped = {}
        for date, sender_id, normalized, clean_link, short_text in results:
            key = (sender_id, normalized) if search_config.get("dedup", True) else (sender_id, normalized, clean_link)
            if key not in grouped:
                grouped[key] = [date, clean_link, short_text, 0]
            grouped[key][3] += 1
            if date >= grouped[key][0]:
                grouped[key][0] = date
                grouped[key][1] = clean_link
        ordered = []
        for date, clean_link, short_text, repeat_count in sorted(grouped.values(), key=lambda item: item[0]):
            suffix = f" ×{repeat_count}" if repeat_count > 1 else ""
            ordered.append(f"{clean_link}\n{short_text}{suffix}")
        if not ordered:
            await event.reply("ما لقيت حتى رسالة")
            return
        batches = [ordered[index:index + 10] for index in range(0, len(ordered), 10)]
        for batch in batches:
            await event.reply("\n\n".join(batch), link_preview=False)
        await event.reply(f"عدد الصفحات: {len(batches)} (10 في كل صفحة)\nمجموع الرسائل: {len(ordered)}")


    async def run_keyword_count(event, word, start_day, end_day, chat_ref=None):
        excluded = {str(x).lower().lstrip("@") for x in search_config["excluded"]}
        chat_ref = chat_ref or search_config.get("group") or None
        entities = []
        if chat_ref:
            entities = [await resolve_entity(int(chat_ref) if str(chat_ref).lstrip("-").isdigit() else chat_ref)]
        else:
            async for dialog in client.iter_dialogs():
                if isinstance(dialog.entity, (types.Chat, types.Channel)):
                    entities.append(dialog.entity)
        counts = {}
        end_exclusive = end_day + timedelta(days=1) if end_day else None
        for entity in entities:
            try:
                async for message in client.iter_messages(entity, search=word, offset_date=end_exclusive, limit=1000):
                    if not message.text:
                        continue
                    if start_day and message.date < start_day:
                        continue
                    if end_day and message.date >= end_exclusive:
                        continue
                    sender = await message.get_sender()
                    username = (getattr(sender, "username", "") or "").lower()
                    if str(message.sender_id or "") in excluded or username in excluded:
                        continue
                    day = message.date.strftime("%d/%m/%Y")
                    counts[day] = counts.get(day, 0) + 1
            except Exception:
                continue
        if not counts:
            await event.reply("ما لقيت حتى رسالة")
            return
        if start_day and end_day:
            current = start_day
            while current <= end_day:
                counts.setdefault(current.strftime("%d/%m/%Y"), 0)
                current += timedelta(days=1)
        lines = [f"🔢 {word}"]
        for day in sorted(counts, key=lambda value: datetime.strptime(value, "%d/%m/%Y")):
            lines.append(f"{day}: {counts[day]}")
        lines.append(f"المجموع: {sum(counts.values())}")
        await event.reply("\n".join(lines))

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.addword\s+(.+)$"))
    async def on_addword(event):
        word = event.pattern_match.group(1).strip()
        if word and word not in search_config["keywords"]:
            search_config["keywords"].append(word)
            save_search_config()
        await event.reply(f"تزادت الكلمة: {word}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.delword\s+(.+)$"))
    async def on_delword(event):
        word = event.pattern_match.group(1).strip()
        if word in search_config["keywords"]:
            search_config["keywords"].remove(word)
            save_search_config()
        await event.reply(f"تحيّدات الكلمة: {word}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.words$"))
    async def on_words(event):
        text = "🔎 كلمات البحث:\n" + ("\n".join(f"- {w}" for w in search_config["keywords"]) or "ما كاينة حتى كلمة")
        text += "\n\n🚫 المستثنين:\n" + ("\n".join(f"- {x}" for x in search_config["excluded"]) or "ما كاين حتى واحد")
        text += f"\n\n💬 الكروب المحدد: {search_config.get('group') or 'كل الكروبات'}"
        await event.reply(text)

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.exclude\s+(\S+)$"))
    async def on_exclude(event):
        target = await resolve_search_target(event.pattern_match.group(1))
        if target not in search_config["excluded"]:
            search_config["excluded"].append(target)
            save_search_config()
        await event.reply(f"تستثنى: {target}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.include\s+(\S+)$"))
    async def on_include(event):
        target = await resolve_search_target(event.pattern_match.group(1))
        if target in search_config["excluded"]:
            search_config["excluded"].remove(target)
            save_search_config()
        await event.reply(f"رجع: {target}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.setgroup\s+(\S+)$"))
    async def on_setgroup(event):
        search_config["group"] = event.pattern_match.group(1).strip()
        save_search_config()
        await event.reply(f"الكروب المحدد: {search_config['group']}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.group$"))
    async def on_group(event):
        await event.reply(f"الكروب المحدد: {search_config.get('group') or 'كل الكروبات'}")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.cleargroup$"))
    async def on_cleargroup(event):
        search_config["group"] = ""
        save_search_config()
        await event.reply("تحيّد الكروب المحدد، البحث غادي يكون في كل الكروبات")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.search\s+(\S+)(?:\s+((?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)))?(?:\s+((?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)))?(?:\s+(@\S+))?$"))
    async def on_search(event):
        word, first, second, chat_ref = event.pattern_match.groups()
        start_day = parse_search_day(first) if first else None
        end_day = parse_search_day(second) if second else start_day
        await run_keyword_search(event, [word], start_day, end_day, chat_ref)

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.searchall(?:\s+((?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)))?(?:\s+((?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)))?(?:\s+(@\S+))?$"))
    async def on_searchall(event):
        first, second, chat_ref = event.pattern_match.groups()
        start_day = parse_search_day(first) if first else None
        end_day = parse_search_day(second) if second else start_day
        await run_keyword_search(event, search_config["keywords"], start_day, end_day, chat_ref)


    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.count\s+(\S+)(?:\s+((?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)))?(?:\s+((?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)))?(?:\s+(@\S+))?$"))
    async def on_count(event):
        word, first, second, chat_ref = event.pattern_match.groups()
        start_day = parse_search_day(first) if first else None
        end_day = parse_search_day(second) if second else start_day
        await run_keyword_count(event, word, start_day, end_day, chat_ref)


    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.dedup(?:\s+(on|off))?$"))
    async def on_dedup(event):
        value = event.pattern_match.group(1)
        if value:
            search_config["dedup"] = value == "on"
            save_search_config()
        await event.reply(f"منع تكرار نفس الشخص ونفس الرسالة: {'ON' if search_config.get('dedup', True) else 'OFF'}")


    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.del\s+(\d+)$"))
    async def on_del_current_chat(event):
        value = event.pattern_match.group(1)
        limit = int(value)
        ids = []
        async for message in client.iter_messages(event.chat_id, limit=limit):
            ids.append(message.id)
            if len(ids) >= 100:
                await client.delete_messages(event.chat_id, ids)
                ids = []
        if ids:
            await client.delete_messages(event.chat_id, ids)

    @client.on(events.NewMessage(outgoing=True, pattern=r"^(?:ا|i)$"))
    async def on_group_id_quick(event):
        chat = await event.get_chat()
        if not isinstance(chat, (types.Chat, types.Channel)):
            return
        await asyncio.sleep(2)
        try:
            await event.message.delete()
        except Exception:
            pass
        if event.is_reply:
            replied = await event.get_reply_message()
            if replied and replied.sender_id:
                sender = await resolve_entity(replied.sender_id)
                name = " ".join(part for part in [getattr(sender, "first_name", "") or "", getattr(sender, "last_name", "") or ""] if part) or "بلا اسم"
                username = getattr(sender, "username", "") or ""
                text = f"👤 الحساب: {name}\nID: `{replied.sender_id}`\nرابط الحساب: tg://user?id={replied.sender_id}"
                if username:
                    text += f"\nhttps://t.me/{username}"
                await client.send_message("me", text)
                return
        title = getattr(chat, "title", "") or "بلا اسم"
        await client.send_message("me", f"💬 الكروب: {title}\nID: `{chat.id}`")

    @client.on(events.NewMessage(outgoing=True, pattern=r"^\.(?:تعطيل|تشغيل|جيغا|اوامر|admins|watch|add|unwatch|watchlist|groups|history|historyall|chk|addword|delword|words|exclude|include|setgroup|group|cleargroup|search|searchall|count|dedup|del|archiveall|archive|أرشيف)(?:\s|$)"))
    async def delete_command(event):
        import asyncio
        try:
            await event.message.delete()
        except Exception:
            pass
    return bot_enabled


async def start_userbot(entry):
    key = entry["key"]
    if key in running:
        return running[key]
    try:
        client = TelegramClient(StringSession(entry["session"]), API_ID, API_HASH)
        await asyncio.wait_for(client.connect(), 30)
        me = await asyncio.wait_for(client.get_me(), 30)
    except Exception as exc:
        print(f"session {key} failed {type(exc).__name__}", flush=True)
        return None
    if not me:
        return None
    running_state[key] = register_full_userbot(client, entry, me)
    running[key] = client
    print(f"session {key} running as {getattr(me, 'first_name', '')}", flush=True)
    return client


async def session_from_file(base_path):
    client = TelegramClient(base_path, API_ID, API_HASH)
    try:
        await client.connect()
        me = await client.get_me()
        if not me:
            await client.disconnect()
            return None, None, "المفتاح مرفوض"
        string_session = StringSession.save(client.session)
        await client.disconnect()
        return string_session, me, ""
    except Exception as exc:
        try:
            await client.disconnect()
        except Exception:
            pass
        return None, None, type(exc).__name__


async def add_session(text):
    text = text.strip()
    try:
        StringSession(text)
    except Exception:
        return "❌ هادشي ماشي سيشن سترينغ صالح."
    probe = TelegramClient(StringSession(text), API_ID, API_HASH)
    try:
        await asyncio.wait_for(probe.connect(), 30)
        me = await asyncio.wait_for(probe.get_me(), 30)
    except Exception as exc:
        try:
            await probe.disconnect()
        except Exception:
            pass
        return f"❌ ما قدرتش ندخل بهاد السيشن ({type(exc).__name__})."
    if not me:
        await probe.disconnect()
        return "❌ السيشن ماشي مسجل دخول."
    name = " ".join(part for part in [getattr(me, "first_name", "") or "", getattr(me, "last_name", "") or ""] if part) or "بلا اسم"
    phone = f"+{me.phone}" if getattr(me, "phone", None) else "?"
    await probe.disconnect()
    key = str(me.id)
    entry = entry_for(key)
    if entry:
        entry["session"] = text
        entry["label"] = name
        entry["phone"] = phone
        note = "🔄 تبدلت السيشن ديال"
    else:
        entry = {"key": key, "label": name, "phone": phone, "session": text,
                 "username": getattr(me, "username", None) or "", "archive_state": {}}
        store["sessions"].append(entry)
        note = "✅ تزاد الحساب"
    save_store()
    old = running.pop(key, None)
    old_state = running_state.pop(key, None)
    if old_state:
        old_state["on"] = False
    if old:
        try:
            await old.disconnect()
        except Exception:
            pass
    client = await start_userbot(entry)
    if not client:
        return f"{note} {name} ({phone}) ولكن ما قدرتش نشعل اليوزر بوت ديالو."
    return (f"{note}: {name} ({phone})\n\n"
            f"دابا سير للرسائل المحفوظة ديال هاد الحساب وكتب:\n`.اوامر`")


async def delete_contacts(client):
    from telethon.tl.functions.contacts import GetContactsRequest, DeleteContactsRequest
    result = await client(GetContactsRequest(hash=0))
    users = list(result.users)
    total = len(users)
    removed = 0
    for index in range(0, total, 100):
        chunk = [types.InputUser(user_id=user.id, access_hash=user.access_hash)
                 for user in users[index:index + 100]]
        try:
            await client(DeleteContactsRequest(id=chunk))
            removed += len(chunk)
        except Exception as exc:
            print(f"delete chunk failed {type(exc).__name__}", flush=True)
        await asyncio.sleep(1)
    return removed, total


def contacts_keyboard():
    rows = []
    for entry in store["sessions"]:
        if entry["key"] in running:
            rows.append([Button.inline(f"🧹 {entry.get('label', '?')}", f"dc:{entry['key']}".encode())])
    if not rows:
        rows.append([Button.inline("ما كاين حتى حساب شاعل", b"list")])
    rows.append([Button.inline("⬅️ رجوع", b"home")])
    return rows


LINK_RE = re.compile(
    r"(https?://|t\.me/|www\.|\b[\w-]+\.(com|net|org|me|io|xyz|shop|site|app|link|info|biz|co)\b|@[A-Za-z0-9_]{4,})",
    re.I,
)


async def check_contacts(client):
    from telethon.tl.functions.contacts import GetContactsRequest
    from telethon.tl.functions.users import GetFullUserRequest
    from telethon.tl.types import PeerChannel
    result = await client(GetContactsRequest(hash=0))
    total = len(result.users)
    rows = []
    for user in result.users:
        bio = ""
        channel = None
        try:
            full = await client(GetFullUserRequest(user.id))
            info = getattr(full, "full_user", None)
            bio = (getattr(info, "about", "") or "").strip()
            channel = getattr(info, "personal_channel_id", None)
        except Exception:
            pass
        await asyncio.sleep(0.25)
        if not bio and not channel:
            continue
        if bio and not LINK_RE.search(bio) and not channel:
            continue
        name = " ".join(part for part in [user.first_name or "", user.last_name or ""] if part) or "بلا اسم"
        lines = [f"👤 {name}" + (f" · @{user.username}" if user.username else "")]
        if bio:
            lines.append("📝 " + " ".join(bio.split())[:200])
        if channel:
            try:
                entity = await client.get_entity(PeerChannel(channel))
                uname = getattr(entity, "username", None)
                lines.append("📢 " + (f"https://t.me/{uname}" if uname else (getattr(entity, "title", None) or "قناة")))
            except Exception:
                lines.append(f"📢 قناة (id {channel})")
        rows.append("\n".join(lines))
    return rows, total


def check_keyboard():
    rows = []
    for entry in store["sessions"]:
        if entry["key"] in running:
            rows.append([Button.inline(f"🔍 {entry.get('label', '?')}", f"cc:{entry['key']}".encode())])
    if not rows:
        rows.append([Button.inline("ما كاين حتى حساب شاعل", b"list")])
    rows.append([Button.inline("⬅️ رجوع", b"home")])
    return rows


def main_keyboard():
    return [
        [Button.inline("➕ زيد سيشن", b"add")],
        [Button.inline("📋 الحسابات", b"list"), Button.inline("📄 ملف البوت", b"file")],
        [Button.inline("🔍 فحص جهات الاتصال", b"check"), Button.inline("🧹 حذف جهات الاتصال", b"delall")],
        [Button.inline("👑 إضافة أدمن", b"admins")],
    ]


def admins_text():
    lines = ["👑 إضافة أدمن", "", "صيفط ليا ID ديال الأدمن ولا @username ديالو.", ""]
    admins = store.get("admins", [])
    if not admins:
        lines.append("ما كاين حتى أدمن دابا.")
    else:
        lines.append(f"الأدمنات ({len(admins)}):")
        for item in admins:
            label = item.get("label") or str(item["id"])
            username = item.get("username") or ""
            lines.append(f"👑 {label} · {item['id']}" + (f" · @{username}" if username else ""))
    lines.append("")
    lines.append("الأدمن يقدر يزيد ويحذف السيشنات ويتحكم في البوت بحال المالك، ولكن ما يقدرش يزيد ولا يحذف أدمن.")
    return "\n".join(lines)


def admins_buttons():
    rows = []
    for item in store.get("admins", []):
        label = item.get("label") or str(item["id"])
        rows.append([Button.inline(f"🗑️ {label}", f"deladmin:{item['id']}".encode())])
    rows.append([Button.inline("⬅️ رجوع", b"home")])
    return rows


def accounts_text():
    if not store["sessions"]:
        return "ما كاين حتى حساب. زيد سيشن بالزر ➕."
    lines = [f"📋 الحسابات ({len(store['sessions'])}):", ""]
    for entry in store["sessions"]:
        alive = "🟢" if entry["key"] in running else "🔴"
        lines.append(f"{alive} {entry.get('label', '?')} · {entry.get('phone', '?')}")
    lines.append("")
    lines.append("🟢 شاعل · 🔴 ما شعلش")
    return "\n".join(lines)


def accounts_buttons():
    rows = []
    for entry in store["sessions"]:
        rows.append([Button.inline(f"🗑️ {entry.get('label', '?')}", f"del:{entry['key']}".encode())])
    rows.append([Button.inline("⬅️ رجوع", b"home")])
    return rows


def file_hash():
    try:
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]
    except Exception:
        return ""


async def send_bot_file(event):
    digest = file_hash()
    if store.get("file_hash") == digest:
        await event.respond("📄 الملف اللي كايخدم دابا هو آخر واحد صيفطت ليك — ما تبدلش.")
        return
    await bot.send_file(event.chat_id, str(Path(__file__)), caption=CHANGE_NOTE)
    store["file_hash"] = digest
    save_store()


async def main():
    global bot
    token = load_token()
    print(f"DATA_DIR {DATA_DIR}", flush=True)
    print(f"BOT_TOKEN_SET {bool(token)} LENGTH {len(token)}", flush=True)
    print(f"TG_API_ID_SET {bool(API_ID)} DIGITS {len(str(API_ID)) if API_ID else 0} TG_API_HASH_SET {bool(API_HASH)} LENGTH {len(API_HASH)}", flush=True)
    if not token:
        print("BOT_TOKEN_MISSING add BOT_TOKEN in FadeHost environment variables", flush=True)
        return
    if not API_ID or not API_HASH:
        print("TG_API_MISSING add TG_API_ID and TG_API_HASH in FadeHost environment variables", flush=True)
        return
    if os.environ.get("PORT"):
        start_health_server()
    asyncio.create_task(traffic_loop())
    bot = TelegramClient(str(DATA_DIR / "session_bot_bot"), API_ID, API_HASH)
    await bot.start(bot_token=token)
    print("bot started", flush=True)

    for entry in list(store["sessions"]):
        await start_userbot(entry)

    @bot.on(events.NewMessage(pattern=r"^/start"))
    async def on_start(event):
        if not is_admin(event.sender_id):
            if not store.get("owner_id"):
                store["owner_id"] = event.sender_id
                save_store()
                await event.respond("✅ انت دابا الأدمن ديال هاد البوت.")
            else:
                await notify(f"⚠️ حساب أجنبي حاول يتحكم فـ البوت: {event.sender_id}")
                await event.respond("هاد البوت خاص بصاحبو.")
                return
        await event.respond(
            "👋 هاد البوت كيدير يوزر بوت لأي حساب تلغرام عندك.\n\n"
            "1. زيد السيشن سترينغ.\n"
            "2. من بعد كتب الأوامر فـ الرسائل المحفوظة ديال داك الحساب.\n"
            "3. الأوامر كتخدم فـ الرسائل المحفوظة ديال داك الحساب.\n\n"
            "`.اوامر` فـ الرسائل المحفوظة باش تشوف الأوامر.",
            buttons=main_keyboard(),
        )

    @bot.on(events.CallbackQuery())
    async def on_button(event):
        if not is_admin(event.sender_id):
            return await event.answer("ماشي عندك.", alert=True)
        data = event.data.decode()
        if data == "admins" or data.startswith("deladmin:"):
            if not is_owner(event.sender_id):
                return await event.answer("غير المالك يقدر يزيد ولا يحذف أدمن.", alert=True)
            if data == "admins":
                pending_admin_input[event.sender_id] = True
                await event.answer()
                await event.edit(admins_text(), buttons=admins_buttons())
            else:
                try:
                    admin_id = int(data.split(":", 1)[1])
                except Exception:
                    return await event.answer("أدمن ما معروفش.", alert=True)
                before = len(store.get("admins", []))
                store["admins"] = [item for item in store.get("admins", []) if int(item["id"]) != admin_id]
                if len(store["admins"]) != before:
                    save_store()
                    pending_admin_input.pop(admin_id, None)
                pending_admin_input[event.sender_id] = True
                await event.answer("تحيد الأدمن" if len(store["admins"]) != before else "ما لقيتش هاد الأدمن")
                await event.edit(admins_text(), buttons=admins_buttons())
        elif data == "add":
            pending_admin_input.pop(event.sender_id, None)
            await event.answer()
            await event.respond("صيفط ليا السيشن سترينغ ديال الحساب.")
        elif data == "list":
            await event.answer()
            await event.respond(accounts_text(), buttons=accounts_buttons())
        elif data == "home":
            pending_admin_input.pop(event.sender_id, None)
            await event.answer()
            await event.edit("👋 زيد سيشن ولا شوف الحسابات:", buttons=main_keyboard())
        elif data == "file":
            await event.answer()
            await send_bot_file(event)
        elif data == "check":
            await event.answer()
            await event.edit("من أشمن حساب نفحص جهات الاتصال؟", buttons=check_keyboard())
        elif data == "delall":
            await event.answer()
            await event.edit("من أشمن حساب نحيّد جهات الاتصال؟", buttons=contacts_keyboard())
        elif data.startswith("cc:"):
            key = data[3:]
            entry = entry_for(key)
            client = running.get(key)
            if not entry or not client:
                return await event.answer("الحساب ماشي شاعل.", alert=True)
            await event.answer("كنفحص…")
            await event.edit(f"⏳ كنفحص جهات الاتصال ديال «{entry.get('label', '?')}»… (شي 20 ثانية)")
            try:
                rows, total = await check_contacts(client)
            except Exception as exc:
                return await event.edit(f"وقف شي حاجة ({type(exc).__name__}).", buttons=main_keyboard())
            if not rows:
                return await event.edit(
                    f"✅ فحصت {total} جهة اتصال فـ «{entry.get('label', '?')}» — ما كاين حتى واحد فيهم فيه رابط ولا قناة.",
                    buttons=main_keyboard(),
                )
            header = f"🔍 «{entry.get('label', '?')}» — {len(rows)} من {total} فيهم رابط ولا قناة:\n\n"
            chunks = []
            current = header
            for row in rows:
                if len(current) + len(row) > 3500:
                    chunks.append(current)
                    current = ""
                current += row + "\n\n"
            chunks.append(current)
            for chunk in chunks:
                await bot.send_message(event.chat_id, chunk, link_preview=False)
            await event.edit(f"✅ سالا الفحص: {len(rows)} من {total}.", buttons=main_keyboard())
        elif data.startswith("dc:"):
            key = data[3:]
            entry = entry_for(key)
            client = running.get(key)
            if not entry or not client:
                return await event.answer("الحساب ماشي شاعل.", alert=True)
            await event.answer()
            try:
                from telethon.tl.functions.contacts import GetContactsRequest
                result = await client(GetContactsRequest(hash=0))
                count = len(result.users)
            except Exception as exc:
                return await event.edit(f"ما قدرتش نجيب اللائحة ({type(exc).__name__}).", buttons=contacts_keyboard())
            await event.edit(
                f"⚠️ غادي نحيّد **{count}** جهة اتصال من «{entry.get('label', '?')}» ({entry.get('phone', '?')}).\n\n"
                f"هادشي ما كايرجعش. متأكد؟",
                buttons=[[Button.inline("✅ نعم، حيّدهم", f"dcyes:{key}".encode())],
                         [Button.inline("❌ لا", b"home")]],
            )
        elif data.startswith("dcyes:"):
            key = data[6:]
            entry = entry_for(key)
            client = running.get(key)
            if not entry or not client:
                return await event.answer("الحساب ماشي شاعل.", alert=True)
            await event.answer("بديت…")
            await event.edit(f"⏳ كنحيّد جهات الاتصال من «{entry.get('label', '?')}»…")
            try:
                removed, total = await delete_contacts(client)
            except Exception as exc:
                return await event.edit(f"وقف شي حاجة ({type(exc).__name__}).", buttons=main_keyboard())
            await event.edit(
                f"✅ تحيدو {removed} من {total} جهة اتصال من «{entry.get('label', '?')}».",
                buttons=main_keyboard(),
            )
        elif data.startswith("del:"):
            key = data[4:]
            entry = entry_for(key)
            if entry:
                client = running.pop(key, None)
                if client:
                    try:
                        state = running_state.pop(key, None)
                        if state:
                            state["on"] = False
                        await client.disconnect()
                    except Exception:
                        pass
                store["sessions"].remove(entry)
                save_store()
            await event.answer("تحيد")
            await event.edit(accounts_text(), buttons=accounts_buttons())

    @bot.on(events.NewMessage(func=lambda e: e.is_private and e.document))
    async def on_document(event):
        if not is_admin(event.sender_id):
            return
        if event.sender_id in pending_admin_input:
            return await event.respond("❌ كنتسنى ID ولا @username ديال الأدمن، ماشي ملف سيشن. صيفط ID ولا @username، ولا ضغط رجوع باش تلغي.", buttons=admins_buttons())
        name = ""
        for attr in getattr(event.document, "attributes", []):
            if hasattr(attr, "file_name"):
                name = attr.file_name or ""
        work = Path("/tmp/sb_upload")
        work.mkdir(exist_ok=True)
        raw = work / (name or "upload.bin")
        try:
            await event.download_media(file=str(raw))
        except Exception as exc:
            return await event.respond(f"❌ ما قدرتش نحمل الملف ({type(exc).__name__}).")
        extract = work / "x"
        candidates = []
        try:
            if name.lower().endswith(".zip"):
                if extract.exists():
                    shutil.rmtree(extract)
                with zipfile.ZipFile(raw) as archive:
                    archive.extractall(extract)
                candidates = [q for q in extract.rglob("*") if q.is_file() and q.suffix.lower() == ".session"]
                if not candidates and any(q.name == "key_datas" or q.name == "tdata" for q in extract.rglob("*")):
                    return await event.respond("❌ هادا tdata (ديال Telegram Desktop) ماشي .session. صيفط ملف .session ولا سيشن سترينغ.")
            elif name.lower().endswith(".session"):
                candidates = [raw]
        except Exception as exc:
            return await event.respond(f"❌ ما قدرتش نحل الملف ({type(exc).__name__}).")
        if not candidates:
            return await event.respond("❌ ما لقيت حتى ملف .session فـ الملف.")
        await event.respond("⏳ كنتحقق من السيشن…")
        reason = ""
        for path in candidates:
            string_session, me, reason = await session_from_file(str(path.with_suffix("")))
            if string_session and me:
                result = await add_session(string_session)
                try:
                    if extract.exists():
                        shutil.rmtree(extract)
                    if raw.exists():
                        raw.unlink()
                    await event.delete()
                except Exception:
                    pass
                return await event.respond(result)
        await event.respond(f"❌ السيشن ماشي مسجلة الدخول ({reason}).")

    @bot.on(events.NewMessage(func=lambda e: e.is_private and e.text and not e.text.startswith("/")))
    async def on_text(event):
        if not is_admin(event.sender_id):
            return
        text = event.text.strip()
        if event.sender_id in pending_admin_input:
            if not is_owner(event.sender_id):
                pending_admin_input.pop(event.sender_id, None)
                return await event.respond("غير المالك يقدر يزيد ولا يحذف أدمن.", buttons=main_keyboard())
            if text in ("إلغاء", "الغاء", "cancel"):
                pending_admin_input.pop(event.sender_id, None)
                return await event.respond("تلغات إضافة الأدمن.", buttons=main_keyboard())
            is_id = bool(re.fullmatch(r"[1-9]\d{0,14}", text))
            is_username = bool(re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{4,31}", text))
            if not is_id and not is_username:
                return await event.respond("❌ هادا ماشي ID ولا @username صحيح. صيفط غير ID رقمي ولا @username ديال الأدمن، ماشي سيشن.", buttons=admins_buttons())
            admin_id = int(text) if is_id else 0
            username = ""
            label = text
            try:
                entity = await bot.get_entity(admin_id if is_id else text)
                if not isinstance(entity, types.User) or getattr(entity, "bot", False):
                    return await event.respond("❌ هادا ماشي حساب شخصي. صيفط ID ولا @username ديال شخص.", buttons=admins_buttons())
                admin_id = int(entity.id)
                username = getattr(entity, "username", "") or ""
                label = " ".join(part for part in [getattr(entity, "first_name", "") or "", getattr(entity, "last_name", "") or ""] if part) or (f"@{username}" if username else str(admin_id))
            except Exception:
                if not is_id:
                    return await event.respond("❌ ما قدرتش نلقى هاد @username. تأكد منو وعاود صيفطو، ولا صيفط ID الرقمي.", buttons=admins_buttons())
                label = str(admin_id)
            if is_owner(admin_id):
                return await event.respond("هادا هو المالك ديجا، ما خاصوش يتزاد أدمن.", buttons=admins_buttons())
            if admin_id in admin_ids():
                return await event.respond("هاد الشخص أدمن ديجا.", buttons=admins_buttons())
            store.setdefault("admins", []).append({"id": admin_id, "username": username, "label": label})
            save_store()
            return await event.respond(f"✅ تزاد الأدمن: {label} · {admin_id}" + (f" · @{username}" if username else "") + "\n\n" + admins_text(), buttons=admins_buttons())
        if len(text) > 100 and " " not in text and re.fullmatch(r"[A-Za-z0-9+/=_\-]+", text):
            try:
                await event.delete()
            except Exception:
                pass
            result = await add_session(text)
            await event.respond(result)
        else:
            await event.respond("إلا بغيتي تزيد سيشن صيفط السيشن سترينغ وحدو.", buttons=main_keyboard())

    try:
        commands = [
            ("start", "بداية"),
            ("accounts", "الحسابات"),
            ("checkcontacts", "فحص جهات الاتصال"),
            ("delcontacts", "حذف جهات الاتصال"),
            ("file", "ملف البوت"),
        ]
        await bot(functions.bots.SetBotCommandsRequest(
            scope=types.BotCommandScopeDefault(),
            lang_code="",
            commands=[types.BotCommand(command=name, description=desc) for name, desc in commands],
        ))
    except Exception as exc:
        print(f"commands failed {type(exc).__name__}", flush=True)

    @bot.on(events.NewMessage(pattern=r"^/accounts"))
    async def on_accounts(event):
        if not is_admin(event.sender_id):
            return
        await event.respond(accounts_text(), buttons=accounts_buttons())

    @bot.on(events.NewMessage(pattern=r"^/checkcontacts"))
    async def on_checkcontacts(event):
        if not is_admin(event.sender_id):
            return
        await event.respond("من أشمن حساب نفحص جهات الاتصال؟", buttons=check_keyboard())

    @bot.on(events.NewMessage(pattern=r"^/delcontacts"))
    async def on_delcontacts(event):
        if not is_admin(event.sender_id):
            return
        await event.respond("من أشمن حساب بغيتي تحيّد جهات الاتصال؟", buttons=contacts_keyboard())

    @bot.on(events.NewMessage(pattern=r"^/file"))
    async def on_file(event):
        if not is_admin(event.sender_id):
            return
        await send_bot_file(event)

    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
