# -*- coding: utf-8 -*-
"""مرتبي - قلب البوت: تخزين اليوميات، تحليل الكلام المصري، والملخصات.

كل الدوال هنا stdlib بس (مفيش تليجرام ولا مكتبات خارجية) عشان تتست بسهولة.
"""
from __future__ import annotations

import datetime as dt
import re
import uuid

# --------------------------------------------------------------------------
# أنواع الحركات
# --------------------------------------------------------------------------
EXPENSE = "expense"
INCOME = "income"
BONUS = "bonus"
DEDUCTION = "deduction"
LATENESS = "lateness"
PERMISSION = "permission"
ABSENCE = "absence"
OVERTIME = "overtime"
DAYOFF = "dayoff"

LABELS = {
    EXPENSE: "صرف",
    INCOME: "دخل",
    BONUS: "بونص",
    DEDUCTION: "خصم",
    LATENESS: "تأخير",
    PERMISSION: "إذن",
    ABSENCE: "غياب",
    OVERTIME: "عمل إضافي",
    DAYOFF: "عمل يوم إجازة",
}

CATS = {"home": "المنزل", "work": "العمل", "other": "أخرى"}

# الوحدة اللي بنخزن بيها كل نوع
UNIT = {
    EXPENSE: "money",
    INCOME: "money",
    BONUS: "money",
    DEDUCTION: "money",
    LATENESS: "min",
    PERMISSION: "min",
    OVERTIME: "hour",
    ABSENCE: "day",
    DAYOFF: "day",
}

WEEKDAYS_AR = ["الاتنين", "التلات", "الأربع", "الخميس", "الجمعة", "السبت", "الحد"]

# --------------------------------------------------------------------------
# تطبيع النص العربي
# --------------------------------------------------------------------------
_TASHKEEL = re.compile(r"[\u0617-\u061A\u064B-\u0652\u0670\u0640]")
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def norm(text: str) -> str:
    """تطبيع خفيف: أرقام عربية، همزات، تاء مربوطة، تشكيل."""
    t = (text or "").translate(_AR_DIGITS)
    t = _TASHKEEL.sub("", t)
    t = t.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    t = t.replace("ة", "ه").replace("ى", "ي")
    t = t.replace("ـ", "")
    return t.lower()


# --------------------------------------------------------------------------
# الكلمات المفتاحية
# --------------------------------------------------------------------------
# كل عنصر: (نوع, كاتيجوري أو None, كلمات). الكلمات بتتقارن على النص المطبع.
_KEYWORDS = [
    (OVERTIME, None, ["اوفر تايم", "اوفرتايم", "اوفر تايم", "اضافي", "سهرت", "اشتغلت بعد",
                      "شغل بعد", "ساعات زياده", "كملت بعد", "شغل زياده", "شغلت بعد"]),
    (PERMISSION, None, ["اذن", "استاذنت", "استأذنت", "خرجت بدري", "مشيت بدري", "اذن خروج",
                        "اخدت اذن", "خدت اذن", "وقت اذن"]),
    (LATENESS, None, ["اتاخرت", "اتأخرت", "تاخير", "تأخير", "وصلت متاخر", "جيت متاخر",
                      "متاخر", "متأخر", "اتاخر", "اتأخر"]),
    (ABSENCE, None, ["غياب", "غبت", "مجيتش", "مش جيت", "ماروحتش", "مروحتش", "غايب",
                     "مش رايح الشغل", "مش رحت"]),
    (DAYOFF, None, ["شغل يوم اجازه", "اشتغلت في الاجازه", "اشتغلت الاجازه", "يوم راحه",
                    "شغل يوم الجمعه", "شغل في الاجازه"]),
    (BONUS, None, ["بونص", "مكافاه", "مكافأه", "حافز", "حوافز", "زياده في المرتب"]),
    (DEDUCTION, None, ["خصم", "اتخصم", "جزاء", "عقاب", "غرامه", "خصموا"]),
    (INCOME, None, ["قبضت", "استلمت", "دخل", "كسبت", "جالي", "جاتلي", "ايراد", "حصلت علي",
                    "واخد", "خدت فلوس"]),
    (EXPENSE, None, ["صرفت", "صرف", "دفعت", "دفع", "اشتريت", "شريت", "مصاريف", "مصروف",
                     "فاتوره", "دفعت", "حجزت", "سلفت"]),
]

_EXPENSE_HOME = ["بيت", "البيت", "اكل", "عشا", "غدا", "فطار", "قهوه", "سوبر ماركت",
                 "سوبرماركت", "خضار", "فاكهه", "لبس", "هدوم", "دوا", "دواء", "علاج",
                 "ايجار", "كهربا", "ميه", "نت", "غاز", "غسيل", "مطبخ", "بقاله", "لحمه",
                 "فراخ", "سجاير", "شاي", "حلاق", "صيدليه", "مدرسه", "كورس", "موبايل"]
_EXPENSE_WORK = ["شغل", "الشغل", "مواصلات", "بنزين", "تاكسي", "ميكروباص", "اتوبيس",
                 "مشوار", "مشاوير", "ماموريه", "مأمورية", "مهمه", "اوبر", "كريم",
                 "مكتب", "اجتماع", "توك توك", "قطر", "مترو", "باركنج", "شحن العربيه"]

# كلمات ملهاش لازمة في الوصف
_FILLER = ["جنيه", "ج.م", "ج", "بس", "كده", "عشان", "علشان", "من", "في", "على", "ع",
           "اللي", "انا", "كان", "كانت", "النهارده", "امبارح"]


def _hits(text: str, words) -> bool:
    return any(w in text for w in words)


def detect_type(text: str):
    """يرجع (نوع, كاتيجوري) أو (None, None)."""
    n = norm(text)
    for typ, _cat, words in _KEYWORDS:
        if _hits(n, [norm(w) for w in words]):
            cat = None
            if typ == EXPENSE:
                if _hits(n, [norm(w) for w in _EXPENSE_WORK]):
                    cat = "work"
                elif _hits(n, [norm(w) for w in _EXPENSE_HOME]):
                    cat = "home"
                else:
                    cat = "other"
            return typ, cat
    return None, None


# --------------------------------------------------------------------------
# الأرقام والمدد
# --------------------------------------------------------------------------
_NUM = re.compile(r"(\d+(?:[.,]\d+)?)")

_WORD_NUMBERS = [
    (re.compile(r"\bساعتين ونص\b"), 2.5),
    (re.compile(r"\bساعه ونص\b"), 1.5),
    (re.compile(r"\bنص ساعه\b"), 0.5),
    (re.compile(r"\bربع ساعه\b"), 0.25),
    (re.compile(r"\bتلات ساعات\b"), 3.0),
    (re.compile(r"\bاربع ساعات\b"), 4.0),
    (re.compile(r"\bخمس ساعات\b"), 5.0),
    (re.compile(r"\bساعتين\b"), 2.0),
    (re.compile(r"\bساعه\b"), 1.0),
    (re.compile(r"\bنص يوم\b"), 0.5),
    (re.compile(r"\bنص\b"), 0.5),
    (re.compile(r"\bربع\b"), 0.25),
    (re.compile(r"\bيومين\b"), 2.0),
    (re.compile(r"\bتلات ايام\b"), 3.0),
    (re.compile(r"\bيوم\b"), 1.0),
]


def _to_float(s: str) -> float:
    return float(s.replace(",", "."))


def find_value(text: str, typ: str):
    """يرجع (قيمة, وحده) أو (None, None) حسب نوع الحركة."""
    n = norm(text)
    unit = UNIT.get(typ, "money")

    # 1) مدة من كلام زي "ساعتين" / "نص ساعه"
    for rx, val in _WORD_NUMBERS:
        if rx.search(n):
            if unit == "min":
                return val * 60, "min"
            if unit == "hour":
                return val, "hour"
            if unit == "day":
                return val, "day"
            return val, "money"

    # 2) رقم + وحدة صريحة
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(دقيق[هة]|دقايق|دقيقتين|د)\b", n)
    if m and unit == "min":
        return _to_float(m.group(1)), "min"
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(ساع[هة]|ساعات|ساعتين)\b", n)
    if m and unit in ("hour", "min"):
        v = _to_float(m.group(1))
        return (v * 60, "min") if unit == "min" else (v, "hour")
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(يوم|ايام|أيام)\b", n)
    if m and unit == "day":
        return _to_float(m.group(1)), "day"

    # 2.5) الف = ×1000
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(الف|ألف)\b", n)
    if m and unit == "money":
        return _to_float(m.group(1)) * 1000, "money"

    # 3) رقم لوحده
    m = _NUM.search(n)
    if m:
        v = _to_float(m.group(1))
        if unit == "day":
            return v, "day"
        if unit == "hour":
            return v, "hour"
        if unit == "min":
            # "اتأخرت 20" = 20 دقيقة
            return v, "min"
        return v, "money"
    return None, None


