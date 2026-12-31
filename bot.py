#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""مرتبي — بوت تليجرام لتسجيل يوميات المرتب.

- تختار اليوم بزراير، وكل اللي تكتبه بيتسجل على اليوم ده.
- تحلل الكلام المصري: صرف (بيت/شغل/غير كده)، دخل، تأخير، إذن، غياب، أوفر تايم،
  بونص، خصم، شغل يوم أجازة.
- إعدادات: بداية الأوفر تايم + أجر الساعة واليوم اللي تحتاجه آخر الشهر.
- ملخصات: يوم / أسبوع / شهر + PDF.

المتغيرات المطلوبة على Render:
  TELEGRAM_BOT_TOKEN
  UPSTASH_REDIS_REST_URL , UPSTASH_REDIS_REST_TOKEN   (مخزن اليوميات)
اختياري:
  OWNER_ID      رقم تيليجرام هيما (افتراضي 103877839)
  LEDGER_KEY    اسم المفتاح في المخزن
  PORT          بورت صفحة الصحة
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import io
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    ApplicationHandlerStop,
    filters,
)

import core
import pdfmake

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", level=logging.INFO)
# Telegram bot tokens are embedded in request URLs. Never log those URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("salary")

OWNER_ID = int(os.getenv("OWNER_ID", "8211631693"))

BTN_LOG = "📝 سجل"
BTN_TODAY = "📅 اليوم"
BTN_PICK = "🗓 اختر يوم"
BTN_SUMMARY = "📊 ملخص"
BTN_SETTINGS = "⚙️ الإعدادات"
BTN_LAW = "⚖️ قانون العمل"
BTN_EXPENSE = "مصاريف 💸"

def menu(today=None) -> ReplyKeyboardMarkup:
    """الصف الرئيسي: سجل / اختار يوم / ملخص / الإعدادات / قانون العمل."""
    return ReplyKeyboardMarkup(
        [[KeyboardButton(BTN_LOG), KeyboardButton(BTN_EXPENSE), KeyboardButton(BTN_PICK)],
         [KeyboardButton(BTN_SUMMARY)],
         [KeyboardButton(BTN_SETTINGS), KeyboardButton(BTN_LAW)]],
        resize_keyboard=True,
    )


# أنواع اليوم. كل نوع معاه ليستة subs فاضية دلوقتي: لما هيما يقول بنود نوع،
# بتتحط هنا كأزرار فرعية من غير أي تعديل في باقي الكود.
NATURES = {
    "work":   {"label": "يوم عمل",  "subs": [
        {"label": "مواصلات — رايح", "code": "transport_out", "action": "transport",
         "dir": "out", "note": "رايح الشغل"},
        {"label": "مواصلات — مروح", "code": "transport_back", "action": "transport",
         "dir": "back", "note": "مروح البيت"},
        {"label": "مأمورية", "code": "errand", "action": "errand", "subs": [
            {"label": "مصروف المأمورية", "code": "errand_cost", "action": "transport",
             "note": "مصروف المأمورية"},
            {"label": "بونص", "code": "bonus", "action": "amount", "type": core.BONUS,
             "note": "بونص"},
            {"label": "إكرامية", "code": "gratuity", "action": "amount", "type": core.INCOME,
             "note": "إكرامية"},
            {"label": "بونص الوجبة", "code": "meal_bonus", "action": "amount", "type": core.INCOME,
             "note": "بونص الوجبة"},
            {"label": "عهدة", "code": "custody", "action": "amount", "type": core.CUSTODY,
             "note": "عهدة"},
            {"label": "حساب المأمورية", "code": "errand_total", "action": "total"},
        ]},
        {"label": "تأخير",      "code": "lateness",   "action": "arrival"},
        {"label": "إذن",        "code": "permission", "action": "entry", "type": core.PERMISSION},
        {"label": "وقت إضافي",  "code": "overtime",   "action": "entry", "type": core.OVERTIME},
        {"label": "جزاء",       "code": "deduction",  "action": "entry", "type": core.DEDUCTION,
         "need_reason": True},
        {"label": "سلفة",       "code": "advance",    "action": "amount", "type": core.ADVANCE,
         "note": "سلفة"},
    ]},
    "leave":  {"label": "إجازة",    "subs": []},
    "absent": {"label": "غياب",     "subs": []},
    "home":   {"label": "في المنزل", "subs": []},
}
NATURE_ORDER = ["work", "leave", "absent", "home"]


def nature_keyboard(day: str, selected: str = None) -> InlineKeyboardMarkup:
    if selected is None:
        selected = (STORE.data.get("days", {}).get(day) or {}).get("nature")
    rows, row = [], []
    for key in NATURE_ORDER:
        item = NATURES[key]
        cb = f"natm:{day}:{key}" if item["subs"] else f"nat:{day}:{key}"
        label = ("✓ " if key == selected else "") + item["label"]
        row.append(InlineKeyboardButton(label, callback_data=cb))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def find_button(key: str, path):
    """بيرجع (الزر, الأب) من شجرة أزرار النوع. path ليستة أكواد متداخلة."""
    node = NATURES.get(key) or {}
    parent = None
    for code in path:
        nxt = next((x for x in (node.get("subs") or []) if x["code"] == code), None)
        if nxt is None:
            return None, None
        parent, node = node, nxt
    return node, parent


def filled_srcs(day: str, eid: str = None) -> set:
    """أكواد البنود اللي ليها بيانات متسجلة على اليوم ده (أو على مأمورية واحدة)."""
    info = STORE.data.get("days", {}).get(day) or {}
    entries = info.get("entries") or []
    if eid is not None:
        entries = [e for e in entries if core.entry_errand(e, info) == eid]
    return {e.get("src") for e in entries if e.get("src")}


def sub_done(day: str, codes) -> bool:
    """هل البند ده فيه بيانات خلاص؟"""
    path = ".".join(codes)
    info = STORE.data.get("days", {}).get(day) or {}
    srcs = filled_srcs(day, cur_errand(day) if (codes and codes[0] == "errand") else None)
    if path == "errand":
        return bool(core.day_errands(info)) or \
            any(s.startswith("errand.") for s in srcs)
    if path == "lateness":
        return bool(info.get("arrival")) or path in srcs
    return any(s == path or s.startswith(path + ".") for s in srcs)


def sub_label(day: str, codes, sub) -> str:
    return ("✓ " if sub_done(day, codes) else "") + sub["label"]


