import asyncio
import io
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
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

ENKA_URL = "https://enka.network/api/uid/{uid}"
ENKA_UI = "https://enka.network/ui/{icon}.png"
STORE_BASE = "https://raw.githubusercontent.com/EnkaNetwork/API-docs/master/store/"
EXTRA_AVATARS_URL = "https://gi.yatta.moe/api/v2/en/avatar"
USER_AGENT = "genshin-build-telegram-bot/1.0"

PROFILE_TTL = 60  # ثواني
CARDS_TTL = 600  # 10 دقائق
MAX_CARD_CACHE = 20

# أسماء يدوية لشخصيات جديدة ما لقاها البوت: رقم الشخصية -> الاسم
# مثال: "10000126": "Name"
EXTRA_NAMES = {}

UID_RE = re.compile(r"^\d{9,10}$")
ACCOUNT_WORDS = {"حسابي", "حسابى", "حساب", "myaccount"}


# ----------------------------------------------------------------------
# قاعدة البيانات (ربط UID بحساب تلجرام)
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


def init_db():
    db_run(
        "CREATE TABLE IF NOT EXISTS bindings ("
        "user_id BIGINT PRIMARY KEY, uid TEXT NOT NULL)"
    )


def get_uid(user_id):
    row = db_run(
        f"SELECT uid FROM bindings WHERE user_id = {PH}", (user_id,), fetch=True
    )
    return row[0] if row else None