_TIME_RANGE = re.compile(
    r"من\s*(\d{1,2})(?::(\d{2}))?\s*(?:ل|لحد|الي|إلى|حت[يى])\s*(\d{1,2})(?::(\d{2}))?"
)


def overtime_from_times(text: str, start_hm: str = "17:30"):
    """لو كتب مدة بالوقت زي "من 6 لـ 9" يرجع الساعات، وإلا None."""
    n = norm(text)
    m = _TIME_RANGE.search(n)
    if not m:
        m2 = re.search(r"(?:لحد|ل|الي|إلى|حت[يى])\s*(\d{1,2})(?::(\d{2}))?", n)
        if not m2:
            return None
        try:
            h = int(start_hm.split(":")[0])
            mi = int(start_hm.split(":")[1]) if ":" in start_hm else 0
        except Exception:
            h, mi = 17, 30
        end_h = int(m2.group(1))
        end_m = int(m2.group(2) or 0)
        if end_h < 12:
            end_h += 12
        start_min = h * 60 + mi
        end_min = end_h * 60 + end_m
        if end_min <= start_min:
            return None
        return round((end_min - start_min) / 60, 2)
    sh, sm = int(m.group(1)), int(m.group(2) or 0)
    eh, em = int(m.group(3)), int(m.group(4) or 0)
    if eh < 12:
        eh += 12
    if sh < 12:
        sh += 12
    mins = (eh * 60 + em) - (sh * 60 + sm)
    if mins <= 0:
        return None
    return round(mins / 60, 2)


# --------------------------------------------------------------------------
# التواريخ
# --------------------------------------------------------------------------
_REL_DAYS = [
    (["اول امبارح", "أول امبارح", "قبل امبارح"], 2),
    (["امبارح", "امبارحه", "امس", "أمس"], 1),
    (["النهارده", "النهاردة", "اليوم", "دلوقتي"], 0),
]

_WD_WORDS = {
    "الاتنين": 0, "الاثنين": 0, "التلات": 1, "الثلاثاء": 1, "التلاته": 1,
    "الاربع": 2, "الأربع": 2, "الاربعاء": 2, "الخميس": 3,
    "الجمعه": 4, "الجمعة": 4, "السبت": 5, "الحد": 6, "الاحد": 6, "الأحد": 6,
}


def day_hint(text: str, today: dt.date):
    """لو الرسالة فيها إشارة ليوم معين يرجع التاريخ، وإلا None."""
    n = norm(text)
    for words, back in _REL_DAYS:
        for w in words:
            if norm(w) in n:
                return today - dt.timedelta(days=back)

    # يوم/تاريخ صريح: 10/12 أو ١٠/١٢
    m = re.search(r"\b(\d{1,2})\s*/\s*(\d{1,2})(?:\s*/\s*(\d{2,4}))?\b", n)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else today.year
        if y < 100:
            y += 2000
        try:
            return dt.date(y, mo, d)
        except ValueError:
            return None

    # "يوم 10" أو "يوم ١٠"
    m = re.search(r"يوم\s+(\d{1,2})\b", n)
    if m:
        d = int(m.group(1))
        try:
            cand = today.replace(day=d)
        except ValueError:
            return None
        if cand > today:
            # الشهر اللي فات
            first = today.replace(day=1)
            prev = first - dt.timedelta(days=1)
            try:
                cand = prev.replace(day=d)
            except ValueError:
                return None
        return cand

    # اسم اليوم: "الجمعة" = أقرب جمعة فاتت (أو النهارده)
    for w, wd in _WD_WORDS.items():
        if norm(w) in n:
            delta = (today.weekday() - wd) % 7
            return today - dt.timedelta(days=delta)
    return None


# --------------------------------------------------------------------------
# تقسيم الرسالة لأجزاء
# --------------------------------------------------------------------------
_SPLIT_RE = re.compile(r"[\n،;؛]+|\s+و\s+")


def split_clauses(text: str):
    """تقسيم على سطور/فواصل، وعلى "و" لو الجزئين فيهم حاجة معنى."""
    raw = [p.strip() for p in re.split(r"[\n،;؛]+", text or "") if p.strip()]
    out = []
    for part in raw:
        pieces = [p.strip() for p in re.split(r"\s+و\s+", part) if p.strip()]
        if len(pieces) <= 1:
            out.append(part)
            continue
        buf = pieces[0]
        for nxt in pieces[1:]:
            a_t, _ = detect_type(buf)
            b_t, _ = detect_type(nxt)
            a_num = bool(_NUM.search(norm(buf))) or _hits(norm(buf), ["ساعتين", "ساعه", "نص"])
            b_num = bool(_NUM.search(norm(nxt))) or _hits(norm(nxt), ["ساعتين", "ساعه", "نص"])
            # "و نص" / "و ساعه" مكملين للجزء اللي قبلهم
            if nxt.strip() in ("نص", "ربع", "ساعه", "ساعتين") or (not b_t and not b_num):
                buf = buf + " و " + nxt
                continue
            if a_t and b_t:
                out.append(buf)
                buf = nxt
            elif a_num and b_num:
                out.append(buf)
                buf = nxt
            else:
                buf = buf + " و " + nxt
        out.append(buf)
    return [p for p in out if p.strip()]


# --------------------------------------------------------------------------
# تحليل رسالة كاملة
# --------------------------------------------------------------------------
def parse_message(text: str, today: dt.date, overtime_start: str = "17:30"):
    """يرجع (entries, unclear) — unclear فيها الحاجات اللي محتاجة سؤال."""
    base_day = day_hint(text, today) or today
    entries, unclear = [], []
    last_money = None  # (نوع, كاتيجوري) من الجزء اللي قبله
    for clause in split_clauses(text):
        cday = day_hint(clause, today) or base_day
        typ, cat = detect_type(clause)
        if not typ:
            val, _u = find_value(clause, EXPENSE)
            if val is not None and last_money:
                ityp, icat = last_money
                if ityp == EXPENSE:
                    icat = _expense_cat(clause, icat)
                entries.append({
                    "id": "e-" + uuid.uuid4().hex[:8],
                    "type": ityp,
                    "cat": icat if ityp == EXPENSE else None,
                    "value": val,
                    "unit": "money",
                    "note": clean_note(clause),
                    "at": dt.datetime.now().isoformat(timespec="seconds"),
                })
                continue
            if val is not None:
                unclear.append({"clause": clause, "amount": val, "day": cday.isoformat(),
                                "reason": "type"})
            continue
        val, unit = find_value(clause, typ)
        if typ == OVERTIME:
            from_times = overtime_from_times(clause, overtime_start)
            if from_times:
                val, unit = from_times, "hour"
        if val is None:
            unclear.append({"clause": clause, "amount": None, "day": cday.isoformat(),
                            "reason": "amount", "type": typ, "cat": cat})
            continue
        entries.append({
            "id": "e-" + uuid.uuid4().hex[:8],
            "type": typ,
            "cat": cat if typ == EXPENSE else None,
            "value": val,
            "unit": unit,
            "note": clean_note(clause),
            "at": dt.datetime.now().isoformat(timespec="seconds"),
        })
        if typ in (EXPENSE, INCOME, BONUS, DEDUCTION):
            last_money = (typ, cat)
        else:
            last_money = None
    return entries, unclear


def _expense_cat(clause: str, fallback="other"):
    n = norm(clause)
    if _hits(n, [norm(w) for w in _EXPENSE_WORK]):
        return "work"
    if _hits(n, [norm(w) for w in _EXPENSE_HOME]):
        return "home"
    return fallback or "other"


def clean_note(clause: str) -> str:
    n = clause.strip()
    n = re.sub(r"\s+", " ", n)
    return n[:120]


# --------------------------------------------------------------------------
# المخزن
# --------------------------------------------------------------------------
def default_ledger():
    return {
        "v": 1,
        "settings": {
            "overtime_start": "17:30",
            "base_salary": None,
            "grace_minutes": 15,
            "lateness_per_hour": None,
            "permission_per_hour": None,
            "absence_per_day": None,
            "overtime_per_hour": None,
            "dayoff_per_day": None,
        },
        "days": {},
        "state": {},
    }


