import ast
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import telebot
from telebot import types

BASE = Path(__file__).resolve().parent
DATA_DIR = Path("/data/hosting-bot") if Path("/data").is_dir() and os.access("/data", os.W_OK) else BASE / "hosting_data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_PATH = DATA_DIR / "state.json"
USERS_DIR = DATA_DIR / "users"
USERS_DIR.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB") or 20)
WARN_BOTS = 3
MAX_BOT_RAM_MB = int(os.environ.get("MAX_BOT_RAM_MB") or 150)
MAX_RESTARTS = 5
FALLBACK_RAM_MB = 256
FALLBACK_DISK_MB = 3072
LOW_RAM_MB = 50
LOW_DISK_MB = 300
LOW_TRAFFIC_MB = 100
TRAFFIC_LIMIT_MB = 1024
TRAFFIC_PATH = DATA_DIR / "traffic_usage.json"
BOT_FILE_SENT_PATH = DATA_DIR / "bot_file_sent.json"
RESOURCE_WARN_SECONDS = 1800
LAST_RESOURCE_WARN = {}
LOCK = threading.RLock()
PROCESSES = {}
PENDING_INPUT = {}
PACKAGE_MAP = {
    "telebot": "pyTelegramBotAPI",
    "telegram": "python-telegram-bot",
    "telethon": "telethon",
    "pyrogram": "pyrogram",
    "aiogram": "aiogram",
    "requests": "requests",
    "aiohttp": "aiohttp",
    "psutil": "psutil",
    "PIL": "Pillow",
    "cv2": "opencv-python-headless",
    "bs4": "beautifulsoup4",
    "dotenv": "python-dotenv",
    "Crypto": "pycryptodome",
    "yaml": "PyYAML",
    "flask": "flask",
    "fastapi": "fastapi",
    "uvicorn": "uvicorn",
    "pandas": "pandas",
    "numpy": "numpy",
    "yt_dlp": "yt-dlp",
    "instaloader": "instaloader",
}
ENTRY_NAMES = ["main.py", "bot.py", "all.py", "app.py", "run.py", "index.py"]


def clean(value):
    return "".join(str(value or "").split()).strip("\"'")


try:
    from config import ADMIN_ID as CONFIG_ADMIN_ID
    from config import BOT_TOKEN as CONFIG_TOKEN
except Exception:
    CONFIG_TOKEN = ""
    CONFIG_ADMIN_ID = 0

BOT_TOKEN = clean(os.environ.get("BOT_TOKEN") or CONFIG_TOKEN)
ENV_ADMIN_ID = int(clean(os.environ.get("ADMIN_ID") or CONFIG_ADMIN_ID or 0) or 0)


def default_state():
    return {
        "admin_id": ENV_ADMIN_ID,
        "required_channel": None,
        "users": [],
        "trusted": [],
        "blocked": [],
        "unlimited": [],
        "upload_dates": {},
        "bots": {},
    }


def load_state():
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            state = default_state()
            state.update(data)
            if ENV_ADMIN_ID:
                state["admin_id"] = ENV_ADMIN_ID
            return state
        except Exception:
            pass
    return default_state()


STATE = load_state()


def save_state():
    with LOCK:
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(STATE, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STATE_PATH)


def is_admin(user_id):
    return bool(STATE.get("admin_id")) and int(user_id) == int(STATE["admin_id"])


def is_blocked(user_id):
    return int(user_id) in STATE["blocked"]


def redact(text):
    text = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b", "[TOKEN]", str(text))
    text = re.sub(r"(?i)(api_hash|session|password|token)\s*[:=]\s*\S+", r"\1=[HIDDEN]", text)
    return text


def bot_dir(owner_id, bot_id):
    return USERS_DIR / str(owner_id) / "bots" / bot_id


def bot_meta(bot_id):
    return STATE["bots"].get(bot_id)


def running_count():
    return sum(1 for item in PROCESSES.values() if item["process"].poll() is None)


def is_running(bot_id):
    item = PROCESSES.get(bot_id)
    return bool(item and item["process"].poll() is None)


def status_text(meta):
    if meta["status"] == "pending":
        return "⏳ بانتظار الموافقة"
    if is_running(meta["id"]):
        return "🟢 خدام"
    if meta["status"] == "rejected":
        return "❌ مرفوض"
    return "🔴 واقف"


def safe_name(name):
    name = Path(str(name or "bot.py")).name
    name = re.sub(r"[^\w.\- ]+", "_", name, flags=re.UNICODE).strip()
    return name[:80] or "bot.py"


def find_entry(folder):
    files = [p for p in folder.rglob("*.py") if "deps" not in p.parts and "__pycache__" not in p.parts]
    if not files:
        return None
    for wanted in ENTRY_NAMES:
        matches = sorted([p for p in files if p.name == wanted], key=lambda p: len(p.parts))
        if matches:
            return matches[0]
    if len(files) == 1:
        return files[0]
    return sorted(files, key=lambda p: p.stat().st_size, reverse=True)[0]


def extract_zip(raw_path, folder):
    total = 0
    count = 0
    with zipfile.ZipFile(raw_path) as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.endswith("/"):
                continue
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if not parts or ".." in parts or name.startswith("/"):
                raise ValueError("مسار غير آمن في ZIP")
            if info.external_attr >> 28 == 0o12:
                raise ValueError("روابط رمزية غير مسموحة في ZIP")
            count += 1
            total += info.file_size
            if count > 500 or total > MAX_UPLOAD_MB * 1024 * 1024 * 3:
                raise ValueError("ZIP كبير بزاف")
            target = folder.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, open(target, "wb") as output:
                shutil.copyfileobj(source, output)
    roots = [p for p in folder.iterdir() if p.is_dir()]
    files = [p for p in folder.iterdir() if p.is_file()]
    if len(roots) == 1 and not files:
        inner = roots[0]
        for child in list(inner.iterdir()):
            child.rename(folder / child.name)
        inner.rmdir()


