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
# صور البيلد (مكتبة enkacard)
# ----------------------------------------------------------------------
def pil_to_jpeg(img):
    img = img.convert("RGB")
    if max(img.size) > 4000:
        img.thumbnail((4000, 4000))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return buf.getvalue()


def _make_enc(cls, uid, aid):
    """ينشئ ENC بأكثر إعداد تدعمه المكتبة"""
    for kwargs in (
        {"lang": "en", "character_id": str(aid)},
        {"lang": "en"},
        {},
    ):
        try:
            return cls(uid=uid, **kwargs)
        except TypeError:
            continue
    raise TypeError("cannot create ENC")


def _pick_card(result, aid):
    items = [i for i in result.card if getattr(i, "card", None) is not None]
    chosen = None
    for item in items:
        if str(getattr(item, "id", "")) == str(aid):
            chosen = item
            break
    if chosen is None:
        name = char_name(aid).lower()
        for item in items:
            if str(getattr(item, "name", "")).lower() == name:
                chosen = item
                break
    if chosen is None and len(items) == 1:
        chosen = items[0]
    if chosen is None:
        raise RuntimeError("card not found in library result")
    return pil_to_jpeg(chosen.card)


async def _generate_old(uid, aid):
    from enkacard import encbanner  # المكتبة الجاهزة (بطاقة أجمل للشخصيات المدعومة)

    async with _make_enc(encbanner.ENC, uid, aid) as enc:
        result = await enc.creat(template=1)
    return _pick_card(result, aid)


async def generate_card(uid, aid):
    """يجرب المكتبة الجاهزة أول، وإذا ما عرفت الشخصية يرسم البطاقة بنفسه"""
    try:
        return await _generate_old(uid, aid)
    except Exception:
        log.exception("enkacard failed, drawing own card")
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
# رسم البطاقة بنفسنا من بيانات Enka (بدون مكتبة enkacard)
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


def _render_own_card(avatar, name, weapon, arts, imgs):
    from PIL import Image, ImageDraw, ImageFont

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

    def txt(d, xy, s, f, fill=(255, 255, 255), anchor="la"):
        try:
            d.text(xy, s, font=f, fill=fill, anchor=anchor)
        except ValueError:
            x, y = xy
            w = d.textlength(s, font=f)
            if anchor[0] == "r":
                x -= w
            elif anchor[0] == "m":
                x -= w / 2
            d.text((x, y), s, font=f, fill=fill)

    # خلفية متدرجة
    canvas = Image.new("RGBA", (W, H))
    d = ImageDraw.Draw(canvas)
    for y in range(H):
        k = y / H
        d.line(
            [(0, y), (W, y)],
            fill=(int(34 - 14 * k), int(36 - 14 * k), int(52 - 20 * k), 255),
        )

    # صورة الشخصية
    if splash is not None:
        scale = H / splash.height
        rw = int(splash.width * scale)
        big = splash.resize((rw, H))
        left = max(0, (rw - 520) // 2)
        canvas.paste(big.crop((left, 0, left + 520, H)), (0, 0))
    shade = Image.new("RGBA", (520, 260))
    sd = ImageDraw.Draw(shade)
    for y in range(260):
        sd.line([(0, y), (520, y)], fill=(10, 10, 16, int(235 * y / 260)))
    canvas.alpha_composite(shade, (0, H - 260))

    d = ImageDraw.Draw(canvas)
    lvl = (avatar.get("propMap") or {}).get("4001", {}).get("val", "?")
    cons = len(avatar.get("talentIdList") or [])
    txt(d, (30, H - 140), name, font(52))
    txt(d, (30, H - 75), f"Lv. {lvl}    C{cons}", font(30), (255, 214, 120))

    # الإحصائيات
    d.rounded_rectangle((540, 30, 1010, H - 30), radius=22, fill=(40, 42, 60, 255))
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
    y = 60
    for lab, val in rows:
        txt(d, (575, y + 4), lab, font(26), (205, 208, 225))
        txt(d, (975, y), val, font(34), (255, 255, 255), "ra")
        d.line([(575, y + 52), (975, y + 52)], fill=(60, 63, 85, 255), width=2)
        y += 70
    total_cv = sum(artifact_cv(a) for a in arts)
    txt(d, (575, H - 116), "Total Crit Value", font(26), (255, 214, 120))
    txt(d, (975, H - 125), f"{total_cv:.1f}", font(40), (255, 214, 120), "ra")

    # السلاح
    d.rounded_rectangle((1030, 30, 1470, 170), radius=18, fill=(40, 42, 60, 255))
    if weapon:
        flat = weapon.get("flat") or {}
        if weapon_img is not None:
            wi = weapon_img.resize((110, 110))
            canvas.paste(wi, (1042, 45), wi)
        wname = (_store["loc"] or {}).get(str(flat.get("nameTextMapHash")), "Weapon")
        wlvl = (weapon.get("weapon") or {}).get("level", "?")
        aff = list(((weapon.get("weapon") or {}).get("affixMap") or {}).values())
        ref = f"R{aff[0] + 1}" if aff else ""
        txt(d, (1170, 48), wname[:24], font(26))
        txt(d, (1170, 88), f"Lv. {wlvl}   {ref}", font(22), (255, 214, 120))
        parts = []
        for st in flat.get("weaponStats") or []:
            lab, val = stat_text(st.get("appendPropId", ""), st.get("statValue", 0))
            parts.append(f"{lab} {val}")
        txt(d, (1170, 124), "   ".join(parts), font(20), (205, 208, 225))
    else:
        txt(d, (1050, 85), "No weapon data", font(24), (205, 208, 225))

    # الآرتيفاكتس
    y0 = 190
    for i in range(5):
        y = y0 + i * 122
        d.rounded_rectangle((1030, y, 1470, y + 112), radius=18, fill=(40, 42, 60, 255))
        if i >= len(arts):
            continue
        it = arts[i]
        flat = it.get("flat") or {}
        img = art_imgs[i] if i < len(art_imgs) else None
        if img is not None:
            ai = img.resize((96, 96))
            canvas.paste(ai, (1038, y + 8), ai)
        lv = max((it.get("reliquary") or {}).get("level", 1) - 1, 0)
        txt(d, (1086, y + 92), f"+{lv}", font(18), (255, 214, 120), "ma")
        main = flat.get("reliquaryMainstat") or {}
        ml, mv = stat_text(main.get("mainPropId", ""), main.get("statValue", 0))
        txt(d, (1146, y + 10), ml, font(18), (205, 208, 225))
        txt(d, (1146, y + 34), mv, font(34))
        txt(d, (1146, y + 80), f"CV {artifact_cv(it):.1f}", font(18), (255, 214, 120))
        sy = y + 8
        for s in (flat.get("reliquarySubstats") or [])[:4]:
            sl, sv = stat_text(s.get("appendPropId", ""), s.get("statValue", 0))
            txt(d, (1282, sy), sl, font(17), (205, 208, 225))
            txt(d, (1460, sy), sv, font(17), (255, 255, 255), "ra")
            sy += 25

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