NATURE_LABELS = {
    "work": "يوم عمل",
    "leave": "إجازة",
    "absent": "غياب",
    "home": "في المنزل",
}

NATURE_SUB_LABELS = {"errand": "مأمورية"}


def get_day(ledger, day: str):
    return ledger.setdefault("days", {}).setdefault(day, {"entries": []})


def set_nature(ledger, day: str, key: str, sub=None):
    """بيسجل نوع اليوم (وأي بند فرعي لو اتحط) من غير ما يمس الحركات."""
    info = get_day(ledger, day)
    info["nature"] = key
    if sub:
        info["nature_sub"] = sub
    else:
        info.pop("nature_sub", None)
    return info


def nature_label(ledger, day: str) -> str:
    info = ledger.get("days", {}).get(day) or {}
    base = NATURE_LABELS.get(info.get("nature") or "", "")
    sub = NATURE_SUB_LABELS.get(info.get("nature_sub") or "", "")
    if base and sub:
        return f"{base} — {sub}"
    return base or sub


def add_entries(ledger, day: str, entries):
    d = get_day(ledger, day)
    d["entries"].extend(entries)
    return d


def day_totals(ledger, day: str):
    t = {k: 0.0 for k in LABELS}
    t["exp_home"] = 0.0
    t["exp_work"] = 0.0
    t["exp_other"] = 0.0
    for e in ledger.get("days", {}).get(day, {}).get("entries", []):
        typ = e["type"]
        v = float(e.get("value") or 0)
        t[typ] = t.get(typ, 0.0) + v
        if typ == EXPENSE:
            t["exp_" + (e.get("cat") or "other")] += v
    return t


def range_totals(ledger, start: dt.date, end: dt.date):
    t = {k: 0.0 for k in LABELS}
    t["exp_home"] = t["exp_work"] = t["exp_other"] = 0.0
    for day, info in ledger.get("days", {}).items():
        try:
            d = dt.date.fromisoformat(day)
        except ValueError:
            continue
        if start <= d <= end:
            dt_ = day_totals(ledger, day)
            for k, v in dt_.items():
                t[k] = t.get(k, 0.0) + v
    return t


# --------------------------------------------------------------------------
# التنسيق
# --------------------------------------------------------------------------
def money(v) -> str:
    v = float(v or 0)
    if abs(v - round(v)) < 0.01:
        return f"{int(round(v))}"
    return f"{v:.2f}".rstrip("0").rstrip(".")


def dur(minutes) -> str:
    minutes = float(minutes or 0)
    if minutes < 60:
        return f"{money(minutes)} د"
    h = minutes / 60
    return f"{money(h)} س"


def hours(v) -> str:
    return f"{money(v)} س"


def day_name(d: dt.date) -> str:
    return WEEKDAYS_AR[d.weekday()]


def fmt_day(d: dt.date) -> str:
    return f"{day_name(d)} {d.day}/{d.month}"


def entry_line(e) -> str:
    typ = e["type"]
    v = float(e.get("value") or 0)
    note = (e.get("note") or "").strip()
    note = re.sub(r"^(و\s*)", "", note)
    if typ == EXPENSE:
        cat = CATS.get(e.get("cat") or "other", CATS["other"])
        return f"• {cat} {money(v)} ج" + (f" — {note}" if note else "")
    if typ in (INCOME, BONUS, DEDUCTION):
        return f"• {LABELS[typ]} {money(v)} ج" + (f" — {note}" if note else "")
    if typ in (LATENESS, PERMISSION):
        return f"• {LABELS[typ]} {dur(v)}" + (f" — {note}" if note else "")
    if typ == OVERTIME:
        return f"• {LABELS[OVERTIME]} {hours(v)}" + (f" — {note}" if note else "")
    if typ in (ABSENCE, DAYOFF):
        return f"• {LABELS[typ]} {money(v)} يوم" + (f" — {note}" if note else "")
    return f"• {money(v)}"


def day_summary(ledger, day: str) -> str:
    d = dt.date.fromisoformat(day)
    info = ledger.get("days", {}).get(day, {"entries": []})
    entries = info.get("entries", [])
    t = day_totals(ledger, day)
    lines = [f"📅 {fmt_day(d)}", ""]
    nat = nature_label(ledger, day)
    if nat:
        lines.append(f"نوع اليوم: {nat}")
        lines.append("")
    if not entries:
        lines.append("مفيش حاجة متسجلة اليوم ده.")
        return "\n".join(lines)

    exp = [e for e in entries if e["type"] == EXPENSE]
    if exp:
        lines.append("خرج:")
        lines += [entry_line(e) for e in exp]
        lines.append(f"خرج كله: {money(t[EXPENSE])} ج")
        lines.append("")
    others = [e for e in entries if e["type"] != EXPENSE]
    if others:
        lines.append("حاجات تانية:")
        lines += [entry_line(e) for e in others]
        lines.append("")
    inn = t[INCOME] + t[BONUS]
    if inn:
        lines.append(f"دخل كله: {money(inn)} ج")
    diff = inn - t[EXPENSE]
    if diff >= 0:
        lines.append(f"الفرق: زيادة {money(diff)} ج")
    else:
        lines.append(f"الفرق: ناقص {money(-diff)} ج")
    return "\n".join(lines)


def range_summary(ledger, start: dt.date, end: dt.date, title: str) -> str:
    t = range_totals(ledger, start, end)
    lines = [f"📊 {title}", ""]
    days = []
    d = start
    while d <= end:
        key = d.isoformat()
        if ledger.get("days", {}).get(key, {}).get("entries"):
            days.append(d)
        d += dt.timedelta(days=1)
    if not days:
        lines.append("مفيش حاجة متسجلة في الفترة دي.")
        return "\n".join(lines)
    for d in days:
        dt_ = day_totals(ledger, d.isoformat())
        out = dt_[EXPENSE]
        inn = dt_[INCOME] + dt_[BONUS]
        lines.append(f"• {fmt_day(d)}: خرج {money(out)} / دخل {money(inn)}")
    lines.append("")
    if t[EXPENSE]:
        lines.append(f"خرج كله: {money(t[EXPENSE])} ج")
        for k, name in (("exp_home", "المنزل"), ("exp_work", "العمل"), ("exp_other", "أخرى")):
            if t[k]:
                lines.append(f"  - {name}: {money(t[k])} ج")
    if t[INCOME]:
        lines.append(f"دخل: {money(t[INCOME])} ج")
    if t[BONUS]:
        lines.append(f"بونص: {money(t[BONUS])} ج")
    if t[DEDUCTION]:
        lines.append(f"خصم: {money(t[DEDUCTION])} ج")
    if t[LATENESS]:
        lines.append(f"تأخير: {dur(t[LATENESS])}")
    if t[PERMISSION]:
        lines.append(f"أذونات: {dur(t[PERMISSION])}")
    if t[ABSENCE]:
        lines.append(f"غياب: {money(t[ABSENCE])} يوم")
    if t[OVERTIME]:
        lines.append(f"أوفر تايم: {hours(t[OVERTIME])}")
    if t[DAYOFF]:
        lines.append(f"شغل أجازات: {money(t[DAYOFF])} يوم")
    lines.append("")
    diff = (t[INCOME] + t[BONUS]) - t[EXPENSE]
    lines.append(f"دخل كله: {money(t[INCOME] + t[BONUS])} ج")
    lines.append(f"خرج كله: {money(t[EXPENSE])} ج")
    lines.append(f"الفرق: {'زيادة' if diff >= 0 else 'ناقص'} {money(abs(diff))} ج")
    return "\n".join(lines)


MONEY_SETTINGS = [
    ("base_salary", "المرتب الأساسي"),
    ("lateness_per_hour", "خصم ساعة التأخير"),
    ("permission_per_hour", "خصم ساعة الإذن"),
    ("absence_per_day", "خصم يوم الغياب"),
    ("overtime_per_hour", "أجر ساعة الأوفر تايم"),
    ("dayoff_per_day", "أجر يوم الأجازة اللي شغلت فيه"),
    ("grace_minutes", "سماح التأخير (دقايق)"),
]


