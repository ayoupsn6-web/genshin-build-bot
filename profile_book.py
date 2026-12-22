"""صورة البروفايل على شكل كتاب نقابة المغامرين (القالب: assets/book.png)"""
import math
import os

from PIL import Image, ImageDraw, ImageFont, ImageOps

_HERE = os.path.dirname(os.path.abspath(__file__))


def _asset(name):
    """يدور الملف في assets وإذا ما فيه، جنب bot.py"""
    path = os.path.join(_HERE, "assets", name)
    return path if os.path.isfile(path) else os.path.join(_HERE, name)


_BOOK = _asset("book.png")
_FONT = _asset("Poppins-Bold.ttf")
OX, OY = 246, 94  # إحداثيات الرسم محسوبة على الصورة الأصلية قبل القص

CREAM = (240, 232, 215)
GOLD = (196, 168, 122)
ELEMENTS = {
    "Fire": (232, 98, 55), "Water": (40, 150, 225), "Wind": (70, 190, 150),
    "Electric": (160, 100, 220), "Grass": (110, 180, 45), "Ice": (110, 200, 225),
    "Rock": (215, 160, 40),
}


def _box(x0, y0, x1, y1):
    return (x0 - OX, y0 - OY, x1 - OX, y1 - OY)


def _star(d, cx, cy, r, fill):
    pts = []
    for i in range(8):
        a = math.pi / 4 * i - math.pi / 2
        k = r if i % 2 == 0 else r * 0.34
        pts.append((cx + k * math.cos(a), cy + k * math.sin(a)))
    d.polygon(pts, fill=fill)


