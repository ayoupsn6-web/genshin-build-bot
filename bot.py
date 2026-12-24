import urllib.parse
import unicodedata
import asyncio
import base64
import concurrent.futures
import html
import gzip
import io
import json
import logging
import math
import os
import re
import threading
import time
import traceback
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx

import buffs
import profile_book
import guide_link
from telegram import BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, Update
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
    "https://raw.githubusercontent.com/DimbreathBot/AnimeGameData/main/ExcelBinOutput/ProfilePictureExcelConfigData.json",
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


_DB_TABLES = ("bindings", "accounts", "custom_chars", "replies", "seen_chars", "bot_groups", "bot_settings")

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
    db_run("CREATE TABLE IF NOT EXISTS bot_settings (k TEXT PRIMARY KEY, v TEXT)")
    if USE_PG:  # Supabase: يقفل الجداول عن الـ API العام، والبوت ما يتأثر
        for t in _DB_TABLES:
            db_run(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
    migrate_bindings()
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
    "off": "🎯 تقييم البلد: مطفي ❌",
    "test": "🎯 تقييم البلد: تجريبي (أنا بس) 🧪",
    "on": "🎯 تقييم البلد: شغال للكل ✅",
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


_TRAVELER_IDS = ("10000005", "10000007")
_DEPOT_EL = {2: "Fire", 3: "Water", 4: "Wind", 5: "Ice", 6: "Rock", 7: "Electric", 8: "Grass"}


def traveler_element(aid, avatar):
    """عنصر الترافلر من رقم مهاراته (502 بايرو، 505 كرايو... وللبنت 7xx). غيره يرجع None"""
    if str(aid) not in _TRAVELER_IDS or not avatar:
        return None
    return _DEPOT_EL.get(int(avatar.get("skillDepotId") or 0) % 100)


def element_of(aid, avatar=None):
    return traveler_element(aid, avatar) or char_element(aid)


def data_name_of(aid, avatar=None):
    """الاسم الإنجليزي لمصادر البيانات: الترافلر يختلف حسب العنصر"""
    el = traveler_element(aid, avatar)
    return f"Traveler ({_ELEM_EN[el]})" if el else char_name_en(aid)


def guide_char(aid, avatar=None):
    el = traveler_element(aid, avatar)
    return guide_link.find_traveler(el) if el else guide_link.find(aid, char_name_en(aid))


def weapon_name(item):
    wid = str(item.get("itemId"))
    if wid in EXTRA_WEAPONS:
        return EXTRA_WEAPONS[wid]
    h = (item.get("flat") or {}).get("nameTextMapHash")
    n = (_store["loc"] or {}).get(str(h))
    if n:
        return n
    n = ((_store["weapons"] or {}).get(wid) or {}).get("name")
    if n:
        return n
    # سلاح جديد ما وصل اسمه: اللي أضفته يدوي، وإلا لقطة genshin-db بالرقم
    return buffs.manual_weapon_name(wid) or buffs.id_name("weapons", wid) or f"Weapon {wid}"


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
    info = data.get("playerInfo") or {}
    for key in ("nickname", "signature"):
        if info.get(key):
            info[key] = fix_name(info[key])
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
            urls = [ENKA_UI.format(icon=icon)] + [h.format(n=icon) for h in EXTRA_CARD_HOSTS]
            for attempt in range(2):
                for u in urls:
                    try:
                        r = await client.get(u, timeout=10)
                        if r.status_code == 200 and r.content:
                            return Image.open(io.BytesIO(r.content)).convert("RGBA")
                    except Exception:
                        log.warning("icon failed (try %s): %s", attempt + 1, u)
                await asyncio.sleep(1)
            return None

        return await asyncio.gather(*[one(i) for i in icons])


EXTRA_CARD_HOSTS = (
    "https://gi.yatta.moe/assets/UI/{n}.png",
    "https://static.nanoka.cc/assets/gi/{n}.webp",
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


# أشكال العناصر الأصلية (مدمجة هنا عشان ما يضيع ملف في السيرفر)
_ELEMENT_PNG = {
    "anemo": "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",
    "cryo": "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",
    "dendro": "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",
    "electro": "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",
    "geo": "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",
    "hydro": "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",
    "pyro": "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",
}


# أشكال الستات (قناع شفاف يتلون ذهبي)
_STAT_PNG = {
    "em": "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",
    "def": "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",
    "atk": "iVBORw0KGgoAAAANSUhEUgAAAGAAAABgCAAAAADH8yjkAAAFMUlEQVR42rWaa4hVVRTH/3vvM3coQh2kSU10hIqxLEmlUiswiV4mkTFSkPXJFz2gl5EgIaVZWF/CzMmK6EM2MQmGH0LToQelYgY5vUStFLTS8D1zz97r34fxXmfm3nvu3uec9seB+a29/mvttfZZ+yrkuLTgxrb7W3D6997i/u0b/9aCXJfGdZvOsbwOLIbKmT/pH9IKSRFnHbk6XwtabWXvBQfoYj4Ek6sD1rH/svKFUjpHB+40MugvE4czPwOOUyskHzYOOj+Fxt46iKagCjka4JIhriJpGA5SWlV34HZrhYOWTAv2QFNYJfUUR7SbqqYDDSgZPQFOV/yX4Rtjncojko8dO9c1EzADYRHm0bJyybRQ/hSS5PtXY8ARNWg9LpKDgQgrWKQTnlo1qp8JjaYf6JiLBxvEkrTkH4tMyYJC0/aqApFueqiBjj6SxOQ3U6EMAKWHbWdclS9uUpgBg1dLKLHseUHBKBXhQxarsG3cy0OXhBqYLmWtLbntJqABM6vsv0+xnrmh5Vrjkwtqi2W86jKM65aKADv2ft3RvvKG4Iaj0XraSf99Huo8RKncf9dkk+IYAzBY3T9hxJKVCRpzQwFKmyhFJVXq0oMDiFJZ4WJ+1KBSt0qD+dXPVNlizDVRhkapTEsPJYHv+BpUhrIXYZZzksR/BlplKadj9iVI5CwXIsrCV007EviWXIgo082ksLlG2enjn3ok003LoNBRo2z2Hd89kzPyh29K5H88NBNfY8z3ifw/h2bTH2O6E/Sn46/GqCz6DNuVxCcdn8vggcGQz5L5FJGnUsfAoHVHgv5lH55NaSHC7KP1+ZSYD6RSKcIC68EnnRy/PoUPEeY6cfRZjvuvCrZgMK/oyScd940ObJQRFlCEvstyz8igVh+hrWgd/VfMrYWAA2fQVgzYP0kW+aJ/GCIsjMUF8Sm2Z7JvGCI84a2/Kwtp+VWDV9dUBk/SeeanlG5JJC2X+rigNJbTiWfucPfmvTy/HZEz4+tnktJYQ+vL//nuBjTO2sK+YYjPkEIZvFWnfPbjd4wAFID7tggpwoN1z4IyeNOXH/M9IAKUUcAt648x7rq2Hl8Dy73KG8mYWxpL37VGASPvmIL6/Ma1jL31b+6XM9rn2m4wapvv/i0Pjx/IU0bXLQ8t3QH8ieGfSS0/+cbXpeXb/5PfvNeb705NC+3BWjdu9dVHHB9EQ+j1Geu9+eIWheqjVGGdN9+6h4P116bTn8/Hg/VXeNubH3NZKF+h8YOA+K4I1l8XPvWPL5cg9K5u0F5lKlNDfzsv+P4WYanv/mm5IPiOG2G2b3+k5cvB+9e44ojv/cdyZbD+Sg/ZSefbwML5MFjl34DXhfMVRp/wvMDFXK/CvyUjLPas0DHb08xSlNom1i++ryDFrEmjtcc7f9LMgiLM91IoTX6ez6E1PjmUmg+lPq9/CCQDHxcfqGtALF9KyYfGNUWP+vx0Wj4M5lDq9Zd4fto5h4ZCM5LffSl60brIpTUANNd5T3Nm2TuRzTAKWpucpTa8/w6q1V1J5yxDfpaytPlfJs6Ks/FhMCtpVkw+n2kWDUR4vXYILE/OybZ/APq7mh5YHr450ywUADD2TK0QxPxlQnY+7q3Bd467x2XnazRWPWbitH73tgPGZnYAbYMvRCIuFvLbu5DPg/yMcoxFxMbn5ys7H40ypmf5oF20h8W+15GS+Kd/bL8nQk4/6lBaJm5sAQDYk8Wz3bt+++vEkaNFwAiRz9K4svMcz365dMblTaXHU2Ny+9XLfzRulIVDKC/7AAAAAElFTkSuQmCC",
    "hp": "iVBORw0KGgoAAAANSUhEUgAAAGAAAABgCAAAAADH8yjkAAAE8ElEQVR42u1ZXYhVVRT+9tqnZq5TCGmIRjlpCWaTY2EaqDE60p9kQRD2ImQPJT6VQfhUPUT/BEJEWKAQifaDFkbIWKSU1WCa4zTNS5M/OYkyOaNFs3++Hu6duc695957zr1nP+V6O4e1v2+vtfbPOt8BLlsNU7EvlZAKiiRrI4giFOiZjECJ8r74qCc8lZmILY7UiPFVpfAOwOQ7Fs9uIgaOHBv4B5CKYWgHYNaSedNw7nRP91kA0KWBqNIRVy1buOD26wvPowM/HNzbj8jGzh5eL17ecWdL/vHMj8f6uo8WWCvFi9z6XpKkMdZa40jy4ubrIBIzfeChg46kNdYa40ny3641Ai2VAgYePER6Yz0L5r015IknAV1WKty4jaRxY87eGktyfwegVTz+zZ+S1rHEvCU/b0VUkh5sGKQrc3aW/GBe+XwAJXjsz5gRBYqB5RB1Kf7V20gb5+w8h1+eWh6xwiukYQUzNM9BqSL+NQdofEVn9t1VErHSagttpRH5eb0zziDI7eFoZWdveH7FRAaNNytPf2zQ9qZ8lgS53TW8bQmDxjPxCZ0Y+fsQBWhMroVPOp5fUayDxqqq+RlneBuRRJj2XU180nGoDTK2mW847R1rm+UmAHN7akdL0vKnlnzASmR7u9dJTl52No88+l6rS+IsdobfpwlAY32CkAulpiFdQl/793wIoNSUUz7hGNImKda4b1ckEOHDM7wkvZ90hXMm1tcv7/RafNMGqjC3pedqQPjI/OQBpDOtVk5y0vx0qACg/OwHIB0LIKE6CvIJkVXKB2tZRC2ZI4uhghEoP2mZzA6XIYDoVERAo/otNMFwWIJ8e3CZoOoqOhM6glz4Io+GxfcyCIaswR/SH5LA44gcRtAqfCs9AU9TaH9Yui8Kw5Xg/M/S1xMuRx77T4n7LByBwlYqzDnSHOywHpwzItK/Dy4MgUPXiBZRX4U7SLcCENzmEremqcyySwkAwc5EDX9qc34lNABB61nvQwSwGwJoUA8NrwrRnrp1J/OXgdJ6X/ZJstw1fl0K2i7YjJPk3XCbkrwCAupBc0/GSfL6pZ3aF4WKKw4y07Xq2NMyUdxYZLJMkre2o1CB/Bcp9Qnd4STDBD37ofYT1RC9J7uVZPlimZ4juPbXrMowyo9iPkYFbed8JgyGR6fEi3z3FQW4hvLTOzO+I43wVGJNoR58IMLrDTNY9s5EJbFEaWxpkKEqPqDUlR83xOD4eyuqiT1KyY5qcl9N/ME26BqfzrlddcfgOLS0RM6Mu6hz2+vc0o5n766JDwiwo64YLI+3I5HYJrqeSlsevzURfp11sDyRFB8Q5HYy3fWQCh8Q4HmmOVtT5Gdc7F87mpzBsHduKnwAEe4/l3S5Gh6bmRYf0GgfSFZqw29mpMcHIsw6wNoXhHd8d1J9ioRG02uslSZLbqxb8RDg8QvVGSwvrEkhBsdcEAu/r7IjnOehRQmOn6ppan6DlZp7S/NCSz3lnSgPY4OJT5PlyU40ig+oCKvjCuEdv74JURYygcaivrId4chXo8anP8Yw/YuSUlv+tRYqs2ZWI3rr0h3hLX9pb2B1xl0RWFc8mpznJ9MbW51xO+KWLwtBGJqNyCr9l6YJmwy9MZ59yyr/lG4kTYKle0mazVPTTD9NocTj3hUje7qr/bbPQiaWVKtHpT45fLhfMv9T+w9HcchpHsFK6gAAAABJRU5ErkJggg==",
    "heal": "iVBORw0KGgoAAAANSUhEUgAAAGAAAABgCAAAAADH8yjkAAAFQElEQVR42u2aXYhVVRTH/2vvc2ZUHNOZcdRMQ9MUP0YHoW+FlJGkFKLAwJQoqAEJoTLoA6InhSDrwaAgMBjwQaUakMr0qS99ER1tsqEUNS3TyRnHcXTu3uvfw9w7c+bOnXOvnnseCtfT5Z579u+svdZeX+cK4kREMXPxxCqV6LdXLra1A9YjsRhg2c7LynzR7v3PV8EkXl8wpZmkejdUPEn++lRigsi04/RuuAKkeke+npRg0cwbHEm8dw8mIwhqO7yOCKDjbthkFl4atz5V/7wDUoqjjHhlodFYFaunJgIAs8BiVkICgGJSsQdkIgAwCijLYU30gIkAuA24DbgN+B8ATNqAnnQBgivFwp0kA0h8ZSWsqDGmJIAEhVKT45J4KyhWqAfEBoENgiDo18cEUijxmWESTnqfcTmfVL320tioDsYYYwBYGbKNRmueWD4jH8vKe2pYfI/Pnparf5yXCey9OHXWeBXw3MHPzyBaLRi8cHKE0orFRAv+5NLW2iF7u5V0zg8XZQmi3rtMVvoXcRnyxNyIgz1O51lW0T4er5IcwWyClDlcSJiZv465RaVnTPnjj8rhBzxzxyWVEOeXHM16UjrRVG19buWUAJiQdj5waQNq0waMTRtwJm0A0waYdAGC3nQBhmegqWrAqynbQMJ0ASp1uZTz3/Qiip7NnYSUjHzlVLoA9KbrRcQ/fYNHIp2UORiLJBUNevyADbqYBuBHH+Q0OCC+nEuTgAK7MFCdLnNlq+x8Jvfp48HS0Z7ONIqTW+teIqmFXsUYPdU9xvCvbW8MVtdi9MUt1QUdoXhJSS/RH7W1tByxMyZm2jry+oM5mx+rDgYDlQ8BMDAo1h9QANA5hrj82y/HWg/msoxVRnfCeoyrG5udf9P0Xh8PgFX1r82MJ1Au7mjvvNTVzXHuXKcCCChqqcx3zBFauTmXNH5u+ndDtBELTIz1RCLdWfZzBT6liwFkuA2Vgc3e07+K3fzVezWl+kcgbzETC9hogrwc8BnJw7UipXX6rC3yCBVDB8NWV21wvq/hA5YGUEwqWpzkHYj1hA39uofVljarqMTNRELR0feJhRBroveVczA7Y3q/XvPg05gXWSwKVQBBrWUqAymZlw2hRiJ7VDaAgA9BAAimj5ZyayAmsG7FUrUARCc3MiwnQExAdW5lc5h78C11fSbIJuPEALFUV7Gkac83k7MHzPDe/cvVKRFYQZC4jvYVC1Y/OT8ABywruvDAt3sPneh0gAmSrl/9ypq5IeCjL3SMmsZGvXCi9fuvr8aVr7uLRNNNCKXuMMnM8NmP67/16IIgwcE6C8P1DTdCCQpdBalSv8skcPwOEB0IlSN5lyVm3zqACOFl53YNDF0BCL2XoOu5OBvsibWB5zOwABZt/okkh7617S+ROj6ZH7vHzbEAx5cRAAawK7e3Zhgdgirpz3/ZdFesmwp+J2O3KAAANcbt21dRv6EpHMxk8sMXh451ApYap8Hq2Mms59qc71sLYNW1rLOq72sCAAmkiJdMOO9dzEDzxuxoVA7xanbS6vghBkJRvKNvJDOuYHGkLsMdQwKZmIq2LKF3tjElevqbPSzwrwFPJbmneuhDWrxNR9LxO5GSz9K8d1pOXi+gQWfL2vyqwsojXpXM8KNoCI0NFTRt72LMtDvHV0WdwXR3sf0cJK8oUB67MIWA4OebadhH8gSxBerPvfSkusVR4xSxhjqKMTZPjBEOb7wsD1LhcahVNJXW1eJROjo+m+zfEHE+MeoI+3i0UlJaHwYN7f70/Sm+/BPUPX13nvf+C0YNOEoNxhwRAAAAAElFTkSuQmCC",
    "cd": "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",
    "cr": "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",
    "er": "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",
}


def stat_icon(kind, size=30):
    """أيقونة ستات صغيرة (HP / ATK / DEF / EM / Crit / ER / عناصر...)"""
    key = (kind, size)
    if key in _STAT_ICON_CACHE:
        return _STAT_ICON_CACHE[key]
    from PIL import Image, ImageDraw

    if kind in _STAT_PNG:
        mask = Image.open(io.BytesIO(base64.b64decode(_STAT_PNG[kind]))).convert("L")
        icon = Image.new("RGBA", mask.size, GOLD[:3] + (0,))
        icon.putalpha(mask)
        icon = icon.resize((size, size), Image.LANCZOS)
        _STAT_ICON_CACHE[key] = icon
        return icon

    if kind in _ELEMENT_PNG:
        png = io.BytesIO(base64.b64decode(_ELEMENT_PNG[kind]))
        icon = Image.open(png).convert("RGBA").resize((size, size), Image.LANCZOS)
        _STAT_ICON_CACHE[key] = icon
        return icon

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
    rest = list(rest)
    for i, item in enumerate([weapon] + list(arts)):
        if not item:
            continue
        kind = "wp" if i == 0 else "art"
        icon = (item.get("flat") or {}).get("icon") or ""
        key = str(item.get("itemId") or "") if i == 0 else icon
        if not key:
            continue
        saved = saved_img(kind, key)
        if saved is not None:
            rest[i] = saved
        elif rest[i] is None:
            asyncio.create_task(report_image(kind, key, uid, icon))
    if weapon:
        asyncio.create_task(_report_weapon(uid, weapon))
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
        element_of(aid, avatar),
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
    if m and st and st.get("step") == "b_cmp_uid":
        await beta_compare_text(upd, ctx, st)
        raise ApplicationHandlerStop
    if not m or not st or not _is_admin(upd):
        return
    if st.get("step") == "b_import":
        if (m.text or "").strip().lower().startswith("/cancel") or norm((m.text or "").strip()) in _CANCEL_WORDS:
            ctx.user_data.pop("flow", None)
            await m.reply_text("تم الإلغاء ❌")
        else:
            await beta_import_doc(upd, ctx, st)
        raise ApplicationHandlerStop
    text = (m.text or "").strip()
    if text.startswith("/") and not text.lower().startswith("/cancel"):
        return  # أوامر ثانية تشتغل عادي
    if text.lower().startswith("/cancel") or norm(text) in _CANCEL_WORDS:
        ctx.user_data.pop("flow", None)
        await m.reply_text("تم الإلغاء ❌")
        raise ApplicationHandlerStop

    step = st["step"]
    if step == "restore_db":
        await restore_upload(upd, ctx)
        raise ApplicationHandlerStop
    if step == "img_up":
        await image_upload(upd, ctx, st)
        raise ApplicationHandlerStop
    if step == "nc_img":
        await namecard_upload(upd, ctx, st)
        raise ApplicationHandlerStop
    if step in CHAR_STEPS:
        await char_flow(upd, ctx, st, text)
        raise ApplicationHandlerStop
    if step in DATA_STEPS:
        await data_flow(upd, ctx, st, text)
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
    if _is_admin(upd) and upd.effective_chat.type == "private":
        await send_panel(ctx.bot, upd.message.chat_id, upd.effective_user.id)  # المالك: قائمة أزرار مباشرة
        return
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
            if ic.endswith("_Circle"):  # احتياط: نفس الأيقونة بدون الدائرة
                icons.append(ic[: -len("_Circle")])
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
        # العربي مرتب جاهز من _shape_text، فنمنع Pillow يعكسه مرة ثانية
        kw = {"layout_engine": ImageFont.Layout.BASIC} if _AR_RE.search(text) else {}
        for p in _NONLATIN_FONTS:
            try:
                return ImageFont.truetype(p, size, **kw)
            except Exception:
                continue
    return _gfont(size, weight)


_AR_RE = re.compile("[\u0600-\u06ff\u0750-\u077f\ufb50-\ufdff\ufe70-\ufefc]")
# مقاطع تنقرأ من اليسار لليمين داخل العربي (إنجليزي وأرقام)
_LTR_CH = "A-Za-z0-9\u00c0-\u024f\u0660-\u0669\u06f0-\u06f9"
_LTR_RE = re.compile("[%s]+(?:[ _.,:/'+%%-]+[%s]+)*%%?" % (_LTR_CH, _LTR_CH))
_MIRROR = str.maketrans("()[]{}<>«»", ")(][}{><»«")


def _arabic_forms():
    """أشكال الحروف (أول/وسط/آخر/منفصل) من جداول يونيكود، بدون مكتبات خارجية"""
    forms, lam_alef = {}, {}
    for cp in range(0xFB50, 0xFEFD):
        parts = unicodedata.decomposition(chr(cp)).split()
        if not parts or parts[0] not in ("<isolated>", "<initial>", "<medial>", "<final>"):
            continue
        kind, base = parts[0][1:-1], "".join(chr(int(x, 16)) for x in parts[1:])
        if len(base) == 1:
            forms.setdefault(base, {})[kind] = chr(cp)
        elif len(base) == 2 and base[0] == "\u0644" and base[1] in "\u0622\u0623\u0625\u0627":
            lam_alef.setdefault(base[1], {})[kind] = chr(cp)
    return forms, lam_alef


_AR_FORMS, _LAM_ALEF = _arabic_forms()


def _join_arabic(text):
    """يشبك الحروف العربية. يرجع قائمة، كل عنصر = حرف مع تشكيله"""
    cl = []
    for ch in text:
        if cl and unicodedata.combining(ch):
            cl[-1][1] += ch
        else:
            cl.append([ch, ""])
    out, i, prev_joins = [], 0, False
    while i < len(cl):
        ch, marks = cl[i]
        nxt = cl[i + 1][0] if i + 1 < len(cl) else ""
        if ch == "\u0644" and nxt in _LAM_ALEF:  # لا
            lig = _LAM_ALEF[nxt]
            out.append(lig.get("final" if prev_joins else "isolated", lig["isolated"]) + marks + cl[i + 1][1])
            prev_joins, i = False, i + 2
            continue
        f = _AR_FORMS.get(ch, {})
        before = prev_joins and ("final" in f or ch == "\u0640")
        joins_next = "initial" in f or ch == "\u0640"
        after = joins_next and (nxt == "\u0640" or "final" in _AR_FORMS.get(nxt, {}))
        kind = "medial" if before and after else "final" if before else "initial" if after else "isolated"
        out.append(f.get(kind, ch) + marks)
        prev_joins, i = joins_next, i + 1
    return out


def _shape_text(text):
    """يرتب العربي للرسم: يشبك الحروف ويعكس الاتجاه، ويخلي الإنجليزي والأرقام مثل ما هي"""
    if not _AR_RE.search(text):
        return text
    # التشكيل يطلع مزاح عن حرفه في الرسم، فنشيله
    text = re.sub("[\u064b-\u0653\u0656-\u065f\u0670]", "", unicodedata.normalize("NFC", text))
    first = next((c for c in text if unicodedata.bidirectional(c) in ("L", "R", "AL")), "")
    if unicodedata.bidirectional(first or "\u0627") == "L":  # الجملة أساسها إنجليزي
        run = "[\u0600-\u065f\u066a-\u06ef\u06fa-\u06ff]+"
        return re.sub("%s(?: +%s)*" % (run, run), lambda m: "".join(reversed(_join_arabic(m.group()))), text)
    units, pos = [], 0
    for m in _LTR_RE.finditer(text):
        units += _join_arabic(text[pos:m.start()].translate(_MIRROR))
        units.append(m.group())
        pos = m.end()
    units += _join_arabic(text[pos:].translate(_MIRROR))
    return "".join(reversed(units))


_PRES_RE = re.compile("[\ufb50-\ufdff\ufe70-\ufefc]")
_BIDI_CTRL_RE = re.compile("[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _flip_arabic(text):
    """يقلب ترتيب العربي المكتوب معكوس، ويخلي الإنجليزي والأرقام مثل ما هي"""
    def clusters(part):
        out = []
        for ch in part.translate(_MIRROR):
            if out and unicodedata.combining(ch):
                out[-1] += ch
            else:
                out.append(ch)
        return out

    first = next((c for c in text if unicodedata.bidirectional(c) in ("L", "R", "AL")), "")
    if first and unicodedata.bidirectional(first) == "L":  # أساسه إنجليزي: نقلب المقاطع العربية بس
        run = "[\u0600-\u06ff\ufb50-\ufdff\ufe70-\ufefc]+"
        return re.sub("%s(?: +%s)*" % (run, run), lambda m: "".join(reversed(clusters(m.group()))), text)
    units, pos = [], 0
    for m in _LTR_RE.finditer(text):
        units += clusters(text[pos:m.start()])
        units.append(m.group())
        pos = m.end()
    units += clusters(text[pos:])
    return "".join(reversed(units))


def fix_name(text):
    """يرجع الاسم العربي بترتيبه الطبيعي إذا صاحبه كاتبه مقلوب (عشان يطلع صح داخل اللعبة)"""
    if not isinstance(text, str) or not _AR_RE.search(text):
        return text
    text = _BIDI_CTRL_RE.sub("", text)
    if _PRES_RE.search(text):
        # الكلمة المقلوبة تبدأ بشكل "آخر الكلمة" وتنتهي بشكل "أول الكلمة"
        score = 0
        for word in text.split():
            forms = [unicodedata.decomposition(c).split(" ")[0] for c in word if _PRES_RE.match(c)]
            if forms:
                score += (forms[0] == "<final>") + (forms[-1] == "<initial>")
                score -= (forms[0] == "<initial>") + (forms[-1] == "<final>")
        if score >= 0:
            text = _flip_arabic(text)
        return unicodedata.normalize("NFKC", text)
    # حروف عادية: ما فيه كلمة عربية تبدأ بـ ة أو ى، فوجودها يعني إنه مقلوب
    if any(w[0] in "\u0629\u0649" for w in text.split()):
        return _flip_arabic(text)
    return text


def _fit(draw, text, weight, size, max_w, min_size=24):
    """يصغر الخط لين يركب في العرض، وإذا ما ركب يقص بنقاط"""
    shaped = _shape_text(text)
    while size > min_size:
        f = _prof_font(size, shaped, weight)
        if draw.textlength(shaped, font=f) <= max_w:
            return shaped, f
        size -= 2
    f = _prof_font(min_size, shaped, weight)
    if draw.textlength(shaped, font=f) <= max_w:
        return shaped, f
    # نقص من النص الأصلي قبل الترتيب، عشان ينقص آخر الكلام مو أوله
    while len(text) > 1 and draw.textlength(_shape_text(text + "…"), font=f) > max_w:
        text = text[:-1]
    return _shape_text(text + "…"), f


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
    nid = str(p.get("nameCardId") or "")
    add_card = what == "النيم كارد" and nid.isdigit()
    for admin in ADMIN_IDS:
        markup = None
        if add_card:
            rows = [[InlineKeyboardButton("🔗 صفحة النيم كارد", url=f"https://gi.yatta.moe/en/archive/namecard/{nid}")],
                    [InlineKeyboardButton("🔗 كل النيم كاردات", url="https://genshin-impact.fandom.com/wiki/Namecard")],
                    [InlineKeyboardButton("💾 احفظ النيم كارد", callback_data=f"ncs:{nid}:{admin}")],
                    [InlineKeyboardButton("📤 أرسل صورة أو رابط", callback_data=f"nc:{nid}:{admin}")]]
            markup = InlineKeyboardMarkup(rows)
        try:
            await bot.send_message(admin, text[:4000], reply_markup=markup)
        except Exception:
            pass


def _shrink_card(raw):
    """يصغر صورة النيم كارد ويحولها لنص يتخزن في القاعدة"""
    from PIL import Image

    img = Image.open(io.BytesIO(raw)).convert("RGB")
    img.thumbnail((1280, 1280))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88)
    return base64.b64encode(out.getvalue()).decode("ascii")


def _saved_namecard(nid):
    """النيم كارد اللي أضافه الأدمن يدوي (أو None)"""
    from PIL import Image

    data = _settings.get(f"namecard_img_{nid}")
    if not data:
        return None
    try:
        return Image.open(io.BytesIO(base64.b64decode(data))).convert("RGBA")
    except Exception:
        log.warning("saved namecard unreadable: %s", nid, exc_info=True)
        return None


async def namecard_upload(upd, ctx, st):
    """يستقبل صورة النيم كارد من الأدمن ويحفظها"""
    m = upd.message
    doc = m.document if m.document and (m.document.mime_type or "").startswith("image/") else None
    pic = doc or (m.photo[-1] if m.photo else None)
    link = (m.text or "").strip()
    if not pic and not link.lower().startswith(("http://", "https://")):
        await m.reply_text("أرسل صورة النيم كارد (صورة أو ملف) أو رابط الصورة المباشر." + CANCEL_HINT)
        return
    try:
        if pic:
            f = await pic.get_file()
            raw = bytes(await f.download_as_bytearray())
        else:
            raw = (await download(link)) or b""
        data = await asyncio.to_thread(_shrink_card, raw)
        await asyncio.to_thread(set_setting, f"namecard_img_{st['nid']}", data)
    except Exception:
        log.exception("namecard upload failed")
        await m.reply_text("ما قدرت أحفظ الصورة، جرب مرة ثانية." + CANCEL_HINT)
        return
    await forget_missing_image("nc", st["nid"])
    ctx.user_data.pop("flow", None)
    await m.reply_text(f"تم حفظ النيم كارد {st['nid']} ✅\nاكتب  حسابي  وبيطلع.")


async def namecard_autosave(q, ctx, nid):
    """زر الحفظ: يدور الصورة في كل المصادر ويحفظها، وإذا ما لقاها يطلبها منك"""
    chat_id = q.message.chat_id
    await load_store(force=True)
    urls = namecard_candidates({"nameCardId": nid})
    urls += _urls_for_names(await _namecard_names_from_gdb(nid))
    img, raw = await _fetch_first_url(list(dict.fromkeys(urls))[:14])
    if img is not None:
        try:
            data = await asyncio.to_thread(_shrink_card, raw)
            await asyncio.to_thread(set_setting, f"namecard_img_{nid}", data)
            await forget_missing_image("nc", nid)
            await ctx.bot.send_photo(chat_id, photo=base64.b64decode(data),
                                     caption=f"تم حفظ النيم كارد {nid} ✅")
            return
        except Exception:
            log.exception("namecard autosave failed")
    ctx.user_data["flow"] = {"step": "nc_img", "nid": nid}
    await ctx.bot.send_message(
        chat_id, f"ما لقيت صورة النيم كارد {nid} تلقائياً.\nافتح صفحته من الزر، وأرسل لي الصورة أو رابطها المباشر." + CANCEL_HINT)


_IMG_KINDS = {"nc": "نيم كارد", "pfp": "أفاتار", "wp": "سلاح", "art": "أرتفاكت"}
_IMG_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,40}$")


def _missing_images():
    try:
        return json.loads(_settings.get("missing_images") or "{}")
    except Exception:
        return {}


def saved_img(kind, key):
    """الصورة اللي أضافها الأدمن يدوي (أو None)"""
    from PIL import Image

    data = _settings.get(f"img_{kind}_{key}")
    if not data:
        return None
    try:
        return Image.open(io.BytesIO(base64.b64decode(data))).convert("RGBA")
    except Exception:
        log.warning("saved image unreadable: %s %s", kind, key, exc_info=True)
        return None


def _image_markup(kind, key, icon, admin):
    rows = []
    if icon:
        rows.append([InlineKeyboardButton("🔗 " + name, url=tpl.format(n=icon)) for name, tpl in (
            ("Enka", "https://enka.network/ui/{n}.png"),
            ("Yatta", EXTRA_CARD_HOSTS[0]),
            ("Nanoka", EXTRA_CARD_HOSTS[1]))])
    page = {
        "nc": f"https://gi.yatta.moe/en/archive/namecard/{key}",
        "wp": f"https://gi.yatta.moe/en/archive/weapon/{key}",
        "pfp": "https://genshin-impact.fandom.com/wiki/Profile_Picture",
        "art": "https://genshin-impact.fandom.com/wiki/Artifact/Sets",
    }[kind]
    rows.append([InlineKeyboardButton("🌐 صفحة البحث", url=page)])
    if kind == "nc":
        rows.append([InlineKeyboardButton("💾 احفظ النيم كارد", callback_data=f"ncs:{key}:{admin}")])
    rows.append([InlineKeyboardButton("➕ أضف الصورة", callback_data=f"img:{kind}:{key}:{admin}")])
    return InlineKeyboardMarkup(rows)


async def note_missing_image(kind, key, icon="", uid=""):
    items = _missing_images()
    k = f"{kind}:{key}"
    if k not in items:
        items[k] = {"icon": icon, "uid": uid}
        await _persist("missing_images", items)


async def forget_missing_image(kind, key):
    items = _missing_images()
    if items.pop(f"{kind}:{key}", None) is not None:
        await _persist("missing_images", items)


async def report_image(kind, key, uid, icon=""):
    """يسجل الصورة الناقصة ويرسل للأدمن روابطها وزر الإضافة (مرة كل 6 ساعات)"""
    key = str(key)
    if not _IMG_KEY_RE.match(key):
        return
    try:
        await note_missing_image(kind, key, icon, uid)
    except Exception:
        log.warning("missing image not saved", exc_info=True)
    stamp = ("img", kind, key)
    bot = _BOT[0]
    if not bot or time.time() - _diag_sent.get(stamp, 0) < 6 * 3600:
        return
    _diag_sent[stamp] = time.time()
    text = f"⚠️ صورة ناقصة: {_IMG_KINDS[kind]}\nالرقم: {key}\nالحساب: {uid}"
    for admin in ADMIN_IDS:
        try:
            await bot.send_message(admin, text, reply_markup=_image_markup(kind, key, icon, admin))
        except Exception:
            log.warning("image report failed", exc_info=True)


async def image_upload(upd, ctx, st):
    """يستقبل الصورة (ملف أو صورة أو رابط) ويحفظها"""
    from PIL import Image

    m = upd.message
    doc = m.document if m.document and (m.document.mime_type or "").startswith("image/") else None
    pic = doc or (m.photo[-1] if m.photo else None)
    link = (m.text or "").strip()
    if not pic and not link.lower().startswith(("http://", "https://")):
        await m.reply_text("أرسل الصورة (الأفضل كملف) أو رابطها المباشر." + CANCEL_HINT)
        return
    try:
        if pic:
            f = await pic.get_file()
            raw = bytes(await f.download_as_bytearray())
        else:
            raw = (await download(link)) or b""
        img = Image.open(io.BytesIO(raw)).convert("RGBA")
        img.thumbnail((512, 512))
        buf = io.BytesIO()
        img.save(buf, "PNG", optimize=True)
        data = base64.b64encode(buf.getvalue()).decode("ascii")
        await asyncio.to_thread(set_setting, f"img_{st['kind']}_{st['key']}", data)
    except Exception:
        log.exception("image upload failed")
        await m.reply_text("ما قدرت أقرأ الصورة. إذا أرسلت رابط تأكد إنه رابط الصورة نفسها." + CANCEL_HINT)
        return
    await forget_missing_image(st["kind"], st["key"])
    _cards_cache.clear()
    ctx.user_data.pop("flow", None)
    await m.reply_text(f"تم حفظ صورة {_IMG_KINDS[st['kind']]} ✅")


async def show_missing_images(bot, chat_id, owner):
    items = _missing_images()
    if not items:
        await bot.send_message(chat_id, "ما فيه صور ناقصة ✅")
        return
    rows = []
    for k, v in list(items.items())[-30:]:
        kind, key = k.split(":", 1)
        rows.append([InlineKeyboardButton(f"{_IMG_KINDS.get(kind, kind)} • {key}",
                                          callback_data=f"img:{kind}:{key}:{owner}")])
    await bot.send_message(chat_id, "🖼 الصور الناقصة، اضغط على وحدة:",
                           reply_markup=InlineKeyboardMarkup(rows))


async def _report_weapon(uid, weapon):
    """سلاح اسمه ما وصل: يرسل للأدمن رابطه عشان يضيفه"""
    wid = str(weapon.get("itemId") or "")
    name = weapon_name(weapon)
    bot = _BOT[0]
    if not bot or not wid.isdigit() or not name.startswith("Weapon "):
        return
    key = ("weapon", wid)
    if time.time() - _diag_sent.get(key, 0) < 6 * 3600:
        return
    _diag_sent[key] = time.time()
    missing_note("weapon", wid, name)
    await _persist("missing_log", _missing)
    for admin in ADMIN_IDS:
        rows = [_weapon_links("", wid), [InlineKeyboardButton("➕ أضفه الحين", callback_data=f"dt:miss:0:{admin}")]]
        try:
            await bot.send_message(admin, f"⚠️ سلاح اسمه ما طلع\nرقمه: {wid}\nالحساب: {uid}",
                                   reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            log.warning("weapon report failed", exc_info=True)


def _book_info(p, uid, details):
    """يجمع بيانات اللاعب من رد Enka بالشكل اللي يحتاجه الكتاب"""
    full = {str(a.get("avatarId")): a for a in details or []}
    chars = []
    for a in p.get("showAvatarInfoList") or []:
        aid = a.get("avatarId")
        if aid is None:
            continue
        d = full.get(str(aid))
        cons = len(d.get("talentIdList") or []) if d else int(a.get("talentLevel") or 0)
        quality = str(((_store.get("chars") or {}).get(str(aid)) or {}).get("QualityType") or "")
        chars.append({
            "id": aid,
            "name": char_name(aid),
            "element": element_of(aid, d),
            "cons": cons,
            "rarity": 4 if quality == "QUALITY_PURPLE" else 5,
        })
    theater = None
    if p.get("theaterActIndex"):
        theater = "Act %s • %s★" % (p["theaterActIndex"], p.get("theaterStarIndex", 0))
    stygian = None
    if p.get("stygianIndex"):
        roman = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI", 7: "VII"}
        stygian = roman.get(p["stygianIndex"], str(p["stygianIndex"]))
        if p.get("stygianSeconds"):
            stygian += " • %ss" % p["stygianSeconds"]
    abyss = None
    if p.get("towerFloorIndex"):
        abyss = "%s-%s" % (p["towerFloorIndex"], p.get("towerLevelIndex", 0))
        if p.get("towerStarIndex") is not None:
            abyss += " • %s★" % p["towerStarIndex"]
    return {
        "abyss": abyss,
        "nickname": p.get("nickname"), "signature": p.get("signature"),
        "level": p.get("level", "?"), "world": p.get("worldLevel", "?"),
        "uid": uid, "theater": theater, "stygian": stygian, "chars": chars,
    }


def _book_text(draw, text, size, max_w):
    return _fit(draw, text, "bold", size, max_w, min_size=18)


def _custom_tile(splash, bg):
    """يجهز كارد الأدمن لمربع الشخصية (نفس معالجة صورة البيلد)"""
    from PIL import Image

    img = Image.open(io.BytesIO(splash)).convert("RGBA")
    if bg != "Black":
        img = strip_black_bg(img)
    box = img.getchannel("A").getbbox()
    if box:
        img = img.crop(box)
    img.info["card"] = True
    return img


def _book_element_icon(element, size):
    """نفس أيقونة العنصر اللي في بطاقة البيلد"""
    kind = _ELEMENTS.get(element)
    return stat_icon(kind, size) if kind else None


async def build_profile_image(p, uid, details=None):
    """يرجع (صورة الكتاب JPEG, صورة الأفاتار PIL أو None).
    إذا ما انلقى النيم كارد يبقى مكانه مربع رصاصي."""
    nid = str(p.get("nameCardId") or "")
    pp = p.get("profilePicture") or {}
    missing = (
        (nid and nid not in (_store.get("namecards") or {}))
        or ("id" in pp and str(pp["id"]) not in (_store.get("pfps") or {}))
    )
    try:
        await asyncio.wait_for(refresh_cards_data(force=bool(missing)), 12)
    except Exception:
        log.warning("cards data refresh timed out/failed")

    async def fetch(urls):
        try:
            img, _ = await asyncio.wait_for(_fetch_first_fast(urls), 10)
            return img
        except Exception:
            return None

    async def namecard():
        if not nid:
            return None
        saved = _saved_namecard(nid)
        if saved is not None:
            return saved
        img = await fetch(namecard_candidates(p))
        if img is None:
            gdb = await _namecard_names_from_gdb(nid)
            if gdb:
                img = await fetch(_urls_for_names(gdb))
        return img

    async def portrait(aid):
        try:  # كارد واحد بطيء ما يطيح الصورة كلها
            return await asyncio.wait_for(tile(aid), 12)
        except Exception:
            log.warning("portrait timeout/failed: %s", aid)
            return None

    async def tile(aid):
        c = _custom.get(str(aid)) or {}
        if c.get("splash"):  # الكارد اللي ضافه الأدمن له الأولوية
            try:
                return await asyncio.to_thread(_custom_tile, c["splash"], c.get("bg"))
            except Exception:
                log.warning("custom card failed: %s", aid, exc_info=True)
        cards = [u for u in card_url_candidates(aid) if "_Card" in u]
        img = await fetch(cards[:1])  # Enka أول (الأسرع)، وإذا ما فيه نجرب الباقي
        if img is None:
            img = await fetch(cards[1:])
        if img is not None:
            img.info["card"] = True
            return img
        return await fetch([u for u in card_url_candidates(aid) if "_Card" not in u])

    pfp_id = pp.get("id") or pp.get("avatarId")

    async def avatar_image():
        saved = saved_img("pfp", pfp_id) if pfp_id else None
        return saved if saved is not None else await fetch(pfp_candidates(p))

    info = _book_info(p, uid, details)
    bg, av, *portraits = await asyncio.gather(
        namecard(), avatar_image(), *[portrait(c["id"]) for c in info["chars"][:12]]
    )
    if bg is None:
        log.warning("namecard not found for %s (id=%s)", uid, nid)
        if nid:
            await note_missing_image("nc", nid, "", uid)
            asyncio.create_task(_report_missing(p, uid, "النيم كارد"))
    if av is None:
        log.warning("avatar not found for %s (%s)", uid, pp)
        if pfp_id:
            names = pfp_candidates(p)
            icon = names[0].rsplit("/", 1)[1].rsplit(".", 1)[0] if names else ""
            asyncio.create_task(report_image("pfp", pfp_id, uid, icon))
    img = await asyncio.to_thread(
        profile_book.render_book, info, portraits, av, bg, _book_text, _book_element_icon
    )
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
        img, av = await asyncio.wait_for(build_profile_image(p, uid, data.get("avatarInfoList")), 75)
    except Exception:
        log.exception("profile card failed")
        import traceback

        for admin in ADMIN_IDS:  # السبب يوصلك بالخاص
            try:
                await message.get_bot().send_message(
                    admin, "⚠️ فشلت صورة حسابي:\n" + traceback.format_exc()[-3500:])
            except Exception:
                pass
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
# مساعدات صغيرة لتقييم البلد
# ----------------------------------------------------------------------
_LRI, _PDI = "\u2066", "\u2069"


def en(t):
    """يعزل الإنجليزي داخل الجملة العربية عشان ما تتلخبط يمين/يسار"""
    return f"{_LRI}{t}{_PDI}"


_ELEM_EN = {"Fire": "Pyro", "Water": "Hydro", "Electric": "Electro", "Ice": "Cryo",
            "Wind": "Anemo", "Rock": "Geo", "Grass": "Dendro"}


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


# ----------------------------------------------------------------------
# تقييم البلد (Build Rating): يقارن ستات الشخصية بالستات المطلوبة من بوت ساندروني
# الربط عن طريق guide_link.py (نسخة JSON للقراءة فقط، بدون قاعدة مشتركة)
# ----------------------------------------------------------------------
def _guide_save(txt):
    set_setting(guide_link.SETTING_KEY, txt)  # نسخة احتياطية في قاعدة هذا البوت


async def guide_ensure(force=False):
    """يحدّث بيانات ساندروني إذا انتهت صلاحيتها. يرجع (نجح؟, رسالة)"""
    if not guide_link.enabled():
        return False, "الربط مو مفعّل"
    return await asyncio.to_thread(guide_link.refresh_sync, _guide_save, force)


def _load_kits():
    """بيانات الشخصيات الجديدة اللي يضيفها الأدمن يدوي (تُستخدم فقط لما genshin-db ما عنده الخانة)"""
    try:
        buffs.MANUAL_KITS.clear()
        buffs.MANUAL_KITS.update(json.loads(_settings.get("manual_kits") or "{}"))
    except Exception:
        log.exception("manual kits load failed")


def _save_kits():
    set_setting("manual_kits", json.dumps(buffs.MANUAL_KITS, ensure_ascii=False))


_KIT_HELP = (
    "إضافة بيانات شخصية جديدة يدوي (تُستخدم فقط لين يتحدث المصدر، وبعدها يعتمد على المصدر تلقائي):\n\n"
    "/kitadd اسم_الشخصية الخانة النص\n"
    "الخانات: p1 p2 p3 = الباسفات، s = السكل، b = البرست، c1..c6 = الكونستليشن\n"
    "الاسم بالإنجليزي مثل ما يظهر في البوت، والنص انسخه من اللعبة بالإنجليزي.\n"
    "مثال:\n/kitadd Anastasya p1 All party members gain Accolades ... increasing their CRIT DMG by 12%.\n\n"
    "/kitlist [الاسم]  عرض المخزن\n/kitdel الاسم [الخانة]  حذف"
)


async def cmd_kitadd(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd):
        return
    args = ctx.args or []
    idx = next((i for i, a in enumerate(args) if i >= 1 and a.lower() in buffs.KIT_SLOTS), None)
    if idx is None or idx + 1 >= len(args):
        await upd.message.reply_text(_KIT_HELP)
        return
    name, slot, text = " ".join(args[:idx]), args[idx].lower(), " ".join(args[idx + 1:])
    key = buffs.norm_key(name)
    if not key:
        await upd.message.reply_text(_KIT_HELP)
        return
    buffs.MANUAL_KITS.setdefault(key, {})[slot] = text
    await asyncio.to_thread(_save_kits)
    found = await asyncio.to_thread(buffs.extract, text, "x", "p")
    conv = await asyncio.to_thread(buffs.extract_conv, text, "x", "p")
    got = [f"{b['stat']} +{b['val']:g}{'%' if b['pct'] else ''}" for b in found] + [
        f"{b['from']}→{b['stat']} ×{b['ratio']:g}" for b in conv]
    await upd.message.reply_text(
        f"تم: {name} / {slot} ✅\nالبفات اللي فهمتها من النص: " + ("، ".join(got) if got else "ما لقيت بف ستات (عادي لو ما فيه)")
    )


async def cmd_kitlist(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd):
        return
    key = buffs.norm_key(" ".join(ctx.args or []))
    rows = [f"{k}: {', '.join(sorted(v))}" for k, v in buffs.MANUAL_KITS.items() if (not key or k == key) and v]
    await upd.message.reply_text("\n".join(rows) if rows else "ما في بيانات يدوية.")


async def cmd_kitdel(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(upd):
        return
    args = ctx.args or []
    if not args:
        await upd.message.reply_text(_KIT_HELP)
        return
    slot = args[-1].lower() if len(args) > 1 and args[-1].lower() in buffs.KIT_SLOTS else None
    key = buffs.norm_key(" ".join(args[:-1] if slot else args))
    if key not in buffs.MANUAL_KITS:
        await upd.message.reply_text("ما لقيت هذي الشخصية في المخزن.")
        return
    if slot:
        buffs.MANUAL_KITS[key].pop(slot, None)
        if not buffs.MANUAL_KITS[key]:
            buffs.MANUAL_KITS.pop(key, None)
    else:
        buffs.MANUAL_KITS.pop(key, None)
    await asyncio.to_thread(_save_kits)
    await upd.message.reply_text("تم الحذف ✅")


def _guide_restore():
    txt = _settings.get(guide_link.SETTING_KEY)
    if txt and guide_link.restore_from_text(txt):
        log.info("guide snapshot restored: %s chars", guide_link.snapshot_info()["count"])


# أسماء أطقم جديدة يدوية: رقم الهاش -> الاسم الإنجليزي (إذا طلع لك Unknown set 123 في التقييم)
EXTRA_SET_NAMES = {}


def _art_set_id(a):
    """رقم الطقم (مثل 15049): من flat.setId، وإذا مو موجود من اسم أيقونة القطعة UI_RelicIcon_15049_4"""
    f = a.get("flat") or {}
    sid = f.get("setId")
    if sid:
        return str(sid)
    m = re.search(r"RelicIcon_(\d+)_", str(f.get("icon") or ""))
    return m.group(1) if m else None


def _art_set_name(a):
    """يرجع (الاسم أو None, مفتاح الطقم = رقمه). الأولوية: اللي أضفته يدوي > Enka > ثابت > لقطة المصدر بالرقم"""
    f = a.get("flat") or {}
    h = f.get("setNameTextMapHash")
    sid = _art_set_id(a)
    n = buffs.manual_set_name(sid) if sid else None
    if not n and h is not None:
        n = (_store["loc"] or {}).get(str(h))
    if not n and h is not None:
        n = EXTRA_SET_NAMES.get(str(h))
    if not n and sid:
        n = EXTRA_SET_NAMES.get(sid) or buffs.id_name("artifacts", sid)
    return n, (sid or h)


def sets_need_ids(arts):
    return any(not n and k is not None for n, k in map(_art_set_name, arts))


def equipped_sets(arts):
    out = {}
    for a in arts:
        n, h = _art_set_name(a)
        if not n and h is not None:
            # اسم الطقم ما انعرف لا من Enka ولا من لقطة المصدر ولا يدوي: نعده باسم مؤقت (برقمه) عشان ما يضيع
            n = f"Unknown set {h}"
        if n:
            out[n] = out.get(n, 0) + 1
    return out


_BAR_COL = {"ok": (130, 235, 150), "over": (255, 214, 120), "near": (255, 190, 90), "low": (255, 120, 110)}


_SRC_COLORS = [(90, 170, 255), (255, 150, 90), (255, 120, 190), (185, 140, 255),
               (80, 225, 225), (255, 235, 120), (150, 200, 255), (255, 175, 150)]


def render_build_rating(rows, overall, name_latin, level, cons, element, source_note):
    """بطاقة تقييم البلد: شريط لكل ستات. الستات العادية بلونها، وكل مصدر بف (سلاح/طقم/بسيف...) بلون مختلف"""
    from PIL import Image, ImageDraw

    # تجميع البفات لكل صف حسب المصدر + لون ثابت لكل مصدر عبر الصورة كلها
    colors, legend = {}, []
    aggs = []
    for r in rows:
        agg = {}
        for sx in r.get("srcs") or []:
            e = agg.setdefault(sx["src"], {"amt": 0.0, "alt": 0.0, "alt_label": "", "stacks": 1})
            e["amt"] += sx["amt"]
            e["alt"] += sx.get("alt") or 0
            e["alt_label"] = sx.get("alt_label") or e["alt_label"]
            e["stacks"] = max(e["stacks"], sx.get("stacks") or 1)
            if sx["src"] not in colors:
                colors[sx["src"]] = _SRC_COLORS[len(colors) % len(_SRC_COLORS)]
                legend.append(sx["src"])
        aggs.append(agg)

    W, ROW, TOP = 1100, 104, 190
    LEG = 34 * len(legend) + (14 if legend else 0)
    H = TOP + ROW * len(rows) + 200 + LEG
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
    for r, agg in zip(rows, aggs):
        col = _BAR_COL[r["status"]]
        d.rounded_rectangle((40, y, W - 40, y + ROW - 10), radius=22, fill=(255, 255, 255, 26),
                            outline=(255, 255, 255, 40), width=2)
        lab = guide_link.STAT_LABEL.get(r["stat"], r["stat"])
        lf = _gfont(32, "bold")
        d.text((70, y + 30), lab, font=lf, fill=WHITE, anchor="lm")
        fm = lambda v: guide_link.fmt(r["stat"], v)  # noqa: E731
        if agg:
            # السطر: ستات البروفايل بلون عادي، وكل بف بلون مصدره (والرقم بين قوسين = لو DPS)
            parts = [(fm(r["panel"]), (225, 220, 250))]
            for sname, e in agg.items():
                if e["amt"] <= 0 and e["alt"]:  # بف مشروط بالدور: ما ينحسب، نعرضه بس
                    parts.append((f"({fm(e['alt'])} {e['alt_label']})", colors[sname]))
                    continue
                txt = "+" + fm(e["amt"])
                if e["stacks"] > 1:
                    txt += f" (x{e['stacks']})"
                if e["alt"]:
                    txt += f" ({fm(e['alt'])} {e['alt_label']})"
                parts.append((txt, colors[sname]))
            x0 = int(70 + d.textlength(lab, font=lf) + 20)
            avail = (W - 70 - 215 - d.textlength("target 0000.0% - 0000.0%", font=_gfont(24, "semi"))) - x0
            size = 24
            while size > 14 and sum(d.textlength(p[0] + "  ", font=_gfont(size, "semi")) for p in parts) > avail:
                size -= 2
            f = _gfont(size, "semi")
            x = x0
            for txt, c in parts:
                d.text((x, y + 32), txt, font=f, fill=c, anchor="lm")
                x += d.textlength(txt + "  ", font=f)
        tgt = guide_link.fmt(r["stat"], r["lo"]) + ("+" if not r["hi"] else "")
        if r["hi"]:
            tgt = f"{guide_link.fmt(r['stat'], r['lo'])} - {guide_link.fmt(r['stat'], r['hi'])}"
        d.text((W - 70, y + 30), f"{guide_link.fmt(r['stat'], r['actual'])}", font=_gfont(36, "bold"), fill=col, anchor="rm")
        d.text((W - 70 - 200, y + 30), f"target {tgt}", font=_gfont(24, "semi"), fill=LILAC, anchor="rm")
        bx0, bx1, by = 70, W - 70, y + 62
        tw = bx1 - bx0
        d.rounded_rectangle((bx0, by, bx1, by + 16), radius=8, fill=(255, 255, 255, 36))
        if r["lo"]:
            scale = tw / r["lo"]
            segs, cum = [(r["panel"], col)], 0.0
            for sname, e in agg.items():
                segs.append((e["amt"], colors[sname]))
            bar = Image.new("RGBA", (tw, 16), (0, 0, 0, 0))
            bd = ImageDraw.Draw(bar)
            for amt, c in segs:
                x1 = min(cum + amt, r["lo"])
                if x1 > cum:
                    bd.rectangle((int(cum * scale), 0, int(x1 * scale), 16), fill=c + (255,))
                cum = x1
            fw = int(min(cum, r["lo"]) * scale)
            if fw > 16:
                mask = Image.new("L", (tw, 16), 0)
                ImageDraw.Draw(mask).rounded_rectangle((0, 0, fw, 15), radius=8, fill=255)
                im.paste(bar.convert("RGB"), (bx0, by), mask)
        y += ROW
    # مفتاح الألوان
    if legend:
        lg = _gfont(22, "semi")
        for sname in legend:
            d.rounded_rectangle((60, y + 8, 80, y + 28), radius=5, fill=colors[sname] + (255,))
            stk = max((a[sname]["stacks"] for a in aggs if sname in a), default=1)
            d.text((92, y + 18), sname + (f"  (x{stk} stacks)" if stk > 1 else ""), font=lg, fill=LILAC, anchor="lm")
            y += 34
        y += 14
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
                out.append((ic, f"طقم ({names}) معروف عندي وبفاته انحسبت، بس مو ضمن الأطقم المذكورة لهالشخصية في دليل ساندروني."))
        elif kind == "main":
            L = guide_link.CAT_LABEL
            want = " / ".join(en(L.get(w, w)) for w in info["want"])
            have = en(L.get(info["have"], info["have"]))
            if lvl == "ok":
                out.append((ic, f"{en(info['slot'])}: الستات الرئيسي {have} مناسب."))
            else:
                out.append((ic, f"{en(info['slot'])}: الستات الرئيسي {have} والموصى به {want}."))
    return out


def _guide_buff_notes(rows):
    """سطور البفات المحسوبة (عشان تتأكد منها بنفسك)"""
    out = []
    for r in rows:
        for s in r["srcs"]:
            amt = guide_link.fmt(r["stat"], s["amt"])
            lab = en(guide_link.STAT_LABEL.get(r["stat"], r["stat"]))
            if s["amt"] <= 0 and s.get("alt"):
                out.append(
                    f"• {en(guide_link.fmt(r['stat'], s['alt']))} {lab} من {en(s['src'])} "
                    f"لو كانت {en(s.get('alt_label') or 'DPS')} فقط (غير محسوب: سبورت وانختمت = يتقسم على التيم)"
                )
                continue
            tail = " (يتراكم، حسبته مرة وحدة)" if s["stack"] else ""
            if s.get("uncertain"):
                tail = " ⚠️ يتراكم وما عرفت حده الأقصى، حسبته مرة وحدة"
            if s.get("stacks", 1) > 1:
                tail = f" (محسوب على {en(str(s['stacks']))} ستاك، كل ستاك {en(guide_link.fmt(r['stat'], s['amt'] / s['stacks']))})"
                if s.get("pool"):
                    tail += " — أعضاء الفريق يتقاسمونه، وزعتهم على الأنسب لك"
            if s.get("alt"):
                tail += f" ({en(guide_link.fmt(r['stat'], s['alt']))} لو كانت {en(s.get('alt_label') or 'DPS')})"
            out.append(f"• +{en(amt)} {lab} من {en(s['src'])}{tail}")
    return out


class RatingStageError(Exception):
    """مرحلة من تقييم البلد وقفت/تأخرت (نعرف أي مرحلة بالضبط)"""

    def __init__(self, stage):
        super().__init__(stage)
        self.stage = stage


async def _stage(name, coro, timeout):
    t0 = time.time()
    try:
        res = await asyncio.wait_for(coro, timeout)
        log.info("rating stage %s ok in %.1fs", name, time.time() - t0)
        return res
    except asyncio.TimeoutError:
        log.error("rating stage %s TIMED OUT after %ss", name, timeout)
        raise RatingStageError(name)


_CONV_STAT_FP = {"HP": ("2000", 1), "ATK": ("2001", 1), "DEF": ("2002", 1), "EM": ("28", 1), "ER": ("23", 0.01)}


def _inject_into_fp(fp, items):
    """احتياط: إذا guide_link ما حسب البف المسطّح، نضيفه على الستات نفسها"""
    fp2 = dict(fp)
    for b in items:
        k = _CONV_STAT_FP.get(b["stat"])
        if k:
            fp2[k[0]] = fp2.get(k[0], 0) + b["val"] * k[1]
    return fp2


async def guide_rating_flow(q, ctx, parts):
    """g:{aid}:{uid}::{owner} → تقييم بلد الشخصية: ستات البروفايل + البفات مقابل الستات المطلوبة (من ساندروني)"""
    aid, uid = parts[1], parts[2]
    chat_id = q.message.chat_id
    await q.answer("⏳ جاري تقييم البلد...")
    # تحديث المخزن ممكن يتأخر (يقفله التحديث الدوري)، فنكمل بالقديم إذا موجود
    try:
        await _stage("load_store", load_store(), 25)
    except RatingStageError:
        if _store["chars"] is None:
            raise
    # ساندروني: إذا تأخر نكمل على النسخة المحفوظة
    try:
        ok, msg = await _stage("guide_ensure", guide_ensure(), 30)
    except RatingStageError:
        ok, msg = False, "guide refresh timeout"
    snap = guide_link.snapshot_info()
    if not snap["count"]:
        log.warning("guide link unavailable: %s", msg)
        await ctx.bot.send_message(chat_id, "ربط بوت ساندروني ما اشتغل الحين، جرب بعد شوي.")
        return
    if not ok:
        log.warning("guide refresh failed, using cached copy: %s", msg)
    data = await _stage("enka", fetch_player(uid), 30)
    avatar = next((a for a in (data.get("avatarInfoList") or []) if str(a.get("avatarId")) == str(aid)), None)
    if not avatar:
        await ctx.bot.send_message(chat_id, "ما لقيت بيانات الشخصية. اكتب حسابي من جديد.")
        return
    name = char_name(aid)
    char = guide_char(aid, avatar)
    targets = guide_link.parse_targets(char) if char else []
    if not targets and traveler_element(aid, avatar) and chat_id in ADMIN_IDS:
        await ctx.bot.send_message(
            chat_id, "مدخلات الترافلر اللي وصلتني من ساندروني:\n" + ("\n".join(guide_link.traveler_names()[:20]) or "ولا واحد"))
    if not targets:
        await ctx.bot.send_message(
            chat_id,
            f"ما عندي ستات مطلوبة لـ{name} في بوت ساندروني للحين.\n"
            "تأكد إن الشخصية مضافة في ساندروني وفيها ستات مطلوبة.",
        )
        return
    fp = avatar.get("fightPropMap") or {}
    cons = len(avatar.get("talentIdList") or [])
    weapon, arts = split_equipment(avatar)
    # أسماء أطقم/أسلحة جديدة ما هي في loc.json: نحمّل فهرس الأرقام من genshin-db (مرة كل 24 ساعة)
    try:
        if sets_need_ids(arts) or (weapon and weapon_name(weapon).startswith("Weapon ")):
            await _stage("snapshot", snapshot_refresh(), 90)  # لقطة المصدر كاملة (مرة كل 15 دقيقة كحد أقصى)
    except Exception:
        log.exception("snapshot refresh failed; continuing")
    sets = equipped_sets(arts)

    # ---- البفات: مهارات الشخصية + السلاح (حسب الرفاين) + الطقم 4 قطع ----
    wname = weapon_name(weapon) if weapon else ""
    unk_weapon = bool(wname) and wname.startswith("Weapon ")
    if unk_weapon:
        wname = ""
    aff = list((((weapon or {}).get("weapon") or {}).get("affixMap") or {}).values())
    refine = (aff[0] + 1) if aff else 1
    try:
        # fp مهم: فيه ستات الشخصية الفعلية عشان تنحسب البفات التحويلية (HP→ATK، EM→ATK ...)
        found, missing = await _stage(
            "buffs",
            asyncio.to_thread(buffs.collect, data_name_of(aid, avatar), cons, wname, refine, sets, fp),
            50,
        )
    except RatingStageError:
        log.error("buffs stage timed out; continuing without buffs")
        found, missing = [], ["كل البفات (تأخر السحب من genshin-db)"]
    except Exception:
        log.exception("buffs collect failed")
        found, missing = [], ["كل البفات"]

    # ---- سجل الناقص (يظهر للأدمن بأزرار الإضافة اليدوية) ----
    new_missing = []
    for n_, c_ in sets.items():
        if n_.startswith("Unknown set "):
            if missing_note("set", n_.replace("Unknown set ", ""), n_):
                new_missing.append(("set", n_.replace("Unknown set ", "رقم ")))
        elif c_ >= 4 and f"طقم {n_}" in missing:
            if missing_note("set", buffs.norm_key(n_), n_):
                new_missing.append(("set", n_))
    if weapon and unk_weapon:
        wid_ = str(weapon.get("itemId"))
        if missing_note("weapon", wid_, f"Weapon {wid_}"):
            new_missing.append(("weapon", f"رقم {wid_}"))
    elif wname and f"السلاح {wname}" in missing:
        if missing_note("weapon", buffs.norm_key(wname), wname):
            new_missing.append(("weapon", wname))
    char_missing = any(m_.startswith("مهارات الشخصية") for m_ in missing)
    if char_missing:
        cn_ = data_name_of(aid, avatar) or name
        if missing_note("char", buffs.norm_key(cn_), cn_):
            new_missing.append(("char", cn_))
    for b_ in found:
        if b_.get("uncertain"):
            if missing_note("stack", f"{buffs.norm_key(b_['src'])}|{b_['stat']}", f"{b_['src']} ({b_['stat']})"):
                new_missing.append(("stack", f"{b_['src']} ({b_['stat']})"))
    if new_missing:
        await _persist("missing_log", _missing)
        asyncio.create_task(notify_admins_missing(new_missing))
    uid_req = q.from_user.id
    fix_markup = None
    if uid_req in ADMIN_IDS and (char_missing or any(
            (n_.startswith("Unknown set ") or (c_ >= 4 and f"طقم {n_}" in missing)) for n_, c_ in sets.items()
    ) or unk_weapon or (wname and f"السلاح {wname}" in missing) or any(b_.get("uncertain") for b_ in found)):
        rows_ = []
        if weapon and unk_weapon:
            rows_.append(_weapon_links(wid=weapon.get("itemId")))
        elif wname and f"السلاح {wname}" in missing:
            rows_.append(_weapon_links(wname))
        rows_.append([InlineKeyboardButton("➕ أضف الناقص يدوي", callback_data=f"dt:miss:0:{uid_req}")])
        fix_markup = InlineKeyboardMarkup(rows_)

    if char_missing:
        await ctx.bot.send_message(
            chat_id,
            f"⏳ {name} شخصية جديدة، وبياناتها (الباسفات والكونستليشن والمهارات) لسه ما تحدثت في المصدر، "
            "فما أقدر أحسب بلدها بشكل صحيح الحين.\n"
            "استنى لين يتحدث المصدر، أو (للأدمن) أضفها يدوي بالزر تحت.",
            reply_markup=fix_markup,
        )
        return

    rows, overall = guide_link.evaluate_stats(fp, targets, found)
    # تأكد إن guide_link فعلا حسب بفات التحويل (مسطّحة)، وإلا نضيفها على الستات مباشرة
    conv_items = [b for b in found if "\u2192" in str(b.get("src", ""))]
    applied = {sx.get("src") for r in rows for sx in (r.get("srcs") or [])}
    row_stats = {r["stat"] for r in rows}
    unapplied = [b for b in conv_items if b["stat"] in row_stats and b["src"] not in applied]
    manual_notes = []
    if unapplied:
        log.warning("guide_link ignored %s conversion buffs, injecting into fp", len(unapplied))
        fp_adj = _inject_into_fp(fp, unapplied)
        rest = [b for b in found if b not in unapplied]
        rows, overall = guide_link.evaluate_stats(fp_adj, targets, rest)
        for b in unapplied:
            lab = en({"HP": "HP", "ATK": "ATK", "DEF": "DEF", "EM": "Elemental Mastery",
                      "ER": "Energy Recharge"}.get(b["stat"], b["stat"]))
            val = f"{b['val']:g}"
            manual_notes.append(f"• +{en(val)} {lab} من {en(b['src'])} ({en(b.get('text', ''))})")
    element = traveler_element(aid, avatar) or ((_store["chars"] or {}).get(str(aid)) or {}).get("Element")
    if element in (None, "None"):
        element = None
    lvl = (avatar.get("propMap") or {}).get("4001", {}).get("val", "?")
    img = await _stage(
        "render",
        asyncio.to_thread(
            render_build_rating, rows, overall, name if name.isascii() else "", lvl, cons, element,
            "Profile stats + weapon / set / passive buffs + conversions vs guide targets",
        ),
        45,
    )
    g = guide_link.grade_rows(rows, overall)
    try:
        await board_note(aid, uid, (data.get("playerInfo") or {}).get("nickname"), overall, g, rows)
    except Exception:
        log.exception("board note failed")
    await ctx.bot.send_photo(chat_id, photo=img, caption=f"🎯 تقييم بلد {name}: {g} ({overall:.0f}%)")

    notes = _guide_stat_notes(rows)
    if char.get("published"):  # الأسلحة والقطع نستخدمها بس إذا الدليل منشور (مكتمل)
        mains = {}
        for a in arts:
            f = a.get("flat") or {}
            if f.get("equipType"):
                mains[f["equipType"]] = (f.get("reliquaryMainstat") or {}).get("mainPropId", "")
        known_sets = {n: c for n, c in sets.items() if not n.startswith("Unknown set")}
        checks = guide_link.check_gear(char, wname, known_sets, mains)
        notes += _guide_gear_notes(checks)
    text = f"ملاحظات على بلد {name}:\n\n" + "\n\n".join(f"{ic} {t}" for ic, t in notes)
    bl = _guide_buff_notes(rows) + manual_notes
    if bl:
        text += "\n\n🔼 البفات المحسوبة مع ستات البروفايل:\n" + "\n".join(bl)
    if sets:
        text += "\n\n🧩 الأطقم: " + "، ".join(f"{en(n)} ×{c}" for n, c in sets.items())
    pending = []
    if unk_weapon:
        pending.append("السلاح (جديد ولسه ما تحدث اسمه في المصدر)")
    pending += [f"طقم رقم {n.replace('Unknown set ', '')} (اسمه وبفاته مو في المصدر للحين)" for n in sets if n.startswith("Unknown set")]
    if pending:
        text += "\n\n⏳ لسه ما تحدثت في المصدر، فما انحسبت بفاتها وما انفحصت: " + "، ".join(en(m) for m in pending)
    if missing:
        text += "\n\n⏳ ما لقيت بفاتها في المصدر (جديدة، أو تعذر الاتصال): " + "، ".join(en(m) for m in missing)
    text += (
        "\n\nالبفات تفترض إن كل الشروط شغالة (الدايمة والشرطية)، لأن البروفايل ما يحسبها لين تستخدم الشخصية. "
        "الدرجة تعتمد على قرب ستاتك من المطلوب، والأسلحة والقطع ملاحظات فقط."
    )
    ct_ = getattr(q.message.chat, "type", "")
    ex_rows, cur = [], []
    next_g = _NEXT_GRADE.get(g, (None,))[0]  # C→B، B→A، A→S، وإذا S ما يطلع الزر
    for act_, feat_, lab_ in (("need", "need", "🎯 وش ينقصني"), ("why", "why", f"❓ ليش مو {next_g}؟"),
                              ("gear", "gearwarn", "🔧 القطع"), ("top", "board", "🏆 المتصدرين")):
        if act_ == "why" and not next_g:
            continue
        if beta_ok(feat_, uid_req, ct_):
            cur.append(InlineKeyboardButton(lab_, callback_data=f"bx:{aid}:{uid}:{act_}:{uid_req}"))
            if len(cur) == 2:
                ex_rows.append(cur)
                cur = []
    if cur:
        ex_rows.append(cur)
    if fix_markup:
        ex_rows += list(fix_markup.inline_keyboard)
    await ctx.bot.send_message(chat_id, text, reply_markup=InlineKeyboardMarkup(ex_rows) if ex_rows else None)


async def cmd_syncguide(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/syncguide = سحب بيانات ساندروني الحين (للأدمن)"""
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
                "pn": 3, "ed": 4, "eda": 4, "elm": 4, "bgc": 4, "g": 5, "rtc": 2, "dt": 4, "bt": 4, "bw": 5, "bc": 5, "bx": 5, "nc": 3, "ncs": 3, "img": 4, "imgl": 2, "bk": 3}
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
        cid = q.message.chat_id
        wait = None
        try:
            wait = await ctx.bot.send_message(cid, "⏳ جاري تقييم البلد... (أقصى انتظار دقيقتين)")
        except Exception:
            pass
        try:
            await asyncio.wait_for(guide_rating_flow(q, ctx, parts), 120)
        except asyncio.TimeoutError:
            log.error("guide rating: overall timeout")
            await err_note("rating", parts[2], parts[1], "overall timeout")
            await ctx.bot.send_message(cid, "التقييم تأخر أكثر من اللازم وانلغى. جرب مرة ثانية بعد شوي.")
        except RatingStageError as e:
            names = {"load_store": "تحميل بيانات الأسماء", "guide_ensure": "بيانات ساندروني", "enka": "Enka",
                     "buffs": "سحب البفات", "render": "رسم الصورة"}
            await err_note("rating", parts[2], parts[1], f"stage {e.stage}")
            await ctx.bot.send_message(cid, f"وقف التقييم عند مرحلة: {names.get(e.stage, e.stage)}. جرب بعد شوي.")
        except EnkaError as e:
            await ctx.bot.send_message(cid, e.arabic())
        except Exception as e:
            # ملاحظة: q.answer انستدعت من قبل داخل الدالة، فما نعيدها (كانت تفشل بصمت وما توصل رسالة)
            log.exception("guide rating failed")
            await err_note("rating", parts[2], parts[1], f"{type(e).__name__}: {e}")
            msg = "صار خطأ في تقييم البلد، جرب مرة ثانية."
            if q.from_user.id in ADMIN_IDS:  # للأدمن: تفاصيل الخطأ عشان نعرف السبب بدون اللوج
                tb = "\n".join(traceback.format_exc().splitlines()[-8:])
                msg += f"\n\n🛠 {type(e).__name__}: {str(e)[:300]}\n{tb[-1200:]}"
            await ctx.bot.send_message(cid, msg)
        finally:
            if wait:
                try:
                    await wait.delete()
                except Exception:
                    pass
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

    # ---- 🧪 التجربة ----
    if kind == "bt":
        if q.from_user.id not in ADMIN_IDS:
            await q.answer("للأدمن فقط.", show_alert=True)
            return
        await q.answer()
        await beta_button(q, ctx, parts)
        return
    if kind in ("bw", "bc"):
        feat = "whatif" if kind == "bw" else "compare"
        ct = getattr(q.message.chat, "type", "")
        if not (guide_link.enabled() and rating_allowed(q.from_user.id, ct) and beta_ok(feat, q.from_user.id, ct)):
            await q.answer("هذي الميزة مو متاحة الحين.", show_alert=True)
            return
        try:
            if kind == "bc":
                await beta_compare_start(q, ctx, parts)
            else:
                await asyncio.wait_for(beta_whatif(q, ctx, parts), 100)
        except BetaErr as e:
            await ctx.bot.send_message(q.message.chat_id, str(e))
        except asyncio.TimeoutError:
            await err_note(kind, parts[2], parts[1], "timeout")
            await ctx.bot.send_message(q.message.chat_id, "تأخر الحساب وانلغى، جرب بعد شوي.")
        except EnkaError as e:
            await ctx.bot.send_message(q.message.chat_id, e.arabic())
        except Exception as e:
            log.exception("beta button failed")
            await err_note(kind, parts[2], parts[1], f"{type(e).__name__}: {e}")
            await ctx.bot.send_message(q.message.chat_id, "صار خطأ، جرب مرة ثانية.")
        return

    if kind == "bx":
        feat = _BX.get(parts[3], "")
        ct = getattr(q.message.chat, "type", "")
        if not (feat and guide_link.enabled() and rating_allowed(q.from_user.id, ct) and beta_ok(feat, q.from_user.id, ct)):
            await q.answer("هذي الميزة مو متاحة الحين.", show_alert=True)
            return
        try:
            await asyncio.wait_for(beta_extra(q, ctx, parts), 100)
        except BetaErr as e:
            await ctx.bot.send_message(q.message.chat_id, str(e))
        except asyncio.TimeoutError:
            await err_note(kind, parts[1], parts[1], "timeout")
            await ctx.bot.send_message(q.message.chat_id, "تأخر الحساب وانلغى، جرب بعد شوي.")
        except EnkaError as e:
            await ctx.bot.send_message(q.message.chat_id, e.arabic())
        except Exception as e:
            log.exception("beta extra failed")
            await err_note(kind, parts[1], parts[2], f"{type(e).__name__}: {e}")
            await ctx.bot.send_message(q.message.chat_id, "صار خطأ، جرب مرة ثانية.")
        return

    # ---- إضافة نيم كارد ناقص (للأدمن) ----
    if kind == "bk":
        if q.from_user.id not in ADMIN_IDS:
            await q.answer("للأدمن فقط.", show_alert=True)
            return
        if parts[1] == "now":
            await q.answer("⏳ أجهز النسخة...")
            if not await send_backup(ctx.bot):
                await ctx.bot.send_message(q.message.chat_id, "ما قدرت أرسل النسخة، جرب مرة ثانية.")
        else:
            await q.answer()
            ctx.user_data["flow"] = {"step": "restore_db"}
            await ctx.bot.send_message(q.message.chat_id, "♻️ أرسل ملف النسخة full_backup...json.gz" + CANCEL_HINT)
        return
    if kind in ("img", "imgl"):
        if q.from_user.id not in ADMIN_IDS:
            await q.answer("للأدمن فقط.", show_alert=True)
            return
        await q.answer()
        if kind == "imgl":
            await show_missing_images(ctx.bot, q.message.chat_id, q.from_user.id)
            return
        ik, key = parts[1], parts[2]
        if ik not in _IMG_KINDS or not _IMG_KEY_RE.match(key):
            return
        ctx.user_data["flow"] = ({"step": "nc_img", "nid": key} if ik == "nc"
                                 else {"step": "img_up", "kind": ik, "key": key})
        icon = (_missing_images().get(f"{ik}:{key}") or {}).get("icon") or (key if ik == "art" else "")
        await ctx.bot.send_message(
            q.message.chat_id,
            f"🖼 {_IMG_KINDS[ik]} {key}\nافتح الرابط، نزّل الصورة وأرسلها لي هنا (أو أرسل رابطها)." + CANCEL_HINT,
            reply_markup=_image_markup(ik, key, icon, q.from_user.id))
        return
    if kind == "ncs":
        if q.from_user.id not in ADMIN_IDS or not parts[1].isdigit():
            await q.answer("للأدمن فقط.", show_alert=True)
            return
        await q.answer("⏳ جاري الحفظ...")
        await namecard_autosave(q, ctx, parts[1])
        return
    if kind == "nc":
        if q.from_user.id not in ADMIN_IDS or not parts[1].isdigit():
            await q.answer("للأدمن فقط.", show_alert=True)
            return
        await q.answer()
        ctx.user_data["flow"] = {"step": "nc_img", "nid": parts[1]}
        await ctx.bot.send_message(
            q.message.chat_id, f"🖼 أرسل صورة النيم كارد رقم {parts[1]} (يفضل كملف)." + CANCEL_HINT)
        return

    # ---- أزرار البيانات اليدوية (للأدمن) ----
    if kind == "dt":
        if q.from_user.id not in ADMIN_IDS:
            await q.answer("للأدمن فقط.", show_alert=True)
            return
        await q.answer()
        await data_button(q, ctx, parts)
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
                    if guide_link.enabled() and rating_allowed(
                        q.from_user.id, getattr(q.message.chat, "type", "")
                    ):
                        rows_.append([InlineKeyboardButton(
                            "🎯 تقييم البلد",
                            callback_data=f"g:{aid}:{uid}::{q.from_user.id}",
                        )])
                        _ct = getattr(q.message.chat, "type", "")
                        _b = []
                        if beta_ok("compare", q.from_user.id, _ct):
                            _b.append(InlineKeyboardButton("⚖️ مقارنة", callback_data=f"bc:{aid}:{uid}:0:{q.from_user.id}"))
                        if beta_ok("whatif", q.from_user.id, _ct):
                            _b.append(InlineKeyboardButton("🔮 ماذا لو", callback_data=f"bw:{aid}:{uid}:0:{q.from_user.id}"))
                        if _b:
                            rows_.append(_b)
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
    "🧩 اللوحة: /start (أول ما تفتح البوت تطلع لك أزرار) أو اكتب  لوحة\n"
    "📦 البيانات والبفات: فيها الأشياء الناقصة وتضيفها يدوي بالأزرار بدون أوامر.\n"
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
    "يسحب بيانات بوت ساندروني الحين (الستات المطلوبة لتقييم البلد).\n\n"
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
    "Fire": "بايرو",
    "Water": "هايدرو",
    "Wind": "انيمو",
    "Electric": "الكترو",
    "Ice": "كرايو",
    "Rock": "جيو",
    "Grass": "ديندرو",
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
            [InlineKeyboardButton(f"📦 البيانات والبفات  (⚠️ {len(_missing)})", callback_data=f"dt:home:0:{owner}")],
            [InlineKeyboardButton("🧪 تجربة (إضافات جديدة)", callback_data=f"bt:home:0:{owner}")],
            [InlineKeyboardButton(f"🖼 الصور الناقصة ({len(_missing_images())})", callback_data=f"imgl:{owner}")],
            [InlineKeyboardButton("💾 نسخة الحين", callback_data=f"bk:now:{owner}"),
             InlineKeyboardButton("♻️ استرجاع", callback_data=f"bk:res:{owner}")],
            [InlineKeyboardButton("👥 الجروبات", callback_data="gp:list")],
        ]
    )


RATING_NOTES = {
    "off": "🎯 تقييم البلد انطفى ❌\nالزر ما يطلع لأحد.",
    "test": "🎯 تقييم البلد صار تجريبي 🧪\nالزر يطلع لك أنت بس، وفي الخاص فقط، عشان تختبره.",
    "on": "🎯 تقييم البلد صار شغال للكل ✅\nالزر يطلع تحت صورة أي بيلد.",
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
    """/rating = تبديل وضع تقييم البلد (للأدمن)"""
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
        "• لتعديل شخصية: اضغط ⚙️ تعديل تحت صورة البيلد، أو من هنا.\n"
        "• 📦 البيانات والبفات: الأشياء الناقصة (أطقم/أسلحة/شخصيات جديدة) وإضافتها يدوي بالأزرار.\n"
        "• للبروفايل الشخصي اكتب: حسابي",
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


# ----------------------------------------------------------------------
# نسخة احتياطية كاملة كل 12 ساعة + استرجاعها
# ----------------------------------------------------------------------
BACKUP_HOURS = 12
_DB_KEYS = {"bindings": ("user_id",), "accounts": ("user_id", "uid"), "custom_chars": ("avatar_id",),
            "replies": ("word",), "seen_chars": ("avatar_id",), "bot_groups": ("chat_id",), "bot_settings": ("k",)}


def _backup_skip(k):
    """أشياء يرجع البوت يحمّلها لحاله، أو خاصة بالنسخ نفسه"""
    return k.startswith("backup_") or k in ("gamedata_snapshot", guide_link.SETTING_KEY)


def build_backup():
    """يرجع (محتوى الملف المضغوط، عدد الصفوف، الحجم قبل الضغط)"""
    tables, conn = {}, _connect()
    try:
        for t in _DB_TABLES:
            cur = conn.cursor()
            cur.execute(f"SELECT * FROM {t}")
            cols = [c[0] for c in cur.description]
            rows = [list(r) for r in cur.fetchall()]
            if t == "bot_settings":
                rows = [r for r in rows if not _backup_skip(r[0])]
            rows = [[{"b64": base64.b64encode(bytes(v)).decode("ascii")}
                     if isinstance(v, (bytes, memoryview)) else v for v in r] for r in rows]
            tables[t] = {"cols": cols, "rows": rows}
    finally:
        conn.close()
    raw = json.dumps({"full_backup": 1, "ts": int(time.time()), "tables": tables}, ensure_ascii=False).encode("utf-8")
    return gzip.compress(raw), sum(len(t["rows"]) for t in tables.values()), len(raw)


async def send_backup(bot):
    data, count, size = await asyncio.to_thread(build_backup)
    name = time.strftime("full_backup_%Y-%m-%d_%H-%M.json.gz", time.gmtime(time.time() + 3 * 3600))
    sent_any = False
    for admin in ADMIN_IDS:
        try:
            old = json.loads(_settings.get(f"backup_last_{admin}") or "{}")
            # إذا النسخة الجديدة أصغر بكثير، يمكن ضاع شي: ما نمسح القديمة
            shrunk = bool(old) and size < old.get("size", 0) * 0.7
            caption = f"💾 نسخة احتياطية كاملة ({count} سجل)"
            if shrunk:
                caption += "\n⚠️ أصغر بكثير من اللي قبلها، ما مسحت القديمة. احتفظ فيها!"
            if len(data) > 19 * 1024 * 1024:
                caption += "\n⚠️ الملف أكبر من 19 ميجا، البوت ما يقدر يسترجعه. بلغني."
            msg = await bot.send_document(admin, document=io.BytesIO(data), filename=name, caption=caption)
            sent_any = True
            await asyncio.to_thread(set_setting, f"backup_last_{admin}",
                                    json.dumps({"id": msg.message_id, "size": size}))
            if old.get("id") and not shrunk:
                try:  # القديمة تنمسح بعد ما توصل الجديدة بس
                    await bot.delete_message(admin, old["id"])
                except Exception:
                    log.warning("old backup not deleted", exc_info=True)
        except Exception:
            log.exception("backup send failed")
    if sent_any:
        await asyncio.to_thread(set_setting, "backup_ts", str(int(time.time())))
    return sent_any


async def backup_loop(app):
    await asyncio.sleep(60)
    while True:
        try:
            if time.time() - int(_settings.get("backup_ts") or 0) >= BACKUP_HOURS * 3600:
                await send_backup(app.bot)
        except Exception:
            log.exception("backup loop")
        await asyncio.sleep(600)


def restore_backup(raw):
    """يضيف محتوى النسخة للقاعدة (اللي له نفس المفتاح يتحدث، وما ينمسح شي)"""
    data = json.loads(gzip.decompress(raw))
    assert data.get("full_backup") == 1
    n, conn = 0, _connect()
    try:
        cur = conn.cursor()
        for t, keys in _DB_KEYS.items():
            tb = data["tables"].get(t)
            if not tb:
                continue
            cur.execute(f"SELECT * FROM {t} LIMIT 0")
            known = [c[0] for c in cur.description]
            cols = tb["cols"]
            assert all(c in known for c in cols)
            upd = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in keys)
            sql = (f"INSERT INTO {t} ({', '.join(cols)}) VALUES ({', '.join([PH] * len(cols))}) "
                   f"ON CONFLICT ({', '.join(keys)}) " + (f"DO UPDATE SET {upd}" if upd else "DO NOTHING"))
            for r in tb["rows"]:
                cur.execute(sql, [base64.b64decode(v["b64"]) if isinstance(v, dict) else v for v in r])
                n += 1
        if not USE_PG:
            conn.commit()
    finally:
        conn.close()
    return n


def reload_all():
    load_settings()
    load_custom()
    load_replies()
    _grp_cache.clear()
    for cid, en_ in db_all("SELECT chat_id, enabled FROM bot_groups"):
        _grp_cache[str(cid)] = int(en_ or 0)
    _load_kits()
    _load_data()
    _load_beta()
    _cards_cache.clear()


async def restore_upload(upd, ctx):
    m = upd.message
    if not m.document:
        await m.reply_text("أرسل ملف النسخة full_backup...json.gz" + CANCEL_HINT)
        return
    try:
        f = await m.document.get_file()
        n = await asyncio.to_thread(restore_backup, bytes(await f.download_as_bytearray()))
        await asyncio.to_thread(reload_all)
    except Exception:
        log.exception("restore failed")
        await m.reply_text("ما قدرت أسترجع الملف. تأكد إنه ملف full_backup من البوت." + CANCEL_HINT)
        return
    ctx.user_data.pop("flow", None)
    await m.reply_text(f"تم الاسترجاع ✅ ({n} سجل)")


async def post_init(app):
    _BOT[0] = app.bot
    app.bot_data["newchar_task"] = asyncio.create_task(newchar_loop(app))
    _load_kits()
    _load_data()
    _load_beta()
    app.bot_data["gamedata_task"] = asyncio.create_task(gamedata_loop())
    app.bot_data["backup_task"] = asyncio.create_task(backup_loop(app))
    try:
        user_cmds = [BotCommand("start", "القائمة الرئيسية"), BotCommand("myaccount", "حسابي وبيلداتي"),
                     BotCommand("help", "المساعدة")]
        await app.bot.set_my_commands(user_cmds)
        for admin in ADMIN_IDS:
            try:
                await app.bot.set_my_commands(
                    user_cmds + [BotCommand("panel", "🛠 لوحة الأدمن"), BotCommand("syncguide", "مزامنة ساندروني")],
                    scope=BotCommandScopeChat(admin),
                )
            except Exception:
                pass  # الأدمن ما بدأ المحادثة مع البوت بعد
    except Exception:
        log.exception("set_my_commands failed")
    if guide_link.enabled():
        _guide_restore()
        app.bot_data["guide_task"] = asyncio.create_task(guide_ensure(force=True))


# ----------------------------------------------------------------------
# بيانات المصدر (لقطة محلية) + الإضافات اليدوية + سجل "الناقص" + أزرار الأدمن
# ----------------------------------------------------------------------
_missing = {}  # "kind|key" -> {kind, key, name, n, ts}
_SNAP_COOLDOWN = [0.0]
DATA_STEPS = {"d_set_name", "d_set_p4", "d_wp_name", "d_wp_text", "d_kit_name", "d_kit_slot", "d_kit_text", "d_stk_n"}
_MISS_AR = {"set": "طقم", "weapon": "سلاح", "char": "شخصية", "stack": "ستاكات"}
_SLOT_AR = {"p1": "باسف 1", "p2": "باسف 2", "p3": "باسف 3", "s": "السكل", "b": "البرست",
            "c1": "C1", "c2": "C2", "c3": "C3", "c4": "C4", "c5": "C5", "c6": "C6"}


def _mh(k):
    return format(zlib.crc32(str(k).encode("utf-8")) & 0xFFFFFFFF, "x")


def _load_data():
    """يحمّل الإضافات اليدوية + سجل الناقص + لقطة المصدر من القاعدة (عند التشغيل)"""
    for k, target in (("manual_sets", buffs.MANUAL_SET_DB), ("manual_weapons", buffs.MANUAL_WEAPONS),
                      ("stack_overrides", buffs.STACK_OVERRIDES), ("missing_log", _missing)):
        try:
            target.clear()
            target.update(json.loads(_settings.get(k) or "{}"))
        except Exception:
            log.exception("load %s failed", k)
    try:
        txt = _settings.get("gamedata_snapshot")
        if txt and buffs.load_snapshot(json.loads(txt)):
            log.info("gamedata snapshot restored: %s", buffs.snapshot_info())
    except Exception:
        log.exception("snapshot restore failed")


async def _persist(name, obj):
    await asyncio.to_thread(set_setting, name, json.dumps(obj, ensure_ascii=False))


def missing_note(kind, key, name):
    """يسجل شي ناقص/مجهول. يرجع True إذا أول مرة نشوفه"""
    k = f"{kind}|{key}"
    new = k not in _missing
    e = _missing.setdefault(k, {"kind": kind, "key": str(key), "name": name, "n": 0, "ts": time.time()})
    e["n"] = int(e.get("n") or 0) + 1
    if name:
        e["name"] = name
    return new


def missing_clear(kind, *keys):
    hit = False
    for key in keys:
        if key and _missing.pop(f"{kind}|{key}", None) is not None:
            hit = True
    return hit


def _missing_autoclear():
    """بعد تحديث المصدر: نمسح اللي صار موجود فيه"""
    for k, e in list(_missing.items()):
        if e["kind"] == "set" and (buffs.SNAP["sets"].get(e["key"]) or {}).get("p4"):
            _missing.pop(k, None)
        elif e["kind"] == "weapon" and buffs.SNAP["weapons"].get(e["key"]):
            _missing.pop(k, None)


async def snapshot_refresh(force=False):
    """يسحب كل الأطقم/الأسلحة من genshin-db ويخزنها. بدون force: مرة كل 15 دقيقة كحد أقصى"""
    if not force and time.time() - _SNAP_COOLDOWN[0] < 900:
        return False
    _SNAP_COOLDOWN[0] = time.time()
    d = await asyncio.to_thread(buffs.build_snapshot)
    if d:
        old_s, old_w = dict(buffs.SNAP["sets"]), dict(buffs.SNAP["weapons"])
    if d and buffs.load_snapshot(d):
        if old_s:  # أول مرة ما في قديم نقارن معه
            ns = [(v.get("n") or k, bool(v.get("p4"))) for k, v in d["sets"].items() if k not in old_s]
            nw = [n for k, n in (d.get("weapons") or {}).items() if k not in old_w]
            if ns or nw:
                asyncio.create_task(notify_admins_new(ns, nw))
        await _persist("gamedata_snapshot", d)
        _missing_autoclear()
        await _persist("missing_log", _missing)
        log.info("gamedata snapshot refreshed: %s", buffs.snapshot_info())
        return True
    return False


async def gamedata_loop():
    await asyncio.sleep(20)
    while True:
        try:
            if time.time() - buffs.snapshot_info()["ts"] > 20 * 3600:
                await snapshot_refresh(force=True)
        except Exception:
            log.exception("gamedata loop")
        await asyncio.sleep(3600)


def _weapon_links(name="", wid=None):
    """أزرار تفتح صفحة السلاح نفسه عشان تنسخ الباسف"""
    name = str(name or "")
    if name.startswith("رقم "):
        name, wid = "", name[4:]
    elif name.startswith("Weapon "):
        name, wid = "", name[7:]
    if name:
        page = urllib.parse.quote(name.replace(" ", "_"))
        return [InlineKeyboardButton(f"🔗 {name[:40]}", url=f"https://genshin-impact.fandom.com/wiki/{page}")]
    if str(wid or "").isdigit():
        return [InlineKeyboardButton(f"🔗 سلاح {wid}", url=f"https://gi.yatta.moe/en/archive/weapon/{wid}"),
                InlineKeyboardButton("🔗 مصدر ثاني", url=f"https://gensh.honeyhunterworld.com/i_n{wid}/?lang=EN")]
    return []


async def notify_admins_missing(entries):
    bot = _BOT[0]
    if not bot or not entries:
        return
    lines = [f"• {_MISS_AR.get(k, k)}: {n}" for k, n in entries[:12]]
    text = "⚠️ لقيت أشياء ناقصة/مجهولة أثناء تقييم بلد:\n\n" + "\n".join(lines) + "\n\nاضغط الزر وأضفها يدوي (خطوة وحدة، بدون أوامر)."
    for admin in ADMIN_IDS:
        try:
            links = [_weapon_links(n) for k, n in entries[:12] if k == "weapon"]
            await bot.send_message(admin, text, reply_markup=InlineKeyboardMarkup(
                links + [[InlineKeyboardButton("➕ أضفها الحين", callback_data=f"dt:miss:0:{admin}")]]))
        except Exception:
            pass


async def _preview_text(text, label="x"):
    """يرجع ملخص البفات اللي فهمها البوت من النص (عشان الأدمن يتأكد)"""
    found = await asyncio.to_thread(buffs.extract, text, label, "manual")
    conv = await asyncio.to_thread(buffs.extract_conv, text, label, "manual")
    got = []
    for b in found:
        s = f"{b['stat']} +{b['val']:g}{'%' if b['pct'] else ''}"
        if b.get("pool"):
            s += f" (مجمّع {b['pool_n']} أعضاء)"
        elif b["stacks"] > 1:
            s += f" × {b['stacks']} ستاك"
        elif b.get("uncertain"):
            s += " (يتراكم؟ ما عرفت الحد)"
        got.append(s)
    got += [f"{b['from']}→{b['stat']} ×{b['ratio']:g}" for b in conv]
    return "، ".join(got)


def data_markup(owner):
    def b(label, act, arg="0"):
        return InlineKeyboardButton(label, callback_data=f"dt:{act}:{arg}:{owner}")

    return InlineKeyboardMarkup([
        [b(f"⚠️ الناقص والمجهول ({len(_missing)})", "miss")],
        [b("➕ طقم", "new", "set"), b("➕ سلاح", "new", "wp")],
        [b("➕ بفات شخصية (باسف / سكل / كونست)", "new", "kit")],
        [b("📋 اللي أضفته يدوي", "man")],
        [b("🔄 تحديث بيانات المصدر", "upd"), b("🔗 مزامنة ساندروني", "sync")],
        [b("ℹ️ حالة البيانات", "info")],
        [InlineKeyboardButton("🔙 اللوحة", callback_data=f"pn:home:{owner}")],
    ])


DATA_HOME_TEXT = (
    "📦 البيانات والبفات\n\n"
    "• ⚠️ الناقص: كل شي البوت ما عرفه أثناء التقييم (طقم/سلاح/شخصية جديدة، أو بف يتراكم ما قدر يقرا حده). "
    "اضغط على العنصر وأرسل له النص وخلاص.\n"
    "• ➕: إضافة يدوية. تنسخ النص الإنجليزي من اللعبة (أو من الويكي) وتلصقه، والبوت يفهم الأرقام ويعرض لك اللي فهمه.\n"
    "• المصدر يتحدث تلقائي كل يوم، وأول ما يضيف الشي يتشال من الناقص لحاله.\n"
    "• للإلغاء اكتب: الغاء"
)


async def _dt_show(q, ctx, text, markup):
    try:
        await q.message.edit_text(text, reply_markup=markup)
    except Exception:
        await ctx.bot.send_message(q.message.chat_id, text, reply_markup=markup)


def _find_missing(h):
    return next((e for k, e in _missing.items() if _mh(k) == h), None)


def _manual_items():
    out = []
    for k, v in buffs.MANUAL_SET_DB.items():
        out.append(("set", k, f"طقم {v.get('name') or k}"))
    for k, v in buffs.MANUAL_WEAPONS.items():
        out.append(("wp", k, f"سلاح {v.get('name') or k}"))
    for k, v in buffs.MANUAL_KITS.items():
        if v:
            out.append(("kit", k, f"شخصية {k} ({', '.join(sorted(v))})"))
    for k, n in buffs.STACK_OVERRIDES.items():
        out.append(("stk", k, f"ستاكات {k.replace('|', ' ')} = {n}"))
    return out


def _slot_markup(owner):
    keys = list(_SLOT_AR)
    rows = [[InlineKeyboardButton(_SLOT_AR[k], callback_data=f"dt:ks:{k}:{owner}") for k in keys[i:i + 3]]
            for i in range(0, len(keys), 3)]
    return InlineKeyboardMarkup(rows)


async def data_button(q, ctx: ContextTypes.DEFAULT_TYPE, parts):
    """dt:{act}:{arg}:{owner}"""
    act, arg, owner = parts[1], parts[2], q.from_user.id
    chat_id = q.message.chat_id

    def flow(**kw):
        ctx.user_data["flow"] = kw

    if act == "home":
        await _dt_show(q, ctx, DATA_HOME_TEXT, data_markup(owner))
    elif act == "miss":
        if not _missing:
            await _dt_show(q, ctx, "✅ ما في شي ناقص مسجل حاليا.", data_markup(owner))
            return
        rows, lines = [], []
        for k, e in sorted(_missing.items(), key=lambda kv: -kv[1].get("ts", 0))[:30]:
            label = f"{_MISS_AR.get(e['kind'], e['kind'])} {e.get('name') or e['key']}"
            lines.append(f"• {label}  (طلبوه {e.get('n', 1)} مرة)")
            rows.append([InlineKeyboardButton("➕ " + label[:40], callback_data=f"dt:fx:{_mh(k)}:{owner}")])
        rows.append([InlineKeyboardButton("🧹 مسح القائمة", callback_data=f"dt:clr:0:{owner}"),
                     InlineKeyboardButton("🔙", callback_data=f"dt:home:0:{owner}")])
        await _dt_show(q, ctx, "⚠️ الناقص والمجهول:\n\n" + "\n".join(lines) +
                       "\n\nاضغط على العنصر لإضافته. (الأطقم والأسلحة اللي يضيفها المصدر تنشال لحالها)",
                       InlineKeyboardMarkup(rows))
    elif act == "clr":
        _missing.clear()
        await _persist("missing_log", _missing)
        await _dt_show(q, ctx, "🧹 انمسحت القائمة.", data_markup(owner))
    elif act == "fx":
        e = _find_missing(arg)
        if not e:
            await ctx.bot.send_message(chat_id, "هذا العنصر انحل أو انمسح.")
            return
        name = e.get("name") or ""
        known = bool(name) and not name.startswith("Unknown set") and not name.startswith("Weapon ")
        if e["kind"] == "set":
            sid = e["key"] if e["key"].isdigit() else None
            if known:
                flow(step="d_set_p4", name=name, id=sid)
                await ctx.bot.send_message(chat_id, f"➕ طقم {name}\n\nالصق نص تأثير الـ 4 قطع بالإنجليزي كما في اللعبة." + CANCEL_HINT)
            else:
                flow(step="d_set_name", id=sid)
                await ctx.bot.send_message(chat_id, f"➕ طقم رقم {e['key']} (اسمه ما وصل)\n\nأرسل اسمه بالإنجليزي (إذا ما تعرفه اكتب أي اسم تتعرف عليه)." + CANCEL_HINT)
        elif e["kind"] == "weapon":
            wid = e["key"] if e["key"].isdigit() else None
            row = _weapon_links(name if known else "", wid)
            links = InlineKeyboardMarkup([row]) if row else None
            if known:
                flow(step="d_wp_text", name=name, id=wid)
                await ctx.bot.send_message(chat_id, f"➕ سلاح {name}\n\nالصق نص الباسف بالإنجليزي (عند الريفاين اللي تبيه، R5 أحسن)." + CANCEL_HINT, reply_markup=links)
            else:
                flow(step="d_wp_name", id=wid)
                await ctx.bot.send_message(chat_id, f"➕ سلاح رقم {e['key']}\n\nأرسل اسمه بالإنجليزي." + CANCEL_HINT, reply_markup=links)
        elif e["kind"] == "char":
            flow(step="d_kit_slot", name=name or e["key"])
            await ctx.bot.send_message(chat_id, f"➕ {name or e['key']}\n\nاختر الخانة اللي تبي تضيف نصها:", reply_markup=_slot_markup(owner))
        else:  # stack
            flow(step="d_stk_n", key=e["key"], label=name)
            await ctx.bot.send_message(chat_id, f"🔢 {name}\n\nهذا البف يتراكم والبوت ما قدر يقرا حده الأقصى (حسبه مرة وحدة).\nأرسل أقصى عدد ستاكات (رقم من 2 إلى 10)." + CANCEL_HINT)
    elif act == "new":
        if arg == "set":
            flow(step="d_set_name", id=None)
            await ctx.bot.send_message(chat_id, "➕ طقم جديد\n\nأرسل اسم الطقم بالإنجليزي." + CANCEL_HINT)
        elif arg == "wp":
            flow(step="d_wp_name", id=None)
            await ctx.bot.send_message(chat_id, "➕ سلاح جديد\n\nأرسل اسم السلاح بالإنجليزي." + CANCEL_HINT)
        else:
            flow(step="d_kit_name")
            await ctx.bot.send_message(chat_id, "➕ بفات شخصية\n\nأرسل اسم الشخصية بالإنجليزي مثل ما يظهر في البوت." + CANCEL_HINT)
    elif act == "ks":
        st = ctx.user_data.get("flow") or {}
        if st.get("step") != "d_kit_slot" or arg not in buffs.KIT_SLOTS:
            await ctx.bot.send_message(chat_id, "انتهت العملية. ابدأ من جديد من لوحة البيانات.")
            return
        st.update(step="d_kit_text", slot=arg)
        await ctx.bot.send_message(chat_id, f"✅ {st['name']} / {_SLOT_AR.get(arg, arg)}\n\nالصق النص الإنجليزي من اللعبة." + CANCEL_HINT)
    elif act == "man":
        items = _manual_items()
        if not items:
            await _dt_show(q, ctx, "ما في شي مضاف يدوي.", data_markup(owner))
            return
        rows = [[InlineKeyboardButton("🗑 " + lab[:45], callback_data=f"dt:dl:{_mh(kind + '|' + key)}:{owner}")]
                for kind, key, lab in items[:40]]
        rows.append([InlineKeyboardButton("🔙", callback_data=f"dt:home:0:{owner}")])
        await _dt_show(q, ctx, "📋 المضاف يدوي (اضغط للحذف):", InlineKeyboardMarkup(rows))
    elif act == "dl":
        for kind, key, _lab in _manual_items():
            if _mh(kind + "|" + key) != arg:
                continue
            if kind == "set":
                buffs.MANUAL_SET_DB.pop(key, None)
                await _persist("manual_sets", buffs.MANUAL_SET_DB)
            elif kind == "wp":
                buffs.MANUAL_WEAPONS.pop(key, None)
                await _persist("manual_weapons", buffs.MANUAL_WEAPONS)
            elif kind == "kit":
                buffs.MANUAL_KITS.pop(key, None)
                await asyncio.to_thread(_save_kits)
            else:
                buffs.STACK_OVERRIDES.pop(key, None)
                await _persist("stack_overrides", buffs.STACK_OVERRIDES)
            break
        await _dt_show(q, ctx, "تم الحذف ✅", data_markup(owner))
    elif act == "upd":
        await _dt_show(q, ctx, "⏳ جاري سحب الأطقم والأسلحة من المصدر... (ياخذ نص دقيقة)", None)
        ok = await snapshot_refresh(force=True)
        i = buffs.snapshot_info()
        msg = (f"✅ تحدثت البيانات: {i['sets']} طقم، {i['weapons']} سلاح." if ok
               else "❌ ما قدرت أسحب من المصدر الحين (الشبكة/GitHub). أبقيت على النسخة القديمة.")
        await ctx.bot.send_message(chat_id, msg, reply_markup=data_markup(owner))
    elif act == "sync":
        ok, msg = await guide_ensure(force=True)
        await ctx.bot.send_message(chat_id, ("✅ " if ok else "❌ ") + msg, reply_markup=data_markup(owner))
    elif act == "info":
        i, g = buffs.snapshot_info(), guide_link.snapshot_info()
        age = "ما انسحبت للحين" if not i["ts"] else f"قبل {int((time.time() - i['ts']) / 3600)} ساعة"
        await _dt_show(q, ctx, (
            f"ℹ️ حالة البيانات\n\n"
            f"• المصدر (genshin-db): {i['sets']} طقم، {i['weapons']} سلاح، آخر تحديث {age}\n"
            f"• ساندروني: {g['count']} شخصية\n"
            f"• مضاف يدوي: {len(buffs.MANUAL_SET_DB)} طقم، {len(buffs.MANUAL_WEAPONS)} سلاح، "
            f"{len(buffs.MANUAL_KITS)} شخصية، {len(buffs.STACK_OVERRIDES)} تعديل ستاكات\n"
            f"• ناقص حاليا: {len(_missing)}"), data_markup(owner))


async def data_flow(upd: Update, ctx: ContextTypes.DEFAULT_TYPE, st, text):
    """خطوات الإضافة اليدوية (نصوص)"""
    m, step, owner = upd.message, st["step"], upd.effective_user.id
    back = InlineKeyboardMarkup([[InlineKeyboardButton("📦 البيانات", callback_data=f"dt:home:0:{owner}")]])
    if not text:
        await m.reply_text("أرسل نص عادي." + CANCEL_HINT)
        return
    if step == "d_set_name":
        st.update(name=text[:60], step="d_set_p4")
        await m.reply_text(f"✅ {st['name']}\n\nالحين الصق نص تأثير الـ 4 قطع بالإنجليزي كما في اللعبة." + CANCEL_HINT)
    elif step == "d_set_p4":
        key = buffs.norm_key(st["name"])
        buffs.MANUAL_SET_DB[key] = {"name": st["name"], "id": st.get("id"), "p4": text}
        await _persist("manual_sets", buffs.MANUAL_SET_DB)
        if missing_clear("set", st.get("id"), key):
            await _persist("missing_log", _missing)
        ctx.user_data.pop("flow", None)
        got = await _preview_text(text, f"{st['name']} (4pc)")
        await m.reply_text(f"تم حفظ طقم {st['name']} ✅\nالبفات اللي فهمتها: " +
                           (got or "ما لقيت بف ستات بالنص (عادي لو الطقم بدون بفات ستات، وإلا تأكد من النص)."),
                           reply_markup=back)
    elif step == "d_wp_name":
        st.update(name=text[:60], step="d_wp_text")
        await m.reply_text(f"✅ {st['name']}\n\nالصق نص الباسف بالإنجليزي (عند الريفاين اللي تبيه، R5 أحسن)." + CANCEL_HINT)
    elif step == "d_wp_text":
        key = buffs.norm_key(st["name"])
        buffs.MANUAL_WEAPONS[key] = {"name": st["name"], "id": st.get("id"), "text": text}
        await _persist("manual_weapons", buffs.MANUAL_WEAPONS)
        if missing_clear("weapon", st.get("id"), key):
            await _persist("missing_log", _missing)
        ctx.user_data.pop("flow", None)
        got = await _preview_text(text, st["name"])
        await m.reply_text(f"تم حفظ سلاح {st['name']} ✅\nالبفات اللي فهمتها: " + (got or "ما لقيت بف ستات بالنص."),
                           reply_markup=back)
    elif step == "d_kit_name":
        st.update(name=text[:60], step="d_kit_slot")
        await m.reply_text(f"✅ {st['name']}\n\nاختر الخانة اللي تبي تضيف نصها:", reply_markup=_slot_markup(owner))
    elif step == "d_kit_slot":
        await m.reply_text("اختر الخانة من الأزرار اللي فوق، أو اكتب الغاء.")
    elif step == "d_kit_text":
        key = buffs.norm_key(st["name"])
        buffs.MANUAL_KITS.setdefault(key, {})[st["slot"]] = text
        await asyncio.to_thread(_save_kits)
        if missing_clear("char", key):
            await _persist("missing_log", _missing)
        ctx.user_data.pop("flow", None)
        got = await _preview_text(text, f"{st['name']} {st['slot']}")
        await m.reply_text(f"تم حفظ {st['name']} / {_SLOT_AR.get(st['slot'], st['slot'])} ✅\nالبفات اللي فهمتها: " +
                           (got or "ما لقيت بف ستات (عادي لو ما فيه)."), reply_markup=back)
    elif step == "d_stk_n":
        if not text.isdigit() or not 1 <= int(text) <= 10:
            await m.reply_text("أرسل رقم من 1 إلى 10." + CANCEL_HINT)
            return
        buffs.STACK_OVERRIDES[st["key"]] = int(text)
        await _persist("stack_overrides", buffs.STACK_OVERRIDES)
        missing_clear("stack", st["key"])
        await _persist("missing_log", _missing)
        ctx.user_data.pop("flow", None)
        await m.reply_text(f"تم ✅ {st.get('label') or st['key']} = {text} ستاك.", reply_markup=back)


# ----------------------------------------------------------------------
# 🧪 التجربة: كل الإضافات الجديدة في مكان واحد (تجربها أنت أول ثم تفتحها للعامة بمفتاح)
# ----------------------------------------------------------------------
BETA_FEATS = {
    "alerts": "📢 تنبيه الإضافات الجديدة (أدمن)",
    "selftest": "🔎 فحص البفات الذاتي (أدمن)",
    "errlog": "📜 سجل الأخطاء (أدمن)",
    "backup": "💾 نسخة احتياطية (أدمن)",
    "compare": "⚖️ مقارنة بلدين",
    "whatif": "🔮 ماذا لو (كونست/ريفاين)",
    "need": "🎯 وش ينقصني",
    "why": "❓ ليش مو الدرجة اللي بعدها؟",
    "gearwarn": "🔧 تحذير القطع الغلط",
    "board": "🏆 متصدرين القروب",
}
BETA_PUBLIC = {"compare", "whatif", "need", "why", "gearwarn", "board"}  # ميزات المستخدمين
_errlog = []
_board = {}  # aid -> {uid: {n, o, g, t}}
BETA_MODES = {"test": "🧪 تجربة (أنا)", "on": "🌍 عام (الكل)", "off": "⛔ مقفلة"}


class BetaErr(Exception):
    pass


def _beta_fm():
    try:
        d = json.loads(_settings.get("beta_fm") or "{}")
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def beta_feat_mode(feat):
    m = _beta_fm().get(feat)
    return m if m in BETA_MODES else "test"  # الافتراضي: تجربة (أنت بس)


def _beta_off_set():
    return {f for f in BETA_FEATS if beta_feat_mode(f) == "off"}


def beta_ok(feat, user_id, chat_type="private"):
    """هل الميزة متاحة لهالمستخدم الحين؟ كل ميزة لها وضعها: تجربة / عام / مقفلة"""
    m = beta_feat_mode(feat)
    if m == "off":
        return False
    if feat not in BETA_PUBLIC:
        return user_id in ADMIN_IDS  # أدوات الأدمن
    if m == "on":
        return True
    return user_id in ADMIN_IDS and chat_type == "private"


async def err_note(kind, uid, aid, msg):
    if "errlog" in _beta_off_set():
        return
    _errlog.append({"ts": int(time.time()), "kind": kind, "uid": str(uid), "aid": str(aid), "msg": str(msg)[:200]})
    del _errlog[:-40]
    try:
        await _persist("beta_errlog", _errlog)
    except Exception:
        log.exception("errlog persist")


def _load_beta():
    try:
        _errlog[:] = json.loads(_settings.get("beta_errlog") or "[]")
    except Exception:
        _errlog.clear()
    try:
        _board.clear()
        _board.update(json.loads(_settings.get("beta_board") or "{}"))
    except Exception:
        _board.clear()


def beta_markup(owner):
    def b(label, act, arg="0"):
        return InlineKeyboardButton(label, callback_data=f"bt:{act}:{arg}:{owner}")

    rows = []
    for f, label in BETA_FEATS.items():
        m = beta_feat_mode(f)
        tag = {"test": "🧪", "on": "🌍", "off": "⛔"}[m] if f in BETA_PUBLIC else ("⛔" if m == "off" else "✅")
        rows.append([b(f"{tag} {label}", "ft", f)])
    rows.append([b("🔎 شغّل الفحص الذاتي", "run", "selftest"), b("📜 سجل الأخطاء", "run", "errlog")])
    rows.append([b("💾 تصدير نسخة", "run", "export"), b("📥 استيراد نسخة", "run", "import")])
    rows.append([InlineKeyboardButton("🔙 اللوحة", callback_data=f"pn:home:{owner}")])
    return InlineKeyboardMarkup(rows)


BETA_HOME_TEXT = (
    "🧪 التجربة\n\n"
    "كل ميزة لها زرها، واضغط عليه عشان تبدّل وضعها:\n"
    "🧪 تجربة = أنت بس (في الخاص)\n"
    "🌍 عام = تطلع لكل المستخدمين\n"
    "⛔ مقفلة = تختفي للكل\n\n"
    "أدوات الأدمن (✅/⛔) تشتغل لك بس، تشغيل أو إيقاف.\n"
    "الميزات كلها الحين على 🧪 تجربة. جربها بحسابك: افتح بيلد أي شخصية وقيّم البلد، وتحت النتيجة تلقى الأزرار.\n"
    "ملاحظة: الأزرار تحتاج كذلك إن تقييم البلد مفتوح للمستخدم."
)


async def beta_button(q, ctx, parts):
    act, arg, owner = parts[1], parts[2], q.from_user.id
    chat_id = q.message.chat_id
    if act == "home":
        await _dt_show(q, ctx, BETA_HOME_TEXT, beta_markup(owner))
    elif act == "ft" and arg in BETA_FEATS:
        cur = beta_feat_mode(arg)
        order = ["test", "on", "off"] if arg in BETA_PUBLIC else ["test", "off"]
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
        fm = _beta_fm()
        fm[arg] = nxt
        await asyncio.to_thread(set_setting, "beta_fm", json.dumps(fm))
        await _dt_show(q, ctx, BETA_HOME_TEXT + f"\n\n✅ {BETA_FEATS[arg]}: {BETA_MODES[nxt]}", beta_markup(owner))
    elif act == "run":
        if arg == "selftest":
            await beta_selftest(ctx, chat_id)
        elif arg == "errlog":
            await beta_show_errlog(ctx, chat_id)
        elif arg == "export":
            await beta_export(ctx, chat_id)
        elif arg == "import":
            if "backup" in _beta_off_set():
                await ctx.bot.send_message(chat_id, "ميزة النسخة الاحتياطية مطفية.")
                return
            ctx.user_data["flow"] = {"step": "b_import"}
            await ctx.bot.send_message(chat_id, "📥 أرسل ملف النسخة الاحتياطية (backup.json) كملف.\nيندمج مع الموجود عندك، وما يمسح شي." + CANCEL_HINT)


# ---------- 📢 تنبيه الإضافات الجديدة ----------
async def notify_admins_new(new_sets, new_weapons):
    bot = _BOT[0]
    if not bot or "alerts" in _beta_off_set() or not (new_sets or new_weapons):
        return
    lines = []
    if new_sets:
        lines.append("🧩 أطقم جديدة: " + "، ".join(
            f"{n}{'' if p4 else ' (بدون نص 4 قطع للحين)'}" for n, p4 in new_sets[:15]))
    if new_weapons:
        lines.append("⚔️ أسلحة جديدة: " + "، ".join(new_weapons[:15]))
    text = "📢 المصدر انضاف له شي جديد:\n\n" + "\n".join(lines) + "\n\nالبوت يتعرف عليها تلقائي. إذا طلع شي ناقص تلقاه في 📦 الناقص."
    for admin in ADMIN_IDS:
        try:
            await bot.send_message(admin, text)
        except Exception:
            pass


# ---------- 🔎 الفحص الذاتي ----------
_STATW = re.compile(r"\b(?:ATK|HP|DEF|Elemental Mastery|CRIT|Energy Recharge)\b", re.I)
_GAINW = re.compile(r"increase|gain|bonus|\+\s*\d", re.I)


def _suspicious(text, items):
    flags = []
    for b in items:
        if b.get("uncertain"):
            flags.append(f"يتراكم وحده مجهول ({b['stat']})")
    if not [i for i in items if not i.get("info_only")] and text and _STATW.search(text) and _GAINW.search(text) \
            and re.search(r"\d", text):
        flags.append("فيه أرقام وستات وما انقرا منه شي")
    return flags


def _wtext(d):
    r = (d or {}).get("r5") or (d or {}).get("r1")
    if isinstance(r, dict):
        r = r.get("description")
    return r if isinstance(r, str) else ""


def _selftest_sync():
    sets_bad, w_bad = [], []
    for sid, v in buffs.SNAP["sets"].items():
        name, txt = v.get("n") or sid, v.get("p4") or ""
        if buffs.MANUAL_SET_DB.get(buffs.norm_key(name)):
            continue
        items = buffs.extract(txt, f"{name} (4pc)", "artifact") + buffs.extract_conv(txt, f"{name} (4pc)", "artifact")
        fl = _suspicious(txt, items)
        if fl:
            sets_bad.append(f"{name}: {'، '.join(fl)}")

    def one(name):
        try:
            d = buffs.fetch("weapons", name)
            if not d:
                return f"{name}: ما انسحب من المصدر"
            txt = _wtext(d)
            items = buffs.weapon_buffs(name, 5) or []
            fl = _suspicious(txt, items)
            return f"{name}: {'، '.join(fl)}" if fl else None
        except Exception as e:
            return f"{name}: خطأ {type(e).__name__}"

    names = sorted(set(buffs.SNAP["weapons"].values()))
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        w_bad = [r for r in ex.map(one, names) if r]
    return len(buffs.SNAP["sets"]), len(names), sets_bad, w_bad


async def beta_selftest(ctx, chat_id):
    if "selftest" in _beta_off_set():
        await ctx.bot.send_message(chat_id, "ميزة الفحص الذاتي مطفية.")
        return
    if not buffs.SNAP["sets"]:
        await snapshot_refresh(force=True)
    if not buffs.SNAP["sets"]:
        await ctx.bot.send_message(chat_id, "ما عندي لقطة من المصدر للفحص. جرب 🔄 تحديث بيانات المصدر أول.")
        return
    wait = await ctx.bot.send_message(chat_id, "⏳ جاري فحص كل الأطقم والأسلحة... (ياخذ أقل من دقيقة)")
    try:
        ns, nw, sb, wb = await asyncio.wait_for(asyncio.to_thread(_selftest_sync), 170)
    except Exception as e:
        await ctx.bot.send_message(chat_id, f"❌ الفحص وقف: {type(e).__name__}")
        return
    finally:
        try:
            await wait.delete()
        except Exception:
            pass
    out = [f"🔎 نتيجة الفحص: {ns} طقم، {nw} سلاح.", f"مشبوه: {len(sb)} طقم، {len(wb)} سلاح.",
           "(مشبوه = النص فيه أرقام وستات والبوت ما فهم منه شي، أو بف يتراكم ما عرف حده. أغلبها طبيعي مثل البفات اللي ما هي ستات.)"]
    if sb:
        out.append("\n🧩 الأطقم:\n" + "\n".join("• " + x for x in sb[:30]))
    if wb:
        out.append("\n⚔️ الأسلحة:\n" + "\n".join("• " + x for x in wb[:40]))
    msg = "\n".join(out)
    for i in range(0, len(msg), 3800):
        await ctx.bot.send_message(chat_id, msg[i:i + 3800])


# ---------- 📜 سجل الأخطاء ----------
async def beta_show_errlog(ctx, chat_id):
    if "errlog" in _beta_off_set():
        await ctx.bot.send_message(chat_id, "ميزة سجل الأخطاء مطفية.")
        return
    if not _errlog:
        await ctx.bot.send_message(chat_id, "📜 السجل فاضي ✅")
        return
    lines = []
    for e in reversed(_errlog[-15:]):
        t = datetime.fromtimestamp(e["ts"], timezone.utc).strftime("%m-%d %H:%M")
        lines.append(f"• {t} UTC | {e['kind']} | UID {e['uid']} | شخصية {e['aid']}\n  {e['msg']}")
    await ctx.bot.send_message(chat_id, "📜 آخر الأخطاء:\n\n" + "\n".join(lines))


# ---------- 💾 نسخة احتياطية ----------
async def beta_export(ctx, chat_id):
    if "backup" in _beta_off_set():
        await ctx.bot.send_message(chat_id, "ميزة النسخة الاحتياطية مطفية.")
        return
    data = {"version": 1, "ts": int(time.time()), "manual_sets": buffs.MANUAL_SET_DB,
            "manual_weapons": buffs.MANUAL_WEAPONS, "manual_kits": buffs.MANUAL_KITS,
            "stack_overrides": buffs.STACK_OVERRIDES}
    raw = json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")
    bio = io.BytesIO(raw)
    bio.name = "backup.json"
    await ctx.bot.send_document(chat_id, document=bio, filename="backup.json",
                                caption=f"💾 {len(buffs.MANUAL_SET_DB)} طقم، {len(buffs.MANUAL_WEAPONS)} سلاح، "
                                        f"{len(buffs.MANUAL_KITS)} شخصية، {len(buffs.STACK_OVERRIDES)} ستاكات")


async def beta_import_doc(upd, ctx, st):
    m = upd.message
    if not m.document:
        await m.reply_text("أرسل الملف كملف (مو نص)." + CANCEL_HINT)
        return
    try:
        f = await m.document.get_file()
        data = json.loads(bytes(await f.download_as_bytearray()).decode("utf-8"))
        assert isinstance(data, dict) and data.get("version") == 1
    except Exception:
        await m.reply_text("هذا مو ملف نسخة صالح. أرسل backup.json اللي صدّرته من البوت." + CANCEL_HINT)
        return
    n = {}
    for key, target in (("manual_sets", buffs.MANUAL_SET_DB), ("manual_weapons", buffs.MANUAL_WEAPONS),
                        ("stack_overrides", buffs.STACK_OVERRIDES)):
        src = data.get(key) if isinstance(data.get(key), dict) else {}
        target.update(src)
        n[key] = len(src)
        await _persist(key, target)
    kits = data.get("manual_kits") if isinstance(data.get("manual_kits"), dict) else {}
    for k, v in kits.items():
        if isinstance(v, dict):
            buffs.MANUAL_KITS.setdefault(k, {}).update(v)
    await asyncio.to_thread(_save_kits)
    ctx.user_data.pop("flow", None)
    await m.reply_text(f"تم الاستيراد ✅ {n['manual_sets']} طقم، {n['manual_weapons']} سلاح، "
                       f"{len(kits)} شخصية، {n['stack_overrides']} ستاكات (انضافت للموجود).")


# ---------- تقييم قابل لإعادة الاستخدام (للمقارنة وماذا لو) ----------
async def _beta_prep():
    try:
        await _stage("load_store", load_store(), 25)
    except RatingStageError:
        if _store["chars"] is None:
            raise
    try:
        await _stage("guide_ensure", guide_ensure(), 30)
    except RatingStageError:
        pass
    if not guide_link.snapshot_info()["count"]:
        raise BetaErr("ربط بوت ساندروني ما اشتغل الحين، جرب بعد شوي.")


async def eval_core(aid, avatar, cons=None, refine=None):
    char = guide_char(aid, avatar)
    targets = guide_link.parse_targets(char) if char else []
    if not targets:
        raise BetaErr(f"ما عندي ستات مطلوبة لـ{char_name(aid)} في ساندروني للحين.")
    fp = avatar.get("fightPropMap") or {}
    real_cons = len(avatar.get("talentIdList") or [])
    weapon, arts = split_equipment(avatar)
    if sets_need_ids(arts) or (weapon and weapon_name(weapon).startswith("Weapon ")):
        try:
            await _stage("snapshot", snapshot_refresh(), 90)
        except Exception:
            log.exception("beta snapshot")
    sets = equipped_sets(arts)
    wname = weapon_name(weapon) if weapon else ""
    if wname.startswith("Weapon "):
        wname = ""
    aff = list((((weapon or {}).get("weapon") or {}).get("affixMap") or {}).values())
    real_refine = (aff[0] + 1) if aff else 1
    c = real_cons if cons is None else cons
    r = real_refine if refine is None else refine
    found, missing = await _stage(
        "buffs", asyncio.to_thread(buffs.collect, data_name_of(aid, avatar), c, wname, r, sets, fp), 50)
    if any(m_.startswith("مهارات الشخصية") for m_ in missing):
        raise BetaErr(f"{char_name(aid)} شخصية جديدة وبياناتها لسه ما تحدثت في المصدر.")
    rows, overall = guide_link.evaluate_stats(fp, targets, found)
    return {"rows": rows, "overall": overall, "grade": guide_link.grade_rows(rows, overall), "cons": c,
            "refine": r, "real_cons": real_cons, "real_refine": real_refine, "wname": wname, "has_weapon": bool(weapon),
            "sets": sets, "found": found, "fp": fp, "targets": targets, "char": char, "arts": arts}


def _fmtv(stat, v):
    try:
        return en(guide_link.fmt(stat, v))
    except Exception:
        return en(f"{v:g}")


async def _beta_get_avatar(uid, aid):
    data = await _stage("enka", fetch_player(uid), 30)
    av = next((a for a in (data.get("avatarInfoList") or []) if str(a.get("avatarId")) == str(aid)), None)
    if av is not None:
        av["_nick"] = (data.get("playerInfo") or {}).get("nickname") or ""  # اسم اللاعب داخل اللعبة (للمقارنة)
    return av


# ---------- 🔮 ماذا لو ----------
def _whatif_markup(aid, uid, owner, c, r, has_weapon):
    rows = [[InlineKeyboardButton(("✅ " if i == c else "") + f"C{i}", callback_data=f"bw:{aid}:{uid}:{i}{r}:{owner}")
             for i in range(7)]]
    if has_weapon:
        rows.append([InlineKeyboardButton(("✅ " if i == r else "") + f"R{i}", callback_data=f"bw:{aid}:{uid}:{c}{i}:{owner}")
                     for i in range(1, 6)])
    return InlineKeyboardMarkup(rows)


async def beta_whatif(q, ctx, parts):
    """bw:{aid}:{uid}:{CR}:{owner}  (CR = كونست+ريفاين مثل 35، أو 0 أول مرة)"""
    aid, uid, cr = parts[1], parts[2], parts[3]
    first = cr == "0"
    await q.answer("⏳")
    await _beta_prep()
    avatar = await _beta_get_avatar(uid, aid)
    if not avatar:
        await ctx.bot.send_message(q.message.chat_id, "ما لقيت بيانات الشخصية. اكتب حسابي من جديد.")
        return
    base = await eval_core(aid, avatar)
    c, r = (base["cons"], base["refine"]) if first else (int(cr[0]), int(cr[1]))
    res = base if (c, r) == (base["cons"], base["refine"]) else await eval_core(aid, avatar, c, r)
    lines = [f"🔮 ماذا لو — {char_name(aid)}",
             f"افتراض: C{c}" + (f" / R{r}" if base["has_weapon"] else "") +
             f"   (الفعلي: C{base['real_cons']}" + (f" / R{base['real_refine']}" if base["has_weapon"] else "") + ")",
             f"الدرجة: {res['grade']} ({res['overall']:.0f}%)   الفعلي: {base['grade']} ({base['overall']:.0f}%)", ""]
    b_rows = {x["stat"]: x for x in base["rows"]}
    for x in res["rows"]:
        d = x["actual"] - (b_rows.get(x["stat"]) or x)["actual"]
        arrow = f"  ({'+' if d > 0 else ''}{_fmtv(x['stat'], d)})" if abs(d) > 1e-9 else ""
        lines.append(f"• {x['stat']}: {_fmtv(x['stat'], x['actual'])} / {_fmtv(x['stat'], x['lo'])}{arrow}")
    lines.append("\nيحسب البفات بس (البروفايل ثابت): الكونست يفتح بفات المهارات، والريفاين يغير بف السلاح.")
    markup = _whatif_markup(aid, uid, q.from_user.id, c, r, base["has_weapon"])
    text = "\n".join(lines)
    if first:
        await ctx.bot.send_message(q.message.chat_id, text, reply_markup=markup)
    else:
        try:
            await q.message.edit_text(text, reply_markup=markup)
        except Exception:
            pass  # نفس النص (ضغط على نفس الخيار)


# ---------- ⚖️ مقارنة بلدين ----------
async def beta_compare_start(q, ctx, parts):
    aid, uid = parts[1], parts[2]
    await q.answer()
    ctx.user_data["flow"] = {"step": "b_cmp_uid", "aid": aid, "uid": uid}
    await ctx.bot.send_message(
        q.message.chat_id,
        f"⚖️ مقارنة بلد {char_name(aid)}\n\nأرسل UID اللاعب الثاني (9 أرقام) وأقارن بلدك ببلده لنفس الشخصية.\n"
        "لازم تكون الشخصية ظاهرة في Profile حقه ومفعّل إظهار التفاصيل." + CANCEL_HINT)


_CMP_LABEL = {"CR": "Crit Rate", "CD": "Crit DMG", "ER": "ER", "EM": "EM", "HEAL": "Heal %", "HP": "HP", "ATK": "ATK", "DEF": "DEF"}


def _cmp_fit(name, w, suffix=""):
    """يقص الاسم الطويل بنقاط (...) عشان يوسع العمود، والقصير يبقى كامل. الـsuffix (مثل R5 أو x4) دايم يبقى"""
    name = (name or "-").strip()
    avail = w - len(suffix)
    if len(name) <= avail:
        return name + suffix
    return name[:max(avail - 3, 1)].rstrip() + "..." + suffix


def _cmp_html(aid, a, b, nick_b):
    """جدولين إنجليزي: (السلاح/الارتفاكت/الكونست/الدرجة) ثم الستات: أنت | الثاني | المطلوب"""
    W, L = 13, 9

    def row(lab, x, y):
        return f"{lab.ljust(L)} {x.ljust(W)} {y.ljust(W)}".rstrip()

    nick = _cmp_fit(re.sub(r"[^\x20-\x7e]", "", nick_b or "").strip() or "Them", W)
    g = [row("", "You", nick)]
    g.append(row("Weapon", _cmp_fit(a["wname"], W, f" R{a['refine']}" if a["has_weapon"] and a["wname"] else ""),
                 _cmp_fit(b["wname"], W, f" R{b['refine']}" if b["has_weapon"] and b["wname"] else "")))
    la = [_cmp_fit(n, W, f" x{c}") for n, c in a["sets"].items()] or ["-"]
    lb = [_cmp_fit(n, W, f" x{c}") for n, c in b["sets"].items()] or ["-"]
    for i in range(max(len(la), len(lb))):
        g.append(row("Artifacts" if i == 0 else "", la[i] if i < len(la) else "", lb[i] if i < len(lb) else ""))
    g.append(row("Const", f"C{a['cons']}", f"C{b['cons']}"))
    g.append(row("Grade", f"{a['grade']} {a['overall']:.0f}%", f"{b['grade']} {b['overall']:.0f}%"))
    st = [f"{'Stat'.ljust(L)} {'You':>8} {'Them':>8} {'Need':>8}"]
    brow = {x["stat"]: x for x in b["rows"]}
    for x in a["rows"]:
        y = brow.get(x["stat"])
        if not y:
            continue
        va, vb = x["actual"], y["actual"]
        sa = guide_link.fmt(x["stat"], va) + ("*" if va > vb + 1e-9 else " ")
        sb = guide_link.fmt(x["stat"], vb) + ("*" if vb > va + 1e-9 else " ")
        st.append(f"{_CMP_LABEL.get(x['stat'], x['stat']).ljust(L)} {sa:>8} {sb:>8} {guide_link.fmt(x['stat'], x['lo']):>8}")
    return (f"⚖️ <b>مقارنة بلد {html.escape(char_name(aid))}</b>\n"
            f"<pre>{html.escape(chr(10).join(g))}</pre>\n"
            f"<pre>{html.escape(chr(10).join(st))}</pre>\n"
            "* = الأعلى. الأرقام تشمل البفات.")


async def beta_compare_text(upd, ctx, st):
    m = upd.message
    text = (m.text or "").strip()
    if text.startswith("/"):
        return
    if norm(text) in _CANCEL_WORDS:
        ctx.user_data.pop("flow", None)
        await m.reply_text("تم الإلغاء ❌")
        return
    ct = getattr(m.chat, "type", "private")
    if not beta_ok("compare", upd.effective_user.id, ct):
        ctx.user_data.pop("flow", None)
        return
    uid2 = re.sub(r"\D", "", text)
    if len(uid2) != 9:
        await m.reply_text("أرسل UID من 9 أرقام." + CANCEL_HINT)
        return
    ctx.user_data.pop("flow", None)
    aid = st["aid"]
    wait = await m.reply_text("⏳ جاري المقارنة...")
    try:
        await _beta_prep()
        mine = await _beta_get_avatar(st["uid"], aid)
        other = await _beta_get_avatar(uid2, aid)
        if not mine:
            await m.reply_text("ما لقيت شخصيتك. اكتب حسابي من جديد.")
            return
        if not other:
            await m.reply_text("هذا اللاعب ما عنده الشخصية في Profile حقه (أو التفاصيل مخفية).")
            return
        a, b = await asyncio.gather(eval_core(aid, mine), eval_core(aid, other))
    except BetaErr as e:
        await m.reply_text(str(e))
        return
    except EnkaError as e:
        await m.reply_text(e.arabic())
        return
    except Exception as e:
        log.exception("compare failed")
        await err_note("compare", st["uid"], aid, f"{type(e).__name__}: {e}")
        await m.reply_text("صار خطأ في المقارنة، جرب مرة ثانية.")
        return
    finally:
        try:
            await wait.delete()
        except Exception:
            pass

    await m.reply_text(_cmp_html(aid, a, b, other.get("_nick")), parse_mode="HTML")


# ---------- 🏆 متصدرين القروب ----------
def _power(rows):
    """درجة القوة = متوسط (ستاتك / المطلوب) بدون سقف 100%، فكل ما زدت على المطلوب ترتفع. الكريت ريت ما يحسب فوق 100"""
    rs = []
    for r in rows:
        a = min(r["actual"], 100) if r["stat"] == "CR" else r["actual"]
        rs.append(a / r["lo"] if r["lo"] > 0 else 1.0)
    return round(sum(rs) / len(rs) * 100, 1) if rs else 0.0


async def board_note(aid, game_uid, nickname, overall, grade, rows=None):
    """يسجل آخر بلد للاعب على الشخصية (الاسم داخل اللعبة بس). ما يسجل إلا إذا الميزة مو مقفلة"""
    if beta_feat_mode("board") == "off":
        return
    d = _board.setdefault(str(aid), {})
    e = {"n": (nickname or "؟")[:24], "o": round(float(overall), 1), "g": grade, "t": int(time.time())}
    if rows:
        e["p"] = _power(rows)
        e["s"] = {r["stat"]: [round(r["actual"], 1), round(r["lo"], 1)] for r in rows}
    d[str(game_uid)] = e
    if len(d) > 40:
        for k in sorted(d, key=lambda x: d[x].get("p", d[x]["o"]))[:len(d) - 40]:
            d.pop(k, None)
    await _persist("beta_board", _board)


def _board_table(e):
    """جدول إنجليزي: المطلوب على اليسار وكم وصلت على اليمين"""
    st = e.get("s") or {}
    if not st:
        return ""
    lab = {k: guide_link.STAT_LABEL.get(k, k) for k in st}
    w = max(len(v) for v in lab.values())
    lines = [f"{'Stat'.ljust(w)}  {'Need':>7}  {'Has':>7}"]
    for k, (a, lo) in st.items():
        lines.append(f"{lab[k].ljust(w)}  {guide_link.fmt(k, lo):>7}  {guide_link.fmt(k, a):>7}")
    return "<pre>" + html.escape("\n".join(lines)) + "</pre>"


def board_text(aid, my_uid):
    """رسالة HTML: أول 3 مراكز بجدول، وبعدين سطر واحد لمركزك إذا مو بينهم"""
    d = _board.get(str(aid)) or {}
    if not d:
        return f"🏆 لسه ما في أحد قيّم بلد {html.escape(char_name(aid))}. كن أول واحد!"
    ranked = sorted(d.items(), key=lambda kv: -kv[1].get("p", kv[1]["o"]))
    medals = ["🥇", "🥈", "🥉"]
    out = [f"🏆 <b>أفضل بلدات {html.escape(char_name(aid))} في القروب</b>\n"]
    for i, (u, v) in enumerate(ranked[:3]):
        me = "  ← أنت" if u == str(my_uid) else ""
        power = f" · Power {v['p']:.0f}%" if "p" in v else ""
        out.append(f"{medals[i]} <b>{html.escape(v['n'])}</b>  {v['g']} {v['o']:.0f}%{power}{me}")
        out.append(_board_table(v))
    pos = next((i for i, (u, _v) in enumerate(ranked) if u == str(my_uid)), None)
    if pos is not None and pos >= 3:
        mine = ranked[pos][1]
        out.append(f"ترتيبك: <b>{pos + 1}</b> من {len(ranked)}  ({mine['g']} {mine['o']:.0f}%)")
    elif pos is None:
        out.append(f"عدد المقيّمين: {len(ranked)}. قيّم بلدك عشان تدخل الترتيب.")
    out.append("\nالترتيب حسب زيادة ستاتك على المطلوب (Power)، مو بس اكتمالها.")
    return "\n".join(x for x in out if x)


# ---------- ❓ ليش مو A؟  /  🎯 وش ينقصني ----------
_NEXT_GRADE = {"C": ("B", 70, 0), "B": ("A", 85, 75), "A": ("S", 95, 90)}


def why_text(res, name):
    rows, overall, g = res["rows"], res["overall"], res["grade"]
    weakest = min((r["pct"] for r in rows), default=100.0)
    if g == "S":
        return f"❓ بلد {name} درجته S ({overall:.0f}%). ما في شي يخسرك 👌"
    ng, need_ov, need_wk = _NEXT_GRADE[g]
    n = len(rows) or 1
    loss = sorted(((100 - r["pct"]) / n, r) for r in rows if r["pct"] < 99.5)
    loss.reverse()
    lines = [f"❓ ليش {name} درجته {g} مو {ng}؟", "",
             f"للـ{ng} لازم المعدل {need_ov}% وأضعف ستات ما ينزل عن {need_wk}%.",
             f"عندك: المعدل {overall:.0f}%، وأضعف ستات {weakest:.0f}%.", ""]
    if not loss:
        lines.append("كل الستات مكتملة، الفرق بس في تقريب الأرقام.")
    for pts, r in loss[:3]:
        lines.append(f"• {r['stat']}: {_fmtv(r['stat'], r['actual'])} من {_fmtv(r['stat'], r['lo'])} "
                     f"({r['pct']:.0f}%) يخسرك {pts:.1f} نقطة من المعدل")
    if loss:
        top = loss[0][1]
        gain = loss[0][0]
        lines.append(f"\n👉 أكبر خسارة: {top['stat']}. لو كملته يرتفع المعدل إلى حوالي {overall + gain:.0f}%.")
    return "\n".join(lines)


_ROLL = {"CR": 3.3, "CD": 6.6, "ER": 5.5, "EM": 19.8}  # متوسط رول السب ستات (5 نجوم)
_ROLL_PCT_BASE = {"HP": ("1", 4.96), "ATK": ("4", 4.96), "DEF": ("7", 6.2)}  # نسبة من البيس


def need_text(res, name):
    rows, fp = res["rows"], res["fp"]
    n = len(rows) or 1
    gaps = sorted(((100 - r["pct"]) / n, r) for r in rows if r["actual"] < r["lo"] * 0.995)
    gaps.reverse()
    if not gaps:
        return f"🎯 {name}: كل الستات المطلوبة مكتملة ✅"
    lines = [f"🎯 وش ينقص {name}؟ (بالأولوية)", ""]
    for _pts, r in gaps:
        miss = r["lo"] - r["actual"]
        st = r["stat"]
        if st in _ROLL:
            rolls = math.ceil(miss / _ROLL[st])
            hint = f"≈ {rolls} رول سب ستات"
        elif st in _ROLL_PCT_BASE:
            key, pct = _ROLL_PCT_BASE[st]
            per = fp.get(key, 0) * pct / 100
            hint = f"≈ {math.ceil(miss / per)} رول (%)" if per > 0 else ""
        else:
            hint = "غالبا من الستات الرئيسي (كأس/تاج) أو سلاح"
        lines.append(f"• {st}: ينقصك {_fmtv(st, miss)}  {hint}".rstrip())
    lines.append("\nالأرقام تقريبية (متوسط رول 5 نجوم) وتشمل البفات المحسوبة. ركّز على أول بند أو بندين.")
    return "\n".join(lines)


def gear_warn_text(res, name):
    char = res["char"]
    mains = {}
    for a in res["arts"]:
        f = a.get("flat") or {}
        if f.get("equipType"):
            mains[f["equipType"]] = (f.get("reliquaryMainstat") or {}).get("mainPropId", "")
    known = {n: c for n, c in res["sets"].items() if not n.startswith("Unknown set")}
    checks = guide_link.check_gear(char, res["wname"], known, mains)
    warns = [c for c in checks if c[0] == "warn"]
    if not warns:
        return f"🔧 {name}: ما لقيت قطع أو ستات رئيسي غلط حسب دليل ساندروني ✅"
    notes = _guide_gear_notes(warns)
    return f"🔧 تحذيرات قطع {name}:\n\n" + "\n\n".join(f"{ic} {t}" for ic, t in notes)


_BX = {"why": "why", "need": "need", "gear": "gearwarn", "top": "board"}


async def beta_extra(q, ctx, parts):
    """bx:{aid}:{uid}:{act}:{owner}"""
    aid, uid, act = parts[1], parts[2], parts[3]
    await q.answer("⏳")
    cid = q.message.chat_id
    if act == "top":
        await ctx.bot.send_message(cid, board_text(aid, uid), parse_mode="HTML")
        return
    await _beta_prep()
    avatar = await _beta_get_avatar(uid, aid)
    if not avatar:
        await ctx.bot.send_message(cid, "ما لقيت بيانات الشخصية. اكتب حسابي من جديد.")
        return
    res = await eval_core(aid, avatar)
    name = char_name(aid)
    txt = {"why": why_text, "need": need_text, "gear": gear_warn_text}[act](res, name)
    await ctx.bot.send_message(cid, txt)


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
    app.add_handler(CommandHandler("kitadd", cmd_kitadd))
    app.add_handler(CommandHandler("kitlist", cmd_kitlist))
    app.add_handler(CommandHandler("kitdel", cmd_kitdel))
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