def pay_summary(ledger, year: int, month: int) -> str:
    start = dt.date(year, month, 1)
    nxt = dt.date(year + (month == 12), (month % 12) + 1, 1)
    end = nxt - dt.timedelta(days=1)
    t = range_totals(ledger, start, end)
    s = ledger.get("settings", {})
    lines = [f"💼 حساب شهر {month}/{year}", ""]
    missing = []

    def rate(key):
        v = s.get(key)
        if v in (None, ""):
            missing.append(key)
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            missing.append(key)
            return None

    base = rate("base_salary")
    ot_rate = rate("overtime_per_hour")
    do_rate = rate("dayoff_per_day")
    ab_rate = rate("absence_per_day")
    late_rate = rate("lateness_per_hour")
    perm_rate = rate("permission_per_hour")
    grace = s.get("grace_minutes") or 0
    try:
        grace = float(grace)
    except (TypeError, ValueError):
        grace = 0

    total = 0.0
    lines.append(f"المرتب الأساسي: {money(base) if base is not None else 'مش متحدد'} ج")
    if base:
        total += base
    if t[OVERTIME]:
        add = (t[OVERTIME] * ot_rate) if ot_rate is not None else None
        lines.append(f"أوفر تايم {hours(t[OVERTIME])}: " + (f"+{money(add)} ج" if add is not None else "محتاج أجر الساعة"))
        if add:
            total += add
    if t[DAYOFF]:
        add = (t[DAYOFF] * do_rate) if do_rate is not None else None
        lines.append(f"شغل أجازات {money(t[DAYOFF])} يوم: " + (f"+{money(add)} ج" if add is not None else "محتاج أجر اليوم"))
        if add:
            total += add
    if t[BONUS]:
        lines.append(f"بونص: +{money(t[BONUS])} ج")
        total += t[BONUS]
    late_min = max(0.0, t[LATENESS] - grace)
    if t[LATENESS]:
        if late_rate is not None:
            ded = (late_min / 60) * late_rate
            lines.append(f"تأخير {dur(t[LATENESS])} (بعد السماح): -{money(ded)} ج")
            total -= ded
        else:
            lines.append(f"تأخير {dur(t[LATENESS])}: محتاج خصم الساعة")
    if t[PERMISSION]:
        if perm_rate is not None:
            ded = (t[PERMISSION] / 60) * perm_rate
            lines.append(f"أذونات {dur(t[PERMISSION])}: -{money(ded)} ج")
            total -= ded
        else:
            lines.append(f"أذونات {dur(t[PERMISSION])}: محتاج خصم ساعة الإذن")
    if t[ABSENCE]:
        if ab_rate is not None:
            ded = t[ABSENCE] * ab_rate
            lines.append(f"غياب {money(t[ABSENCE])} يوم: -{money(ded)} ج")
            total -= ded
        else:
            lines.append(f"غياب {money(t[ABSENCE])} يوم: محتاج خصم اليوم")
    if t[DEDUCTION]:
        lines.append(f"خصومات: -{money(t[DEDUCTION])} ج")
        total -= t[DEDUCTION]
    lines.append("")
    lines.append(f"الصافي المتوقع: {money(total)} ج")
    if missing:
        names = dict(MONEY_SETTINGS)
        lines.append("")
        lines.append("ناقص تحدد: " + "، ".join(names.get(k, k) for k in dict.fromkeys(missing)))
        lines.append("من ⚙️ الإعدادات")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# مساعدات
# --------------------------------------------------------------------------
def today_cairo():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("Africa/Cairo")).date()
    except Exception:
        return dt.date.today()


def week_bounds(today: dt.date):
    """الأسبوع من السبت للجمعة."""
    start = today - dt.timedelta(days=(today.weekday() - 5) % 7)
    return start, start + dt.timedelta(days=6)


def month_bounds(today: dt.date):
    start = today.replace(day=1)
    nxt = dt.date(today.year + (today.month == 12), (today.month % 12) + 1, 1)
    return start, nxt - dt.timedelta(days=1)


# --------------------------------------------------------------------------
# أوامر الإعدادات بالكلام العادي
# --------------------------------------------------------------------------
_RATE_WORDS = [
    ("overtime_start", ["بدايه الاوفر تايم", "بدايه الاوفر", "يبدا الاوفر"]),
    ("grace_minutes", ["دقايق السماح", "السماح"]),
    ("base_salary", ["المرتب الاساسي", "المرتب", "الراتب", "الاساسي"]),
    ("absence_per_day", ["خصم اليوم", "خصم الغياب", "خصم يوم الغياب", "يوم الغياب"]),
    ("lateness_per_hour", ["خصم ساعه التاخير", "خصم التاخير", "ساعه التاخير"]),
    ("permission_per_hour", ["خصم ساعه الاذن", "خصم الاذن", "ساعه الاذن"]),
    ("overtime_per_hour", ["اجر ساعه الاوفر تايم", "ساعه الاوفر تايم", "الاوفر تايم"]),
    ("dayoff_per_day", ["اجر يوم الاجازه", "يوم الاجازه"]),
]


def parse_setting_command(text: str):
    """لو الرسالة بتظبط قيمة إعداد، يرجع (المفتاح، القيمة) وإلا (None, None)."""
    n = norm(text)
    if not any(w in n for w in ["اجر", "المرتب", "الراتب", "سماح", "بدايه", "بقى", "خلي", "ظبط", "اعتبر"]):
        return None, None
    for key, words in _RATE_WORDS:
        if not any(norm(w) in n for w in words):
            continue
        if key == "overtime_start":
            m = re.search(r"(\d{1,2})(?::(\d{2}))?", n)
            if not m:
                continue
            h = int(m.group(1))
            mi = int(m.group(2) or 0)
            if ":" not in n and h < 12:
                h += 12
            if h > 23 or mi > 59:
                continue
            return key, f"{h:02d}:{mi:02d}"
        nums = _NUM.findall(n)
        if not nums:
            continue
        return key, _to_float(nums[-1])
    return None, None


# --------------------------------------------------------------------------
# تصحيح الحركات بالكلام العادي
# --------------------------------------------------------------------------
_DELETE_WORDS = ["امسح", "شيل", "الغي", "احذف", "مسح"]
_EDIT_WORDS = ["كان", "مش", "خليها", "خلي", "صحح", "تعدل", "عدل"]


def parse_correction(text: str):
    """يرجع dict فيه العملية والكلمة المفتاحية والقيمة، أو None."""
    n = norm(text)
    is_delete = any(w in n for w in _DELETE_WORDS)
    is_edit = ("كان" in n and "مش" in n) or any(w in n for w in ["خليها", "صحح", "عدل"])
    if not (is_delete or is_edit):
        return None
    last = any(w in n for w in ["اخر بند", "اخر حركه", "اخر حاجه", "اخر سطر"])
    # كلمة الوصف: الكلمة اللي بعد "بتاع"/"حق" أو أول كلمة معنى بعد نوع
    word = None
    m = re.search(r"(?:بتاع|بتاعة|حق|علي|ع)\s+([^\s]+(?:\s+[^\s]+)?)", n)
    if m:
        word = m.group(1)
    val = None
    if is_edit:
        m2 = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:جنيه|ج)?\s*(?:مش|بقى|خليها|كان)", n)
        if m2:
            val = _to_float(m2.group(1))
        else:
            nums = _NUM.findall(n)
            if nums:
                val = _to_float(nums[-1])
    if word is None and is_edit:
        m3 = re.match(r"\s*([^\s]+)\s+كان", n)
        if m3:
            word = m3.group(1)
    return {"op": "delete" if is_delete else "edit", "last": last, "word": word, "value": val}


def find_entries(entries, word=None, last=False):
    """يرجع لستة الحركات المطابقة (الأحدث الأول)."""
    if last or not word:
        return entries[-1:] if entries else []
    w = norm(word)
    hits = [e for e in entries if w and w in norm(e.get("note", ""))]
    return hits[-1:] if hits else []


# --------------------------------------------------------------------------
# أسئلة المجاميع
# --------------------------------------------------------------------------
_Q_WORDS = ["كام", "مجموع", "الحساب", "اجمالي", "قد ايه", "فاضل", "باقي", "توتال"]


def parse_question(text: str, today):
    """لو الرسالة سؤال عن مجموع، يرجع dict فيه النطاق والرقم المطلوب."""
    n = norm(text)
    if not any(norm(w) in n for w in _Q_WORDS):
        return None
    typ, _cat = detect_type(text)
    has_num = bool(_NUM.search(n))
    if typ and has_num:
        return None  # ده تسجيل حركة مش سؤال
    scope = "day"
    if any(w in n for w in ["الاسبوع", "اسبوع"]):
        scope = "week"
    elif any(w in n for w in ["الشهر", "شهر"]):
        scope = "month"
    metric = "all"
    if any(w in n for w in ["صرفت", "خرج", "مصاريف", "مصروف"]):
        metric = "spend"
    elif any(w in n for w in ["دخل", "قبضت", "استلمت", "كسبت", "دخلت"]):
        metric = "income"
    return {"scope": scope, "day": day_hint(text, today), "metric": metric}