def collect_packages(folder, entry):
    packages = []
    req = None
    for candidate in [folder / "requirements.txt", entry.parent / "requirements.txt"]:
        if candidate.exists():
            req = candidate
            break
    if req:
        for line in req.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("-"):
                continue
            if "://" in line or "@" in line:
                continue
            name = re.split(r"[<>=!~\[\s;]", line)[0].strip()
            if re.fullmatch(r"[A-Za-z0-9_.\-]+", name):
                packages.append(line.split(";")[0].strip())
    if packages:
        return packages
    modules = set()
    for path in folder.rglob("*.py"):
        if "deps" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                modules.add(node.module.split(".")[0])
    local = {p.stem for p in folder.rglob("*.py")}
    for module in sorted(modules):
        if module in sys.stdlib_module_names or module in local:
            continue
        try:
            __import__(module)
            continue
        except Exception:
            pass
        package = PACKAGE_MAP.get(module, module)
        if re.fullmatch(r"[A-Za-z0-9_.\-]+", package):
            packages.append(package)
    return packages


def install_packages(folder, entry, log_path):
    packages = collect_packages(folder, entry)
    if not packages:
        return True, ""
    deps = folder / "deps"
    deps.mkdir(exist_ok=True)
    command = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir", "--target", str(deps)] + packages
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=600, env=child_env(folder))
    except Exception as exc:
        return False, str(exc)
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(redact(result.stdout[-4000:]) + "\n" + redact(result.stderr[-4000:]) + "\n")
    if result.returncode != 0:
        return False, "فشل تثبيت المكتبات: " + ", ".join(packages)
    return True, ""


def child_env(folder):
    env = {}
    for key in ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = str(folder / "deps")
    for key in ("BOT_TOKEN", "ADMIN_ID", "TG_API_ID", "TG_API_HASH"):
        env.pop(key, None)
    return env


def start_bot(bot_id, notify=True):
    with LOCK:
        meta = bot_meta(bot_id)
        if not meta:
            return False, "البوت غير موجود"
        if meta["status"] == "pending":
            return False, "باقي بانتظار موافقة الأدمن"
        if is_running(bot_id):
            return True, "خدام ديجا"
        folder = bot_dir(meta["owner"], bot_id)
        entry = folder / meta["entry"]
        if not entry.exists():
            return False, "ملف التشغيل غير موجود"
        meta["desired"] = True
        meta["status"] = "approved"
        save_state()
    threading.Thread(target=prepare_and_run, args=(bot_id, notify), daemon=True).start()
    return True, "كنجهز وكنشغل البوت..."


