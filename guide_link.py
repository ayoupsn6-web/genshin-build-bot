# -*- coding: utf-8 -*-
"""
جسر خفيف بين genshin-build-bot وبوت ساندروني (Sandrone-guide-bot).

الفكرة: ما في قاعدة بيانات مشتركة ولا استيراد كود من بعض.
ساندروني يعرض نسخة JSON للقراءة فقط (/export/guide.json) وهذا الملف:
  1) يسحبها كل فترة ويخزنها (في الذاكرة + نسخة احتياطية في قاعدة بوت البيلد نفسه)
  2) يحوّل "الستات المطلوبة" لأرقام
  3) يقارن ستات الشخصية الفعلية (من Enka) بالمطلوب ويطلع درجة

الملف ما يستورد شيء من bot.py (بدون مكتبات خارجية) عشان يكون سهل الاختبار.
"""
import difflib
import json
import os
import re
import time
import urllib.request

GUIDE_URL = os.getenv("GUIDE_URL", "").strip()  # مثال: https://sandrone.onrender.com/export/guide.json
GUIDE_KEY = os.getenv("GUIDE_KEY", "").strip()  # نفس EXPORT_KEY في بوت ساندروني
GUIDE_TTL = int(os.getenv("GUIDE_TTL_MIN", "180") or 180) * 60  # كل 3 ساعات افتراضيا
SETTING_KEY = "guide_snapshot"

_snap = {"ts": 0.0, "by_id": {}, "by_name": {}, "all": [], "count": 0}


def enabled():
    return bool(GUIDE_URL and GUIDE_KEY)