def answer_totals(ledger, q, today):
    """نص قصير بالأرقام على حسب السؤال."""
    if q["scope"] == "week":
        start, end = week_bounds(today)
        title = f"الأسبوع {start.day}/{start.month} — {end.day}/{end.month}"
        body = range_summary(ledger, start, end, title)
    elif q["scope"] == "month":
        start, end = month_bounds(today)
        body = range_summary(ledger, start, end, f"شهر {today.month}/{today.year}")
    else:
        day = q.get("day") or today
        t = day_totals(ledger, day.isoformat())
        head = f"{fmt_day(day)}\nخرج: {money(t[EXPENSE])} ج\nدخل: {money(t[INCOME] + t[BONUS])} ج"
        if q["metric"] == "spend":
            return head
        return head + "\n\n" + day_summary(ledger, day.isoformat())
    if q["metric"] == "spend":
        t = range_totals(ledger, *((week_bounds(today)) if q["scope"] == "week" else month_bounds(today)))
        return f"خرج كله: {money(t[EXPENSE])} ج"
    if q["metric"] == "income":
        t = range_totals(ledger, *((week_bounds(today)) if q["scope"] == "week" else month_bounds(today)))
        return f"دخل كله: {money(t[INCOME] + t[BONUS])} ج"
    return body
# -*- coding: utf-8 -*-
"""مرتبي - قلب البوت: تخزين اليوميات، تحليل الكلام المصري، والملخصات.

كل الدوال هنا stdlib بس (مفيش تليجرام ولا مكتبات خارجية) عشان تتست بسهولة.
"""
from __future__ import annotations

import datetime as dt
import re
import uuid

# --------------------------------------------------------------------------
# أنواع الحركات
# --------------------------------------------------------------------------
EXPENSE = "expense"
INCOME = "income"
BONUS = "bonus"
DEDUCTION = "deduction"
LATENESS = "lateness"
PERMISSION = "permission"
ABSENCE = "absence"
OVERTIME = "overtime"
DAYOFF = "dayoff"

LABELS = {
    EXPENSE: "صرف",
    INCOME: "دخل",
    BONUS: "بونص",
    DEDUCTION: "خصم",
    LATENESS: "تأخير",
    PERMISSION: "إذن",
    ABSENCE: "غياب",
    OVERTIME: "أوفر تايم",
    DAYOFF: "شغل يوم أجازة",
}

CATS = {"home": "البيت", "work": "الشغل", "other": "غير كده"}

# الوحدة اللي بنخزن بيها كل نوع
UNIT = {
    EXPENSE: "money",
    INCOME: "money",
    BONUS: "money",
    DEDUCTION: "money",
    LATENESS: "min",
    PERMISSION: "min",
    OVERTIME: "hour",
    ABSENCE: "day",
    DAYOFF: "day",
}

WEEKDAYS_AR = ["الاتنين", "التلات", "الأربع", "الخميس", "الجمعة", "السبت", "الحد"]

# --------------------------------------------------------------------------
# تطبيع النص العربي
# --------------------------------------------------------------------------
_TASHKEEL = re.compile(r"[\u0617-\u061A\u064B-\u0652\u0670\u0640]")
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def norm(text: str) -> str:
    """تطبيع خفيف: أرقام عربية، همزات، تاء مربوطة، تشكيل."""
    t = (text or "").translate(_AR_DIGITS)
    t = _TASHKEEL.sub("", t)
    t = t.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    t = t.replace("ة", "ه").replace("ى", "ي")
    t = t.replace("ـ", "")
    return t.lower()


# --------------------------------------------------------------------------
# الكلمات المفتاحية
# --------------------------------------------------------------------------
# كل عنصر: (نوع, كاتيجوري أو None, كلمات). الكلمات بتتقارن على النص المطبع.
_KEYWORDS = [
    (OVERTIME, None, ["اوفر تايم", "اوفرتايم", "اوفر تايم", "اضافي", "سهرت", "اشتغلت بعد",
                      "شغل بعد", "ساعات زياده", "كملت بعد", "شغل زياده", "شغلت بعد"]),
    (PERMISSION, None, ["اذن", "استاذنت", "استأذنت", "خرجت بدري", "مشيت بدري", "اذن خروج",
                        "اخدت اذن", "خدت اذن", "وقت اذن"]),
    (LATENESS, None, ["اتاخرت", "اتأخرت", "تاخير", "تأخير", "وصلت متاخر", "جيت متاخر",
                      "متاخر", "متأخر", "اتاخر", "اتأخر"]),
    (ABSENCE, None, ["غياب", "غبت", "مجيتش", "مش جيت", "ماروحتش", "مروحتش", "غايب",
                     "مش رايح الشغل", "مش رحت"]),
    (DAYOFF, None, ["شغل يوم اجازه", "اشتغلت في الاجازه", "اشتغلت الاجازه", "يوم راحه",
                    "شغل يوم الجمعه", "شغل في الاجازه"]),
    (BONUS, None, ["بونص", "مكافاه", "مكافأه", "حافز", "حوافز", "زياده في المرتب"]),
    (DEDUCTION, None, ["خصم", "اتخصم", "جزاء", "عقاب", "غرامه", "خصموا"]),
    (INCOME, None, ["قبضت", "استلمت", "دخل", "كسبت", "جالي", "جاتلي", "ايراد", "حصلت علي",
                    "واخد", "خدت فلوس"]),
    (EXPENSE, None, ["صرفت", "صرف", "دفعت", "دفع", "اشتريت", "شريت", "مصاريف", "مصروف",
                     "فاتوره", "دفعت", "حجزت", "سلفت"]),
]

_EXPENSE_HOME = ["بيت", "البيت", "اكل", "عشا", "غدا", "فطار", "قهوه", "سوبر ماركت",
                 "سوبرماركت", "خضار", "فاكهه", "لبس", "هدوم", "دوا", "دواء", "علاج",
                 "ايجار", "كهربا", "ميه", "نت", "غاز", "غسيل", "مطبخ", "بقاله", "لحمه",
                 "فراخ", "سجاير", "شاي", "حلاق", "صيدليه", "مدرسه", "كورس", "موبايل"]
_EXPENSE_WORK = ["شغل", "الشغل", "مواصلات", "بنزين", "تاكسي", "ميكروباص", "اتوبيس",
                 "مشوار", "مشاوير", "ماموريه", "مأمورية", "مهمه", "اوبر", "كريم",
                 "مكتب", "اجتماع", "توك توك", "قطر", "مترو", "باركنج", "شحن العربيه"]

# كلمات ملهاش لازمة في الوصف
_FILLER = ["جنيه", "ج.م", "ج", "بس", "كده", "عشان", "علشان", "من", "في", "على", "ع",
           "اللي", "انا", "كان", "كانت", "النهارده", "امبارح"]


def _hits(text: str, words) -> bool:
    return any(w in text for w in words)


def detect_type(text: str):
    """يرجع (نوع, كاتيجوري) أو (None, None)."""
    n = norm(text)
    for typ, _cat, words in _KEYWORDS:
        if _hits(n, [norm(w) for w in words]):
            cat = None
            if typ == EXPENSE:
                if _hits(n, [norm(w) for w in _EXPENSE_WORK]):
                    cat = "work"
                elif _hits(n, [norm(w) for w in _EXPENSE_HOME]):
                    cat = "home"
                else:
                    cat = "other"
            return typ, cat
    return None, None


# --------------------------------------------------------------------------
# الأرقام والمدد
# --------------------------------------------------------------------------
_NUM = re.compile(r"(\d+(?:[.,]\d+)?)")