def set_uid(user_id, uid):
    db_run(
        f"INSERT INTO bindings (user_id, uid) VALUES ({PH}, {PH}) "
        "ON CONFLICT (user_id) DO UPDATE SET uid = excluded.uid",
        (user_id, uid),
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


_store = {"chars": None, "loc": None, "pfps": None}
_store_lock = asyncio.Lock()
_profile_cache = {}
_cards_cache = {}
_gen_lock = asyncio.Lock()


async def _load_extra_avatars(client, chars):
    """مصدر إضافي (أسرع تحديثا) لأسماء وأيقونات الشخصيات الجديدة. إذا فشل نكمل عادي."""
    try:
        r = await client.get(EXTRA_AVATARS_URL)
        r.raise_for_status()
        items = (r.json().get("data") or {}).get("items") or {}
    except Exception:
        log.exception("extra avatars source failed")
        return
    for aid, info in items.items():
        if not isinstance(info, dict) or str(aid) in chars:
            continue
        entry = {"_name": info.get("name")}
        icon = info.get("icon") or ""
        if icon.startswith("UI_AvatarIcon_"):
            entry["SideIconName"] = "UI_AvatarIcon_Side_" + icon[len("UI_AvatarIcon_"):]
        chars[str(aid)] = entry


async def load_store():
    if _store["chars"] is not None:
        return
    async with _store_lock:
        if _store["chars"] is not None:
            return
        async with httpx.AsyncClient(
            timeout=90, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        ) as client:
            r = await client.get(STORE_BASE + "characters.json")
            r.raise_for_status()
            chars = r.json()
            r = await client.get(STORE_BASE + "loc.json")
            r.raise_for_status()
            loc = r.json().get("en", {})
            await _load_extra_avatars(client, chars)
            pfps = {}
            try:
                r = await client.get(STORE_BASE + "pfps.json")
                r.raise_for_status()
                pfps = r.json()
            except Exception:
                log.exception("pfps.json failed")
        _store["loc"] = loc
        _store["pfps"] = pfps
        _store["chars"] = chars


def char_name(avatar_id):
    if str(avatar_id) in EXTRA_NAMES:
        return EXTRA_NAMES[str(avatar_id)]
    info = (_store["chars"] or {}).get(str(avatar_id), {})
    if info.get("_name"):
        return info["_name"]
    h = info.get("NameTextMapHash")
    if h is not None:
        name = (_store["loc"] or {}).get(str(h))
        if name:
            return name
    return f"Character {avatar_id}"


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
def pil_to_jpeg(img):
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
            try:
                r = await client.get(ENKA_UI.format(icon=icon))
                if r.status_code == 200 and r.content:
                    return Image.open(io.BytesIO(r.content)).convert("RGBA")
            except Exception:
                log.exception("icon failed: %s", icon)
            return None

        return await asyncio.gather(*[one(i) for i in icons])


CREDIT = "genshin3rp"
LILAC = (214, 204, 255)
GOLD = (255, 214, 120)
WHITE = (255, 255, 255)
CRIT_PROPS = {"FIGHT_PROP_CRITICAL", "FIGHT_PROP_CRITICAL_HURT"}


def _render_own_card(avatar, name, weapon, arts, imgs):
    import random

    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    splash, weapon_img, art_imgs = imgs[0], imgs[1], imgs[2:]
    W, H = 1500, 830

    def font(size):
        for path in FONT_FILES:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        try:
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    def txt(d, xy, s, f, fill=WHITE, anchor="la", stroke=0):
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

    def fit(d, s, start, limit, minimum=22):
        size = start
        while size > minimum and d.textlength(s, font=font(size)) > limit:
            size -= 2
        return font(size)

    # ---------- خلفية ليل بنفسجي (مثل صورة القروب) ----------
    canvas = Image.new("RGBA", (W, H))
    d = ImageDraw.Draw(canvas)
    top, mid, bot = (14, 16, 50), (40, 34, 98), (96, 80, 168)
    for y in range(H):
        k = y / H
        if k < 0.55:
            t = k / 0.55
            c = tuple(int(top[i] + (mid[i] - top[i]) * t) for i in range(3))
        else:
            t = (k - 0.55) / 0.45
            c = tuple(int(mid[i] + (bot[i] - mid[i]) * t) for i in range(3))
        d.line([(0, y), (W, y)], fill=c + (255,))

    rnd = random.Random(7)
    for _ in range(90):
        x, y = rnd.randint(0, W), rnd.randint(0, int(H * 0.6))
        r = rnd.choice([1, 1, 2])
        d.ellipse((x - r, y - r, x + r, y + r), fill=(235, 230, 255, rnd.randint(90, 220)))

    # أعمدة خفيفة على الجوانب
    cols = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    cd = ImageDraw.Draw(cols)
    for cx, top_y in ((38, 170), (452, 230)):
        cd.rectangle((cx - 26, top_y, cx + 26, H), fill=(70, 60, 140, 120))
        cd.rectangle((cx - 38, top_y - 22, cx + 38, top_y), fill=(90, 78, 165, 140))
    canvas.alpha_composite(cols.filter(ImageFilter.GaussianBlur(2)))

    # هلال
    moon = Image.new("L", (W, H), 0)
    md = ImageDraw.Draw(moon)
    md.ellipse((330, 60, 430, 160), fill=255)
    md.ellipse((356, 48, 456, 148), fill=0)
    canvas.paste(Image.new("RGBA", (W, H), (236, 232, 255, 255)), (0, 0), moon)

    # غيوم
    clouds = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    cl = ImageDraw.Draw(clouds)
    for cx, cy, rx, ry in (
        (150, H - 40, 260, 90),
        (520, H - 10, 300, 100),
        (900, H - 30, 320, 90),
        (1300, H - 20, 300, 100),
        (300, H - 150, 220, 60),
    ):
        cl.ellipse((cx - rx, cy - ry, cx + rx, cy + ry), fill=(205, 195, 255, 85))
    canvas.alpha_composite(clouds.filter(ImageFilter.GaussianBlur(35)))

    # ---------- صورة الشخصية (مع الشفافية) ----------
    if splash is not None:
        scale = H / splash.height
        rw = int(splash.width * scale)
        big = splash.resize((rw, H))
        left = max(0, (rw - 500) // 2)
        canvas.alpha_composite(big.crop((left, 0, left + 500, H)), (0, 0))
    shade = Image.new("RGBA", (500, 240))
    sd = ImageDraw.Draw(shade)
    for y in range(240):
        sd.line([(0, y), (500, y)], fill=(12, 8, 38, int(225 * y / 240)))
    canvas.alpha_composite(shade, (0, H - 240))

    # ---------- اللوحات ----------
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)
    panel = dict(fill=(28, 24, 70, 205), outline=(150, 130, 230, 110), width=2)
    ld.rounded_rectangle((520, 30, 985, H - 30), radius=22, **panel)
    ld.rounded_rectangle((1000, 30, 1470, 170), radius=18, **panel)
    for i in range(5):
        y = 190 + i * 122
        ld.rounded_rectangle((1000, y, 1470, y + 112), radius=18, **panel)
    canvas.alpha_composite(layer)
    d = ImageDraw.Draw(canvas)

    # ---------- الاسم + الحقوق ----------
    lvl = (avatar.get("propMap") or {}).get("4001", {}).get("val", "?")
    cons = len(avatar.get("talentIdList") or [])
    txt(d, (30, H - 140), name, fit(d, name, 54, 450), WHITE, stroke=2)
    txt(d, (30, H - 75), f"Lv. {lvl}    C{cons}", font(30), GOLD, stroke=2)
    txt(d, (26, 20), CREDIT, font(30), LILAC, stroke=3)

    # ---------- الإحصائيات ----------
    fp = avatar.get("fightPropMap") or {}
    rows = [
        ("HP", f"{fp.get('2000', 0):.0f}"),
        ("ATK", f"{fp.get('2001', 0):.0f}"),
        ("DEF", f"{fp.get('2002', 0):.0f}"),
        ("Elemental Mastery", f"{fp.get('28', 0):.0f}"),
        ("Crit Rate", f"{fp.get('20', 0) * 100:.1f}%"),
        ("Crit DMG", f"{fp.get('22', 0) * 100:.1f}%"),
        ("Energy Recharge", f"{fp.get('23', 0) * 100:.1f}%"),
    ]
    best = None
    for key, lab in (
        ("30", "Physical DMG"),
        ("40", "Pyro DMG"),
        ("41", "Electro DMG"),
        ("42", "Hydro DMG"),
        ("43", "Dendro DMG"),
        ("44", "Anemo DMG"),
        ("45", "Geo DMG"),
        ("46", "Cryo DMG"),
    ):
        v = fp.get(key, 0)
        if v > 0 and (best is None or v > best[1]):
            best = (lab, v)
    if best:
        rows.append((best[0], f"{best[1] * 100:.1f}%"))
    if fp.get("26", 0) > 0:
        rows.append(("Healing Bonus", f"{fp['26'] * 100:.1f}%"))
    y = 56
    for lab, val in rows:
        vw = d.textlength(val, font=font(36))
        txt(d, (555, y + 6), lab, fit(d, lab, 27, 395 - vw - 16, 18), LILAC)
        txt(d, (950, y), val, font(36), WHITE, "ra")
        d.line([(555, y + 52), (950, y + 52)], fill=(120, 105, 200, 120), width=2)
        y += 68
    total_cv = sum(artifact_cv(a) for a in arts)
    txt(d, (555, H - 112), "Total Crit Value", font(27), GOLD)
    txt(d, (950, H - 120), f"{total_cv:.1f}", font(42), GOLD, "ra")

    # ---------- السلاح ----------
    if weapon:
        flat = weapon.get("flat") or {}
        if weapon_img is not None:
            wi = weapon_img.resize((110, 110))
            canvas.paste(wi, (1012, 45), wi)
        wname = (_store["loc"] or {}).get(str(flat.get("nameTextMapHash")), "Weapon")
        wlvl = (weapon.get("weapon") or {}).get("level", "?")
        aff = list(((weapon.get("weapon") or {}).get("affixMap") or {}).values())
        ref = f"R{aff[0] + 1}" if aff else ""
        txt(d, (1140, 46), wname, fit(d, wname, 28, 320), WHITE)
        txt(d, (1140, 88), f"Lv. {wlvl}   {ref}", font(24), GOLD)
        parts = []
        for st in flat.get("weaponStats") or []:
            lab, val = stat_text(st.get("appendPropId", ""), st.get("statValue", 0))
            parts.append(f"{lab} {val}")
        line = "   ".join(parts)
        txt(d, (1140, 124), line, fit(d, line, 22, 320, 16), LILAC)
    else:
        txt(d, (1030, 85), "No weapon data", font(24), LILAC)

    # ---------- الآرتيفاكتس ----------
    for i in range(min(5, len(arts))):
        y = 190 + i * 122
        it = arts[i]
        flat = it.get("flat") or {}
        img = art_imgs[i] if i < len(art_imgs) else None
        if img is not None:
            ai = img.resize((96, 96))
            canvas.paste(ai, (1008, y + 8), ai)
        lv = max((it.get("reliquary") or {}).get("level", 1) - 1, 0)
        txt(d, (1056, y + 90), f"+{lv}", font(18), GOLD, "ma", stroke=2)
        main = flat.get("reliquaryMainstat") or {}
        ml, mv = stat_text(main.get("mainPropId", ""), main.get("statValue", 0))
        txt(d, (1118, y + 8), ml, font(19), LILAC)
        txt(d, (1118, y + 32), mv, font(36), WHITE)
        txt(d, (1118, y + 80), f"CV {artifact_cv(it):.1f}", font(19), GOLD)
        sy = y + 6
        for s in (flat.get("reliquarySubstats") or [])[:4]:
            pid = s.get("appendPropId", "")
            sl, sv = stat_text(pid, s.get("statValue", 0))
            col = GOLD if pid in CRIT_PROPS else WHITE
            txt(d, (1262, sy), sl, font(20), LILAC)
            txt(d, (1458, sy), sv, font(20), col, "ra")
            sy += 26

    return pil_to_jpeg(canvas)


async def _generate_own(uid, aid):
    await load_store()
    data = await fetch_player(uid)
    avatar = None
    for a in data.get("avatarInfoList") or []:
        if str(a.get("avatarId")) == str(aid):
            avatar = a
            break
    if avatar is None:
        raise RuntimeError("character details are not public")
    side = ((_store["chars"] or {}).get(str(aid)) or {}).get("SideIconName")
    splash_icon = (
        side.replace("UI_AvatarIcon_Side_", "UI_Gacha_AvatarImg_") if side else None
    )
    weapon, arts = split_equipment(avatar)
    icons = [splash_icon, (weapon or {}).get("flat", {}).get("icon")]
    icons += [(x.get("flat") or {}).get("icon") for x in arts]
    imgs = await _fetch_icons(icons)
    return await asyncio.to_thread(
        _render_own_card, avatar, char_name(aid), weapon, arts, imgs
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
# أوامر البوت
# ----------------------------------------------------------------------
async def cmd_start(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await upd.message.reply_text(
        "هلا! 👋\n\n"
        "1) أرسل الـ UID حقك (أرقام فقط) وأربطه.\n"
        "2) اكتب  حسابي  أو  /myaccount  عشان تشوف بروفايلك.\n"
        "3) اضغط على الشخصية عشان تجيك صورة البيلد.\n\n"
        "مهم: في اللعبة فعّل إظهار تفاصيل الشخصيات في البروفايل."
    )


async def send_account(message, uid):
    await load_store()
    data = await fetch_player(uid)
    p = data.get("playerInfo") or {}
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
        row.append(InlineKeyboardButton(label, callback_data=f"b:{aid}:{uid}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if rows:
        caption += "\nاضغط على شخصية عشان تشوف البيلد 👇"
    else:
        caption += "\nما في شخصيات معروضة في البروفايل (من اللعبة حط شخصيات في العرض)."
    markup = InlineKeyboardMarkup(rows) if rows else None

    img = None
    url = pfp_url(p)
    if url:
        img = await download(url)
    if img:
        await message.reply_photo(photo=img, caption=caption, reply_markup=markup)
    else:
        await message.reply_text(caption, reply_markup=markup)


async def handle_account(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = upd.effective_user.id
    uid = await asyncio.to_thread(get_uid, user_id)
    if not uid:
        await upd.message.reply_text("ما عندك UID مربوط. أرسل الـ UID حقك وأربطه.")
        return
    wait = await upd.message.reply_text("⏳ جاري جلب البروفايل...")
    try:
        await send_account(upd.message, uid)
    except EnkaError as e:
        await upd.message.reply_text(e.arabic())
    except Exception:
        log.exception("account failed")
        await upd.message.reply_text("صار خطأ. جرب مرة ثانية بعد شوي.")
    finally:
        try:
            await wait.delete()
        except Exception:
            pass


async def on_text(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not upd.message or not upd.message.text:
        return
    text = upd.message.text.strip()
    user_id = upd.effective_user.id

    if text.lower() in ACCOUNT_WORDS:
        await handle_account(upd, ctx)
        return

    if not UID_RE.match(text):
        return

    bound = await asyncio.to_thread(get_uid, user_id)
    if bound == text:
        await upd.message.reply_text("حسابك مربوط من قبل ✅\nاكتب  حسابي  عشان تشوف البروفايل.")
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
    if bound:
        msg += f"\n(راح يستبدل الحساب المربوط حاليا: {bound})"
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ ربط", callback_data=f"bind:{text}:{user_id}"),
                InlineKeyboardButton("❌ إلغاء", callback_data=f"cancel:{user_id}"),
            ]
        ]
    )
    await upd.message.reply_text(msg, reply_markup=kb)


async def on_button(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query
    parts = (q.data or "").split(":")
    kind = parts[0]

    # ---- ربط / إلغاء ----
    if kind in ("bind", "cancel"):
        owner = int(parts[-1])
        if q.from_user.id != owner:
            await q.answer("هذا الزر مو لك.", show_alert=True)
            return
        if kind == "cancel":
            await q.answer()
            await q.edit_message_text("تم الإلغاء.")
            return
        uid = parts[1]
        await asyncio.to_thread(set_uid, owner, uid)
        await q.answer("تم الربط ✅")
        await q.edit_message_text(
            f"تم ربط الـ UID: {uid} ✅\nاكتب  حسابي  عشان تشوف البروفايل."
        )
        return

    # ---- بيلد شخصية ----
    if kind == "b" and len(parts) == 3:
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
            new_char = False
            try:
                img = await get_card(uid, aid)
                if img:
                    await ctx.bot.send_photo(chat_id, photo=img, caption=name)
                    sent = True
            except Exception as ex:
                log.exception("card generation failed")
                new_char = False
            if not sent:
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

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("myaccount", handle_account))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    log.info("Bot started")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
