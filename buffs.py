# -*- coding: utf-8 -*-
"""
محرك البفات: يحسب الستات اللي تجي من السلاح والطقم والمهارات وما تطلع في بروفايل اللعبة.

بروفايل اللعبة (Enka) فيه الستات الثابتة بس. أما البفات الشرطية مثل
"بعد الاسكل يزيد الأتاك 20% لمدة 10 ثواني" فما تظهر، فكان البوت يظلم الشخصية.

المصدر: genshin-db (نفس المصدر اللي يستخدمه البوت للمهارات).
ما فيه مكتبات خارجية (urllib فقط). الدوال المتزامنة تتنادى من asyncio.to_thread.
"""
import concurrent.futures
import difflib
import json
import os
import re
import time
import urllib.error
import urllib.request

GDB = "https://raw.githubusercontent.com/theBowja/genshin-db/main/src/data/English/"
GDB_INDEX = "https://raw.githubusercontent.com/theBowja/genshin-db/main/src/data/index/English/"
GDB_API = "https://api.github.com/repos/theBowja/genshin-db/contents/src/data/English/"
UA = "genshin-build-bot/buffs"
TTL_OK, TTL_MISS = 6 * 3600, 300

_cache = {}  # (kind, key) -> (time, data or None)
_dirs = {}  # kind -> (time, [keys])