def prepare_and_run(bot_id, notify=True):
    meta = bot_meta(bot_id)
    if not meta:
        return
    folder = bot_dir(meta["owner"], bot_id)
    entry = folder / meta["entry"]
    log_path = folder / "log.txt"
    ok, error = install_packages(folder, entry, log_path)
    if not ok:
        with LOCK:
            meta["desired"] = False
            save_state()
        if notify:
            bot.send_message(meta["owner"], f"❌ {meta['name']}\n{error}\nشوف اللوغ من عرض الملفات.")
        return
    with LOCK:
        if not meta.get("desired") or is_running(bot_id):
            return
        log_file = open(log_path, "ab")
        try:
            process = subprocess.Popen(
                [sys.executable, str(entry)],
                cwd=str(entry.parent),
                env=child_env(folder),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            log_file.close()
            meta["desired"] = False
            save_state()
            if notify:
                bot.send_message(meta["owner"], f"❌ ما قدرتش نشغل {meta['name']}: {redact(exc)}")
            return
        PROCESSES[bot_id] = {"process": process, "log_file": log_file, "started": time.time(), "restarts": meta.get("restarts", 0)}
        meta["started_at"] = datetime.now().isoformat(timespec="seconds")
        save_state()
    if notify:
        bot.send_message(meta["owner"], f"✅ تم تشغيل {meta['name']} بنجاح.")
    count = running_count()
    if count >= WARN_BOTS and STATE.get("admin_id"):
        bot.send_message(STATE["admin_id"], f"⚠️ وصلتي {count} بوتات خدامين، RAM تقدر تعمر.\n{format_resources()}\nتقدر توقف أي بوت من عرض كل الملفات.")


def stop_process(bot_id):
    item = PROCESSES.pop(bot_id, None)
    if not item:
        return
    process = item["process"]
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except Exception:
            process.terminate()
        try:
            process.wait(timeout=5)
        except Exception:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except Exception:
                process.kill()
    try:
        item["log_file"].close()
    except Exception:
        pass


def stop_bot(bot_id):
    with LOCK:
        meta = bot_meta(bot_id)
        if meta:
            meta["desired"] = False
            meta["restarts"] = 0
            save_state()
    stop_process(bot_id)


def rss_mb(pid):
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    except Exception:
        pass
    return 0


def read_int_file(path):
    try:
        text = Path(path).read_text().strip()
        if text == "max":
            return None
        return int(text)
    except Exception:
        return None


def dir_size_mb(folder):
    total = 0
    try:
        for path in folder.rglob("*"):
            try:
                if path.is_file() and not path.is_symlink():
                    total += path.stat().st_size
            except Exception:
                pass
    except Exception:
        pass
    return total / 1024 / 1024


def own_rss_mb():
    total = rss_mb(os.getpid())
    with LOCK:
        items = list(PROCESSES.values())
    for item in items:
        try:
            if item["process"].poll() is None:
                total += rss_mb(item["process"].pid)
        except Exception:
            pass
    return total


def traffic_total_bytes():
    total = 0
    try:
        for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
            name, rest = line.split(":", 1)
            if name.strip() == "lo":
                continue
            fields = rest.split()
            total += int(fields[0]) + int(fields[8])
    except Exception:
        return None
    return total


def traffic_today_mb():
    total = traffic_total_bytes()
    if total is None:
        return None
    today = datetime.now(timezone.utc).date().isoformat()
    with LOCK:
        try:
            data = json.loads(TRAFFIC_PATH.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        if data.get("day") != today:
            data = {"day": today, "last_total": total, "used_bytes": 0}
        else:
            last = int(data.get("last_total") or 0)
            delta = total - last if total >= last else total
            data["used_bytes"] = int(data.get("used_bytes") or 0) + max(0, delta)
            data["last_total"] = total
        try:
            tmp = TRAFFIC_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(TRAFFIC_PATH)
        except Exception:
            pass
        return data["used_bytes"] / 1024 / 1024


def resource_snapshot():
    ram_limit = None
    ram_used = None
    ram_approx = False
    for limit_path, used_path in (
        ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    ):
        limit = read_int_file(limit_path)
        used = read_int_file(used_path)
        if limit and used is not None and 0 < limit <= 8 * 1024 * 1024 * 1024:
            ram_limit = limit / 1024 / 1024
            ram_used = used / 1024 / 1024
            break
    if ram_limit is None:
        meminfo = {}
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    meminfo[parts[0].rstrip(":")] = int(parts[1]) / 1024
        except Exception:
            pass
        total = meminfo.get("MemTotal")
        available = meminfo.get("MemAvailable")
        if total and available is not None and total <= 1024:
            ram_limit = total
            ram_used = max(0, total - available)
        else:
            ram_limit = FALLBACK_RAM_MB
            ram_used = min(own_rss_mb(), FALLBACK_RAM_MB)
            ram_approx = True
    disk_approx = False
    try:
        usage = shutil.disk_usage(DATA_DIR)
        if usage.total <= 20 * 1024 * 1024 * 1024:
            disk_limit = usage.total / 1024 / 1024
            disk_used = usage.used / 1024 / 1024
            disk_free = usage.free / 1024 / 1024
        else:
            raise ValueError("host disk")
    except Exception:
        disk_limit = FALLBACK_DISK_MB
        disk_used = min(dir_size_mb(DATA_DIR), FALLBACK_DISK_MB)
        disk_free = max(0, disk_limit - disk_used)
        disk_approx = True
    return {
        "ram_limit": ram_limit,
        "ram_used": ram_used,
        "ram_free": max(0, ram_limit - ram_used),
        "ram_approx": ram_approx,
        "disk_limit": disk_limit,
        "disk_used": disk_used,
        "disk_free": disk_free,
        "disk_approx": disk_approx,
        "traffic": traffic_today_mb(),
        "running": running_count(),
    }


def format_resources(snapshot=None):
    snap = snapshot or resource_snapshot()
    lines = [
        f"Running bots: {snap['running']}",
        f"RAM used: {snap['ram_used']:.0f} MB / {snap['ram_limit']:.0f} MB",
        f"RAM remaining: {snap['ram_free']:.0f} MB",
        f"Disk used: {snap['disk_used']:.0f} MB / {snap['disk_limit']:.0f} MB",
        f"Disk remaining: {snap['disk_free']:.0f} MB",
    ]
    if snap["traffic"] is not None:
        lines.append(f"Traffic used today approx: {snap['traffic']:.1f} MB / {TRAFFIC_LIMIT_MB} MB")
        lines.append(f"Traffic remaining approx: {max(0, TRAFFIC_LIMIT_MB - snap['traffic']):.1f} MB")
        lines.append("Traffic reset: 00:00 UTC")
    if snap["ram_approx"] or snap["disk_approx"]:
        lines.append("Approximate: FadeHost limits 256 MB RAM / 3 GB disk")
    return "\n".join(lines)


def warn_low_resources(snapshot=None):
    if not STATE.get("admin_id"):
        return
    snap = snapshot or resource_snapshot()
    now = time.time()
    warnings = []
    if snap["ram_free"] < LOW_RAM_MB:
        warnings.append("ram")
    if snap["disk_free"] < LOW_DISK_MB:
        warnings.append("disk")
    if snap["traffic"] is not None and TRAFFIC_LIMIT_MB - snap["traffic"] < LOW_TRAFFIC_MB:
        warnings.append("traffic")
    due = [kind for kind in warnings if now - LAST_RESOURCE_WARN.get(kind, 0) >= RESOURCE_WARN_SECONDS]
    if not due:
        return
    for kind in due:
        LAST_RESOURCE_WARN[kind] = now
    try:
        bot.send_message(STATE["admin_id"], "⚠️ المساحة ولا RAM قربات تعمر:\n" + format_resources(snap) + "\nتقدر توقف أي بوت من عرض كل الملفات.")
    except Exception:
        pass


def monitor_loop():
    while True:
        time.sleep(10)
        warn_low_resources()
        with LOCK:
            items = list(PROCESSES.items())
        for bot_id, item in items:
            meta = bot_meta(bot_id)
            if not meta:
                continue
            process = item["process"]
            if process.poll() is None:
                if rss_mb(process.pid) > MAX_BOT_RAM_MB:
                    stop_bot(bot_id)
                    bot.send_message(meta["owner"], f"⛔ توقف {meta['name']} حيت تجاوز حد الذاكرة {MAX_BOT_RAM_MB} MB.")
                continue
            stop_process(bot_id)
            if not meta.get("desired"):
                continue
            restarts = int(meta.get("restarts", 0)) + 1
            meta["restarts"] = restarts
            save_state()
            if restarts > MAX_RESTARTS:
                meta["desired"] = False
                meta["restarts"] = 0
                save_state()
                bot.send_message(meta["owner"], f"❌ {meta['name']} وقف {MAX_RESTARTS} مرات. شوف اللوغ وصلح الخطأ ثم شغلو.")
                continue
            delay = min(120, 5 * (2 ** (restarts - 1)))
            bot.send_message(meta["owner"], f"⚠️ {meta['name']} وقف، غادي نعاود نشغلو بعد {delay} ثانية ({restarts}/{MAX_RESTARTS}).")
            threading.Timer(delay, lambda bid=bot_id: start_bot(bid, notify=False)).start()


def is_subscribed(user_id):
    channel = STATE.get("required_channel")
    if not channel or is_admin(user_id):
        return True
    try:
        member = bot.get_chat_member(channel, user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        return False


def files_markup(user_id):
    markup = types.InlineKeyboardMarkup()
    own = [m for m in STATE["bots"].values() if m["owner"] == user_id]
    markup.row(types.InlineKeyboardButton("رفع ملف 📁", callback_data="upload"))
    markup.row(
        types.InlineKeyboardButton(f"عدد الملفات : {len(own)}", callback_data="files_count"),
        types.InlineKeyboardButton("عرض الملفات", callback_data="show_files"),
    )
    if is_admin(user_id):
        markup.row(types.InlineKeyboardButton("عرض كل الملفات", callback_data="show_all"))
    markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data="back_main"))
    return markup


def blocked_markup():
    markup = types.InlineKeyboardMarkup()
    markup.row(
        types.InlineKeyboardButton("حظر شخص", callback_data="ask_block"),
        types.InlineKeyboardButton("إلغاء حظر", callback_data="ask_unblock"),
    )
    markup.row(types.InlineKeyboardButton("عرض المحظورين", callback_data="show_blocked"))
    markup.row(types.InlineKeyboardButton("مسح المحظورين", callback_data="clear_blocked"))
    markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data="back_main"))
    return markup