def render_book(info, portraits, avatar=None, namecard=None, prep=None, elem_icon=None):
    """
    info: nickname, signature, level, world, uid, theater, stygian, abyss,
          chars = [{name, element, cons, rarity}]
    portraits: صورة لكل شخصية (أو None) بنفس ترتيب chars
    elem_icon(element, size) -> أيقونة العنصر نفسها المستخدمة في بطاقة البيلد
    prep(draw, text, size, max_w) -> (text, font)  لدعم العربي والصيني
    """
    canvas = Image.open(_BOOK).convert("RGBA")
    d = ImageDraw.Draw(canvas)

    def font(size):
        return ImageFont.truetype(_FONT, size)

    def fit(text, size, max_w, min_size=18):
        if any(ord(c) > 0x24F and c not in "•★’" for c in text) and prep:
            return prep(d, text, size, max_w)
        while size > min_size and d.textlength(text, font=font(size)) > max_w:
            size -= 2
        f = font(size)
        if d.textlength(text, font=f) > max_w:
            while len(text) > 1 and d.textlength(text + "…", font=f) > max_w:
                text = text[:-1]
            text += "…"
        return text, f

    def write(x, y, text, size, fill, max_w, anchor="mm"):
        text = str(text)
        star = text.endswith("★")  # خط Poppins ما فيه النجمة، فنرسمها
        text, f = fit(text.rstrip("★"), size, max_w)
        x, y = x - OX, y - OY
        if star:
            x -= size * 0.45
        d.text((x, y), text, font=f, fill=fill, anchor=anchor)
        if star:
            _star(d, x + d.textlength(text, font=f) / 2 + size * 0.5, y, size * 0.45, fill)

    # ---------- النيم كارد + بيانات اللاعب ----------
    slot = _box(916, 162, 1650, 348)
    size = (slot[2] - slot[0], slot[3] - slot[1])
    if namecard is not None:
        card = ImageOps.fit(namecard.convert("RGBA"), size, Image.LANCZOS)
        # تعتيم من اليسار عشان الكلام يبان
        shade = Image.new("RGBA", size, (20, 18, 26, 0))
        alpha = Image.linear_gradient("L").rotate(-90).resize(size)  # يسار غامق
        shade.putalpha(alpha.point(lambda v: 60 + (255 - v) * 110 // 255))
        card = Image.alpha_composite(card, shade)
        mask = Image.new("L", size, 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), 16, fill=255)
        canvas.paste(card, slot[:2], mask)
        d = ImageDraw.Draw(canvas)

    R = 72
    av = Image.new("RGBA", (R * 2, R * 2), (90, 74, 56, 255))
    if avatar is not None:
        av.alpha_composite(ImageOps.fit(avatar.convert("RGBA"), av.size, Image.LANCZOS))
    mask = Image.new("L", (R * 8, R * 8), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, R * 8 - 1, R * 8 - 1), fill=255)
    ax, ay = 1016 - OX, 253 - OY
    canvas.paste(av, (ax - R, ay - R), mask.resize(av.size, Image.LANCZOS))
    d = ImageDraw.Draw(canvas)
    d.ellipse((ax - R - 4, ay - R - 4, ax + R + 4, ay + R + 4), outline=GOLD, width=5)

    write(1122, 208, info.get("nickname") or "?", 48, (255, 255, 255), 500, "lm")
    write(1122, 258, "AR %s • WL %s • UID %s" % (info.get("level", "?"), info.get("world", "?"), info.get("uid", "")), 32, GOLD, 500, "lm")
    if info.get("signature"):
        write(1122, 310, " ".join(str(info["signature"]).split()), 26, CREAM, 505, "lm")

    # ---------- الشخصيات ----------
    chars = info.get("chars", [])[:12]
    # لين 4 شخصيات صف واحد، وأكثر من كذا صفين متوازنين (12 = 6 + 6)
    n_chars = len(chars)
    cols = max(1, n_chars if n_chars <= 4 else (n_chars + 1) // 2)
    cw, ch, gap = {1: (270, 396, 0), 2: (270, 396, 40), 3: (270, 396, 36), 4: (260, 380, 24)}.get(
        n_chars, (184, 270, 12) if cols == 6 else (209, 302, 24))
    rows = [chars[i:i + cols] for i in range(0, n_chars, cols)]  # بنفس ترتيب عرض اللاعب
    vgap = 40
    top = 758 - (len(rows) * ch + (len(rows) - 1) * vgap) // 2
    idx = 0
    for r, row in enumerate(rows):
        x0 = 978 - (len(row) * cw + (len(row) - 1) * gap) // 2
        for col, c in enumerate(row):
            x, y = x0 + col * (cw + gap) - OX, top + r * (ch + vgap) - OY
            five = c.get("rarity", 5) == 5
            tile = Image.new("RGBA", (cw, ch), (233, 226, 212, 255))
            art_h = ch - 50
            art = Image.new("RGBA", (cw - 8, art_h), ((177, 122, 62) if five else (126, 108, 170)) + (255,))
            p = portraits[idx] if idx < len(portraits) else None
            idx += 1
            if p is not None and p.info.get("card"):  # كارد الشخصية يملأ المربع كامل
                art.alpha_composite(ImageOps.fit(p.convert("RGBA"), art.size, Image.LANCZOS, centering=(0.5, 0.2)))
            elif p is not None:  # احتياط: أيقونة الوجه
                p = ImageOps.contain(p.convert("RGBA"), (cw - 8, art_h - 24), Image.LANCZOS)
                art.alpha_composite(p, ((art.width - p.width) // 2, art_h - 24 - p.height))
            td = ImageDraw.Draw(art)
            td.rounded_rectangle((0, art_h - 38, art.width, art_h + 14), 14, fill=(44, 40, 46, 255))
            n = 5 if five else 4
            for i in range(n):
                _star(td, art.width / 2 + (i - (n - 1) / 2) * 27, art_h - 19, 14, (232, 205, 140))
            tile.paste(art, (4, 4))
            icon = elem_icon(c.get("element"), 34) if elem_icon and c.get("element") else None
            if icon is not None:  # خلفية غامقة عشان الأيقونة تبان فوق أي كارد
                ImageDraw.Draw(tile).ellipse((8, 8, 54, 54), fill=(38, 34, 40, 235))
                tile.alpha_composite(icon, (14, 14))
            td = ImageDraw.Draw(tile)
            td.rounded_rectangle((cw - 58, 4, cw - 4, 42), 10, fill=(38, 34, 40, 235))
            td.text((cw - 31, 23), "C%d" % c.get("cons", 0), font=font(25), fill=(255, 255, 255), anchor="mm")
            text, f = fit(c.get("name", "?"), 27, cw - 14, 16)
            td.text((cw / 2, ch - 23), text, font=f, fill=(40, 34, 34), anchor="mm")
            mask = Image.new("L", (cw, ch), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, cw - 1, ch - 1), 14, fill=255)
            canvas.paste(tile, (x, y), mask)
            d = ImageDraw.Draw(canvas)
    if not chars:
        write(978, 758, "No characters in showcase", 40, GOLD, 900)

    # ---------- المربعات ----------
    write(1874, 572, info.get("theater") or "—", 54, CREAM, 440)
    write(1874, 798, info.get("stygian") or "—", 54, CREAM, 440)
    # المربع الثالث: نغطي عنوان UID المرسوم في القالب ونكتب SPIRAL ABYSS
    fill = canvas.getpixel((1628 - 130, 838))
    d.rectangle((1628 - 100, 816, 1628 + 100, 860), fill=fill)
    d.text((1628, 838), "SPIRAL ABYSS", font=font(28), fill=GOLD, anchor="mm")
    write(1874, 1031, info.get("abyss") or "—", 54, CREAM, 440)
    return canvas
