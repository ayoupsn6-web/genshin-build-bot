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
MAX_CARD_CACHE = 10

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
_uid_locks = {}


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


async def generate_cards(uid):
    """يرجع قاموس: avatarId (نص) -> صورة JPEG بالبايتات"""
    from enkacard import encbanner  # يتحمل أول مرة فقط

    async with encbanner.ENC(uid=uid, lang="en") as enc:
        result = await enc.creat(template=1)

    cards = {}
    by_name = {}
    for item in result.card:
        img = getattr(item, "card", None)
        if img is None:
            continue
        data = pil_to_jpeg(img)
        cid = getattr(item, "id", None)
        if cid is not None:
            cards[str(cid)] = data
        name = getattr(item, "name", None)
        if name:
            by_name[str(name).lower()] = data
    for aid in list((_store["chars"] or {}).keys()):
        if aid not in cards:
            nm = char_name(aid).lower()
            if nm in by_name:
                cards[aid] = by_name[nm]
    return cards


async def get_cards(uid):
    cached = _cards_cache.get(uid)
    if cached and time.time() - cached[0] < CARDS_TTL:
        return cached[1]
    lock = _uid_locks.setdefault(uid, asyncio.Lock())
    async with lock:
        cached = _cards_cache.get(uid)
        if cached and time.time() - cached[0] < CARDS_TTL:
            return cached[1]
        cards = await generate_cards(uid)
        _cards_cache[uid] = (time.time(), cards)
        while len(_cards_cache) > MAX_CARD_CACHE:
            oldest = min(_cards_cache, key=lambda x: _cards_cache[x][0])
            _cards_cache.pop(oldest, None)
        return cards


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
            try:
                cards = await get_cards(uid)
                img = cards.get(aid)
                if img:
                    await ctx.bot.send_photo(chat_id, photo=img, caption=name)
                    sent = True
            except Exception:
                log.exception("card generation failed")
            if not sent:
                txt = text_build(data, aid)
                if txt:
                    await ctx.bot.send_message(
                        chat_id,
                        "ما قدرت أسوي الصورة، هذا ملخص نصي بدالها:\n\n" + txt,
                    )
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