def limits_markup():
    markup = types.InlineKeyboardMarkup()
    markup.row(
        types.InlineKeyboardButton("بلا حدود", callback_data="ask_unlimited"),
        types.InlineKeyboardButton("إلغاء بلا حدود", callback_data="ask_cancel_unlimited"),
    )
    markup.row(types.InlineKeyboardButton("عرض بلا حدود", callback_data="show_unlimited"))
    markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data="back_main"))
    return markup


def trusted_markup():
    markup = types.InlineKeyboardMarkup()
    markup.row(types.InlineKeyboardButton("إضافة موثوق", callback_data="ask_trusted"))
    markup.row(
        types.InlineKeyboardButton("عرض الموثوقين", callback_data="show_trusted"),
        types.InlineKeyboardButton("إزالة موثوق", callback_data="ask_remove_trusted"),
    )
    markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data="back_main"))
    return markup


def subscription_markup():
    markup = types.InlineKeyboardMarkup()
    markup.row(types.InlineKeyboardButton("اضف اشتراك إجباري", callback_data="ask_subscription"))
    markup.row(types.InlineKeyboardButton("مسح قناة الاشتراك", callback_data="delete_subscription"))
    markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data="back_main"))
    return markup


def stats_markup():
    markup = types.InlineKeyboardMarkup()
    markup.row(types.InlineKeyboardButton("إحصائيات البوت", callback_data="bot_stats"))
    markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data="back_main"))
    return markup


def build_bot_file_zip():
    source = (BASE / "hosting_bot.py").read_text(encoding="utf-8")
    source = re.sub(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b", "[TOKEN]", source)
    requirements_path = BASE / "requirements.txt"
    requirements = requirements_path.read_text(encoding="utf-8") if requirements_path.exists() else "pyTelegramBotAPI\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in (
            ("hosting-bot/hosting_bot.py", source),
            ("hosting-bot/config.py", 'BOT_TOKEN = ""\nADMIN_ID = 0\n'),
            ("hosting-bot/requirements.txt", requirements),
        ):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, content)
    return buffer.getvalue()


def load_bot_file_sent():
    if BOT_FILE_SENT_PATH.exists():
        try:
            data = json.loads(BOT_FILE_SENT_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def send_bot_file(chat_id, user_id, message_id=None):
    raw = build_bot_file_zip()
    digest = hashlib.sha256(raw).hexdigest()
    with LOCK:
        sent = load_bot_file_sent()
        if sent.get(str(user_id)) == digest:
            edit_or_send(chat_id, message_id, "راه فايت صيفطتها ليك", back_markup("back_main"))
            return
    document = io.BytesIO(raw)
    document.name = "hosting-bot.zip"
    bot.send_document(chat_id, document)
    with LOCK:
        sent = load_bot_file_sent()
        sent[str(user_id)] = digest
        tmp = BOT_FILE_SENT_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(sent), encoding="utf-8")
        tmp.replace(BOT_FILE_SENT_PATH)


def main_markup(user_id):
    markup = types.InlineKeyboardMarkup()
    markup.row(types.InlineKeyboardButton("📁 الملفات", callback_data="files_menu"))
    if is_admin(user_id):
        markup.row(types.InlineKeyboardButton("🚫 المحظورين", callback_data="blocked_menu"))
        markup.row(types.InlineKeyboardButton("♾️ الحدود", callback_data="limits_menu"))
        markup.row(types.InlineKeyboardButton("⭐ الموثوقين", callback_data="trusted_menu"))
        markup.row(types.InlineKeyboardButton("🔗 الاشتراك الإجباري", callback_data="subscription_menu"))
        markup.row(types.InlineKeyboardButton("📊 الرام والمساحة", callback_data="resources"))
        markup.row(types.InlineKeyboardButton("📈 إحصائيات البوت", callback_data="stats_menu"))
        markup.row(types.InlineKeyboardButton("📄 ملف البوت", callback_data="bot_file"))
    return markup


def bot_markup(meta, viewer_id, scope=None, page=0):
    markup = types.InlineKeyboardMarkup()
    bot_id = meta["id"]
    suffix = f":{scope}:{page}:{bot_id}" if scope else f":{bot_id}"
    if meta["status"] == "pending" and is_admin(viewer_id):
        markup.row(
            types.InlineKeyboardButton("قبول ✅", callback_data=f"accept{suffix}"),
            types.InlineKeyboardButton("رفض ❌", callback_data=f"reject{suffix}"),
        )
    markup.row(
        types.InlineKeyboardButton("تشغيل ▶️", callback_data=f"start{suffix}"),
        types.InlineKeyboardButton("إيقاف ⏸️", callback_data=f"stop{suffix}"),
    )
    markup.row(
        types.InlineKeyboardButton("إعادة تشغيل 🔄", callback_data=f"restart{suffix}"),
        types.InlineKeyboardButton("اللوغ 📄", callback_data=f"logs{suffix}"),
    )
    markup.row(types.InlineKeyboardButton("حذف الملف 🗑️", callback_data=f"delete{suffix}"))
    if scope:
        markup.row(types.InlineKeyboardButton("⬅️ رجوع للقائمة", callback_data=f"files_list:{scope}:{page}"))
    else:
        markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data="files_menu"))
    return markup


