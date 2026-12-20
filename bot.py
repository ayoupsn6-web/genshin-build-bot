import asyncio
import io
import logging
import math
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx

import guide_link
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("build-bot")

# ----------------------------------------------------------------------
# الإعدادات
# ----------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_PG = bool(DATABASE_URL)
PH = "%s" if USE_PG else "?"

# آيديات الأدمن (تلجرام) مفصولة بفاصلة، مثال: 123456789,987654321
ADMIN_IDS = {
    int(x)
    for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",")
    if x.isdigit()
}

# القروب الوحيد المسموح فيه استخدام البوت بشكل افتراضي (يوزر القروب بدون @)
MAIN_GROUP = os.getenv("MAIN_GROUP", "Genshin3rp").lstrip("@").strip()
MAIN_GROUP_ID = os.getenv("MAIN_GROUP_ID", "").strip()  # اختياري إذا القروب بدون يوزر
GROUP_LINK = f"https://t.me/{MAIN_GROUP}"
GROUP_NOTICE = (
    "هذا البوت خاص بقروب جنشن عرب 🔒\n"
    "إذا تبون تستخدمونه ادخلوا القروب 👇"
)
_grp_cache = {}  # chat_id(str) -> 1 مفعّل / 0 معطّل
_notice_ts = {}
ENKA_URL = "https://enka.network/api/uid/{uid}"
ENKA_UI = "https://enka.network/ui/{icon}.png"
STORE_BASE = "https://raw.githubusercontent.com/EnkaNetwork/API-docs/master/store/"
EXTRA_AVATARS_URL = "https://gi.yatta.moe/api/v2/en/avatar"
NAMECARDS_URL = STORE_BASE + "namecards.json"
# مصادر إضافية لقائمة الأفاتارات (تنحدث أسرع من Enka). إذا واحد وقف يكمل الباقي.
PFPS_EXTRA_URLS = [
    "https://gitlab.com/Dimbreath/AnimeGameData/-/raw/master/ExcelBinOutput/ProfilePictureExcelConfigData.json",
    "https://raw.githubusercontent.com/DGP-Studio/Snap.Metadata/main/Genshin/EN/ProfilePicture.json",
]
WEAPONS_URL = "https://gi.yatta.moe/api/v2/en/weapon"
USER_AGENT = "genshin-build-telegram-bot/1.0"

PROFILE_TTL = 60  # ثواني
CARDS_TTL = 600  # 10 دقائق
MAX_CARD_CACHE = 20
STORE_TTL = 3600  # تحديث بيانات الأسماء كل ساعة

# أسماء يدوية ثابتة في الكود (اختياري). الأفضل تستخدم /setname من تلجرام.
EXTRA_NAMES = {}
# أسماء يدوية لأسلحة جديدة: رقم السلاح -> الاسم
EXTRA_WEAPONS = {}
_last_force = [0.0]
HAKUSH_CHARS_URL = "https://api.hakush.in/gi/data/character.json"
# شخصيات جديدة ما وصلت للمصادر بعد: رقم -> الاسم/العنصر/أسماء محتملة للأيقونة.
# تقدر تضيف سطر جديد هنا لأي شخصية تنزل مع التحديث.
BUILTIN_CHARS = {
    "10000149": {"name": "Anastasya", "element": "Ice", "icons": ["Anastasya", "Tsaritsa"]},
}

# تعديلات الأدمن: رقم الشخصية -> {"name": ..., "splash": bytes}
_custom = {}

UID_RE = re.compile(r"^\d{9,10}$")
ACCOUNT_WORDS = {"حسابي", "حسابى", "حساب", "myaccount"}


# ----------------------------------------------------------------------
# قاعدة البيانات (ربط UID بحساب تلجرام + تعديلات الشخصيات + الردود)
# ----------------------------------------------------------------------
def _connect():
    if USE_PG:
        import psycopg

        return psycopg.connect(DATABASE_URL, autocommit=True)
    import sqlite3

    return sqlite3.connect(os.getenv("SQLITE_PATH", "bindings.db"))


def db_run(sql, params=(), fetch=False):
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        row = cur.fetchone() if fetch else None
        if not USE_PG:
            conn.commit()
        return row
    finally:
        conn.close()


def db_all(sql, params=()):
    """يرجع كل الصفوف"""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        return cur.fetchall()
    finally:
        conn.close()


def init_db():
    db_run(
        "CREATE TABLE IF NOT EXISTS bindings ("
        "user_id BIGINT PRIMARY KEY, uid TEXT NOT NULL)"
    )
    # جدول الحسابات المتعددة (كل مستخدم يقدر يربط أكثر من UID)
    db_run(
        "CREATE TABLE IF NOT EXISTS accounts ("
        "user_id BIGINT NOT NULL, uid TEXT NOT NULL, "
        "added_at BIGINT NOT NULL DEFAULT 0, PRIMARY KEY (user_id, uid))"
    )
    blob = "BYTEA" if USE_PG else "BLOB"
    db_run(
        "CREATE TABLE IF NOT EXISTS custom_chars ("
        f"avatar_id TEXT PRIMARY KEY, name TEXT, splash {blob})"
    )
    db_run(
        "CREATE TABLE IF NOT EXISTS replies ("
        "word TEXT PRIMARY KEY, kind TEXT NOT NULL, file_id TEXT, body TEXT)"
    )
    db_run(
        "CREATE TABLE IF NOT EXISTS seen_chars (avatar_id TEXT PRIMARY KEY)"
    )
    for col, typ in (("element", "TEXT"), ("frame", blob), ("bg", "TEXT")):
        try:
            ine = "IF NOT EXISTS " if USE_PG else ""
            db_run(f"ALTER TABLE custom_chars ADD COLUMN {ine}{col} {typ}")
        except Exception:
            pass  # العمود موجود من قبل
    db_run(
        "CREATE TABLE IF NOT EXISTS bot_groups ("
        "chat_id TEXT PRIMARY KEY, title TEXT, enabled INTEGER NOT NULL DEFAULT 0)"
    )
    migrate_bindings()
    db_run("CREATE TABLE IF NOT EXISTS bot_settings (k TEXT PRIMARY KEY, v TEXT)")
    load_settings()
    load_custom()
    load_replies()
    try:
        for cid, en in db_all("SELECT chat_id, enabled FROM bot_groups"):
            _grp_cache[str(cid)] = int(en or 0)
    except Exception:
        log.exception("load groups failed")


def migrate_bindings():
    """ينقل الحسابات القديمة (جدول bindings) للجدول الجديد، مرة وحدة بس"""
    try:
        row = db_run("SELECT COUNT(*) FROM accounts", fetch=True)
        if row and row[0] > 0:
            return
        for user_id, uid in db_all("SELECT user_id, uid FROM bindings"):
            add_uid(user_id, uid, added_at=0)
    except Exception:
        log.exception("migrate bindings failed")


_settings = {}


def load_settings():
    _settings.clear()
    for k, v in db_all("SELECT k, v FROM bot_settings"):
        _settings[k] = v


def set_setting(k, v):
    db_run(
        f"INSERT INTO bot_settings (k, v) VALUES ({PH}, {PH}) "
        "ON CONFLICT (k) DO UPDATE SET v = excluded.v",
        (k, v),
    )
    _settings[k] = v


RATING_MODES = ["off", "test", "on"]
RATING_LABELS = {
    "off": "⭐ تقييم القطع: مطفي ❌",
    "test": "⭐ تقييم القطع: تجريبي (أنا بس) 🧪",
    "on": "⭐ تقييم القطع: شغال للكل ✅",
}


def rating_mode():
    m = _settings.get("rating_mode", "test")  # الافتراضي: تجريبي للأدمن فقط
    return m if m in RATING_MODES else "test"


def rating_allowed(user_id, chat_type):
    """off = لا أحد | test = الأدمن في الخاص فقط | on = الكل"""
    m = rating_mode()
    if m == "on":
        return True
    if m == "test":
        return user_id in ADMIN_IDS and chat_type == "private"
    return False


def show_top():
    """هل التوب (ترتيب Akasha) شغال؟ إذا شغال يحل مكان Total Crit Value في صورة البيلد"""
    return _settings.get("show_top") == "1"


def load_custom():
    """يحمّل كل التعديلات من القاعدة للذاكرة (يُستدعى عند التشغيل)"""
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT avatar_id, name, splash, element, frame, bg FROM custom_chars")
        rows = cur.fetchall()
    finally:
        conn.close()
    _custom.clear()
    for aid, name, sp, el, fr, bg in rows:
        _custom[aid] = {
            "name": name,
            "splash": bytes(sp) if sp else None,
            "element": el,
            "frame": bytes(fr) if fr else None,
            "bg": bg,
        }


def save_custom(aid, name=None, splash=None, element=None, frame=None, bg=None):
    """يحفظ الحقول اللي تمررها فقط، والباقي يبقى على حاله."""
    cur = dict(_custom.get(aid) or {})
    for k in ("name", "splash", "element", "frame", "bg"):
        cur.setdefault(k, None)
    if name is not None:
        cur["name"] = name
    if splash is not None:
        cur["splash"] = splash
    if element is not None:
        cur["element"] = element
    if frame is not None:
        cur["frame"] = frame
    if bg is not None:
        cur["bg"] = bg
    db_run(
        f"INSERT INTO custom_chars (avatar_id, name, splash, element, frame, bg) "
        f"VALUES ({PH}, {PH}, {PH}, {PH}, {PH}, {PH}) "
        "ON CONFLICT (avatar_id) DO UPDATE SET name = excluded.name, "
        "splash = excluded.splash, element = excluded.element, frame = excluded.frame, "
        "bg = excluded.bg",
        (aid, cur["name"], cur["splash"], cur["element"], cur["frame"], cur["bg"]),
    )
    _custom[aid] = cur


def clear_custom_field(aid, field):
    assert field in ("name", "splash", "element", "frame", "bg")
    db_run(f"UPDATE custom_chars SET {field} = NULL WHERE avatar_id = {PH}", (aid,))
    if aid in _custom:
        _custom[aid][field] = None


def seen_ids():
    return {r[0] for r in db_all("SELECT avatar_id FROM seen_chars")}


def mark_seen(ids):
    for i in ids:
        if USE_PG:
            db_run(f"INSERT INTO seen_chars (avatar_id) VALUES ({PH}) ON CONFLICT DO NOTHING", (i,))
        else:
            db_run(f"INSERT OR IGNORE INTO seen_chars (avatar_id) VALUES ({PH})", (i,))


def delete_custom(aid):
    db_run(f"DELETE FROM custom_chars WHERE avatar_id = {PH}", (aid,))
    _custom.pop(aid, None)


def get_uids(user_id):
    """كل الـ UIDs المربوطة بحساب تلجرام (بترتيب الإضافة)"""
    rows = db_all(
        f"SELECT uid FROM accounts WHERE user_id = {PH} ORDER BY added_at, uid",
        (user_id,),
    )
    return [r[0] for r in rows]


def add_uid(user_id, uid, added_at=None):
    db_run(
        f"INSERT INTO accounts (user_id, uid, added_at) VALUES ({PH}, {PH}, {PH}) "
        "ON CONFLICT (user_id, uid) DO NOTHING",
        (user_id, uid, int(time.time()) if added_at is None else added_at),
    )


def del_uid(user_id, uid):
    db_run(
        f"DELETE FROM accounts WHERE user_id = {PH} AND uid = {PH}", (user_id, uid)
    )


# ----------------------------------------------------------------------
# Enka
# ----------------------------------------------------------------------
class EnkaError(Exception):
    def __init__(self, status):
        super().__init__(f"Enka status {status}")
        self.status = status

    def arabic(self):
        s = self.status
        if s in (400,):
            return "صيغة الـ UID غلط."
        if s == 404:
            return "ما لقيت هذا الـ UID. تأكد منه."
        if s == 424:
            return "Enka تحت الصيانة حاليا. جرب بعد شوي."
        if s == 429:
            return "طلبات كثيرة على Enka. جرب بعد دقيقة."
        return "صار خطأ من Enka. جرب بعد شوي."


_store = {
    "chars": None,
    "loc": None,
    "pfps": None,
    "namecards": {},
    "names": {},
    "weapons": {},
    "elements": {},
    "hk": {},
    "ts": 0.0,
}

# أسماء العناصر عند yatta/غيره -> اسم Enka
_EL_NORM = {
    "fire": "Fire", "pyro": "Fire", "water": "Water", "hydro": "Water",
    "wind": "Wind", "anemo": "Wind", "electric": "Electric", "electro": "Electric",
    "ice": "Ice", "cryo": "Ice", "rock": "Rock", "geo": "Rock",
    "grass": "Grass", "dendro": "Grass",
}
_store_lock = asyncio.Lock()
_profile_cache = {}
_cards_cache = {}
_gen_lock = asyncio.Lock()


async def _yatta_items(client, url):
    """مصدر إضافي (أسرع تحديثا) لأسماء وأيقونات الشخصيات والأسلحة. إذا فشل نكمل عادي."""
    try:
        r = await client.get(url)
        r.raise_for_status()
        return (r.json().get("data") or {}).get("items") or {}
    except Exception:
        log.exception("yatta failed: %s", url)
        return {}


async def _hakush_chars(client):
    """مصدر Hakush (يحدّث بسرعة حتى للشخصيات الجديدة): رقم -> اسم/أيقونة/عنصر. إذا فشل نكمل عادي."""
    try:
        r = await client.get(HAKUSH_CHARS_URL)
        r.raise_for_status()
        data = r.json()
    except Exception:
        log.warning("hakush failed", exc_info=True)
        return {}
    out = {}
    if not isinstance(data, dict):
        return out
    for k, v in data.items():
        if not str(k).isdigit() or not isinstance(v, dict):
            continue
        name = v.get("EN") or v.get("en") or v.get("name")
        icon = v.get("icon") or ""
        el = _EL_NORM.get(str(v.get("element") or "").strip().lower())
        if isinstance(name, str) or icon or el:
            out[str(k)] = {
                "name": name if isinstance(name, str) else None,
                "icon": icon if isinstance(icon, str) else "",
                "element": el,
            }
    return out


async def load_store(force=False):
    def fresh():
        return _store["chars"] is not None and time.time() - _store["ts"] < STORE_TTL

    if not force and fresh():
        return
    async with _store_lock:
        if not force and fresh():
            return
        if force:
            if time.time() - _last_force[0] < 120:  # لا تكرر أكثر من مرة كل دقيقتين (بعد نجاح فقط)
                return
        try:
            async with httpx.AsyncClient(
                timeout=90, follow_redirects=True, headers={"User-Agent": USER_AGENT}
            ) as client:
                r = await client.get(STORE_BASE + "characters.json")
                r.raise_for_status()
                chars = r.json()
                r = await client.get(STORE_BASE + "loc.json")
                r.raise_for_status()
                loc = r.json().get("en", {})
                avatars = await _yatta_items(client, EXTRA_AVATARS_URL)
                weapons = await _yatta_items(client, WEAPONS_URL)
                hk = await _hakush_chars(client)
                pfps = {}
                try:
                    r = await client.get(STORE_BASE + "pfps.json")
                    r.raise_for_status()
                    pfps = r.json()
                except Exception:
                    log.exception("pfps.json failed")
                for src_url in PFPS_EXTRA_URLS:  # مصادر إضافية للأفاتارات الجديدة
                    try:
                        r = await client.get(src_url, timeout=8)
                        r.raise_for_status()
                        rows = r.json()
                        if isinstance(rows, dict):
                            rows = rows.get("data") or list(rows.values())
                        for row in rows if isinstance(rows, list) else []:
                            if not isinstance(row, dict):
                                continue
                            pid = row.get("id", row.get("Id"))
                            ic = row.get("iconPath") or row.get("Icon")
                            if pid is not None and isinstance(ic, str) and ic:
                                cur = pfps.get(str(pid)) or {}
                                if not cur.get("iconPath"):  # يعوّض الناقص أو الفاضي
                                    pfps[str(pid)] = {"iconPath": ic}
                    except Exception:
                        log.warning("extra pfps source failed: %s", src_url)
                namecards = {}
                try:
                    r = await client.get(NAMECARDS_URL, timeout=15)
                    r.raise_for_status()
                    namecards = r.json()
                except Exception:
                    log.exception("namecards.json failed")
                    namecards = _store.get("namecards") or {}
        except Exception:
            log.exception("store refresh failed")
            if _store["chars"] is None:
                raise
            return  # نبقى على القديم

        names = {}
        elements = {}
        for aid, info in avatars.items():
            if not isinstance(info, dict):
                continue
            if info.get("name"):
                names[str(aid)] = info["name"]
            el = _EL_NORM.get(str(info.get("element") or "").strip().lower())
            if el:
                elements[str(aid)] = el
            icon = info.get("icon") or ""
            if str(aid) not in chars and icon.startswith("UI_AvatarIcon_"):
                chars[str(aid)] = {
                    "SideIconName": "UI_AvatarIcon_Side_" + icon[len("UI_AvatarIcon_"):]
                }
            elif (
                str(aid) in chars
                and not chars[str(aid)].get("SideIconName")
                and icon.startswith("UI_AvatarIcon_")
            ):
                chars[str(aid)]["SideIconName"] = (
                    "UI_AvatarIcon_Side_" + icon[len("UI_AvatarIcon_"):]
                )
        _store.update(
            chars=chars,
            loc=loc,
            pfps=pfps,
            namecards=namecards,
            names=names,
            weapons=weapons,
            elements=elements,
            hk=hk,
            ts=time.time(),
        )
        _cards_data_ts[0] = time.time()
        _last_force[0] = time.time()  # نسجل الوقت بعد النجاح فقط، عشان الفشل/الإلغاء ما يقفل المحاولة


_cards_data_ts = [0.0]
_cards_lock = asyncio.Lock()
_cards_force_ts = [0.0]
CARDS_DATA_TTL = 300  # نيم كارد/أفاتار: نتأكد من التحديث كل 5 دقايق كحد أقصى


async def refresh_cards_data(force=False):
    """تحديث خفيف وسريع (نيم كارد + أفاتار فقط) بدون ما نحمّل كل المخزن.
    ما ينقفل بعد الفشل، ويحافظ على القديم إذا المصدر وقف."""
    if not force and time.time() - _cards_data_ts[0] < CARDS_DATA_TTL:
        return
    async with _cards_lock:
        if not force and time.time() - _cards_data_ts[0] < CARDS_DATA_TTL:
            return
        if force and time.time() - _cards_force_ts[0] < 60:  # الإجباري مرة كل دقيقة بحد أقصى
            return
        if force:
            _cards_force_ts[0] = time.time()
        got_any = False
        async with httpx.AsyncClient(
            timeout=10, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        ) as client:
            try:
                r = await client.get(NAMECARDS_URL)
                r.raise_for_status()
                data = r.json()
                if isinstance(data, dict) and data:
                    merged = dict(_store.get("namecards") or {})
                    merged.update(data)
                    _store["namecards"] = merged
                    got_any = True
            except Exception:
                log.warning("namecards refresh failed", exc_info=True)
            pfps = dict(_store.get("pfps") or {})
            srcs = [STORE_BASE + "pfps.json"] + list(PFPS_EXTRA_URLS)
            for i, src_url in enumerate(srcs):
                try:
                    r = await client.get(src_url, timeout=8)
                    r.raise_for_status()
                    rows = r.json()
                    if isinstance(rows, dict):
                        if i == 0:  # Enka: dict رقم -> بيانات
                            for k, v in rows.items():
                                if isinstance(v, dict) and v.get("iconPath"):
                                    pfps[str(k)] = v
                            got_any = True
                            continue
                        rows = rows.get("data") or list(rows.values())
                    for row in rows if isinstance(rows, list) else []:
                        if not isinstance(row, dict):
                            continue
                        pid = row.get("id", row.get("Id"))
                        ic = row.get("iconPath") or row.get("Icon")
                        if pid is not None and isinstance(ic, str) and ic:
                            if not (pfps.get(str(pid)) or {}).get("iconPath"):
                                pfps[str(pid)] = {"iconPath": ic}
                            got_any = True
                except Exception:
                    log.warning("pfps source failed: %s", src_url)
            if pfps:
                _store["pfps"] = pfps
        if got_any:
            _cards_data_ts[0] = time.time()
        else:
            _cards_data_ts[0] = time.time() - CARDS_DATA_TTL + 30  # نعيد المحاولة بعد 30 ثانية


def char_name(avatar_id):
    k = str(avatar_id)
    # 1) تعديل الأدمن له الأولوية
    c = _custom.get(k)
    if c and c.get("name"):
        return c["name"]
    # 2) الأسماء اليدوية الثابتة في الكود
    if k in EXTRA_NAMES:
        return EXTRA_NAMES[k]
    # 3) بيانات Enka
    h = ((_store["chars"] or {}).get(k) or {}).get("NameTextMapHash")
    if h is not None:
        n = (_store["loc"] or {}).get(str(h))
        if n:
            return n
    # 4) yatta
    n = (_store["names"] or {}).get(k)
    if n:
        return n
    n = ((_store["hk"] or {}).get(k) or {}).get("name")
    if n:
        return n
    n = (BUILTIN_CHARS.get(k) or {}).get("name")
    if n:
        return n
    return f"Character {avatar_id}"


def char_element(aid):
    """عنصر الشخصية: تعديل الأدمن أولا، بعدين بيانات Enka"""
    k = str(aid)
    el = (_custom.get(k) or {}).get("element")
    if el:
        return el
    return (
        ((_store["chars"] or {}).get(k) or {}).get("Element")
        or (_store["elements"] or {}).get(k)
        or ((_store["hk"] or {}).get(k) or {}).get("element")
        or (BUILTIN_CHARS.get(k) or {}).get("element")
    )


def weapon_name(item):
    wid = str(item.get("itemId"))
    if wid in EXTRA_WEAPONS:
        return EXTRA_WEAPONS[wid]
    h = (item.get("flat") or {}).get("nameTextMapHash")
    n = (_store["loc"] or {}).get(str(h))
    if n:
        return n
    n = ((_store["weapons"] or {}).get(wid) or {}).get("name")
    return n or f"Weapon {wid}"


def pfp_url(player):
    pp = player.get("profilePicture") or {}
    icon = None
    if "id" in pp:
        icon = ((_store["pfps"] or {}).get(str(pp["id"])) or {}).get("iconPath")
    elif "avatarId" in pp:
        side = ((_store["chars"] or {}).get(str(pp["avatarId"])) or {}).get(
            "SideIconName"
        )
        if side:
            icon = side.replace("_Side", "")
    return ENKA_UI.format(icon=icon) if icon else None


async def fetch_player(uid):
    cached = _profile_cache.get(uid)
    if cached and time.time() - cached[0] < PROFILE_TTL:
        return cached[1]
    async with httpx.AsyncClient(
        timeout=25, headers={"User-Agent": USER_AGENT}
    ) as client:
        r = await client.get(ENKA_URL.format(uid=uid))
    if r.status_code != 200:
        raise EnkaError(r.status_code)
    data = r.json()
    _profile_cache[uid] = (time.time(), data)
    if len(_profile_cache) > 200:
        for k in sorted(_profile_cache, key=lambda x: _profile_cache[x][0])[:100]:
            _profile_cache.pop(k, None)
    return data


async def download(url):
    try:
        async with httpx.AsyncClient(
            timeout=25, headers={"User-Agent": USER_AGENT}
        ) as client:
            r = await client.get(url)
        if r.status_code == 200 and r.content:
            return r.content
    except Exception:
        log.exception("download failed: %s", url)
    return None


# ----------------------------------------------------------------------
# صور البيلد (نرسمها بنفسنا من بيانات Enka، شكل موحد لكل الشخصيات)
# ----------------------------------------------------------------------
def pil_to_jpeg(img, bg=(0, 0, 0)):
    if img.mode in ("RGBA", "LA", "P"):
        from PIL import Image

        base = Image.new("RGBA", img.size, tuple(bg) + (255,))
        img = Image.alpha_composite(base, img.convert("RGBA"))
    img = img.convert("RGB")
    if max(img.size) > 4000:
        img.thumbnail((4000, 4000))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return buf.getvalue()