_WORD_NUMBERS = [
    (re.compile(r"\bساعتين ونص\b"), 2.5),
    (re.compile(r"\bساعه ونص\b"), 1.5),
    (re.compile(r"\bنص ساعه\b"), 0.5),
    (re.compile(r"\bربع ساعه\b"), 0.25),
    (re.compile(r"\bتلات ساعات\b"), 3.0),
    (re.compile(r"\bاربع ساعات\b"), 4.0),
    (re.compile(r"\bخمس ساعات\b"), 5.0),
    (re.compile(r"\bساعتين\b"), 2.0),
    (re.compile(r"\bساعه\b"), 1.0),
    (re.compile(r"\bنص يوم\b"), 0.5),
    (re.compile(r"\bنص\b"), 0.5),
    (re.compile(r"\bربع\b"), 0.25),
    (re.compile(r"\bيومين\b"), 2.0),
    (re.compile(r"\bتلات ايام\b"), 3.0),
    (re.compile(r"\bيوم\b"), 1.0),
]


def _to_float(s: str) -> float:
    return float(s.replace(",", "."))


def find_value(text: str, typ: str):
    """يرجع (قيمة, وحده) أو (None, None) حسب نوع الحركة."""
    n = norm(text)
    unit = UNIT.get(typ, "money")

    # 1) مدة من كلام زي "ساعتين" / "نص ساعه"
    for rx, val in _WORD_NUMBERS:
        if rx.search(n):
            if unit == "min":
                return val * 60, "min"
            if unit == "hour":
                return val, "hour"
            if unit == "day":
                return val, "day"
            return val, "money"

    # 2) رقم + وحدة صريحة
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(دقيق[هة]|دقايق|دقيقتين|د)\b", n)
    if m and unit == "min":
        return _to_float(m.group(1)), "min"
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(ساع[هة]|ساعات|ساعتين)\b", n)
    if m and unit in ("hour", "min"):
        v = _to_float(m.group(1))
        return (v * 60, "min") if unit == "min" else (v, "hour")
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(يوم|ايام|أيام)\b", n)
    if m and unit == "day":
        return _to_float(m.group(1)), "day"

    # 2.5) الف = ×1000
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(الف|ألف)\b", n)
    if m and unit == "money":
        return _to_float(m.group(1)) * 1000, "money"

    # 3) رقم لوحده
    m = _NUM.search(n)
    if m:
        v = _to_float(m.group(1))
        if unit == "day":
            return v, "day"
        if unit == "hour":
            return v, "hour"
        if unit == "min":
            # "اتأخرت 20" = 20 دقيقة
            return v, "min"
        return v, "money"
    return None, None


_TIME_RANGE = re.compile(
    r"من\s*(\d{1,2})(?::(\d{2}))?\s*(?:ل|لحد|الي|إلى|حت[يى])\s*(\d{1,2})(?::(\d{2}))?"
)


def overtime_from_times(text: str, start_hm: str = "17:30"):
    """لو كتب مدة بالوقت زي "من 6 لـ 9" يرجع الساعات، وإلا None."""
    n = norm(text)
    m = _TIME_RANGE.search(n)
    if not m:
        m2 = re.search(r"(?:لحد|ل|الي|إلى|حت[يى])\s*(\d{1,2})(?::(\d{2}))?", n)
        if not m2:
            return None
        try:
            h = int(start_hm.split(":")[0])
            mi = int(start_hm.split(":")[1]) if ":" in start_hm else 0
        except Exception:
            h, mi = 17, 30
        end_h = int(m2.group(1))
        end_m = int(m2.group(2) or 0)
        if end_h < 12:
            end_h += 12
        start_min = h * 60 + mi
        end_min = end_h * 60 + end_m
        if end_min <= start_min:
            return None
        return round((end_min - start_min) / 60, 2)
    sh, sm = int(m.group(1)), int(m.group(2) or 0)
    eh, em = int(m.group(3)), int(m.group(4) or 0)
    if eh < 12:
        eh += 12
    if sh < 12:
        sh += 12
    mins = (eh * 60 + em) - (sh * 60 + sm)
    if mins <= 0:
        return None
    return round(mins / 60, 2)


# --------------------------------------------------------------------------
# التواريخ
# --------------------------------------------------------------------------
_REL_DAYS = [
    (["اول امبارح", "أول امبارح", "قبل امبارح"], 2),
    (["امبارح", "امبارحه", "امس", "أمس"], 1),
    (["النهارده", "النهاردة", "اليوم", "دلوقتي"], 0),
]

_WD_WORDS = {
    "الاتنين": 0, "الاثنين": 0, "التلات": 1, "الثلاثاء": 1, "التلاته": 1,
    "الاربع": 2, "الأربع": 2, "الاربعاء": 2, "الخميس": 3,
    "الجمعه": 4, "الجمعة": 4, "السبت": 5, "الحد": 6, "الاحد": 6, "الأحد": 6,
}


def day_hint(text: str, today: dt.date):
    """لو الرسالة فيها إشارة ليوم معين يرجع التاريخ، وإلا None."""
    n = norm(text)
    for words, back in _REL_DAYS:
        for w in words:
            if norm(w) in n:
                return today - dt.timedelta(days=back)

    # يوم/تاريخ صريح: 10/12 أو ١٠/١٢
    m = re.search(r"\b(\d{1,2})\s*/\s*(\d{1,2})(?:\s*/\s*(\d{2,4}))?\b", n)
    if m:
        d, mo = int(m.group(1)), int(m.group(2))
        y = int(m.group(3)) if m.group(3) else today.year
        if y < 100:
            y += 2000
        try:
            return dt.date(y, mo, d)
        except ValueError:
            return None

    # "يوم 10" أو "يوم ١٠"
    m = re.search(r"يوم\s+(\d{1,2})\b", n)
    if m:
        d = int(m.group(1))
        try:
            cand = today.replace(day=d)
        except ValueError:
            return None
        if cand > today:
            # الشهر اللي فات
            first = today.replace(day=1)
            prev = first - dt.timedelta(days=1)
            try:
                cand = prev.replace(day=d)
            except ValueError:
                return None
        return cand

    # اسم اليوم: "الجمعة" = أقرب جمعة فاتت (أو النهارده)
    for w, wd in _WD_WORDS.items():
        if norm(w) in n:
            delta = (today.weekday() - wd) % 7
            return today - dt.timedelta(days=delta)
    return None


# --------------------------------------------------------------------------
# تقسيم الرسالة لأجزاء
# --------------------------------------------------------------------------
_SPLIT_RE = re.compile(r"[\n،;؛]+|\s+و\s+")


def split_clauses(text: str):
    """تقسيم على سطور/فواصل، وعلى "و" لو الجزئين فيهم حاجة معنى."""
    raw = [p.strip() for p in re.split(r"[\n،;؛]+", text or "") if p.strip()]
    out = []
    for part in raw:
        pieces = [p.strip() for p in re.split(r"\s+و\s+", part) if p.strip()]
        if len(pieces) <= 1:
            out.append(part)
            continue
        buf = pieces[0]
        for nxt in pieces[1:]:
            a_t, _ = detect_type(buf)
            b_t, _ = detect_type(nxt)
            a_num = bool(_NUM.search(norm(buf))) or _hits(norm(buf), ["ساعتين", "ساعه", "نص"])
            b_num = bool(_NUM.search(norm(nxt))) or _hits(norm(nxt), ["ساعتين", "ساعه", "نص"])
            # "و نص" / "و ساعه" مكملين للجزء اللي قبلهم
            if nxt.strip() in ("نص", "ربع", "ساعه", "ساعتين") or (not b_t and not b_num):
                buf = buf + " و " + nxt
                continue
            if a_t and b_t:
                out.append(buf)
                buf = nxt
            elif a_num and b_num:
                out.append(buf)
                buf = nxt
            else:
                buf = buf + " و " + nxt
        out.append(buf)
    return [p for p in out if p.strip()]