def nature_submenu(day: str, key: str, path=None) -> InlineKeyboardMarkup:
    path = path or []
    node, _ = find_button(key, path)
    node = node or NATURES.get(key) or {}
    rows = []
    if path:
        rows.append([InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")])
    for sub in (node.get("subs") or []):
        code_path = ".".join(path + [sub["code"]])
        rows.append([InlineKeyboardButton(sub_label(day, path + [sub["code"]], sub),
                                          callback_data=f"nats:{day}:{key}:{code_path}")])
    if not path:
        # لو في بونص معلّق على اليوم، زراره يبان من أول شاشة بيدخلها
        if core.pending_bonus_entries(STORE.data, day):
            rows.append([InlineKeyboardButton(BTN_BONUS_PENDING,
                                              callback_data=f"pb:{day}")])
        rows.append([InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")])
        rows.append([InlineKeyboardButton("🗑 حذف بيانات اليوم", callback_data=f"dyd:{day}")])
    return InlineKeyboardMarkup(rows)


def errand_rows(day: str) -> list:
    """بنود المأمورية، وتحتهم إضافة مأمورية وتبديل بينهم ورجوع."""
    node, _ = find_button("work", ["errand"])
    rows = [[InlineKeyboardButton(sub_label(day, ["errand", sub["code"]], sub),
                                  callback_data=f"nats:{day}:work:errand.{sub['code']}")]
            for sub in (node.get("subs") or [])]
    rows.append([InlineKeyboardButton(BTN_BONUS_PENDING, callback_data=f"pb:{day}")])
    rows.append([InlineKeyboardButton("➕ إضافة مأمورية", callback_data=f"ern:{day}")])
    if core.day_errands(STORE.data.get("days", {}).get(day) or {}):
        rows.append([InlineKeyboardButton("🗑 حذف المأمورية", callback_data=f"erx:{day}")])
    errands = core.day_errands(STORE.data.get("days", {}).get(day) or {})
    if len(errands) > 1:
        cur = cur_errand(day)
        for er in errands:
            mark = "✓ " if er["id"] == cur else ""
            rows.append([InlineKeyboardButton(mark + er["name"],
                                              callback_data=f"er:{day}:{er['id']}")])
    rows.append([InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")])
    return rows


def errand_markup(day: str) -> InlineKeyboardMarkup:
    """بنود المأمورية بعد ما اسمها يتكتب، وتحتهم رجوع، وتعديل/حذف الاسم."""
    rows = errand_rows(day)
    rows.append([InlineKeyboardButton(ACTION_EDIT, callback_data=f"act:edit:{day}"),
                 InlineKeyboardButton(ACTION_DEL, callback_data=f"act:del:{day}")])
    return InlineKeyboardMarkup(rows)


async def stale_reply(msg) -> None:
    await msg.reply_text("الزرار ده قديم أو مش معروف — دي القائمة الحالية:",
                         reply_markup=main_inline())


def menu_rows_for(day: str, owner) -> list:
    """أزرار القائمة اللي هو جواها، عشان تفضل ظاهرة بعد أي حفظ.

    من غير سطر «رجوع» بتاعها: صف الإجراءات تحت فيه رجوع بالفعل.
    """
    if (owner or {}).get("kind") != "nature":
        return []
    key = owner.get("key") or "work"
    path = owner.get("path") or []
    rows = errand_rows(day) if path == ["errand"] else \
        [list(r) for r in nature_submenu(day, key, path).inline_keyboard]
    return [r for r in rows
            if not (len(r) == 1 and (getattr(r[0], "callback_data", "") or "").startswith("bk:"))]


def cur_errand(day: str) -> str:
    """المأمورية اللي هو جواها دلوقتي."""
    info = STORE.data.get("days", {}).get(day) or {}
    errands = core.day_errands(info)
    cur = info.get("current_errand") or ""
    if cur and any(e["id"] == cur for e in errands):
        return cur
    return errands[0]["id"] if errands else ""


def count_words(n: int, one: str, two: str, few: str, many: str) -> str:
    """صياغة العدد بالمصري: بند واحد، بندين، 3 بنود، 11 بند."""
    if n == 1:
        return one
    if n == 2:
        return two
    if 3 <= n <= 10:
        return f"{n} {few}"
    return f"{n} {many}"


def items_words(n: int) -> str:
    return count_words(n, "بند واحد", "بندين", "بنود", "بند")


def errands_words(n: int) -> str:
    return count_words(n, "مأمورية واحدة", "مأموريتين", "مأموريات", "مأمورية")


def day_delete_counts(day: str):
    """اللي هيتمسح من اليوم: عدد البنود، عدد المأموريات، ونوع اليوم."""
    info = core.get_day(STORE.data, day)
    return (len(info.get("entries") or []),
            len(core.day_errands(info)),
            core.nature_label(STORE.data, day))


def day_delete_question(day: str) -> str:
    n, m, nat = day_delete_counts(day)
    d = dt.date.fromisoformat(day)
    if not n and not m and not nat:
        return f"مفيش حاجة متسجلة في يوم {core.fmt_day(d)} أصلاً."
    parts = []
    if n:
        parts.append(items_words(n))
    if m:
        parts.append(errands_words(m))
    if nat:
        parts.append(f"نوع اليوم ({nat})")
    what = "، و".join(parts)
    return (f"هتحذف كل بيانات يوم {core.fmt_day(d)}: {what}.\n"
            "الحذف نهائي ومش هينفع أرجّعه. تأكد؟")


def scope_day(day: str) -> dict:
    return {"kind": "day", "day": day, "start": day, "end": day,
            "title": core.fmt_day(dt.date.fromisoformat(day))}


def scope_week(today=None) -> dict:
    start, end = core.week_bounds(today or core.today_cairo())
    return {"kind": "week", "start": start.isoformat(), "end": end.isoformat(),
            "title": core.week_title(start, end)}


def scope_month(today=None) -> dict:
    today = today or core.today_cairo()
    start, end = core.month_bounds(today)
    return {"kind": "month", "start": start.isoformat(), "end": end.isoformat(),
            "title": f"شهر {today.month}/{today.year}"}


def scope_pay(today=None) -> dict:
    today = today or core.today_cairo()
    start, end = core.month_bounds(today)
    return {"kind": "pay", "start": start.isoformat(), "end": end.isoformat(),
            "title": f"حساب مرتب شهر {today.month}/{today.year}",
            "year": today.year, "month": today.month}


def scope_days(scope) -> list:
    scope = scope or {}
    if scope.get("kind") in ("all", "", None):
        return days_with_entries()
    start, end = scope.get("start"), scope.get("end")
    if not start or not end:
        return days_with_entries()
    out = []
    for key, info in (STORE.data.get("days") or {}).items():
        if not (start <= key <= end):
            continue
        info = info or {}
        if (info.get("entries") or []) or core.day_errands(info):
            out.append(key)
    return sorted(out, reverse=True)


def scope_counts(scope):
    days = scope_days(scope)
    n_entries = sum(len((STORE.data.get("days", {}).get(d) or {}).get("entries") or [])
                    for d in days)
    n_errands = sum(len(core.day_errands(STORE.data.get("days", {}).get(d) or {}))
                    for d in days)
    return len(days), n_entries, n_errands


def scope_summary_text(scope) -> str:
    scope = scope or {}
    kind = scope.get("kind")
    if kind == "day":
        return core.day_summary(STORE.data, scope.get("day") or core.today_cairo().isoformat())
    if kind == "pay":
        return core.pay_summary(STORE.data, scope.get("year") or core.today_cairo().year,
                                scope.get("month") or core.today_cairo().month)
    if kind in ("week", "month"):
        start = dt.date.fromisoformat(scope["start"])
        end = dt.date.fromisoformat(scope["end"])
        if kind == "week":
            # Stored navigation from an older build can still carry old week boundaries.
            start, end = core.week_bounds(start)
            return core.week_summary(STORE.data, start, end)
        return core.range_summary(STORE.data, start, end, scope.get("title") or "")
    return "مفيش ملخص."


def summary_view_screen(scope) -> dict:
    return {"kind": "summary_view", "scope": scope, "back": {"kind": "summary"}}


def summary_view_markup(scope) -> InlineKeyboardMarkup:
    day = (scope or {}).get("day") or core.today_cairo().isoformat()
    rows = []
    if scope_pending(scope):
        start = (scope or {}).get("start") or day
        end = (scope or {}).get("end") or day
        rows.append([InlineKeyboardButton(BTN_BONUS_PENDING,
                                          callback_data=f"pb:{day}:{start}:{end}")])
    rows += [[InlineKeyboardButton("✏️ تعديل", callback_data="su:edit"),
             InlineKeyboardButton("🗑 حذف", callback_data="su:del")],
            [InlineKeyboardButton("↩️ رجوع للقائمة السابقة", callback_data=f"bk:{day}"),
             InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="su:home")]]
    if (scope or {}).get("kind") in ("month", "pay"):
        rows.append([InlineKeyboardButton("📄 PDF للشهر", callback_data="sm:pdf")])
    return InlineKeyboardMarkup(rows)


def prev_screen(uid: int) -> dict:
    st = state_of(STORE.data, uid)
    cur = st.get("current") or {}
    return cur if cur.get("kind") else {"kind": "summary"}


def period_delete_question(scope) -> str:
    days, n_entries, n_errands = scope_counts(scope)
    title = (scope or {}).get("title") or "الفترة دي"
    if not days:
        return f"مفيش بيانات في {title}."
    parts = [count_words(days, "يوم واحد", "يومين", "أيام", "يوم")]
    if n_entries:
        parts.append(items_words(n_entries))
    if n_errands:
        parts.append(errands_words(n_errands))
    return (f"هتحذف كل بيانات {title}: " + "، و".join(parts) + ".\n"
            "الحذف نهائي ومش هينفع أرجّعه. تأكد؟")


def period_delete_markup(day: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("لأ بلاش", callback_data="pd:cancel")],
        [InlineKeyboardButton("أيوه احذف", callback_data="pd:yes")],
        [InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")],
    ])


def days_with_entries(limit: int = 10) -> list:
    days = [k for k, v in (STORE.data.get("days") or {}).items()
            if (v.get("entries") or []) or core.day_errands(v or {})]
    days.sort(reverse=True)
    return days[:limit]


def months_with_entries() -> list:
    seen: dict = {}
    for k, v in (STORE.data.get("days") or {}).items():
        if (v.get("entries") or []) or core.day_errands(v or {}):
            seen.setdefault(k[:7], []).append(k)
    return sorted(seen.items(), reverse=True)


def month_label(month: str) -> str:
    year, mon = (month.split("-") + ["0"])[:2]
    return f"{int(mon)}/{year}"


def entry_by_id(day: str, eid: str):
    for e in (STORE.data.get("days", {}).get(day) or {}).get("entries") or []:
        if e.get("id") == eid:
            return e
    return None


def days_edit_screen(scope=None, back=None) -> dict:
    return {"kind": "days_edit", "scope": scope or {"kind": "all"},
            "back": back or {"kind": "summary"}}


def day_edit_screen(day: str, back=None) -> dict:
    return {"kind": "day_edit", "day": day,
            "back": back or days_edit_screen()}


def entry_edit_screen(day: str, eid: str, back=None) -> dict:
    return {"kind": "entry_edit", "day": day, "entry_id": eid,
            "back": back or day_edit_screen(day)}


def day_edit_text(day: str) -> str:
    d = dt.date.fromisoformat(day)
    entries = (STORE.data.get("days", {}).get(day) or {}).get("entries") or []
    if not entries:
        return f"مفيش بنود في يوم {core.fmt_day(d)}."
    lines = [f"✏️ بنود يوم {core.fmt_day(d)}:", ""]
    lines += [core.entry_line(e) for e in entries]
    lines += ["", "اختار البند اللي تحب تعدله أو تمسحه."]
    return "\n".join(lines)


def entry_edit_text(day: str, eid: str) -> str:
    e = entry_by_id(day, eid)
    if e is None:
        return "البند ده مش موجود."
    return (f"البند: {core.entry_line(e).lstrip('• ').strip()}\n"
            f"يوم {core.fmt_day(dt.date.fromisoformat(day))}.\n"
            "تحب تعمل فيه إيه؟")


def month_delete_counts(month: str):
    days = n_entries = n_errands = 0
    for key, info in (STORE.data.get("days") or {}).items():
        if not key.startswith(month):
            continue
        info = info or {}
        e_count = len(info.get("entries") or [])
        r_count = len(core.day_errands(info))
        if e_count or r_count:
            days += 1
            n_entries += e_count
            n_errands += r_count
    return days, n_entries, n_errands


def month_delete_question(month: str) -> str:
    days, n_entries, n_errands = month_delete_counts(month)
    if not days:
        return f"مفيش بيانات في شهر {month_label(month)}."
    parts = [count_words(days, "يوم واحد", "يومين", "أيام", "يوم")]
    if n_entries:
        parts.append(items_words(n_entries))
    if n_errands:
        parts.append(errands_words(n_errands))
    return (f"هتحذف كل بيانات شهر {month_label(month)}: " + "، و".join(parts) + ".\n"
            "الحذف نهائي ومش هينفع أرجّعه. تأكد؟")


def errand_delete_question(day: str) -> str:
    info = core.get_day(STORE.data, day)
    eid = cur_errand(day)
    name = core.errand_name_of(info, eid)
    mine = [e for e in (info.get("entries") or []) if core.entry_errand(e, info) == eid]
    return f"هتحذف مأمورية «{name}» ومعاها {items_words(len(mine))}. تأكد؟"


def entry_delete_question(day: str, eid: str = "") -> str:
    entries = (STORE.data.get("days", {}).get(day) or {}).get("entries") or []
    d = dt.date.fromisoformat(day)
    target = entry_by_id(day, eid) if eid else (entries[-1] if entries else None)
    if target is None:
        return "مفيش بنود في اليوم ده."
    line = core.entry_line(target).lstrip("• ").strip()
    return f"هتحذف البند ده: {line}\nمن يوم {core.fmt_day(d)}. تأكد؟"


def entry_delete_markup(day: str, eid: str = "") -> InlineKeyboardMarkup:
    tail = f":{eid}" if eid else ""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("لأ بلاش", callback_data=f"act:delc:{day}{tail}")],
        [InlineKeyboardButton("أيوه احذف", callback_data=f"act:dely:{day}{tail}")],
        [InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")],
    ])


def day_delete_markup(day: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("لأ بلاش", callback_data=f"dydc:{day}")],
        [InlineKeyboardButton("أيوه احذف", callback_data=f"dydx:{day}")],
        [InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")],
    ])


def errand_name(day: str) -> str:
    return core.errand_name_of(STORE.data.get("days", {}).get(day) or {}, cur_errand(day))


async def ask_errand_name(msg, uid: int, day: str, new: bool = False) -> None:
    """بيسأل اسم المأمورية: أول واحدة في اليوم، أو واحدة جديدة من زرار الإضافة."""
    st = state_of(STORE.data, uid)
    info = STORE.data.get("days", {}).get(day) or {}
    errands = core.day_errands(info)
    cur = st.get("current") or {}
    if (cur.get("kind") != "nature" or cur.get("day") != day):
        set_screen(uid, {"kind": "nature", "day": day, "key": "work", "path": []})
    st["pending"] = {"kind": "errand_name", "day": day}
    mark_inner(uid)
    await STORE.save()
    head = "اسم المأمورية الجديدة إيه؟" if new else "ما اسم المأمورية أو مكانها؟"
    if errands:
        head += "\nمأموريات النهاردة: " + "، ".join(e["name"] for e in errands)
    await msg.reply_text(head)


async def open_errand(msg, uid: int, day: str) -> None:
    """بتفتح المأمورية الحالية، ولو مفيش مأمورية بتسأل اسمها."""
    st = state_of(STORE.data, uid)
    info = STORE.data.get("days", {}).get(day) or {}
    errands = core.day_errands(info)
    if not errands:
        await ask_errand_name(msg, uid, day)
        return
    eid = cur_errand(day)
    info["current_errand"] = eid
    set_screen(uid, {"kind": "nature", "day": day, "key": "work", "path": ["errand"]})
    st["last_item"] = {"kind": "errand_name", "day": day, "errand": eid}
    await STORE.save()
    name = core.errand_name_of(info, eid)
    head = f"المأمورية: {name}"
    if len(errands) > 1:
        head += f"\nعندك {len(errands)} مأموريات النهاردة — اللي انت جواها: {name}"
    await msg.reply_text(head + "\nاختر البند، أو زوّد مأمورية من «➕ إضافة مأمورية».",
                         reply_markup=errand_markup(day))


ASK = {
    "lateness": "كم دقيقة تأخير؟",
    "permission": "كم دقيقة إذن؟",
    "overtime": "كم ساعة عمل إضافي؟",
    "absence": "كم يوم غياب؟",
    "dayoff": "كم يوم عمل في الإجازة؟",
}


ACTION_OK = "تأكيد"
ACTION_EDIT = "تعديل"
ACTION_DEL = "🗑 حذف البند"
ACTION_BACK = "↩️ رجوع للقائمة السابقة"
ACTION_HOME = "🏠 القائمة الرئيسية"
ACTION_TYPE = "تغيير نوع اليوم"
BTN_RECEIVED = "✅ مستلم"
BTN_PENDING = "⏳ معلّق"
BTN_BONUS_PENDING = "📥 تأكيد البونص المعلّق"


def action_rows(day: str):
    """صف الإجراءات بعد أي تسجيل: تأكيد / تعديل / حذف ثم الرجوع بالاتنين."""
    return [
        [InlineKeyboardButton(ACTION_OK, callback_data=f"act:ok:{day}"),
         InlineKeyboardButton(ACTION_EDIT, callback_data=f"act:edit:{day}"),
         InlineKeyboardButton(ACTION_DEL, callback_data=f"act:del:{day}")],
        [InlineKeyboardButton(ACTION_BACK, callback_data=f"bk:{day}"),
         InlineKeyboardButton(ACTION_HOME, callback_data=f"act:home:{day}")],
    ]


NAV_MAX = 25


def main_inline() -> InlineKeyboardMarkup:
    """القائمة الرئيسية كأزرار جوه الشات."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("سجل", callback_data="main:log"),
         InlineKeyboardButton(BTN_EXPENSE, callback_data="main:expense"),
         InlineKeyboardButton("اختر يوم", callback_data="main:pick")],
        [InlineKeyboardButton("ملخص", callback_data="main:summary")],
        [InlineKeyboardButton("الإعدادات", callback_data="main:settings"),
         InlineKeyboardButton("قانون العمل", callback_data="main:law")],
    ])


def screen_markup(screen) -> InlineKeyboardMarkup:
    kind = (screen or {}).get("kind")
    day = (screen or {}).get("day") or core.today_cairo().isoformat()
    if kind == "day_types":
        return nature_keyboard(day)
    if kind == "errand_total":
        return InlineKeyboardMarkup(errand_rows(day))
    if kind == "day_delete":
        return day_delete_markup(day)
    if kind == "entry_delete":
        return entry_delete_markup(day, (screen or {}).get("entry_id") or "")
    if kind == "errand_delete":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("لأ بلاش", callback_data=f"erxc:{day}")],
            [InlineKeyboardButton("أيوه احذف", callback_data=f"erxd:{day}")],
            [InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")],
        ])
    if kind == "summary":
        return summary_keyboard()
    if kind == "settings":
        return settings_keyboard(STORE.data)
    if kind == "law":
        return law_keyboard()
    if kind == "pick":
        return day_keyboard(core.today_cairo())
    if kind == "bonus_pending":
        return bonus_pending_markup(screen)
    if kind == "bonus_confirm":
        return bonus_confirm_markup(screen.get("day") or day,
                                    screen.get("entry_id") or "")
    if kind == "summary_view":
        return summary_view_markup(screen.get("scope") or {})
    if kind == "period_delete":
        return period_delete_markup(day)
    if kind == "days_edit":
        rows = [[InlineKeyboardButton(
            f"{core.fmt_day(dt.date.fromisoformat(d))} — "
            f"{len((STORE.data.get('days', {}).get(d) or {}).get('entries') or [])} بند",
            callback_data=f"dae:{d}")] for d in scope_days(screen.get("scope"))]
        rows.append([InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")])
        return InlineKeyboardMarkup(rows)
    if kind == "day_edit":
        d = screen.get("day") or day
        entries = (STORE.data.get("days", {}).get(d) or {}).get("entries") or []
        rows = [[InlineKeyboardButton(core.entry_line(e).lstrip("• ").strip(),
                                      callback_data=f"dae:{d}:{e.get('id')}")] for e in entries]
        rows.append([InlineKeyboardButton("🗑 حذف بيانات اليوم", callback_data=f"dyd:{d}:e")])
        rows.append([InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")])
        return InlineKeyboardMarkup(rows)
    if kind == "entry_edit":
        d, eid = screen.get("day") or day, screen.get("entry_id") or ""
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✏️ تعديل القيمة", callback_data=f"dee:{d}:{eid}")],
            [InlineKeyboardButton("🗑 حذف البند", callback_data=f"ded:{d}:{eid}")],
            [InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")],
        ])
    if kind == "months_delete":
        rows = [[InlineKeyboardButton(f"{month_label(m)} — {len(ds)} يوم", callback_data=f"mnd:{m}")]
                for m, ds in months_with_entries()]
        rows.append([InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")])
        return InlineKeyboardMarkup(rows)
    if kind == "month_delete":
        m = screen.get("month") or ""
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("لأ بلاش", callback_data=f"mndc:{m}")],
            [InlineKeyboardButton("أيوه احذف", callback_data=f"mndx:{m}")],
            [InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")],
        ])
    if kind == "nature":
        if (screen.get("path") or []) == ["errand"]:
            return errand_markup(day)
        return nature_submenu(day, screen.get("key"), screen.get("path") or [])
    if kind == "entry":
        return InlineKeyboardMarkup(action_rows(day))
    return main_inline()


def scope_pending(scope) -> list:
    """كل البونص المعلّق في نطاق الملخص (يوم/أسبوع/شهر)، باليوم اللي اتسجل فيه."""
    scope = scope or {}
    out = []
    for d in scope_days(scope):
        for e in core.pending_bonus_entries(STORE.data, d):
            out.append((d, e))
    return out


def bonus_pending_text(screen) -> str:
    items = pending_items(screen)
    head = "⏳ بونص معلّق"
    day = (screen or {}).get("day")
    if day and not (screen or {}).get("scope"):
        head += f" — {core.fmt_day(dt.date.fromisoformat(day))}"
    if not items:
        return (head + "\n\nمفيش بونص معلّق دلوقتي — كل البونص اللي مسجل مستلم.\n"
                "أي بونص تجيبه وتختار «⏳ معلّق» هيظهر هنا لحد ما تأكد استلامه.")
    single = bool(day) and not (screen or {}).get("scope")
    lines = [head, ""]
    for d, e in items:
        if single:
            lines.append(f"• {core.money(e.get('value'))} ج")
        else:
            lines.append(f"• {core.money(e.get('value'))} ج — "
                         f"{core.fmt_day(dt.date.fromisoformat(d))}")
    lines.append("")
    lines.append("اختار اللي استلمته:")
    return "\n".join(lines)


def pending_items(screen) -> list:
    scope = (screen or {}).get("scope")
    if scope:
        return scope_pending(scope)
    day = (screen or {}).get("day") or core.today_cairo().isoformat()
    return [(day, e) for e in core.pending_bonus_entries(STORE.data, day)]


def bonus_pending_markup(screen) -> InlineKeyboardMarkup:
    day = (screen or {}).get("day") or core.today_cairo().isoformat()
    rows = []
    for d, e in pending_items(screen):
        rows.append([InlineKeyboardButton(
            f"بونص {core.money(e.get('value'))} ج — {core.fmt_day(dt.date.fromisoformat(d))}",
            callback_data=f"pc:{d}:{e['id']}")])
    if not rows:
        rows.append([InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")])
        return InlineKeyboardMarkup(rows)
    rows.append([InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")])
    return InlineKeyboardMarkup(rows)


def bonus_confirm_text(day: str, entry_id: str) -> str:
    info = STORE.data.get("days", {}).get(day) or {}
    e = next((x for x in (info.get("entries") or []) if x.get("id") == entry_id), None)
    if e is None:
        return "البونص ده مش موجود خلاص."
    return (f"استلمت بونص {core.money(e.get('value'))} ج "
            f"من يوم {core.fmt_day(dt.date.fromisoformat(day))}؟\n\n"
            "هيتحول من معلّق لمستلم، ويدخل الدخل في حساب اليوم ده.")


def bonus_confirm_markup(day: str, entry_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ أيوه استلمته", callback_data=f"py:{day}:{entry_id}")],
        [InlineKeyboardButton("لأ بلاش", callback_data=f"pn:{day}:{entry_id}")],
        [InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")],
    ])


def _ride_line(e) -> str:
    note = (e.get("note") or "").strip()
    for pre in ("مواصلات اليوم — ", "مواصلات اليوم", "مواصلات"):
        if note.startswith(pre):
            note = note[len(pre):].strip()
            break
    note = note.strip(" —-")
    v = core.money(e.get("value"))
    return f"• {v} ج" + (f" — {note}" if note else "")


def day_items_text(day: str) -> str:
    """شاشة اليوم: كل اللي اتسجل فيه، بند بند، من غير ما يفتح شاشة تانية."""
    info = STORE.data.get("days", {}).get(day) or {}
    entries = info.get("entries") or []
    d = dt.date.fromisoformat(day)
    head = f"📅 {core.fmt_day(d)}"
    nat = core.nature_label(STORE.data, day)
    if nat:
        head += f" — {nat}"
    lines = [head, ""]
    if not entries and not core.day_errands(info):
        lines += ["مفيش حاجة متسجلة اليوم ده.", "", "ما البنود؟"]
        return "\n".join(lines)

    rides = [e for e in entries
             if e.get("type") == core.EXPENSE and (e.get("cat") or "") == "work"]
    out_r = [e for e in rides if e.get("dir") == "out"]
    back_r = [e for e in rides if e.get("dir") == "back"]
    plain_r = [e for e in rides if not e.get("dir")]
    if out_r:
        lines.append(f"مواصلات — رايح ({core.money(sum(float(e.get('value') or 0) for e in out_r))} ج):")
        lines += [_ride_line(e) for e in out_r]
        lines.append("")
    if back_r:
        lines.append(f"مواصلات — مروح ({core.money(sum(float(e.get('value') or 0) for e in back_r))} ج):")
        lines += [_ride_line(e) for e in back_r]
        lines.append("")
    if plain_r:
        lines.append(f"مواصلات اليوم ({core.money(sum(float(e.get('value') or 0) for e in plain_r))} ج):")
        lines += [_ride_line(e) for e in plain_r]
        lines.append("")

    for er in core.day_errands(info):
        items = [e for e in entries if core.entry_errand(e, info) == er["id"]]
        lines.append(f"مأمورية {er['name']}:")
        if items:
            lines += [errand_item_line(e) for e in items]
        else:
            lines.append("• مفيش بنود لسه")
        lines.append("")

    other_exp = [e for e in entries
                 if e.get("type") == core.EXPENSE
                 and (e.get("cat") or "") not in ("work", "errand")]
    if other_exp:
        lines.append("مصروف تاني:")
        lines += [core.entry_line(e) for e in other_exp]
        lines.append("")

    others = [e for e in entries
              if e.get("type") not in (core.EXPENSE, core.ADVANCE, core.CUSTODY)]
    if others:
        lines.append("دخل وحاجات تانية:")
        lines += [core.entry_line(e) for e in others]
        lines.append("")

    t = core.day_totals(STORE.data, day)
    out_total = t[core.EXPENSE]
    inn = t[core.INCOME] + t[core.BONUS]
    lines.append(f"خرج كله: {core.money(out_total)} ج")
    lines.append(f"دخل كله: {core.money(inn)} ج")
    diff = inn - out_total
    lines.append(f"الفرق: {'زيادة' if diff >= 0 else 'ناقص'} {core.money(abs(diff))} ج")
    if t[core.ADVANCE]:
        lines.append(f"سلفة: {core.money(t[core.ADVANCE])} ج (مش مصروف ولا دخل)")
    if t[core.CUSTODY]:
        lines.append(f"عهدة: {core.money(t[core.CUSTODY])} ج (مش مصروف ولا دخل)")
    if t.get("pending_bonus"):
        lines.append(f"⏳ بونص معلّق: {core.money(t['pending_bonus'])} ج ({t['pending_n']}) — مش داخل الدخل")
    lines += ["", "ما البنود؟"]
    return "\n".join(lines)


def screen_text(screen) -> str:
    kind = (screen or {}).get("kind")
    day = (screen or {}).get("day") or core.today_cairo().isoformat()
    if kind == "entry":
        return "اختر: تأكيد، تعديل، حذف، أو رجوع."
    if kind == "errand_total":
        return errand_total_answer(STORE.data, day, cur_errand(day))
    if kind == "day_delete":
        return day_delete_question(day)
    if kind == "entry_delete":
        return entry_delete_question(day, (screen or {}).get("entry_id") or "")
    if kind == "errand_delete":
        return errand_delete_question(day)
    if kind == "summary":
        return "أي ملخص تريد؟"
    if kind == "settings":
        return "الإعدادات — اختر ما تريد تغييره:"
    if kind == "law":
        return "قانون العمل — اختر البند:"
    if kind == "pick":
        return "اختر اليوم:"
    if kind == "summary_view":
        return scope_summary_text(screen.get("scope") or {})
    if kind == "period_delete":
        return period_delete_question(screen.get("scope") or {})
    if kind == "days_edit":
        scope = screen.get("scope") or {}
        if scope.get("kind") in ("week", "month", "pay"):
            return f"أيام {scope.get('title')} — اختار اليوم اللي تحب تعدّل فيه:"
        return "اختر اليوم اللي تحب تعدّل فيه:"
    if kind == "day_edit":
        return day_edit_text(screen.get("day") or day)
    if kind == "entry_edit":
        return entry_edit_text(screen.get("day") or day, screen.get("entry_id") or "")
    if kind == "months_delete":
        return "اختر الشهر اللي تحب تحذف بياناته:"
    if kind == "month_delete":
        return month_delete_question(screen.get("month") or "")
    if kind == "day_types":
        return f"ما نوع يوم {core.fmt_day(dt.date.fromisoformat(day))}؟"
    if kind == "bonus_pending":
        return bonus_pending_text(screen)
    if kind == "bonus_confirm":
        return bonus_confirm_text(screen.get("day") or day,
                                  screen.get("entry_id") or "")
    if kind == "nature":
        key = screen.get("key")
        path = screen.get("path") or []
        if not path:
            # شاشة اليوم: بنود اليوم نفسها، مش أزرار لوحدها
            return day_items_text(day)
        node, _ = find_button(key, path) if path else (None, None)
        label = (node or NATURES.get(key) or {}).get("label", "")
        return f"{label} — ما البنود؟"
    return "القائمة الرئيسية."


NATURE_ALIASES = {
    "في الشغل": "work", "الشغل": "work", "شغل": "work", "يوم عمل": "work", "عمل": "work",
    "work": "work",
    "ماموريه": "errand", "مأمورية": "errand", "errand": "errand",
    "اجازه": "leave", "إجازة": "leave", "اجازه عمل": "leave", "إجازة عمل": "leave", "leave": "leave",
    "غياب": "absent", "غايب": "absent", "absent": "absent",
    "في المنزل": "home", "المنزل": "home", "البيت": "home", "في البيت": "home", "home": "home",
}


def nature_key_of(info) -> str:
    """يرجع مفتاح النوع من القيمة المخزنة، مهما كانت صيغتها."""
    raw = (info or {}).get("nature")
    if not raw:
        return ""
    if raw in NATURES:
        return raw
    for probe in (raw, core.norm(raw)):
        key = NATURE_ALIASES.get(probe.strip())
        if key:
            return key
    return ""


def day_screen(day: str):
    """أزرار اليوم حسب نوعه المخزن. لو مفيش نوع، منيو العمل الافتراضي."""
    key = nature_key_of(STORE.data.get("days", {}).get(day) or {}) or "work"
    if key in NATURES and NATURES[key].get("subs"):
        return {"kind": "nature", "day": day, "key": key, "path": []}
    return {"kind": "nature", "day": day, "key": "work", "path": []}


def hist_of(uid: int):
    st = state_of(STORE.data, uid)
    return st.setdefault("hist", [])


def reset_nav(uid: int) -> None:
    """أي دخول من القائمة الرئيسية بيبدأ مسار جديد من الرئيسية."""
    hist_of(uid)[:] = [{"kind": "main"}]


def push_screen(uid: int, screen) -> None:
    """كل شاشة بتتسجل وقت رسمها بالظبط — مفيش استثناء ولا حالة خاصة."""
    hist = hist_of(uid)
    if (screen or {}).get("kind") == "main":
        hist[:] = [{"kind": "main"}]
        return
    if not hist and (screen or {}).get("kind") != "main":
        hist.append({"kind": "main"})
    if not hist or hist[-1] != screen:
        hist.append(screen)
        del hist[:-NAV_MAX]


BACK_SKIP: tuple = ()


async def go_back(msg, uid: int, day: str = None) -> None:
    """الرجوع الوحيد في البوت: الشاشة اللي كانت ظاهرة قبلي بالظبط.

    كل شاشة بتتسجل في مسار وقت ما بتتعرض، فالرجوع بيمسح اللي هو فيها
    ويرسم اللي قبلها من المسار نفسه. مفيش حالة خاصة لأي شاشة:
    سجل → نوع اليوم → أزرار اليوم، والرجوع بيمشي نفس الطريق بالعكس.
    """
    st = state_of(STORE.data, uid)
    had_prompt = st.pop("pending", None) is not None
    hist = hist_of(uid)
    if (had_prompt or (st.get("where") or "menu") == "inner") and hist:
        # سؤال مفتوح فوق شاشة: الرجوع يقفل السؤال ويرجّع نفس الشاشة
        target = next((h for h in reversed(hist)
                       if (h or {}).get("kind") not in BACK_SKIP), None)
        await render_screen(msg, uid, target or {"kind": "main"}, append=False)
        return
    while hist:
        hist.pop()
        if not hist:
            break
        if (hist[-1] or {}).get("kind") in BACK_SKIP:
            continue
        await render_screen(msg, uid, hist[-1], append=False)
        return
    await render_screen(msg, uid, {"kind": "main"}, append=False)


async def render_screen(msg, uid: int, screen, text=None, append=True) -> None:
    if (screen or {}).get("kind") == "summary":
        reset_nav(uid)
    st = state_of(STORE.data, uid)
    st["where"] = "inner" if (screen or {}).get("kind") == "entry" else "menu"
    if (screen or {}).get("kind") != "entry":
        st["current"] = screen
    if append:
        push_screen(uid, screen)
    await STORE.save()
    await msg.reply_text(text or screen_text(screen), reply_markup=screen_markup(screen))


def set_screen(uid: int, screen: dict) -> None:
    """بنسجل الشاشة المعروضة دلوقتي، وبنحطها في مسار الرجوع.

    الرجوع مش بيتحسب بالشاشة دي، بيتحسب باللي كان قبلها في المسار.
    """
    st = state_of(STORE.data, uid)
    st["current"] = screen
    st["where"] = "inner" if (screen or {}).get("kind") == "entry" else "menu"
    push_screen(uid, screen)


def mark_inner(uid: int) -> None:
    """بنسجل إنه جوه اليوم، وإن القائمة اللي بتملك السؤال ده هي اللي معروضة."""
    st = state_of(STORE.data, uid)
    st["where"] = "inner"
    cur = st.get("current") or {}
    st["owner"] = cur if cur.get("kind") == "nature" else {}


def saved_markup(day: str, uid: int = None) -> InlineKeyboardMarkup:
    """بعد أي حفظ: صف الإجراءات الأول، وتحتهم أزرار القائمة اللي هو جواها."""
    uid = uid or OWNER_ID
    mark_inner(uid)
    st = state_of(STORE.data, uid)
    rows = action_rows(day)
    rows += menu_rows_for(day, st.get("owner") or {})
    return InlineKeyboardMarkup(rows)


def day_entry_markup(day: str) -> InlineKeyboardMarkup:
    """أزرار اليوم نفسه. سؤال نوع اليوم مبيظهرش غير من «سجل»."""
    info = STORE.data.get("days", {}).get(day) or {}
    key = info.get("nature")
    if key in NATURES and NATURES[key]["subs"]:
        return nature_submenu(day, key)
    if key in NATURES:
        return InlineKeyboardMarkup(action_rows(day))
    return InlineKeyboardMarkup(action_rows(day))


def welcome_text(today=None) -> str:
    d = today or core.today_cairo()
    return (
        "أهلاً يا هيما 👋\n"
        "ده بوت مرتبك: كل يوم تسجل فيه اللي حصل، وأنا أجمعلك الحساب.\n"
        "\n"
        "اكتب عادي بالمصري، زي:\n"
        "• صرفت ٥٠ ع الغدا\n"
        "• اتأخرت ربع ساعة\n"
        "• اشتغلت أوفر تايم ساعتين\n"
        "• امبارح خدت إذن ساعة\n"
        "\n"
        "الأزرار اللي تحت: سجل / اختار يوم / ملخص / الإعدادات / قانون العمل"
    )


# ---------------------------------------------------------------------------
# المخزن: Upstash Redis (REST) + نسخة محلية مؤقتة
# ---------------------------------------------------------------------------
STARTED_AT = time.time()
STORE_UNAVAILABLE_REPLY = "مش قادر أوصل لسجل المرتب دلوقتي. مقدرتش أأكد الحفظ. جرّب تاني بعد شوية."


class StoreUnavailable(RuntimeError):
    pass


class Store:
    # Compare the exact version loaded from Redis at write time. Preserve the
    # prior snapshot on any day or entry drop, including a confirmed delete.
    CAS = """
local current = redis.call('GET', KEYS[1])
if not current then return 0 end
local version = redis.sha1hex(current)
if version == redis.sha1hex(ARGV[2]) then return 1 end
if version ~= ARGV[1] then return 0 end
if ARGV[3] == '1' then redis.call('SET', KEYS[2], current, 'NX') end
redis.call('SET', KEYS[1], ARGV[2])
return 1
"""

    def __init__(self):
        self.url = (os.getenv("UPSTASH_REDIS_REST_URL") or "").rstrip("/")
        self.token = os.getenv("UPSTASH_REDIS_REST_TOKEN") or ""
        self.key = os.getenv("LEDGER_KEY", "salary:ledger:v1")
        self.data = core.default_ledger()
        self.lock = asyncio.Lock()
        self.write_lock = threading.Lock()
        self.remote = bool(self.url and self.token)
        self.require_durable = self.remote  # main enables this even without credentials
        self.version = None
        self.size = (0, 0)

    @property
    def ready(self):
        return not self.require_durable or self.version is not None

    def _cmd(self, *parts):
        with httpx.Client(timeout=8) as client:
            resp = client.post(
                self.url,
                json=list(parts),
                headers={"Authorization": f"Bearer {self.token}"},
            )
            resp.raise_for_status()
            payload = resp.json()
        if not isinstance(payload, dict) or payload.get("error") or "result" not in payload:
            raise StoreUnavailable("Unexpected Redis reply")
        return payload["result"]

    @staticmethod
    def _measure(data):
        if not isinstance(data, dict) or not all(
            isinstance(data.get(k), dict) for k in ("days", "state", "settings")
        ):
            raise StoreUnavailable("Invalid ledger shape")
        count = 0
        for day, info in data["days"].items():
            try:
                if dt.date.fromisoformat(day).isoformat() != day:
                    raise ValueError
            except (TypeError, ValueError):
                raise StoreUnavailable("Invalid ledger date") from None
            if not isinstance(info, dict):
                raise StoreUnavailable("Invalid ledger day")
            entries = info.get("entries", [])
            if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
                raise StoreUnavailable("Invalid ledger entries")
            count += len(entries)
        return len(data["days"]), count

    def _merge_defaults(self):
        base = core.default_ledger()
        for k, v in base.items():
            self.data.setdefault(k, v)
        for k, v in base["settings"].items():
            self.data["settings"].setdefault(k, v)

    def _load(self):
        with self.write_lock:
            self.version = None
            if not self.remote:
                raise StoreUnavailable("Missing Redis configuration")
            try:
                raw = self._cmd("GET", self.key)
                if not isinstance(raw, str) or not raw:
                    raise StoreUnavailable("Redis ledger missing; refusing to start empty")
                data = json.loads(raw)
                size = self._measure(data)
            except Exception as exc:
                log.warning("ledger load refused (%s)", type(exc).__name__)
                raise StoreUnavailable("Could not load the durable ledger") from None
            self.data = data
            self._merge_defaults()
            self.size = size
            self.version = hashlib.sha1(raw.encode()).hexdigest()
            log.info("ledger loaded from store (%d days, %d entries)", *size)

    async def load(self):
        await asyncio.to_thread(self._load)

    def save_sync(self):
        if not self.require_durable:
            return False  # synthetic tests, never an on-disk fallback
        with self.write_lock:
            if not self.ready:
                raise StoreUnavailable("No verified Redis version to save against")
            try:
                size = self._measure(self.data)
                self._merge_defaults()
                blob = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                backup = f"{self.key}:before-shrink:{self.version}"
                shrink = any(new < old for new, old in zip(size, self.size))
                if self._cmd("EVAL", self.CAS, 2, self.key, backup, self.version, blob,
                             "1" if shrink else "0") != 1:
                    raise StoreUnavailable("Redis ledger changed; refusing stale save")
            except Exception as exc:
                self.version = None
                log.warning("ledger save refused (%s)", type(exc).__name__)
                raise StoreUnavailable("Could not save the durable ledger") from None
            self.version = hashlib.sha1(blob.encode()).hexdigest()
            self.size = size
            return True

    async def save(self):
        async with self.lock:
            return await asyncio.to_thread(self.save_sync)


STORE = Store()


# ---------------------------------------------------------------------------
# الحالة
# ---------------------------------------------------------------------------
def state_of(ledger, uid: int) -> dict:
    st = ledger.setdefault("state", {}).setdefault(str(uid), {})
    if not st.get("selected_day"):
        st["selected_day"] = core.today_cairo().isoformat()
    return st


def selected_day(ledger, uid: int) -> dt.date:
    raw = state_of(ledger, uid).get("selected_day")
    try:
        return dt.date.fromisoformat(raw)
    except (TypeError, ValueError):
        return core.today_cairo()


def owner_only(update: Update) -> bool:
    """مين مسموح له: رقم هيما بس. مفيش أي حد بيتقبل تلقائي."""
    user = update.effective_user
    if not user:
        return False
    uid = user.id
    allowed = {OWNER_ID}
    claimed = STORE.data.get("owner_id")
    if claimed:
        try:
            allowed.add(int(claimed))
        except (TypeError, ValueError):
            pass
    if uid in allowed:
        log.info("update from owner id=%s", uid)
        return True
    log.warning("rejected update from id=%s name=%s", uid, user.full_name)
    return False


async def deny(update: Update) -> None:
    msg = update.effective_message
    if msg:
        await msg.reply_text("البوت ده خاص.")


# ---------------------------------------------------------------------------
# لوحات المفاتيح
# ---------------------------------------------------------------------------
def day_keyboard(today: dt.date) -> InlineKeyboardMarkup:
    days = [today - dt.timedelta(days=i) for i in range(14, -1, -1)]
    days.reverse()  # الأحدث الأول
    rows, row = [], []
    for d in days:
        row.append(InlineKeyboardButton(f"{core.day_name(d)} {d.day}/{d.month}",
                                        callback_data=f"d:{d.isoformat()}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def summary_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("اليوم المختار", callback_data="sm:day"),
         InlineKeyboardButton("الأسبوع", callback_data="sm:week")],
        [InlineKeyboardButton("الشهر", callback_data="sm:month"),
         InlineKeyboardButton("حساب المرتب", callback_data="sm:pay")],
        [InlineKeyboardButton("📄 PDF للشهر", callback_data="sm:pdf")],
    ])


def settings_keyboard(ledger) -> InlineKeyboardMarkup:
    s = ledger.get("settings", {})
    rows = [[InlineKeyboardButton(
        f"🕘 بداية العمل: {s.get('shift_start') or 'مش متحددة'}",
        callback_data="st:set:shift_start")]]
    rows.append([InlineKeyboardButton(f"⏰ بداية الأوفر تايم: {s.get('overtime_start', '17:30')}",
                                      callback_data="st:set:overtime_start")])
    for key, label in core.MONEY_SETTINGS:
        val = s.get(key)
        shown = "مش متحدد" if val in (None, "") else f"{core.money(val)}"
        rows.append([InlineKeyboardButton(f"{label}: {shown}", callback_data=f"st:set:{key}")])
    rows.append([InlineKeyboardButton("💼 حساب الشهر", callback_data="sm:pay")])
    return InlineKeyboardMarkup(rows)


def clarify_keyboard(day: str = None) -> InlineKeyboardMarkup:
    """«الرقم ده إيه؟» — ومعاه بنود اليوم نفسه عشان يختار على طول."""
    rows = []
    info = STORE.data.get("days", {}).get(day or "") or {}
    errands = core.day_errands(info)
    if errands:
        eid = cur_errand(day)
        rows.append([InlineKeyboardButton(
            f"مصروف المأمورية: {core.errand_name_of(info, eid)}",
            callback_data="ct:errand")])
    rows.append([InlineKeyboardButton("مواصلات", callback_data="ct:transport"),
                 InlineKeyboardButton("مصروف البيت", callback_data="ct:home")])
    rows.append([InlineKeyboardButton("صرف", callback_data="ct:expense"),
                 InlineKeyboardButton("دخل", callback_data="ct:income")])
    rows.append([InlineKeyboardButton("بونص", callback_data="ct:bonus"),
                 InlineKeyboardButton("خصم", callback_data="ct:deduction")])
    rows.append([InlineKeyboardButton("بلاش", callback_data="ct:skip")])
    return InlineKeyboardMarkup(rows)


# ---------------------------------------------------------------------------
# الردود
# ---------------------------------------------------------------------------
def entries_saved_text(day: dt.date, entries) -> str:
    lines = [f"✅ اتسجل على {core.fmt_day(day)}"]
    for e in entries:
        lines.append(core.entry_line(e))
    return "\n".join(lines)


async def ask_next_question(chat, uid: int) -> None:
    st = state_of(STORE.data, uid)
    pending = st.get("pending") or {}
    items = pending.get("items") or []
    if not items:
        st.pop("pending", None)
        return
    item = items[0]
    if item.get("reason") == "type":
        await chat.send_message(
            f"❓ الـ {core.money(item.get('amount'))} ج دول إيه؟",
            reply_markup=clarify_keyboard(item.get("day")),
        )
    elif item.get("reason") == "amount":
        label = core.LABELS.get(item.get("type"), "المبلغ")
        await chat.send_message(f"❓ {label} قد إيه؟ اكتب الرقم بس.")


LAW_URL = "https://www.labour.gov.eg/media/0iedik3q/%D8%A7%D9%84%D9%82%D8%A7%D9%86%D9%88%D9%86-%D8%B1%D9%82%D9%85-14-%D9%84%D8%B3%D9%86%D8%A9-2025-%D8%A8%D8%A5%D8%B5%D8%AF%D8%A7%D8%B1-%D9%82%D8%A7%D9%86%D9%88%D9%86-%D8%A7%D9%84%D8%B9%D9%85%D9%84.pdf"
LAW_NAME = "قانون العمل رقم 14 لسنة 2025 (نافذ من 1 سبتمبر 2025)"

LAW = {
    "daylength": {
        "title": "طول يوم العمل",
        "article": "119",
        "quote": "يجب تنظيم ساعات العمل وفترات الراحة، بحيث لا تجاوز الفترة بين بداية ساعات العمل ونهايتها أكثر من عشر ساعات في اليوم الواحد، وتحسب فترة الراحة من ساعات التواجد، إذا كان العامل أثناءها في مكان العمل.",
        "words": ["طول اليوم", "طول يوم العمل", "أقصى طول", "عشر ساعات",
                  "يوم العمل كام ساعة", "الفترة بين بداية الشغل ونهايته"],
    },
    "hours": {
        "title": "ساعات العمل",
        "article": "117",
        "quote": "لا يجوز تشغيل العامل تشغيلاً فعلياً أكثر من ثماني ساعات في اليوم، أو ثمانٍ وأربعين ساعة في الأسبوع، ولا تدخل فيها الفترات المخصصة لتناول الطعام والراحة.",
        "words": ["ساعات العمل", "كام ساعة", "شغل كام ساعة", "ثمانية ساعات", "8 ساعات",
                  "ساعات الشغل", "مدة العمل", "مده العمل", "قد ايه ساعات"],
    },
    "overtime": {
        "title": "الأوفر تايم (التشغيل الإضافي)",
        "article": "121",
        "quote": "يستحق العامل بالإضافة إلى أجره عن ساعات العمل الأصلية أجراً عن ساعات التشغيل الإضافية حسبما يتم الاتفاق عليه في عقد العمل الفردي أو الجماعي، بحيث لا يقل عن الأجر الذي يستحقه العامل مضافاً إليه (35%) عن ساعة العمل النهارية، و(70%) عن ساعة العمل الليلية تحسب على أساس أجر ساعة عمله الأصلية.",
        "words": ["اوفر تايم", "أوفر تايم", "اضافي", "إضافي", "ساعات اضافية",
                  "زيادة ساعات", "زيادة", "زياده", "ساعات زيادة", "بعد الشغل",
                  "بعد مواعيد الشغل", "شغل زيادة", "اشتغلت زيادة", "بعد الدوام"],
    },
    "rest": {
        "title": "الراحة الأسبوعية",
        "article": "120",
        "quote": "يجب تنظيم العمل بالمنشأة بحيث يحصل كل عامل على راحة أسبوعية لا تقل عن أربع وعشرين ساعة كاملة بعد ستة أيام عمل متصلة على الأكثر، وفي جميع الأحوال تكون الراحة الأسبوعية مدفوعة الأجر.",
        "words": ["الراحة الأسبوعية", "اجازة اسبوعية", "إجازة أسبوعية", "يوم الراحة",
                  "اجازة الاسبوع", "راحتي", "يوم الجمعة", "الأسبوعية"],
    },
    "breaks": {
        "title": "فترات الراحة",
        "article": "118",
        "quote": "يجب أن تتخلل ساعات العمل فترة أو أكثر لتناول الطعام والراحة، ولا تقل في مجموعها عن ساعة ويراعى في تحديد هذه الفترة ألا يعمل العامل أكثر من خمس ساعات متصلة.",
        "words": ["راحة", "فترات الراحة", "فترة راحة", "وقت الراحة", "استراحة",
                  "ساعة راحة", "بريك"],
    },
    "leave": {
        "title": "الأجازة السنوية",
        "article": "124",
        "quote": "يستحق العامل أجازة سنوية بأجر، لا يدخل في حسابها أيام عطلات الأعياد والمناسبات الرسمية والراحة الأسبوعية، وذلك على الوجه الآتي: خمسة عشر يوماً في السنة الأولى، واحد وعشرون يوماً اعتباراً من السنة الثانية، ثلاثون يوماً لمن أمضى عشر سنوات كاملة.",
        "words": ["اجازة سنوية", "إجازة سنوية", "رصيد الاجازات", "أجازاتي",
                  "اخد اجازة", "أخد أجازة", "ايام اجازة", "أيام أجازة", "اجازتي",
                  "استحق اجازة", "كام يوم اجازة"],
    },
    "penalties": {
        "title": "الجزاءات والخصومات",
        "article": "139",
        "quote": "الجزاءات التأديبية التي يجوز توقيعها على العامل وفقاً للوائح تنظيم العمل والجزاءات في المنشأة هي: الإنذار الكتابي، الخصم من الأجر الأساسي، تأجيل موعد استحقاق العلاوة السنوية لمدة لا تجاوز ثلاثة أشهر، الحرمان من جزء من العلاوة السنوية بما لا يجاوز نصفها، تأجيل الترقية لمدة لا تزيد على سنة، خفض الأجر الأساسي بمقدار علاوة على الأكثر، الخفض إلى وظيفة في الدرجة الأدنى مباشرة دون تخفيض الأجر، الفصل من الخدمة وفقاً لأحكام هذا القانون.",
        "words": ["جزاء", "جزاءات", "خصم", "عقاب", "انذار", "إنذار", "خصموا"],
    },
    "minwage": {
        "title": "الحد الأدنى لأجور القطاع الخاص",
        "article": "",
        "quote": "",
        "words": ["الحد الادنى", "الحد الأدنى", "حد الادنى", "اقل اجر", "أقل أجر",
                  "الحد الادنى للاجور", "الحد الأدنى للأجور", "minimum wage"],
    },
    "minhour": {
        "title": "الحد الأدنى لأجر الساعة",
        "article": "",
        "quote": "",
        "words": ["اجر الساعة", "أجر الساعة", "الحد الادنى للساعة", "الحد الأدنى للساعة",
                  "بالساعة", "ساعة عمل", "العمل المؤقت", "part time", "بارت تايم"],
    },
    "periodic": {
        "title": "العلاوة الدورية السنوية",
        "article": "",
        "quote": "",
        "words": ["العلاوة الدورية", "العلاوة السنوية", "علاوة دورية", "علاوة سنوية",
                  "الزيادة السنوية", "العلاوة"],
    },
    "penalty_rules": {
        "title": "قواعد توقيع الجزاء",
        "article": "140 و141",
        "quote": "لا يجوز لصاحب العمل توقيع أكثر من جزاء عن المخالفة الواحدة، كما لا يجوز له الجمع بين اقتطاع جزء من أجر العامل وبين أي جزاء مالي إذا زاد ما يجب اقتطاعه على أجر خمسة أيام في الشهر الواحد. ولا يجوز توقيع جزاء على العامل إلا بعد إبلاغه كتابة بما نسب إليه وسماع أقواله وتحقيق دفاعه.",
        "words": ["اكتر من جزاء", "أكثر من جزاء", "خصم كبير", "تحقيق", "ابلاغ",
                  "اكتر من خصم", "أكتر من خصم"],
    },
}

VERSION_LINE = "📅 النسخة: النص المنشور في الجريدة الرسمية 3 مايو 2025، نافذ من 1 سبتمبر 2025."
CAVEAT = ("⚠️ لسه مش متأكد من أي تعديل على المواد بعد كده، ولا من اللائحة التنفيذية "
          "(صدرت قرارات وزارية تنفيذية في 2025 و2026). راجع المصدر قبل ما تعتمد على رقم.")
FACTS = {
    "minwage": {
        "title": "الحد الأدنى لأجور القطاع الخاص",
        "unit": "جنيه في الشهر",
        "checked_on": "2026-12-31",
        "source": "http://www.alamiria.com/Sec/TashTxt?id=eg8hq%2FEkIRg%3D",
        "source_note": "نص قرار 104 لسنة 2026 على موقع المطابع الأميرية (الوقائع المصرية، العدد 290، 27 ديسمبر 2026)",
        "values": [
            {"value": 7000, "effective_from": "2025-03-01",
             "note": "قرار المجلس القومي للأجور 9 فبراير 2025، وكتاب دوري وزارة العمل 2/2025",
             "source": "https://www.sis.gov.eg/Story/297809/"},
            {"value": 8500, "effective_from": "2027-01-01",
             "note": "قرار وزير التخطيط والتنمية الاقتصادية رقم 104 لسنة 2026، الوقائع المصرية العدد 290 في 27 ديسمبر 2026، بعد قرار المجلس القومي للأجور في 15 نوفمبر 2026",
             "source": "http://www.alamiria.com/Sec/TashTxt?id=eg8hq%2FEkIRg%3D"},
        ],
        "caveat": ("عضو المجلس القومي للأجور علاء السقطي قال إن الـ8500 بتشمل "
                   "الانتقالات والوجبات. ده كلام عضو في المجلس، مش نص القرار نفسه، "
                   "فاعتبره ملاحظة مش جزء من الرقم."),
    },
    "minhour": {
        "title": "الحد الأدنى لأجر الساعة (العمل المؤقت والجزئي)",
        "unit": "جنيه في الساعة",
        "checked_on": "2026-12-31",
        "source": "http://www.alamiria.com/Sec/TashTxt?id=eg8hq%2FEkIRg%3D",
        "source_note": "قرار 104 لسنة 2026 — المادة الثالثة",
        "values": [
            {"value": 34, "effective_from": "2027-01-01",
             "note": "قرار 104 لسنة 2026 (الوقائع المصرية 290، 27 ديسمبر 2026) — صافي أجر الساعة للعمل المؤقت أو الجزئي",
             "source": "http://www.alamiria.com/Sec/TashTxt?id=eg8hq%2FEkIRg%3D"},
        ],
        "caveat": "الأجر صافي، وبيتقاس على ساعات العمل الفعلية.",
    },
    "periodic": {
        "title": "الحد الأدنى للعلاوة الدورية السنوية",
        "unit": "جنيه في الشهر",
        "checked_on": "2026-12-31",
        "source": "http://www.alamiria.com/Sec/TashTxt?id=eg8hq%2FEkIRg%3D",
        "source_note": "قرار 104 لسنة 2026 — المادة الثانية",
        "values": [
            {"value": 350, "effective_from": "2027-01-01",
             "note": "قرار 104 لسنة 2026: العلاوة لا تقل عن 3% من أجر الاشتراك التأميني، وبحد أدنى 350 جنيه، لمن يحل موعد استحقاق علاوته من أول يناير 2027",
             "source": "http://www.alamiria.com/Sec/TashTxt?id=eg8hq%2FEkIRg%3D"},
        ],
        "caveat": "",
    },
}
FACT_STALE_DAYS = 60
AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
             "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


def _num(v) -> str:
    v = float(v or 0)
    return f"{int(round(v)):,}" if abs(v - round(v)) < 0.01 else f"{v:,.2f}"


def _ar_date(iso: str) -> str:
    try:
        y, m, d = [int(x) for x in iso.split("-")]
        return f"{d} {AR_MONTHS[m - 1]} {y}"
    except Exception:
        return iso


def fact_in_force(key: str, today=None):
    today = today or core.today_cairo()
    cur = None
    for v in sorted(FACTS[key]["values"], key=lambda x: x["effective_from"]):
        if dt.date.fromisoformat(v["effective_from"]) <= today:
            cur = v
    return cur


def fact_is_stale(key: str, today=None) -> bool:
    today = today or core.today_cairo()
    return (today - dt.date.fromisoformat(FACTS[key]["checked_on"])).days > FACT_STALE_DAYS


def facts_answer(key: str, today=None):
    """الرد من جدول الأرقام المثبتة. None لو الرقم محتاج مراجعة."""
    f = FACTS[key]
    today = today or core.today_cairo()
    if fact_is_stale(key, today):
        return None
    cur = fact_in_force(key, today)
    lines = [f"⚖️ {f['title']}", ""]
    if cur:
        lines.append(f"{_num(cur['value'])} {f['unit']}")
        lines.append(f"نافذ من {_ar_date(cur['effective_from'])}.")
        if cur.get("note"):
            lines.append(cur["note"])
    else:
        lines.append("مفيش رقم نافذ دلوقتي.")
    nxt = [v for v in f["values"]
           if dt.date.fromisoformat(v["effective_from"]) > today]
    if nxt:
        v = min(nxt, key=lambda x: x["effective_from"])
        lines += ["", f"واللي بعده: {_num(v['value'])} {f['unit']} "
                      f"من {_ar_date(v['effective_from'])}."]
        if v.get("note"):
            lines.append(v["note"])
    if f.get("caveat"):
        lines += ["", "⚠️ " + f["caveat"]]
    lines += ["", "المصدر (افتحه وتأكد):", f["source"]]
    for v in ([cur] + nxt):
        src = (v or {}).get("source")
        if src and src not in lines:
            lines.append(src)
    lines += ["", DISCLAIMER]
    return "\n".join(lines)


DISCLAIMER = "دي معلومة من نص القانون مش استشارة قانونية."


def law_answer(key):
    if key in FACTS:
        return facts_answer(key)
    item = LAW[key]
    head = f"⚖️ {item['title']}\n"
    head += (f"المادة ({item['article']}) — {LAW_NAME}\n" if item.get("article")
             else f"{LAW_NAME}\n")
    body = (f"«{item['quote']}»\n\n" if item.get("quote") else "")
    extra = (f"{item['note']}\n\n" if item.get("note") else "")
    return (
        head
        + f"{VERSION_LINE}\n\n"
        + body
        + extra
        + f"{CAVEAT}\n\n"
        f"المصدر (افتحه وتأكد):\n{LAW_URL}\n\n"
        f"{DISCLAIMER}"
    )


def law_keyboard():
    rows, row = [], []
    for key, item in LAW.items():
        row.append(InlineKeyboardButton(item["title"], callback_data=f"law:{key}"))
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


_Q_START = ("هل", "ايه", "إيه", "كام", "امتى", "إمتى", "ليه", "ازاي", "إزاي",
            "ينفع", "ينفعني", "ممكن", "طب", "هو", "هي", "الحد", "عايز اعرف", "عاوز اعرف",
            "لو", "اقدر", "أقدر", "ينفعني", "استحق", "عندي حق", "من حقي")


def looks_like_question(text: str) -> bool:
    raw = (text or "").strip()
    if "؟" in raw or "?" in raw:
        return True
    n = core.norm(raw)
    if any(core.norm(w) in n for w in ("ازاي", "إزاي", "ازاى", "بتتحسب",
                                       "بيتحسب", "بتتحدد", "بيتحدد")):
        return True
    return any(n.startswith(core.norm(w)) for w in _Q_START)


_ENTRY_VERBS = ("صرفت", "دفعت", "اشتريت", "اتأخرت", "اتاخرت", "اتأخر", "خدت",
                "سلفة", "سلفه", "سلفت", "جزاء", "خصم", "بونص", "اكراميه", "إكرامية",
                "عهدة", "عهده", "مواصلات", "اوفر تايم", "أوفر تايم", "إذن", "اذن",
                "غياب", "اجازة", "إجازة", "مأمورية", "ماموريه", "قبضت", "استلمت")


def has_entry_verb(text: str) -> bool:
    n = core.norm(text)
    return any(core.norm(w) in n for w in _ENTRY_VERBS)


_UPDATE_WORDS = ("تحديث", "تحديثات", "اتعدل", "اتغير", "تعديلات", "تعديل",
                 "مواد جديدة", "مادة جديدة", "نسخة جديدة", "في جديد", "جديد في القانون",
                 "القانون اتغير", "حدّث", "حدث")


def is_law_update_question(text: str) -> bool:
    """«في تحديثات للقانون؟» — بيتسأل، مش بيتجاوب من الذاكرة."""
    n = core.norm(text)
    if not any(core.norm(w) in n for w in _UPDATE_WORDS):
        return False
    return ("قانون" in n or "مواد" in n or "مواد" in text or "قانون" in text
            or "تحديثات" in n)


_LAW_VOCAB = ("قانون", "مادة", "مواد", "حقوقي", "يحق", "من حقي", "عقد العمل",
              "تأمينات", "تامينات", "فصل", "انهاء الخدمة", "مكافأة نهاية الخدمة")

# مواضيع مش في الجدول: بتتسأل، ومبتتجاوبش من التخمين
_UNPLACED_LAW = ("فصل", "انهاء الخدمة", "إنهاء الخدمة", "نهاية الخدمة", "استقالة",
                 "تسريح", "مكافأة نهاية الخدمة")


def mentions_law(text: str) -> bool:
    n = core.norm(text)
    return any(core.norm(w) in n for w in _LAW_VOCAB)


LAW_Q_MAX = 50
LAW_LOCK = threading.Lock()
SEND = {"fn": None}          # بيتغير في الاختبار؛ في الإنتاج بيبعت بتليجرام


def _law_now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def law_log(kind: str, text: str, n: int) -> dict:
    """سؤال القانون في لستة مستقلة (آخر 50) — مش بيقع مع حلقة التشخيص الـ40."""
    with LAW_LOCK:
        items = STORE.data.get("law_q")
        if not isinstance(items, list):
            items = []
        norm = core.norm(text or "")
        hit = None
        for it in reversed(items):
            if it.get("state") == "open" and core.norm(it.get("text") or "") == norm:
                hit = it
                break
        if hit is not None:
            hit["ask_n"] = n
            hit["last_ts"] = _law_now()
        else:
            hit = {"id": "law-" + uuid.uuid4().hex[:8], "ts": _law_now(), "k": kind,
                   "text": (text or "")[:300], "ask_n": n, "state": "open"}
            items.append(hit)
        STORE.data["law_q"] = items[-LAW_Q_MAX:]
        return dict(hit)


def law_open() -> list:
    return [dict(it) for it in (STORE.data.get("law_q") or [])
            if it.get("state") == "open"]


LAW_ORIGIN = "https://dashboard.render.com"


def law_key() -> str:
    """مفتاح مسارات القانون: من LAW_KEY_SECRET بس. من غير السر ده المسارات مقفولة."""
    secret = os.getenv("LAW_KEY_SECRET") or ""
    if not secret:
        return ""
    return hashlib.sha256(("law-answer|" + secret).encode()).hexdigest()[:32]


def law_key_ok(supplied: str) -> bool:
    want = law_key()
    if not want:
        return False
    return hmac.compare_digest(supplied or "", want)


def tg_send(text: str) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat = STORE.data.get("owner_id") or OWNER_ID
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                 data=data)
    with urllib.request.urlopen(req, timeout=20) as resp:
        json.loads(resp.read().decode())


def save_now() -> bool:
    """حفظ فوري من غير event loop — الطلب جاي من ثريد الـ HTTP."""
    return STORE.save_sync()


def law_close(ident: str = "", question: str = "", answer: str = "",
              dry: bool = False) -> dict:
    """يقفل سؤال قانون: يبعت الجواب لهيما، ويحوّل الحالة لـ answered بتوقيت."""
    answer = (answer or "").strip()
    if not answer:
        return {"ok": False, "error": "answer مطلوب"}
    with LAW_LOCK:
        items = STORE.data.get("law_q") or []
        hit = None
        if ident:
            hit = next((it for it in items if it.get("id") == ident), None)
        elif question:
            qn = core.norm(question)
            cands = [it for it in items if it.get("state") == "open"]
            hit = next((it for it in reversed(cands)
                        if core.norm(it.get("text") or "") == qn), None)
            if hit is None:
                hit = next((it for it in reversed(cands)
                            if qn and qn in core.norm(it.get("text") or "")), None)
        if hit is None:
            return {"ok": False, "error": "مفيش سؤال مطابق"}
        if hit.get("state") == "answered":
            return {"ok": True, "id": hit["id"], "state": "answered", "already": True,
                    "answered_at": hit.get("answered_at"), "sent": False}
        entry = hit
    if dry:
        return {"ok": True, "id": entry["id"], "matched": True, "dry_run": True,
                "sent": False, "state": entry.get("state"),
                "would_send": answer, "question": entry.get("text")}
    send = SEND["fn"] or tg_send
    try:
        send(answer)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "id": entry.get("id"), "sent": False,
                "error": f"send failed: {exc!r}"}
    with LAW_LOCK:
        entry["state"] = "answered"
        entry["answered_at"] = _law_now()
        entry["answer"] = answer[:1000]
        for d in (STORE.data.get("diag") or []):
            if (d.get("k") in ("law_update", "law_unknown")
                    and d.get("state") == "open"
                    and d.get("text") == entry.get("text")):
                d["state"] = "answered"
                d["answered_at"] = entry["answered_at"]
    return {"ok": True, "id": entry["id"], "state": "answered",
            "answered_at": entry["answered_at"], "sent": True, "already": False}


LAWOUT_KEY = "salary:lawout:v1"


def _redis(args) -> dict:
    payload = json.dumps(args, ensure_ascii=False).encode()
    req = urllib.request.Request(
        STORE.url, data=payload,
        headers={"Authorization": f"Bearer {STORE.token}",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode())


def lawout_pull() -> list:
    """الجوابات المستنية في المخزن — من غير أي مفتاح ولا سر في رسالة."""
    if not STORE.remote:
        return []
    raw = _redis(["GET", LAWOUT_KEY]).get("result")
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except Exception:  # noqa: BLE001
        return []
    return items if isinstance(items, list) else []


def lawout_clear() -> None:
    if STORE.remote:
        _redis(["SET", LAWOUT_KEY, "[]"])


async def lawout_once() -> int:
    """دورة واحدة: يقرا الطلبات، يبعت الجواب، يقفل السؤال، ويفضي الطابور."""
    if not STORE.ready:
        return 0
    items = await asyncio.to_thread(lawout_pull)
    done = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("dry_run"):
            diag_add("lawout_dry",
                     text=(it.get("question") or it.get("id") or "")[:200],
                     out=[(it.get("answer") or "")[:100]])
            done += 1
            continue
        res = await asyncio.to_thread(
            law_close, it.get("id", ""), it.get("question", ""), it.get("answer", ""))
        diag_add("lawout", law_id=res.get("id"), ok=res.get("ok"),
                 err=res.get("error"), sent=res.get("sent"))
        done += 1
    if items:
        await STORE.save()
        await asyncio.to_thread(lawout_clear)
    return done


async def lawout_loop() -> None:
    while True:
        try:
            await lawout_once()
        except Exception:  # noqa: BLE001
            log.exception("lawout loop")
        await asyncio.sleep(15)


async def send_law(update, uid: int, key: str, text: str = "") -> None:
    """يطلع الجواب من الجدول، ولو الرقم محتاج مراجعة يحوّل لسؤال."""
    if key in FACTS and facts_answer(key) is None:
        await law_handoff(update, uid, text, kind="law_unknown",
                          override="الرقم اللي عندي محتاج مراجعة، بسأل وأرد عليك. "
                                   "مش هأديك رقم قديم.")
        return
    await update.effective_message.reply_text(law_answer(key), reply_markup=menu())


async def law_handoff(update, uid: int, text: str, kind: str = "law_unknown",
                      override: str = "") -> None:
    """سؤال مش موجود في الجدول: يتسجل، ويتقال له إنه بيسأل — مفيش تخمين."""
    st = state_of(STORE.data, uid)
    prev = st.get("law_ask") or {}
    n = int(prev.get("n") or 0) + 1
    st["law_ask"] = {"n": n, "kind": kind,
                     "ts": dt.datetime.now().isoformat(timespec="seconds"),
                     "text": (text or "")[:200]}
    first = n == 1
    if override and first:
        msg = override
    elif kind == "law_update":
        msg = ("بسال وباجيلك. مش هقولك فيه تحديث ولا لأ من غير ما أراجع المصادر، "
               "ولا هخمّن." if first else
               "لسه بسأل على التحديثات، لسه مفيش رد أكيد. أول ما أعرف هكتبهولك هنا.")
    else:
        msg = ("مش متأكد من ده، بسأل وأرد عليك. مش هأجاوب من غير النص ورقم المادة، "
               "ومش هخمّن." if first else
               "لسه بسأل على السؤال ده، لسه مفيش رد أكيد. أول ما أعرف هكتبهولك هنا.")
    try:
        law_log(kind, text or "", n)
    except Exception:  # noqa: BLE001
        log.exception("law_log failed")
    try:
        diag_add(kind, text=(text or "")[:300], ask_n=n, state="open", out=[msg])
    except Exception:  # noqa: BLE001
        pass
    await STORE.save()
    await update.effective_message.reply_text(msg, reply_markup=menu())


def is_law_question(text: str) -> bool:
    """سؤال عن الشغل/القانون من غير كلمة «قانون» — زي «والحد الأدنى للأجور»."""
    if not looks_like_question(text):
        return False
    if any(ch.isdigit() for ch in (text or "")):
        return False
    return bool(law_match(text))


def law_match(text):
    n = core.norm(text)
    if "علاو" in n:
        return "periodic"
    if ("ساعه" in n or "ساعة" in n) and ("اجر" in n or "الادني" in n or "الادنى" in n):
        return "minhour"
    best, score = None, 0
    for key, item in LAW.items():
        s = sum(1 for w in item["words"] if core.norm(w) in n)
        if s > score:
            best, score = key, s
    return best


async def handle_setting_phrase(update: Update, uid: int, text: str) -> bool:
    """«المرتب 8000» / «خصم اليوم 200» — يظبط الإعداد ويأكد القيمة."""
    key, value = core.parse_setting_command(text)
    if not key:
        return False
    labels = dict(core.MONEY_SETTINGS)
    STORE.data["settings"][key] = value
    await STORE.save()
    if key == "shift_start":
        hm = core.parse_hm(raw)
        if not hm:
            return False, ""
        s[key] = hm
        return True, f"بداية العمل {hm}"

    if key == "overtime_start":
        shown = f"بداية الأوفر تايم: {value}"
    elif key == "grace_minutes":
        shown = f"سماح التأخير: {core.money(value)} دقيقة"
    else:
        shown = f"{labels.get(key, key)}: {core.money(value)} ج"
    await update.effective_message.reply_text(
        f"✅ ظبطت {shown}\nمن الإعدادات تقدر تغيرها في أي وقت.",
        reply_markup=settings_keyboard(STORE.data),
    )
    return True


async def handle_correction(update: Update, uid: int, text: str) -> bool:
    """«امسح آخر بند» / «الشاي كان 20 مش 15» / «شيل مصروف امبارح بتاع المواصلات»."""
    corr = core.parse_correction(text)
    if not corr:
        return False
    today = core.today_cairo()
    day = core.day_hint(text, today) or selected_day(STORE.data, uid)
    day_key = day.isoformat()
    entries = STORE.data.get("days", {}).get(day_key, {}).get("entries", [])
    if not entries:
        await update.effective_message.reply_text(f"مفيش حركات في {core.fmt_day(day)} أصلاً.")
        return True
    hits = core.find_entries(entries, corr.get("word"), corr.get("last"))
    if not hits:
        await update.effective_message.reply_text(
            f"مش لاقي حركة بالوصف ده في {core.fmt_day(day)}.\n" + core.day_summary(STORE.data, day_key)
        )
        return True
    target = hits[0]
    if corr["op"] == "delete":
        entries.remove(target)
        await STORE.save()
        await update.effective_message.reply_text(
            "🗑️ شلت: " + core.entry_line(target) + "\n\n" + core.day_summary(STORE.data, day_key)
        )
        return True
    new_val = corr.get("value")
    if new_val is None:
        await update.effective_message.reply_text("القيمة الجديدة قد إيه؟")
        return True
    old_line = core.entry_line(target)
    target["value"] = new_val
    await STORE.save()
    await update.effective_message.reply_text(
        f"✏️ غيرت: {old_line}\nلـ: {core.entry_line(target)}\n\n" + core.day_summary(STORE.data, day_key)
    )
    return True


async def handle_text_entries(update: Update, uid: int, text: str) -> None:
    # سؤال من غير رقم ومن غير أي كلمة تسجيل: مش سطر في اليوميات
    if (looks_like_question(text) and not any(ch.isdigit() for ch in text)
            and not has_entry_verb(text)):
        await update.effective_message.reply_text(
            "مش متأكد إني فهمت السؤال ده 🤔\n"
            "لو سؤال عن قانون العمل: اكتب «قانون العمل» واختار البند.\n"
            "ولو سؤال عن حسابك: اكتب «كام صرفت النهاردة» أو «ملخص الشهر».",
            reply_markup=law_keyboard(),
        )
        return
    st = state_of(STORE.data, uid)
    today = core.today_cairo()
    base = selected_day(STORE.data, uid)
    entries, unclear = core.parse_message(text, today, STORE.data["settings"].get("overtime_start", "17:30"))

    # الغياب: عدد الأيام سؤاله، والمبلغ مش سؤاله
    ask_days = None
    if core.absence_count_from(text) is None:
        kept = []
        for e in entries:
            if e.get("type") == core.ABSENCE:
                ask_days = core.day_hint(text, today) or base
            else:
                kept.append(e)
        entries = kept
    if ask_days is not None:
        st["pending"] = {"kind": "absence_days", "day": ask_days.isoformat()}
        await STORE.save()
        await update.effective_message.reply_text(
            absence_question(ask_days.isoformat()),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{ask_days.isoformat()}")]]))
        if not entries:
            return

    by_day: dict[str, list] = {}
    for e in entries:
        d = core.day_hint(text, today) or base
        by_day.setdefault(d.isoformat(), []).append(e)

    dups = []
    for day_key in list(by_day):
        kept = []
        for e in by_day[day_key]:
            hit = existing_match(day_key, e.get("type"), e.get("value"),
                                 e.get("note"), e.get("cat"))
            if hit:
                dups.append(hit)
            else:
                kept.append(e)
        by_day[day_key] = kept
    by_day = {k: v for k, v in by_day.items() if v}
    if dups:
        await update.effective_message.reply_text("\n".join(dup_text(x) for x in dups))

    if by_day:
        for day_key, items in by_day.items():
            core.add_entries(STORE.data, day_key, items)
        st["selected_day"] = list(by_day.keys())[-1]
        await STORE.save()
        for day_key, items in by_day.items():
            await update.effective_message.reply_text(
                entries_saved_text(dt.date.fromisoformat(day_key), items),
                reply_markup=saved_markup(day_key, uid),
            )

    if unclear:
        st["pending"] = {"items": unclear}
        await STORE.save()
        await ask_next_question(update.effective_chat, uid)
        return

    if not by_day and not unclear and not dups:
        if looks_like_question(text):
            await update.effective_message.reply_text(
                "مش متأكد إني فهمت السؤال ده 🤔\n"
                "لو سؤال عن قانون العمل: اكتب «قانون العمل» واختار البند.\n"
                "ولو سؤال عن حسابك: اكتب «كام صرفت النهاردة» أو «ملخص الشهر».",
                reply_markup=law_keyboard(),
            )
            return
        await update.effective_message.reply_text(
            "مش لاقي في الكلام حاجة أسجلها 🤔\n"
            "جرب: \"صرفت 50 ع الغدا\" أو \"اتأخرت ربع ساعة\"."
        )


def absence_question(day: str) -> str:
    """سؤال الأيام بس — الفلوس مش سؤاله."""
    try:
        d = dt.date.fromisoformat(day)
    except (TypeError, ValueError):
        return "الغياب بكم يوم؟ اكتب الرقم بس."
    if d.weekday() == 5:
        return "الغياب بكم يوم؟ السبت عادة يومين — اكتب 2."
    return "الغياب بكم يوم؟ اكتب الرقم بس، زي 1 أو 2."


async def handle_pending(update: Update, uid: int, text: str) -> bool:
    st = state_of(STORE.data, uid)
    pending = st.get("pending") or {}
    kind = pending.get("kind")

    if kind == "absence_days":
        day = pending.get("day") or core.today_cairo().isoformat()
        val = core.absence_count_from(text)
        if not val or val <= 0:
            await update.effective_message.reply_text(
                absence_question(day),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")]]))
            return True
        entry = {"id": "e-" + os.urandom(4).hex(), "type": core.ABSENCE, "cat": None,
                 "value": val, "unit": "day", "note": "غياب", "src": "absence_days",
                 "at": dt.datetime.now().isoformat(timespec="seconds")}
        core.add_entries(STORE.data, day, [entry])
        core.set_nature(STORE.data, day, "absent")
        st.pop("pending", None)
        st["last_item"] = {"kind": "entry", "day": day}
        await STORE.save()
        await update.effective_message.reply_text(
            entries_saved_text(dt.date.fromisoformat(day), [entry]),
            reply_markup=saved_markup(day, uid))
        return True

    if kind == "bonus_state":
        day = pending.get("day") or core.today_cairo().isoformat()
        eid = pending.get("entry_id") or ""
        await update.effective_message.reply_text(
            "اختار من الزرارين: البونص ده مستلم ولا لسه معلّق؟",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(BTN_RECEIVED, callback_data=f"bs:{day}:{eid}:r"),
                InlineKeyboardButton(BTN_PENDING, callback_data=f"bs:{day}:{eid}:p"),
            ]]),
        )
        return True

    if kind == "expense_button":
        day = pending["day"]
        parsed: list[tuple[float, str]] = []
        bad: list[str] = []
        for line in (text or "").splitlines():
            ln = line.strip()
            if not ln:
                continue
            raw = ln.translate(core._AR_DIGITS).replace("٫", ".").strip()
            match = re.fullmatch(r"(\d+(?:[.,]\d+)?)(?:\s+(.+))?", raw)
            amount = core._to_float(match[1]) if match else None
            if not match or not amount or not 0 < amount < float("inf"):
                bad.append(ln)
                continue
            note = core.clean_note(re.sub(r"^(?:جنيه|ج)(?:\s+|$)", "", match[2] or ""))
            parsed.append((amount, note))
        # سطر واحد مش مفهوم = مفيش أي حاجة بتتسجل، وبنقول له يعمل إيه بدل ما نعيد نفس السؤال
        if bad or not parsed:
            shown = (bad or [(text or "").strip()])[0][:40]
            await update.effective_message.reply_text(
                f"مش عارف أقرا السطر ده: «{shown}»\n"
                "اكتب كل مصروف في سطر لوحده، بالشكل ده: 25 أو 25 أكل.\n"
                "مسجلتش حاجة.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day}")]]))
            return True
        entries = []
        dups = []
        seen = set()
        for amount, note in parsed:
            category = core._expense_cat(note)
            mark = (round(amount, 2), core.norm(note), category)
            if mark in seen:
                continue
            seen.add(mark)
            hit = existing_match(day, core.EXPENSE, amount, note, category)
            if hit:
                dups.append(hit)
                continue
            entries.append({"id": "e-" + os.urandom(4).hex(), "type": core.EXPENSE,
                            "cat": category, "value": amount, "unit": "money", "note": note,
                            "src": "expense_button",
                            "at": dt.datetime.now().isoformat(timespec="seconds")})
        st.pop("pending", None)
        if entries:
            core.add_entries(STORE.data, day, entries)
            st["last_item"] = {"kind": "entry", "day": day}
        await STORE.save()
        if entries:
            await update.effective_message.reply_text(
                entries_saved_text(dt.date.fromisoformat(day), entries),
                reply_markup=saved_markup(day, uid))
        if dups:
            await update.effective_message.reply_text(
                "\n".join(dup_text(x) for x in dups),
                reply_markup=(None if entries else saved_markup(day, uid)))
        return True

    if kind == "amount":
        val = core.find_value(text, pending.get("type", core.EXPENSE))[0]
        if val is None:
            await update.effective_message.reply_text("اكتب الرقم بس، مثلاً 150")
            return True
        day_k = pending["day"]
        dup = existing_match(day_k, pending["type"], val, pending.get("clause") or "")
        if dup:
            st.pop("pending", None)
            await STORE.save()
            await update.effective_message.reply_text(
                dup_text(dup), reply_markup=InlineKeyboardMarkup(menu_rows_for(day_k, st.get("owner") or {})))
            return True
        entry = {
            "id": "e-" + os.urandom(4).hex(),
            "type": pending["type"],
            "cat": pending.get("cat"),
            "value": val,
            "unit": core.UNIT.get(pending["type"], "money"),
            "note": pending.get("clause", "")[:120],
            "src": pending.get("src") or "",
            "errand": (cur_errand(pending["day"])
                       if (pending.get("src") or "").startswith("errand.") else ""),
            "at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        core.add_entries(STORE.data, pending["day"], [entry])
        st.pop("pending", None)
        st["last_item"] = {"kind": "entry", "day": pending["day"]}
        if entry["type"] == core.BONUS:
            # البونص بيسأل حالته: مستلم ولا معلّق
            st["pending"] = {"kind": "bonus_state", "day": pending["day"],
                             "entry_id": entry["id"]}
            await STORE.save()
            await update.effective_message.reply_text(
                f"✅ اتسجل بونص {core.money(val)} ج.\n"
                "استلمته ولا لسه معلّق؟",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(BTN_RECEIVED,
                                         callback_data=f"bs:{pending['day']}:{entry['id']}:r"),
                    InlineKeyboardButton(BTN_PENDING,
                                         callback_data=f"bs:{pending['day']}:{entry['id']}:p"),
                ]]),
            )
            return True
        await STORE.save()
        await update.effective_message.reply_text(
            entries_saved_text(dt.date.fromisoformat(pending["day"]), [entry]),
            reply_markup=saved_markup(pending["day"], uid),
        )
        return True

    if kind == "errand_name":
        day = pending.get("day") or core.today_cairo().isoformat()
        info = core.get_day(STORE.data, day)
        name = (text or "").strip()[:60]
        if not name:
            await update.effective_message.reply_text("اكتب اسم المأمورية.")
            return True
        errands = info.setdefault("errands", [])
        if not errands and (info.get("errand_name") or "").strip():
            errands.append({"id": "er1", "name": info["errand_name"].strip()})
        found = next((e for e in errands
                      if core.norm(e.get("name") or "") == core.norm(name)), None)
        if found:
            eid = found["id"]
        else:
            eid = "er" + os.urandom(3).hex()
            errands.append({"id": eid, "name": name})
        info["current_errand"] = eid
        info.pop("errand_name", None)
        st.pop("pending", None)
        st["last_item"] = {"kind": "errand_name", "day": day, "errand": eid}
        set_screen(uid, {"kind": "nature", "day": day, "key": "work", "path": ["errand"]})
        await STORE.save()
        head = f"المأمورية: {core.errand_name_of(info, eid)}"
        if len(errands) > 1:
            head += (f"\nعندك {len(errands)} مأموريات النهاردة — "
                     f"اللي انت جواها: {core.errand_name_of(info, eid)}")
        await update.effective_message.reply_text(
            head + "\nاختر البند، أو زوّد مأمورية من «➕ إضافة مأمورية».",
            reply_markup=errand_markup(day),
        )
        return True

    if kind == "text":
        day = pending.get("day") or core.today_cairo().isoformat()
        info = core.get_day(STORE.data, day)
        field = pending.get("field") or "note"
        info[field] = (text or "").strip()[:120]
        st.pop("pending", None)
        st["last_item"] = {"kind": "entry", "day": day}
        await STORE.save()
        await update.effective_message.reply_text(
            f"تم التسجيل: {core.nature_label(STORE.data, day) or 'المأمورية'}\n"
            f"{info.get(field)}",
            reply_markup=saved_markup(day, uid),
        )
        return True

    if kind == "errand_name_edit":
        day = pending.get("day") or core.today_cairo().isoformat()
        info = core.get_day(STORE.data, day)
        old = pending.get("old") or ""
        new = (text or "").strip()[:60]
        eid = pending.get("errand") or cur_errand(day)
        for er in info.setdefault("errands", []):
            if er["id"] == eid:
                er["name"] = new
        if not info.get("errands") and new:
            info["errands"] = [{"id": "er1", "name": new}]
            info["current_errand"] = "er1"
        st.pop("pending", None)
        st["last_item"] = {"kind": "errand_name", "day": day, "errand": eid}
        set_screen(uid, {"kind": "nature", "day": day, "key": "work", "path": ["errand"]})
        await STORE.save()
        await update.effective_message.reply_text(
            f"✅ اتعدل: اسم المأمورية — من «{old}» لـ «{new}»",
            reply_markup=errand_markup(day),
        )
        return True

    if kind == "edit_last":
        day = pending.get("day") or core.today_cairo().isoformat()
        entries = STORE.data.get("days", {}).get(day, {}).get("entries", [])
        target = next((e for e in entries if e.get("id") == pending.get("entry_id")), None)
        if target is None:
            st.pop("pending", None)
            await STORE.save()
            await update.effective_message.reply_text("البند لم يعد موجودًا.")
            return True
        val = core.find_value(text, target.get("type", core.EXPENSE))[0]
        if val is None:
            await update.effective_message.reply_text("اكتب الرقم الجديد بس، مثلاً 45")
            return True
        target["value"] = val
        then = pending.get("then") or ""
        st.pop("pending", None)
        st["last_item"] = {"kind": "entry", "day": day}
        await STORE.save()
        if then == "day_edit":
            await render_screen(
                update.effective_message, uid, day_edit_screen(day),
                text="✅ اتعدل: " + core.entry_line(target).lstrip("• ").strip()
                     + "\n\n" + day_edit_text(day))
            return True
        await update.effective_message.reply_text(
            "تم التعديل: " + core.entry_line(target),
            reply_markup=saved_markup(day, uid),
        )
        return True

    if kind == "deduction_amount":
        val = core.find_value(text, core.DEDUCTION)[0]
        if val is None:
            await update.effective_message.reply_text("اكتب المبلغ بس، مثلاً 150")
            return True
        dup = existing_match(pending.get("day"), core.DEDUCTION, val, text or "")
        if dup:
            st.pop("pending", None)
            await STORE.save()
            await update.effective_message.reply_text(
                dup_text(dup),
                reply_markup=InlineKeyboardMarkup(menu_rows_for(pending.get("day"), st.get("owner") or {})))
            return True
        st["pending"] = {"kind": "deduction_reason", "day": pending.get("day"), "value": val,
                         "src": pending.get("src") or ""}
        await STORE.save()
        await update.effective_message.reply_text("ما سبب الجزاء؟ اكتبه بكلامك.")
        return True

    if kind == "deduction_reason":
        day = pending.get("day") or core.today_cairo().isoformat()
        entry = {
            "id": "e-" + os.urandom(4).hex(),
            "type": core.DEDUCTION,
            "cat": None,
            "value": pending.get("value"),
            "unit": "money",
            "note": (text or "").strip()[:120],
            "src": pending.get("src") or "",
            "errand": (cur_errand(pending.get("day"))
                       if (pending.get("src") or "").startswith("errand.") else ""),
            "at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        core.add_entries(STORE.data, day, [entry])
        st.pop("pending", None)
        st["last_item"] = {"kind": "entry", "day": day}
        await STORE.save()
        await update.effective_message.reply_text(
            entries_saved_text(dt.date.fromisoformat(day), [entry]),
            reply_markup=saved_markup(day, uid),
        )
        return True

    if kind == "arrival":
        day = pending.get("day") or core.today_cairo().isoformat()
        hm = core.parse_hm(text)
        if not hm:
            await update.effective_message.reply_text(
                "مش لاقي وقت. اكتب الساعة والدقيقة، مثال 9:45")
            return True
        info = core.get_day(STORE.data, day)
        info["arrival"] = hm
        shift = (STORE.data.get("settings", {}) or {}).get("shift_start") or ""
        st.pop("pending", None)
        if shift:
            late = max(0, core.minutes_between(shift, hm))
            entry = {
                "id": "e-" + os.urandom(4).hex(),
                "type": core.LATENESS,
                "cat": None,
                "value": late,
                "unit": "min",
                "note": f"الوصول {hm}",
                "src": pending.get("src") or "",
                "at": dt.datetime.now().isoformat(timespec="seconds"),
            }
            dup = existing_match(day, core.LATENESS, late, f"الوصول {hm}")
            if dup:
                st.pop("pending", None)
                await STORE.save()
                await update.effective_message.reply_text(
                    dup_text(dup),
                    reply_markup=InlineKeyboardMarkup(menu_rows_for(day, st.get("owner") or {})))
                return True
            core.add_entries(STORE.data, day, [entry])
            st["last_item"] = {"kind": "entry", "day": day}
            await STORE.save()
            await update.effective_message.reply_text(
                f"✅ الوصول: {hm} — بداية العمل: {shift}\n"
                f"التأخير: {late} دقيقة",
                reply_markup=saved_markup(day, uid),
            )
            return True
        await STORE.save()
        await update.effective_message.reply_text(
            f"✅ سجلت وصولك: {hm}\n"
            "بداية العمل غير محددة، فالتأخير غير معروف — حددها من الإعدادات "
            "وأنا أحسبه من أول يوم مسجل.",
            reply_markup=saved_markup(day, uid),
        )
        return True

    if kind == "transport":
        day = pending.get("day") or core.today_cairo().isoformat()
        pairs = core.parse_transport(text)
        default_note = pending.get("note") or "مواصلات"
        pairs = [(default_note if d == "مواصلات" else d, v) for d, v in pairs]
        if not pairs:
            await update.effective_message.reply_text(
                ("لم أجد مبلغًا في الرسالة. اكتب المبلغ، أو كل توصيلة وتكلفتها."
                 if default_note == "مواصلات"
                 else "لم أجد مبلغًا في الرسالة. اكتب المبلغ ووصف المصروف، "
                      "مثال: 60 ج حواواشي."))
            return True
        now = dt.datetime.now().isoformat(timespec="seconds")
        is_transport = bool(pending.get("transport", True))
        cat = "work" if is_transport else "errand"
        dups = []
        fresh_pairs = []
        for d, v in pairs:
            hit = existing_match(day, core.EXPENSE, v, d, cat,
                                 pending.get("dir") if cat == "work" else None)
            if hit:
                dups.append(hit)
            else:
                fresh_pairs.append((d, v))
        pairs = fresh_pairs
        if not pairs:
            st.pop("pending", None)
            await STORE.save()
            await update.effective_message.reply_text(
                "\n".join(dup_text(x) for x in dups),
                reply_markup=InlineKeyboardMarkup(menu_rows_for(day, st.get("owner") or {})))
            return True
        entries = [{
            "id": "e-" + os.urandom(4).hex(),
            "type": core.EXPENSE,
            "cat": cat,
            "value": v,
            "unit": "money",
            "note": d[:120],
            "src": pending.get("src") or "",
            "errand": (cur_errand(day) if cat == "errand" else ""),
            "dir": (pending.get("dir") or "") if cat == "work" else "",
            "at": now,
        } for d, v in pairs]
        core.add_entries(STORE.data, day, entries)
        st.pop("pending", None)
        st["last_item"] = {"kind": "entry", "day": day}
        await STORE.save()
        total = sum(v for _, v in pairs)
        body = "\n".join(core.entry_line(e) for e in entries)
        if dups:
            body = "\n".join(dup_text(x) for x in dups) + "\n\n" + body
        if is_transport:
            dname = {"out": "رايح", "back": "مروح"}.get(pending.get("dir") or "", "")
            head = f"✅ مواصلات — {dname}\n" if dname else ""
            text = (f"{head}{body}\n\nعدد التوصيلات: {len(entries)}\n"
                    f"الإجمالي: {core.money(total)} ج")
        elif len(entries) == 1:
            text = (f"✅ مصروف المأمورية: {core.money(total)} ج — {entries[0]['note']}"
                    if entries[0]["note"] else f"✅ مصروف المأمورية: {core.money(total)} ج")
        else:
            text = (f"✅ مصروف المأمورية: {core.money(total)} ج\n"
                    + "\n".join(f"• {e['note']} {core.money(e['value'])} ج" for e in entries))
        await update.effective_message.reply_text(text, reply_markup=saved_markup(day, uid))
        return True

    if kind == "setting":
        key = pending["key"]
        ok, shown = apply_setting(key, text)
        if not ok:
            await update.effective_message.reply_text("مش فاهم القيمة. جرب تاني، مثلاً 18:00 أو 2500")
            return True
        st.pop("pending", None)
        await STORE.save()
        await update.effective_message.reply_text(f"✅ اتظبط: {shown}", reply_markup=settings_keyboard(STORE.data))
        return True

    return False


def apply_setting(key: str, text: str):
    raw = core.norm(text).strip()
    s = STORE.data["settings"]
    if key == "overtime_start":
        m = re.search(r"(\d{1,2})(?::|\.|\s)?(\d{2})?", raw)
        if not m:
            return False, ""
        h = int(m.group(1))
        mi = int(m.group(2)) if m.group(2) else 0
        if mi > 59:
            return False, ""
        if ":" not in raw and h < 12:
            h += 12  # "6" = 6 بالليل
        if h > 23:
            return False, ""
        s[key] = f"{h:02d}:{mi:02d}"
        return True, f"بداية الأوفر تايم {s[key]}"
    val = core.find_value(raw, core.EXPENSE)[0]
    if val is None:
        return False, ""
    s[key] = val
    labels = dict(core.MONEY_SETTINGS)
    return True, f"{labels.get(key, key)}: {core.money(val)}"


# ---------------------------------------------------------------------------
# هاندلرز
# ---------------------------------------------------------------------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    uid = update.effective_user.id
    state_of(STORE.data, uid)
    push_screen(uid, {"kind": "main"})
    await STORE.save()
    await update.effective_message.reply_text(welcome_text(), reply_markup=menu())


async def cmd_log(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """«سجل» بيبدأ اليوم: أول سؤال نوع اليوم، وبعدها الحركات زي ما هي."""
    if not owner_only(update):
        await deny(update)
        return
    uid = update.effective_user.id
    day = selected_day(STORE.data, uid)
    key_day = day.isoformat()
    info = STORE.data.get("days", {}).get(key_day) or {}
    key = info.get("nature")
    if key in NATURES:
        head = (f"بدء تسجيل يوم {core.fmt_day(day)}.\n"
                f"النوع الحالي: {NATURES[key]['label']}.\n"
                "اختر النوع نفسه، أو غيّره.")
    else:
        head = f"بدء تسجيل يوم {core.fmt_day(day)}.\nما نوع هذا اليوم؟"
    await render_screen(update.effective_message, uid, {"kind": "day_types", "day": key_day}, text=head)


async def cmd_expense(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    uid = update.effective_user.id
    day = selected_day(STORE.data, uid)
    reset_nav(uid)
    st = state_of(STORE.data, uid)
    st["pending"] = {"kind": "expense_button", "day": day.isoformat()}
    await STORE.save()
    await update.effective_message.reply_text(
        f"مصاريف {core.fmt_day(day)}. اكتب المبلغ، ولو حابب اكتب كان لإيه. مثال: 25 أكل.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{day.isoformat()}")]]))


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    uid = update.effective_user.id
    today = core.today_cairo()
    st = state_of(STORE.data, uid)
    st["selected_day"] = today.isoformat()
    await STORE.save()
    await update.effective_message.reply_text(core.day_summary(STORE.data, today.isoformat()),
                                              reply_markup=menu(today))


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await render_screen(update.effective_message, update.effective_user.id, {"kind": "summary"})


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await render_screen(update.effective_message, update.effective_user.id, {"kind": "settings"})


async def cmd_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await render_screen(update.effective_message, update.effective_user.id, {"kind": "pick"})


async def cmd_law(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await render_screen(update.effective_message, update.effective_user.id, {"kind": "law"})


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    push_screen(update.effective_user.id, {"kind": "main"})
    await STORE.save()
    await update.effective_message.reply_text(welcome_text(), reply_markup=menu())


_STATEMENT_HEADING = re.compile(
    r"(?m)^[^\w\n]*[ \t]*(?:حساب المأمورية\s*:|البنود\s*:|الحساب\s*:|"
    r"اللي (?:دخل|خرج)\s*:|مجموع المواصلات\s*:|مواصلات (?:اليوم\b|[—–-]))"
)
_STATEMENT_BULLET = re.compile(r"(?m)^[ \t]*[•●▪-][ \t]*[^\n]*\d[^\n]*")
_STATEMENT_RIDE = re.compile(
    r"(?m)^[ \t]*[•●▪-][ \t]*[\d.,٫]+[ \t]+ج[ \t]*[—–-]"
)
_FRACTION_FRAGMENT = re.compile(r"(?m)^[ \t]*(?:[•●▪–—-][ \t]*)?[.,٫]\d")


def pasted_statement(text: str) -> bool:
    # Match both a whole report and ride lines copied without their heading.
    return bool(_STATEMENT_RIDE.search(text) or
                (_STATEMENT_HEADING.search(text) and _STATEMENT_BULLET.search(text)))


async def _on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    uid = update.effective_user.id
    text = (update.effective_message.text or "").strip()
    if not text:
        return
    if _FRACTION_FRAGMENT.search(text):
        await update.effective_message.reply_text(
            "المبلغ ناقص. اكتب الرقم كامل زي 0.5 أو 11.5. مسجلتش حاجة.")
        return
    if pasted_statement(text):
        await update.effective_message.reply_text(
            "ده بيان متنسخ من البوت. مسجلتش منه حاجة. لو عايز تضيف توصيلة، اكتب مبلغها ووصفها.")
        return

    if text == BTN_EXPENSE:
        await cmd_expense(update, context)
        return
    if text in (BTN_LOG, "سجل"):
        await cmd_log(update, context)
        return
    if text.startswith("📅") or text == BTN_TODAY:
        await cmd_today(update, context)
        return
    if text in (BTN_PICK, "اختار يوم", "اختر يوم"):
        await cmd_pick(update, context)
        return
    if text in (BTN_SUMMARY, "ملخص"):
        await cmd_summary(update, context)
        return
    if text in (BTN_SETTINGS, "الإعدادات"):
        await cmd_settings(update, context)
        return
    if is_law_update_question(text):
        await law_handoff(update, uid, text, kind="law_update")
        return
    if text.startswith("⚖️") or "قانون" in text:
        key = law_match(text)
        if key and len(core.norm(text)) > 12:
            await send_law(update, uid, key, text)
        else:
            await update.effective_message.reply_text(
                "تحت أي بند؟ كل إجابة بتيجي برقم المادة ولينك تتأكد منه.",
                reply_markup=law_keyboard(),
            )
        return

    if looks_like_question(text) and not any(ch.isdigit() for ch in text):
        if is_law_update_question(text):
            await law_handoff(update, uid, text, kind="law_update")
            return
        if any(core.norm(w) in core.norm(text) for w in _UNPLACED_LAW):
            await law_handoff(update, uid, text, kind="law_unknown")
            return
        key = law_match(text)
        if key:
            await send_law(update, uid, key, text)
            return
        if mentions_law(text):
            await law_handoff(update, uid, text, kind="law_unknown")
            return

    if await handle_pending(update, uid, text):
        return
    if await handle_setting_phrase(update, uid, text):
        return
    if await handle_correction(update, uid, text):
        return
    st = state_of(STORE.data, uid)
    if not (st.get("pending") or {}):
        day_key = selected_day(STORE.data, uid).isoformat()
        entry, kind = free_entry(day_key, text)
        if entry:
            dup = existing_match(day_key, entry["type"], entry["value"],
                                 entry["note"], entry["cat"])
            if dup:
                await update.effective_message.reply_text(
                    dup_text(dup),
                    reply_markup=InlineKeyboardMarkup(
                        menu_rows_for(day_key, st.get("owner") or {})))
                return
            core.add_entries(STORE.data, day_key, [entry])
            st["last_item"] = {"kind": "entry", "day": day_key}
            await STORE.save()
            await update.effective_message.reply_text(
                entries_saved_text(dt.date.fromisoformat(day_key), [entry]),
                reply_markup=saved_markup(day_key, uid))
            return
        if kind:
            typ_key, label, src = _FREE_KIND[kind]
            typ = {"expense": core.EXPENSE, "income": core.INCOME, "custody": core.CUSTODY,
                   "advance": core.ADVANCE, "deduction": core.DEDUCTION, "bonus": core.BONUS,
                   "lateness": core.LATENESS, "permission": core.PERMISSION,
                   "overtime": core.OVERTIME}[typ_key]
            st["pending"] = {"kind": "amount", "type": typ, "cat": None,
                             "day": day_key, "clause": label, "src": src}
            mark_inner(uid)
            await STORE.save()
            await update.effective_message.reply_text(f"فهمت إنه {label} — المبلغ كام؟")
            return
        n_free = core.norm(text)
        if ("ماموريه" in n_free and not any(ch.isdigit() for ch in text)
                and not is_errand_total_question(text)
                and not any(core.norm(w) in n_free for w in _ERRAND_TOTAL_WORDS)):
            name = re.sub(r"^\s*(مأمورية|ماموريه|المأمورية)\s*", "", text.strip())
            name = name.strip(" :،.-")
            if name:
                info = core.get_day(STORE.data, day_key)
                errands = info.setdefault("errands", [])
                found = next((e for e in errands
                              if core.norm(e["name"]) == core.norm(name)), None)
                eid = found["id"] if found else "er" + os.urandom(3).hex()
                if not found:
                    errands.append({"id": eid, "name": name})
                info["current_errand"] = eid
                set_screen(uid, {"kind": "nature", "day": day_key,
                                 "key": "work", "path": ["errand"]})
                st["last_item"] = {"kind": "errand_name", "day": day_key, "errand": eid}
                await STORE.save()
                await update.effective_message.reply_text(
                    f"المأمورية: {name}\nاختر البند، أو زوّد مأمورية من «➕ إضافة مأمورية».",
                    reply_markup=errand_markup(day_key))
                return

    if is_errand_total_question(text):
        day_key = selected_day(STORE.data, uid).isoformat()
        await update.effective_message.reply_text(
            errand_total_answer(STORE.data, day_key, text=text))
        return
    q = parse_question(text, core.today_cairo())
    if q:
        await update.effective_message.reply_text(
            answer_totals(STORE.data, q, selected_day(STORE.data, uid))
        )
        return
    await handle_text_entries(update, uid, text)


async def _on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not owner_only(update):
        await query.answer("البوت ده خاص.")
        return
    uid = update.effective_user.id
    data = query.data or ""
    await query.answer()
    # سؤال أيام الغياب ميتعلقش على ضغطة زرار تانية
    _st_cb = state_of(STORE.data, uid)
    if (_st_cb.get("pending") or {}).get("kind") == "absence_days" and not data.startswith("bk:"):
        _st_cb.pop("pending", None)

    if data.startswith("d:"):
        day = data.split(":", 1)[1]
        st = state_of(STORE.data, uid)
        if (st.get("pending") or {}).get("kind") == "expense_button":
            st.pop("pending", None)
        st["selected_day"] = day
        info = STORE.data.get("days", {}).get(day) or {}
        key = info.get("nature")
        if key in NATURES:
            push_screen(uid, {"kind": "nature", "day": day, "key": key, "path": []})
        else:
            push_screen(uid, {"kind": "day_types", "day": day})
        await STORE.save()
        d = dt.date.fromisoformat(day)
        key_now = (STORE.data.get("days", {}).get(day) or {}).get("nature")
        if key_now in NATURES and NATURES[key_now].get("subs"):
            set_screen(uid, day_screen(day))
        elif key_now in NATURES:
            mark_inner(uid)
        else:
            set_screen(uid, {"kind": "day_types", "day": day})
        await query.message.reply_text(
            (f"{core.fmt_day(d)}\nاختر من الأزرار، أو اكتب كما تريد."
             if key_now in NATURES
             else f"{core.fmt_day(d)}\nلم يُحدد نوع هذا اليوم بعد — اختر نوعه:"),
            reply_markup=(day_entry_markup(day)
                          if key_now in NATURES
                          else nature_keyboard(day)),
        )
        return

    if data.startswith("main:"):
        what = data.split(":", 1)[1]
        reset_nav(uid)
        handler = {"log": cmd_log, "pick": cmd_pick, "summary": cmd_summary,
                   "settings": cmd_settings, "law": cmd_law, "expense": cmd_expense}.get(what)
        if handler:
            await handler(update, context)
        return

    if data.startswith("act:"):
        parts = data.split(":")
        what, day = parts[1], parts[2]
        if what == "home":
            st = state_of(STORE.data, uid)
            st.pop("pending", None)
            await render_screen(query.message, uid, {"kind": "main"})
            return
        if what == "back":
            await go_back(query.message, uid, day)
            return
        if what == "ok":
            st = state_of(STORE.data, uid)
            if st.pop("pending", None) is not None:
                await STORE.save()
            entries = STORE.data.get("days", {}).get(day, {}).get("entries", [])
            spend = core.day_totals(STORE.data, day)[core.EXPENSE]
            label = core.fmt_day(dt.date.fromisoformat(day))
            if entries:
                line = core.entry_line(entries[-1]).lstrip("• ").strip()
                text = (f"✅ اتحفظ: {line} — {label}\n"
                        f"خرج اليوم: {core.money(spend)} ج")
            else:
                info = core.get_day(STORE.data, day)
                kept = []
                if info.get("errand_name"):
                    kept.append(f"اسم المأمورية: {info['errand_name']}")
                if info.get("arrival"):
                    kept.append(f"الوصول: {info['arrival']}")
                if info.get("note"):
                    kept.append(f"ملاحظة: {info['note']}")
                text = (f"✅ محفوظ: {' — '.join(kept)} — {label}"
                        if kept else f"لا يوجد بند محفوظ في {label}.")
            await query.message.reply_text(text, reply_markup=menu())
            return
        st = state_of(STORE.data, uid)
        if what in ("edit", "del") and (st.get("last_item") or {}).get("kind") == "errand_name":
            old = errand_name(day)
            if what == "edit":
                st["pending"] = {"kind": "errand_name_edit", "day": day, "old": old,
                                 "errand": cur_errand(day)}
                mark_inner(uid)
                await STORE.save()
                await query.message.reply_text(f"تعديل اسم المأمورية: {old}\nاكتب الاسم الجديد.")
                return
            info = core.get_day(STORE.data, day)
            eid = cur_errand(day)
            mine = [e for e in (info.get("entries") or [])
                    if core.entry_errand(e, info) == eid]
            if mine:
                await query.message.reply_text(
                    f"المأمورية «{old}» فيها {len(mine)} بند متسجل.\n"
                    "امسح بنودها الأول أو عدّل اسمها من «تعديل».")
                return
            info["errands"] = [e for e in core.day_errands(info) if e["id"] != eid]
            info.pop("errand_name", None)
            info["current_errand"] = ""
            st["last_item"] = {}
            st.pop("pending", None)
            set_screen(uid, {"kind": "nature", "day": day, "key": "work", "path": []})
            await STORE.save()
            await query.message.reply_text(
                f"✅ اتحذف: اسم المأمورية — {old}\n"
                "تسجل مأمورية جديدة من زرار «مأمورية».",
                reply_markup=InlineKeyboardMarkup(nature_submenu(day, "work", []).inline_keyboard))
            return
        if what == "del":
            entries = STORE.data.get("days", {}).get(day, {}).get("entries", [])
            if not entries:
                await query.message.reply_text("لا توجد بنود في هذا اليوم.")
                return
            await render_screen(query.message, uid, {"kind": "entry_delete", "day": day})
            return
        if what == "delc":
            await go_back(query.message, uid)
            return
        if what == "dely":
            entries = STORE.data.get("days", {}).get(day, {}).get("entries", [])
            eid = parts[3] if len(parts) > 3 else ""
            if eid:
                target = entry_by_id(day, eid)
                if target is None:
                    await query.message.reply_text("البند ده مش موجود.")
                    return
                entries.remove(target)
                removed = target
            else:
                if not entries:
                    await query.message.reply_text("لا توجد بنود في هذا اليوم.")
                    return
                removed = entries.pop()
            st2 = state_of(STORE.data, uid)
            st2.pop("pending", None)
            await STORE.save()
            line = core.entry_line(removed).lstrip("• ").strip()
            if eid:
                await render_screen(query.message, uid, day_edit_screen(day),
                                    text=f"✅ اتحذف: {line}\n\n" + day_edit_text(day))
            else:
                set_screen(uid, day_screen(day))
                await query.message.reply_text(
                    f"✅ اتحذف: {line}",
                    reply_markup=screen_markup(day_screen(day)))
            return
        if what == "edit":
            entries = STORE.data.get("days", {}).get(day, {}).get("entries", [])
            if not entries:
                await query.message.reply_text("لا توجد بنود في هذا اليوم.")
                return
            last = entries[-1]
            st = state_of(STORE.data, uid)
            st["pending"] = {"kind": "edit_last", "day": day, "entry_id": last.get("id")}
            await STORE.save()
            unit = {"min": "دقيقة", "hour": "ساعة", "day": "يوم"}.get(last.get("unit"), "جنيه")
            await query.message.reply_text(
                f"تعديل: {core.entry_line(last)}\nاكتب القيمة الجديدة ({unit}).")
            return
        return

    if data.startswith("natc:"):
        day = data.split(":", 1)[1]
        push_screen(uid, {"kind": "day_types", "day": day})
        await STORE.save()
        await query.message.reply_text("ما نوع هذا اليوم؟", reply_markup=nature_keyboard(day))
        return

    if data.startswith("natd:"):
        parts = data.split(":")
        day, key = parts[1], parts[2]
        if key not in NATURES:
            return
        core.set_nature(STORE.data, day, key)
        await STORE.save()
        d = dt.date.fromisoformat(day)
        await query.message.reply_text(
            f"تم التسجيل: {NATURES[key]['label']} — {core.fmt_day(d)}\n"
            "اختر نوع الحركة، أو اكتب كما تريد.",
            reply_markup=saved_markup(day, uid),
        )
        return

    if data.startswith("su:"):
        what = data.split(":", 1)[1]
        st = state_of(STORE.data, uid)
        cur = st.get("current") or {}
        scope = cur.get("scope") or {}
        if what == "home":
            await render_screen(query.message, uid, {"kind": "main"})
            return
        if what == "back":
            await go_back(query.message, uid)
            return
        if what == "edit":
            await render_screen(query.message, uid, days_edit_screen(scope, back=cur))
            return
        if what == "del":
            if not any(scope_counts(scope)):
                await query.message.reply_text(
                    period_delete_question(scope), reply_markup=summary_view_markup(scope))
                return
            await render_screen(query.message, uid,
                                {"kind": "period_delete", "scope": scope, "back": cur})
            return
        return

    if data.startswith("pd:"):
        what = data.split(":", 1)[1]
        st = state_of(STORE.data, uid)
        cur = st.get("current") or {}
        scope = cur.get("scope") or {}
        if what == "cancel":
            await go_back(query.message, uid)
            return
        if what == "yes":
            days, n_entries, n_errands = scope_counts(scope)
            for key in scope_days(scope):
                STORE.data.get("days", {}).pop(key, None)
            st.pop("pending", None)
            st["last_item"] = {}
            set_screen(uid, {"kind": "main"})
            await STORE.save()
            parts = [count_words(days, "يوم واحد", "يومين", "أيام", "يوم")]
            if n_entries:
                parts.append(items_words(n_entries))
            if n_errands:
                parts.append(errands_words(n_errands))
            await query.message.reply_text(
                f"✅ اتحذفت بيانات {scope.get('title') or 'الفترة'}: " + "، و".join(parts) + ".",
                reply_markup=main_inline())
            return
        return

    if data.startswith("dae:"):
        parts = data.split(":")
        day = parts[1]
        prev = prev_screen(uid)
        if len(parts) > 2 and parts[2]:
            if entry_by_id(day, parts[2]) is None:
                await query.message.reply_text("البند ده مش موجود.",
                                               reply_markup=screen_markup(day_edit_screen(day)))
                return
            await render_screen(query.message, uid,
                                entry_edit_screen(day, parts[2], back=prev))
            return
        await render_screen(query.message, uid, day_edit_screen(day, back=prev))
        return

    if data.startswith("dee:"):
        parts = data.split(":")
        day, eid = parts[1], parts[2]
        target = entry_by_id(day, eid)
        if target is None:
            await query.message.reply_text("البند ده مش موجود.",
                                           reply_markup=screen_markup(day_edit_screen(day)))
            return
        st = state_of(STORE.data, uid)
        st["pending"] = {"kind": "edit_last", "day": day, "entry_id": eid, "then": "day_edit"}
        await STORE.save()
        unit = {"min": "دقيقة", "hour": "ساعة", "day": "يوم"}.get(target.get("unit"), "جنيه")
        await query.message.reply_text(
            f"تعديل: {core.entry_line(target).lstrip('• ').strip()}\n"
            f"اكتب القيمة الجديدة ({unit}).",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "↩️ رجوع", callback_data=f"bk:{day}")]]))
        return

    if data.startswith("ded:"):
        parts = data.split(":")
        day, eid = parts[1], parts[2]
        if entry_by_id(day, eid) is None:
            await query.message.reply_text("البند ده مش موجود.",
                                           reply_markup=screen_markup(day_edit_screen(day)))
            return
        await render_screen(query.message, uid,
                            {"kind": "entry_delete", "day": day, "entry_id": eid,
                             "back": prev_screen(uid)})
        return

    if data.startswith("mnd:"):
        month = data.split(":", 1)[1]
        if not any(month_delete_counts(month)):
            await query.message.reply_text(
                month_delete_question(month),
                reply_markup=screen_markup({"kind": "months_delete",
                                            "back": {"kind": "summary"}}))
            return
        await render_screen(query.message, uid,
                            {"kind": "month_delete", "month": month,
                             "back": {"kind": "months_delete", "back": {"kind": "summary"}}})
        return

    if data.startswith("mndc:"):
        await go_back(query.message, uid)
        return

    if data.startswith("mndx:"):
        month = data.split(":", 1)[1]
        days, n_entries, n_errands = month_delete_counts(month)
        for key in [k for k in (STORE.data.get("days") or {}) if k.startswith(month)]:
            STORE.data["days"].pop(key, None)
        st = state_of(STORE.data, uid)
        st.pop("pending", None)
        st["last_item"] = {}
        set_screen(uid, {"kind": "main"})
        await STORE.save()
        parts = [count_words(days, "يوم واحد", "يومين", "أيام", "يوم")]
        if n_entries:
            parts.append(items_words(n_entries))
        if n_errands:
            parts.append(errands_words(n_errands))
        await query.message.reply_text(
            f"✅ اتحذفت بيانات شهر {month_label(month)}: " + "، و".join(parts) + ".",
            reply_markup=main_inline())
        return

    if data.startswith("dyd:"):
        day = data.split(":")[1]
        if not any(day_delete_counts(day)):
            await query.message.reply_text(
                day_delete_question(day),
                reply_markup=InlineKeyboardMarkup(nature_submenu(day, "work", []).inline_keyboard))
            return
        screen = {"kind": "day_delete", "day": day}
        if len(data.split(":")) > 2:
            screen["back"] = day_edit_screen(day, back=prev_screen(uid))
        await render_screen(query.message, uid, screen)
        return

    if data.startswith("dydc:"):
        await go_back(query.message, uid)
        return

    if data.startswith("dydx:"):
        day = data.split(":", 1)[1]
        n, m, nat = day_delete_counts(day)
        d = dt.date.fromisoformat(day)
        STORE.data.get("days", {}).pop(day, None)
        st = state_of(STORE.data, uid)
        st.pop("pending", None)
        st["last_item"] = {}
        set_screen(uid, {"kind": "main"})
        await STORE.save()
        parts = []
        if n:
            parts.append(items_words(n))
        if m:
            parts.append(errands_words(m))
        if nat:
            parts.append(f"نوع اليوم ({nat})")
        await query.message.reply_text(
            f"✅ اتحذفت بيانات يوم {core.fmt_day(d)}: " + "، و".join(parts) +
            ".\nاليوم بقى فاضي.",
            reply_markup=main_inline())
        return

    if data.startswith("erx:"):
        day = data.split(":", 1)[1]
        await render_screen(query.message, uid, {"kind": "errand_delete", "day": day})
        return

    if data.startswith("erxc:"):
        await go_back(query.message, uid)
        return

    if data.startswith("erxd:"):
        day = data.split(":", 1)[1]
        info = core.get_day(STORE.data, day)
        eid = cur_errand(day)
        name = core.errand_name_of(info, eid)
        entries = info.get("entries") or []
        keep = [e for e in entries if core.entry_errand(e, info) != eid]
        removed = len(entries) - len(keep)
        info["entries"] = keep
        info["errands"] = [e for e in core.day_errands(info) if e["id"] != eid]
        info["current_errand"] = ""
        st = state_of(STORE.data, uid)
        st.pop("pending", None)
        st["last_item"] = {}
        set_screen(uid, {"kind": "nature", "day": day, "key": "work", "path": []})
        await STORE.save()
        await query.message.reply_text(
            f"✅ اتحذفت مأمورية «{name}» و{removed} بند بتاعها.",
            reply_markup=InlineKeyboardMarkup(nature_submenu(day, "work", []).inline_keyboard))
        return

    if data.startswith("ern:"):
        await ask_errand_name(query.message, uid, data.split(":", 1)[1], new=True)
        return

    if data.startswith("er:"):
        parts = data.split(":")
        day, eid = parts[1], parts[2]
        info = core.get_day(STORE.data, day)
        if any(e["id"] == eid for e in core.day_errands(info)):
            info["current_errand"] = eid
            await STORE.save()
        await open_errand(query.message, uid, day)
        mark_inner(uid)
        return

    if data.startswith("natm:"):
        parts = data.split(":")
        day, key = parts[1], parts[2]
        item = NATURES.get(key) or {}
        set_screen(uid, {"kind": "nature", "day": day, "key": key, "path": []})
        await query.message.reply_text(f"{item.get('label', '')} — ما البنود؟",
                                       reply_markup=nature_submenu(day, key))
        return

    if data.startswith("bs:"):
        parts = data.split(":")
        day, eid, choice = parts[1], parts[2], parts[3]
        info = core.get_day(STORE.data, day)
        target = next((e for e in (info.get("entries") or []) if e.get("id") == eid), None)
        st = state_of(STORE.data, uid)
        st.pop("pending", None)
        if target is None:
            await query.message.reply_text("البونص ده مش موجود خلاص.",
                                           reply_markup=saved_markup(day, uid))
            return
        if choice == "p":
            target["state"] = "pending"
            target["pending_on"] = core.today_cairo().isoformat()
            text = (f"⏳ اتسجل معلّق: بونص {core.money(target.get('value'))} ج.\n"
                    "موجود في حساب المأمورية، ومش داخل الدخل ولا اللي في إيدك "
                    "لحد ما تأكد استلامه.")
        else:
            target.pop("state", None)
            target["received_on"] = core.today_cairo().isoformat()
            text = (f"✅ اتسجل مستلم: بونص {core.money(target.get('value'))} ج — "
                    "داخل الدخل.")
        st["last_item"] = {"kind": "entry", "day": day}
        await STORE.save()
        await query.message.reply_text(text, reply_markup=saved_markup(day, uid))
        return

    if data.startswith("pb:"):
        parts = data.split(":")
        day = parts[1]
        screen = {"kind": "bonus_pending", "day": day}
        if len(parts) > 3 and parts[2] and parts[3]:
            screen["scope"] = {"kind": "range", "start": parts[2], "end": parts[3],
                               "title": ""}
        await render_screen(query.message, uid, screen)
        return

    if data.startswith("pc:"):
        parts = data.split(":")
        day, eid = parts[1], parts[2]
        await render_screen(query.message, uid,
                            {"kind": "bonus_confirm", "day": day, "entry_id": eid})
        return

    if data.startswith("py:"):
        parts = data.split(":")
        day, eid = parts[1], parts[2]
        info = core.get_day(STORE.data, day)
        target = next((e for e in (info.get("entries") or []) if e.get("id") == eid), None)
        st = state_of(STORE.data, uid)
        st.pop("pending", None)
        if target is None:
            await query.message.reply_text("البونص ده مش موجود خلاص.",
                                           reply_markup=main_inline())
            return
        target.pop("state", None)
        target["received_on"] = core.today_cairo().isoformat()
        st["last_item"] = {"kind": "entry", "day": day}
        await STORE.save()
        await query.message.reply_text(
            f"✅ تم. بونص {core.money(target.get('value'))} ج بقى مستلم — "
            f"دخل في حساب يوم {core.fmt_day(dt.date.fromisoformat(day))}.",
            reply_markup=saved_markup(day, uid))
        return

    if data.startswith("pn:"):
        parts = data.split(":")
        day = parts[1]
        await render_screen(query.message, uid, {"kind": "bonus_pending", "day": day})
        return

    if data.startswith("bk:"):
        await go_back(query.message, uid, data.split(":", 1)[1])
        return

    if data.startswith("natb:"):
        parts = data.split(":", 3)
        await go_back(query.message, uid, parts[1] if len(parts) > 1 else None)
        return

    if data.startswith("nats:"):
        parts = data.split(":", 3)
        day, key, codepath = parts[1], parts[2], parts[3]
        if key not in NATURES:
            return
        codes = [x for x in codepath.split(".") if x]
        code = codes[-1]
        sub, _ = find_button(key, codes)
        if sub is None:
            await stale_reply(query.message)
            return
        if sub.get("action") == "errand":
            await open_errand(query.message, uid, day)
            return
        if sub.get("action") == "total":
            set_screen(uid, {"kind": "errand_total", "day": day})
            await STORE.save()
            await query.message.reply_text(
                errand_total_answer(STORE.data, day, cur_errand(day)),
                reply_markup=InlineKeyboardMarkup(errand_rows(day)))
            return
        if sub.get("action") == "menu":
            push_screen(uid, {"kind": "nature", "day": day, "key": key, "path": codes})
            await STORE.save()
            set_screen(uid, {"kind": "nature", "day": day, "key": key, "path": codes})
            await query.message.reply_text(f"{sub['label']} — ما البنود؟",
                                           reply_markup=nature_submenu(day, key, codes))
            return
        if sub.get("action") == "text":
            st = state_of(STORE.data, uid)
            st["pending"] = {"kind": "text", "day": day, "field": sub["field"],
                             "src": ".".join(codes)}
            mark_inner(uid)
            await STORE.save()
            await query.message.reply_text(sub.get("prompt", "اكتب النص."))
            return
        action = sub.get("action")
        if action == "arrival":
            st = state_of(STORE.data, uid)
            core.set_nature(STORE.data, day, key)
            st["pending"] = {"kind": "arrival", "day": day, "src": ".".join(codes)}
            mark_inner(uid)
            await STORE.save()
            await query.message.reply_text(
                "معاد الوصول: اكتب الساعة والدقيقة، مثال 9:45")
            return
        if action == "amount":
            st = state_of(STORE.data, uid)
            st["pending"] = {"kind": "amount", "type": sub["type"], "cat": None,
                             "day": day, "clause": sub.get("note", ""),
                             "src": ".".join(codes)}
            mark_inner(uid)
            await STORE.save()
            await query.message.reply_text("بكم؟")
            return
        if action == "entry":
            st = state_of(STORE.data, uid)
            core.set_nature(STORE.data, day, key)
            typ = sub.get("type")
            if sub.get("need_reason"):
                st["pending"] = {"kind": "deduction_amount", "day": day, "type": typ,
                                 "src": ".".join(codes)}
                mark_inner(uid)
                await STORE.save()
                await query.message.reply_text(f"{sub['label']} — بكم؟")
                return
            st["pending"] = {"kind": "amount", "type": typ, "cat": None,
                             "day": day, "clause": "", "src": ".".join(codes)}
            mark_inner(uid)
            await STORE.save()
            await query.message.reply_text(ASK.get(typ, "بكم؟"))
            return
        if action == "transport":
            st = state_of(STORE.data, uid)
            core.set_nature(STORE.data, day, key)
            st["pending"] = {"kind": "transport", "day": day,
                             "note": sub.get("note") or "مواصلات",
                             "dir": sub.get("dir") or "",
                             "transport": sub.get("dir") is not None,
                             "src": ".".join(codes)}
            mark_inner(uid)
            await STORE.save()
            label = sub.get("label") or "مواصلات"
            if sub.get("dir"):
                await query.message.reply_text(
                    f"{label}: اكتب المبلغ، أو اكتب كل توصيلة وتكلفتها في سطر.")
            else:
                await query.message.reply_text(
                    f"{sub.get('note') or 'مواصلات'}.\n"
                    "اكتب المبلغ ووصف المصروف، مثال: 60 ج حواواشي.")
            return
        core.set_nature(STORE.data, day, key, code)
        await STORE.save()
        d = dt.date.fromisoformat(day)
        extra = "\nالمأمورية دون أي تكلفة على اليوم." if code == "errand" else ""
        await query.message.reply_text(
            f"تم التسجيل: {core.nature_label(STORE.data, day)} — {core.fmt_day(d)}{extra}\n"
            "اختر نوع الحركة، أو اكتب كما تريد.",
            reply_markup=saved_markup(day, uid),
        )
        return

    if data.startswith("nat:"):
        parts = data.split(":")
        day, key = parts[1], parts[2]
        if key not in NATURES:
            return
        if NATURES[key]["subs"]:
            push_screen(uid, {"kind": "nature", "day": day, "key": key, "path": []})
            await STORE.save()
            set_screen(uid, {"kind": "nature", "day": day, "key": key, "path": []})
            await query.message.reply_text(f"{NATURES[key]['label']} — ما البنود؟",
                                           reply_markup=nature_submenu(day, key))
            return
        core.set_nature(STORE.data, day, key)
        if key == "absent" and not any(
                e.get("type") == core.ABSENCE
                for e in (STORE.data.get("days", {}).get(day) or {}).get("entries") or []):
            state_of(STORE.data, uid)["pending"] = {"kind": "absence_days", "day": day}
        await STORE.save()
        d = dt.date.fromisoformat(day)
        extra = "" if key != "absent" else "\n" + absence_question(day)
        await query.message.reply_text(
            f"تم تسجيل: {NATURES[key]['label']} — {core.fmt_day(d)}\n"
            "اختر نوع الحركة، أو اكتب كما تريد." + extra,
            reply_markup=saved_markup(day, uid),
        )
        return

    if data.startswith("law:"):
        key = data.split(":", 1)[1]
        if key in LAW:
            mark_inner(uid)
            await STORE.save()
            if key in FACTS and facts_answer(key) is None:
                await query.message.reply_text(
                    "الرقم اللي عندي محتاج مراجعة، بسأل وأرد عليك. مش هأديك رقم قديم.")
            else:
                await query.message.reply_text(law_answer(key))
        return

    if data.startswith("q:"):
        parts = data.split(":")
        day = parts[1]
        st0 = state_of(STORE.data, uid)
        if not st0.get("nav"):
            push_screen(uid, day_screen(day))
        typ = parts[2]
        cat = parts[3] if len(parts) > 3 else "-"
        st = state_of(STORE.data, uid)
        st["pending"] = {"kind": "amount", "type": typ,
                         "cat": None if cat in ("-", "") else cat,
                         "day": day, "clause": ""}
        await STORE.save()
        await query.message.reply_text(ASK.get(typ, "بكام؟"))
        return

    if data.startswith("v:"):
        day = data.split(":", 1)[1]
        await query.message.reply_text(
            core.day_summary(STORE.data, day),
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("↩️ امسح آخر حركة", callback_data=f"del:{day}")]]),
        )
        return

    if data.startswith("del:"):
        day = data.split(":", 1)[1]
        entries = STORE.data.get("days", {}).get(day, {}).get("entries", [])
        if not entries:
            await query.message.reply_text("مفيش حركات في اليوم ده.")
            return
        removed = entries.pop()
        await STORE.save()
        await query.message.reply_text("🗑️ اتشالت: " + core.entry_line(removed))
        return

    if data.startswith("ct:"):
        choice = data.split(":", 1)[1]
        st = state_of(STORE.data, uid)
        pending = st.get("pending") or {}
        items = pending.get("items") or []
        if not items:
            await query.message.reply_text("مفيش سؤال مفتوح.")
            return
        item = items.pop(0)
        if choice == "skip":
            if items:
                st["pending"] = {"items": items}
                await STORE.save()
                await ask_next_question(update.effective_chat, uid)
            else:
                st.pop("pending", None)
                await STORE.save()
            await query.message.reply_text("تمام، سيبته.")
            return
        day = item.get("day") or core.today_cairo().isoformat()
        clause = item.get("clause", "") or ""
        note = core.desc_of(clause) or clause[:120]
        if choice == "errand":
            typ, cat, eid = core.EXPENSE, "errand", cur_errand(day)
        elif choice == "transport":
            typ, cat, eid = core.EXPENSE, "work", ""
        elif choice == "home":
            typ, cat, eid = core.EXPENSE, "home", ""
        elif choice in ("expense", "income", "bonus", "deduction"):
            typ, cat, eid = choice, ("other" if choice == core.EXPENSE else None), ""
        else:
            typ, cat, eid = choice, None, ""
        entry = {
            "id": "e-" + os.urandom(4).hex(),
            "type": typ,
            "cat": cat,
            "value": item.get("amount"),
            "unit": "money",
            "note": note[:120],
            "src": "",
            "errand": eid,
            "at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        core.add_entries(STORE.data, day, [entry])
        if items:
            st["pending"] = {"items": items}
        else:
            st.pop("pending", None)
        await STORE.save()
        if choice == "errand":
            set_screen(uid, {"kind": "nature", "day": day, "key": "work", "path": ["errand"]})
            st["last_item"] = {"kind": "entry", "day": day}
            await STORE.save()
            await query.message.reply_text(
                f"✅ مصروف المأمورية: {core.money(entry['value'])} ج — {entry['note']}",
                reply_markup=InlineKeyboardMarkup(errand_rows(day)))
        else:
            await query.message.reply_text(entries_saved_text(dt.date.fromisoformat(day), [entry]),
                                           reply_markup=saved_markup(day, uid))
        if items:
            await ask_next_question(update.effective_chat, uid)
        return

    if data.startswith("st:set:"):
        key = data.split(":", 2)[2]
        st = state_of(STORE.data, uid)
        st["pending"] = {"kind": "setting", "key": key}
        await STORE.save()
        labels = dict(core.MONEY_SETTINGS)
        if key == "shift_start":
            await query.message.reply_text("اكتب معاد بداية العمل، مثلاً 9:30")
        elif key == "overtime_start":
            await query.message.reply_text("اكتب الساعة اللي بعدها يبدأ الأوفر تايم، مثلاً 18:00")
        else:
            await query.message.reply_text(f"اكتب قيمة {labels.get(key, key)} بالأرقام.")
        return

    if data.startswith("sm:"):
        what = data.split(":", 1)[1]
        today = core.today_cairo()
        if what == "back":
            # الزرار ده من رسايل قديمة: بيمشي في نفس مسار الرجوع الجديد
            await go_back(query.message, uid)
            return
        if what == "edit":
            await render_screen(query.message, uid,
                                {"kind": "days_edit", "back": {"kind": "summary"}})
            return
        if what == "mdel":
            await render_screen(query.message, uid,
                                {"kind": "months_delete", "back": {"kind": "summary"}})
            return
        if what == "day":
            scope = scope_day(selected_day(STORE.data, uid).isoformat())
            await render_screen(query.message, uid, summary_view_screen(scope))
        elif what == "week":
            await render_screen(query.message, uid, summary_view_screen(scope_week(today)))
        elif what == "month":
            await render_screen(query.message, uid, summary_view_screen(scope_month(today)))
        elif what == "pay":
            await render_screen(query.message, uid, summary_view_screen(scope_pay(today)))
        elif what == "pdf":
            try:
                blob = pdfmake.build_pdf(STORE.data, today.year, today.month)
            except Exception as exc:  # noqa: BLE001
                log.exception("pdf failed: %s", exc)
                await query.message.reply_text("مش قادر أعمل الـ PDF دلوقتي.")
                return
            cur_scope = (state_of(STORE.data, uid).get("current") or {}).get("scope") \
                or scope_month(today)
            await query.message.reply_document(
                document=io.BytesIO(blob),
                filename=f"salary-{today.year}-{today.month:02d}.pdf",
                caption=f"📄 كشف شهر {today.month}/{today.year}",
                reply_markup=summary_view_markup(cur_scope),
            )
        return

    log.info("unhandled callback %r", data)
    await query.message.reply_text(
        "الزرار ده قديم أو مش معروف — دي القائمة الحالية:",
        reply_markup=main_inline())


# ---------------------------------------------------------------------------
# صفحة الصحة (Render محتاج بورت مفتوح)
# ---------------------------------------------------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", LAW_ORIGIN)
        self.send_header("Access-Control-Allow-Headers", "X-Law-Key, Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", LAW_ORIGIN)
        self.send_header("Access-Control-Allow-Headers", "X-Law-Key, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = (self.path or "").split("?")[0]
        if path == "/law/flags":
            if not law_key():
                return self._json(503, {"ok": False, "error": "law routes off: LAW_KEY_SECRET not set"})
            if not law_key_ok(self.headers.get("X-Law-Key", "")):
                return self._json(403, {"ok": False, "error": "bad key"})
            if not STORE.ready:
                return self._json(503, {"ok": False, "error": "ledger unavailable"})
            op = law_open()
            return self._json(200, {"ok": True, "open": len(op), "flags": op})
        store = "store=unavailable" if not STORE.ready else ("store=on" if STORE.remote else "store=off")
        up_min = int((time.time() - STARTED_AT) / 60)
        body = (f"salary bot is alive | {store} | "
                f"days={len(STORE.data.get('days', {}))} | up={up_min}m").encode()
        self.send_response(200 if STORE.ready else 503)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = (self.path or "").split("?")[0]
        if path != "/law/answer":
            return self._json(404, {"ok": False, "error": "not found"})
        if not law_key():
            return self._json(503, {"ok": False, "error": "law routes off: LAW_KEY_SECRET not set"})
        if not law_key_ok(self.headers.get("X-Law-Key", "")):
            return self._json(403, {"ok": False, "error": "bad key"})
        if not STORE.ready:
            return self._json(503, {"ok": False, "error": "ledger unavailable"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            payload = json.loads((self.rfile.read(n) or b"{}").decode() or "{}")
        except Exception:  # noqa: BLE001
            return self._json(400, {"ok": False, "error": "bad json"})
        res = law_close(payload.get("id", ""), payload.get("question", ""),
                        payload.get("answer", ""), dry=bool(payload.get("dry_run")))
        if res.get("ok") and not res.get("dry_run"):
            try:
                res["saved"] = save_now()
            except Exception as exc:  # noqa: BLE001
                res["saved"] = False
                res["save_error"] = repr(exc)[:200]
        return self._json(200 if res.get("ok") else 400, res)

    def log_message(self, *args):
        pass


# ---------------------------------------------------------------------------
# تشخيص مؤقت: بيسجل كل رسالة داخلة، حالة البوت وقتها، وكل رد خارج
# ---------------------------------------------------------------------------
_DIAG_OUT: list = []


def prompt_markup(text, markup, day: str = ""):
    """أي رسالة بتسأل لازم يكون معاها زرار رجوع. مفيش سؤال من غير مخرج."""
    t = text or ""
    if "؟" not in t and "اكتب" not in t and "اختار" not in t:
        return markup
    if markup is not None:
        return markup          # عنده أزرار خلاص (قائمة أو كيبورد تحت)
    st = state_of(STORE.data, OWNER_ID)
    d = day or st.get("selected_day") or core.today_cairo().isoformat()
    return InlineKeyboardMarkup([[InlineKeyboardButton("↩️ رجوع", callback_data=f"bk:{d}")]])


def diag_add(kind: str, **fields) -> None:
    try:
        ring = STORE.data.get("diag")
        if not isinstance(ring, list):
            ring = []
        entry = {"ts": dt.datetime.now().isoformat(timespec="seconds"), "k": kind}
        entry.update(fields)
        # مسار الرجوع وقت الضغطة: الشاشات بالترتيب
        try:
            hist = STORE.data.get("state", {})
            uid = OWNER_ID
            trail = (hist.get(str(uid)) or {}).get("hist") or []
            entry.setdefault("hist", [
                (h.get("kind") or "") + ("." + ".".join(h.get("path") or [])
                                         if (h or {}).get("path") else "")
                for h in trail[-8:]])
        except Exception:  # noqa: BLE001
            pass
        STORE.data["diag"] = (ring + [entry])[-40:]
    except Exception:  # noqa: BLE001
        log.exception("diag_add failed")


def install_diag() -> None:
    """بيلف ردود البوت عشان تتسجل."""
    from telegram import Chat as _Chat, Message as _Message

    if getattr(_Message, "_diag_on", False):
        return
    orig_reply = _Message.reply_text

    async def reply(self, text=None, *a, **kw):
        _DIAG_OUT.append((text or "")[:200])
        kw["reply_markup"] = prompt_markup(text, kw.get("reply_markup"))
        return await orig_reply(self, text, *a, **kw)

    _Message.reply_text = reply
    orig_send = _Chat.send_message

    async def send(self, text=None, *a, **kw):
        _DIAG_OUT.append((text or "")[:200])
        kw["reply_markup"] = prompt_markup(text, kw.get("reply_markup"))
        return await orig_send(self, text, *a, **kw)

    _Chat.send_message = send
    _Message._diag_on = True
    log.info("diagnostics on")


async def _diag_run(kind, update, context, fn) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    st = state_of(STORE.data, uid)
    day = st.get("selected_day") or ""
    _DIAG_OUT.clear()
    try:
        await fn(update, context)
    finally:
        try:
            diag_add(
                kind,
                text=(getattr(update.effective_message, "text", "") or "")[:160],
                cb=(update.callback_query.data if update.callback_query else "")[:60],
                pending=(st.get("pending") or {}).get("kind") or "",
                where=st.get("where") or "",
                day=day,
                errand=(core.errand_name_of(STORE.data.get("days", {}).get(day) or {},
                                            cur_errand(day)) if day else ""),
                out=list(_DIAG_OUT)[-3:],
            )
            await STORE.save()
        except Exception:  # noqa: BLE001
            log.exception("diag failed")


async def store_unavailable(update) -> None:
    msg = getattr(update, "effective_message", None)
    cq = getattr(update, "callback_query", None)
    if cq is not None:
        try:
            await cq.answer()
        except Exception:
            pass
    if msg is not None:
        if owner_only(update):
            await msg.reply_text(STORE_UNAVAILABLE_REPLY)
        else:
            await deny(update)


async def require_store(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if STORE.ready or not getattr(update, "effective_message", None):
        return
    if owner_only(update):
        try:
            await STORE.load()
            return
        except StoreUnavailable:
            pass
    await store_unavailable(update)
    raise ApplicationHandlerStop


async def on_error(update, context) -> None:
    """أي استثناء بيتسجل في التشخيص، والمستخدم بياخد رد بدل السكوت."""
    err = context.error if context is not None else None
    if isinstance(err, StoreUnavailable):
        await store_unavailable(update)
        return
    if "Conflict" in type(err).__name__:
        POLL_CONFLICT["hit"] = True
        # Normal during a Render handover. No data update arrived from Telegram.
        # Don't race the instance shutting down just to persist a diagnostics line.
        log.warning("Telegram polling overlap; skipping ledger write")
        return
    # خطأ شبكة قبل ما أي تحديث يوصل: تيليجرام نفسه بيرجع 502 لحظة، والبوت بيعيد
    # المحاولة لوحده بعد ثانية. مش عطل في حاجة عندنا، فمش بياخد سطر في سجل
    # التشخيص (اللي بيتقري كل ليلة) — بيتسجل في لوج ريندر بس.
    if type(err).__name__ in ("NetworkError", "TimedOut", "RetryAfter") \
            and getattr(update, "effective_message", None) is None:
        log.warning("telegram network hiccup, auto-retried: %r", err)
        return
    tb = ""
    try:
        import traceback as _tb
        tb = "".join(_tb.format_exception(type(err), err, err.__traceback__))[-900:]
    except Exception:  # noqa: BLE001
        pass
    _cb = update.callback_query if update is not None else None
    diag_add("error", err=repr(err)[:300], tb=tb,
             upd=type(update).__name__ if update is not None else "none",
             uid=(update.effective_user.id if getattr(update, "effective_user", None) else 0),
             cb=(_cb.data if _cb else ""))
    try:
        await STORE.save()
    except Exception:  # noqa: BLE001
        log.exception("diag save failed")
    log.error("handler error: %r", err)
    try:
        msg = getattr(update, "effective_message", None) if update is not None else None
        if msg is not None:
            await msg.reply_text("حصلت مشكلة في السطر ده. جرب تاني، أو اختار من الأزرار.")
    except Exception:  # noqa: BLE001
        log.exception("error reply failed")


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _diag_run("text", update, context, _on_text)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _diag_run("cb", update, context, _on_callback)


def start_health_server() -> None:
    port = int(os.getenv("PORT", "8080"))
    try:
        server = HTTPServer(("0.0.0.0", port), HealthHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("health page on port %s", port)
    except OSError as exc:
        log.warning("health page not started (%s) - bot still works", exc)


async def post_init(app: Application) -> None:
    install_diag()
    try:
        asyncio.create_task(lawout_loop())
        log.info("lawout loop started")
    except Exception:  # noqa: BLE001
        log.exception("lawout loop not started")
    await app.bot.set_my_commands([
        BotCommand("start", "ابدأ"),
        BotCommand("today", "اليوم"),
        BotCommand("summary", "ملخص"),
        BotCommand("settings", "الإعدادات"),
        BotCommand("help", "مساعدة"),
    ])


def build_app():
    """نسخة جديدة من الـ Application، عشان كل محاولة تبدأ نضيفة."""
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(TypeHandler(Update, require_store), group=-1)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("pick", cmd_pick))
    app.add_handler(CommandHandler("law", cmd_law))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(on_error)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app


POLL_CONFLICT = {"hit": False}


def run_with_retry(build=None, run=None, sleep=None, max_attempts: int = 20) -> None:
    """تيليجرام بيرفض الـ polling لو نسخة قديمة لسه بتسحب التحديثات وقت النشر.

    بدل ما البوت يموت ويسكت، بنعيد المحاولة بنسخة جديدة كل شوية.
    """
    build = build or build_app
    run = run or (lambda app: app.run_polling(allowed_updates=Update.ALL_TYPES))
    sleep = sleep or time.sleep
    for attempt in range(1, max_attempts + 1):
        app = build()
        POLL_CONFLICT["hit"] = False
        try:
            run(app)
            if not POLL_CONFLICT["hit"]:
                return
            log.warning("الـ polling وقف بسبب Conflict (محاولة %s) — إعادة بعد 10 ثواني", attempt)
            sleep(10)
            continue
        except Exception as exc:  # noqa: BLE001
            if "Conflict" not in type(exc).__name__ and "Conflict" not in str(exc):
                raise
            log.warning("تيليجرام رفض الـ polling (محاولة %s) — إعادة المحاولة بعد 10 ثواني", attempt)
            sleep(10)
    raise RuntimeError("polling conflict: استنفدت المحاولات")


def repair_known_rows() -> list[str]:
    """تصحيح بنود اتسجلت غلط قبل ما البارس يتصلّح. بيرجع اللي اتغير.

    «صرفت يوم الجمعة 80 ج كبده» اتسجلت 1 ج، لآن كلمة «يوم» كانت بتتقري رقم.
    الشرط مقيّد باليوم والمبلغ والكلام، فمش بيلمس أي بند تاني، ولو اتصلّح خلاص مش بيلاقي حاجة.
    """
    fixes = []
    day = (STORE.data.get("days") or {}).get("2026-12-18") or {}
    for e in day.get("entries") or []:
        note = e.get("note") or ""
        if (e.get("type") == core.EXPENSE
                and abs(float(e.get("value") or 0) - 1.0) < 0.001
                and "كبده" in note and "80" in note):
            e["value"] = 80.0
            e["unit"] = "money"
            fixes.append(e.get("id") or "?")
    # سؤال المبلغ اللي اتفتح غلط: الغياب مش جزاء، السبت يومين
    for st in (STORE.data.get("state") or {}).values():
        p = (st or {}).get("pending") or {}
        if (p.get("kind") == "amount" and p.get("type") == core.DEDUCTION
                and p.get("day") == "2026-12-19" and "جزاء" in (p.get("clause") or "")):
            st.pop("pending", None)
            fixes.append("pending-deduction-2026-12-19")
    return fixes


def main() -> None:
    STORE.require_durable = True
    try:
        asyncio.run(STORE.load())
    except StoreUnavailable:
        log.error("Redis ledger unavailable; updates and saves are blocked until it loads")

    try:
        fixed = repair_known_rows()
        if fixed:
            asyncio.run(STORE.save())
            log.info("repaired mis-parsed expense rows: %s -> 80 on 2026-12-18", fixed)
    except Exception:  # noqa: BLE001
        log.exception("repair failed")

    start_health_server()
    log.info("salary bot is running")
    run_with_retry()




# --------------------------------------------------------------------------
# أسئلة المجاميع (محلية هنا عشان متبقاش محتاجة تحديث core)
# --------------------------------------------------------------------------
_Q_WORDS = ["كام", "مجموع", "الحساب", "اجمالي", "قد ايه", "فاضل", "باقي", "توتال"]


_FREE_ROUTES = (
    (("بونص الوجبه", "بونص وجبه", "بونص الوجبة", "وجبه", "وجبة"), "meal_bonus"),
    (("اكراميه", "إكرامية"), "gratuity"),
    (("عهده", "عهدة"), "custody"),
    (("سلفه", "سلفة", "سلفت"), "advance"),
    (("جزاء", "خصم", "خصموا"), "deduction"),
    (("بونص",), "bonus"),
    (("مواصلات", "تاكسي", "اتوبيس", "أتوبيس", "مترو", "بنزين", "مشروع", "توك توك"), "transport"),
    (("تاخير", "تأخير", "اتاخرت", "اتأخرت", "تأخرت"), "lateness"),
    (("اذن", "إذن"), "permission"),
    (("اوفر", "أوفر", "اضافي", "إضافي", "وقت اضافي"), "overtime"),
)

_FREE_KIND = {
    "meal_bonus": ("income", "بونص الوجبة", "errand.meal_bonus"),
    "gratuity": ("income", "إكرامية", "errand.gratuity"),
    "custody": ("custody", "عهدة", "errand.custody"),
    "advance": ("advance", "سلفة", "advance"),
    "deduction": ("deduction", "جزاء", "deduction"),
    "bonus": ("bonus", "بونص", "errand.bonus"),
    "transport": ("expense", "مواصلات", "transport"),
    "lateness": ("lateness", "تأخير", "lateness"),
    "permission": ("permission", "إذن", "permission"),
    "overtime": ("overtime", "وقت إضافي", "overtime"),
}


def free_kind(text: str) -> str:
    """بيحدد البند من كلامه نفسه."""
    n = core.norm(text or "")
    for words, kind in _FREE_ROUTES:
        if any(core.norm(w) in n for w in words):
            return kind
    return ""


def free_entry(day: str, text: str):
    """بيبني بند من جملة حرة: (entry, kind) أو (None, "") لو مش واضح."""
    kind = free_kind(text)
    # A cash verb followed by an amount names a transaction, not hours or a
    # menu label mentioned later in its description.
    plain = re.fullmatch(r"(صرفت|دفعت|اشتريت|قبضت|استلمت|كسبت)\s+(\d+(?:[.,٫]\d+)?)(?:\s+([^\n]+))?", text.strip())
    if plain and kind in ("", "transport", "overtime"):
        verb, number, note = plain.groups()
        typ = core.EXPENSE if verb in ("صرفت", "دفعت", "اشتريت") else core.INCOME
        note = (note or "").strip()
        value = core._to_float(number.translate(core._AR_DIGITS).replace("٫", "."))
        if 0 < value < float("inf") and not core.day_hint(text, core.today_cairo()):
            return {"id": "e-" + os.urandom(4).hex(), "type": typ,
                    "cat": core._expense_cat(note) if typ == core.EXPENSE else None,
                    "value": value, "unit": "money", "note": note,
                    "src": "named_cash", "at": dt.datetime.now().isoformat(timespec="seconds")}, ""
    if not kind:
        return None, ""
    typ_key, label, src = _FREE_KIND[kind]
    typ = {"expense": core.EXPENSE, "income": core.INCOME, "custody": core.CUSTODY,
           "advance": core.ADVANCE, "deduction": core.DEDUCTION, "bonus": core.BONUS,
           "lateness": core.LATENESS, "permission": core.PERMISSION,
           "overtime": core.OVERTIME}[typ_key]
    val = core.find_value(text, typ)[0]
    if val is None:
        return None, kind
    note = core.desc_of(text) or label
    eid = ""
    if kind in ("meal_bonus", "gratuity", "custody", "bonus"):
        eid = cur_errand(day)
    if kind == "transport":
        eid = ""
    entry = {
        "id": "e-" + os.urandom(4).hex(),
        "type": typ,
        "cat": "work" if kind == "transport" else ("errand" if kind in
                                                   ("meal_bonus", "gratuity", "custody", "bonus") else None),
        "value": val,
        "unit": core.UNIT.get(typ, "money"),
        "note": note[:120],
        "src": src,
        "errand": eid,
        "at": dt.datetime.now().isoformat(timespec="seconds"),
    }
    return entry, kind


_ERRAND_TOTAL_WORDS = ("مجموع", "حساب", "صرفت", "تكلفه", "تكلفة", "اجمالي", "إجمالي")


def existing_match(day: str, typ: str, value: float, note: str = "", cat: str = None,
                   dirn: str = None):
    """نفس البند بنفس المبلغ على نفس اليوم؟ (نوع + مبلغ + وصف + اتجاه)"""
    n = core.norm(note or "")
    for e in STORE.data.get("days", {}).get(day, {}).get("entries") or []:
        if e.get("type") != typ:
            continue
        try:
            if abs(float(e.get("value") or 0) - float(value)) > 0.001:
                continue
        except (TypeError, ValueError):
            continue
        if cat is not None and (e.get("cat") or "") != (cat or ""):
            continue
        if dirn is not None and (e.get("dir") or "") != dirn:
            continue
        if n and core.norm(e.get("note") or "") != n:
            continue
        return e
    return None


def dup_text(dup) -> str:
    when = (dup.get("at") or "")[11:16]
    return (f"⚠️ الرقم ده متسجل قبل كده النهارده: "
            f"{core.entry_line(dup).lstrip('• ').strip()} ({when}).\n"
            "مش هسجله تاني.")


def is_errand_total_question(text: str) -> bool:
    """«مجموع المأمورية» / «حساب المأمورية كام» — سؤال عن حساب المأمورية نفسها."""
    raw = (text or "").strip()
    n = core.norm(raw)
    if any(ch.isdigit() for ch in raw):
        return False
    if "ماموريه" not in n and "مأمورية" not in raw:
        return False
    return any(core.norm(w) in n for w in _ERRAND_TOTAL_WORDS)


def errand_item_line(e) -> str:
    """سطر بند جوه بيان المأمورية: الاسم اللي هو كتبه، والسعر."""
    typ = e.get("type")
    v = core.money(e.get("value"))
    note = (e.get("note") or "").strip()
    if typ == core.EXPENSE:
        base = f"مأمورية {v} ج"
    elif typ == core.BONUS:
        base = f"بونص {v} ج"
    elif typ == core.INCOME:
        base = f"{note or 'دخل'} {v} ج"
    elif typ == core.CUSTODY:
        base = f"عهدة {v} ج"
    else:
        base = f"{core.LABELS.get(typ, 'بند')} {v} ج"
    if typ == core.BONUS and core.is_pending(e):
        return "• " + base + " ⏳ معلّق"
    if note and typ != core.INCOME:
        base += f" — {note}"
    return "• " + base


def errand_detail(ledger, day: str, eid: str) -> str:
    """بيان مأمورية واحدة: كل بند بسعره، وكل رقم في الحساب مصدره ظاهر."""
    info = ledger.get("days", {}).get(day) or {}
    name = core.errand_name_of(info, eid) or "مأمورية"
    t = core.errand_totals(ledger, day, eid)
    d = dt.date.fromisoformat(day)
    errands = core.day_errands(info)
    entries = info.get("entries") or []
    lines = [f"🧾 حساب المأمورية: {name} — {core.fmt_day(d)}", ""]

    items = [e for e in entries if core.entry_errand(e, info) == eid]
    received = [e for e in items
                if not (e.get("type") == core.BONUS and core.is_pending(e))]
    pending = [e for e in items
               if e.get("type") == core.BONUS and core.is_pending(e)]
    if received:
        lines.append("البنود:")
        lines += [errand_item_line(e) for e in received]
        lines.append("")

    rides = [e for e in entries
             if e.get("type") == core.EXPENSE
             and (e.get("cat") or "") != "errand"
             and (e.get("cat") == "work" or (e.get("src") or "").startswith("transport"))]
    if t["transport"] and rides:
        lines.append("مواصلات اليوم (محسوبة في الحساب):")
        for direction, label in (("out", "مواصلات — رايح"),
                                 ("back", "مواصلات — مروح"),
                                 ("", "قديمة من غير اتجاه")):
            group = [e for e in rides if
                     (e.get("dir") if e.get("dir") in ("out", "back") else "") == direction]
            if group:
                subtotal = sum(float(e.get("value") or 0) for e in group)
                lines.append(f"{label} ({core.money(subtotal)} ج):")
                lines += [_ride_line(e) for e in group]
        lines.append(f"مجموع المواصلات: {core.money(t['transport'])} ج")
        lines.append("")
    elif len(errands) > 1:
        lines.append("فيه أكتر من مأمورية النهاردة — مواصلات اليوم متحسبتش هنا.")
        lines.append("")

    inn = t["bonus"] + t["gratuity"] + t["meal"]
    out = t["expense"] + t["transport"]
    parts_in = []
    if t["bonus"]:
        parts_in.append(f"بونص {core.money(t['bonus'])}")
    if t["gratuity"]:
        parts_in.append(f"إكرامية {core.money(t['gratuity'])}")
    if t["meal"]:
        parts_in.append(f"بونص الوجبة {core.money(t['meal'])}")
    parts_out = []
    if t["expense"]:
        parts_out.append(f"مأمورية {core.money(t['expense'])}")
    if t["transport"]:
        parts_out.append(f"مواصلات {core.money(t['transport'])}")

    lines.append("الحساب:")
    lines.append(f"اللي دخل: {core.money(inn)} ج"
                 + (f" ({' + '.join(parts_in)})" if parts_in else ""))
    lines.append(f"اللي خرج: {core.money(out)} ج"
                 + (f" ({' + '.join(parts_out)})" if parts_out else ""))
    net = inn - out
    lines.append(f"الصافي: {'زيادة' if net >= 0 else 'ناقص'} {core.money(abs(net))} ج")
    if t["custody"]:
        lines.append(f"عهدة: {core.money(t['custody'])} ج (مش مصروف ولا دخل)")
    if pending:
        total_p = sum(float(e.get("value") or 0) for e in pending)
        lines.append("")
        pending_label = f"⏳ بونص المأمورية {core.money(total_p)} ج لسه معلّق"
        if any((e.get("src") or "") == "errand.meal_bonus" for e in received):
            pending_label += "، وده غير بونص الوجبة"
        lines.append(pending_label + "، ومش داخل في الدخل ولا الصافي.")
        if len(pending) > 1:
            for e in pending:
                lines.append(f"   • {core.money(e.get('value'))} ج")
    if not items and not t["transport"] and not t["custody"]:
        lines.append("")
        lines.append("مفيش بنود متسجلة على المأمورية دي لسه.")
    return "\n".join(lines)


def errand_total_answer(ledger, day: str, eid: str = "", text: str = "") -> str:
    """حساب المأمورية: واحدة بالاسم، أو ليستة لو فيه أكتر من واحدة ومحدش اتسمى."""
    info = ledger.get("days", {}).get(day) or {}
    errands = core.day_errands(info)
    if not errands:
        return ("مفيش مأمورية متسجلة على اليوم ده.\n"
                "اكتب اسم المأمورية الأول من زرار مأمورية، وأنا أحسبلك حسابها.")
    if text:
        n = core.norm(text)
        for er in errands:
            if core.norm(er["name"]) and core.norm(er["name"]) in n:
                return errand_detail(ledger, day, er["id"])
    if eid:
        return errand_detail(ledger, day, eid)
    if len(errands) == 1:
        return errand_detail(ledger, day, errands[0]["id"])
    d = dt.date.fromisoformat(day)
    lines = [f"🧾 عندك {len(errands)} مأموريات في {core.fmt_day(d)}:", ""]
    for er in errands:
        t = core.errand_totals(ledger, day, er["id"])
        net = core.errand_net(t)
        lines.append(f"• {er['name']}: مصروف {core.money(t['expense'])} ج، "
                     f"دخل {core.money(t['bonus'] + t['gratuity'] + t['meal'])} ج، "
                     f"الصافي {'زيادة' if net >= 0 else 'ناقص'} {core.money(abs(net))} ج")
    left = core.unattributed_transport(ledger, day)
    if left:
        lines.append(f"• مواصلات مش منسوبة لمأمورية: {core.money(left)} ج")
    lines.append("")
    lines.append("اكتب «حساب مأمورية <الاسم>» لتفصيل واحدة.")
    return "\n".join(lines)


def parse_question(text, today):
    n = core.norm(text)
    if not any(core.norm(w) in n for w in _Q_WORDS):
        return None
    typ, _cat = core.detect_type(text)
    if typ and core._NUM.search(n):
        return None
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
    return {"scope": scope, "day": core.day_hint(text, today), "metric": metric}


def answer_totals(ledger, q, today):
    if q["scope"] == "week":
        return core.week_total_answer(ledger, today, q["metric"])
    if q["scope"] == "month":
        start, end = core.month_bounds(today)
        if q["metric"] == "spend":
            t = core.range_totals(ledger, start, end)
            return f"خرج الشهر: {core.money(t[core.EXPENSE])} ج"
        if q["metric"] == "income":
            t = core.range_totals(ledger, start, end)
            return f"دخل الشهر: {core.money(t[core.INCOME] + t[core.BONUS])} ج"
        return core.range_summary(ledger, start, end, f"شهر {today.month}/{today.year}")
    day = q.get("day") or today
    t = core.day_totals(ledger, day.isoformat())
    head = (f"{core.fmt_day(day)}\n"
            f"خرج: {core.money(t[core.EXPENSE])} ج\n"
            f"دخل: {core.money(t[core.INCOME] + t[core.BONUS])} ج")
    if q["metric"] in ("spend", "income"):
        return head
    return head + "\n\n" + core.day_summary(ledger, day.isoformat())


if __name__ == "__main__":
    main()