async def generate_card(uid, aid):
    return await _generate_own(uid, aid)


async def get_card(uid, aid):
    key = (uid, str(aid))
    cached = _cards_cache.get(key)
    if cached and time.time() - cached[0] < CARDS_TTL:
        return cached[1]
    async with _gen_lock:  # واحد واحد عشان الذاكرة
        cached = _cards_cache.get(key)
        if cached and time.time() - cached[0] < CARDS_TTL:
            return cached[1]
        data = await generate_card(uid, aid)
        _cards_cache[key] = (time.time(), data)
        while len(_cards_cache) > MAX_CARD_CACHE:
            oldest = min(_cards_cache, key=lambda x: _cards_cache[x][0])
            _cards_cache.pop(oldest, None)
        return data


# ----------------------------------------------------------------------
# تفاصيل رسم البطاقة
# ----------------------------------------------------------------------
_NON_PCT = {
    "FIGHT_PROP_HP",
    "FIGHT_PROP_ATTACK",
    "FIGHT_PROP_DEFENSE",
    "FIGHT_PROP_ELEMENT_MASTERY",
    "FIGHT_PROP_BASE_ATTACK",
}
STAT_LABELS = {
    "FIGHT_PROP_HP": "HP",
    "FIGHT_PROP_HP_PERCENT": "HP%",
    "FIGHT_PROP_ATTACK": "ATK",
    "FIGHT_PROP_ATTACK_PERCENT": "ATK%",
    "FIGHT_PROP_DEFENSE": "DEF",
    "FIGHT_PROP_DEFENSE_PERCENT": "DEF%",
    "FIGHT_PROP_ELEMENT_MASTERY": "EM",
    "FIGHT_PROP_CHARGE_EFFICIENCY": "ER",
    "FIGHT_PROP_CRITICAL": "Crit Rate",
    "FIGHT_PROP_CRITICAL_HURT": "Crit DMG",
    "FIGHT_PROP_HEAL_ADD": "Healing",
    "FIGHT_PROP_FIRE_ADD_HURT": "Pyro DMG",
    "FIGHT_PROP_WATER_ADD_HURT": "Hydro DMG",
    "FIGHT_PROP_WIND_ADD_HURT": "Anemo DMG",
    "FIGHT_PROP_ELEC_ADD_HURT": "Electro DMG",
    "FIGHT_PROP_ICE_ADD_HURT": "Cryo DMG",
    "FIGHT_PROP_ROCK_ADD_HURT": "Geo DMG",
    "FIGHT_PROP_GRASS_ADD_HURT": "Dendro DMG",
    "FIGHT_PROP_PHYSICAL_ADD_HURT": "Physical DMG",
    "FIGHT_PROP_BASE_ATTACK": "ATK",
}
SLOT_ORDER = [
    "EQUIP_BRACER",
    "EQUIP_NECKLACE",
    "EQUIP_SHOES",
    "EQUIP_RING",
    "EQUIP_DRESS",
]
FONT_FILES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
]


def stat_text(prop, value):
    label = STAT_LABELS.get(prop, prop.replace("FIGHT_PROP_", "").title())
    if prop in _NON_PCT:
        return label, f"{value:.0f}"
    return label, f"{value:.1f}%"


def split_equipment(avatar):
    weapon = None
    arts = []
    for it in avatar.get("equipList") or []:
        if "weapon" in it:
            weapon = it
        elif "reliquary" in it:
            arts.append(it)
    arts.sort(
        key=lambda x: SLOT_ORDER.index((x.get("flat") or {}).get("equipType"))
        if (x.get("flat") or {}).get("equipType") in SLOT_ORDER
        else 9
    )
    return weapon, arts[:5]


def artifact_cv(item):
    subs = (item.get("flat") or {}).get("reliquarySubstats") or []
    cv = 0.0
    for s in subs:
        if s.get("appendPropId") == "FIGHT_PROP_CRITICAL":
            cv += 2 * s.get("statValue", 0)
        elif s.get("appendPropId") == "FIGHT_PROP_CRITICAL_HURT":
            cv += s.get("statValue", 0)
    return cv


async def _fetch_icons(icons):
    from PIL import Image

    async with httpx.AsyncClient(
        timeout=25, headers={"User-Agent": USER_AGENT}, follow_redirects=True
    ) as client:

        async def one(icon):
            if not icon:
                return None
            for attempt in range(3):
                try:
                    r = await client.get(ENKA_UI.format(icon=icon))
                    if r.status_code == 200 and r.content:
                        return Image.open(io.BytesIO(r.content)).convert("RGBA")
                except Exception:
                    log.warning("icon failed (try %s): %s", attempt + 1, icon)
                await asyncio.sleep(1 + attempt)
            return None

        return await asyncio.gather(*[one(i) for i in icons])


EXTRA_CARD_HOSTS = (
    "https://gi.yatta.moe/assets/UI/{n}.png",
    "https://api.hakush.in/gi/UI/{n}.webp",
)


def _icon_bases(aid):
    """كل أسماء الأيقونة المحتملة للشخصية (بدون _Card)، مثل UI_AvatarIcon_Ayaka"""
    k = str(aid)
    bases = []
    side = ((_store["chars"] or {}).get(k) or {}).get("SideIconName")
    if side and side.startswith("UI_AvatarIcon_Side_"):
        bases.append(side.replace("UI_AvatarIcon_Side_", "UI_AvatarIcon_"))
    hk_icon = ((_store["hk"] or {}).get(k) or {}).get("icon")
    if hk_icon and hk_icon.startswith("UI_AvatarIcon_"):
        bases.append(hk_icon)
    for g in (BUILTIN_CHARS.get(k) or {}).get("icons", []):
        bases.append("UI_AvatarIcon_" + g)
    n = char_name(k)
    if not n.startswith("Character "):
        bases.append("UI_AvatarIcon_" + re.sub(r"[^A-Za-z0-9]", "", n))
    seen, out = set(), []
    for b in bases:
        if b not in seen:
            seen.add(b)
            out.append(b)
    return out


def card_url_candidates(aid):
    """كل الروابط الممكنة لكارد الشخصية: كارد اللعبة أول، بعدين الأيقونة، من كل المصادر"""
    urls = []
    for base in _icon_bases(aid):
        urls += [ENKA_UI.format(icon=base + "_Card"), ENKA_UI.format(icon=base)]
        for host in EXTRA_CARD_HOSTS:
            urls += [host.format(n=base + "_Card"), host.format(n=base)]
    return urls


async def _fetch_first_url(urls):
    """يرجع (صورة PIL, bytes) لأول رابط يشتغل، أو (None, None)"""
    from PIL import Image

    async with httpx.AsyncClient(
        timeout=25, headers={"User-Agent": USER_AGENT}, follow_redirects=True
    ) as client:
        for u in urls:
            for attempt in range(2):
                try:
                    r = await client.get(u)
                    if r.status_code == 200 and r.content:
                        img = Image.open(io.BytesIO(r.content)).convert("RGBA")
                        if min(img.size) >= 64:
                            return img, r.content
                    if r.status_code == 404:
                        break  # الرابط غلط، ما فيه فايدة من التكرار
                except Exception:
                    log.warning("card url failed (try %s): %s", attempt + 1, u)
                await asyncio.sleep(1)
    return None, None


async def _fetch_first_fast(urls, timeout=8, limit=14):
    """نسخة سريعة: تجرب الروابط بالتوازي (أقصى انتظار = timeout) وترجع أول نتيجة حسب الترتيب"""
    from PIL import Image

    urls = list(dict.fromkeys(urls))[:limit]
    if not urls:
        return None, None
    async with httpx.AsyncClient(
        timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True
    ) as client:

        async def one(u):
            try:
                r = await client.get(u)
                if r.status_code == 200 and r.content:
                    img = Image.open(io.BytesIO(r.content)).convert("RGBA")
                    if min(img.size) >= 64:
                        return img, r.content
            except Exception:
                pass
            return None

        results = await asyncio.gather(*(one(u) for u in urls))
    for r in results:
        if r:
            return r
    return None, None


def strip_black_bg(img, thresh=34):
    """يشيل الخلفية السودا المصمتة (المتصلة بحواف الصورة) ويخليها شفافة،
    عشان يبان لون العنصر من ورا. الأسود اللي داخل الصورة ما يتأثر."""
    from PIL import Image, ImageChops, ImageDraw, ImageFilter

    img = img.convert("RGBA")
    w, h = img.size
    try:
        if img.getchannel("A").getextrema()[0] < 250:
            return img  # فيها شفافية أصلا
        rgb = img.convert("RGB")
        corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
        if not all(max(rgb.getpixel(c)) < thresh for c in corners):
            return img  # الخلفية مو سودا
        mark = (255, 0, 255)
        for c in corners:
            if rgb.getpixel(c) != mark:
                ImageDraw.floodfill(rgb, c, mark, thresh=thresh)
        r, g, b = rgb.split()
        m = ImageChops.multiply(
            ImageChops.multiply(
                r.point(lambda v: 255 if v == 255 else 0),
                g.point(lambda v: 255 if v == 0 else 0),
            ),
            b.point(lambda v: 255 if v == 255 else 0),
        )
        m = m.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(0.7))
        a = ImageChops.subtract(img.getchannel("A"), m)
        img.putalpha(a)
    except Exception:
        log.exception("strip_black_bg failed")
    return img


CREDIT = "genshin3rp"
LILAC = (214, 204, 255)
GOLD = (255, 214, 120)
WHITE = (255, 255, 255)
CRIT_PROPS = {"FIGHT_PROP_CRITICAL", "FIGHT_PROP_CRITICAL_HURT"}
_ICON_CACHE = {}


def _social_icon(kind, size=46):
    """أيقونات انستا / تلجرام / تيك توك مرسومة بالكود"""
    key = (kind, size)
    if key in _ICON_CACHE:
        return _ICON_CACHE[key]
    from PIL import Image, ImageDraw

    S = 4
    N = 100 * S
    im = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)

    def P(pts, dx=0, dy=0):
        return [((x + dx) * S, (y + dy) * S) for x, y in pts]

    if kind == "telegram":
        d.ellipse((0, 0, N - 1, N - 1), fill=(36, 161, 222, 255))
        d.polygon(P([(21, 48), (79, 25), (67, 77), (49, 63), (40, 73), (38, 57)]), fill=WHITE)
        d.polygon(P([(38, 57), (72, 33), (48, 62), (40, 73)]), fill=(196, 214, 232, 255))
    elif kind == "instagram":
        grad = Image.new("RGBA", (N, N))
        gd = ImageDraw.Draw(grad)
        stops = [
            (0.0, (81, 91, 212)),
            (0.40, (214, 41, 118)),
            (0.75, (250, 126, 30)),
            (1.0, (254, 218, 119)),
        ]
        for y in range(N):
            t = y / N
            for i in range(len(stops) - 1):
                t0, c0 = stops[i]
                t1, c1 = stops[i + 1]
                if t0 <= t <= t1:
                    k = (t - t0) / (t1 - t0)
                    col = tuple(int(c0[j] + (c1[j] - c0[j]) * k) for j in range(3))
                    break
            gd.line([(0, y), (N, y)], fill=col + (255,))
        mask = Image.new("L", (N, N), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, N - 1, N - 1), radius=26 * S, fill=255)
        im.paste(grad, (0, 0), mask)
        d.rounded_rectangle((22 * S, 22 * S, 78 * S, 78 * S), radius=18 * S, outline=WHITE, width=6 * S)
        d.ellipse((33 * S, 33 * S, 67 * S, 67 * S), outline=WHITE, width=6 * S)
        d.ellipse((64 * S, 27 * S, 72 * S, 35 * S), fill=WHITE)
    else:  # tiktok
        d.ellipse((0, 0, N - 1, N - 1), fill=(14, 14, 18, 255))

        def note(color, dx, dy):
            d.rectangle(((50 + dx) * S, (20 + dy) * S, (60 + dx) * S, (63 + dy) * S), fill=color)
            d.ellipse(((31 + dx) * S, (52 + dy) * S, (57 + dx) * S, (78 + dy) * S), fill=color)
            d.polygon(
                P([(60, 20), (63, 31), (70, 38), (79, 40), (79, 51), (71, 49), (60, 43)], dx, dy),
                fill=color,
            )

        note((37, 244, 238, 255), -3, -2)
        note((254, 44, 85, 255), 3, 2)
        note(WHITE + (255,), 0, 0)
    out = im.resize((size, size), Image.LANCZOS)
    _ICON_CACHE[key] = out
    return out