# --------------------------------------------------------------------------
# تحليل رسالة كاملة
# --------------------------------------------------------------------------
def parse_message(text: str, today: dt.date, overtime_start: str = "17:30"):
    """يرجع (entries, unclear) — unclear فيها الحاجات اللي محتاجة سؤال."""
    base_day = day_hint(text, today) or today
    entries, unclear = [], []
    last_money = None  # (نوع, كاتيجوري) من الجزء اللي قبله
    for clause in split_clauses(text):
        cday = day_hint(clause, today) or base_day
        typ, cat = detect_type(clause)
        if not typ:
            val, _u = find_value(clause, EXPENSE)
            if val is not None and last_money:
                ityp, icat = last_money
                if ityp == EXPENSE:
                    icat = _expense_cat(clause, icat)
                entries.append({
                    "id": "e-" + uuid.uuid4().hex[:8],
                    "type": ityp,
                    "cat": icat if ityp == EXPENSE else None,
                    "value": val,
                    "unit": "money",
                    "note": clean_note(clause),
                    "at": dt.datetime.now().isoformat(timespec="seconds"),
                })
                continue
            if val is not None:
                unclear.append({"clause": clause, "amount": val, "day": cday.isoformat(),
                                "reason": "type"})
            continue
        val, unit = find_value(clause, typ)
        if typ == OVERTIME:
            from_times = overtime_from_times(clause, overtime_start)
            if from_times:
                val, unit = from_times, "hour"
        if val is None:
            unclear.append({"clause": clause, "amount": None, "day": cday.isoformat(),
                            "reason": "amount", "type": typ, "cat": cat})
            continue
        entries.append({
            "id": "e-" + uuid.uuid4().hex[:8],
            "type": typ,
            "cat": cat if typ == EXPENSE else None,
            "value": val,
            "unit": unit,
            "note": clean_note(clause),
            "at": dt.datetime.now().isoformat(timespec="seconds"),
        })
        if typ in (EXPENSE, INCOME, BONUS, DEDUCTION):
            last_money = (typ, cat)
        else:
            last_money = None
    return entries, unclear


def _expense_cat(clause: str, fallback="other"):
    n = norm(clause)
    if _hits(n, [norm(w) for w in _EXPENSE_WORK]):
        return "work"
    if _hits(n, [norm(w) for w in _EXPENSE_HOME]):
        return "home"
    return fallback or "other"


def clean_note(clause: str) -> str:
    n = clause.strip()
    n = re.sub(r"\s+", " ", n)
    return n[:120]


# --------------------------------------------------------------------------
# المخزن
# --------------------------------------------------------------------------
def default_ledger():
    return {
        "v": 1,
        "settings": {
            "overtime_start": "17:30",
            "base_salary": None,
            "grace_minutes": 15,
            "lateness_per_hour": None,
            "permission_per_hour": None,
            "absence_per_day": None,
            "overtime_per_hour": None,
            "dayoff_per_day": None,
        },
        "days": {},
        "state": {},
    }


def get_day(ledger, day: str):
    return ledger.setdefault("days", {}).setdefault(day, {"entries": []})


def add_entries(ledger, day: str, entries):
    d = get_day(ledger, day)
    d["entries"].extend(entries)
    return d


def day_totals(ledger, day: str):
    t = {k: 0.0 for k in LABELS}
    t["exp_home"] = 0.0
    t["exp_work"] = 0.0
    t["exp_other"] = 0.0
    for e in ledger.get("days", {}).get(day, {}).get("entries", []):
        typ = e["type"]
        v = float(e.get("value") or 0)
        t[typ] = t.get(typ, 0.0) + v
        if typ == EXPENSE:
            t["exp_" + (e.get("cat") or "other")] += v
    return t


def range_totals(ledger, start: dt.date, end: dt.date):
    t = {k: 0.0 for k in LABELS}
    t["exp_home"] = t["exp_work"] = t["exp_other"] = 0.0
    for day, info in ledger.get("days", {}).items():
        try:
            d = dt.date.fromisoformat(day)
        except ValueError:
            continue
        if start <= d <= end:
            dt_ = day_totals(ledger, day)
            for k, v in dt_.items():
                t[k] = t.get(k, 0.0) + v
    return t


# --------------------------------------------------------------------------
# التنسيق
# --------------------------------------------------------------------------
def money(v) -> str:
    v = float(v or 0)
    if abs(v - round(v)) < 0.01:
        return f"{int(round(v))}"
    return f"{v:.2f}".rstrip("0").rstrip(".")


def dur(minutes) -> str:
    minutes = float(minutes or 0)
    if minutes < 60:
        return f"{money(minutes)} د"
    h = minutes / 60
    return f"{money(h)} س"


def hours(v) -> str:
    return f"{money(v)} س"


def day_name(d: dt.date) -> str:
    return WEEKDAYS_AR[d.weekday()]


def fmt_day(d: dt.date) -> str:
    return f"{day_name(d)} {d.day}/{d.month}"


def entry_line(e) -> str:
    typ = e["type"]
    v = float(e.get("value") or 0)
    note = (e.get("note") or "").strip()
    note = re.sub(r"^(و\s*)", "", note)
    if typ == EXPENSE:
        cat = CATS.get(e.get("cat") or "other", CATS["other"])
        return f"• {cat} {money(v)} ج" + (f" — {note}" if note else "")
    if typ in (INCOME, BONUS, DEDUCTION):
        return f"• {LABELS[typ]} {money(v)} ج" + (f" — {note}" if note else "")
    if typ in (LATENESS, PERMISSION):
        return f"• {LABELS[typ]} {dur(v)}" + (f" — {note}" if note else "")
    if typ == OVERTIME:
        return f"• أوفر تايم {hours(v)}" + (f" — {note}" if note else "")
    if typ in (ABSENCE, DAYOFF):
        return f"• {LABELS[typ]} {money(v)} يوم" + (f" — {note}" if note else "")
    return f"• {money(v)}"


def day_summary(ledger, day: str) -> str:
    d = dt.date.fromisoformat(day)
    info = ledger.get("days", {}).get(day, {"entries": []})
    entries = info.get("entries", [])
    t = day_totals(ledger, day)
    lines = [f"📅 {fmt_day(d)}", ""]
    if not entries:
        lines.append("مفيش حاجة متسجلة اليوم ده.")
        return "\n".join(lines)

    exp = [e for e in entries if e["type"] == EXPENSE]
    if exp:
        lines.append("خرج:")
        lines += [entry_line(e) for e in exp]
        lines.append(f"خرج كله: {money(t[EXPENSE])} ج")
        lines.append("")
    others = [e for e in entries if e["type"] != EXPENSE]
    if others:
        lines.append("حاجات تانية:")
        lines += [entry_line(e) for e in others]
        lines.append("")
    inn = t[INCOME] + t[BONUS]
    if inn:
        lines.append(f"دخل كله: {money(inn)} ج")
    diff = inn - t[EXPENSE]
    if diff >= 0:
        lines.append(f"الفرق: زيادة {money(diff)} ج")
    else:
        lines.append(f"الفرق: ناقص {money(-diff)} ج")
    return "\n".join(lines)


def range_summary(ledger, start: dt.date, end: dt.date, title: str) -> str:
    t = range_totals(ledger, start, end)
    lines = [f"📊 {title}", ""]
    days = []
    d = start
    while d <= end:
        key = d.isoformat()
        if ledger.get("days", {}).get(key, {}).get("entries"):
            days.append(d)
        d += dt.timedelta(days=1)
    if not days:
        lines.append("مفيش حاجة متسجلة في الفترة دي.")
        return "\n".join(lines)
    for d in days:
        dt_ = day_totals(ledger, d.isoformat())
        out = dt_[EXPENSE]
        inn = dt_[INCOME] + dt_[BONUS]
        lines.append(f"• {fmt_day(d)}: خرج {money(out)} / دخل {money(inn)}")
    lines.append("")
    if t[EXPENSE]:
        lines.append(f"خرج كله: {money(t[EXPENSE])} ج")
        for k, name in (("exp_home", "البيت"), ("exp_work", "الشغل"), ("exp_other", "غير كده")):
            if t[k]:
                lines.append(f"  - {name}: {money(t[k])} ج")
    if t[INCOME]:
        lines.append(f"دخل: {money(t[INCOME])} ج")
    if t[BONUS]:
        lines.append(f"بونص: {money(t[BONUS])} ج")
    if t[DEDUCTION]:
        lines.append(f"خصم: {money(t[DEDUCTION])} ج")
    if t[LATENESS]:
        lines.append(f"تأخير: {dur(t[LATENESS])}")
    if t[PERMISSION]:
        lines.append(f"أذونات: {dur(t[PERMISSION])}")
    if t[ABSENCE]:
        lines.append(f"غياب: {money(t[ABSENCE])} يوم")
    if t[OVERTIME]:
        lines.append(f"أوفر تايم: {hours(t[OVERTIME])}")
    if t[DAYOFF]:
        lines.append(f"شغل أجازات: {money(t[DAYOFF])} يوم")
    lines.append("")
    diff = (t[INCOME] + t[BONUS]) - t[EXPENSE]
    lines.append(f"دخل كله: {money(t[INCOME] + t[BONUS])} ج")
    lines.append(f"خرج كله: {money(t[EXPENSE])} ج")
    lines.append(f"الفرق: {'زيادة' if diff >= 0 else 'ناقص'} {money(abs(diff))} ج")
    return "\n".join(lines)