def norm_key(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


# ----------------------------------------------------------------------
# السحب والتخزين
# ----------------------------------------------------------------------
def _index(payload):
    by_id, by_name = {}, {}
    for c in payload.get("chars") or []:
        if not isinstance(c, dict):
            continue
        if c.get("id"):
            by_id[str(c["id"])] = c
        for n in (c.get("en"), c.get("name")):
            k = norm_key(n)
            if k:
                by_name.setdefault(k, c)
    return by_id, by_name


def load_payload(payload, ts=None):
    by_id, by_name = _index(payload)
    _snap.update(ts=ts or time.time(), by_id=by_id, by_name=by_name, all=[c for c in payload.get("chars") or [] if isinstance(c, dict)], count=len(payload.get("chars") or []))


def _http_fetch():
    req = urllib.request.Request(
        GUIDE_URL,
        headers={"X-Export-Key": GUIDE_KEY, "User-Agent": "genshin-build-bot/guide-link"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:  # 60ث عشان Render المجاني يصحى ببطء
        return json.loads(r.read().decode("utf-8"))


def refresh_sync(save_cb=None, force=False):
    """يسحب النسخة الجديدة. يرجع (نجح؟, رسالة). save_cb(json_text) لتخزين نسخة احتياطية."""
    if not enabled():
        return False, "الربط مو مفعّل (GUIDE_URL / GUIDE_KEY ناقصين)"
    if not force and _snap["by_id"] and time.time() - _snap["ts"] < GUIDE_TTL:
        return True, "محدّث"
    try:
        payload = _http_fetch()
        if not isinstance(payload, dict) or not payload.get("chars"):
            return False, "ساندروني رجّع بيانات فاضية"
        load_payload(payload)
        if save_cb:
            try:
                save_cb(json.dumps(payload, ensure_ascii=False))
            except Exception:
                pass
        return True, f"انسحبت بيانات {_snap['count']} شخصية"
    except Exception as e:  # نبقى على النسخة القديمة
        return False, f"فشل السحب: {type(e).__name__}: {e}"


def restore_from_text(text):
    """يحمّل النسخة الاحتياطية المخزنة (عند تشغيل البوت، أو لو ساندروني طافي)"""
    try:
        load_payload(json.loads(text), ts=0.0)  # ts=0 عشان أول طلب يحاول يحدّث
        return True
    except Exception:
        return False


def find(avatar_id, name_en=""):
    """يلقى بيانات الشخصية: بالرقم (enka_id) أول، وإذا ما لقى بالاسم الإنجليزي"""
    c = _snap["by_id"].get(str(avatar_id))
    if c:
        return c
    k = norm_key(name_en)
    return _snap["by_name"].get(k) if k else None


_TRAVELER_RE = re.compile(r"travel|aether|lumine|مسافر|رحال|ترافل|ايثر|إيثر|لومين", re.I)
_TRAVELER_EL = {
    "Fire": r"pyro|بايرو|نار", "Water": r"hydro|هايدرو|هيدرو|ماء|مائي", "Wind": r"anemo|انيمو|أنيمو|رياح|هواء",
    "Ice": r"cryo|كرايو|جليد|ثلج", "Rock": r"geo|جيو|صخر|أرض", "Electric": r"electro|[إا]لكترو|كهرب|برق",
    "Grass": r"dendro|د[ي]?ندرو|نبات|طبيعة",
}


def _traveler_entries():
    return [c for c in _snap["all"]
            if str(c.get("id") or "")[:8] in ("10000005", "10000007")
            or _TRAVELER_RE.search(f"{c.get('en') or ''} {c.get('name') or ''}")]


def find_traveler(element):
    """ستات الترافلر حسب عنصره (كل عنصر له مدخل خاص في ساندروني)"""
    pat = re.compile(_TRAVELER_EL.get(element, r"(?!)"), re.I)
    for c in _traveler_entries():
        if pat.search(" ".join(str(c.get(k) or "") for k in ("en", "name", "element", "id"))):
            return c
    return None


def traveler_names():
    return [f"{c.get('id') or '-'} | {c.get('en') or '-'} | {c.get('name') or '-'}" for c in _traveler_entries()]


def snapshot_info():
    return dict(count=_snap["count"], ts=_snap["ts"])


# ----------------------------------------------------------------------
# تحويل "الستات المطلوبة" (نص) إلى أرقام
# ----------------------------------------------------------------------
_ALIASES = [
    ("CD", r"crit(?:ical)?\.?\s*(?:dmg|damage)|\bcd\b"),
    ("CR", r"crit(?:ical)?\.?\s*rate|\bcr\b"),
    ("ER", r"energy\s*recharge|\ber\b"),
    ("EM", r"elemental\s*mastery|\bem\b"),
    ("HEAL", r"healing(?:\s*bonus)?"),
    ("HP", r"max\s*hp|\bhp\b"),
    ("ATK", r"\batk\b|\battack\b"),
    ("DEF", r"\bdef\b|\bdefense\b"),
]
_NUM = r"(\d[\d,]*(?:\.\d+)?)"
_RANGE = re.compile(_NUM + r"\s*%?\s*(?:-|–|—|~|to)\s*" + _NUM)
_SINGLE = re.compile(_NUM + r"\s*%?")


def _f(s):
    return float(s.replace(",", ""))


def parse_target_line(line):
    """'CRIT Rate 80%-90%' → {'stat':'CR','lo':80,'hi':90}. يرجع None إذا ما فهم السطر."""
    s = str(line or "").strip()
    if not s:
        return None
    low = s.lower()
    stat, end = None, 0
    for key, pat in _ALIASES:
        m = re.search(pat, low)
        if m:
            stat, end = key, m.end()
            break
    if not stat:
        return None
    rest = low[end:]
    m = _RANGE.search(rest)
    if m:
        lo, hi = sorted((_f(m.group(1)), _f(m.group(2))))
        return {"stat": stat, "lo": lo, "hi": hi}
    m = _SINGLE.search(rest)
    if m:
        return {"stat": stat, "lo": _f(m.group(1)), "hi": None}
    return None


def parse_targets(char):
    """كل أرقام الشخصية المطلوبة. يكمل ER من حقل 'er' إذا مو موجود في الجدول."""
    out, seen = [], set()
    for line in char.get("targets") or []:
        t = parse_target_line(line)
        if t and t["stat"] not in seen:
            seen.add(t["stat"])
            out.append(t)
    if "ER" not in seen and char.get("er"):
        t = parse_target_line("ER " + str(char["er"]))
        if t and 50 <= t["lo"] <= 400:  # نتأكد إنه رقم شحن منطقي
            out.append(t)
    return out


# ----------------------------------------------------------------------
# المقارنة
# ----------------------------------------------------------------------
STAT_LABEL = {
    "HP": "HP", "ATK": "ATK", "DEF": "DEF", "EM": "EM",
    "CR": "Crit Rate", "CD": "Crit DMG", "ER": "Energy Recharge", "HEAL": "Healing Bonus",
}
_PCT_STATS = {"CR", "CD", "ER", "HEAL"}


def actual_stats(fp):
    """fp = fightPropMap من Enka"""
    return {
        "HP": fp.get("2000", 0), "ATK": fp.get("2001", 0), "DEF": fp.get("2002", 0),
        "EM": fp.get("28", 0),
        "CR": fp.get("20", 0) * 100, "CD": fp.get("22", 0) * 100,
        "ER": fp.get("23", 0) * 100, "HEAL": fp.get("26", 0) * 100,
    }


def fmt(stat, v):
    return f"{v:.1f}%" if stat in _PCT_STATS else f"{v:,.0f}"


def grade(score, weakest=100.0):
    """الدرجة من المتوسط، لكن أضعف ستات يحدد السقف (عشان المتوسط ما يغطي على نقص كبير)"""
    if score >= 95 and weakest >= 90:
        return "S"
    if score >= 85 and weakest >= 75:
        return "A"
    if score >= 70:
        return "B"
    return "C"


def grade_rows(rows, overall):
    return grade(overall, min((r["pct"] for r in rows), default=100.0))


CAT_LABEL = {"ELEM": "Elemental DMG", "PHYS": "Physical DMG", "HEAL": "Healing", "CRIT": "Crit"}


_BUFF_BASE = {"HP": "1", "ATK": "4", "DEF": "7"}  # البيس (شخصية + سلاح) اللي تنضرب فيه نسب HP% / ATK% / DEF%


def _buff_amount(b, fp):
    """مقدار البف بوحدة الستات نفسها (رقم لـ HP/ATK/DEF/EM، ونقاط مئوية لـ CR/CD/ER)"""
    if b.get("info_only"):  # بف يتغير حسب الدور (مثل الباسف اللي يتقسم): معلومة بس، ما ينحسب
        return 0.0
    st, val = b.get("stat"), b.get("val", 0) * max(int(b.get("stacks") or 1), 1)  # البف × عدد الستاكات
    if st in _BUFF_BASE:
        return val / 100 * fp.get(_BUFF_BASE[st], 0) if b.get("pct") else val
    if st == "EM":
        return val if not b.get("pct") else 0.0
    if st in ("CR", "CD", "ER"):
        return val if b.get("pct") else 0.0
    return 0.0


def _alloc_pools(fp, targets, buffs, panel_all):
    """بفات مجمّعة (pool): N أعضاء يتقاسمها أكثر من بف. نوزعها واحد واحد على الستات الأبعد عن المطلوب."""
    if not any(b.get("pool") for b in buffs or []):
        return list(buffs or [])
    tmap = {t["stat"]: t for t in targets}
    run = {st: panel_all.get(st, 0) for st in tmap}
    out = []
    for b in buffs:
        if not b.get("pool"):
            out.append(b)
            if b.get("stat") in run:
                run[b["stat"]] += _buff_amount(b, fp)
    pools = {}
    for b in buffs:
        if b.get("pool"):
            pools.setdefault(b["pool"], []).append(b)
    for items in pools.values():
        cnt = [0] * len(items)
        for _ in range(items[0].get("pool_n") or 1):
            best, best_short, unit = None, 1e-9, 0.0
            for i, b in enumerate(items):
                t = tmap.get(b["stat"])
                u = _buff_amount(dict(b, stacks=1), fp)
                if not t or u <= 0 or t["lo"] <= 0:
                    continue
                short = (t["lo"] - run[b["stat"]]) / t["lo"]
                if short > best_short:
                    best, best_short, unit = i, short, u
            if best is None:
                break
            cnt[best] += 1
            run[items[best]["stat"]] += unit
        for b, n in zip(items, cnt):
            if n:
                out.append(dict(b, stacks=n))
    return out


def evaluate_stats(fp, targets, buffs=None):
    """
    يرجع (rows, overall%). كل صف: stat, panel, buff, actual, lo, hi, pct, status(ok/near/low/over), srcs
    panel = ستات البروفايل، buff = مجموع البفات (سلاح/طقم/مهارات/تحويلات)، actual = panel + buff.
    """
    panel_all = actual_stats(fp)
    buffs = _alloc_pools(fp, targets, buffs, panel_all)
    rows = []
    for t in targets:
        st, lo, hi = t["stat"], t["lo"], t["hi"]
        srcs = []
        for b in buffs or []:
            if b.get("stat") != st:
                continue
            amt = _buff_amount(b, fp)
            if amt > 0 or (b.get("info_only") and b.get("alt_val")):
                item = {"src": b.get("src", "?"), "amt": amt, "stack": bool(b.get("stack")),
                        "stacks": max(int(b.get("stacks") or 1), 1), "pool": bool(b.get("pool")),
                        "uncertain": bool(b.get("uncertain"))}
                if b.get("alt_val"):  # بف يتغير حسب دور الشخصية (DPS / سبورت)
                    item["alt"], item["alt_label"] = b["alt_val"] * item["stacks"], b.get("alt_label", "if DPS")
                srcs.append(item)
        panel = panel_all.get(st, 0)
        buff = sum(s["amt"] for s in srcs)
        a = panel + buff
        pct = min(a / lo, 1.0) * 100 if lo > 0 else 100.0
        if a >= lo * 0.995:
            status = "ok"
            # كريت ريت فوق 100% مهدور
            if st == "CR" and a > 100.5:
                status = "over"
        elif a >= lo * 0.9:
            status = "near"
        else:
            status = "low"
        rows.append({"stat": st, "panel": panel, "buff": buff, "srcs": srcs, "actual": a,
                     "lo": lo, "hi": hi, "pct": pct, "status": status})
    overall = sum(r["pct"] for r in rows) / len(rows) if rows else 0.0
    return rows, overall


# ----------------------------------------------------------------------
# فحص السلاح والقطع (من قوائم ساندروني)
# ----------------------------------------------------------------------
_PROP_CAT = {
    "FIGHT_PROP_HP_PERCENT": "HP%", "FIGHT_PROP_ATTACK_PERCENT": "ATK%",
    "FIGHT_PROP_DEFENSE_PERCENT": "DEF%", "FIGHT_PROP_ELEMENT_MASTERY": "EM",
    "FIGHT_PROP_CHARGE_EFFICIENCY": "ER", "FIGHT_PROP_CRITICAL": "CRIT",
    "FIGHT_PROP_CRITICAL_HURT": "CRIT", "FIGHT_PROP_HEAL_ADD": "HEAL",
    "FIGHT_PROP_PHYSICAL_ADD_HURT": "PHYS",
}
for _p in ("FIRE", "WATER", "ELEC", "ICE", "WIND", "ROCK", "GRASS"):
    _PROP_CAT[f"FIGHT_PROP_{_p}_ADD_HURT"] = "ELEM"
# اسم القطعة (بساندروني بالعربي) → نوع القطعة عند Enka
_SLOT_MAP = {"الساعة": "EQUIP_SHOES", "الكأس": "EQUIP_RING", "التاج": "EQUIP_DRESS"}
_SLOT_EN = {"EQUIP_SHOES": "Sands", "EQUIP_RING": "Goblet", "EQUIP_DRESS": "Circlet"}


def stat_categories(text):
    """نص مثل 'ATK% | EM' أو 'ضرر عنصري' → {'ATK%','EM'}"""
    s = str(text or "").lower()
    cats = set()
    if re.search(r"crit|كريت", s):
        cats.add("CRIT")
    if re.search(r"\bem\b|elemental mastery|ماستري|اتقان|إتقان", s):
        cats.add("EM")
    if re.search(r"atk|attack|هجوم", s):
        cats.add("ATK%")
    if re.search(r"\bhp\b|hp%|health|صحة", s):
        cats.add("HP%")
    if re.search(r"\bdef|defense|دفاع", s):
        cats.add("DEF%")
    if re.search(r"\ber\b|energy recharge|شحن", s):
        cats.add("ER")
    if re.search(r"شفاء|heal", s):
        cats.add("HEAL")
    if re.search(r"ضرر عنصري|elemental (?:dmg|damage)|elem dmg|(?:pyro|hydro|electro|cryo|anemo|geo|dendro)", s):
        cats.add("ELEM")
    if re.search(r"فيزيائي|physical", s):
        cats.add("PHYS")
    return cats


def _near(k, keys, cutoff=0.88):
    if k in keys:
        return True
    return bool(k) and bool(difflib.get_close_matches(k, list(keys), n=1, cutoff=cutoff))


def check_gear(char, weapon_name, sets, mains):
    """
    weapon_name: اسم السلاح المركّب بالإنجليزي (أو "")
    sets: {اسم_القطعة_بالإنجليزي: عدد} للقطع المركبة
    mains: {EQUIP_SHOES: 'FIGHT_PROP_...', EQUIP_RING: ..., EQUIP_DRESS: ...}
    يرجع قائمة (رمز, نوع, بيانات) والبوت يكتب النص العربي.
    """
    out = []
    # السلاح
    wl = [norm_key(w.get("n")) for w in (char.get("weapons") or []) if w.get("n")]
    if wl and weapon_name:
        k = norm_key(weapon_name)
        if _near(k, wl):
            k = k if k in wl else difflib.get_close_matches(k, wl, n=1, cutoff=0.88)[0]
            out.append(("ok", "weapon", {"name": weapon_name, "rank": wl.index(k) + 1}))
        else:
            out.append(("warn", "weapon", {"name": weapon_name}))
    # الآرتيفاكت
    rl = {norm_key(a.get("n")) for a in (char.get("artifacts") or []) if a.get("n")}
    active = {n: c for n, c in sets.items() if c >= 2}
    if rl and active:
        bad = [n for n in active if not _near(norm_key(n), rl)]
        if bad:
            out.append(("warn", "sets", {"names": bad}))
        else:
            out.append(("ok", "sets", {"names": list(active)}))
    # الستات الرئيسية (ساعة / كأس / تاج)
    for m in char.get("main") or []:
        et = _SLOT_MAP.get(str(m.get("slot") or "").strip())
        want = stat_categories(m.get("stat"))
        if not et or not want or et not in mains:
            continue  # ما فهمنا النص: ما نعاقب
        have = _PROP_CAT.get(mains[et], "?")
        ok = have in want
        out.append(("ok" if ok else "warn", "main",
                    {"slot": _SLOT_EN[et], "have": have, "want": sorted(want)}))
    return out