def _column(cd, cx, top, w, floor, tone=1.0, open_cap=False):
    """عمود مثل أعمدة صورة القروب"""

    def col(r, g, b):
        return (int(r * tone), int(g * tone), int(b * tone))

    base, lite, dark = col(104, 90, 150), col(132, 118, 178), col(66, 54, 108)
    disc = col(154, 140, 196)
    cap_h = int(w * 0.36)
    sx0, sx1 = cx - w // 2, cx + w // 2
    body_top = top + cap_h
    cd.rectangle((sx0, body_top, sx1, floor), fill=base + (240,))
    cd.rectangle((cx + w // 6, body_top, sx1, floor), fill=dark + (130,))
    cd.rectangle((sx0, body_top, sx0 + max(3, w // 12), floor), fill=lite + (120,))
    for k in range(1, 6):
        x = sx0 + k * w // 6
        cd.line([(x, body_top), (x, floor)], fill=dark + (95,), width=2)
    for k in range(3):
        yb = body_top + int(w * 0.05) + k * int(w * 0.13)
        cd.rounded_rectangle(
            (sx0 - int(w * 0.07), yb, sx1 + int(w * 0.07), yb + int(w * 0.07)),
            radius=int(w * 0.035),
            fill=lite + (240,),
        )
    cw = int(w * 1.45)
    if open_cap:
        gap_top = top + int(cap_h * 0.5)
        gap_bot = body_top - int(cap_h * 0.1)
        for k in range(5):
            x = cx - cw // 2 + int(cw * (k + 0.5) / 5)
            cd.rectangle((x - 3, gap_top, x + 3, gap_bot), fill=dark + (230,))
        cd.rounded_rectangle(
            (cx - cw // 2, gap_bot, cx + cw // 2, gap_bot + int(cap_h * 0.45)),
            radius=int(cap_h * 0.2),
            fill=lite + (245,),
        )
    cd.rounded_rectangle(
        (cx - cw // 2, top, cx + cw // 2, top + int(cap_h * 0.5)),
        radius=int(cap_h * 0.25),
        fill=lite + (245,),
    )
    cd.ellipse(
        (cx - cw // 2, top - int(cap_h * 0.2), cx + cw // 2, top + int(cap_h * 0.3)),
        fill=disc + (245,),
    )


# ---------- أيقونات الإحصائيات (مرسومة بالكود، بدون كلام) ----------
_STAT_KIND = {
    "FIGHT_PROP_HP": "hp",
    "FIGHT_PROP_HP_PERCENT": "hp",
    "FIGHT_PROP_ATTACK": "atk",
    "FIGHT_PROP_ATTACK_PERCENT": "atk",
    "FIGHT_PROP_BASE_ATTACK": "atk",
    "FIGHT_PROP_DEFENSE": "def",
    "FIGHT_PROP_DEFENSE_PERCENT": "def",
    "FIGHT_PROP_ELEMENT_MASTERY": "em",
    "FIGHT_PROP_CRITICAL": "cr",
    "FIGHT_PROP_CRITICAL_HURT": "cd",
    "FIGHT_PROP_CHARGE_EFFICIENCY": "er",
    "FIGHT_PROP_HEAL_ADD": "heal",
    "FIGHT_PROP_FIRE_ADD_HURT": "pyro",
    "FIGHT_PROP_WATER_ADD_HURT": "hydro",
    "FIGHT_PROP_WIND_ADD_HURT": "anemo",
    "FIGHT_PROP_ELEC_ADD_HURT": "electro",
    "FIGHT_PROP_ICE_ADD_HURT": "cryo",
    "FIGHT_PROP_ROCK_ADD_HURT": "geo",
    "FIGHT_PROP_GRASS_ADD_HURT": "dendro",
    "FIGHT_PROP_PHYSICAL_ADD_HURT": "phys",
}
_KIND_COLOR = {
    "cr": GOLD,
    "cd": GOLD,
    "pyro": (255, 125, 70),
    "hydro": (80, 175, 255),
    "anemo": (115, 235, 195),
    "electro": (205, 140, 255),
    "cryo": (160, 228, 255),
    "geo": (255, 205, 80),
    "dendro": (160, 235, 95),
    "phys": (225, 225, 235),
    "heal": (130, 235, 150),
}
_STAT_ICON_CACHE = {}


def stat_icon(kind, size=30):
    """أيقونة ستات صغيرة (HP / ATK / DEF / EM / Crit / ER / عناصر...)"""
    key = (kind, size)
    if key in _STAT_ICON_CACHE:
        return _STAT_ICON_CACHE[key]
    from PIL import Image, ImageDraw

    S = 4
    N = 100 * S
    im = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    base = _KIND_COLOR.get(kind, LILAC)
    col = base + (255,)
    dim = tuple(int(c * 0.62) for c in base) + (255,)

    def P(pts):
        return [(x * S, y * S) for x, y in pts]

    def L(pts, w):
        d.line(P(pts), fill=col, width=int(w * S), joint="curve")

    star = [(50, 4), (61, 39), (96, 50), (61, 61), (50, 96), (39, 61), (4, 50), (39, 39)]

    if kind in ("hp", "hydro"):
        d.ellipse(P([(22, 36), (78, 92)]), fill=col)
        d.polygon(P([(50, 6), (24, 56), (76, 56)]), fill=col)
    elif kind == "atk":
        L([(44, 50), (82, 12)], 13)
        L([(30, 36), (58, 64)], 8)
        L([(44, 50), (24, 70)], 8)
        d.ellipse(P([(14, 64), (28, 78)]), fill=col)
    elif kind == "def":
        pts = [(50, 6), (84, 18), (84, 52), (50, 94), (16, 52), (16, 18)]
        d.polygon(P(pts), fill=col)
        d.polygon(P([(50, 6), (84, 18), (84, 52), (50, 94)]), fill=dim)
    elif kind == "em":
        for cx, cy in ((50, 28), (28, 64), (72, 64)):
            d.ellipse(P([(cx - 20, cy - 20), (cx + 20, cy + 20)]), fill=col)
        d.ellipse(P([(40, 42), (60, 62)]), fill=col)
    elif kind == "cr":
        L(star + [star[0]], 8)
        d.ellipse(P([(43, 43), (57, 57)]), fill=col)
    elif kind == "cd":
        d.polygon(P(star), fill=col)
    elif kind == "er":
        d.arc(P([(16, 16), (84, 84)]), -40, 250, fill=col, width=int(9 * S))
        t = math.radians(250)
        px, py = 50 + 34 * math.cos(t), 50 + 34 * math.sin(t)
        tx, ty = -math.sin(t), math.cos(t)
        nx, ny = math.cos(t), math.sin(t)
        d.polygon(
            P([(px + tx * 20, py + ty * 20), (px + nx * 15, py + ny * 15), (px - nx * 15, py - ny * 15)]),
            fill=col,
        )
    elif kind == "heal":
        L([(50, 16), (50, 84)], 20)
        L([(16, 50), (84, 50)], 20)
    elif kind == "pyro":
        d.polygon(
            P([(52, 6), (70, 32), (82, 56), (74, 82), (50, 94), (26, 82), (18, 56), (32, 38), (40, 54), (46, 30)]),
            fill=col,
        )
    elif kind == "anemo":
        d.arc(P([(14, 14), (86, 86)]), 170, 20, fill=col, width=int(8 * S))
        d.arc(P([(30, 30), (70, 70)]), 330, 200, fill=col, width=int(8 * S))
        d.ellipse(P([(44, 44), (56, 56)]), fill=col)
    elif kind == "electro":
        d.polygon(P([(58, 4), (22, 56), (46, 56), (38, 96), (80, 38), (55, 38)]), fill=col)
    elif kind == "cryo":
        for ang in (0, 60, 120):
            a = math.radians(ang)
            dx, dy = 44 * math.cos(a), 44 * math.sin(a)
            L([(50 - dx, 50 - dy), (50 + dx, 50 + dy)], 8)
        d.ellipse(P([(40, 40), (60, 60)]), fill=col)
    elif kind == "geo":
        d.polygon(P([(50, 6), (84, 50), (50, 94), (16, 50)]), fill=col)
        d.polygon(P([(50, 6), (84, 50), (50, 94)]), fill=dim)
    elif kind == "dendro":
        d.polygon(P([(18, 84), (20, 46), (42, 20), (84, 10), (88, 50), (64, 80), (34, 90)]), fill=col)
        d.line(P([(24, 80), (70, 30)]), fill=dim, width=int(6 * S))
    elif kind == "phys":
        hexp = [(50 + 42 * math.cos(math.radians(30 + 60 * k)), 50 + 42 * math.sin(math.radians(30 + 60 * k))) for k in range(6)]
        inner = [(50 + 22 * math.cos(math.radians(30 + 60 * k)), 50 + 22 * math.sin(math.radians(30 + 60 * k))) for k in range(6)]
        d.polygon(P(hexp), fill=col)
        d.polygon(P(inner), fill=(0, 0, 0, 0))
    else:
        d.ellipse(P([(20, 20), (80, 80)]), fill=col)
    out = im.resize((size, size), Image.LANCZOS)
    _STAT_ICON_CACHE[key] = out
    return out


# ---------- تصميم البطاقة ----------

_HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else "."
_FONT_DIR = os.path.join(_HERE, "fonts")
_SCENE_PATH = os.path.join(_HERE, "assets", "scene.jpg")
_WEIGHT_FILES = {
    "medium": "Inter-Medium.otf",
    "semi": "Inter-SemiBold.otf",
    "bold": "Inter-Bold.otf",
    "xbold": "Inter-ExtraBold.otf",
    "dbold": "InterDisplay-Bold.otf",
    "dxbold": "InterDisplay-ExtraBold.otf",
}
_FONT_CACHE = {}


def _font(size, weight="bold"):
    from PIL import ImageFont

    key = (size, weight)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    f = None
    paths = [os.path.join(_FONT_DIR, _WEIGHT_FILES.get(weight, "Inter-Bold.otf"))] + FONT_FILES
    for path in paths:
        try:
            f = ImageFont.truetype(path, size)
            break
        except Exception:
            continue
    if f is None:
        try:
            f = ImageFont.load_default(size=size)
        except TypeError:
            f = ImageFont.load_default()
    _FONT_CACHE[key] = f
    return f


def _full_scene(W, H):
    """يرجع صورة المشهد كاملة بحجم البطاقة، أو None إذا الملف مفقود"""
    from PIL import Image

    try:
        img = Image.open(_SCENE_PATH).convert("RGBA")
    except Exception:
        return None
    if img.size != (W, H):
        # تغطية كاملة بدون تمطيط: نكبّر ثم نقص من النص
        k = max(W / img.width, H / img.height)
        img = img.resize((int(img.width * k) + 1, int(img.height * k) + 1), Image.LANCZOS)
        l, t = (img.width - W) // 2, (img.height - H) // 2
        img = img.crop((l, t, l + W, t + H))
    return img


def _scene_strip(scale=2.0):
    """شريط الجسر + البنت + الغيوم (من assets/scene.jpg) مع تلاشي الأطراف"""
    from PIL import Image, ImageChops, ImageDraw

    try:
        src = Image.open(_SCENE_PATH).convert("RGB")
    except Exception:
        return None
    # الصورة 1462x609: الجسر عند y=502 والبنت في النص تقريباً (x≈720)
    crop = src.crop((400, 372, 1040, 609))
    sw, sh = int(crop.width * scale), int(crop.height * scale)
    crop = crop.resize((sw, sh), Image.LANCZOS).convert("RGBA")
    hm = Image.new("L", (sw, sh), 255)
    hd = ImageDraw.Draw(hm)
    fl, fr = 200, 260
    for x in range(fl):
        hd.line([(x, 0), (x, sh)], fill=int(255 * x / fl))
    for x in range(fr):
        hd.line([(sw - 1 - x, 0), (sw - 1 - x, sh)], fill=int(255 * x / fr))
    vm = Image.new("L", (sw, sh), 255)
    vd = ImageDraw.Draw(vm)
    ft, fb = 40, 80
    for y in range(ft):
        vd.line([(0, y), (sw, y)], fill=int(255 * y / ft))
    for y in range(fb):
        vd.line([(0, sh - 1 - y), (sw, sh - 1 - y)], fill=int(255 * y / fb))
    crop.putalpha(ImageChops.multiply(hm, vm))
    return crop


def _glass2(canvas, outlines, box, radius=20):
    """لوحة زجاجية خفيفة: تطمس وتغمّق شوي، فتبان البنت والأعمدة من ورا"""
    from PIL import Image, ImageDraw, ImageFilter

    x0, y0, x1, y1 = box
    region = canvas.crop(box).filter(ImageFilter.GaussianBlur(2))
    region = Image.alpha_composite(region, Image.new("RGBA", region.size, (16, 12, 50, 60)))
    mask = Image.new("L", region.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, x1 - x0 - 1, y1 - y0 - 1), radius=radius, fill=255)
    canvas.paste(region, (x0, y0), mask)
    outlines.rounded_rectangle(box, radius=radius, outline=(160, 140, 235, 130), width=2)


_ELEMENTS = {
    "Fire": "pyro",
    "Water": "hydro",
    "Wind": "anemo",
    "Electric": "electro",
    "Ice": "cryo",
    "Rock": "geo",
    "Grass": "dendro",
}


def _theme_frame(canvas, box, kind, color):
    """إطار بثيم عنصر الشخصية: حد متوهج + خط داخلي + أيقونات العنصر في الزوايا"""
    from PIL import Image, ImageDraw, ImageFilter

    W, H = canvas.size
    x0, y0, x1, y1 = box
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(glow).rounded_rectangle(box, radius=22, outline=color + (210,), width=7)
    canvas.alpha_composite(glow.filter(ImageFilter.GaussianBlur(7)))
    lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ld = ImageDraw.Draw(lay)
    ld.rounded_rectangle(box, radius=22, outline=color + (255,), width=3)
    ld.rounded_rectangle(
        (x0 + 9, y0 + 9, x1 - 9, y1 - 9), radius=15, outline=color + (110,), width=1
    )
    # زخرفة: معينات صغيرة على الجوانب
    for cx, cy in ((x0, (y0 + y1) // 2), (x1, (y0 + y1) // 2), ((x0 + x1) // 2, y1)):
        ld.polygon([(cx, cy - 9), (cx + 9, cy), (cx, cy + 9), (cx - 9, cy)],
                   fill=(16, 12, 50, 255), outline=color + (255,))
    # أيقونات العنصر (يمين فوق + يمين تحت)
    for cx, cy in ((x1 - 26, y0 + 24), (x1 - 26, y1 - 24)):
        ld.ellipse((cx - 22, cy - 22, cx + 22, cy + 22), fill=(16, 12, 50, 240),
                   outline=color + (255,), width=3)
    canvas.alpha_composite(lay)
    for cx, cy in ((x1 - 26, y0 + 24), (x1 - 26, y1 - 24)):
        canvas.alpha_composite(stat_icon(kind or "atk", 30), (cx - 15, cy - 15))


# ---------- بطاقة الشخصية (نفس بطاقة اللعبة لكل الشخصيات) ----------
_CARD_BG = {  # (لون الوسط، لون الأطراف)
    "hydro": ((128, 176, 224), (40, 82, 156)),
    "pyro": ((236, 140, 104), (140, 48, 40)),
    "anemo": ((120, 214, 184), (36, 112, 104)),
    "electro": ((190, 140, 236), (84, 48, 148)),
    "cryo": ((160, 220, 244), (64, 126, 180)),
    "geo": ((240, 196, 108), (144, 100, 40)),
    "dendro": ((164, 214, 108), (64, 126, 52)),
}
_CARD_CACHE = {}


def _card_shapes(cw, ch):
    """يرجع (إطار البطاقة RGBA, قناع المنطقة الداخلية L) بمقاس cw x ch"""
    key = (cw, ch)
    if key in _CARD_CACHE:
        return _CARD_CACHE[key]
    from PIL import Image, ImageDraw

    S = 3
    s = cw / 439.0
    W, Hh = cw * S, ch * S

    def rr(d, inset, r, fill):
        i = inset * s * S
        d.rounded_rectangle((i, i, W - 1 - i, Hh - 1 - i), radius=r * s * S, fill=fill)

    fr = Image.new("RGBA", (W, Hh), (0, 0, 0, 0))
    d = ImageDraw.Draw(fr)
    rr(d, 0, 17, (250, 250, 253, 255))  # الحد الأبيض
    rr(d, 6, 11, (171, 167, 155, 255))  # الرمادي (يبان في الزوايا)
    rr(d, 6, 80, (250, 250, 253, 255))  # حلقة اللوحة الداخلية
    rr(d, 9, 76, (0, 0, 0, 0))  # فتحة الصورة
    for cx, cy in (
        (26 * s, 27 * s),
        (cw - 26 * s, 27 * s),
        (26 * s, ch - 27 * s),
        (cw - 26 * s, ch - 27 * s),
    ):
        R = 11 * s * S
        pts = []
        for k in range(8):
            a = math.radians(-90 + 45 * k)
            r = R if k % 2 == 0 else R * 0.3
            pts.append((cx * S + r * math.cos(a), cy * S + r * math.sin(a)))
        d.polygon(pts, fill=(238, 228, 198, 255))
    fr = fr.resize((cw, ch), Image.LANCZOS)

    mk = Image.new("L", (W, Hh), 0)
    rr(ImageDraw.Draw(mk), 8, 77, 255)  # أكبر شوي من الفتحة عشان ما يبقى فراغ
    mk = mk.resize((cw, ch), Image.LANCZOS)
    _CARD_CACHE[key] = (fr, mk)
    return fr, mk


def _draw_char_card(canvas, box, portrait, kind, frame_bytes=None):
    from PIL import Image, ImageDraw, ImageFilter

    x0, y0, x1, y1 = box
    cw, ch = x1 - x0, y1 - y0
    # ظل البطاقة
    sh = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle((x0, y0 + 6, x1, y1 + 6), radius=18, fill=(0, 0, 0, 150))
    canvas.alpha_composite(sh.filter(ImageFilter.GaussianBlur(8)))

    c_mid, c_edge = _CARD_BG.get(kind, ((170, 160, 225), (56, 46, 120)))
    g = Image.radial_gradient("L").resize((cw, ch))
    bg = Image.composite(
        Image.new("RGBA", (cw, ch), c_edge + (255,)),
        Image.new("RGBA", (cw, ch), c_mid + (255,)),
        g,
    )
    if portrait is not None:
        p = portrait
        try:
            if p.getchannel("A").getextrema()[0] < 250:  # فيه شفافية: نشيل الفراغ حولها
                bb = p.getchannel("A").getbbox()
                if bb:
                    p = p.crop(bb)
        except Exception:
            pass
        sc = max(cw / p.width, ch / p.height)
        nw, nh = int(p.width * sc) + 1, int(p.height * sc) + 1
        p = p.resize((nw, nh), Image.LANCZOS)
        left, top = (nw - cw) // 2, int((nh - ch) * 0.2)
        bg.alpha_composite(p.crop((left, top, left + cw, top + ch)))
    # تعتيم تحت عشان الاسم يبان
    SH = 250
    shade = Image.new("RGBA", (cw, SH))
    sd = ImageDraw.Draw(shade)
    for y in range(SH):
        sd.line([(0, y), (cw, y)], fill=(12, 8, 38, int(225 * (y / SH) ** 1.3)))
    bg.alpha_composite(shade, (0, ch - SH))

    fr, mk = _card_shapes(cw, ch)
    custom = None
    if frame_bytes:
        try:
            custom = Image.open(io.BytesIO(frame_bytes)).convert("RGBA").resize((cw, ch), Image.LANCZOS)
            mk = Image.new("L", (cw, ch), 0)
            ImageDraw.Draw(mk).rounded_rectangle((4, 4, cw - 5, ch - 5), radius=20, fill=255)
        except Exception:
            log.exception("custom frame failed")
            custom = None
    layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    layer.paste(bg, (0, 0), mk)
    canvas.alpha_composite(layer, (x0, y0))
    canvas.alpha_composite(custom or fr, (x0, y0))


# مقاس البطاقة النهائي (عرض × ارتفاع)
CARD_W, CARD_H = 1462, 609


def _render_own_card(avatar, name, weapon, arts, imgs, rank=None, element=None, frame=None, bg=None):
    """rank: نص جاهز مثل 'TOP 2%' أو None إذا ما في ترتيب"""
    import random

    from PIL import Image, ImageDraw, ImageFilter

    splash, weapon_img, art_imgs = imgs[0], imgs[1], imgs[2:]
    kind_el = _ELEMENTS.get(element)
    if kind_el is None:  # احتياط: أعلى بونص عنصري
        fp0 = avatar.get("fightPropMap") or {}
        v, n = max(
            (fp0.get(k, 0), n)
            for k, n in (("40", "pyro"), ("41", "electro"), ("42", "hydro"),
                         ("43", "dendro"), ("44", "anemo"), ("45", "geo"), ("46", "cryo"))
        )
        kind_el = n if v > 0 else None
    TH = _KIND_COLOR.get(kind_el, LILAC)
    W, H = CARD_W, CARD_H
    PB = H - 20  # أسفل اللوحات
    STRIP_SCALE = 1.3
    STRIP_Y = 270
    FLOOR = STRIP_Y + 169
    SHADOW = (12, 9, 40)

    # أعمدة التخطيط
    SPLASH_W = 400  # عرض صورة الشخصية
    CARD_BOX = (6, 64, SPLASH_W - 6, H - 16)  # مكان البطاقة (388 × 529)
    ST_X0, ST_X1 = 410, 800  # لوحة الإحصائيات
    RX0, RX1 = 815, 1442  # لوحات السلاح والآرتيفاكتس

    def txt(d, xy, s, f, fill=WHITE, anchor="la", stroke=0, shadow=False):
        if shadow:
            try:
                d.text((xy[0] + 2, xy[1] + 3), s, font=f, fill=SHADOW, anchor=anchor)
            except ValueError:
                pass
        kw = {"stroke_width": stroke, "stroke_fill": (10, 8, 30)} if stroke else {}
        try:
            d.text(xy, s, font=f, fill=fill, anchor=anchor, **kw)
        except ValueError:
            x, y = xy
            w = d.textlength(s, font=f)
            if anchor[0] == "r":
                x -= w
            elif anchor[0] == "m":
                x -= w / 2
            d.text((x, y), s, font=f, fill=fill)

    def fit(d, s, start, limit, minimum=20, weight="bold"):
        size = start
        while size > minimum and d.textlength(s, font=_font(size, weight)) > limit:
            size -= 2
        return _font(size, weight)

    # ---------- الخلفية: صورة المشهد كاملة (assets/scene.jpg) ----------
    canvas = _full_scene(W, H)
    d = ImageDraw.Draw(canvas) if canvas is not None else None
    if canvas is None:  # ما لقينا الصورة: نرسم الخلفية بالكود مثل قبل
        # ---------- سماء ليل ----------
        canvas = Image.new("RGBA", (W, H))
        d = ImageDraw.Draw(canvas)
        stops = [
            (0.0, (11, 12, 41)),
            (0.40, (22, 22, 64)),
            (0.62, (46, 38, 98)),
            (0.85, (66, 54, 122)),
            (1.0, (30, 26, 70)),
        ]
        for y in range(H):
            t = y / H
            for i in range(len(stops) - 1):
                t0, c0 = stops[i]
                t1, c1 = stops[i + 1]
                if t0 <= t <= t1:
                    k = (t - t0) / (t1 - t0)
                    c = tuple(int(c0[j] + (c1[j] - c0[j]) * k) for j in range(3))
                    break
            d.line([(0, y), (W, y)], fill=c + (255,))

        rnd = random.Random(7)
        for _ in range(100):
            x, y = rnd.randint(0, W), rnd.randint(0, int(H * 0.5))
            r = rnd.choice([1, 1, 1, 2])
            d.ellipse((x - r, y - r, x + r, y + r), fill=(230, 225, 255, rnd.randint(70, 200)))

        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((395, 50, 495, 150), fill=(190, 180, 255, 55))
        canvas.alpha_composite(glow.filter(ImageFilter.GaussianBlur(28)))
        m = Image.new("L", (220, 220), 0)
        md = ImageDraw.Draw(m)
        md.ellipse((50, 50, 150, 150), fill=255)
        md.ellipse((68, 40, 160, 132), fill=0)
        m = m.rotate(-28, resample=Image.BICUBIC)
        canvas.paste(Image.new("RGBA", m.size, (226, 220, 250, 255)), (350, 20), m)

        # غيوم خلفية
        back = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        bd = ImageDraw.Draw(back)
        for cx, cy, rx, ry, a in (
            (200, 290, 250, 42, 70),
            (700, 270, 320, 45, 60),
            (1150, 300, 290, 45, 70),
            (1400, 270, 190, 38, 60),
            (480, 350, 250, 45, 70),
        ):
            bd.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=(110, 92, 176, int(a * 1.5)))
        canvas.alpha_composite(back.filter(ImageFilter.GaussianBlur(24)))

        # الأعمدة
        cols = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        cd = ImageDraw.Draw(cols)
        for cx, top, w, tone, op in (
            (460, 285, 34, 0.6, False),
            (295, 245, 42, 0.7, False),
            (1160, 265, 46, 0.7, False),
            (1390, 215, 54, 0.85, False),
            (70, 190, 60, 0.85, False),
            (905, 195, 70, 0.95, True),
            (630, 130, 110, 1.0, False),
        ):
            _column(cd, cx, top, w, FLOOR, tone, op)
        canvas.alpha_composite(cols.filter(ImageFilter.GaussianBlur(1.2)))

        # أرضية الجسر + المشهد (الجسر والبنت والغيوم) في النص
        floor = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        fd = ImageDraw.Draw(floor)
        fd.rectangle((0, FLOOR, W, FLOOR + 12), fill=(132, 118, 190, 170))
        fd.rectangle((0, FLOOR + 12, W, H), fill=(18, 14, 48, 190))
        canvas.alpha_composite(floor.filter(ImageFilter.GaussianBlur(2)))
        scene = _scene_strip(STRIP_SCALE)
        if scene is not None:
            canvas.alpha_composite(scene, ((W - scene.width) // 2, STRIP_Y))

        fog = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        fgd = ImageDraw.Draw(fog)
        for cx, cy, rx, ry, a in (
            (120, FLOOR - 20, 240, 55, 105),
            (1350, FLOOR - 15, 280, 65, 105),
            (700, H - 10, 780, 50, 80),
        ):
            fgd.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=(140, 120, 200, int(a * 1.2)))
        canvas.alpha_composite(fog.filter(ImageFilter.GaussianBlur(28)))
    d = ImageDraw.Draw(canvas)

    # ---------- بطاقة الشخصية ----------
    _draw_char_card(canvas, CARD_BOX, splash, _ELEMENTS.get(bg) or kind_el, frame)

    # ---------- لوحات زجاجية ----------
    WP_TOP, WP_BOT = 15, 115
    ART_TOP, ART_H, ART_GAP = 123, 88, 6
    outlines = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(outlines)
    _glass2(canvas, od, (ST_X0, 15, ST_X1, PB), 20)
    _glass2(canvas, od, (RX0, WP_TOP, RX1, WP_BOT), 16)
    for i in range(5):
        y = ART_TOP + i * (ART_H + ART_GAP)
        _glass2(canvas, od, (RX0, y, RX1, y + ART_H), 16)
    canvas.alpha_composite(outlines)
    d = ImageDraw.Draw(canvas)

    # ---------- الاسم + الترتيب ----------
    lvl = (avatar.get("propMap") or {}).get("4001", {}).get("val", "?")
    cons = len(avatar.get("talentIdList") or [])
    ny = H - 150
    txt(d, (36, ny), name, fit(d, name, 50, 330, 24, "xbold"), WHITE, stroke=2)
    lf = _font(26, "semi")
    txt(d, (38, ny + 62), f"Lv. {lvl}", lf, GOLD, stroke=2)
    lw = d.textlength(f"Lv. {lvl}", font=lf)
    txt(d, (38 + lw + 22, ny + 62), f"C{cons}", lf, GOLD, stroke=2)

    # ---------- الحقوق ----------
    cf = _font(24, "semi")
    tw = int(d.textlength(CREDIT, font=cf))
    bx0, by0, bh = 18, 14, 46
    bw = tw + 34
    box = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    bdr = ImageDraw.Draw(box)
    bdr.rounded_rectangle(
        (bx0, by0, bx0 + bw, by0 + bh),
        radius=16,
        fill=(16, 12, 50, 190),
        outline=(176, 156, 245, 190),
        width=2,
    )
    canvas.alpha_composite(box)
    d = ImageDraw.Draw(canvas)
    txt(d, (bx0 + 17, by0 + bh // 2), CREDIT, cf, LILAC, "lm")
    ix = bx0 + bw + 10
    for kind in ("instagram", "telegram", "tiktok"):
        canvas.alpha_composite(_social_icon(kind, 40), (ix, by0 + (bh - 40) // 2))
        ix += 40 + 8
    d = ImageDraw.Draw(canvas)

    # ---------- الإحصائيات (أيقونة + اسم + قيمة، مثل Enka) ----------
    fp = avatar.get("fightPropMap") or {}
    rows = []
    for tk, bk, kind, lab in (
        ("2000", "1", "hp", "HP"),
        ("2001", "4", "atk", "ATK"),
        ("2002", "7", "def", "DEF"),
    ):
        total, basev = fp.get(tk, 0), fp.get(bk, 0)
        sub = (f"{basev:,.0f}", f"+{max(total - basev, 0):,.0f}") if basev else None
        rows.append((kind, lab, f"{total:,.0f}", False, sub))
    rows.append(("em", "Elemental Mastery", f"{fp.get('28', 0):.0f}", False, None))
    rows.append(("cr", "Crit Rate", f"{fp.get('20', 0) * 100:.1f}%", True, None))
    rows.append(("cd", "Crit DMG", f"{fp.get('22', 0) * 100:.1f}%", True, None))
    rows.append(("er", "Energy Recharge", f"{fp.get('23', 0) * 100:.1f}%", False, None))
    best = None
    for key, kind, lab in (
        ("30", "phys", "Physical DMG"),
        ("40", "pyro", "Pyro DMG"),
        ("41", "electro", "Electro DMG"),
        ("42", "hydro", "Hydro DMG"),
        ("43", "dendro", "Dendro DMG"),
        ("44", "anemo", "Anemo DMG"),
        ("45", "geo", "Geo DMG"),
        ("46", "cryo", "Cryo DMG"),
    ):
        v = fp.get(key, 0)
        if v > 0 and (best is None or v > best[0]):
            best = (v, kind, lab)
    if best:
        rows.append((best[1], best[2], f"{best[0] * 100:.1f}%", False, None))
    if fp.get("26", 0) > 0:
        rows.append(("heal", "Healing Bonus", f"{fp['26'] * 100:.1f}%", False, None))

    SX_ICON = ST_X0 + 20  # بداية الأيقونة
    SX_VAL = ST_X1 - 20  # نهاية القيمة (يمين)
    top, bottom = 28, PB - 64
    pitch = min(64, (bottom - top) / len(rows))
    vsize = int(min(36, pitch * 0.46))
    lsize = int(min(24, pitch * 0.32))
    isz = int(min(36, pitch * 0.46))
    vfont = _font(vsize, "dxbold")
    sfont = _font(max(13, int(pitch * 0.22)), "medium")
    y = top
    for kind, lab, val, crit, sub in rows:
        cy = y + pitch / 2 - 2
        canvas.alpha_composite(stat_icon(kind, isz), (SX_ICON, int(cy - isz / 2)))
        d = ImageDraw.Draw(canvas)
        vw = d.textlength(val, font=vfont)
        vy = cy - (7 if sub else 0)
        txt(d, (SX_VAL, vy), val, vfont, GOLD if crit else WHITE, "rm", shadow=True)
        lx = SX_ICON + isz + 12
        txt(d, (lx, vy), lab, fit(d, lab, lsize, SX_VAL - vw - 14 - lx, 14, "medium"), LILAC, "lm")
        if sub:
            sy = cy + vsize * 0.5 + 4
            txt(d, (SX_VAL, sy), sub[1], sfont, (120, 230, 150), "rm")
            bx = SX_VAL - d.textlength(sub[1], font=sfont) - 8
            txt(d, (bx, sy), sub[0], sfont, LILAC, "rm")
        ly = int(y + pitch - 2)
        d.line([(SX_ICON, ly), (SX_VAL, ly)], fill=(130, 118, 205), width=1)
        y += pitch
    if rank:  # التوب شغال وفيه ترتيب: يحل مكان Total Crit Value
        txt(d, (SX_ICON, PB - 30), "Akasha Ranking", _font(22, "semi"), GOLD, "lm")
        txt(d, (SX_VAL, PB - 30), rank, _font(38, "dxbold"), GOLD, "rm", shadow=True)
    else:
        total_cv = sum(artifact_cv(a) for a in arts)
        txt(d, (SX_ICON, PB - 30), "Total Crit Value", _font(22, "semi"), GOLD, "lm")
        txt(d, (SX_VAL, PB - 30), f"{total_cv:.1f}", _font(38, "dxbold"), GOLD, "rm", shadow=True)

    # ---------- السلاح ----------
    if weapon:
        flat = weapon.get("flat") or {}
        if weapon_img is not None:
            wi = weapon_img.resize((84, 84))
            canvas.paste(wi, (RX0 + 8, WP_TOP + 8), wi)
        wname = weapon_name(weapon)
        wlvl = (weapon.get("weapon") or {}).get("level", "?")
        aff = list(((weapon.get("weapon") or {}).get("affixMap") or {}).values())
        ref = f"R{aff[0] + 1}" if aff else ""
        wx = RX0 + 108
        txt(d, (wx, WP_TOP + 9), wname, fit(d, wname, 28, RX1 - 14 - wx, 16, "xbold"), WHITE)
        txt(d, (wx, WP_TOP + 44), f"Lv. {wlvl}   {ref}", _font(21, "semi"), GOLD)
        px = wx
        pf = _font(20, "bold")
        for st in (flat.get("weaponStats") or [])[:2]:
            pid = st.get("appendPropId", "")
            _, pv = stat_text(pid, st.get("statValue", 0))
            pw = int(32 + d.textlength(pv, font=pf) + 12)
            layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            ImageDraw.Draw(layer).rounded_rectangle(
                (px, WP_TOP + 67, px + pw, WP_TOP + 95), radius=9, fill=(255, 255, 255, 30)
            )
            canvas.alpha_composite(layer)
            canvas.alpha_composite(stat_icon(_STAT_KIND.get(pid, "atk"), 22), (px + 5, WP_TOP + 70))
            d = ImageDraw.Draw(canvas)
            txt(d, (px + 32, WP_TOP + 82), pv, pf, WHITE, "lm")
            px += pw + 10
    else:
        txt(d, (RX0 + 24, 55), "No weapon data", _font(24, "medium"), LILAC)

    # ---------- الآرتيفاكتس (أيقونات بدون كلام) ----------
    for i in range(min(5, len(arts))):
        y = ART_TOP + i * (ART_H + ART_GAP)
        it = arts[i]
        flat = it.get("flat") or {}
        img = art_imgs[i] if i < len(art_imgs) else None
        if img is not None:
            ai = img.resize((80, 80))
            canvas.paste(ai, (RX0 + 6, y + 4), ai)
        lv = max((it.get("reliquary") or {}).get("level", 1) - 1, 0)
        d = ImageDraw.Draw(canvas)
        txt(d, (RX0 + 46, y + 66), f"+{lv}", _font(18, "bold"), GOLD, "ma", stroke=2)
        main = flat.get("reliquaryMainstat") or {}
        mpid = main.get("mainPropId", "")
        _, mv = stat_text(mpid, main.get("statValue", 0))
        mx = RX0 + 98
        canvas.alpha_composite(stat_icon(_STAT_KIND.get(mpid, "atk"), 26), (mx, y + 8))
        d = ImageDraw.Draw(canvas)
        txt(d, (mx, y + 46), mv, fit(d, mv, 32, 110, 18, "dxbold"), WHITE, "lm", shadow=True)
        txt(d, (mx, y + 72), f"CV {artifact_cv(it):.1f}", _font(18, "semi"), GOLD, "lm")
        for j, s in enumerate((flat.get("reliquarySubstats") or [])[:4]):
            pid = s.get("appendPropId", "")
            _, sv = stat_text(pid, s.get("statValue", 0))
            cx0 = RX0 + 232 + (j % 2) * 195
            cy0 = y + 26 + (j // 2) * 38
            canvas.alpha_composite(stat_icon(_STAT_KIND.get(pid, "atk"), 24), (cx0, cy0 - 12))
            d = ImageDraw.Draw(canvas)
            colr = GOLD if pid in CRIT_PROPS else WHITE
            sv = "+" + sv
            txt(d, (cx0 + 30, cy0), sv, fit(d, sv, 24, 135, 14, "bold"), colr, "lm")

    return pil_to_jpeg(canvas)


# ----------------------------------------------------------------------
# ترتيب الشخصية من Akasha (غير رسمي، إذا فشل ما تطلع الشارة)
# ----------------------------------------------------------------------
AKASHA_URL = "https://akasha.cv/api/getCalculationsForUser/{uid}"


def _best_rank(data, aid):
    """يرجع أفضل نسبة توب للشخصية من رد Akasha، أو None"""
    items = data.get("data") if isinstance(data, dict) else data
    best = None
    for ch in items or []:
        if not isinstance(ch, dict) or str(ch.get("characterId")) != str(aid):
            continue
        calcs = ch.get("calculations") or {}
        vals = calcs.values() if isinstance(calcs, dict) else calcs
        for c in vals:
            if not isinstance(c, dict):
                continue
            rk, out = c.get("ranking"), c.get("outOf")
            if isinstance(rk, (int, float)) and isinstance(out, (int, float)) and rk > 0 and out > 0:
                pct = rk / out * 100
                if best is None or pct < best:
                    best = pct
    if best is None:
        return None
    return f"TOP {best:.1f}%" if best < 1 else f"TOP {best:.0f}%"


async def fetch_rank(uid, aid):
    try:
        async with httpx.AsyncClient(
            timeout=12, headers={"User-Agent": USER_AGENT}, follow_redirects=True
        ) as client:
            r = await client.get(AKASHA_URL.format(uid=uid))
        if r.status_code != 200:
            return None
        return _best_rank(r.json(), aid)
    except Exception:
        log.warning("akasha rank unavailable", exc_info=True)
        return None


async def _fetch_first(cands):
    for c in cands:
        got = await _fetch_icons([c])
        if got and got[0] is not None:
            return got[0]
    return None


async def _generate_own(uid, aid):
    await load_store()
    if char_name(aid).startswith("Character "):
        await load_store(force=True)
    data = await fetch_player(uid)
    avatar = None
    for a in data.get("avatarInfoList") or []:
        if str(a.get("avatarId")) == str(aid):
            avatar = a
            break
    if avatar is None:
        raise RuntimeError("character details are not public")

    # سبلاش مخصص من الأدمن؟ إذا موجود ما نحمّل سبلاش من Enka
    custom_splash = (_custom.get(str(aid)) or {}).get("splash")
    side = ((_store["chars"] or {}).get(str(aid)) or {}).get("SideIconName")
    cands = []
    if not custom_splash and side:
        base = side.replace("UI_AvatarIcon_Side_", "UI_AvatarIcon_")
        cands = [base + "_Card", base, side]  # كارد اللعبة، ثم الأيقونة، ثم الجانبية

    weapon, arts = split_equipment(avatar)
    icons = [(weapon or {}).get("flat", {}).get("icon")]
    icons += [(x.get("flat") or {}).get("icon") for x in arts]
    async def _no_rank():
        return None

    rest, rank, portrait = await asyncio.gather(
        _fetch_icons(icons),
        fetch_rank(uid, aid) if show_top() else _no_rank(),
        _fetch_first(cands),
    )
    if portrait is None and not custom_splash:  # شخصية جديدة: نجرب مصادر إضافية للكارد
        portrait, _ = await _fetch_first_url(card_url_candidates(aid))
    bg = (_custom.get(str(aid)) or {}).get("bg")
    imgs = [portrait] + list(rest)
    if custom_splash:
        from PIL import Image

        imgs[0] = Image.open(io.BytesIO(custom_splash)).convert("RGBA")
        if bg != "Black":  # "Black" = خلي الصورة مثل ما هي
            imgs[0] = strip_black_bg(imgs[0])
    return await asyncio.to_thread(
        _render_own_card,
        avatar,
        char_name(aid),
        weapon,
        arts,
        imgs,
        rank,
        char_element(aid),
        (_custom.get(str(aid)) or {}).get("frame"),
        bg,
    )


def text_build(data, avatar_id):
    """ملخص نصي احتياطي إذا فشلت صورة البيلد"""
    for a in data.get("avatarInfoList") or []:
        if str(a.get("avatarId")) != str(avatar_id):
            continue
        fp = a.get("fightPropMap") or {}
        lvl = (a.get("propMap") or {}).get("4001", {}).get("val", "?")
        cons = len(a.get("talentIdList") or [])
        cr = fp.get("20", 0) * 100
        cd = fp.get("22", 0) * 100
        er = fp.get("23", 0) * 100
        return (
            f"{char_name(avatar_id)}  Lv.{lvl}  C{cons}\n\n"
            f"HP: {fp.get('2000', 0):.0f}\n"
            f"ATK: {fp.get('2001', 0):.0f}\n"
            f"DEF: {fp.get('2002', 0):.0f}\n"
            f"EM: {fp.get('28', 0):.0f}\n"
            f"Crit Rate: {cr:.1f}%\n"
            f"Crit DMG: {cd:.1f}%\n"
            f"ER: {er:.1f}%"
        )
    return None


# ----------------------------------------------------------------------
# الردود التلقائية (كلمة -> رد: نص / صورة / ملف / PDF / فيديو ...)
# ----------------------------------------------------------------------
_replies = {}  # الكلمة المطبّعة -> (kind, file_id, body)


def norm(s):
    """تطبيع: يشيل التشكيل والتطويل، يوحّد الهمزات، ويتجاهل المسافات وحالة الأحرف"""
    s = re.sub(r"[\u064B-\u0652\u0640]", "", s or "")
    s = s.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه"}))
    return re.sub(r"\s+", " ", s).strip().lower()


_ADD_WORDS = {norm(x) for x in ("اضف رد", "اضافة رد", "إضافة رد", "اضف ردا", "add reply")}
_DEL_WORDS = {norm(x) for x in ("حذف رد", "احذف رد", "امسح رد", "del reply")}
_LIST_WORDS = {norm(x) for x in ("الردود", "قائمة الردود", "replies")}
_CANCEL_WORDS = {norm(x) for x in ("الغاء", "إلغاء", "كنسل", "cancel")}


def load_replies():
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute("SELECT word, kind, file_id, body FROM replies")
        rows = cur.fetchall()
    finally:
        conn.close()
    _replies.clear()
    for w, k, f, b in rows:
        _replies[w] = (k, f, b)


def save_reply(word, kind, file_id, body):
    db_run(
        f"INSERT INTO replies (word, kind, file_id, body) VALUES ({PH}, {PH}, {PH}, {PH}) "
        "ON CONFLICT (word) DO UPDATE SET kind = excluded.kind, "
        "file_id = excluded.file_id, body = excluded.body",
        (word, kind, file_id, body),
    )
    _replies[word] = (kind, file_id, body)


def delete_reply(word):
    db_run(f"DELETE FROM replies WHERE word = {PH}", (word,))
    _replies.pop(word, None)


def extract_media(m):
    """يرجع (kind, file_id, body) من أي رسالة، أو None"""
    cap = m.caption
    if m.photo:
        return "photo", m.photo[-1].file_id, cap
    if m.animation:  # لازم قبل document
        return "animation", m.animation.file_id, cap
    if m.video:
        return "video", m.video.file_id, cap
    if m.document:
        return "document", m.document.file_id, cap
    if m.audio:
        return "audio", m.audio.file_id, cap
    if m.voice:
        return "voice", m.voice.file_id, cap
    if m.video_note:
        return "video_note", m.video_note.file_id, None
    if m.sticker:
        return "sticker", m.sticker.file_id, None
    if m.text:
        return "text", None, m.text
    return None


_SENDERS = {
    "photo": "reply_photo",
    "animation": "reply_animation",
    "video": "reply_video",
    "document": "reply_document",
    "audio": "reply_audio",
    "voice": "reply_voice",
    "video_note": "reply_video_note",
    "sticker": "reply_sticker",
}

_KIND_AR = {
    "text": "نص",
    "photo": "صورة",
    "animation": "متحركة",
    "video": "فيديو",
    "document": "ملف",
    "audio": "صوت",
    "voice": "فويس",
    "video_note": "فيديو دائري",
    "sticker": "ستيكر",
}


async def send_reply(message, kind, file_id, body):
    if kind == "text":
        await message.reply_text(body)
        return
    fn = getattr(message, _SENDERS[kind])
    if kind in ("sticker", "video_note"):
        await fn(file_id)
    else:
        await fn(file_id, caption=body or None)


# ---------- الإضافة خطوة بخطوة (للأدمن) ----------
async def start_flow(upd, ctx, step):
    ctx.user_data["flow"] = {"step": step}
    if step == "word":
        await upd.message.reply_text(
            "✍️ أرسل الكلمة اللي تبي البوت يرد عليها.\n(للإلغاء اكتب: الغاء)"
        )
    else:
        await upd.message.reply_text(
            "🗑 أرسل الكلمة اللي تبي تحذف ردها.\n(للإلغاء اكتب: الغاء)"
        )


async def show_replies(upd):
    if not _replies:
        await upd.message.reply_text("ما في ردود محفوظة.")
        return
    await upd.message.reply_text(
        "📋 الردود المحفوظة:\n\n"
        + "\n".join(f"• {w}  →  {_KIND_AR.get(v[0], v[0])}" for w, v in _replies.items())
    )


async def admin_flow(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """يمسك رسائل الأدمن أثناء خطوات إضافة/حذف رد (يشتغل قبل باقي الهاندلرز)"""
    m = upd.message
    st = ctx.user_data.get("flow")
    if not m or not st or not _is_admin(upd):
        return
    text = (m.text or "").strip()
    if text.startswith("/") and not text.lower().startswith("/cancel"):
        return  # أوامر ثانية تشتغل عادي
    if text.lower().startswith("/cancel") or norm(text) in _CANCEL_WORDS:
        ctx.user_data.pop("flow", None)
        await m.reply_text("تم الإلغاء ❌")
        raise ApplicationHandlerStop

    step = st["step"]
    if step in CHAR_STEPS:
        await char_flow(upd, ctx, st, text)
        raise ApplicationHandlerStop
    if step == "word":
        word = norm(text)
        if not word:
            await m.reply_text("أرسل الكلمة كنص عادي.")
            raise ApplicationHandlerStop
        st["word"] = word
        st["step"] = "reply"
        extra = "\n⚠️ هذي الكلمة لها رد قديم وراح ينستبدل." if word in _replies else ""
        await m.reply_text(
            f"✅ الكلمة: {word}{extra}\n\n"
            "الحين أرسل الرد: نص، صورة، ملف، PDF، فيديو، صوت، ستيكر...\n"
            "(للإلغاء اكتب: الغاء)"
        )
        raise ApplicationHandlerStop

    if step == "reply":
        media = extract_media(m)
        if not media:
            await m.reply_text("هذا النوع مو مدعوم. أرسل نص أو صورة أو ملف أو فيديو.")
            raise ApplicationHandlerStop
        word = st["word"]
        await asyncio.to_thread(save_reply, word, *media)
        ctx.user_data.pop("flow", None)
        await m.reply_text(
            f"تم حفظ الرد ✅\nالكلمة: {word}\nالنوع: {_KIND_AR.get(media[0], media[0])}\n\n"
            "جرّب اكتب الكلمة وشوف."
        )
        raise ApplicationHandlerStop

    if step == "del":
        word = norm(text)
        if word not in _replies:
            await m.reply_text("ما لقيت هذي الكلمة. اكتب  الردود  تشوف القائمة، أو اكتب الغاء.")
            raise ApplicationHandlerStop
        await asyncio.to_thread(delete_reply, word)
        ctx.user_data.pop("flow", None)
        await m.reply_text(f"تم حذف الرد على: {word} ✅")
        raise ApplicationHandlerStop


async def cmd_addreply(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """
    /addreply  (بدون شي) = يبدأ الإضافة خطوة بخطوة
    /addreply الكلمة | النص  = رد نصي سريع
    رد (Reply) على رسالة واكتب  /addreply الكلمة  = أي نوع
    """
    if not _is_admin(upd):
        return
    m = upd.message
    parts = (m.text or "").split(None, 1)
    raw = parts[1] if len(parts) > 1 else ""
    src = m.reply_to_message

    if src and raw:
        word, media = norm(raw), extract_media(src)
    elif "|" in raw:
        w, b = raw.split("|", 1)
        word, body = norm(w), b.strip()
        media = ("text", None, body) if body else None
    else:
        await start_flow(upd, ctx, "word")
        return

    if not word or not media:
        await m.reply_text(
            "الاستخدام:\n"
            "• اكتب  اضف رد  وأمشي معك خطوة خطوة\n"
            "• /addreply الكلمة | النص"
        )
        return
    await asyncio.to_thread(save_reply, word, *media)
    await m.reply_text(f"تم حفظ الرد على: {word} ✅ ({_KIND_AR.get(media[0], media[0])})")


async def on_addreply_media(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """ترسل الملف/الصورة والكابشن:  /addreply الكلمة"""
    if not _is_admin(upd):
        return
    m = upd.message
    word = norm(re.sub(r"^/addreply(@\w+)?\s+", "", m.caption or ""))
    media = extract_media(m)
    if not word or not media:
        await m.reply_text("الكابشن لازم يكون:\n/addreply الكلمة")
        return
    await asyncio.to_thread(save_reply, word, media[0], media[1], None)
    await m.reply_text(f"تم حفظ الرد على: {word} ✅ ({_KIND_AR.get(media[0], media[0])})")


async def cmd_delreply(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd):
        return
    parts = (upd.message.text or "").split(None, 1)
    if len(parts) < 2:
        await start_flow(upd, ctx, "del")
        return
    word = norm(parts[1])
    if word not in _replies:
        await upd.message.reply_text("ما لقيت هذي الكلمة. اكتب  /replies  تشوف القائمة.")
        return
    await asyncio.to_thread(delete_reply, word)
    await upd.message.reply_text("تم الحذف ✅")


async def cmd_replies(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd):
        return
    await show_replies(upd)


# ----------------------------------------------------------------------
# أوامر البوت
# ----------------------------------------------------------------------
async def cmd_start(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await upd.message.reply_text(
        "هلا! 👋\n\n"
        "1) أرسل الـ UID حقك (أرقام فقط) وأربطه. تقدر تربط أكثر من حساب.\n"
        "2) اكتب  حسابي  أو  /myaccount  عشان تشوف بروفايلك (إذا عندك أكثر من حساب تختار منهم).\n"
        "3) اضغط على الشخصية عشان تجيك صورة البيلد.\n\n"
        "مهم: في اللعبة فعّل إظهار تفاصيل الشخصيات في البروفايل."
    )



# ----------------------------------------------------------------------
# بطاقة البروفايل (نيم كارد خلفية + أفاتار + اسم/بايو/AR/WL) بنفس شكل اللعبة
# ----------------------------------------------------------------------
PROFILE_W, PROFILE_H = 1280, 598
_NONLATIN_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
]


def namecard_candidates(player):
    """روابط النيم كارد المحتملة (نسخة _P هي اللي تنعرض في البروفايل)"""
    nid = str(player.get("nameCardId") or "")
    if not nid:
        return []
    info = (_store.get("namecards") or {}).get(nid) or {}
    pics = info.get("picPath") or []
    if isinstance(pics, str):
        pics = [pics]
    names = [p for p in pics if p.endswith("_P")]
    names += [p for p in pics if not p.endswith("_P") and not p.endswith("_Alpha")]
    icon = info.get("icon") or ""
    if icon.startswith("UI_NameCardIcon_"):
        base = icon[len("UI_NameCardIcon_"):]
        names += ["UI_NameCardPic_%s_P" % base, "UI_NameCardPic_%s" % base]
    elif icon.startswith("UI_NameCardPic_"):
        # الصيغة الحالية في namecards.json: icon هو نفسه اسم صورة البروفايل
        base = icon[:-2] if icon.endswith("_P") else icon
        names += [base + "_P", icon, base]
    seen, urls = set(), []
    for n in names:
        if n in seen:
            continue
        seen.add(n)
        urls.append(ENKA_UI.format(icon=n))
        for host in EXTRA_CARD_HOSTS:
            urls.append(host.format(n=n))
    return urls


def pfp_candidates(player):
    """روابط الأفاتار المحتملة من كل المصادر"""
    pp = player.get("profilePicture") or {}
    icons = []
    if "id" in pp:
        ic = ((_store.get("pfps") or {}).get(str(pp["id"])) or {}).get("iconPath")
        if ic:
            icons.append(ic)
        # تشويفة للأفاتارات اللي رقمها هو رقم الشخصية نفسه
        icons += _icon_bases(pp["id"])
    if "avatarId" in pp:
        icons += _icon_bases(pp["avatarId"])
    seen, urls = set(), []
    for ic in icons:
        if ic in seen:
            continue
        seen.add(ic)
        urls.append(ENKA_UI.format(icon=ic))
        for host in EXTRA_CARD_HOSTS:
            urls.append(host.format(n=ic))
    return urls


_GFONT_FILES = {"bold": "SourceSans3-Bold.ttf", "semi": "SourceSans3-Semibold.ttf"}
_GFONT_CACHE = {}


def _gfont(size, weight="bold"):
    """خط البروفايل (قريب من خط اللعبة). إذا ملف الخط مفقود يرجع للخط القديم."""
    from PIL import ImageFont

    w = "bold" if weight in ("bold", "xbold", "dbold", "dxbold") else "semi"
    key = (size, w)
    if key in _GFONT_CACHE:
        return _GFONT_CACHE[key]
    f = None
    path = _gfont_path(w)
    if path:
        try:
            f = ImageFont.truetype(path, size)
        except Exception:
            log.warning("profile font unreadable: %s", path)
    if f is None:
        f = _font(size, weight)
        return f  # ما نخزنه، عشان نعيد المحاولة لاحقاً
    _GFONT_CACHE[key] = f
    return f


_GFONT_URL = "https://github.com/adobe-fonts/source-sans/raw/release/TTF/"
_gfont_fail_ts = [0.0]


def _gfont_path(w):
    """يرجع مسار ملف الخط؛ إذا مفقود ينزّله تلقائياً (مرة وحدة) من GitHub."""
    name = _GFONT_FILES[w]
    for d in (_FONT_DIR, "/tmp/bot_fonts"):
        fp = os.path.join(d, name)
        if os.path.isfile(fp) and os.path.getsize(fp) > 100000:
            return fp
    if time.time() - _gfont_fail_ts[0] < 300:
        return None
    for d in (_FONT_DIR, "/tmp/bot_fonts"):
        try:
            os.makedirs(d, exist_ok=True)
            r = httpx.get(_GFONT_URL + name, timeout=25, follow_redirects=True,
                          headers={"User-Agent": USER_AGENT})
            r.raise_for_status()
            if len(r.content) < 100000:
                raise ValueError("bad font download")
            fp = os.path.join(d, name)
            with open(fp, "wb") as fh:
                fh.write(r.content)
            log.info("downloaded font %s", name)
            return fp
        except Exception:
            log.warning("font download failed (%s)", d, exc_info=True)
    _gfont_fail_ts[0] = time.time()
    return None


def _prof_font(size, text, weight="bold"):
    from PIL import ImageFont

    if text and any(ord(c) > 0x24F for c in text):
        for p in _NONLATIN_FONTS:
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return _gfont(size, weight)


def _shape_text(text):
    """يرتب العربي (يشبك الحروف + اتجاه اليمين لليسار) إذا المكتبات موجودة"""
    if not any("\u0600" <= c <= "\u06ff" for c in text):
        return text
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display

        return get_display(arabic_reshaper.reshape(text))
    except Exception:
        return text


def _fit(draw, text, weight, size, max_w, min_size=24):
    """يصغر الخط لين يركب في العرض، وإذا ما ركب يقص بنقاط"""
    text = _shape_text(text)
    while size > min_size:
        f = _prof_font(size, text, weight)
        if draw.textlength(text, font=f) <= max_w:
            return text, f
        size -= 2
    f = _prof_font(min_size, text, weight)
    while len(text) > 1 and draw.textlength(text + "…", font=f) > max_w:
        text = text[:-1]
    return text + "…", f


def _wrap_bio(draw, text, weight, size, max_w, max_lines=2):
    words = text.replace("\n", " ").split()
    lines, cur = [], ""
    f = _prof_font(size, text, weight)
    for w in words:
        t = (cur + " " + w).strip()
        if draw.textlength(_shape_text(t), font=f) <= max_w or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip() + "…"
    return [_fit(draw, ln, weight, size, max_w, min_size=24) for ln in lines]


def render_profile_card(player, uid, avatar_img=None, bg_img=None):
    from PIL import Image, ImageDraw, ImageFilter

    W, H = PROFILE_W, PROFILE_H
    if bg_img is not None:
        k = max(W / bg_img.width, H / bg_img.height)
        im = bg_img.convert("RGBA").resize(
            (int(bg_img.width * k) + 1, int(bg_img.height * k) + 1), Image.LANCZOS
        )
        l, t = (im.width - W) // 2, (im.height - H) // 2
        canvas = im.crop((l, t, l + W, t + H))
    else:  # ما لقينا النيم كارد: خلفية بنية بسيطة
        canvas = Image.new("RGBA", (W, H), (88, 66, 54, 255))
        g = Image.linear_gradient("L").resize((H, W)).rotate(90, expand=True).resize((W, H))
        canvas = Image.composite(
            Image.new("RGBA", (W, H), (60, 44, 38, 255)), canvas, g.transpose(Image.FLIP_LEFT_RIGHT)
        )

    cream = (240, 232, 215, 255)

    def shadow_text(xy, txt, font, anchor="lm"):
        nonlocal canvas
        sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(sh).text(
            (xy[0] + 2, xy[1] + 3), txt, font=font, fill=(0, 0, 0, 170), anchor=anchor
        )
        canvas = Image.alpha_composite(canvas, sh.filter(ImageFilter.GaussianBlur(2.2)))
        ImageDraw.Draw(canvas).text(xy, txt, font=font, fill=cream, anchor=anchor)

    # الأفاتار (دائري، بدون إطار)
    cx, cy, R = 205, 170, 118
    if avatar_img is not None:
        av = avatar_img.convert("RGBA").resize((2 * R, 2 * R), Image.LANCZOS)
    else:
        av = Image.new("RGBA", (2 * R, 2 * R), (70, 70, 90, 255))
        _ch = (str(player.get("nickname") or "?").strip() or "?")[0].upper()
        ImageDraw.Draw(av).text((R, R), _ch, font=_prof_font(120, _ch), fill=(220, 220, 235, 255), anchor="mm")
    m = Image.new("L", (2 * R * 4, 2 * R * 4), 0)
    ImageDraw.Draw(m).ellipse((0, 0, 2 * R * 4 - 1, 2 * R * 4 - 1), fill=255)
    m = m.resize((2 * R, 2 * R), Image.LANCZOS)
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(sh).ellipse((cx - R, cy - R + 6, cx + R, cy + R + 6), fill=(0, 0, 0, 130))
    canvas = Image.alpha_composite(canvas, sh.filter(ImageFilter.GaussianBlur(8)))
    av_bg = Image.new("RGBA", av.size, (52, 46, 68, 255))
    av = Image.alpha_composite(av_bg, av)
    canvas.paste(av, (cx - R, cy - R), m)

    # بلاطة الـ UID
    d = ImageDraw.Draw(canvas, "RGBA")
    d.rounded_rectangle((28, 350, 380, 402), radius=26, fill=(40, 38, 52, 205), outline=(150, 150, 170, 200), width=2)
    d.text((204, 376), "UID %s" % uid, font=_gfont(38, "semi"), fill=cream, anchor="mm")

    # الاسم والبايو
    nick = str(player.get("nickname") or "?")
    txt, f = _fit(d, nick, "bold", 76, 800, 36)
    sig = str(player.get("signature") or "").strip()
    bio_lines = _wrap_bio(d, sig, "semi", 40, 800) if sig else []

    # مربعات رصاصية شفافة خلف الكلام (مثل اللعبة)
    PX0, PX1 = 392, 1248
    head_bottom = 188 + 46 * (len(bio_lines) - 1) + 32 if bio_lines else 150
    stats_top, stats_bottom = 330 - 46, 430 + 46
    panels = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(panels)
    pd.rounded_rectangle((PX0, 38, PX1, head_bottom), radius=18, fill=(34, 32, 38, 112))
    pd.rounded_rectangle((PX0, stats_top, PX1, stats_bottom), radius=18, fill=(34, 32, 38, 112))
    canvas = Image.alpha_composite(canvas, panels)
    d = ImageDraw.Draw(canvas, "RGBA")

    shadow_text((415, 100), txt, f)
    y = 188
    for txt, f in bio_lines:
        shadow_text((415, y), txt, f)
        y += 46

    # AR / WL
    def row(yy, label, val):
        shadow_text((415, yy), label, _gfont(50, "semi"))
        shadow_text((1138, yy), str(val), _gfont(50, "semi"), "rm")
        dd = ImageDraw.Draw(canvas, "RGBA")
        dd.ellipse((1168, yy - 24, 1216, yy + 24), fill=(235, 238, 245, 255))
        dd.text((1192, yy), "i", font=_gfont(36, "bold"), fill=(70, 100, 150, 255), anchor="mm")

    row(330, "Adventure Rank", player.get("level", "?"))
    row(430, "World Level", player.get("worldLevel", "?"))
    return canvas


GDB_NAMECARD_URL = "https://genshin-db-api.vercel.app/api/v5/namecards?query={q}&resultLanguage=English&queryLanguages=English"
_gdb_cache = {}


async def _namecard_names_from_gdb_raw(nid):
    """مصدر احتياطي: genshin-db يجيب أسماء ملفات النيم كارد حسب رقمه"""
    try:
        async with httpx.AsyncClient(
            timeout=8, headers={"User-Agent": USER_AGENT}, follow_redirects=True
        ) as client:
            r = await client.get(GDB_NAMECARD_URL.format(q=nid))
            if r.status_code != 200:
                return []
            data = r.json()
    except Exception:
        log.warning("genshin-db namecard lookup failed", exc_info=True)
        return []
    items = data if isinstance(data, list) else [data]
    names = []
    for it in items:
        if not isinstance(it, dict) or str(it.get("id")) != str(nid):
            continue
        im = it.get("images") or {}
        for k in ("filename_background", "filename_banner", "filename_icon"):
            v = im.get(k)
            if isinstance(v, str) and v:
                names.append(v)
    return names


async def _namecard_names_from_gdb(nid):
    if nid in _gdb_cache:
        return _gdb_cache[nid]
    res = await _namecard_names_from_gdb_raw(nid)
    if res:
        _gdb_cache[nid] = res
    return res


def _urls_for_names(names):
    out, seen = [], set()
    for n in names:
        if n in seen:
            continue
        seen.add(n)
        out.append(ENKA_UI.format(icon=n))
        for host in EXTRA_CARD_HOSTS:
            out.append(host.format(n=n))
    return out


_BOT = [None]
_diag_sent = {}


async def _profile_diag(p):
    nid = str(p.get("nameCardId") or "")
    pp = p.get("profilePicture") or {}
    nc = (_store.get("namecards") or {}).get(nid)
    lines = [
        f"nameCardId: {nid or 'ما جا من Enka'}",
        f"في namecards.json: {'نعم ' + str(nc)[:160] if nc else 'لا'} (عدد المحفوظ: {len(_store.get('namecards') or {})})",
        f"profilePicture: {pp}",
        f"كل مفاتيح playerInfo: {sorted(p.keys())}",
        f"في pfps.json: {'نعم' if str(pp.get('id')) in (_store.get('pfps') or {}) else 'لا'} (عدد المحفوظ: {len(_store.get('pfps') or {})})",
    ]
    nurls = namecard_candidates(p) + _urls_for_names(await _namecard_names_from_gdb(nid) if nid else [])
    groups = [("نيم كارد", nurls), ("أفاتار", pfp_candidates(p))]
    async with httpx.AsyncClient(
        timeout=10, headers={"User-Agent": USER_AGENT}, follow_redirects=True
    ) as client:
        for title, urls in groups:
            lines.append(f"\n{title}: {len(urls)} رابط")
            for u in list(dict.fromkeys(urls))[:8]:
                try:
                    r = await client.get(u)
                    st = r.status_code
                except Exception as e:
                    st = type(e).__name__
                lines.append(f"{st}  {u.split('//', 1)[1][:70]}")
    return "\n".join(lines)[:3800]


async def cmd_profiledebug(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """للأدمن: /profiledebug UID  يوريك ليش النيم كارد/الأفاتار ما طلع"""
    if not _is_admin(upd):
        return
    uid = (ctx.args[0] if ctx.args else "").strip()
    if not UID_RE.match(uid):
        await upd.message.reply_text("اكتب: /profiledebug UID")
        return
    await load_store(force=True)
    data = await fetch_player(uid)
    await upd.message.reply_text(await _profile_diag(data.get("playerInfo") or {}))


async def _report_missing(p, uid, what):
    """يرسل للأدمن تقرير تلقائي (مرة كل 6 ساعات لكل نيم كارد) إذا ما انلقى النيم كارد أو الأفاتار"""
    key = (str(p.get("nameCardId")), str((p.get("profilePicture") or {}).get("id")), what)
    if time.time() - _diag_sent.get(key, 0) < 6 * 3600:
        return
    _diag_sent[key] = time.time()
    bot = _BOT[0]
    if not bot:
        return
    try:
        text = f"⚠️ ما لقيت {what} للحساب {uid}\n\n" + await _profile_diag(p)
    except Exception as e:
        text = f"⚠️ ما لقيت {what} للحساب {uid} (وفشل التشخيص: {e})"
    for admin in ADMIN_IDS:
        try:
            await bot.send_message(admin, text[:4000])
        except Exception:
            pass


async def build_profile_image(p, uid):
    """يرجع (بطاقة JPEG أو None, صورة الأفاتار PIL أو None).
    البطاقة ما تنرسم إلا إذا لقينا النيم كارد؛ بدونه نرجع للطريقة القديمة (أفاتار + نص)."""
    nid = str(p.get("nameCardId") or "")
    pp = p.get("profilePicture") or {}
    missing = (
        (nid and nid not in (_store.get("namecards") or {}))
        or ("id" in pp and str(pp["id"]) not in (_store.get("pfps") or {}))
    )
    # تحديث خفيف كل 5 دقايق، وفوري (قوي) إذا نيم كارد/أفاتار جديد ما وصل للمخزن
    try:
        await asyncio.wait_for(refresh_cards_data(force=bool(missing)), 25)
    except Exception:
        log.warning("cards data refresh timed out/failed")
    bg = None
    if nid:
        bg, _ = await _fetch_first_fast(namecard_candidates(p))
        if bg is None:
            gdb = await _namecard_names_from_gdb(nid)
            if gdb:
                bg, _ = await _fetch_first_fast(_urls_for_names(gdb))
    av, _ = await _fetch_first_fast(pfp_candidates(p))
    if bg is None:
        log.warning("namecard not found for %s (id=%s)", uid, nid)
        asyncio.create_task(_report_missing(p, uid, "النيم كارد"))
    if av is None:
        log.warning("avatar not found for %s (%s)", uid, pp)
        asyncio.create_task(_report_missing(p, uid, "الأفاتار"))
    if bg is None:
        return None, av
    img = await asyncio.to_thread(render_profile_card, p, uid, av, bg)
    return await asyncio.to_thread(pil_to_jpeg, img), av


async def send_account(message, uid, owner_id):
    await load_store()
    data = await fetch_player(uid)
    p = data.get("playerInfo") or {}
    if any(
        char_name(a.get("avatarId")).startswith("Character ")
        for a in p.get("showAvatarInfoList") or []
    ):
        await load_store(force=True)
    nick = p.get("nickname", "؟")
    caption = (
        f"👤 {nick}\n"
        f"UID: {uid}\n"
        f"AR: {p.get('level', '?')}   WL: {p.get('worldLevel', '?')}\n"
    )
    sig = p.get("signature")
    if sig:
        caption += f"📝 {sig}\n"

    avatars = p.get("showAvatarInfoList") or []
    rows, row = [], []
    for a in avatars:
        aid = a.get("avatarId")
        if aid is None:
            continue
        label = f"{char_name(aid)} • Lv.{a.get('level', '?')}"
        row.append(InlineKeyboardButton(label, callback_data=f"b:{aid}:{uid}:{owner_id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if rows:
        caption += "\nاضغط على شخصية عشان تشوف البيلد 👇"
    else:
        caption += "\nما في شخصيات معروضة في البروفايل (من اللعبة حط شخصيات في العرض)."
    rows.insert(
        0,
        [
            InlineKeyboardButton("➕ إضافة حساب", callback_data=f"chg:{owner_id}"),
            InlineKeyboardButton("🗑 حذف هذا الحساب", callback_data=f"del:{uid}:{owner_id}"),
        ],
    )
    markup = InlineKeyboardMarkup(rows)

    img, av = None, None
    try:
        img, av = await asyncio.wait_for(build_profile_image(p, uid), 40)
    except Exception:
        log.exception("profile card failed")
    if img:
        # الاسم/UID/AR/WL/البايو صارت داخل الصورة، فالكابشن يكفي منه آخر سطر
        caption = caption.rsplit("\n\n", 1)[1] if "\n\n" in caption else caption
    elif av is not None:
        # بدون نيم كارد: الشكل القديم (صورة الأفاتار + النص تحتها)
        def _flat(a):
            a = a.copy()
            a.thumbnail((512, 512))
            return pil_to_jpeg(a, bg=(45, 40, 60))

        img = await asyncio.to_thread(_flat, av)
    else:
        url = pfp_url(p)
        if url:
            img = await download(url)
    if img:
        await message.reply_photo(photo=img, caption=caption, reply_markup=markup)
    else:
        # لا نيم كارد ولا أفاتار: نص فقط
        await message.reply_text(caption, reply_markup=markup)


async def show_account(message, uid, owner_id):
    wait = await message.reply_text("⏳ جاري جلب البروفايل...")
    try:
        await send_account(message, uid, owner_id)
    except EnkaError as e:
        await message.reply_text(e.arabic())
    except Exception:
        log.exception("account failed")
        await message.reply_text("صار خطأ. جرب مرة ثانية بعد شوي.")
    finally:
        try:
            await wait.delete()
        except Exception:
            pass


async def handle_account(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = upd.effective_user.id
    uids = await asyncio.to_thread(get_uids, user_id)
    if not uids:
        await upd.message.reply_text("ما عندك UID مربوط. أرسل الـ UID حقك وأربطه.")
        return
    if len(uids) == 1:
        # حساب واحد: يفتحه على طول
        await show_account(upd.message, uids[0], user_id)
        return
    # أكثر من حساب: أزرار فيها الـ UIDs
    rows = [
        [InlineKeyboardButton(f"UID: {u}", callback_data=f"acc:{u}:{user_id}")]
        for u in uids
    ]
    await upd.message.reply_text(
        "اختر الحساب اللي تبي تشوفه 👇", reply_markup=InlineKeyboardMarkup(rows)
    )


async def on_text(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not upd.message or not upd.message.text:
        return
    text = upd.message.text.strip()
    user_id = upd.effective_user.id

    # ---- كلمات الأدمن لإدارة الردود ----
    if _is_admin(upd):
        n = norm(text)
        if n in _ADD_WORDS:
            await start_flow(upd, ctx, "word")
            return
        if n in _DEL_WORDS:
            await start_flow(upd, ctx, "del")
            return
        if n in _LIST_WORDS:
            await show_replies(upd)
            return
        if n in _PANEL_WORDS:
            await send_panel(ctx.bot, upd.message.chat_id, user_id)
            return

    # ---- الردود التلقائية ----
    r = _replies.get(norm(text))
    if r:
        await send_reply(upd.message, *r)
        return

    if text.lower() in ACCOUNT_WORDS:
        await handle_account(upd, ctx)
        return

    if not UID_RE.match(text):
        return

    uids = await asyncio.to_thread(get_uids, user_id)
    if text in uids:
        await upd.message.reply_text(
            "هذا الحساب مربوط من قبل ✅\nاكتب  حسابي  عشان تشوف البروفايل."
        )
        return

    try:
        data = await fetch_player(text)
    except EnkaError as e:
        await upd.message.reply_text(e.arabic())
        return
    except Exception:
        log.exception("verify failed")
        await upd.message.reply_text("ما قدرت أتأكد من الـ UID الحين. جرب بعد شوي.")
        return

    p = data.get("playerInfo") or {}
    msg = (
        f"اللاعب: {p.get('nickname', '؟')}\n"
        f"AR: {p.get('level', '?')}\n"
        f"UID: {text}\n\n"
        "تبغى تربط هذا الحساب؟"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ ربط", callback_data=f"bind:{text}:{user_id}"),
                InlineKeyboardButton("❌ إلغاء", callback_data=f"cancel:{user_id}"),
            ]
        ]
    )
    await upd.message.reply_text(msg, reply_markup=kb)


# ----------------------------------------------------------------------
# تقييم الشخصية (Character Rating) v2: أسئلة مبنية على مهارات الشخصية الفعلية
# ----------------------------------------------------------------------
_LRI, _PDI = "\u2066", "\u2069"


def en(t):
    """يعزل الإنجليزي داخل الجملة العربية عشان ما تتلخبط يمين/يسار"""
    return f"{_LRI}{t}{_PDI}"


_SLOT_EN = {
    "EQUIP_BRACER": "Flower", "EQUIP_NECKLACE": "Plume", "EQUIP_SHOES": "Sands",
    "EQUIP_RING": "Goblet", "EQUIP_DRESS": "Circlet",
}
_ELEM_DMG_PROP = {
    "Fire": "FIGHT_PROP_FIRE_ADD_HURT", "Water": "FIGHT_PROP_WATER_ADD_HURT",
    "Electric": "FIGHT_PROP_ELEC_ADD_HURT", "Ice": "FIGHT_PROP_ICE_ADD_HURT",
    "Wind": "FIGHT_PROP_WIND_ADD_HURT", "Rock": "FIGHT_PROP_ROCK_ADD_HURT",
    "Grass": "FIGHT_PROP_GRASS_ADD_HURT",
}
_ELEM_EN = {"Fire": "Pyro", "Water": "Hydro", "Electric": "Electro", "Ice": "Cryo",
            "Wind": "Anemo", "Rock": "Geo", "Grass": "Dendro"}
_SCALE_PROPS = {
    "HP": ("FIGHT_PROP_HP_PERCENT", "FIGHT_PROP_HP"),
    "ATK": ("FIGHT_PROP_ATTACK_PERCENT", "FIGHT_PROP_ATTACK"),
    "DEF": ("FIGHT_PROP_DEFENSE_PERCENT", "FIGHT_PROP_DEFENSE"),
    "EM": ("FIGHT_PROP_ELEMENT_MASTERY", "FIGHT_PROP_ELEMENT_MASTERY"),
}
_PCT_TO_SCALE = {v[0]: k for k, v in _SCALE_PROPS.items()}

# خيارات الأزرار (حد أقصى 10 عشان كل إجابة رقم واحد)
GRID_CR = [0, 5, 10, 15, 20, 25, 30, 40, 50, 60]
GRID_CD = [0, 10, 20, 30, 40, 50, 60, 80, 100, 120]
GRID_PCT = [0, 10, 20, 30, 40, 50, 60, 80, 100, 120]  # ATK% / DEF%
GRID_HP = [0, 10, 20, 25, 30, 40, 50, 60, 80, 100]
GRID_EM = [0, 25, 50, 75, 100, 150, 200, 250, 300, 400]

_GDB = "https://raw.githubusercontent.com/theBowja/genshin-db/main/src/data/English/"
_KIT_CACHE = {}  # key -> (time, kit or None)
_GDB_KEYS = {"t": 0.0, "keys": []}

_STAT_PATTERNS = [("CR", r"CRIT Rate"), ("CD", r"CRIT DMG"), ("EM", r"Elemental Mastery"),
                  ("ER", r"Energy Recharge"), ("ATK", r"ATK"), ("HP", r"Max HP"), ("DEF", r"DEF")]
_NUM = r"(\d+(?:\.\d+)?)\s*(%?)"
_REACTION_WORDS = ["Swirl", "Bloom", "Hyperbloom", "Burgeon", "Quicken", "Aggravate", "Spread",
                   "Burning", "Vaporize", "Melt", "Frozen", "Shatter", "Overloaded",
                   "Electro-Charged", "Superconduct", "Crystallize", "Lunar"]


def char_name_en(aid):
    k = str(aid)
    h = ((_store["chars"] or {}).get(k) or {}).get("NameTextMapHash")
    if h is not None:
        n = (_store["loc"] or {}).get(str(h))
        if n:
            return n
    n = (_store["names"] or {}).get(k)
    if n:
        return n
    return ((_store["hk"] or {}).get(k) or {}).get("name") or ""


def _norm_key(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _sentences(t):
    t = re.sub(r"\s+", " ", t or "")
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|·", t) if s.strip()]


def parse_buffs(text, src):
    out = []
    for s in _sentences(text):
        if not re.search(r"increase|gain|bonus", s, re.I):
            continue
        for key, pat in _STAT_PATTERNS:
            m = (re.search(rf"(?:{pat})[^.%]{{0,40}}?(?:increase[sd]?|boosted|raised)\s+by\s+{_NUM}", s, re.I)
                 or re.search(rf"increase[sd]?[^.%]{{0,60}}?(?:{pat})[^.%]{{0,20}}?\bby\s+{_NUM}", s, re.I))
            if m:
                val, pct = float(m.group(1)), m.group(2) == "%"
                if val >= (2 if pct else 10):
                    txt = s if len(s) <= 150 else s[:150].rsplit(" ", 1)[0] + "…"
                    out.append({"src": src, "stat": key, "val": val, "pct": pct, "text": txt})
                break
    return out


def parse_kit(talents, consts, cons):
    kit = {"scale_kit": {"HP": 0, "ATK": 0, "DEF": 0, "EM": 0}, "reactions": set(), "buffs": [],
           "dendro": False, "cryo": False}
    default_atk = 0
    alltext = []
    for k in ("combat1", "combat2", "combat3", "passive1", "passive2", "passive3"):
        t = (talents or {}).get(k) or {}
        alltext.append(t.get("description") or "")
        if k in ("combat2", "combat3"):
            for lab in (t.get("attributes") or {}).get("labels") or []:
                name = lab.split("|")[0]
                if re.search(r"Max HP", lab):
                    kit["scale_kit"]["HP"] += 1
                elif re.search(r"Elemental Mastery", lab):
                    kit["scale_kit"]["EM"] += 1
                elif re.search(r"\bDEF\b", lab):
                    kit["scale_kit"]["DEF"] += 1
                elif re.search(r"\bATK\b", lab):
                    kit["scale_kit"]["ATK"] += 1
                elif re.search(r"DMG", name) and "Bonus" not in name and "Increase" not in name:
                    default_atk += 1
        if k.startswith("passive"):
            kit["buffs"] += parse_buffs(t.get("description"), t.get("name") or k)
    if not any(kit["scale_kit"].values()):
        kit["scale_kit"]["ATK"] = max(default_atk, 1)
    for i in range(1, min(cons, 6) + 1):
        c = (consts or {}).get(f"c{i}") or {}
        txt = c.get("effect") or c.get("description") or ""
        alltext.append(txt)
        kit["buffs"] += parse_buffs(txt, f"C{i} {c.get('name') or ''}".strip())
    blob = " ".join(alltext)
    for w in _REACTION_WORDS:
        if re.search(rf"\b{w}", blob):
            kit["reactions"].add(w)
    kit["dendro"] = bool(re.search(r"Dendro|Quicken|Aggravate|Spread|Bloom|Burgeon|Burning", blob))
    kit["cryo"] = bool(re.search(r"Frozen|Shatter|Superconduct|Melt", blob))
    return kit


async def _gdb_keys():
    if time.time() - _GDB_KEYS["t"] < 21600 and _GDB_KEYS["keys"]:
        return _GDB_KEYS["keys"]
    try:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": USER_AGENT}) as c:
            r = await c.get("https://api.github.com/repos/theBowja/genshin-db/contents/src/data/English/characters")
            r.raise_for_status()
            _GDB_KEYS["keys"] = [x["name"][:-5] for x in r.json() if x["name"].endswith(".json")]
            _GDB_KEYS["t"] = time.time()
    except Exception:
        log.warning("genshin-db key list failed")
    return _GDB_KEYS["keys"]


async def fetch_kit(name_en, cons):
    """مهارات الشخصية من genshin-db. يرجع None إذا ما لقاها (شخصية جديدة/اسم مختلف)"""
    key = _norm_key(name_en)
    if not key:
        return None
    ck = (key, cons)
    hit = _KIT_CACHE.get(ck)
    if hit and time.time() - hit[0] < (21600 if hit[1] else 300):
        return hit[1]
    kit = None
    try:
        async with httpx.AsyncClient(timeout=12, follow_redirects=True,
                                     headers={"User-Agent": USER_AGENT}) as c:
            cand = [key]
            for k2 in await _gdb_keys():
                if k2 != key and (k2 in key or key in k2):
                    cand.append(k2)
            import difflib
            cand += [k for k in difflib.get_close_matches(key, await _gdb_keys(), n=1, cutoff=0.8) if k not in cand]
            for k in cand[:3]:
                rt = await c.get(f"{_GDB}talents/{k}.json")
                if rt.status_code != 200:
                    continue
                rc = await c.get(f"{_GDB}constellations/{k}.json")
                kit = parse_kit(rt.json(), rc.json() if rc.status_code == 200 else {}, cons)
                break
    except Exception:
        log.warning("fetch_kit failed for %s", name_en, exc_info=True)
    _KIT_CACHE[ck] = (time.time(), kit)
    return kit


def rating_grade_piece(cv):
    return "S" if cv >= 35 else "A" if cv >= 25 else "B" if cv >= 15 else "C"


def rating_grade_total(t):
    return "S" if t >= 220 else "A" if t >= 180 else "B" if t >= 140 else "C"


def _build_votes(avatar):
    weapon, arts = split_equipment(avatar)
    votes = {"HP": 0.0, "ATK": 0.0, "DEF": 0.0, "EM": 0.0}
    for a in arts:
        flat = a.get("flat") or {}
        et = flat.get("equipType")
        k = _PCT_TO_SCALE.get((flat.get("reliquaryMainstat") or {}).get("mainPropId", ""))
        if k:
            votes[k] += 3.0 if et == "EQUIP_SHOES" else 1.0
        for s in flat.get("reliquarySubstats") or []:
            k = _PCT_TO_SCALE.get(s.get("appendPropId", ""))
            if k:
                votes[k] += 0.3
    if weapon:
        for st in ((weapon.get("flat") or {}).get("weaponStats") or [])[1:2]:
            k = _PCT_TO_SCALE.get(st.get("appendPropId", ""))
            if k:
                votes[k] += 1.5
    return votes


def detect_scaling(avatar, kit=None):
    """الستات الأساسي: من مهارات الشخصية (إذا متوفرة) + البيلد نفسه"""
    votes = _build_votes(avatar)
    if kit:
        for k, n in kit["scale_kit"].items():
            votes[k] += 2.0 * n
    best = max(votes, key=votes.get)
    return best if votes[best] > 0 else "ATK"


# ---------------- تقييم القطع (Artifact Rating): بدون أسئلة ----------------
_MAXROLL = {
    "FIGHT_PROP_CRITICAL": 3.89, "FIGHT_PROP_CRITICAL_HURT": 7.77,
    "FIGHT_PROP_ATTACK_PERCENT": 5.83, "FIGHT_PROP_HP_PERCENT": 5.83,
    "FIGHT_PROP_DEFENSE_PERCENT": 7.29, "FIGHT_PROP_ELEMENT_MASTERY": 23.31,
    "FIGHT_PROP_CHARGE_EFFICIENCY": 6.48, "FIGHT_PROP_ATTACK": 19.45,
    "FIGHT_PROP_HP": 298.75, "FIGHT_PROP_DEFENSE": 23.15,
}
_FLAT_PROPS = {"FIGHT_PROP_ATTACK", "FIGHT_PROP_HP", "FIGHT_PROP_DEFENSE", "FIGHT_PROP_ELEMENT_MASTERY"}
_SHORT = {
    "FIGHT_PROP_CRITICAL": "Crit Rate", "FIGHT_PROP_CRITICAL_HURT": "Crit DMG",
    "FIGHT_PROP_ATTACK_PERCENT": "ATK%", "FIGHT_PROP_HP_PERCENT": "HP%",
    "FIGHT_PROP_DEFENSE_PERCENT": "DEF%", "FIGHT_PROP_ELEMENT_MASTERY": "EM",
    "FIGHT_PROP_CHARGE_EFFICIENCY": "ER", "FIGHT_PROP_ATTACK": "ATK",
    "FIGHT_PROP_HP": "HP", "FIGHT_PROP_DEFENSE": "DEF", "FIGHT_PROP_HEAL_ADD": "Healing",
    "FIGHT_PROP_PHYSICAL_ADD_HURT": "Physical DMG", "FIGHT_PROP_FIRE_ADD_HURT": "Pyro DMG",
    "FIGHT_PROP_WATER_ADD_HURT": "Hydro DMG", "FIGHT_PROP_ELEC_ADD_HURT": "Electro DMG",
    "FIGHT_PROP_ICE_ADD_HURT": "Cryo DMG", "FIGHT_PROP_WIND_ADD_HURT": "Anemo DMG",
    "FIGHT_PROP_ROCK_ADD_HURT": "Geo DMG", "FIGHT_PROP_GRASS_ADD_HURT": "Dendro DMG",
}
_CRIT_CV_UNIT = 7.77  # قيمة رولة كريت كاملة بـCV


def _fmt_val(pid, v):
    return f"{v:,.0f}" if pid in _FLAT_PROPS else f"{v:.1f}%"


def _sub_weight(pid, scale):
    if pid in ("FIGHT_PROP_CRITICAL", "FIGHT_PROP_CRITICAL_HURT"):
        return 1.0
    if pid == _SCALE_PROPS[scale][0]:
        return 1.0
    if pid == "FIGHT_PROP_CHARGE_EFFICIENCY":
        return 0.5
    return 0.0


def art_grade(rv):
    return "S" if rv >= 4.5 else "A" if rv >= 3.2 else "B" if rv >= 1.9 else "C"


def art_grade_total(rv):
    return "S" if rv >= 28.3 else "A" if rv >= 23.2 else "B" if rv >= 18.0 else "C"


def rate_artifacts(avatar, element, scale):
    weapon, arts = split_equipment(avatar)
    pieces, total_cv, total_rv = [], 0.0, 0.0
    for a in arts:
        flat = a.get("flat") or {}
        et = flat.get("equipType")
        main = flat.get("reliquaryMainstat") or {}
        subs, rv = [], 0.0
        for s in flat.get("reliquarySubstats") or []:
            pid, v = s.get("appendPropId", ""), s.get("statValue", 0) or 0
            mr = _MAXROLL.get(pid)
            rolls = (v / mr) if mr else 0.0
            w = _sub_weight(pid, scale)
            rv += rolls * w
            subs.append({"pid": pid, "val": v, "w": w, "n": max(1, int(rolls + 0.999)) if mr else 1})
        cv = artifact_cv(a)
        lv = (a.get("reliquary") or {}).get("level", 1) - 1
        pieces.append({"slot": _SLOT_EN.get(et, "?"), "et": et, "mainp": main.get("mainPropId", ""),
                       "mainv": main.get("statValue", 0), "lv": lv, "subs": subs,
                       "cv": cv, "rv": rv, "grade": art_grade(rv)})
        total_cv += cv
        total_rv += rv
    return {"pieces": pieces, "cv": total_cv, "rv": total_rv, "grade": art_grade_total(total_rv),
            "scale": scale, "element": element}


def art_tips(r, fp):
    tips = []
    ps = r["pieces"]
    if not ps:
        return tips
    best = max(ps, key=lambda p: p["rv"])
    worst = min(ps, key=lambda p: p["rv"])
    tips.append(("✅", f"أقوى قطعة: {en(best['slot'])} ({en('RV %.1f' % best['rv'])}، {en('CV %.1f' % best['cv'])})."))
    if worst["grade"] in ("C", "B"):
        tips.append(("⚠️", f"أضعف قطعة: {en(worst['slot'])} ({en('RV %.1f' % worst['rv'])}). أول قطعة تستاهل تبدلها."))
    scale = r["scale"]
    for p in ps:
        main = p["mainp"]
        if p["et"] == "EQUIP_SHOES" and main in _PCT_TO_SCALE and _PCT_TO_SCALE[main] != scale:
            tips.append(("⚠️", f"{en('Sands')}: الستات الرئيسي {en(_SHORT.get(main, main))} "
                               f"مو متوافق (الشخصية تعتمد على {en(scale)})."))
        if p["et"] == "EQUIP_RING" and main.endswith("_ADD_HURT"):
            want = _ELEM_DMG_PROP.get(r["element"] or "")
            if want and main != want and main != "FIGHT_PROP_PHYSICAL_ADD_HURT":
                tips.append(("⚠️", f"{en('Goblet')} فيها {en(_SHORT.get(main, main))} "
                                   f"بس عنصر الشخصية {en(_ELEM_EN.get(r['element'], '?'))}."))
    low = [f"{en(p['slot'])} (+{p['lv']})" for p in ps if p["lv"] < 20]
    if low:
        tips.append(("⚠️", "قطع مو +20 (التقييم أقل من الحقيقة): " + "، ".join(low) + "."))
    n_sub = sum(len(p["subs"]) for p in ps)
    wasted = sum(1 for p in ps for s in p["subs"] if s["w"] == 0)
    if n_sub and wasted >= 6:
        tips.append(("⚠️", f"{wasted} من {n_sub} سب ستات ما تفيد الشخصية ({en(scale)} / {en('Crit')} / {en('ER')} فقط محسوبة)."))
    cr, cd = fp.get("20", 0) * 100, fp.get("22", 0) * 100
    if cr > 0:
        ratio = cd / cr
        if cr >= 100:
            tips.append(("⚠️", f"{en('Crit Rate')} {cr:.1f}% فوق 100%: الزايد مهدور، وجّه الرولات لـ{en('Crit DMG')}."))
        elif ratio < 1.6:
            tips.append(("⚠️", f"{en('Crit DMG')} ({cd:.1f}%) قليل مقارنة بـ{en('Crit Rate')} ({cr:.1f}%)."))
        elif ratio > 2.6:
            tips.append(("⚠️", f"{en('Crit Rate')} ({cr:.1f}%) قليل مقارنة بـ{en('Crit DMG')} ({cd:.1f}%)."))
        else:
            tips.append(("✅", f"توازن الكريت ممتاز ({en('1 : %.2f' % ratio)})."))
    return tips[:9]


def render_art_rating(r, name_latin, level, cons):
    """بطاقة تقييم القطع: شارة درجة + CV + سب ستات (المفيد بالذهبي) + عدد الرولات"""
    from PIL import Image, ImageDraw

    W = 1100
    ROW, TOP = 178, 190
    H = TOP + ROW * 5 + 190
    GOLD, WHITE, LILAC = (255, 214, 120), (245, 242, 255), (190, 180, 235)
    GCOL = {"S": (255, 200, 80), "A": (175, 135, 255), "B": (90, 165, 255), "C": (150, 150, 170)}
    im = Image.new("RGB", (W, H))
    dd = ImageDraw.Draw(im)
    for y in range(H):
        t = y / H
        dd.line([(0, y), (W, y)], fill=(int(44 - 16 * t), int(34 - 12 * t), int(92 - 40 * t)))
    d = ImageDraw.Draw(im, "RGBA")
    d.text((50, 40), "Artifact Rating", font=_gfont(56, "bold"), fill=WHITE)
    sub = [s for s in (name_latin, f"Lv. {level}", f"C{cons}", _ELEM_EN.get(r["element"] or "", ""),
                       f"Scales with {r['scale']}") if s]
    d.text((50, 112), "  •  ".join(sub), font=_gfont(30, "semi"), fill=LILAC)
    d.text((50, 150), "RV = useful rolls (Crit, main scaling stat, ER x0.5)", font=_gfont(24, "semi"), fill=(190, 180, 235, 200))
    y = TOP
    for p in r["pieces"]:
        g = p["grade"]
        c = GCOL[g]
        d.rounded_rectangle((40, y, W - 40, y + ROW - 10), radius=22, fill=(255, 255, 255, 26),
                            outline=(255, 255, 255, 40), width=2)
        d.ellipse((62, y + 28, 168, y + 134), fill=(*c, 255))
        d.text((115, y + 82), g, font=_gfont(76, "bold"), fill=(40, 30, 70), anchor="mm")
        d.text((195, y + 22), p["slot"] + (f"  +{p['lv']}" if p["lv"] < 20 else ""),
               font=_gfont(34, "bold"), fill=WHITE)
        d.text((195, y + 66), f"{_SHORT.get(p['mainp'], '?')}  {_fmt_val(p['mainp'], p['mainv'])}",
               font=_gfont(28, "semi"), fill=LILAC)
        d.text((195, y + 104), f"CV {p['cv']:.1f}", font=_gfont(30, "bold"), fill=GOLD)
        d.text((345, y + 104), f"RV {p['rv']:.1f}", font=_gfont(30, "bold"), fill=GOLD)
        for j, s in enumerate(p["subs"][:4]):
            cx = 480 + (j % 2) * 290
            cy = y + 22 + (j // 2) * 66
            useful = s["w"] >= 1
            half = 0 < s["w"] < 1
            fill = (255, 214, 120, 48) if useful else ((190, 180, 235, 40) if half else (255, 255, 255, 22))
            d.rounded_rectangle((cx, cy, cx + 272, cy + 54), radius=14, fill=fill)
            col = GOLD if useful else (WHITE if half else (170, 165, 195))
            d.text((cx + 14, cy + 27), _SHORT.get(s["pid"], "?"), font=_gfont(24, "semi"), fill=LILAC, anchor="lm")
            d.text((cx + 258, cy + 27), "+" + _fmt_val(s["pid"], s["val"]), font=_gfont(27, "bold"), fill=col, anchor="rm")
            if s["w"] > 0:
                d.text((cx + 120, cy + 27), f"x{s['n']}", font=_gfont(22, "semi"), fill=(190, 180, 235, 190), anchor="lm")
        y += ROW
    tg = r["grade"]
    d.rounded_rectangle((40, y + 5, W - 40, y + 165), radius=22, fill=(255, 214, 120, 40),
                        outline=(255, 214, 120, 140), width=3)
    d.ellipse((70, y + 25, 190, y + 145), fill=(*GCOL[tg], 255))
    d.text((130, y + 87), tg, font=_gfont(88, "bold"), fill=(40, 30, 70), anchor="mm")
    d.text((225, y + 48), "Total", font=_gfont(30, "semi"), fill=LILAC, anchor="lm")
    d.text((225, y + 100), f"CV {r['cv']:.1f}   •   RV {r['rv']:.1f}", font=_gfont(46, "bold"), fill=GOLD, anchor="lm")
    return pil_to_jpeg(im)


async def rating_flow(q, ctx, parts):
    """r:{aid}:{uid}::{owner} → تقييم قطع الشخصية مباشرة (بدون أسئلة)"""
    aid, uid = parts[1], parts[2]
    chat_id = q.message.chat_id
    await q.answer("⏳ جاري تقييم القطع...")
    await load_store()
    data = await fetch_player(uid)
    avatar = next((a for a in (data.get("avatarInfoList") or []) if str(a.get("avatarId")) == str(aid)), None)
    if not avatar:
        await ctx.bot.send_message(chat_id, "ما لقيت بيانات الشخصية. اكتب حسابي من جديد.")
        return
    element = ((_store["chars"] or {}).get(str(aid)) or {}).get("Element")
    if element in (None, "None"):
        element = None
    cons = len(avatar.get("talentIdList") or [])
    kit = await fetch_kit(char_name_en(aid), cons)
    scale = detect_scaling(avatar, kit)
    r = rate_artifacts(avatar, element, scale)
    if not r["pieces"]:
        await ctx.bot.send_message(chat_id, "ما لقيت قطع على هالشخصية.")
        return
    name = char_name(aid)
    lvl = (avatar.get("propMap") or {}).get("4001", {}).get("val", "?")
    img = await asyncio.to_thread(render_art_rating, r, name if name.isascii() else "", lvl, cons)
    body = "\n\n".join(f"{ic} {t}" for ic, t in art_tips(r, avatar.get("fightPropMap") or {}))
    await ctx.bot.send_photo(chat_id, photo=img, caption=f"⭐ تقييم قطع {name}")
    await ctx.bot.send_message(
        chat_id,
        f"ملاحظات على قطع {name}:\n\n{body}\n\n"
        f"طريقة الحساب: {en('RV')} = عدد الرولات المفيدة (الكريت و{en(scale)} والـ{en('ER')} بنصف قيمة). "
        f"أعتبر الكريت مفيد لكل الشخصيات، فلو شخصيتك ساپورت ما تحتاج كريت تجاهل درجة الكريت.",
    )


# ----------------------------------------------------------------------
# تقييم البلد (Build Rating): يقارن ستات الشخصية بالستات المطلوبة من بوت ساندوني
# الربط عن طريق guide_link.py (نسخة JSON للقراءة فقط، بدون قاعدة مشتركة)
# ----------------------------------------------------------------------
def _guide_save(txt):
    set_setting(guide_link.SETTING_KEY, txt)  # نسخة احتياطية في قاعدة هذا البوت


async def guide_ensure(force=False):
    """يحدّث بيانات ساندوني إذا انتهت صلاحيتها. يرجع (نجح؟, رسالة)"""
    if not guide_link.enabled():
        return False, "الربط مو مفعّل"
    return await asyncio.to_thread(guide_link.refresh_sync, _guide_save, force)


def _guide_restore():
    txt = _settings.get(guide_link.SETTING_KEY)
    if txt and guide_link.restore_from_text(txt):
        log.info("guide snapshot restored: %s chars", guide_link.snapshot_info()["count"])


def equipped_sets(arts):
    out = {}
    for a in arts:
        h = (a.get("flat") or {}).get("setNameTextMapHash")
        n = (_store["loc"] or {}).get(str(h)) if h is not None else None
        if n:
            out[n] = out.get(n, 0) + 1
    return out


_BAR_COL = {"ok": (130, 235, 150), "over": (255, 214, 120), "near": (255, 190, 90), "low": (255, 120, 110)}


def render_build_rating(rows, overall, name_latin, level, cons, element, source_note):
    """بطاقة تقييم البلد: شريط لكل ستات (الفعلي مقابل المطلوب) + الدرجة الإجمالية"""
    from PIL import Image, ImageDraw

    W, ROW, TOP = 1100, 104, 190
    H = TOP + ROW * len(rows) + 200
    GOLD, WHITE, LILAC = (255, 214, 120), (245, 242, 255), (190, 180, 235)
    GCOL = {"S": (255, 200, 80), "A": (175, 135, 255), "B": (90, 165, 255), "C": (150, 150, 170)}
    im = Image.new("RGB", (W, H))
    dd = ImageDraw.Draw(im)
    for y in range(H):
        t = y / H
        dd.line([(0, y), (W, y)], fill=(int(44 - 16 * t), int(34 - 12 * t), int(92 - 40 * t)))
    d = ImageDraw.Draw(im, "RGBA")
    d.text((50, 40), "Build Rating", font=_gfont(56, "bold"), fill=WHITE)
    sub = [s for s in (name_latin, f"Lv. {level}", f"C{cons}", _ELEM_EN.get(element or "", "")) if s]
    d.text((50, 112), "  •  ".join(sub), font=_gfont(30, "semi"), fill=LILAC)
    d.text((50, 150), source_note, font=_gfont(24, "semi"), fill=(190, 180, 235, 200))
    y = TOP
    for r in rows:
        col = _BAR_COL[r["status"]]
        d.rounded_rectangle((40, y, W - 40, y + ROW - 10), radius=22, fill=(255, 255, 255, 26),
                            outline=(255, 255, 255, 40), width=2)
        d.text((70, y + 30), guide_link.STAT_LABEL.get(r["stat"], r["stat"]), font=_gfont(32, "bold"), fill=WHITE, anchor="lm")
        tgt = guide_link.fmt(r["stat"], r["lo"]) + ("+" if not r["hi"] else "")
        if r["hi"]:
            tgt = f"{guide_link.fmt(r['stat'], r['lo'])} - {guide_link.fmt(r['stat'], r['hi'])}"
        d.text((W - 70, y + 30), f"{guide_link.fmt(r['stat'], r['actual'])}", font=_gfont(36, "bold"), fill=col, anchor="rm")
        d.text((W - 70 - 200, y + 30), f"target {tgt}", font=_gfont(24, "semi"), fill=LILAC, anchor="rm")
        bx0, bx1, by = 70, W - 70, y + 62
        d.rounded_rectangle((bx0, by, bx1, by + 16), radius=8, fill=(255, 255, 255, 36))
        fw = max(int((bx1 - bx0) * min(r["actual"] / r["lo"], 1.0)) if r["lo"] else 0, 0)
        if fw > 16:
            d.rounded_rectangle((bx0, by, bx0 + fw, by + 16), radius=8, fill=col + (255,))
        y += ROW
    g = guide_link.grade_rows(rows, overall)
    d.rounded_rectangle((40, y + 5, W - 40, y + 175), radius=22, fill=(255, 214, 120, 40),
                        outline=(255, 214, 120, 140), width=3)
    d.ellipse((70, y + 25, 200, y + 155), fill=(*GCOL[g], 255))
    d.text((135, y + 92), g, font=_gfont(96, "bold"), fill=(40, 30, 70), anchor="mm")
    d.text((235, y + 55), "Build score", font=_gfont(30, "semi"), fill=LILAC, anchor="lm")
    d.text((235, y + 112), f"{overall:.0f}%", font=_gfont(60, "bold"), fill=GOLD, anchor="lm")
    return pil_to_jpeg(im)


def _guide_stat_notes(rows):
    notes = []
    for r in rows:
        lab = en(guide_link.STAT_LABEL.get(r["stat"], r["stat"]))
        a, lo = guide_link.fmt(r["stat"], r["actual"]), guide_link.fmt(r["stat"], r["lo"])
        miss = guide_link.fmt(r["stat"], max(r["lo"] - r["actual"], 0))
        if r["status"] == "low":
            notes.append(("⚠️", f"{lab}: {en(a)} والمطلوب {en(lo + '+')} (ناقصك {en(miss)})."))
        elif r["status"] == "near":
            notes.append(("🟡", f"{lab}: {en(a)} قريب من المطلوب {en(lo + '+')} (ناقصك {en(miss)})."))
        elif r["status"] == "over":
            notes.append(("⚠️", f"{lab}: {en(a)} فوق 100%، الزايد مهدور، وجّه الرولات لغيره."))
    if rows and not notes:
        notes.append(("✅", "كل الستات المطلوبة واصلة."))
    return notes


def _guide_gear_notes(checks):
    out = []
    for lvl, kind, info in checks:
        ic = "✅" if lvl == "ok" else "⚠️"
        if kind == "weapon":
            if lvl == "ok":
                out.append((ic, f"السلاح {en(info['name'])} ضمن الموصى بها (رقم {info['rank']})."))
            else:
                out.append((ic, f"السلاح {en(info['name'])} مو ضمن قائمة الموصى بها (مو بالضرورة سيئ)."))
        elif kind == "sets":
            names = "، ".join(en(n) for n in info["names"])
            if lvl == "ok":
                out.append((ic, f"طقم القطع ({names}) ضمن الموصى به."))
            else:
                out.append((ic, f"طقم ({names}) مو ضمن الأطقم الموصى بها."))
        elif kind == "main":
            L = guide_link.CAT_LABEL
            want = " / ".join(en(L.get(w, w)) for w in info["want"])
            have = en(L.get(info["have"], info["have"]))
            if lvl == "ok":
                out.append((ic, f"{en(info['slot'])}: الستات الرئيسي {have} مناسب."))
            else:
                out.append((ic, f"{en(info['slot'])}: الستات الرئيسي {have} والموصى به {want}."))
    return out


async def guide_rating_flow(q, ctx, parts):
    """g:{aid}:{uid}::{owner} → تقييم بلد الشخصية على حسب الستات المطلوبة (من ساندوني)"""
    aid, uid = parts[1], parts[2]
    chat_id = q.message.chat_id
    await q.answer("⏳ جاري تقييم البلد...")
    await load_store()
    ok, msg = await guide_ensure()
    snap = guide_link.snapshot_info()
    if not snap["count"]:
        log.warning("guide link unavailable: %s", msg)
        await ctx.bot.send_message(chat_id, "ربط بوت ساندوني ما اشتغل الحين، جرب بعد شوي.")
        return
    if not ok:
        log.warning("guide refresh failed, using cached copy: %s", msg)
    data = await fetch_player(uid)
    avatar = next((a for a in (data.get("avatarInfoList") or []) if str(a.get("avatarId")) == str(aid)), None)
    if not avatar:
        await ctx.bot.send_message(chat_id, "ما لقيت بيانات الشخصية. اكتب حسابي من جديد.")
        return
    name = char_name(aid)
    char = guide_link.find(aid, char_name_en(aid))
    targets = guide_link.parse_targets(char) if char else []
    if not targets:
        await ctx.bot.send_message(
            chat_id,
            f"ما عندي ستات مطلوبة لـ{name} في بوت ساندوني للحين.\n"
            "تقدر تستخدم ⭐ تقييم القطع بدالها.",
        )
        return
    fp = avatar.get("fightPropMap") or {}
    rows, overall = guide_link.evaluate_stats(fp, targets)
    element = ((_store["chars"] or {}).get(str(aid)) or {}).get("Element")
    if element in (None, "None"):
        element = None
    cons = len(avatar.get("talentIdList") or [])
    lvl = (avatar.get("propMap") or {}).get("4001", {}).get("val", "?")
    img = await asyncio.to_thread(
        render_build_rating, rows, overall, name if name.isascii() else "", lvl, cons, element,
        "Compared with target stats from the Sandrone guide",
    )
    g = guide_link.grade_rows(rows, overall)
    await ctx.bot.send_photo(chat_id, photo=img, caption=f"🎯 تقييم بلد {name}: {g} ({overall:.0f}%)")

    notes = _guide_stat_notes(rows)
    if char.get("published"):  # الأسلحة والقطع نستخدمها بس إذا الدليل منشور (مكتمل)
        weapon, arts = split_equipment(avatar)
        mains = {}
        for a in arts:
            f = a.get("flat") or {}
            if f.get("equipType"):
                mains[f["equipType"]] = (f.get("reliquaryMainstat") or {}).get("mainPropId", "")
        checks = guide_link.check_gear(char, weapon_name(weapon) if weapon else "", equipped_sets(arts), mains)
        notes += _guide_gear_notes(checks)
    body = "\n\n".join(f"{ic} {t}" for ic, t in notes)
    await ctx.bot.send_message(
        chat_id,
        f"ملاحظات على بلد {name}:\n\n{body}\n\n"
        "الدرجة تعتمد على قرب ستاتك من الأرقام المطلوبة (الكل بنفس الوزن). "
        "الأسلحة والقطع ملاحظات فقط وما تأثر على الدرجة.",
    )


async def cmd_syncguide(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/syncguide = سحب بيانات ساندوني الحين (للأدمن)"""
    if not _is_admin(upd):
        return
    ok, msg = await guide_ensure(force=True)
    await upd.message.reply_text(("✅ " if ok else "❌ ") + msg)


async def on_button(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    parts = (q.data or "").split(":")
    kind = parts[0]

    # ---- كل الأزرار مقفلة على صاحب الأمر (آخر جزء في الـ callback = آيدي صاحبه) ----
    expected = {"bind": 3, "cancel": 2, "acc": 3, "del": 3, "b": 4, "chg": 2,
                "pn": 3, "ed": 4, "eda": 4, "elm": 4, "bgc": 4, "r": 5, "g": 5, "rtc": 2}
    if kind in expected:
        if len(parts) != expected[kind] or not parts[-1].isdigit():
            await q.answer("هذا الزر قديم. اكتب  حسابي  من جديد.", show_alert=True)
            return
        if q.from_user.id != int(parts[-1]):
            await q.answer("هذا الزر مو لك، اكتب الأمر بنفسك 🚫", show_alert=True)
            return

    # ---- تقييم الشخصية ----
    if kind == "rtc":
        await q.answer()
        try:
            await q.message.delete()
        except Exception:
            pass
        return
    if kind == "g":
        if not (guide_link.enabled() and rating_allowed(q.from_user.id, getattr(q.message.chat, "type", ""))):
            await q.answer("تقييم البلد مو متاح الحين.", show_alert=True)
            return
        try:
            await guide_rating_flow(q, ctx, parts)
        except EnkaError as e:
            await q.answer()
            await ctx.bot.send_message(q.message.chat_id, e.arabic())
        except Exception:
            log.exception("guide rating failed")
            await q.answer("صار خطأ، جرب مرة ثانية.", show_alert=True)
        return
    if kind == "r":
        if not rating_allowed(q.from_user.id, getattr(q.message.chat, "type", "")):
            await q.answer("تقييم القطع مو متاح الحين.", show_alert=True)
            return
        try:
            await rating_flow(q, ctx, parts)
        except EnkaError as e:
            await q.answer()
            await ctx.bot.send_message(q.message.chat_id, e.arabic())
        except Exception:
            log.exception("rating failed")
            await q.answer("صار خطأ، جرب مرة ثانية.", show_alert=True)
        return

    # ---- ربط / إلغاء ----
    if kind in ("bind", "cancel"):
        owner = int(parts[-1])
        if kind == "cancel":
            await q.answer()
            await q.edit_message_text("تم الإلغاء.")
            return
        uid = parts[1]
        await asyncio.to_thread(add_uid, owner, uid)
        n = len(await asyncio.to_thread(get_uids, owner))
        await q.answer("تم الربط ✅")
        await q.edit_message_text(
            f"تم ربط الـ UID: {uid} ✅\n"
            f"عندك الحين {n} حساب.\n"
            "اكتب  حسابي  عشان تشوف البروفايل."
        )
        return

    # ---- اختيار حساب / حذف حساب ----
    if kind in ("acc", "del"):
        uid, owner = parts[1], int(parts[2])
        uids = await asyncio.to_thread(get_uids, owner)
        if uid not in uids:
            await q.answer("هذا الحساب مو مربوط عندك.", show_alert=True)
            return
        await q.answer()
        if kind == "acc":
            await show_account(q.message, uid, owner)
        else:
            await asyncio.to_thread(del_uid, owner, uid)
            await ctx.bot.send_message(q.message.chat_id, f"تم حذف الحساب {uid} ✅")
        return

    # ---- إضافة UID جديد ----
    if kind == "chg":
        await q.answer()
        await ctx.bot.send_message(
            q.message.chat_id,
            "أرسل الـ UID الجديد (أرقام فقط) وراح يندمج مع حساباتك ✅",
        )
        return

    # ---- لوحة الأدمن ----
    if kind in ("pn", "ed", "eda", "elm", "bgc"):
        if q.from_user.id not in ADMIN_IDS:
            await q.answer("للأدمن فقط.", show_alert=True)
            return
        await q.answer()
        await admin_button(q, ctx, parts)
        return

    # ---- بيلد شخصية ----
    if kind == "b":
        aid, uid = parts[1], parts[2]
        await q.answer("⏳ جاري التجهيز...")
        chat_id = q.message.chat_id
        wait = await ctx.bot.send_message(
            chat_id,
            "⏳ جاري تجهيز صورة البيلد... (أول مرة ياخذ وقت)",
        )
        try:
            await load_store()
            data = await fetch_player(uid)
            if not data.get("avatarInfoList"):
                await ctx.bot.send_message(
                    chat_id,
                    "ما أقدر أشوف تفاصيل الشخصيات.\n"
                    "فعّل من اللعبة: البروفايل > تعديل > إظهار تفاصيل الشخصيات.",
                )
                return
            name = char_name(aid)
            sent = False
            try:
                img = None
                for attempt in range(3):  # محاولات تلقائية قبل الملخص النصي
                    try:
                        img = await get_card(uid, aid)
                        break
                    except Exception:
                        log.exception("card generation failed (try %s)", attempt + 1)
                        if attempt == 2:
                            raise
                        await asyncio.sleep(2)
                if img:
                    rows_ = []
                    if rating_allowed(q.from_user.id, getattr(q.message.chat, "type", "")):
                        rows_.append([InlineKeyboardButton(
                            "⭐ تقييم القطع",
                            callback_data=f"r:{aid}:{uid}::{q.from_user.id}",
                        )])
                        if guide_link.enabled():
                            rows_.append([InlineKeyboardButton(
                                "🎯 تقييم البلد",
                                callback_data=f"g:{aid}:{uid}::{q.from_user.id}",
                            )])
                    if q.from_user.id in ADMIN_IDS:
                        rows_.append([InlineKeyboardButton(
                            "⚙️ تعديل الشخصية",
                            callback_data=f"ed:{aid}:{uid}:{q.from_user.id}",
                        )])
                    markup = InlineKeyboardMarkup(rows_)
                    await ctx.bot.send_photo(
                        chat_id, photo=img, caption=name, reply_markup=markup
                    )
                    sent = True
            except Exception:
                log.exception("card generation failed")
            if not sent:
                new_char = char_name(aid).startswith("Character ")
                txt = text_build(data, aid)
                if txt:
                    head = (
                        "هذي الشخصية غالبا جديدة ومكتبة الصور ما دعمتها بعد، "
                        "هذا ملخص نصي بدالها:"
                        if new_char
                        else "ما قدرت أسوي الصورة، هذا ملخص نصي بدالها:"
                    )
                    await ctx.bot.send_message(chat_id, head + "\n\n" + txt)
                else:
                    await ctx.bot.send_message(
                        chat_id, "ما لقيت بيانات هذي الشخصية. جرب مرة ثانية."
                    )
        except EnkaError as e:
            await ctx.bot.send_message(chat_id, e.arabic())
        except Exception:
            log.exception("build failed")
            await ctx.bot.send_message(chat_id, "صار خطأ. جرب مرة ثانية بعد شوي.")
        finally:
            try:
                await wait.delete()
            except Exception:
                pass
        return

    await q.answer()


# ----------------------------------------------------------------------
# أوامر الأدمن (تعديل الأسماء والسبلاش من تلجرام)
# ----------------------------------------------------------------------
def _is_admin(upd):
    return bool(upd.effective_user and upd.effective_user.id in ADMIN_IDS)


async def cmd_myid(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """يعرض آيدي تلجرامك عشان تحطه في ADMIN_IDS"""
    await upd.message.reply_text(f"آيديك: {upd.effective_user.id}")


HELP_USER = (
    "📖 طريقة الاستخدام\n\n"
    "• أرسل الـ UID (أرقام فقط) وأربطه. تقدر تربط أكثر من حساب.\n"
    "• اكتب  حسابي  أو  /myaccount  لعرض البروفايل (إذا عندك أكثر من حساب تختار منهم).\n"
    "• اضغط على شخصية لتجيك صورة البيلد.\n"
    "• زر ➕ إضافة حساب يضيف حساب جديد.\n"
    "• زر 🗑 حذف هذا الحساب يحذف الحساب المفتوح من قائمتك.\n\n"
    "مهم: فعّل في اللعبة إظهار تفاصيل الشخصيات."
)

HELP_ADMIN = (
    "\n\n━━━━━━━━━━\n"
    "🛠 أوامر الأدمن\n\n"
    "🧩 لوحة الشخصيات: اكتب  لوحة  أو /panel\n"
    "فيها إضافة شخصية جديدة (رقم + اسم + عنصر + صورة تشيبي) وتعديل أي شخصية "
    "(اسم / تشيبي / عنصر / إطار مخصص / معاينة). نفس التعديل يطلع لك بزر ⚙️ تحت أي بيلد.\n\n"
    "💬 الردود التلقائية:\n"
    "▫️ اكتب  اضف رد  وأمشي معك: ترسل الكلمة، بعدها ترسل الرد "
    "(نص / صورة / ملف / PDF / فيديو / صوت / ستيكر).\n"
    "▫️ اكتب  حذف رد  ثم الكلمة.\n"
    "▫️ اكتب  الردود  لعرض كل الردود.\n"
    "▫️ اكتب  الغاء  لإيقاف أي عملية.\n\n"
    "▫️ /setname رقم الاسم\n"
    "يغير اسم الشخصية. مثال:\n"
    "/setname 10000136 Columbina\n"
    "الرقم تلقاه في الزر (Character 10000136).\n\n"
    "▫️ /setchibi رقم\n"
    "يحط صورة تشيبي مخصصة للشخصية (بدل الأيقونة الرسمية). أرسل الصورة (يفضل كـ ملف) "
    "واكتب في الكابشن:\n"
    "/setchibi 10000136\n"
    "نصيحة: PNG شفاف أحسن. (/setsplash يشتغل بعد)\n\n"
    "▫️ /chars\n"
    "يعرض الشخصيات المعدلة وهل لها اسم/تشيبي.\n\n"
    "▫️ /delchar رقم\n"
    "يحذف تعديلات الشخصية (الاسم والتشيبي).\n\n"
    "▫️ /myid\n"
    "يعرض آيديك (تحطه في ADMIN_IDS).\n\n"
    "▫️ /syncguide\n"
    "يسحب بيانات بوت ساندوني الحين (الستات المطلوبة لتقييم البلد).\n\n"
    "💡 التعديلات تتحفظ في القاعدة وتشتغل فوراً. "
    "إذا استخدمت SQLite على Render المجاني ممكن تضيع مع إعادة النشر، "
    "فالأفضل PostgreSQL."
)


async def cmd_help(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = HELP_USER + (HELP_ADMIN if _is_admin(upd) else "")
    await upd.message.reply_text(text)


async def cmd_setname(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd):
        return
    if len(ctx.args) < 2 or not ctx.args[0].isdigit():
        await upd.message.reply_text("الاستخدام:\n/setname 10000136 الاسم")
        return
    aid, name = ctx.args[0], " ".join(ctx.args[1:])
    await asyncio.to_thread(save_custom, aid, name)
    _cards_cache.clear()
    await upd.message.reply_text(f"تم: {aid} = {name} ✅")


async def cmd_delchar(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd):
        return
    if not ctx.args or not ctx.args[0].isdigit():
        await upd.message.reply_text("الاستخدام:\n/delchar 10000136")
        return
    await asyncio.to_thread(delete_custom, ctx.args[0])
    _cards_cache.clear()
    await upd.message.reply_text("تم الحذف ✅")


async def cmd_chars(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd):
        return
    if not _custom:
        await upd.message.reply_text("ما في شخصيات معدلة.")
        return
    lines = [
        f"{a}: {c.get('name') or '—'} | تشيبي: {'✅' if c.get('splash') else '❌'}"
        for a, c in _custom.items()
    ]
    await upd.message.reply_text("\n".join(lines))


async def on_splash(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """صورة (أو ملف صورة) والكابشن:  /setchibi 10000136"""
    if not _is_admin(upd):
        return
    m = upd.message
    parts = (m.caption or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.reply_text("الكابشن لازم يكون:\n/setchibi 10000136")
        return
    aid = parts[1]
    try:
        from PIL import Image

        src = m.document or m.photo[-1]
        f = await src.get_file()
        raw = bytes(await f.download_as_bytearray())
        img = Image.open(io.BytesIO(raw)).convert("RGBA")
        if max(img.size) > 2400:
            img.thumbnail((2400, 2400))
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        await asyncio.to_thread(save_custom, aid, None, buf.getvalue())
        _cards_cache.clear()
        await m.reply_text(f"تم حفظ صورة التشيبي لـ {aid} ✅")
    except Exception:
        log.exception("setsplash failed")
        await m.reply_text("ما قدرت أقرأ الصورة. جرب ترسلها كملف.")


# ----------------------------------------------------------------------
# لوحة تعديل الشخصيات (للأدمن): تعديل الاسم / التشيبي / العنصر / الإطار + إضافة شخصية جديدة
# ----------------------------------------------------------------------
CHAR_STEPS = {"e_id", "n_id", "e_name", "n_name", "n_elem", "e_chibi", "n_chibi", "e_frame"}
BG_LABEL = {"Black": "⬛ أسود (الصورة مثل ما هي)"}
EL_AR = {
    "Fire": "🔥 بيرو",
    "Water": "💧 هيدرو",
    "Wind": "🌪 أنيمو",
    "Electric": "⚡ إلكترو",
    "Ice": "❄️ كريو",
    "Rock": "🪨 جيو",
    "Grass": "🌿 دندرو",
}
CANCEL_HINT = "\n(للإلغاء اكتب: الغاء)"
_PANEL_WORDS = {norm(x) for x in ("لوحة", "لوحة التحكم", "panel")}



# ----------------------------------------------------------------------
# الجروبات: البوت خاص بقروب جنشن عرب. أي جروب ثاني تنعطّل أوامره لين الأدمن يفعّلها
# ----------------------------------------------------------------------
def grp_upsert(chat_id, title):
    db_run(
        f"INSERT INTO bot_groups (chat_id, title, enabled) VALUES ({PH}, {PH}, 0) "
        "ON CONFLICT (chat_id) DO UPDATE SET title = excluded.title",
        (str(chat_id), title or ""),
    )


def grp_set_enabled(chat_id, val):
    db_run(f"UPDATE bot_groups SET enabled = {PH} WHERE chat_id = {PH}", (1 if val else 0, str(chat_id)))
    _grp_cache[str(chat_id)] = 1 if val else 0


def grp_delete(chat_id):
    db_run(f"DELETE FROM bot_groups WHERE chat_id = {PH}", (str(chat_id),))
    _grp_cache.pop(str(chat_id), None)


def grp_all():
    return db_all("SELECT chat_id, title, enabled FROM bot_groups ORDER BY title")


def is_main_group(chat):
    if MAIN_GROUP_ID and str(chat.id) == MAIN_GROUP_ID:
        return True
    return bool(chat.username and chat.username.lower() == MAIN_GROUP.lower())


def join_markup():
    return InlineKeyboardMarkup([[InlineKeyboardButton("➡️ ادخل قروب جنشن عرب", url=GROUP_LINK)]])


async def _send_notice(message, chat_id):
    now = time.time()
    if now - _notice_ts.get(chat_id, 0) < 30:  # ما نكرر الرسالة أكثر من مرة كل 30 ثانية
        return
    _notice_ts[chat_id] = now
    try:
        await message.reply_text(GROUP_NOTICE, reply_markup=join_markup())
    except Exception:
        log.warning("group notice failed", exc_info=True)


async def group_gate(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """يشتغل قبل كل الهاندلرز: في الجروبات الغير مسموحة يمنع الأوامر ويرد برسالة القروب"""
    if upd.my_chat_member or upd.chat_member:
        return
    chat = upd.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        return
    if is_main_group(chat):
        return
    key = str(chat.id)
    if key not in _grp_cache:  # جروب ما سجلناه (انضاف والبوت مطفي)
        _grp_cache[key] = 0
        try:
            await asyncio.to_thread(grp_upsert, key, chat.title)
        except Exception:
            log.exception("group upsert failed")
    if _grp_cache.get(key):
        return
    q = upd.callback_query
    if q:
        try:
            await q.answer("هذا البوت خاص بقروب جنشن عرب. ادخلوا القروب: " + GROUP_LINK, show_alert=True)
        except Exception:
            pass
        raise ApplicationHandlerStop
    m = upd.effective_message
    text = ((m.text or m.caption or "") if m else "").strip()
    triggered = False
    if text:
        if text.startswith("/"):
            first = text.split()[0]
            tag = first.split("@", 1)[1].lower() if "@" in first else None
            me = (ctx.bot.username or "").lower()
            triggered = tag is None or tag == me
        else:
            triggered = (
                text.lower() in ACCOUNT_WORDS
                or bool(UID_RE.match(text))
                or norm(text) in _replies
            )
    if triggered and m:
        await _send_notice(m, key)
    raise ApplicationHandlerStop


async def on_my_chat_member(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ev = upd.my_chat_member
    chat = ev.chat
    if chat.type not in ("group", "supergroup"):
        return
    key = str(chat.id)
    new = ev.new_chat_member.status
    if new in ("left", "kicked"):
        await asyncio.to_thread(grp_delete, key)
        return
    if new not in ("member", "administrator") or is_main_group(chat):
        return
    _grp_cache.setdefault(key, 0)
    await asyncio.to_thread(grp_upsert, key, chat.title)
    try:
        await ctx.bot.send_message(chat.id, GROUP_NOTICE, reply_markup=join_markup())
    except Exception:
        log.warning("join notice failed", exc_info=True)
    who = ev.from_user
    by = f"{who.full_name} (@{who.username})" if who and who.username else (who.full_name if who else "؟")
    for admin in ADMIN_IDS:
        try:
            await ctx.bot.send_message(
                admin,
                f"🆕 انضاف البوت لجروب جديد\n\nالاسم: {chat.title}\nالآيدي: {chat.id}\nالي ضافه: {by}\nالأوامر: ⛔ معطلة",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("⚙️ إدارة", callback_data=f"gp:v:{chat.id}")]]
                ),
            )
        except Exception:
            pass


async def _gp_show(q, text, markup):
    try:
        await q.edit_message_text(text, reply_markup=markup)
    except Exception:
        await q.message.reply_text(text, reply_markup=markup)


def _gp_list_view():
    rows = grp_all()
    if not rows:
        return "ما في جروبات حالياً (غير قروب جنشن عرب).", InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔄 تحديث", callback_data="gp:list")]]
        )
    kb = [
        [InlineKeyboardButton(("✅ " if en else "⛔ ") + (title or cid)[:40], callback_data=f"gp:v:{cid}")]
        for cid, title, en in rows
    ]
    kb.append([InlineKeyboardButton("🔄 تحديث", callback_data="gp:list")])
    return "الجروبات اللي البوت داخل فيها:\n✅ مفعّل   ⛔ معطّل", InlineKeyboardMarkup(kb)


async def _gp_detail(q, ctx, cid):
    rows = {str(c): (t, e) for c, t, e in await asyncio.to_thread(grp_all)}
    if cid not in rows:
        await _gp_show(q, "هذا الجروب ما عاد موجود.", InlineKeyboardMarkup(
            [[InlineKeyboardButton("⬅️ رجوع", callback_data="gp:list")]]))
        return
    title, en = rows[cid]
    members = "؟"
    try:
        members = await ctx.bot.get_chat_member_count(int(cid))
    except Exception:
        pass
    text = f"👥 {title}\nالآيدي: {cid}\nالأعضاء: {members}\nالأوامر: {'✅ مفعّلة' if en else '⛔ معطّلة'}"
    kb = [
        [InlineKeyboardButton("⛔ تعطيل الأوامر" if en else "✅ تفعيل الأوامر", callback_data=f"gp:t:{cid}")],
        [InlineKeyboardButton("✉️ إرسال رسالة للجروب", callback_data=f"gp:m:{cid}")],
        [InlineKeyboardButton("🚪 إخراج البوت", callback_data=f"gp:l:{cid}")],
        [InlineKeyboardButton("⬅️ رجوع", callback_data="gp:list")],
    ]
    await _gp_show(q, text, InlineKeyboardMarkup(kb))


async def gp_callback(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    if not _is_admin(upd):
        await q.answer("للأدمن فقط", show_alert=True)
        return
    await q.answer()
    parts = q.data.split(":", 2)
    act = parts[1]
    cid = parts[2] if len(parts) > 2 else ""
    if act == "list":
        text, kb = await asyncio.to_thread(_gp_list_view)
        await _gp_show(q, text, kb)
    elif act == "v":
        await _gp_detail(q, ctx, cid)
    elif act == "t":
        cur = _grp_cache.get(cid, 0)
        await asyncio.to_thread(grp_set_enabled, cid, not cur)
        await _gp_detail(q, ctx, cid)
    elif act == "m":
        ctx.user_data["gp_send"] = cid
        await _gp_show(
            q,
            "اكتب الحين الرسالة اللي تبي أرسلها للجروب (أو /cancel للإلغاء).",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ إلغاء", callback_data=f"gp:v:{cid}")]]),
        )
    elif act == "l":
        await _gp_show(
            q,
            "متأكد تبي البوت يطلع من هذا الجروب؟",
            InlineKeyboardMarkup(
                [[
                    InlineKeyboardButton("✅ أي اطلع", callback_data=f"gp:ly:{cid}"),
                    InlineKeyboardButton("❌ لا", callback_data=f"gp:v:{cid}"),
                ]]
            ),
        )
    elif act == "ly":
        try:
            await ctx.bot.leave_chat(int(cid))
        except Exception:
            log.warning("leave failed", exc_info=True)
        await asyncio.to_thread(grp_delete, cid)
        text, kb = await asyncio.to_thread(_gp_list_view)
        await _gp_show(q, "🚪 طلع البوت من الجروب.\n\n" + text, kb)


async def gp_send_flow(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """رسالة الأدمن في الخاص بعد ما يضغط (إرسال رسالة للجروب)"""
    if not _is_admin(upd) or not upd.message or not upd.message.text:
        return
    cid = ctx.user_data.get("gp_send")
    if not cid:
        return
    text = upd.message.text
    ctx.user_data.pop("gp_send", None)
    if text.strip().startswith("/cancel"):
        await upd.message.reply_text("تم الإلغاء.")
        raise ApplicationHandlerStop
    try:
        await ctx.bot.send_message(int(cid), text)
        await upd.message.reply_text("✅ انرسلت الرسالة للجروب.")
    except Exception as e:
        await upd.message.reply_text(f"ما قدرت أرسل: {e}")
    raise ApplicationHandlerStop


async def cmd_groups(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd) or upd.effective_chat.type != "private":
        return
    text, kb = await asyncio.to_thread(_gp_list_view)
    await upd.message.reply_text(text, reply_markup=kb)


def panel_markup(owner):
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(
                "🏆 التوب: شغال ✅" if show_top() else "🏆 التوب: مطفي ❌",
                callback_data=f"pn:top:{owner}",
            )],
            [InlineKeyboardButton(RATING_LABELS[rating_mode()], callback_data=f"pn:rate:{owner}")],
            [InlineKeyboardButton("➕ إضافة شخصية جديدة", callback_data=f"pn:add:{owner}")],
            [
                InlineKeyboardButton("📋 الشخصيات المعدلة", callback_data=f"pn:list:{owner}"),
                InlineKeyboardButton("🔎 تعديل برقم", callback_data=f"pn:byid:{owner}"),
            ],
            [InlineKeyboardButton("👥 الجروبات", callback_data="gp:list")],
        ]
    )


RATING_NOTES = {
    "off": "⭐ تقييم القطع انطفى ❌\nالزر ما يطلع لأحد.",
    "test": "⭐ تقييم القطع صار تجريبي 🧪\nالزر يطلع لك أنت بس، وفي الخاص فقط، عشان تختبره.",
    "on": "⭐ تقييم القطع صار شغال للكل ✅\nالزر يطلع تحت صورة أي بيلد.",
}


async def cycle_rating(bot, message, owner):
    """يبدّل: مطفي ← تجريبي ← شغال للكل ← مطفي"""
    nxt = RATING_MODES[(RATING_MODES.index(rating_mode()) + 1) % len(RATING_MODES)]
    await asyncio.to_thread(set_setting, "rating_mode", nxt)
    try:
        await message.edit_reply_markup(reply_markup=panel_markup(owner))
    except Exception:
        pass
    await bot.send_message(message.chat_id, RATING_NOTES[nxt])


async def cmd_rating(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/rating = تبديل وضع تقييم القطع (للأدمن)"""
    if not _is_admin(upd):
        return
    nxt = RATING_MODES[(RATING_MODES.index(rating_mode()) + 1) % len(RATING_MODES)]
    await asyncio.to_thread(set_setting, "rating_mode", nxt)
    await upd.message.reply_text(RATING_NOTES[nxt])


async def toggle_top(bot, message, owner):
    new = not show_top()
    await asyncio.to_thread(set_setting, "show_top", "1" if new else "0")
    _cards_cache.clear()  # عشان الصور القديمة ما تبقى
    try:
        await message.edit_reply_markup(reply_markup=panel_markup(owner))
    except Exception:
        pass
    await bot.send_message(
        message.chat_id,
        "🏆 التوب صار شغال ✅\nيطلع في صورة البيلد مكان Total Crit Value."
        "\n(إذا ما توفر ترتيب لشخصية معينة، تطلع Total Crit Value لها عادي.)"
        if new
        else "🏆 التوب انطفى ❌\nرجعت Total Crit Value في صورة البيلد زي ما كانت.",
    )


async def cmd_top(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/top = تشغيل/إطفاء التوب بسرعة (للأدمن)"""
    if not _is_admin(upd):
        return
    new = not show_top()
    await asyncio.to_thread(set_setting, "show_top", "1" if new else "0")
    _cards_cache.clear()
    await upd.message.reply_text(
        "🏆 التوب: شغال ✅ (يحل مكان Total Crit Value)" if new
        else "🏆 التوب: مطفي ❌ (رجعت Total Crit Value)"
    )


async def send_panel(bot, chat_id, owner):
    await bot.send_message(
        chat_id,
        "🛠 لوحة الشخصيات\n\n"
        "• إضافة شخصية جديدة (مثل اللي تنزل مع التحديثات): أرسل الرقم والاسم والصورة، "
        "وباقي البيانات (السلاح والآرتيفاكتس والستات) تنسحب تلقائيا من Enka.\n"
        "• لتعديل شخصية: اضغط ⚙️ تعديل تحت صورة البيلد، أو من هنا.",
        reply_markup=panel_markup(owner),
    )


def edit_status(aid):
    c = _custom.get(aid) or {}
    return (
        f"⚙️ {char_name(aid)}  ({aid})\n\n"
        f"العنصر: {EL_AR.get(char_element(aid), 'تلقائي')}\n"
        f"صورة تشيبي مخصصة: {'✅' if c.get('splash') else '❌ (الأيقونة الرسمية)'}\n"
        f"إطار مخصص: {'✅' if c.get('frame') else '❌ (بطاقة اللعبة)'}\n"
        f"لون الخلفية: {BG_LABEL.get(c.get('bg')) or EL_AR.get(c.get('bg')) or '🔄 تلقائي (حسب العنصر)'}"
    )


def edit_markup(aid, owner):
    def b(label, act):
        return InlineKeyboardButton(label, callback_data=f"eda:{act}:{aid}:{owner}")

    return InlineKeyboardMarkup(
        [
            [b("✏️ الاسم", "name"), b("🖼 صورة التشيبي", "chibi")],
            [b("🎨 العنصر", "elem"), b("🖌 صورة الإطار", "frame")],
            [b("🌈 لون الخلفية", "bg"), b("🔄 جلب تلقائي", "auto")],
            [b("👁 معاينة", "prev"), b("🧹 حذف الإطار المخصص", "rmframe")],
            [b("🗑 حذف كل تعديلات الشخصية", "rmall")],
            [InlineKeyboardButton("🔙 اللوحة", callback_data=f"pn:home:{owner}")],
        ]
    )


def element_markup(aid, owner):
    items = list(EL_AR.items())
    rows = []
    for i in range(0, len(items), 2):
        rows.append(
            [
                InlineKeyboardButton(lab, callback_data=f"elm:{el}:{aid}:{owner}")
                for el, lab in items[i : i + 2]
            ]
        )
    rows.append([InlineKeyboardButton("🔄 تلقائي", callback_data=f"elm:Auto:{aid}:{owner}")])
    return InlineKeyboardMarkup(rows)


def bg_markup(aid, owner):
    items = list(EL_AR.items())
    rows = []
    for i in range(0, len(items), 2):
        rows.append(
            [
                InlineKeyboardButton(lab, callback_data=f"bgc:{el}:{aid}:{owner}")
                for el, lab in items[i : i + 2]
            ]
        )
    rows.append(
        [
            InlineKeyboardButton("🔄 تلقائي (حسب العنصر)", callback_data=f"bgc:Auto:{aid}:{owner}"),
            InlineKeyboardButton("⬛ أسود", callback_data=f"bgc:Black:{aid}:{owner}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def send_edit_menu(bot, chat_id, aid, owner):
    await bot.send_message(chat_id, edit_status(aid), reply_markup=edit_markup(aid, owner))


async def read_image_png(m, limit=2400):
    """يقرأ صورة/ملف صورة من الرسالة ويرجعها PNG bytes"""
    from PIL import Image

    src = m.document or (m.photo[-1] if m.photo else None)
    if src is None:
        return None
    f = await src.get_file()
    raw = bytes(await f.download_as_bytearray())
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    if max(img.size) > limit:
        img.thumbnail((limit, limit))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


async def preview_card(ctx, chat_id, aid, owner):
    ed = ctx.user_data.get("edit") or {}
    uid = ed.get("uid") if str(ed.get("aid")) == str(aid) else None
    uids = [uid] if uid and uid != "0" else await asyncio.to_thread(get_uids, owner)
    for u in uids:
        try:
            data = await fetch_player(u)
        except Exception:
            continue
        if any(str(a.get("avatarId")) == str(aid) for a in data.get("avatarInfoList") or []):
            await load_store()
            async with _gen_lock:
                img = await _generate_own(u, aid)
            await ctx.bot.send_photo(chat_id, photo=img, caption=f"معاينة: {char_name(aid)}")
            return
    await ctx.bot.send_message(
        chat_id,
        "ما لقيت شخصية بهذا الرقم معروضة في حساباتك المربوطة، فما أقدر أسوي معاينة.\n"
        "افتح حساب فيه الشخصية واضغط عليها، وبتطلع لك الصورة النهائية.",
    )


async def char_flow(upd: Update, ctx: ContextTypes.DEFAULT_TYPE, st, text):
    """خطوات إضافة/تعديل شخصية (تُستدعى من admin_flow)"""
    m = upd.message
    owner = upd.effective_user.id
    chat_id = m.chat_id
    step = st["step"]

    if step in ("n_id", "e_id"):
        if not text.isdigit() or len(text) < 5:
            await m.reply_text("أرسل رقم الشخصية (أرقام فقط) مثل 10000136." + CANCEL_HINT)
            return
        if step == "e_id":
            ctx.user_data.pop("flow", None)
            ctx.user_data["edit"] = {"aid": text, "uid": "0"}
            await send_edit_menu(ctx.bot, chat_id, text, owner)
            return
        st["aid"], st["step"] = text, "n_name"
        known = not char_name(text).startswith("Character ")
        hint = f"\nالاسم الحالي: {char_name(text)}" if known else ""
        await m.reply_text("✅ الرقم: " + text + hint + "\n\nأرسل اسم الشخصية (مثل ما تبيه يطلع في البطاقة)." + CANCEL_HINT)
        return

    aid = st.get("aid")
    if step in ("e_name", "n_name"):
        if not text:
            await m.reply_text("أرسل الاسم كنص.")
            return
        await asyncio.to_thread(save_custom, aid, text[:40])
        _cards_cache.clear()
        if step == "e_name":
            ctx.user_data.pop("flow", None)
            await m.reply_text("تم تغيير الاسم ✅")
            await send_edit_menu(ctx.bot, chat_id, aid, owner)
        else:
            st["step"] = "n_elem"
            await m.reply_text(
                "تم ✅ الحين اختر عنصر الشخصية (يحدد لون الإطار):",
                reply_markup=element_markup(aid, owner),
            )
        return

    if step == "n_elem":
        await m.reply_text("اختر العنصر من الأزرار اللي فوق، أو اكتب الغاء.")
        return

    if step in ("e_chibi", "n_chibi", "e_frame"):
        try:
            png = await read_image_png(m)
        except Exception:
            log.exception("read image failed")
            png = None
        if not png:
            await m.reply_text("ما قدرت أقرأ الصورة. أرسلها كصورة أو كملف (PNG أحسن)." + CANCEL_HINT)
            return
        if step == "e_frame":
            await asyncio.to_thread(save_custom, aid, None, None, None, png)
        else:
            await asyncio.to_thread(save_custom, aid, None, png)
        _cards_cache.clear()
        ctx.user_data.pop("flow", None)
        await m.reply_text("تم الحفظ ✅" + ("\nتقدر تضيف إطار مخصص من القائمة تحت." if step == "n_chibi" else ""))
        await send_edit_menu(ctx.bot, chat_id, aid, owner)


async def admin_button(q, ctx: ContextTypes.DEFAULT_TYPE, parts):
    kind = parts[0]
    owner = q.from_user.id
    chat_id = q.message.chat_id

    def flow(step, aid=None):
        ctx.user_data["flow"] = {"step": step, "aid": aid}

    if kind == "pn":
        act = parts[1]
        if act == "home":
            await send_panel(ctx.bot, chat_id, owner)
        elif act == "top":
            await toggle_top(ctx.bot, q.message, owner)
        elif act == "rate":
            await cycle_rating(ctx.bot, q.message, owner)
        elif act == "add":
            flow("n_id")
            await ctx.bot.send_message(
                chat_id,
                "➕ شخصية جديدة\n\nأرسل رقم الشخصية (avatarId). "
                "تلقاه على زرها في البروفايل مكتوب Character 10000xxx." + CANCEL_HINT,
            )
        elif act == "byid":
            flow("e_id")
            await ctx.bot.send_message(chat_id, "أرسل رقم الشخصية اللي تبي تعدلها." + CANCEL_HINT)
        elif act == "list":
            if not _custom:
                await ctx.bot.send_message(chat_id, "ما في شخصيات معدلة للحين.")
                return
            btns = [
                InlineKeyboardButton(
                    f"{c.get('name') or char_name(a)} ({a[-3:]})",
                    callback_data=f"ed:{a}:0:{owner}",
                )
                for a, c in list(_custom.items())[:40]
            ]
            rows = [btns[i : i + 2] for i in range(0, len(btns), 2)]
            await ctx.bot.send_message(
                chat_id, "📋 اختر شخصية لتعديلها:", reply_markup=InlineKeyboardMarkup(rows)
            )
        return

    if kind == "ed":
        aid, uid = parts[1], parts[2]
        ctx.user_data["edit"] = {"aid": aid, "uid": uid}
        await send_edit_menu(ctx.bot, chat_id, aid, owner)
        return

    if kind == "elm":
        el, aid = parts[1], parts[2]
        if el == "Auto":
            await asyncio.to_thread(clear_custom_field, aid, "element")
        elif el in EL_AR:
            await asyncio.to_thread(save_custom, aid, None, None, el)
            await asyncio.to_thread(clear_custom_field, aid, "bg")  # الخلفية تتبع العنصر
        _cards_cache.clear()
        st = ctx.user_data.get("flow") or {}
        if st.get("step") == "n_elem" and str(st.get("aid")) == str(aid):
            st["step"] = "n_chibi"
            await ctx.bot.send_message(
                chat_id,
                "تم ✅ الحين أرسل صورة التشيبي (PNG شفاف أحسن، يفضل كملف).\n"
                "وإذا ما تبيها الحين اكتب الغاء وتضيفها بعدين من زر ⚙️ تعديل." + CANCEL_HINT,
            )
        else:
            await send_edit_menu(ctx.bot, chat_id, aid, owner)
        return

    if kind == "bgc":
        el, aid = parts[1], parts[2]
        if el == "Auto":
            await asyncio.to_thread(clear_custom_field, aid, "bg")
        elif el in EL_AR or el == "Black":
            await asyncio.to_thread(save_custom, aid, None, None, None, None, el)
        _cards_cache.clear()
        await ctx.bot.send_message(chat_id, "تم تغيير لون الخلفية ✅ (اضغط 👁 معاينة تشوف النتيجة)")
        await send_edit_menu(ctx.bot, chat_id, aid, owner)
        return

    if kind == "eda":
        act, aid = parts[1], parts[2]
        if act == "bg":
            await ctx.bot.send_message(
                chat_id,
                "🌈 اختر لون الخلفية اللي تظهر ورا صورة الشخصية (على حسب العنصر):",
                reply_markup=bg_markup(aid, owner),
            )
        elif act == "auto":
            wait = await ctx.bot.send_message(chat_id, "⏳ جاري الجلب من المصادر...")
            try:
                r = await auto_setup_char(aid)
                lines = [
                    f"✅ الاسم: {r['name']}" if r["name"] else "❌ الاسم ما لقيته → اضغط ✏️ الاسم وأرسله",
                    f"✅ العنصر: {EL_AR.get(r['element'], r['element'])}" if r["element"]
                    else "❌ العنصر ما لقيته → اضغط 🎨 العنصر واختاره",
                    "✅ الكارد: انجلب وانحفظ" if r["card"]
                    else "❌ الكارد ما لقيته → اضغط 🖼 صورة التشيبي أو 🖌 صورة الإطار وأرسله يدوي",
                ]
                await ctx.bot.send_message(chat_id, "\n".join(lines))
            except Exception:
                log.exception("auto setup failed")
                await ctx.bot.send_message(chat_id, "ما قدرت أجلب البيانات. جرب بعد شوي أو سوّها يدوي.")
            finally:
                try:
                    await wait.delete()
                except Exception:
                    pass
            await send_edit_menu(ctx.bot, chat_id, aid, owner)
        elif act == "name":
            flow("e_name", aid)
            await ctx.bot.send_message(chat_id, "أرسل الاسم الجديد." + CANCEL_HINT)
        elif act == "chibi":
            flow("e_chibi", aid)
            await ctx.bot.send_message(
                chat_id, "أرسل صورة التشيبي (PNG شفاف أحسن، يفضل كملف)." + CANCEL_HINT
            )
        elif act == "frame":
            flow("e_frame", aid)
            await ctx.bot.send_message(
                chat_id,
                "أرسل صورة الإطار: PNG شفاف مقاسه 388×529 (يستبدل بطاقة اللعبة، "
                "ويتمدد تلقائيا لو مقاسه غير)." + CANCEL_HINT,
            )
        elif act == "elem":
            await ctx.bot.send_message(
                chat_id, "اختر العنصر:", reply_markup=element_markup(aid, owner)
            )
        elif act == "rmframe":
            await asyncio.to_thread(clear_custom_field, aid, "frame")
            _cards_cache.clear()
            await ctx.bot.send_message(chat_id, "تم حذف الإطار المخصص ✅ (رجعت بطاقة اللعبة)")
        elif act == "rmall":
            await asyncio.to_thread(delete_custom, aid)
            _cards_cache.clear()
            await ctx.bot.send_message(chat_id, "تم حذف كل تعديلات الشخصية ✅")
        elif act == "prev":
            wait = await ctx.bot.send_message(chat_id, "⏳ جاري المعاينة...")
            try:
                await preview_card(ctx, chat_id, aid, owner)
            except Exception:
                log.exception("preview failed")
                await ctx.bot.send_message(chat_id, "ما قدرت أسوي المعاينة. جرب بعد شوي.")
            finally:
                try:
                    await wait.delete()
                except Exception:
                    pass


async def auto_setup_char(aid, force=True):
    """يجيب اسم/عنصر/كارد الشخصية من كل المصادر ويحفظ الكارد لو لقيه. يرجع نتيجة كل جزء."""
    if force:
        _last_force[0] = 0.0
    await load_store(force=True)
    res = {"name": None, "element": char_element(aid), "card": False}
    n = char_name(aid)
    if not n.startswith("Character "):
        res["name"] = n
    c = _custom.get(aid) or {}
    if c.get("splash"):
        res["card"] = True
        return res
    img, raw = await _fetch_first_url(card_url_candidates(aid))
    if img is not None:
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        await asyncio.to_thread(save_custom, aid, None, buf.getvalue())
        res["card"] = True
    _cards_cache.clear()
    return res


# ----------------------------------------------------------------------
# مراقبة الشخصيات الجديدة: تنضاف تلقائيا (اسم + عنصر + كارد) وتوصل الأدمن رسالة
# ----------------------------------------------------------------------
NEWCHAR_CHECK_MIN = int(os.getenv("NEWCHAR_CHECK_MIN", "30") or 30)


async def check_new_chars(bot):
    await load_store(force=True)
    ids = {k for k in (_store["chars"] or {}) if k.isdigit()}
    ids |= {k for k in (_store["names"] or {}) if k.isdigit()}
    if not ids:
        return
    seen = await asyncio.to_thread(seen_ids)
    if not seen:  # أول تشغيل: نسجل الموجود بدون إزعاج
        await asyncio.to_thread(mark_seen, ids)
        return
    new = sorted(ids - seen)
    for aid in new[:10]:
        name = char_name(aid)
        el = char_element(aid)
        img, raw = await _fetch_first_url(card_url_candidates(aid))
        c = _custom.get(aid) or {}
        if raw and not c.get("splash"):
            from PIL import Image

            im = Image.open(io.BytesIO(raw)).convert("RGBA")
            buf = io.BytesIO()
            im.save(buf, "PNG", optimize=True)
            await asyncio.to_thread(save_custom, aid, None, buf.getvalue())
        if el and not (_store["chars"].get(aid) or {}).get("Element") and not c.get("element"):
            await asyncio.to_thread(save_custom, aid, None, None, el)
        _cards_cache.clear()
        cap = (
            f"🆕 شخصية جديدة انضافت تلقائيا\n\n"
            f"الاسم: {name}\nالرقم: {aid}\n"
            f"العنصر: {EL_AR.get(el, 'ما انعرف')}\n"
            + ("الكارد: ✅ انحفظ تلقائيا" if raw else "الكارد: ❌ ما لقيته، أرسله من زر ⚙️ تعديل")
        )
        for admin in ADMIN_IDS:
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("⚙️ تعديل", callback_data=f"ed:{aid}:0:{admin}")]]
            )
            try:
                if raw:
                    await bot.send_photo(admin, photo=raw, caption=cap, reply_markup=markup)
                else:
                    await bot.send_message(admin, cap, reply_markup=markup)
            except Exception:
                log.warning("notify admin %s failed", admin, exc_info=True)
        await asyncio.to_thread(mark_seen, [aid])
    rest = [i for i in new[10:]]
    if rest:  # الباقي يدخل بدون إشعار منفصل عشان ما نغرق الأدمن
        await asyncio.to_thread(mark_seen, rest)


async def newchar_loop(app):
    await asyncio.sleep(45)
    while True:
        try:
            await check_new_chars(app.bot)
        except Exception:
            log.exception("new char check failed")
        await asyncio.sleep(max(5, NEWCHAR_CHECK_MIN) * 60)


async def post_init(app):
    _BOT[0] = app.bot
    app.bot_data["newchar_task"] = asyncio.create_task(newchar_loop(app))
    if guide_link.enabled():
        _guide_restore()
        app.bot_data["guide_task"] = asyncio.create_task(guide_ensure(force=True))


async def cmd_panel(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd):
        return
    await send_panel(ctx.bot, upd.message.chat_id, upd.effective_user.id)


async def on_error(upd, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=ctx.error)


# ----------------------------------------------------------------------
# سيرفر صغير (يحتاجه Render إذا اخترت Web Service)
# ----------------------------------------------------------------------
class _Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def run_health_server():
    port = int(os.getenv("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), _Health).serve_forever()


# ----------------------------------------------------------------------
def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN مو موجود في Environment Variables")
    init_db()
    if os.getenv("PORT"):
        threading.Thread(target=run_health_server, daemon=True).start()
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS فاضي: أوامر التعديل ما راح تشتغل")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .concurrent_updates(True)
        .build()
    )

    app.add_handler(TypeHandler(Update, group_gate), group=-3)
    app.add_handler(
        MessageHandler(filters.TEXT & filters.ChatType.PRIVATE, gp_send_flow), group=-2
    )
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(gp_callback, pattern=r"^gp:"))
    app.add_handler(CommandHandler("groups", cmd_groups))
    # خطوات إضافة/حذف الردود (group=-1 عشان تشتغل قبل باقي الهاندلرز)
    app.add_handler(MessageHandler(filters.ALL, admin_flow), group=-1)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("myaccount", handle_account))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("panel", cmd_panel))
    app.add_handler(CommandHandler("top", cmd_top))
    app.add_handler(CommandHandler("rating", cmd_rating))
    app.add_handler(CommandHandler("syncguide", cmd_syncguide))
    app.add_handler(CommandHandler("setname", cmd_setname))
    app.add_handler(CommandHandler("delchar", cmd_delchar))
    app.add_handler(CommandHandler("chars", cmd_chars))
    app.add_handler(CommandHandler("profiledebug", cmd_profiledebug))
    app.add_handler(CommandHandler("addreply", cmd_addreply))
    app.add_handler(CommandHandler("delreply", cmd_delreply))
    app.add_handler(CommandHandler("replies", cmd_replies))
    app.add_handler(
        MessageHandler(
            (filters.PHOTO | filters.Document.IMAGE)
            & filters.CaptionRegex(r"^/set(splash|chibi)\s+\d+"),
            on_splash,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.ATTACHMENT & filters.CaptionRegex(r"^/addreply(@\w+)?\s+\S"),
            on_addreply_media,
        )
    )
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    log.info("Bot started")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