MONEY_SETTINGS = [
    ("base_salary", "المرتب الأساسي"),
    ("lateness_per_hour", "خصم ساعة التأخير"),
    ("permission_per_hour", "خصم ساعة الإذن"),
    ("absence_per_day", "خصم يوم الغياب"),
    ("overtime_per_hour", "أجر ساعة الأوفر تايم"),
    ("dayoff_per_day", "أجر يوم الأجازة اللي شغلت فيه"),
    ("grace_minutes", "سماح التأخير (دقايق)"),
]


def pay_summary(ledger, year: int, month: int) -> str:
    start = dt.date(year, month, 1)
    nxt = dt.date(year + (month == 12), (month % 12) + 1, 1)
    end = nxt - dt.timedelta(days=1)
    t = range_totals(ledger, start, end)
    s = ledger.get("settings", {})
    lines = [f"💼 حساب شهر {month}/{year}", ""]
    missing = []

    def rate(key):
        v = s.get(key)
        if v in (None, ""):
            missing.append(key)
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            missing.append(key)
            return None

    base = rate("base_salary")
    ot_rate = rate("overtime_per_hour")
    do_rate = rate("dayoff_per_day")
    ab_rate = rate("absence_per_day")
    late_rate = rate("lateness_per_hour")
    perm_rate = rate("permission_per_hour")
    grace = s.get("grace_minutes") or 0
    try:
        grace = float(grace)
    except (TypeError, ValueError):
        grace = 0

    total = 0.0
    lines.append(f"المرتب الأساسي: {money(base) if base is not None else 'مش متحدد'} ج")
    if base:
        total += base
    if t[OVERTIME]:
        add = (t[OVERTIME] * ot_rate) if ot_rate is not None else None
        lines.append(f"أوفر تايم {hours(t[OVERTIME])}: " + (f"+{money(add)} ج" if add is not None else "محتاج أجر الساعة"))
        if add:
            total += add
    if t[DAYOFF]:
        add = (t[DAYOFF] * do_rate) if do_rate is not None else None
        lines.append(f"شغل أجازات {money(t[DAYOFF])} يوم: " + (f"+{money(add)} ج" if add is not None else "محتاج أجر اليوم"))
        if add:
            total += add
    if t[BONUS]:
        lines.append(f"بونص: +{money(t[BONUS])} ج")
        total += t[BONUS]
    late_min = max(0.0, t[LATENESS] - grace)
    if t[LATENESS]:
        if late_rate is not None:
            ded = (late_min / 60) * late_rate
            lines.append(f"تأخير {dur(t[LATENESS])} (بعد السماح): -{money(ded)} ج")
            total -= ded
        else:
            lines.append(f"تأخير {dur(t[LATENESS])}: محتاج خصم الساعة")
    if t[PERMISSION]:
        if perm_rate is not None:
            ded = (t[PERMISSION] / 60) * perm_rate
            lines.append(f"أذونات {dur(t[PERMISSION])}: -{money(ded)} ج")
            total -= ded
        else:
            lines.append(f"أذونات {dur(t[PERMISSION])}: محتاج خصم ساعة الإذن")
    if t[ABSENCE]:
        if ab_rate is not None:
            ded = t[ABSENCE] * ab_rate
            lines.append(f"غياب {money(t[ABSENCE])} يوم: -{money(ded)} ج")
            total -= ded
        else:
            lines.append(f"غياب {money(t[ABSENCE])} يوم: محتاج خصم اليوم")
    if t[DEDUCTION]:
        lines.append(f"خصومات: -{money(t[DEDUCTION])} ج")
        total -= t[DEDUCTION]
    lines.append("")
    lines.append(f"الصافي المتوقع: {money(total)} ج")
    if missing:
        names = dict(MONEY_SETTINGS)
        lines.append("")
        lines.append("ناقص تحدد: " + "، ".join(names.get(k, k) for k in dict.fromkeys(missing)))
        lines.append("من ⚙️ الإعدادات")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# مساعدات
# --------------------------------------------------------------------------
def today_cairo():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("Africa/Cairo")).date()
    except Exception:
        return dt.date.today()


def week_bounds(today: dt.date):
    """الأسبوع من السبت للجمعة."""
    start = today - dt.timedelta(days=(today.weekday() - 5) % 7)
    return start, start + dt.timedelta(days=6)


def month_bounds(today: dt.date):
    start = today.replace(day=1)
    nxt = dt.date(today.year + (today.month == 12), (today.month % 12) + 1, 1)
    return start, nxt - dt.timedelta(days=1)


# --------------------------------------------------------------------------
# أوامر الإعدادات بالكلام العادي
# --------------------------------------------------------------------------
_RATE_WORDS = [
    ("overtime_start", ["بدايه الاوفر تايم", "بدايه الاوفر", "يبدا الاوفر"]),
    ("grace_minutes", ["دقايق السماح", "السماح"]),
    ("base_salary", ["المرتب الاساسي", "المرتب", "الراتب", "الاساسي"]),
    ("absence_per_day", ["خصم اليوم", "خصم الغياب", "خصم يوم الغياب", "يوم الغياب"]),
    ("lateness_per_hour", ["خصم ساعه التاخير", "خصم التاخير", "ساعه التاخير"]),
    ("permission_per_hour", ["خصم ساعه الاذن", "خصم الاذن", "ساعه الاذن"]),
    ("overtime_per_hour", ["اجر ساعه الاوفر تايم", "ساعه الاوفر تايم", "الاوفر تايم"]),
    ("dayoff_per_day", ["اجر يوم الاجازه", "يوم الاجازه"]),
]


def parse_setting_command(text: str):
    """لو الرسالة بتظبط قيمة إعداد، يرجع (المفتاح، القيمة) وإلا (None, None)."""
    n = norm(text)
    if not any(w in n for w in ["اجر", "المرتب", "الراتب", "سماح", "بدايه", "بقى", "خلي", "ظبط", "اعتبر"]):
        return None, None
    for key, words in _RATE_WORDS:
        if not any(norm(w) in n for w in words):
            continue
        if key == "overtime_start":
            m = re.search(r"(\d{1,2})(?::(\d{2}))?", n)
            if not m:
                continue
            h = int(m.group(1))
            mi = int(m.group(2) or 0)
            if ":" not in n and h < 12:
                h += 12
            if h > 23 or mi > 59:
                continue
            return key, f"{h:02d}:{mi:02d}"
        nums = _NUM.findall(n)
        if not nums:
            continue
        return key, _to_float(nums[-1])
    return None, None


# --------------------------------------------------------------------------
# تصحيح الحركات بالكلام العادي
# --------------------------------------------------------------------------
_DELETE_WORDS = ["امسح", "شيل", "الغي", "احذف", "مسح"]
_EDIT_WORDS = ["كان", "مش", "خليها", "خلي", "صحح", "تعدل", "عدل"]


def parse_correction(text: str):
    """يرجع dict فيه العملية والكلمة المفتاحية والقيمة، أو None."""
    n = norm(text)
    is_delete = any(w in n for w in _DELETE_WORDS)
    is_edit = ("كان" in n and "مش" in n) or any(w in n for w in ["خليها", "صحح", "عدل"])
    if not (is_delete or is_edit):
        return None
    last = any(w in n for w in ["اخر بند", "اخر حركه", "اخر حاجه", "اخر سطر"])
    # كلمة الوصف: الكلمة اللي بعد "بتاع"/"حق" أو أول كلمة معنى بعد نوع
    word = None
    m = re.search(r"(?:بتاع|بتاعة|حق|علي|ع)\s+([^\s]+(?:\s+[^\s]+)?)", n)
    if m:
        word = m.group(1)
    val = None
    if is_edit:
        m2 = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:جنيه|ج)?\s*(?:مش|بقى|خليها|كان)", n)
        if m2:
            val = _to_float(m2.group(1))
        else:
            nums = _NUM.findall(n)
            if nums:
                val = _to_float(nums[-1])
    if word is None and is_edit:
        m3 = re.match(r"\s*([^\s]+)\s+كان", n)
        if m3:
            word = m3.group(1)
    return {"op": "delete" if is_delete else "edit", "last": last, "word": word, "value": val}


def find_entries(entries, word=None, last=False):
    """يرجع لستة الحركات المطابقة (الأحدث الأول)."""
    if last or not word:
        return entries[-1:] if entries else []
    w = norm(word)
    hits = [e for e in entries if w and w in norm(e.get("note", ""))]
    return hits[-1:] if hits else []