def can_manage(user_id, meta):
    return is_admin(user_id) or meta["owner"] == user_id


FILES_PER_PAGE = 10


def edit_or_send(chat_id, message_id, text, markup):
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
            return
        except Exception as error:
            if "not modified" in str(error).lower():
                return
    bot.send_message(chat_id, text, reply_markup=markup)


def bots_for(user_id, scope):
    return [m for m in STATE["bots"].values() if scope == "all" or m["owner"] == user_id]


def files_list_view(user_id, scope, page):
    bots = bots_for(user_id, scope)
    pages = max(1, (len(bots) + FILES_PER_PAGE - 1) // FILES_PER_PAGE)
    page = min(max(0, page), pages - 1)
    markup = types.InlineKeyboardMarkup()
    for meta in bots[page * FILES_PER_PAGE:(page + 1) * FILES_PER_PAGE]:
        mark = "🟢" if is_running(meta["id"]) else "🔴"
        markup.row(types.InlineKeyboardButton(f"{mark} {meta['name']}", callback_data=f"file_open:{scope}:{page}:{meta['id']}"))
    if len(bots) > FILES_PER_PAGE:
        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("◀️ Previous", callback_data=f"files_list:{scope}:{page - 1}"))
        if page < pages - 1:
            nav.append(types.InlineKeyboardButton("Next ▶️", callback_data=f"files_list:{scope}:{page + 1}"))
        markup.row(*nav)
    markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data="files_back"))
    title = "📁 كل الملفات" if scope == "all" else "📁 الملفات"
    text = f"{title}: {len(bots)}"
    if pages > 1:
        text += f"\nصفحة {page + 1}/{pages}"
    if not bots:
        text += "\nلا توجد ملفات."
    return text, markup, page


def show_bots(chat_id, user_id, all_bots=False, page=0, message_id=None):
    scope = "all" if all_bots else "own"
    text, markup, page = files_list_view(user_id, scope, page)
    edit_or_send(chat_id, message_id, text, markup)
    return page


PEOPLE_KINDS = {
    "blocked": ("🚫 المحظورين", "🚫", "إلغاء حظر"),
    "trusted": ("⭐ الموثوقين", "⭐", "إزالة موثوق"),
    "unlimited": ("♾️ بلا حدود", "♾️", "إلغاء بلا حدود"),
}


def back_markup(callback_data):
    markup = types.InlineKeyboardMarkup()
    markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data=callback_data))
    return markup


