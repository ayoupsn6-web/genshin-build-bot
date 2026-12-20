# -*- coding: utf-8 -*-
"""
محرك البفات: يحسب الستات اللي تجي من السلاح والطقم والمهارات وما تطلع في بروفايل اللعبة.

بروفايل اللعبة (Enka) فيه الستات الثابتة بس. أما البفات الشرطية مثل
"بعد الاسكل يزيد الأتاك 20% لمدة 10 ثواني" فما تظهر، فكان البوت يظلم الشخصية.

المصدر: genshin-db (نفس المصدر اللي يستخدمه البوت للمهارات).
ما فيه مكتبات خارجية (urllib فقط). الدوال المتزامنة تتنادى من asyncio.to_thread.
"""
import json
import re
import time
import urllib.request

GDB = "https://raw.githubusercontent.com/theBowja/genshin-db/main/src/data/English/"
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
def _get(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _keys(kind):
    t = _dirs.get(kind)
    if t and time.time() - t[0] < TTL_OK:
        return t[1]
    try:
        keys = [x["name"][:-5] for x in _get(GDB_API + kind) if x["name"].endswith(".json")]
        _dirs[kind] = (time.time(), keys)
        return keys
    except Exception:
        return t[1] if t else []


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
            data = _get(f"{GDB}{kind}/{k}.json")
            break
        except Exception:
            if not tried_list:  # اسم الملف مختلف شوي: نجرب أقرب اسم
                tried_list = True
                import difflib

                cands += difflib.get_close_matches(key, _keys(kind), n=1, cutoff=0.85)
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


def _match_stat(s, pat):
    """يرجع (قيمة, نسبة؟) لأول بف يطابق، أو None"""
    forms = (
        rf"(?:{pat})[^.%]{{0,40}}?{_UP}\s+by\s+{_NUM}",  # ATK is increased by 20%
        rf"{_UP}[^.%]{{0,60}}?(?:{pat})[^.%]{{0,20}}?\bby\s+{_NUM}",  # Increases ATK by 20%
        rf"(?:gains?|obtains?|receives?)\s+(?:an?\s+)?{_NUM}\s*(?:bonus\s+)?(?:{pat})",  # gains 12% ATK
        rf"(?:{pat})\s*\+\s*{_NUM}",  # ATK +20%
    )
    for f in forms:
        for m in re.finditer(f, s, re.I):
            tail = s[m.end(): m.end() + 60]
            if _OF_STAT.match(tail):  # "ATK by 0.5% of Max HP" = تحويل، مو بف مباشر
                continue
            return float(m.group(1)), m.group(2) == "%"
    return None


def extract(text, src, kind):
    """
    يرجع بفات الشخصية نفسها من نص (الدايم والشرطي).
    بروفايل اللعبة ما يحسب باسفات السلاح والمهارات إلا لما تستخدم الشخصية (جربناها: أتاك 2202 صار 2396)،
    فنحسب الكل. الـ2pc للطقم الوحيد اللي ما نحسبه لأنه ستات عادي موجود في البروفايل.
    """
    out = []
    for s in sentences(text):
        if _TEAM_EXCL.search(s):
            continue
        for stat, pat in _STATS:
            r = _match_stat(s, pat)
            if not r:
                continue
            val, pct = r
            if stat in ("CR", "CD", "ER") and not pct:
                continue
            if stat == "EM" and pct:
                continue
            if val < (2 if pct else 10):  # أرقام صغيرة = غالبا ستاك واحد أو شي ثانوي
                continue
            out.append({"src": src, "kind": kind, "stat": stat, "val": val, "pct": pct,
                        "stack": bool(_STACK.search(s)), "text": s[:140]})
    return out


def fill(effect, params):
    """يعوّض {0} {1} في وصف السلاح بقيم الرفاين"""
    def rep(m):
        i = int(m.group(1))
        return str(params[i]) if i < len(params) else m.group(0)
    return re.sub(r"\{(\d+)\}", rep, effect or "")


# ----------------------------------------------------------------------
# تجميع كل بفات الشخصية
# ----------------------------------------------------------------------
def weapon_buffs(name, refine):
    d = fetch("weapons", name)
    if not d:
        return None
    params = d.get(f"r{max(1, min(int(refine or 1), 5))}") or d.get("r1") or []
    return extract(fill(d.get("effect") or "", params), name, "weapon")


def artifact_buffs(set_name):
    """4pc فقط: الـ2pc موجود أصلا في بروفايل اللعبة"""
    d = fetch("artifacts", set_name)
    if not d:
        return None
    txt = ""
    for k, v in d.items():
        if re.fullmatch(r"(?:effect)?4pc", k, re.I) and isinstance(v, str):
            txt = v
    return extract(txt, f"{set_name} (4pc)", "artifact")


def kit_buffs(char_name_en, cons):
    key = norm_key(char_name_en)
    if not key:
        return None
    talents = fetch("talents", char_name_en)
    if not talents:
        return None
    out = []
    for k in ("passive1", "passive2", "passive3"):
        t = talents.get(k) or {}
        out += extract(t.get("description") or "", t.get("name") or k, "passive")
    consts = fetch("constellations", char_name_en) or {}
    for i in range(1, min(int(cons or 0), 6) + 1):
        c = consts.get(f"c{i}") or {}
        out += extract(c.get("effect") or c.get("description") or "", f"C{i} {c.get('name') or ''}".strip(), "const")
    return out


def collect(char_name_en, cons, weapon_name, refine, set_counts):
    """يرجع (قائمة البفات, قائمة بأشياء ما قدرنا نجيبها)"""
    buffs, missing = [], []
    r = kit_buffs(char_name_en, cons)
    if r is None:
        missing.append("مهارات الشخصية")
    else:
        buffs += r
    if weapon_name:
        r = weapon_buffs(weapon_name, refine)
        if r is None:
            missing.append(f"السلاح {weapon_name}")
        else:
            buffs += r
    for sname, cnt in (set_counts or {}).items():
        if cnt >= 4:
            r = artifact_buffs(sname)
            if r is None:
                missing.append(f"طقم {sname}")
            else:
                buffs += r
    return buffs, missing