def norm_key(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


# ----------------------------------------------------------------------
# السحب (مع كاش)
# ----------------------------------------------------------------------
def _get(url, timeout=8):
    hdr = {"User-Agent": UA}
    tok = os.getenv("GITHUB_TOKEN", "").strip()  # اختياري: يرفع ريت ليمت api.github.com من 60 إلى 5000 بالساعة
    if tok and "api.github.com" in url:
        hdr["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


JSD_FLAT = "https://data.jsdelivr.com/v1/package/gh/theBowja/genshin-db@main/flat"
CDN = "https://cdn.jsdelivr.net/gh/theBowja/genshin-db@main/src/data/English/"


def _get_gdb(kind, k, timeout=8):
    """ملف genshin-db: raw.githubusercontent أول، وإذا فشل (ريت ليمت/شبكة) نجرب jsDelivr. 404 يطلع كما هو."""
    try:
        return _get(f"{GDB}{kind}/{k}.json", timeout)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise
    except Exception:
        pass
    return _get(f"{CDN}{kind}/{k}.json", timeout)


def _keys(kind):
    t = _dirs.get(kind)
    if t and time.time() - t[0] < TTL_OK:
        return t[1]
    keys = None
    try:  # ملف فهرس عادي من raw: ما عليه ريت ليمت api.github.com
        keys = list(_get(f"{GDB_INDEX}{kind}.json", 20)["namemap"])
    except Exception:
        keys = None
    try:
        keys = keys or [x["name"][:-5] for x in _get(GDB_API + kind) if x["name"].endswith(".json")]
    except Exception:
        # api.github.com بدون توكن له ريت ليمت (60 طلب/ساعة لكل IP، وسيرفرات Render مشتركة): نجرب jsDelivr
        try:
            pre = f"/src/data/English/{kind}/"
            keys = [f["name"][len(pre):-5] for f in _get(JSD_FLAT, timeout=25).get("files", [])
                    if f["name"].startswith(pre) and f["name"].endswith(".json")]
        except Exception:
            keys = None
    if not keys:
        # api.github.com عليه ريت ليمت وjsDelivr ممكن يتعطل: نجرب شجرة الريبو (طلب واحد)، وبعدين أسماء اللقطة المحفوظة
        try:
            pre = f"src/data/English/{kind}/"
            tree = _get("https://api.github.com/repos/theBowja/genshin-db/git/trees/main?recursive=1", timeout=40).get("tree", [])
            keys = [x["path"][len(pre):-5] for x in tree if x["path"].startswith(pre) and x["path"].endswith(".json")]
        except Exception:
            keys = None
    if not keys and kind == "artifacts" and SNAP["sets"]:
        keys = [norm_key(v.get("n")) for v in SNAP["sets"].values() if v.get("n")]  # اسم الملف = الاسم بدون رموز
    if keys:
        _dirs[kind] = (time.time(), keys)
        return keys
    return t[1] if t else []


# ----------------------------------------------------------------------
# فهرس الأرقام: رقم السلاح / رقم الطقم (setId) -> الاسم الإنجليزي
# يحل مشكلة "Unknown set 123..." لما loc.json (Enka) ما فيه الاسم الجديد بعد.
# genshin-db يحط "id" داخل كل ملف سلاح/طقم، وEnka يعطينا نفس الرقم.
# ----------------------------------------------------------------------
_ids = {}  # kind -> (time, {id(str): name})
TTL_IDS = 24 * 3600


# لقطة كاملة (تتحدث تلقائي وتتخزن في قاعدة البوت): sets = {رقم_الطقم: {n, p2, p4}}، weapons = {رقم: اسم}
SNAP = {"ts": 0.0, "sets": {}, "weapons": {}, "by_name": {}}


def id_name(kind, i):
    """من اللقطة أو الكاش فقط (بدون شبكة). يرجع None إذا ما انعرف"""
    if i is None:
        return None
    if kind == "artifacts" and SNAP["sets"].get(str(i)):
        return SNAP["sets"][str(i)].get("n")
    if kind == "weapons" and SNAP["weapons"].get(str(i)):
        return SNAP["weapons"][str(i)]
    t = _ids.get(kind)
    return t[1].get(str(i)) if t else None


def ids_loaded(kind):
    if (SNAP["sets"] if kind == "artifacts" else SNAP["weapons"]):
        return True
    t = _ids.get(kind)
    return bool(t and time.time() - t[0] < TTL_IDS)


def _pc(d, n):
    for k, v in (d or {}).items():
        if re.fullmatch(rf"(?:effect)?{n}pc", str(k), re.I) and isinstance(v, str):
            return v
    return ""


def build_snapshot():
    """يسحب كل الأطقم (بالتوازي) + فهرس الأسلحة من genshin-db. متزامن: نادِه بـ to_thread. يرجع dict أو None"""
    keys = _keys("artifacts")
    sets = {}

    def one(k):
        try:
            d = _get_gdb("artifacts", k, 12)
        except Exception:
            return None
        if not isinstance(d, dict) or d.get("id") is None or not d.get("name"):
            return None
        return str(d["id"]), {"n": d["name"], "p2": _pc(d, 2), "p4": _pc(d, 4)}

    if keys:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            for r in ex.map(one, keys):
                if r:
                    sets[r[0]] = r[1]
    if not sets:
        return None
    _ids.pop("weapons", None)
    weapons = load_ids("weapons") or {}
    return {"ts": time.time(), "sets": sets, "weapons": weapons}


def load_snapshot(d):
    if not isinstance(d, dict) or not d.get("sets"):
        return False
    SNAP["ts"] = float(d.get("ts") or 0)
    SNAP["sets"] = d["sets"]
    SNAP["weapons"] = d.get("weapons") or SNAP["weapons"]
    SNAP["by_name"] = {norm_key(v.get("n")): sid for sid, v in SNAP["sets"].items() if v.get("n")}
    return True


def snapshot_info():
    return {"ts": SNAP["ts"], "sets": len(SNAP["sets"]), "weapons": len(SNAP["weapons"])}


# ----------------------------------------------------------------------
# إضافات الأدمن اليدوية (تتخزن في قاعدة البوت وتتحمل عند التشغيل)
# ----------------------------------------------------------------------
MANUAL_SET_DB = {}  # norm_key(الاسم) -> {"name","id","p4","p2"}
MANUAL_WEAPONS = {}  # norm_key(الاسم) -> {"name","id","text"}
STACK_OVERRIDES = {}  # f"{norm_key(src)}|{stat}" -> عدد الستاكات


def manual_set_name(sid):
    for v in MANUAL_SET_DB.values():
        if sid and str(v.get("id") or "") == str(sid):
            return v.get("name")
    return None


def manual_weapon_name(wid):
    for v in MANUAL_WEAPONS.values():
        if wid and str(v.get("id") or "") == str(wid):
            return v.get("name")
    return None


def load_ids(kind):
    """يبني فهرس id->name بسحب كل ملفات الفئة بالتوازي (مرة كل 24 ساعة). متزامن: نادِه بـ to_thread"""
    if ids_loaded(kind):
        return _ids[kind][1]
    keys = _keys(kind)
    out = {}

    def one(k):
        try:
            d = _get_gdb(kind, k, 10)
            return d.get("id"), d.get("name")
        except Exception:
            return None, None

    if keys:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            for i, n in ex.map(one, keys):
                if i is not None and n:
                    out[str(i)] = n
    if out:
        _ids[kind] = (time.time(), out)
    return out


def fetch(kind, name):
    """يرجع ملف genshin-db (dict) أو None. kind: weapons / artifacts / talents / constellations"""
    key = norm_key(name)
    if not key:
        return None
    hit = _cache.get((kind, key))
    if hit and time.time() - hit[0] < (TTL_OK if hit[1] else TTL_MISS):
        return hit[1]
    data = None
    cands = [key]
    tried_list = False
    while cands:
        k = cands.pop(0)
        try:
            data = _get_gdb(kind, k, 8)
            break
        except urllib.error.HTTPError as e:
            # اسم الملف مختلف شوي (404): نجرب أقرب اسم. أي خطأ ثاني (403 ريت ليمت...) نوقف
            if e.code == 404 and not tried_list:
                tried_list = True
                cands += difflib.get_close_matches(key, _keys(kind), n=1, cutoff=0.85)
        except Exception:
            break  # الشبكة بطيئة/واقفة: لا نكرر ونعطّل المستخدم
    _cache[(kind, key)] = (time.time(), data)
    return data


# ----------------------------------------------------------------------
# استخراج البفات من النص
# ----------------------------------------------------------------------
_STATS = [
    ("CD", r"crit(?:ical)?\.?\s*(?:dmg|damage)"),
    ("CR", r"crit(?:ical)?\.?\s*rate"),
    ("ER", r"energy\s*recharge"),
    ("EM", r"elemental\s*mastery"),
    ("HP", r"max\s*hp"),
    ("ATK", r"\batk\b|\battack\b"),
    ("DEF", r"\bdef\b|\bdefense\b"),
]
_NUM = r"(\d+(?:\.\d+)?)\s*(%?)"
_UP = r"(?:increas\w*|rais\w*|boost\w*)"
_TEAM_EXCL = re.compile(
    r"(?:opponents?|enem(?:y|ies))['\u2019]s?\s|other (?:nearby )?(?:party members|characters)|active character|except (?:the )?wielder",
    re.I,
)
_STACK = re.compile(r"stack|per |for every|each ", re.I)
_TEAM_ALL = re.compile(r"all (?:nearby )?(?:party members|characters)|(?:nearby|your) party members", re.I)
_ELEM_COND = re.compile(r"\b(?:pyro|hydro|electro|cryo|anemo|geo|dendro)\b[^.]{0,40}(?:party members|characters)|elemental type|if (?:there|the party)", re.I)
_OF_STAT = re.compile(
    r"\s*of\s+(?:the\s+)?(?:wielder'?s?\s+|character'?s?\s+|their\s+|your\s+)?(?:max\s*hp|atk|def|elemental mastery|energy recharge)",
    re.I,
)


def clean(t):
    t = re.sub(r"<[^>]+>", "", t or "")
    t = t.replace("*", "").replace("\\n", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", t).strip()


def sentences(t):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|·", clean(t)) if s.strip()]


# "Normal/Charged/Plunging Attack (DMG)" و "ATK SPD" و "Physical ATK DMG" مو ستات ATK.
# كان البوت يقراها ATK ويزود الأتاك زيادة (مثل Gladiator's Finale = +35% ATK غلط).
_ATK_NOISE = re.compile(
    r"\b(?:normal|charged|plunging)(?:\s*(?:,|/|and|or|&)\s*(?:normal|charged|plunging))*\s+(?:attacks?|atk)\b(?:\s*(?:dmg|damage|spd|speed)\b)?"
    r"|\b(?:attack|atk)\s*(?:spd|speed)\b"
    r"|\bphysical\s+(?:attack|atk)\b(?:\s*(?:dmg|damage)\b)?"
    r"|\b(?:attack|atk)\s+(?:dmg|damage)\b",
    re.I,
)


def _scrub(s):
    return _ATK_NOISE.sub("NormHit", s)


_TIERS = re.compile(r"((?:\s*/\s*\d+(?:\.\d+)?\s*%?)+)")


def _match_stat(s, pat):
    """يرجع (قيمة, نسبة؟) لأول بف يطابق، أو None"""
    forms = (
        rf"(?:{pat})[^.%]{{0,40}}?{_UP}\s+by\s+{_NUM}",  # ATK is increased by 20%
        rf"{_UP}[^.%]{{0,60}}?(?:{pat})[^.%]{{0,20}}?\bby\s+{_NUM}",  # Increases ATK by 20%
        rf"(?:gains?|obtains?|receives?)\s+(?:an?\s+)?{_NUM}\s*(?:bonus\s+)?(?:{pat})",  # gains 12% ATK
        rf"(?:{pat})\s*\+\s*{_NUM}",  # ATK +20%
        rf"(?:\band|,)\s+(?:an?\s+)?{_NUM}\s*(?:{pat})\s+(?:increase|bonus)",  # gains a 11% ATK increase and a 7% CRIT Rate increase
        rf"(?:\band|,)\s+(?:{_UP}\s+)?(?:{pat})[^.%]{{0,20}}?\bby\s+{_NUM}",  # Increases ATK by 20% and CRIT DMG by 70%
    )
    for f in forms:
        for m in re.finditer(f, s, re.I):
            tail = s[m.end(): m.end() + 60]
            if _OF_STAT.match(tail):  # "ATK by 0.5% of Max HP" = تحويل، مو بف مباشر
                continue
            val, pct = float(m.group(1)), m.group(2) == "%"
            tm = _TIERS.match(s[m.end():])  # مستويات "7%/16%/25%" أو "24/48/80%": ناخذ الأعلى (الستاكات كاملة)
            if tm:
                last = re.findall(r"\d+(?:\.\d+)?\s*%?", tm.group(1))[-1]
                val, pct = float(re.match(r"\d+(?:\.\d+)?", last).group(0)), pct or "%" in last
            return val, pct
    return None


_UNITS = r"(?:stacks?|times?|characters?|party\s+members?|members?|elements?|types?|enemies|opponents)"
_MAXSTACK = re.compile(
    rf"(?:max(?:imum)?\.?|up\s+to|count(?:s|ed)?\s+up\s+to|can\s+(?:be\s+)?stack(?:ed)?(?:\s+up\s+to)?|stack(?:s|ing)?(?:\s+up\s+to)?)\s*(?:of\s+)?(\d+)\s*{_UNITS}\b"
    r"|(\d+)\s*stacks?\s*max|max(?:imum)?\s*stacks?\s*[:：]?\s*(\d+)",
    re.I,
)
_NEXT_STACK = re.compile(
    r"^(?:max|up to|can (?:be )?stack|this effect (?:can|will) (?:stack|count)|stacks? up to|\d+ stacks? max|"
    r"each of the aforementioned|the aforementioned|counts? up to)",
    re.I,
)
_POOL = re.compile(r"aforementioned\s+buffs?\s+(?:will\s+)?count\s+up\s+to\s+(\d+)", re.I)
_STACK_STRICT = re.compile(r"stack|for (?:each|every)|per (?:stack|party|character|element|point)", re.I)


def _max_stacks(sents, i):
    """أقصى ستاكات للبف: من نفس الجملة، أو من الجملة اللي بعدها إذا تبدأ بـ Max N / count up to N"""
    ctx = sents[i]
    if i + 1 < len(sents) and (_NEXT_STACK.match(sents[i + 1]) or re.match(r"this\s+(?:further\s+)?(?:increase|effect|bonus|buff)", sents[i + 1], re.I)):
        ctx += " " + sents[i + 1]
    m = _MAXSTACK.search(ctx)
    if m:
        n = int(next(g for g in m.groups() if g))
        return n if 1 < n <= 10 else 1
    return 1


_ST = r"(?:ATK|DEF|Max HP|HP|Elemental Mastery)"
_DMG_SCALE = [re.compile(p, re.I) for p in (
    # "DMG of X is increased by Arlecchino's ATK multiplied by 700%": مضاعف ضرر، مو زيادة ستات
    rf"\bDMG\b[^.,;]{{0,80}}?\b(?:increased|boosted|enhanced|raised)\s+by\b[^.,;]*?\b{_ST}\b[^.,;]*",
    rf"\b{_ST}\s+multiplied\s+by[^.,;]*",
    rf"\b(?:deals?|dealing|inflicts?|equal to|equivalent to|additional|extra)\b[^.,;]{{0,60}}?\d+(?:\.\d+)?%\s+of\b[^.,;]{{0,30}}\b{_ST}\b[^.,;]*",
    rf"\d+(?:\.\d+)?%\s+of\b[^.,;]{{0,25}}\b{_ST}\b[^.,;]{{0,30}}\b(?:as\s+)?(?:\w+\s+){{0,2}}DMG\b",
)]


def _strip_dmg(s):
    """يشيل جمل الضرر (نسبة من الأتاك/HP كضربة) عشان ما تنحسب كأنها زيادة في ستات الشخصية"""
    for p in _DMG_SCALE:
        s = p.sub(" ", s)
    return s


def extract(text, src, kind):
    """
    يرجع بفات الشخصية نفسها من نص (الدايم والشرطي).
    بروفايل اللعبة ما يحسب باسفات السلاح والمهارات إلا لما تستخدم الشخصية (جربناها: أتاك 2202 صار 2396)،
    فنحسب الكل. الـ2pc للطقم الوحيد اللي ما نحسبه لأنه ستات عادي موجود في البروفايل.
    """
    out = []
    sents = sentences(text)
    for i, s in enumerate(sents):
        if _TEAM_EXCL.search(s):
            continue
        ms = _strip_dmg(_scrub(s))
        for stat, pat in _STATS:
            r = _match_stat(ms, pat)
            if not r:
                continue
            if stat == "EM" and re.search(r"(?:characters|members)\s+(?:of|with)\s+(?:other|different)\s+Elemental", s, re.I):
                continue  # مثل C1 أناستاسيا: EM لشخصيات من عنصر ثاني، مو لها
            val, pct = r
            if stat in ("CR", "CD", "ER") and not pct:
                continue
            if stat == "EM" and pct:
                continue
            if pct and stat in ("ATK", "HP", "DEF") and val > 250:
                continue  # زيادة ستات فوق 250% مستحيلة: غالبا مضاعف ضرر ما انلقط
            stacks = _max_stacks(sents, i)
            if val < (0.5 if stacks > 1 else (2 if pct else 10)):  # أرقام صغيرة = شي ثانوي (إلا لو لها ستاكات)
                continue
            item = {"src": src, "kind": kind, "stat": stat, "val": val, "pct": pct,
                    "stack": bool(_STACK.search(s)), "stacks": stacks, "text": s[:140], "_i": i}
            if _TEAM_ALL.search(s) and not _ELEM_COND.search(s):
                item["team"] = True  # يوصل لكل الفريق (يستعمله تقييم الفريق)
            ov = STACK_OVERRIDES.get(f"{norm_key(src)}|{stat}")
            if ov:
                item["stacks"], item["stack"] = int(ov), True
            elif stacks == 1 and _STACK_STRICT.search(s):
                item["uncertain"] = True  # يتراكم لكن ما قدرنا نقرا الحد الأقصى: حسبناه مرة وحدة (ونبلغ الأدمن)
            out.append(item)
    # مجمّع أعضاء الفريق: "Each of the aforementioned buffs will count up to 3 characters" (Gilded Dreams)
    # الأتاك والماستري يتقاسمون نفس الـ3 أعضاء، فنعلّمهم بمجمّع واحد ويوزعهم التقييم على الأنسب
    for j, s in enumerate(sents):
        m = _POOL.search(s)
        if not m:
            continue
        n = int(m.group(1))
        grp = [it for it in out if j - 3 <= it["_i"] < j and re.search(r"for (?:each|every)|per ", sents[it["_i"]], re.I)]
        if len({it["stat"] for it in grp}) >= 2:
            for it in grp:
                it.update(pool=f"{norm_key(src)}#{j}", pool_n=n, stacks=n, stack=True)
                it.pop("uncertain", None)
    for it in out:
        it.pop("_i", None)
    return out


def fill(effect, params):
    """يعوّض {0} {1} في وصف السلاح بقيم الرفاين"""
    def rep(m):
        i = int(m.group(1))
        return str(params[i]) if i < len(params) else m.group(0)
    return re.sub(r"\{(\d+)\}", rep, effect or "")


# ----------------------------------------------------------------------
# البفات التحويلية: ستات تتحول لستات ثانية (HP→ATK للهوما، EM→ATK، DEF→ATK ...)
# هذي ما نقدر نحسبها من النص لوحده، لازم ستات البروفايل الفعلية، فنخزنها كنسبة
# ونحلها في resolve() بعد ما نعرف الستات.
# ----------------------------------------------------------------------
_V = r"(?P<v>\d+(?:\.\d+)?)\s*%"
_OWN = r"(?:(?:the\s+)?(?:wielder|equipping character|character|their|his|her|its|your)(?:['\u2019]s)?\s+)?(?:total\s+)?"
_SRC = r"(?P<base>base\s+)?(?P<src>max\s*hp|elemental\s*mastery|energy\s*recharge|hp|atk|attack|def(?:ense)?)\b"
_TGT = r"(?P<tgt>atk|attack|max\s*hp|hp|def(?:ense)?|elemental\s*mastery)\b"
_TGTX = r"(?P<tgt>atk|attack|max\s*hp|hp|def(?:ense)?|elemental\s*mastery|energy\s*recharge)\b"
_PRE = r"(?:\w+['\u2019]s\s+)?"
_C = re.I
_CONV_PATTERNS = [
    # gains 52% of their Elemental Mastery as bonus ATK
    re.compile(rf"{_V}\s+of\s+{_OWN}{_SRC}\s+(?:converted\s+)?(?:as|to|into)\s+(?:an?\s+)?(?:bonus\s+|extra\s+)?{_TGT}", _C),
    # ATK Bonus based on 0.8% of the wielder's Max HP
    re.compile(rf"{_TGT}\s+bonus\s+based\s+on\s+{_V}\s+of\s+{_OWN}{_SRC}", _C),
    # ATK is increased by 20% of Max HP / by an amount equal to ...
    re.compile(rf"{_TGT}\s+(?:is\s+|are\s+|will\s+be\s+)?{_UP}\s+(?:by\s+)?(?:an\s+amount\s+equal\s+to\s+)?{_V}\s+of\s+{_OWN}{_SRC}", _C),
    # Increases ATK by 57.6% of DEF
    re.compile(rf"{_UP}\s+{_PRE}{_TGT}\s+by\s+(?:an\s+amount\s+equal\s+to\s+)?{_V}\s+of\s+{_OWN}{_SRC}", _C),
]
_PER_POINT = re.compile(
    rf"{_UP}\s+{_PRE}{_TGTX}\s+by\s+(?P<v>\d+(?:\.\d+)?)\s*%\s+for\s+(?:every|each)\s+point\s+of\s+{_OWN}{_SRC}", _C
)
_ADDITIONAL = re.compile(rf"(?:additional|further|extra)\s+{_V}\s+of\s+{_OWN}{_SRC}", _C)
_THRESH = re.compile(r"(?:over|above|beyond|exceeding)\s+(\d+(?:\.\d+)?)", _C)
_CAP_BASE = re.compile(r"(?:max(?:imum)?|up to)\s*(?:of\s+)?(\d+(?:\.\d+)?)\s*%\s+of\s+(?:\w+\s+)?base\s+atk", _C)
_CAP_ABS = re.compile(r"(?:up to|max(?:imum)?(?:\s+of)?)\s+(\d+(?:\.\d+)?)\b(?!\s*(?:%|stack|time|s\b|\d))", _C)
_CAP_PCT = re.compile(r"(?:up to|max(?:imum)?(?:\s+of)?)\s+(\d+(?:\.\d+)?)\s*%(?!\s+of)", _C)
_TEAM_CUT = re.compile(r",?\s*(?:with\s+|while\s+)?(?:the\s+)?(?:nearby\s+)?party members", _C)

_STAT_NAME = {"maxhp": "HP", "hp": "HP", "atk": "ATK", "attack": "ATK", "def": "DEF", "defense": "DEF",
              "elementalmastery": "EM", "energyrecharge": "ER"}


def _stat_of(txt):
    return _STAT_NAME.get(re.sub(r"\s+", "", (txt or "").lower()))


def _conv_item(src_name, kind, tgt, frm, ratio, base, s, **kw):
    d = {"src": src_name, "kind": kind, "stat": tgt, "conv": True, "from": frm, "ratio": ratio,
         "base": bool(base), "per_point": False, "threshold": 0.0, "cap": None, "cap_base": None,
         "val": 0, "pct": False, "stack": False, "text": s[:140]}
    d.update(kw)
    return d


def extract_conv(text, src_name, kind):
    """يطلع البفات التحويلية من نص (سلاح/طقم/بسيف/كونستليشن)"""
    out = []
    last_tgt = None
    for s in sentences(text):
        s = _scrub(_TEAM_CUT.split(s)[0])
        if _TEAM_EXCL.search(s):
            continue
        cb = _CAP_BASE.search(s)
        ca = _CAP_ABS.search(s)
        kw = {"cap_base": float(cb.group(1)) / 100 if cb else None,
              "cap": float(ca.group(1)) if (ca and not cb) else None}
        found = False
        m = _PER_POINT.search(s)
        if m:
            tgt, frm = _stat_of(m.group("tgt")), _stat_of(m.group("src"))
            if tgt and frm and tgt != frm:
                th = _THRESH.search(s)
                cp = _CAP_PCT.search(clean(text))  # الحد الأقصى غالبا بجملة لوحدها
                if cp:
                    kw["cap"] = float(cp.group(1))
                out.append(_conv_item(src_name, kind, tgt, frm, float(m.group("v")), m.group("base"), s,
                                      per_point=True, threshold=float(th.group(1)) if th else 0.0, **kw))
                last_tgt, found = tgt, True
        if not found:
            for p in _CONV_PATTERNS:
                m = p.search(s)
                if not m:
                    continue
                tgt, frm = _stat_of(m.group("tgt")), _stat_of(m.group("src"))
                if not tgt or not frm or tgt == frm or tgt == "ER":
                    continue
                out.append(_conv_item(src_name, kind, tgt, frm, float(m.group("v")) / 100, m.group("base"), s, **kw))
                last_tgt, found = tgt, True
                break
        if not found and last_tgt:
            m = _ADDITIONAL.search(s)
            if m:
                frm = _stat_of(m.group("src"))
                if frm and frm != last_tgt:
                    out.append(_conv_item(src_name, kind, last_tgt, frm, float(m.group("v")) / 100,
                                          m.group("base"), s, **kw))
    return out


def label_convs(t, src_name, kind, level=10):
    """تحويلات المهارات (مثل هوتاو: HP→ATK) تجي أرقامها في attributes مو في الوصف"""
    attrs = t.get("attributes") or {}
    labels, params = attrs.get("labels") or [], attrs.get("parameters") or {}
    desc = clean(t.get("description") or "")
    out = []
    for lab in labels:
        head = lab.split("|")[0]
        m = re.search(r"\{param(\d+):([^}]*)\}", lab)
        if not m or not re.search(r"conver|ratio|bonus", head, re.I) or re.search(r"dmg|damage|heal|cd|cost|duration", head, re.I):
            continue
        tm = re.search(_TGT, head, re.I)
        if not tm:
            continue
        tgt = _stat_of(tm.group("tgt"))
        sm = re.search(rf"{_SRC}\s*(?:to|->|→)\s*{_TGT}", head, re.I)
        frm = _stat_of(sm.group("src")) if sm else None
        if sm:
            tgt = _stat_of(sm.group("tgt"))
        if not frm:
            dm = re.search(rf"(?:based on|from|according to)\s+(?:the\s+)?(?:\w+['\u2019]s\s+)?{_SRC}", desc, re.I)
            frm = _stat_of(dm.group("src")) if dm else None
        arr = params.get(f"param{m.group(1)}") or []
        if not (tgt and frm and tgt != frm and arr and "P" in m.group(2)):
            continue
        v = arr[min(max(int(level), 1), len(arr)) - 1]
        if isinstance(v, (int, float)) and 0 < v <= 5:
            out.append(_conv_item(src_name, kind, tgt, frm, float(v), False, head))
    return out


_DIRECT_BASE = {"HP": "1", "ATK": "4", "DEF": "7"}


def resolve(fp, found):
    """
    يحوّل البفات التحويلية لأرقام فعلية حسب ستات البروفايل.
    يرجع (قائمة بدون التحويلات + بفات مسطّحة محسوبة).
    المصدر = ستات البروفايل + البفات المباشرة لنفس الستات (مثل +20% HP من الهوما قبل ما تتحول).
    """
    fp = fp or {}
    tot = {"HP": fp.get("2000", 0), "ATK": fp.get("2001", 0), "DEF": fp.get("2002", 0),
           "EM": fp.get("28", 0), "ER": fp.get("23", 0) * 100}
    base = {k: fp.get(v, 0) for k, v in _DIRECT_BASE.items()}
    plain = [b for b in found if not b.get("conv")]
    convs = [b for b in found if b.get("conv")]
    for b in plain:  # البفات المباشرة تدخل في المصدر
        if b.get("info_only") or b.get("pool"):
            continue
        st = b["stat"]
        if st in tot:
            v = b["val"] * max(int(b.get("stacks") or 1), 1)
            tot[st] += (v / 100 * base.get(st, 0)) if (b["pct"] and st in base) else (v if st != "ER" or b["pct"] else 0)
    out = list(plain)
    # التحويلات اللي مصدرها ستات مو ناتج تحويل نحسبها أول، وبعدين الباقي
    convs.sort(key=lambda c: c["from"] in {x["stat"] for x in convs})
    for c in convs:
        frm = c["from"]
        sv = base.get(frm, 0) if c["base"] and frm in base else tot.get(frm, 0)
        if c["per_point"]:
            amt, pct = c["ratio"] * max(sv - c["threshold"], 0), True  # نقاط مئوية (مثل ER)
        else:
            amt, pct = c["ratio"] * sv, False
        if c["cap_base"] is not None:
            amt = min(amt, c["cap_base"] * base.get("ATK", 0))
        if c["cap"] is not None and c["per_point"]:
            amt = min(amt, c["cap"])
        if amt <= 0:
            continue
        tot[c["stat"]] = tot.get(c["stat"], 0) + amt
        out.append({"src": f'{c["src"]} ({frm}→{c["stat"]})', "kind": c["kind"], "stat": c["stat"],
                    "val": round(amt, 1), "pct": pct, "stack": False, "conv": False,
                    "text": f'{c["ratio"] * (1 if c["per_point"] else 100):g}% of {frm} = {sv:.0f}'})
    return out


# ----------------------------------------------------------------------
# تجميع كل بفات الشخصية
# ----------------------------------------------------------------------
def weapon_buffs(name, refine):
    d = fetch("weapons", name)
    man = MANUAL_WEAPONS.get(norm_key(name))
    if (not d or not (d.get("r1") or d.get("effect"))) and man and man.get("text"):
        return extract(man["text"], name, "weapon") + extract_conv(man["text"], name, "weapon")
    if not d:
        return None
    n = max(1, min(int(refine or 1), 5))
    r = d.get(f"r{n}") or d.get("r1")
    if isinstance(r, dict):  # الصيغة الجديدة: r1..r5 = {description, values} والنص جاهز بالأرقام
        txt = r.get("description") or ""
    else:  # الصيغة القديمة: effect فيه {0} و r1..r5 = قائمة قيم
        txt = fill(d.get("effect") or "", r or [])
    if not txt:
        return None  # نص فاضي = ما قدرنا نقراه (نبلغ المستخدم بدل ما نسكت)
    return extract(txt, name, "weapon") + extract_conv(txt, name, "weapon")


# أطقم جديدة ما وصلت genshin-db أو نصها ما ينقرا آليا. تتحط يدوي (4pc فقط).
# القيم مبدئية حسب المعلن، عدّلها إذا تغيرت. تفترض إن الشروط كلها شغالة.
MANUAL_SETS = {
    "epochaladvent": [  # Undying Radiance +20% CR (كريو)، + Stellar Glimmer +20% = 40
        {"stat": "CR", "val": 40.0, "pct": True, "stack": False,
         "text": "Undying Radiance +20 CR, Stellar Glimmer +20 CR"},
    ],
}


def artifact_buffs(set_name):
    """4pc فقط: الـ2pc موجود أصلا في بروفايل اللعبة"""
    key = norm_key(set_name)
    nm = f"{set_name} (4pc)"
    man_db = MANUAL_SET_DB.get(key)
    if man_db and man_db.get("p4"):
        return extract(man_db["p4"], nm, "artifact") + extract_conv(man_db["p4"], nm, "artifact")
    manual = MANUAL_SETS.get(key)
    if manual:
        return [dict(m, src=nm, kind="artifact", conv=False) for m in manual]
    sid = SNAP["by_name"].get(key)
    txt = (SNAP["sets"].get(sid) or {}).get("p4") if sid else ""
    if not txt:
        d = fetch("artifacts", set_name)
        if not d:
            return None
        txt = _pc(d, 4)
    return extract(txt, nm, "artifact") + extract_conv(txt, nm, "artifact")


# ----------------------------------------------------------------------
# بيانات شخصية يدوية (للشخصيات الجديدة اللي genshin-db ما حدّثها بعد)
# تُستخدم فقط لما المصدر ما عنده هذي الخانة؛ إذا المصدر تحدّث ياخذ بياناته هو تلقائي.
# الشكل: {norm_key(اسم الشخصية): {خانة: نص}} والخانات: p1 p2 p3 (باسف) / s (سكل) / b (برست) / c1..c6 (كونستليشن)
# البوت يحمّلها من قاعدته عند التشغيل (buffs.MANUAL_KITS.update(...)).
# ----------------------------------------------------------------------
MANUAL_KITS = {}
KIT_SLOTS = {"p1": "passive1", "p2": "passive2", "p3": "passive3", "s": "combat2", "b": "combat3",
             **{f"c{i}": f"c{i}" for i in range(1, 7)}}


def _kit_item_flags(items, nm, d):
    # بف يتوزع لو في أحد مختوم (Sealed): الـDPS ياخذ نصيب الكل = 4× (مثل The Radiant Reign of Night)
    dl = d.lower()
    if ("sealed" in dl and ("split" in dl or "divid" in dl)) or norm_key(nm) == "theradiantreignofnight":
        for it in items:
            if it["stat"] == "CD" and it["pct"]:
                # سبورت وانختمت = ما ياخذ البف (يتقسم على التيم)، DPS = ياخذ نصيب الكل (4×).
                # ما نحسب الـ12% في الستات؛ نعرض رقم الـDPS كمعلومة فقط.
                it["alt_val"], it["alt_label"] = it["val"] * 4, "if DPS"
                it["info_only"] = True
    return items


def kit_status(char_name_en):
    """(auto_ok, manual_slots): هل المصدر عنده بيانات الشخصية؟ وكم خانة يدوية مخزنة لها"""
    talents = fetch("talents", char_name_en) or {}
    auto_ok = any(clean((talents.get(k) or {}).get("description")) for k in ("passive1", "passive2", "passive3"))
    return auto_ok, sorted((MANUAL_KITS.get(norm_key(char_name_en)) or {}).keys())


def kit_buffs(char_name_en, cons, talent_level=10):
    """
    بفات الشخصية. يرجع None إذا الشخصية جديدة (المصدر ما عنده بياناتها ولا في بيانات يدوية) عشان البوت
    يقول للمستخدم "استنى التحديث" بدل ما يعطيه أرقام ناقصة. لكل خانة: المصدر أول، واليدوي فقط إذا المصدر فاضي.
    """
    key = norm_key(char_name_en)
    if not key:
        return None
    man = MANUAL_KITS.get(key) or {}
    talents = fetch("talents", char_name_en) or {}
    consts = (fetch("constellations", char_name_en) or {}) if int(cons or 0) > 0 else {}
    auto_ok = any(clean((talents.get(k) or {}).get("description")) for k in ("passive1", "passive2", "passive3"))
    if not auto_ok and not man:
        return None
    out = []
    for slot, k in (("p1", "passive1"), ("p2", "passive2"), ("p3", "passive3")):
        t = talents.get(k) or {}
        d, nm = t.get("description") or "", t.get("name") or k
        if not clean(d) and man.get(slot):
            d, nm = man[slot], f"Passive {slot[1]} (manual)"
        if not clean(d):
            continue
        items = _kit_item_flags(extract(d, nm, "passive"), nm, d)
        out += items + extract_conv(d, nm, "passive")
    for slot, k in (("s", "combat2"), ("b", "combat3")):  # السكل والبرست (فيها تحويلات مثل هوتاو)
        t = talents.get(k) or {}
        d, nm = t.get("description") or "", t.get("name") or k
        if clean(d):
            out += extract_conv(d, nm, "talent") + label_convs(t, nm, "talent", talent_level)
        elif man.get(slot):
            nm = f"{'Skill' if slot == 's' else 'Burst'} (manual)"
            out += extract(man[slot], nm, "talent") + extract_conv(man[slot], nm, "talent")
    for i in range(1, min(int(cons or 0), 6) + 1):
        c = consts.get(f"c{i}") or {}
        d = c.get("effect") or c.get("description") or ""
        nm = f"C{i} {c.get('name') or ''}".strip()
        if not clean(d) and man.get(f"c{i}"):
            d, nm = man[f"c{i}"], f"C{i} (manual)"
        if clean(d):
            out += extract(d, nm, "const") + extract_conv(d, nm, "const")
    return out


def collect_raw(char_name_en, cons, weapon_name, refine, set_counts, talent_level=10):
    """يسحب كل المصادر بالتوازي (بدل واحد واحد). يرجع (بفات خام فيها التحويلات, ناقص)"""
    jobs = [("مهارات الشخصية", kit_buffs, (char_name_en, cons, talent_level))]
    if weapon_name:
        jobs.append((f"السلاح {weapon_name}", weapon_buffs, (weapon_name, refine)))
    for sname, cnt in (set_counts or {}).items():
        if cnt >= 4:
            if sname.startswith("Unknown set"):  # اسمه ما انعرف: ما نضيع وقت بالسحب
                jobs.append((f"طقم {sname}", lambda: None, ()))
                continue
            jobs.append((f"طقم {sname}", artifact_buffs, (sname,)))
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=6)
    try:
        futs = [(label, ex.submit(fn, *args)) for label, fn, args in jobs]
        buffs, missing = [], []
        deadline = time.time() + 35
        for label, f in futs:
            try:
                r = f.result(timeout=max(deadline - time.time(), 0.1))
            except Exception:
                r = None
            if r is None:
                missing.append(label)
            else:
                buffs += r
        return buffs, missing
    finally:
        ex.shutdown(wait=False)


def collect(char_name_en, cons, weapon_name, refine, set_counts, fp=None, talent_level=10):
    """يرجع (قائمة البفات النهائية, قائمة بأشياء ما قدرنا نجيبها). مع fp تنحسب التحويلات."""
    raw, missing = collect_raw(char_name_en, cons, weapon_name, refine, set_counts, talent_level)
    if fp is None:
        return [b for b in raw if not b.get("conv")], missing
    return resolve(fp, raw), missing