def people_list_view(kind, page):
    title, mark, remove_label = PEOPLE_KINDS[kind]
    people = list(STATE[kind])
    pages = max(1, (len(people) + FILES_PER_PAGE - 1) // FILES_PER_PAGE)
    page = min(max(0, page), pages - 1)
    markup = types.InlineKeyboardMarkup()
    for person_id in people[page * FILES_PER_PAGE:(page + 1) * FILES_PER_PAGE]:
        markup.row(types.InlineKeyboardButton(f"{mark} {person_id}", callback_data=f"person_open:{kind}:{page}:{person_id}"))
    if len(people) > FILES_PER_PAGE:
        nav = []
        if page > 0:
            nav.append(types.InlineKeyboardButton("◀️ Previous", callback_data=f"people_list:{kind}:{page - 1}"))
        if page < pages - 1:
            nav.append(types.InlineKeyboardButton("Next ▶️", callback_data=f"people_list:{kind}:{page + 1}"))
        markup.row(*nav)
    markup.row(types.InlineKeyboardButton("⬅️ رجوع", callback_data=f"people_back:{kind}"))
    text = f"{title}: {len(people)}"
    if pages > 1:
        text += f"\nصفحة {page + 1}/{pages}"
    if not people:
        text += "\nلا يوجد."
    return text, markup, page


def show_people(chat_id, kind, page=0, message_id=None):
    text, markup, page = people_list_view(kind, page)
    edit_or_send(chat_id, message_id, text, markup)
    return page


def person_view(kind, person_id, page):
    title, mark, remove_label = PEOPLE_KINDS[kind]
    markup = types.InlineKeyboardMarkup()
    markup.row(types.InlineKeyboardButton(remove_label, callback_data=f"person_remove:{kind}:{page}:{person_id}"))
    markup.row(types.InlineKeyboardButton("⬅️ رجوع للقائمة", callback_data=f"people_list:{kind}:{page}"))
    return f"{title}\n{mark} {person_id}", markup


def submenu_view(kind):
    if kind == "blocked":
        return "🚫 المحظورين", blocked_markup()
    if kind == "trusted":
        return "⭐ الموثوقين", trusted_markup()
    return "♾️ الحدود", limits_markup()


def bot_text(meta, scope=None):
    text = f"{meta['name']}\nالحالة: {status_text(meta)}"
    if scope == "all":
        text += f"\nالمستخدم: {meta['owner']}"
    return text


def ask_input(chat_id, user_id, action, prompt, message_id=None, back_callback="back_main"):
    PENDING_INPUT[user_id] = action
    edit_or_send(chat_id, message_id, prompt, back_markup(back_callback))


def handle_admin_input(message):
    action = PENDING_INPUT.pop(message.from_user.id, None)
    if not action:
        return False
    text = (message.text or "").strip()
    if action == "subscription":
        STATE["required_channel"] = text or None
        save_state()
        bot.reply_to(message, f"تم تعيين قناة الاشتراك الإجباري : {text}")
        return True
    try:
        target = int(text)
    except Exception:
        bot.reply_to(message, "يرجى إدخال معرف مستخدم صحيح.")
        return True
    lists = {
        "block": ("blocked", True, "تم حظر المستخدم"),
        "unblock": ("blocked", False, "تم إلغاء حظر المستخدم"),
        "unlimited": ("unlimited", True, "تم تفعيل اشتراك بلا حدود للمستخدم"),
        "cancel_unlimited": ("unlimited", False, "تم إلغاء اشتراك بلا حدود للمستخدم"),
        "trusted": ("trusted", True, "تم إضافة المستخدم كموثوق"),
        "remove_trusted": ("trusted", False, "تم إزالة المستخدم من الموثوقين"),
    }
    key, add, label = lists[action]
    if add and target not in STATE[key]:
        STATE[key].append(target)
    if not add and target in STATE[key]:
        STATE[key].remove(target)
    save_state()
    bot.reply_to(message, f"{label} {target}.")
    return True


if not BOT_TOKEN:
    print("BOT_TOKEN_MISSING add BOT_TOKEN in environment variables", flush=True)
    raise SystemExit(1)

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
print(f"DATA_DIR {DATA_DIR}", flush=True)
print(f"BOT_TOKEN_SET True LENGTH {len(BOT_TOKEN)} ADMIN_SET {bool(STATE.get('admin_id'))}", flush=True)


@bot.message_handler(commands=["start"])
def start(message):
    user_id = message.from_user.id
    if is_blocked(user_id):
        bot.reply_to(message, "تم حظرك من استخدام هذا البوت.")
        return
    if not STATE.get("admin_id"):
        STATE["admin_id"] = user_id
        save_state()
        bot.send_message(message.chat.id, "✅ أنت دابا الأدمن ديال هاد البوت.")
    if not is_subscribed(user_id):
        bot.send_message(message.chat.id, f"يجب عليك الاشتراك في القناة أولاً: {STATE['required_channel']}")
        return
    if user_id not in STATE["users"]:
        STATE["users"].append(user_id)
        save_state()
    bot.send_message(message.chat.id, "مرحبًا بك في بوت رفع وتشغيل ملفات بايثون.\nارفع ملف .py أو .zip فيه بوت توكن أو يوزربوت.", reply_markup=main_markup(user_id))


@bot.message_handler(content_types=["document"])
def handle_file(message):
    user_id = message.from_user.id
    if is_blocked(user_id):
        bot.reply_to(message, "تم حظرك من استخدام هذا البوت.")
        return
    if not is_subscribed(user_id):
        bot.reply_to(message, f"يجب عليك الاشتراك في القناة أولاً: {STATE['required_channel']}")
        return
    document = message.document
    name = safe_name(document.file_name)
    if not name.lower().endswith((".py", ".zip")):
        bot.reply_to(message, "❌ صيفط غير ملف .py أو .zip.")
        return
    if document.file_size and document.file_size > MAX_UPLOAD_MB * 1024 * 1024:
        bot.reply_to(message, f"❌ الملف أكبر من {MAX_UPLOAD_MB} MB.")
        return
    today = datetime.now().date().isoformat()
    privileged = is_admin(user_id) or user_id in STATE["unlimited"] or user_id in STATE["trusted"]
    if not privileged and STATE["upload_dates"].get(str(user_id)) == today:
        bot.reply_to(message, "لا يمكنك رفع أكثر من ملف واحد في اليوم.")
        return
    bot_id = uuid.uuid4().hex[:10]
    folder = bot_dir(user_id, bot_id)
    folder.mkdir(parents=True, exist_ok=True)
    try:
        file_info = bot.get_file(document.file_id)
        raw = bot.download_file(file_info.file_path)
        if len(raw) > MAX_UPLOAD_MB * 1024 * 1024:
            raise ValueError("الملف كبير بزاف")
        if name.lower().endswith(".zip"):
            raw_path = folder / "_upload.zip"
            raw_path.write_bytes(raw)
            extract_zip(raw_path, folder)
            raw_path.unlink(missing_ok=True)
        else:
            (folder / name).write_bytes(raw)
        entry = find_entry(folder)
        if not entry:
            raise ValueError("ما لقيت حتى ملف .py")
        compile(entry.read_text(encoding="utf-8", errors="strict"), entry.name, "exec")
        meta = {
            "id": bot_id,
            "owner": user_id,
            "name": name,
            "entry": str(entry.relative_to(folder)),
            "status": "approved" if privileged else "pending",
            "desired": False,
            "restarts": 0,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
        with LOCK:
            STATE["bots"][bot_id] = meta
            if not privileged:
                STATE["upload_dates"][str(user_id)] = today
            save_state()
        (folder / "log.txt").write_text("", encoding="utf-8")
        if privileged:
            bot.reply_to(message, f"تم رفع ملف بوتك بنجاح ✅\nاسم الملف: {name}")
            ok, text = start_bot(bot_id)
            bot.send_message(message.chat.id, text)
        else:
            bot.reply_to(message, f"تم رفع ملف بوتك بنجاح ✅\nاسم الملف: {name}\nبانتظار موافقة المشرف لتشغيله.")
            if STATE.get("admin_id"):
                bot.send_message(
                    STATE["admin_id"],
                    f"تم رفع ملف جديد\nالمستخدم: {user_id}\nاسم الملف: {name}\nملف التشغيل: {meta['entry']}",
                    reply_markup=bot_markup(meta, STATE["admin_id"]),
                )
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        bot.reply_to(message, f"❌ حدث خطأ: {redact(exc)}")


@bot.callback_query_handler(func=lambda call: True)
def callbacks(call):
    user_id = call.from_user.id
    data = call.data or ""
    if is_blocked(user_id):
        bot.answer_callback_query(call.id, "تم حظرك من استخدام هذا البوت.")
        return
    if ":" in data:
        parts = data.split(":")
        action = parts[0]
        chat_id = call.message.chat.id
        message_id = call.message.message_id
        if action == "files_list" and len(parts) == 3 and parts[1] in ("own", "all"):
            scope = parts[1]
            if scope == "all" and not is_admin(user_id):
                bot.answer_callback_query(call.id, "ليس لديك صلاحيات.")
                return
            try:
                page = int(parts[2])
            except Exception:
                page = 0
            show_bots(chat_id, user_id, all_bots=scope == "all", page=page, message_id=message_id)
            bot.answer_callback_query(call.id)
            return
        if action in ("people_list", "people_back", "person_open", "person_remove"):
            if not is_admin(user_id):
                bot.answer_callback_query(call.id, "ليس لديك صلاحيات.")
                return
            kind = parts[1] if len(parts) > 1 else ""
            if kind not in PEOPLE_KINDS:
                bot.answer_callback_query(call.id, "ليس لديك صلاحيات.")
                return
            if action == "people_back":
                PENDING_INPUT.pop(user_id, None)
                text, markup = submenu_view(kind)
                edit_or_send(chat_id, message_id, text, markup)
                bot.answer_callback_query(call.id)
                return
            try:
                page = int(parts[2])
            except Exception:
                page = 0
            if action == "people_list":
                show_people(chat_id, kind, page=page, message_id=message_id)
                bot.answer_callback_query(call.id)
                return
            try:
                person_id = int(parts[3])
            except Exception:
                bot.answer_callback_query(call.id, "ليس لديك صلاحيات.")
                return
            if action == "person_open":
                text, markup = person_view(kind, person_id, page)
                edit_or_send(chat_id, message_id, text, markup)
                bot.answer_callback_query(call.id)
                return
            if person_id in STATE[kind]:
                STATE[kind].remove(person_id)
                save_state()
            bot.answer_callback_query(call.id, "تمت الإزالة.")
            show_people(chat_id, kind, page=page, message_id=message_id)
            return
        scope = None
        page = 0
        if len(parts) == 4 and parts[1] in ("own", "all"):
            scope = parts[1]
            try:
                page = int(parts[2])
            except Exception:
                page = 0
            bot_id = parts[3]
        elif len(parts) == 2:
            bot_id = parts[1]
        else:
            bot.answer_callback_query(call.id, "ما عندكش صلاحية على هاد الملف.")
            return
        if scope == "all" and not is_admin(user_id):
            bot.answer_callback_query(call.id, "ليس لديك صلاحيات.")
            return
        meta = bot_meta(bot_id)
        if not meta or not can_manage(user_id, meta):
            bot.answer_callback_query(call.id, "ما عندكش صلاحية على هاد الملف.")
            return
        if action == "file_open":
            edit_or_send(chat_id, message_id, bot_text(meta, scope), bot_markup(meta, user_id, scope, page))
            bot.answer_callback_query(call.id)
            return
        if action in ("accept", "reject"):
            if not is_admin(user_id):
                bot.answer_callback_query(call.id, "ليس لديك صلاحيات.")
                return
            if action == "accept":
                meta["status"] = "approved"
                save_state()
                bot.answer_callback_query(call.id, "✅ تم قبول الملف.")
                ok, text = start_bot(bot_id)
                bot.send_message(meta["owner"], f"✅ تم قبول {meta['name']}.\n{text}")
            else:
                meta["status"] = "rejected"
                meta["desired"] = False
                save_state()
                bot.answer_callback_query(call.id, "❌ تم رفض الملف.")
                bot.send_message(meta["owner"], f"❌ تم رفض ملفك {meta['name']} من قبل المشرف.")
            edit_or_send(chat_id, message_id, bot_text(meta, scope), bot_markup(meta, user_id, scope, page))
            return
        if action == "start":
            ok, text = start_bot(bot_id)
            bot.answer_callback_query(call.id, text)
        elif action == "stop":
            stop_bot(bot_id)
            bot.answer_callback_query(call.id, "تم إيقاف البوت.")
        elif action == "restart":
            stop_bot(bot_id)
            meta["restarts"] = 0
            save_state()
            ok, text = start_bot(bot_id)
            bot.answer_callback_query(call.id, text)
        elif action == "logs":
            log_path = bot_dir(meta["owner"], bot_id) / "log.txt"
            text = log_path.read_text(encoding="utf-8", errors="ignore")[-3500:] if log_path.exists() else ""
            bot.send_message(chat_id, redact(text) or "اللوغ خاوي.")
            bot.answer_callback_query(call.id)
            return
        elif action == "delete":
            stop_bot(bot_id)
            shutil.rmtree(bot_dir(meta["owner"], bot_id), ignore_errors=True)
            with LOCK:
                STATE["bots"].pop(bot_id, None)
                save_state()
            bot.answer_callback_query(call.id, "تم حذف الملف من الاستضافة.")
            if scope:
                show_bots(chat_id, user_id, all_bots=scope == "all", page=page, message_id=message_id)
            else:
                edit_or_send(chat_id, message_id, "📁 الملفات", files_markup(user_id))
            return
        else:
            bot.answer_callback_query(call.id, "ما عندكش صلاحية على هاد الملف.")
            return
        edit_or_send(chat_id, message_id, bot_text(meta, scope), bot_markup(meta, user_id, scope, page))
        return
    chat_id = call.message.chat.id
    message_id = call.message.message_id
    if data in ("files_menu", "blocked_menu", "limits_menu", "trusted_menu", "subscription_menu", "stats_menu", "back_main"):
        PENDING_INPUT.pop(user_id, None)
    if data == "files_menu":
        edit_or_send(chat_id, message_id, "📁 الملفات", files_markup(user_id))
        bot.answer_callback_query(call.id)
    elif data == "blocked_menu" and is_admin(user_id):
        edit_or_send(chat_id, message_id, "🚫 المحظورين", blocked_markup())
        bot.answer_callback_query(call.id)
    elif data == "limits_menu" and is_admin(user_id):
        edit_or_send(chat_id, message_id, "♾️ الحدود", limits_markup())
        bot.answer_callback_query(call.id)
    elif data == "trusted_menu" and is_admin(user_id):
        edit_or_send(chat_id, message_id, "⭐ الموثوقين", trusted_markup())
        bot.answer_callback_query(call.id)
    elif data == "subscription_menu" and is_admin(user_id):
        edit_or_send(chat_id, message_id, "🔗 الاشتراك الإجباري", subscription_markup())
        bot.answer_callback_query(call.id)
    elif data == "stats_menu" and is_admin(user_id):
        edit_or_send(chat_id, message_id, "📈 إحصائيات البوت", stats_markup())
        bot.answer_callback_query(call.id)
    elif data == "back_main":
        edit_or_send(chat_id, message_id, "مرحبًا بك في بوت رفع وتشغيل ملفات بايثون.\nارفع ملف .py أو .zip فيه بوت توكن أو يوزربوت.", main_markup(user_id))
        bot.answer_callback_query(call.id)
    elif data == "upload":
        edit_or_send(chat_id, message_id, "ارسل الملف الآن (.py أو .zip).", back_markup("files_back"))
        bot.answer_callback_query(call.id)
    elif data == "files_count":
        own = [m for m in STATE["bots"].values() if m["owner"] == user_id]
        bot.answer_callback_query(call.id, f"عدد الملفات المرفوعة: {len(own)}")
    elif data == "show_files":
        show_bots(chat_id, user_id, message_id=message_id)
        bot.answer_callback_query(call.id)
    elif data == "show_all" and is_admin(user_id):
        show_bots(chat_id, user_id, all_bots=True, message_id=message_id)
        bot.answer_callback_query(call.id)
    elif data == "files_back":
        PENDING_INPUT.pop(user_id, None)
        edit_or_send(chat_id, message_id, "📁 الملفات", files_markup(user_id))
        bot.answer_callback_query(call.id)
    elif data == "resources" and is_admin(user_id):
        edit_or_send(chat_id, message_id, "📊 الرام والمساحة\n" + format_resources() + "\nملاحظة: الرام والمساحة ما كيتصفروش من البوت. الرام كتخوى ملي توقف البوتات، والمساحة ملي تحذف الملفات.", back_markup("back_main"))
        bot.answer_callback_query(call.id)
    elif data == "bot_file" and is_admin(user_id):
        send_bot_file(chat_id, user_id, message_id=message_id)
        bot.answer_callback_query(call.id)
    elif data == "bot_stats" and is_admin(user_id):
        edit_or_send(chat_id, message_id, f"المستخدمين: {len(STATE['users'])} | الملفات: {len(STATE['bots'])}\n" + format_resources(), back_markup("stats_menu"))
        bot.answer_callback_query(call.id)
    elif data == "show_blocked" and is_admin(user_id):
        show_people(chat_id, "blocked", message_id=message_id)
        bot.answer_callback_query(call.id)
    elif data == "show_trusted" and is_admin(user_id):
        show_people(chat_id, "trusted", message_id=message_id)
        bot.answer_callback_query(call.id)
    elif data == "show_unlimited" and is_admin(user_id):
        show_people(chat_id, "unlimited", message_id=message_id)
        bot.answer_callback_query(call.id)
    elif data == "clear_blocked" and is_admin(user_id):
        STATE["blocked"] = []
        save_state()
        edit_or_send(chat_id, message_id, "🚫 المحظورين", blocked_markup())
        bot.answer_callback_query(call.id, "تم مسح قائمة المحظورين.")
    elif data == "delete_subscription" and is_admin(user_id):
        STATE["required_channel"] = None
        save_state()
        edit_or_send(chat_id, message_id, "🔗 الاشتراك الإجباري", subscription_markup())
        bot.answer_callback_query(call.id, "تم مسح قناة الاشتراك الإجباري.")
    elif data.startswith("ask_") and is_admin(user_id):
        action = data[4:]
        prompts = {
            "block": "يرجى إرسال معرف المستخدم الذي تريد حظره.",
            "unblock": "يرجى إرسال معرف المستخدم الذي تريد إلغاء حظره.",
            "unlimited": "يرجى إرسال معرف المستخدم الذي تريد تفعيل اشتراك بلا حدود له.",
            "cancel_unlimited": "يرجى إرسال معرف المستخدم الذي تريد إلغاء اشتراك بلا حدود له.",
            "trusted": "يرجى إرسال معرف المستخدم الذي تريد إضافته كموثوق.",
            "remove_trusted": "يرجى إرسال معرف المستخدم الذي تريد إزالته من الموثوقين.",
            "subscription": "أرسل معرف أو رابط القناة (@channel).",
        }
        backs = {
            "block": "blocked_menu",
            "unblock": "blocked_menu",
            "unlimited": "limits_menu",
            "cancel_unlimited": "limits_menu",
            "trusted": "trusted_menu",
            "remove_trusted": "trusted_menu",
            "subscription": "subscription_menu",
        }
        if action in prompts:
            ask_input(chat_id, user_id, action, prompts[action], message_id=message_id, back_callback=backs[action])
            bot.answer_callback_query(call.id)
        else:
            bot.answer_callback_query(call.id, "ليس لديك صلاحيات لتنفيذ هذا الأمر.")
    else:
        bot.answer_callback_query(call.id, "ليس لديك صلاحيات لتنفيذ هذا الأمر.")


@bot.message_handler(func=lambda message: message.from_user.id in PENDING_INPUT)
def pending_handler(message):
    if is_admin(message.from_user.id):
        handle_admin_input(message)


def setup_menu():
    try:
        bot.set_my_commands([types.BotCommand("start", "فتح اللوحة الرئيسية")])
        print("menu commands set", flush=True)
    except Exception as error:
        print(f"menu commands failed {type(error).__name__}", flush=True)
    try:
        if hasattr(bot, "set_chat_menu_button") and hasattr(types, "MenuButtonCommands"):
            bot.set_chat_menu_button(menu_button=types.MenuButtonCommands())
            print("menu button set", flush=True)
    except Exception as error:
        print(f"menu button failed {type(error).__name__}", flush=True)


if __name__ == "__main__":
    setup_menu()
    threading.Thread(target=monitor_loop, daemon=True).start()
    for meta in list(STATE["bots"].values()):
        if meta.get("desired") and meta.get("status") == "approved":
            start_bot(meta["id"], notify=False)
    print("hosting bot started", flush=True)
    bot.infinity_polling(timeout=30, long_polling_timeout=20)
