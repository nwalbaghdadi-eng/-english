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
import io
import json
import logging
import os
import re
import threading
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
    filters,
)

import core
import pdfmake

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("salary")

OWNER_ID = int(os.getenv("OWNER_ID", "8211631693"))
LOCAL_COPY = "/tmp/salary_ledger.json"

BTN_LOG = "📝 سجل"
BTN_TODAY = "📅 اليوم"
BTN_PICK = "🗓 اختر يوم"
BTN_SUMMARY = "📊 ملخص"
BTN_SETTINGS = "⚙️ الإعدادات"
BTN_LAW = "⚖️ قانون العمل"

def menu(today=None) -> ReplyKeyboardMarkup:
    """الصف الرئيسي: سجل / اختار يوم / ملخص / الإعدادات / قانون العمل."""
    return ReplyKeyboardMarkup(
        [[KeyboardButton(BTN_LOG), KeyboardButton(BTN_PICK), KeyboardButton(BTN_SUMMARY)],
         [KeyboardButton(BTN_SETTINGS), KeyboardButton(BTN_LAW)]],
        resize_keyboard=True,
    )


# أنواع اليوم. كل نوع معاه ليستة subs فاضية دلوقتي: لما هيما يقول بنود نوع،
# بتتحط هنا كأزرار فرعية من غير أي تعديل في باقي الكود.
NATURES = {
    "work":   {"label": "يوم عمل",  "subs": [("مأمورية", "errand")]},
    "leave":  {"label": "إجازة",    "subs": []},
    "absent": {"label": "غياب",     "subs": []},
    "home":   {"label": "في المنزل", "subs": []},
}
NATURE_ORDER = ["work", "leave", "absent", "home"]


def nature_keyboard(day: str) -> InlineKeyboardMarkup:
    rows, row = [], []
    for key in NATURE_ORDER:
        item = NATURES[key]
        cb = f"natm:{day}:{key}" if item["subs"] else f"nat:{day}:{key}"
        row.append(InlineKeyboardButton(item["label"], callback_data=cb))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def nature_submenu(day: str, key: str) -> InlineKeyboardMarkup:
    item = NATURES.get(key) or {}
    rows = [[InlineKeyboardButton(item.get("label", key), callback_data=f"natd:{day}:{key}")]]
    for label, code in (item.get("subs") or []):
        rows.append([InlineKeyboardButton(label, callback_data=f"nats:{day}:{key}:{code}")])
    rows.append([InlineKeyboardButton("↩️ رجوع", callback_data=f"natc:{day}")])
    return InlineKeyboardMarkup(rows)


QUICK_ROWS = [
    [("المنزل", "expense", "home"), ("العمل", "expense", "work"), ("أخرى", "expense", "other")],
    [("دخل", "income", "-"), ("بونص", "bonus", "-"), ("خصم", "deduction", "-")],
    [("تأخير", "lateness", "-"), ("إذن", "permission", "-"), ("غياب", "absence", "-")],
    [("عمل إضافي", "overtime", "-")],
]

ASK = {
    "lateness": "كم دقيقة تأخير؟",
    "permission": "كم دقيقة إذن؟",
    "overtime": "كم ساعة عمل إضافي؟",
    "absence": "كم يوم غياب؟",
    "dayoff": "كم يوم عمل في الإجازة؟",
}


def quick_keyboard(day: str, with_nature_change: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for row in QUICK_ROWS:
        rows.append([InlineKeyboardButton(label, callback_data=f"q:{day}:{t}:{c}")
                     for label, t, c in row])
    if with_nature_change:
        rows.append([InlineKeyboardButton("🔁 تغيير نوع اليوم", callback_data=f"natc:{day}")])
    return InlineKeyboardMarkup(rows)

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
class Store:
    def __init__(self):
        self.url = (os.getenv("UPSTASH_REDIS_REST_URL") or "").rstrip("/")
        self.token = os.getenv("UPSTASH_REDIS_REST_TOKEN") or ""
        self.key = os.getenv("LEDGER_KEY", "salary:ledger:v1")
        self.data = core.default_ledger()
        self.lock = asyncio.Lock()
        self.remote = bool(self.url and self.token)
        self.dirty = False

    async def _cmd(self, *parts):
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                self.url,
                json=list(parts),
                headers={"Authorization": f"Bearer {self.token}"},
            )
            resp.raise_for_status()
            return resp.json()

    def _merge_defaults(self):
        base = core.default_ledger()
        for k, v in base.items():
            self.data.setdefault(k, v)
        for k, v in base["settings"].items():
            self.data["settings"].setdefault(k, v)

    async def load(self) -> None:
        local = None
        try:
            with open(LOCAL_COPY, encoding="utf-8") as fh:
                local = json.load(fh)
        except Exception:
            local = None

        if self.remote:
            try:
                res = await self._cmd("GET", self.key)
                raw = res.get("result")
                if raw:
                    data = json.loads(raw) if isinstance(raw, str) else raw
                    if isinstance(data, dict):
                        self.data = data
                        self._merge_defaults()
                        log.info("ledger loaded from store (%d days)", len(self.data.get("days", {})))
                        return
                    log.warning("store returned unexpected payload; keeping local copy")
                else:
                    log.info("store is empty")
                    if local and local.get("days"):
                        self.data = local
                        self._merge_defaults()
                        await self.save()
                        log.info("local copy pushed to store")
                        return
            except Exception as exc:  # noqa: BLE001
                log.warning("store read failed: %s", exc)

        if local:
            self.data = local
            log.info("ledger loaded from local copy (%d days)", len(self.data.get("days", {})))
        self._merge_defaults()

    async def save(self) -> bool:
        async with self.lock:
            self._merge_defaults()
            blob = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
            try:
                with open(LOCAL_COPY, "w", encoding="utf-8") as fh:
                    fh.write(blob)
            except Exception as exc:  # noqa: BLE001
                log.warning("local copy write failed: %s", exc)
            if not self.remote:
                return False
            for attempt in range(3):
                try:
                    await self._cmd("SET", self.key, blob)
                    return True
                except Exception as exc:  # noqa: BLE001
                    log.warning("store write failed (try %s): %s", attempt + 1, exc)
                    await asyncio.sleep(1.5 * (attempt + 1))
            return False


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
    rows = [[InlineKeyboardButton(f"⏰ بداية الأوفر تايم: {s.get('overtime_start', '17:30')}",
                                  callback_data="st:set:overtime_start")]]
    for key, label in core.MONEY_SETTINGS:
        val = s.get(key)
        shown = "مش متحدد" if val in (None, "") else f"{core.money(val)}"
        rows.append([InlineKeyboardButton(f"{label}: {shown}", callback_data=f"st:set:{key}")])
    rows.append([InlineKeyboardButton("💼 حساب الشهر", callback_data="sm:pay")])
    return InlineKeyboardMarkup(rows)


def clarify_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("صرف", callback_data="ct:expense"),
         InlineKeyboardButton("دخل", callback_data="ct:income")],
        [InlineKeyboardButton("بونص", callback_data="ct:bonus"),
         InlineKeyboardButton("خصم", callback_data="ct:deduction")],
        [InlineKeyboardButton("بلاش", callback_data="ct:skip")],
    ])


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
            reply_markup=clarify_keyboard(),
        )
    elif item.get("reason") == "amount":
        label = core.LABELS.get(item.get("type"), "المبلغ")
        await chat.send_message(f"❓ {label} قد إيه؟ اكتب الرقم بس.")


LAW_URL = "https://www.mohamedabdelfattah.com/library/d/law-2025-14"
LAW_NAME = "قانون العمل رقم 14 لسنة 2025 (نافذ من 1 سبتمبر 2025)"

LAW = {
    "hours": {
        "title": "ساعات العمل",
        "article": "117",
        "quote": "لا يجوز تشغيل العامل تشغيلاً فعلياً أكثر من ثماني ساعات في اليوم، أو ثمانٍ وأربعين ساعة في الأسبوع، ولا تدخل فيها الفترات المخصصة لتناول الطعام والراحة.",
        "words": ["ساعات العمل", "كام ساعة", "شغل كام ساعة", "ثمانية ساعات", "8 ساعات"],
    },
    "overtime": {
        "title": "الأوفر تايم (التشغيل الإضافي)",
        "article": "121",
        "quote": "يستحق العامل بالإضافة إلى أجره عن ساعات العمل الأصلية أجراً عن ساعات التشغيل الإضافية حسبما يتم الاتفاق عليه في عقد العمل الفردي أو الجماعي، بحيث لا يقل عن الأجر الذي يستحقه العامل مضافاً إليه (35%) عن ساعة العمل النهارية، و(70%) عن ساعة العمل الليلية تحسب على أساس أجر ساعة عمله الأصلية.",
        "words": ["اوفر تايم", "أوفر تايم", "اضافي", "إضافي", "ساعات اضافية", "زيادة ساعات"],
    },
    "rest": {
        "title": "الراحة الأسبوعية",
        "article": "120",
        "quote": "يجب تنظيم العمل بالمنشأة بحيث يحصل كل عامل على راحة أسبوعية لا تقل عن أربع وعشرين ساعة كاملة بعد ستة أيام عمل متصلة على الأكثر، وفي جميع الأحوال تكون الراحة الأسبوعية مدفوعة الأجر.",
        "words": ["راحة", "اجازة اسبوعية", "إجازة أسبوعية", "يوم الراحة"],
    },
    "leave": {
        "title": "الأجازة السنوية",
        "article": "124",
        "quote": "يستحق العامل أجازة سنوية بأجر، لا يدخل في حسابها أيام عطلات الأعياد والمناسبات الرسمية والراحة الأسبوعية، وذلك على الوجه الآتي: خمسة عشر يوماً في السنة الأولى، واحد وعشرون يوماً اعتباراً من السنة الثانية، ثلاثون يوماً لمن أمضى عشر سنوات كاملة.",
        "words": ["اجازة سنوية", "إجازة سنوية", "رصيد الاجازات", "أجازاتي"],
    },
    "penalties": {
        "title": "الجزاءات والخصومات",
        "article": "139",
        "quote": "الجزاءات التأديبية التي يجوز توقيعها على العامل وفقاً للوائح تنظيم العمل والجزاءات في المنشأة هي: الإنذار الكتابي، الخصم من الأجر الأساسي، تأجيل موعد استحقاق العلاوة السنوية لمدة لا تجاوز ثلاثة أشهر، الحرمان من جزء من العلاوة السنوية بما لا يجاوز نصفها، تأجيل الترقية لمدة لا تزيد على سنة، خفض الأجر الأساسي بمقدار علاوة على الأكثر، الخفض إلى وظيفة في الدرجة الأدنى مباشرة دون تخفيض الأجر، الفصل من الخدمة وفقاً لأحكام هذا القانون.",
        "words": ["جزاء", "جزاءات", "خصم", "عقاب", "فصل"],
    },
    "penalty_rules": {
        "title": "قواعد توقيع الجزاء",
        "article": "140 و141",
        "quote": "لا يجوز لصاحب العمل توقيع أكثر من جزاء عن المخالفة الواحدة، كما لا يجوز له الجمع بين اقتطاع جزء من أجر العامل وبين أي جزاء مالي إذا زاد ما يجب اقتطاعه على أجر خمسة أيام في الشهر الواحد. ولا يجوز توقيع جزاء على العامل إلا بعد إبلاغه كتابة بما نسب إليه وسماع أقواله وتحقيق دفاعه.",
        "words": ["اكتر من جزاء", "أكثر من جزاء", "خصم كبير", "تحقيق", "ابلاغ"],
    },
}

VERSION_LINE = "📅 النسخة: النص المنشور في الجريدة الرسمية 3 مايو 2025، نافذ من 1 سبتمبر 2025."
CAVEAT = ("⚠️ لسه مش متأكد من أي تعديل على المواد بعد كده، ولا من اللائحة التنفيذية "
          "(صدرت قرارات وزارية تنفيذية في 2025 و2026). راجع المصدر قبل ما تعتمد على رقم.")
DISCLAIMER = "دي معلومة من نص القانون مش استشارة قانونية."


def law_answer(key):
    item = LAW[key]
    return (
        f"⚖️ {item['title']}\n"
        f"المادة ({item['article']}) — {LAW_NAME}\n"
        f"{VERSION_LINE}\n\n"
        f"«{item['quote']}»\n\n"
        f"{CAVEAT}\n\n"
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


def law_match(text):
    n = core.norm(text)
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
    st = state_of(STORE.data, uid)
    today = core.today_cairo()
    base = selected_day(STORE.data, uid)
    entries, unclear = core.parse_message(text, today, STORE.data["settings"].get("overtime_start", "17:30"))

    by_day: dict[str, list] = {}
    for e in entries:
        d = core.day_hint(text, today) or base
        by_day.setdefault(d.isoformat(), []).append(e)

    if by_day:
        for day_key, items in by_day.items():
            core.add_entries(STORE.data, day_key, items)
        st["selected_day"] = list(by_day.keys())[-1]
        await STORE.save()
        for day_key, items in by_day.items():
            await update.effective_message.reply_text(
                entries_saved_text(dt.date.fromisoformat(day_key), items)
            )

    if unclear:
        st["pending"] = {"items": unclear}
        await STORE.save()
        await ask_next_question(update.effective_chat, uid)
        return

    if not by_day and not unclear:
        await update.effective_message.reply_text(
            "مش لاقي في الكلام حاجة أسجلها 🤔\n"
            "جرب: \"صرفت 50 ع الغدا\" أو \"اتأخرت ربع ساعة\"."
        )


async def handle_pending(update: Update, uid: int, text: str) -> bool:
    st = state_of(STORE.data, uid)
    pending = st.get("pending") or {}
    kind = pending.get("kind")

    if kind == "amount":
        val = core.find_value(text, pending.get("type", core.EXPENSE))[0]
        if val is None:
            await update.effective_message.reply_text("اكتب الرقم بس، مثلاً 150")
            return True
        entry = {
            "id": "e-" + os.urandom(4).hex(),
            "type": pending["type"],
            "cat": pending.get("cat"),
            "value": val,
            "unit": core.UNIT.get(pending["type"], "money"),
            "note": pending.get("clause", "")[:120],
            "at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        core.add_entries(STORE.data, pending["day"], [entry])
        st.pop("pending", None)
        await STORE.save()
        await update.effective_message.reply_text(
            entries_saved_text(dt.date.fromisoformat(pending["day"]), [entry])
        )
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
    if info.get("nature") in NATURES:
        await update.effective_message.reply_text(
            f"نوع اليوم: {NATURES[info['nature']]['label']}\n"
            "اختر نوع الحركة، أو اكتب كما تريد.",
            reply_markup=quick_keyboard(key_day, with_nature_change=True),
        )
        return
    await update.effective_message.reply_text(
        f"بدء تسجيل يوم {core.fmt_day(day)}.\nما نوع هذا اليوم؟",
        reply_markup=nature_keyboard(key_day),
    )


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
    await update.effective_message.reply_text("أي ملخص تريد؟", reply_markup=summary_keyboard())


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await update.effective_message.reply_text(
        "الإعدادات — اختر ما تريد تغييره:", reply_markup=settings_keyboard(STORE.data)
    )


async def cmd_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await update.effective_message.reply_text("اختر اليوم:", reply_markup=day_keyboard(core.today_cairo()))


async def cmd_law(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await update.effective_message.reply_text(
        "قانون العمل — اختر البند:",
        reply_markup=law_keyboard(),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await update.effective_message.reply_text(welcome_text(), reply_markup=menu())


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    uid = update.effective_user.id
    text = (update.effective_message.text or "").strip()
    if not text:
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
    if text.startswith("⚖️") or "قانون" in text:
        key = law_match(text)
        if key and len(core.norm(text)) > 12:
            await update.effective_message.reply_text(law_answer(key), reply_markup=menu())
        else:
            await update.effective_message.reply_text(
                "تحت أي بند؟ كل إجابة بتيجي برقم المادة ولينك تتأكد منه.",
                reply_markup=law_keyboard(),
            )
        return

    if await handle_pending(update, uid, text):
        return
    if await handle_setting_phrase(update, uid, text):
        return
    if await handle_correction(update, uid, text):
        return
    q = parse_question(text, core.today_cairo())
    if q:
        await update.effective_message.reply_text(
            answer_totals(STORE.data, q, selected_day(STORE.data, uid))
        )
        return
    await handle_text_entries(update, uid, text)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not owner_only(update):
        await query.answer("البوت ده خاص.")
        return
    uid = update.effective_user.id
    data = query.data or ""
    await query.answer()

    if data.startswith("d:"):
        day = data.split(":", 1)[1]
        st = state_of(STORE.data, uid)
        st["selected_day"] = day
        await STORE.save()
        d = dt.date.fromisoformat(day)
        await query.message.reply_text(
            f"تمام، شغال على {core.fmt_day(d)}\nدوس على نوع الحركة، أو اكتب عادي.",
            reply_markup=quick_keyboard(day),
        )
        return

    if data.startswith("natc:"):
        day = data.split(":", 1)[1]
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
            reply_markup=quick_keyboard(day, with_nature_change=True),
        )
        return

    if data.startswith("natm:"):
        parts = data.split(":")
        day, key = parts[1], parts[2]
        item = NATURES.get(key) or {}
        await query.message.reply_text(f"{item.get('label', '')} — ما البنود؟",
                                       reply_markup=nature_submenu(day, key))
        return

    if data.startswith("nats:"):
        parts = data.split(":", 3)
        day, key, code = parts[1], parts[2], parts[3]
        if key not in NATURES:
            return
        core.set_nature(STORE.data, day, key, code)
        await STORE.save()
        d = dt.date.fromisoformat(day)
        extra = "\nالمأمورية دون أي تكلفة على اليوم." if code == "errand" else ""
        await query.message.reply_text(
            f"تم التسجيل: {core.nature_label(STORE.data, day)} — {core.fmt_day(d)}{extra}\n"
            "اختر نوع الحركة، أو اكتب كما تريد.",
            reply_markup=quick_keyboard(day, with_nature_change=True),
        )
        return

    if data.startswith("nat:"):
        parts = data.split(":")
        day, key = parts[1], parts[2]
        if key not in NATURES:
            return
        if NATURES[key]["subs"]:
            await query.message.reply_text(f"{NATURES[key]['label']} — ما البنود؟",
                                           reply_markup=nature_submenu(day, key))
            return
        core.set_nature(STORE.data, day, key)
        await STORE.save()
        d = dt.date.fromisoformat(day)
        await query.message.reply_text(
            f"تم تسجيل: {NATURES[key]['label']} — {core.fmt_day(d)}\n"
            "اختر نوع الحركة، أو اكتب كما تريد.",
            reply_markup=quick_keyboard(day, with_nature_change=True),
        )
        return

    if data.startswith("law:"):
        key = data.split(":", 1)[1]
        if key in LAW:
            await query.message.reply_text(law_answer(key))
        return

    if data.startswith("q:"):
        parts = data.split(":")
        day = parts[1]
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
        entry = {
            "id": "e-" + os.urandom(4).hex(),
            "type": choice,
            "cat": "other" if choice == core.EXPENSE else None,
            "value": item.get("amount"),
            "unit": "money",
            "note": item.get("clause", "")[:120],
            "at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        day = item.get("day") or core.today_cairo().isoformat()
        core.add_entries(STORE.data, day, [entry])
        if items:
            st["pending"] = {"items": items}
        else:
            st.pop("pending", None)
        await STORE.save()
        await query.message.reply_text(entries_saved_text(dt.date.fromisoformat(day), [entry]))
        if items:
            await ask_next_question(update.effective_chat, uid)
        return

    if data.startswith("st:set:"):
        key = data.split(":", 2)[2]
        st = state_of(STORE.data, uid)
        st["pending"] = {"kind": "setting", "key": key}
        await STORE.save()
        labels = dict(core.MONEY_SETTINGS)
        if key == "overtime_start":
            await query.message.reply_text("اكتب الساعة اللي بعدها يبدأ الأوفر تايم، مثلاً 18:00")
        else:
            await query.message.reply_text(f"اكتب قيمة {labels.get(key, key)} بالأرقام.")
        return

    if data.startswith("sm:"):
        what = data.split(":", 1)[1]
        today = core.today_cairo()
        if what == "day":
            day = selected_day(STORE.data, uid).isoformat()
            await query.message.reply_text(core.day_summary(STORE.data, day))
        elif what == "week":
            start, end = core.week_bounds(today)
            await query.message.reply_text(core.range_summary(
                STORE.data, start, end, f"الأسبوع {start.day}/{start.month} — {end.day}/{end.month}"))
        elif what == "month":
            start, end = core.month_bounds(today)
            await query.message.reply_text(core.range_summary(
                STORE.data, start, end, f"شهر {today.month}/{today.year}"))
        elif what == "pay":
            await query.message.reply_text(core.pay_summary(STORE.data, today.year, today.month))
        elif what == "pdf":
            try:
                blob = pdfmake.build_pdf(STORE.data, today.year, today.month)
            except Exception as exc:  # noqa: BLE001
                log.exception("pdf failed: %s", exc)
                await query.message.reply_text("مش قادر أعمل الـ PDF دلوقتي.")
                return
            await query.message.reply_document(
                document=io.BytesIO(blob),
                filename=f"salary-{today.year}-{today.month:02d}.pdf",
                caption=f"📄 كشف شهر {today.month}/{today.year}",
            )
        return


# ---------------------------------------------------------------------------
# صفحة الصحة (Render محتاج بورت مفتوح)
# ---------------------------------------------------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        store = "store=on" if STORE.remote else "store=off"
        body = f"salary bot is alive | {store} | days={len(STORE.data.get('days', {}))}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_health_server() -> None:
    port = int(os.getenv("PORT", "8080"))
    try:
        server = HTTPServer(("0.0.0.0", port), HealthHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("health page on port %s", port)
    except OSError as exc:
        log.warning("health page not started (%s) - bot still works", exc)


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("start", "ابدأ"),
        BotCommand("today", "اليوم"),
        BotCommand("summary", "ملخص"),
        BotCommand("settings", "الإعدادات"),
        BotCommand("help", "مساعدة"),
    ])


def main() -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    asyncio.run(STORE.load())
    if not STORE.remote:
        log.warning("UPSTASH_REDIS_REST_URL/TOKEN مش متظبطين — البيانات هتضيع مع أي restart")

    start_health_server()

    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("pick", cmd_pick))
    app.add_handler(CommandHandler("law", cmd_law))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    log.info("salary bot is running")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()


# --------------------------------------------------------------------------
# أسئلة المجاميع (محلية هنا عشان متبقاش محتاجة تحديث core)
# --------------------------------------------------------------------------
_Q_WORDS = ["كام", "مجموع", "الحساب", "اجمالي", "قد ايه", "فاضل", "باقي", "توتال"]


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
        start, end = core.week_bounds(today)
        if q["metric"] == "spend":
            t = core.range_totals(ledger, start, end)
            return f"خرج الأسبوع: {core.money(t[core.EXPENSE])} ج"
        if q["metric"] == "income":
            t = core.range_totals(ledger, start, end)
            return f"دخل الأسبوع: {core.money(t[core.INCOME] + t[core.BONUS])} ج"
        return core.range_summary(ledger, start, end,
                                  f"الأسبوع {start.day}/{start.month} — {end.day}/{end.month}")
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
import io
import json
import logging
import os
import re
import threading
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
    filters,
)

import core
import pdfmake

logging.basicConfig(format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("salary")

OWNER_ID = int(os.getenv("OWNER_ID", "8211631693"))
LOCAL_COPY = "/tmp/salary_ledger.json"

BTN_LOG = "📝 سجل"
BTN_TODAY = "📅 اليوم"
BTN_PICK = "🗓 اختار يوم"
BTN_SUMMARY = "📊 ملخص"
BTN_SETTINGS = "⚙️ الإعدادات"
BTN_LAW = "⚖️ قانون العمل"

def menu(today=None) -> ReplyKeyboardMarkup:
    """زراير تحت، وزر اليوم بيبقى اسم اليوم وتاريخه."""
    d = today or core.today_cairo()
    today_btn = f"📅 {core.day_name(d)} {d.day}"
    return ReplyKeyboardMarkup(
        [[KeyboardButton(BTN_LOG), KeyboardButton(today_btn)],
         [KeyboardButton(BTN_PICK), KeyboardButton(BTN_SUMMARY)],
         [KeyboardButton(BTN_SETTINGS), KeyboardButton(BTN_LAW)]],
        resize_keyboard=True,
    )


QUICK_ROWS = [
    [("بيت", "expense", "home"), ("شغل", "expense", "work"), ("أخرى", "expense", "other")],
    [("دخل", "income", "-"), ("بونص", "bonus", "-"), ("خصم", "deduction", "-")],
    [("تأخير", "lateness", "-"), ("إذن", "permission", "-"), ("غياب", "absence", "-")],
    [("أوفر تايم", "overtime", "-")],
]

ASK = {
    "lateness": "كام دقيقة تأخير؟",
    "permission": "كام دقيقة إذن؟",
    "overtime": "كام ساعة أوفر تايم؟",
    "absence": "كام يوم غياب؟",
    "dayoff": "كام يوم شغل في الأجازة؟",
}


def quick_keyboard(day: str) -> InlineKeyboardMarkup:
    rows = []
    for row in QUICK_ROWS:
        rows.append([InlineKeyboardButton(label, callback_data=f"q:{day}:{t}:{c}")
                     for label, t, c in row])
    return InlineKeyboardMarkup(rows)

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
        f"الأزرار اللي تحت: سجل / {core.day_name(d)} {d.day} / اختار يوم / ملخص / الإعدادات / قانون العمل"
    )


# ---------------------------------------------------------------------------
# المخزن: Upstash Redis (REST) + نسخة محلية مؤقتة
# ---------------------------------------------------------------------------
class Store:
    def __init__(self):
        self.url = (os.getenv("UPSTASH_REDIS_REST_URL") or "").rstrip("/")
        self.token = os.getenv("UPSTASH_REDIS_REST_TOKEN") or ""
        self.key = os.getenv("LEDGER_KEY", "salary:ledger:v1")
        self.data = core.default_ledger()
        self.lock = asyncio.Lock()
        self.remote = bool(self.url and self.token)
        self.dirty = False

    async def _cmd(self, *parts):
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                self.url,
                json=list(parts),
                headers={"Authorization": f"Bearer {self.token}"},
            )
            resp.raise_for_status()
            return resp.json()

    def _merge_defaults(self):
        base = core.default_ledger()
        for k, v in base.items():
            self.data.setdefault(k, v)
        for k, v in base["settings"].items():
            self.data["settings"].setdefault(k, v)

    async def load(self) -> None:
        local = None
        try:
            with open(LOCAL_COPY, encoding="utf-8") as fh:
                local = json.load(fh)
        except Exception:
            local = None

        if self.remote:
            try:
                res = await self._cmd("GET", self.key)
                raw = res.get("result")
                if raw:
                    data = json.loads(raw) if isinstance(raw, str) else raw
                    if isinstance(data, dict):
                        self.data = data
                        self._merge_defaults()
                        log.info("ledger loaded from store (%d days)", len(self.data.get("days", {})))
                        return
                    log.warning("store returned unexpected payload; keeping local copy")
                else:
                    log.info("store is empty")
                    if local and local.get("days"):
                        self.data = local
                        self._merge_defaults()
                        await self.save()
                        log.info("local copy pushed to store")
                        return
            except Exception as exc:  # noqa: BLE001
                log.warning("store read failed: %s", exc)

        if local:
            self.data = local
            log.info("ledger loaded from local copy (%d days)", len(self.data.get("days", {})))
        self._merge_defaults()

    async def save(self) -> bool:
        async with self.lock:
            self._merge_defaults()
            blob = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
            try:
                with open(LOCAL_COPY, "w", encoding="utf-8") as fh:
                    fh.write(blob)
            except Exception as exc:  # noqa: BLE001
                log.warning("local copy write failed: %s", exc)
            if not self.remote:
                return False
            for attempt in range(3):
                try:
                    await self._cmd("SET", self.key, blob)
                    return True
                except Exception as exc:  # noqa: BLE001
                    log.warning("store write failed (try %s): %s", attempt + 1, exc)
                    await asyncio.sleep(1.5 * (attempt + 1))
            return False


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
    rows = [[InlineKeyboardButton(f"⏰ بداية الأوفر تايم: {s.get('overtime_start', '17:30')}",
                                  callback_data="st:set:overtime_start")]]
    for key, label in core.MONEY_SETTINGS:
        val = s.get(key)
        shown = "مش متحدد" if val in (None, "") else f"{core.money(val)}"
        rows.append([InlineKeyboardButton(f"{label}: {shown}", callback_data=f"st:set:{key}")])
    rows.append([InlineKeyboardButton("💼 حساب الشهر", callback_data="sm:pay")])
    return InlineKeyboardMarkup(rows)


def clarify_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("صرف", callback_data="ct:expense"),
         InlineKeyboardButton("دخل", callback_data="ct:income")],
        [InlineKeyboardButton("بونص", callback_data="ct:bonus"),
         InlineKeyboardButton("خصم", callback_data="ct:deduction")],
        [InlineKeyboardButton("بلاش", callback_data="ct:skip")],
    ])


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
            reply_markup=clarify_keyboard(),
        )
    elif item.get("reason") == "amount":
        label = core.LABELS.get(item.get("type"), "المبلغ")
        await chat.send_message(f"❓ {label} قد إيه؟ اكتب الرقم بس.")


LAW_URL = "https://www.mohamedabdelfattah.com/library/d/law-2025-14"
LAW_NAME = "قانون العمل رقم 14 لسنة 2025 (نافذ من 1 سبتمبر 2025)"

LAW = {
    "hours": {
        "title": "ساعات العمل",
        "article": "117",
        "quote": "لا يجوز تشغيل العامل تشغيلاً فعلياً أكثر من ثماني ساعات في اليوم، أو ثمانٍ وأربعين ساعة في الأسبوع، ولا تدخل فيها الفترات المخصصة لتناول الطعام والراحة.",
        "words": ["ساعات العمل", "كام ساعة", "شغل كام ساعة", "ثمانية ساعات", "8 ساعات"],
    },
    "overtime": {
        "title": "الأوفر تايم (التشغيل الإضافي)",
        "article": "121",
        "quote": "يستحق العامل بالإضافة إلى أجره عن ساعات العمل الأصلية أجراً عن ساعات التشغيل الإضافية حسبما يتم الاتفاق عليه في عقد العمل الفردي أو الجماعي، بحيث لا يقل عن الأجر الذي يستحقه العامل مضافاً إليه (35%) عن ساعة العمل النهارية، و(70%) عن ساعة العمل الليلية تحسب على أساس أجر ساعة عمله الأصلية.",
        "words": ["اوفر تايم", "أوفر تايم", "اضافي", "إضافي", "ساعات اضافية", "زيادة ساعات"],
    },
    "rest": {
        "title": "الراحة الأسبوعية",
        "article": "120",
        "quote": "يجب تنظيم العمل بالمنشأة بحيث يحصل كل عامل على راحة أسبوعية لا تقل عن أربع وعشرين ساعة كاملة بعد ستة أيام عمل متصلة على الأكثر، وفي جميع الأحوال تكون الراحة الأسبوعية مدفوعة الأجر.",
        "words": ["راحة", "اجازة اسبوعية", "إجازة أسبوعية", "يوم الراحة"],
    },
    "leave": {
        "title": "الأجازة السنوية",
        "article": "124",
        "quote": "يستحق العامل أجازة سنوية بأجر، لا يدخل في حسابها أيام عطلات الأعياد والمناسبات الرسمية والراحة الأسبوعية، وذلك على الوجه الآتي: خمسة عشر يوماً في السنة الأولى، واحد وعشرون يوماً اعتباراً من السنة الثانية، ثلاثون يوماً لمن أمضى عشر سنوات كاملة.",
        "words": ["اجازة سنوية", "إجازة سنوية", "رصيد الاجازات", "أجازاتي"],
    },
    "penalties": {
        "title": "الجزاءات والخصومات",
        "article": "139",
        "quote": "الجزاءات التأديبية التي يجوز توقيعها على العامل وفقاً للوائح تنظيم العمل والجزاءات في المنشأة هي: الإنذار الكتابي، الخصم من الأجر الأساسي، تأجيل موعد استحقاق العلاوة السنوية لمدة لا تجاوز ثلاثة أشهر، الحرمان من جزء من العلاوة السنوية بما لا يجاوز نصفها، تأجيل الترقية لمدة لا تزيد على سنة، خفض الأجر الأساسي بمقدار علاوة على الأكثر، الخفض إلى وظيفة في الدرجة الأدنى مباشرة دون تخفيض الأجر، الفصل من الخدمة وفقاً لأحكام هذا القانون.",
        "words": ["جزاء", "جزاءات", "خصم", "عقاب", "فصل"],
    },
    "penalty_rules": {
        "title": "قواعد توقيع الجزاء",
        "article": "140 و141",
        "quote": "لا يجوز لصاحب العمل توقيع أكثر من جزاء عن المخالفة الواحدة، كما لا يجوز له الجمع بين اقتطاع جزء من أجر العامل وبين أي جزاء مالي إذا زاد ما يجب اقتطاعه على أجر خمسة أيام في الشهر الواحد. ولا يجوز توقيع جزاء على العامل إلا بعد إبلاغه كتابة بما نسب إليه وسماع أقواله وتحقيق دفاعه.",
        "words": ["اكتر من جزاء", "أكثر من جزاء", "خصم كبير", "تحقيق", "ابلاغ"],
    },
}

VERSION_LINE = "📅 النسخة: النص المنشور في الجريدة الرسمية 3 مايو 2025، نافذ من 1 سبتمبر 2025."
CAVEAT = ("⚠️ لسه مش متأكد من أي تعديل على المواد بعد كده، ولا من اللائحة التنفيذية "
          "(صدرت قرارات وزارية تنفيذية في 2025 و2026). راجع المصدر قبل ما تعتمد على رقم.")
DISCLAIMER = "دي معلومة من نص القانون مش استشارة قانونية."


def law_answer(key):
    item = LAW[key]
    return (
        f"⚖️ {item['title']}\n"
        f"المادة ({item['article']}) — {LAW_NAME}\n"
        f"{VERSION_LINE}\n\n"
        f"«{item['quote']}»\n\n"
        f"{CAVEAT}\n\n"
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


def law_match(text):
    n = core.norm(text)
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
    st = state_of(STORE.data, uid)
    today = core.today_cairo()
    base = selected_day(STORE.data, uid)
    entries, unclear = core.parse_message(text, today, STORE.data["settings"].get("overtime_start", "17:30"))

    by_day: dict[str, list] = {}
    for e in entries:
        d = core.day_hint(text, today) or base
        by_day.setdefault(d.isoformat(), []).append(e)

    if by_day:
        for day_key, items in by_day.items():
            core.add_entries(STORE.data, day_key, items)
        st["selected_day"] = list(by_day.keys())[-1]
        await STORE.save()
        for day_key, items in by_day.items():
            await update.effective_message.reply_text(
                entries_saved_text(dt.date.fromisoformat(day_key), items)
            )

    if unclear:
        st["pending"] = {"items": unclear}
        await STORE.save()
        await ask_next_question(update.effective_chat, uid)
        return

    if not by_day and not unclear:
        await update.effective_message.reply_text(
            "مش لاقي في الكلام حاجة أسجلها 🤔\n"
            "جرب: \"صرفت 50 ع الغدا\" أو \"اتأخرت ربع ساعة\"."
        )


async def handle_pending(update: Update, uid: int, text: str) -> bool:
    st = state_of(STORE.data, uid)
    pending = st.get("pending") or {}
    kind = pending.get("kind")

    if kind == "amount":
        val = core.find_value(text, pending.get("type", core.EXPENSE))[0]
        if val is None:
            await update.effective_message.reply_text("اكتب الرقم بس، مثلاً 150")
            return True
        entry = {
            "id": "e-" + os.urandom(4).hex(),
            "type": pending["type"],
            "cat": pending.get("cat"),
            "value": val,
            "unit": core.UNIT.get(pending["type"], "money"),
            "note": pending.get("clause", "")[:120],
            "at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        core.add_entries(STORE.data, pending["day"], [entry])
        st.pop("pending", None)
        await STORE.save()
        await update.effective_message.reply_text(
            entries_saved_text(dt.date.fromisoformat(pending["day"]), [entry])
        )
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
    await STORE.save()
    await update.effective_message.reply_text(welcome_text(), reply_markup=menu())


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
    await update.effective_message.reply_text("ملخص إيه؟", reply_markup=summary_keyboard())


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await update.effective_message.reply_text(
        "الإعدادات — دوس على أي حاجة تغيرها:", reply_markup=settings_keyboard(STORE.data)
    )


async def cmd_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await update.effective_message.reply_text("اختار اليوم:", reply_markup=day_keyboard(core.today_cairo()))


async def cmd_law(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await update.effective_message.reply_text(
        "قانون العمل — اختار البند:",
        reply_markup=law_keyboard(),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    await update.effective_message.reply_text(welcome_text(), reply_markup=menu())


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not owner_only(update):
        await deny(update)
        return
    uid = update.effective_user.id
    text = (update.effective_message.text or "").strip()
    if not text:
        return

    if text in (BTN_LOG, "سجل"):
        d = selected_day(STORE.data, uid)
        await update.effective_message.reply_text(
            f"اكتب اللي حصل على {core.fmt_day(d)}.\nمثال: صرفت ٤٠ مواصلات", reply_markup=menu()
        )
        return
    if text.startswith("📅") or text == BTN_TODAY:
        await cmd_today(update, context)
        return
    if text in (BTN_PICK, "اختار يوم"):
        await cmd_pick(update, context)
        return
    if text in (BTN_SUMMARY, "ملخص"):
        await cmd_summary(update, context)
        return
    if text in (BTN_SETTINGS, "الإعدادات"):
        await cmd_settings(update, context)
        return
    if text.startswith("⚖️") or "قانون" in text:
        key = law_match(text)
        if key and len(core.norm(text)) > 12:
            await update.effective_message.reply_text(law_answer(key), reply_markup=menu())
        else:
            await update.effective_message.reply_text(
                "تحت أي بند؟ كل إجابة بتيجي برقم المادة ولينك تتأكد منه.",
                reply_markup=law_keyboard(),
            )
        return

    if await handle_pending(update, uid, text):
        return
    if await handle_setting_phrase(update, uid, text):
        return
    if await handle_correction(update, uid, text):
        return
    q = parse_question(text, core.today_cairo())
    if q:
        await update.effective_message.reply_text(
            answer_totals(STORE.data, q, selected_day(STORE.data, uid))
        )
        return
    await handle_text_entries(update, uid, text)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    if not owner_only(update):
        await query.answer("البوت ده خاص.")
        return
    uid = update.effective_user.id
    data = query.data or ""
    await query.answer()

    if data.startswith("d:"):
        day = data.split(":", 1)[1]
        st = state_of(STORE.data, uid)
        st["selected_day"] = day
        await STORE.save()
        d = dt.date.fromisoformat(day)
        await query.message.reply_text(
            f"تمام، شغال على {core.fmt_day(d)}\nدوس على نوع الحركة، أو اكتب عادي.",
            reply_markup=quick_keyboard(day),
        )
        return

    if data.startswith("law:"):
        key = data.split(":", 1)[1]
        if key in LAW:
            await query.message.reply_text(law_answer(key))
        return

    if data.startswith("q:"):
        parts = data.split(":")
        day = parts[1]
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
        entry = {
            "id": "e-" + os.urandom(4).hex(),
            "type": choice,
            "cat": "other" if choice == core.EXPENSE else None,
            "value": item.get("amount"),
            "unit": "money",
            "note": item.get("clause", "")[:120],
            "at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        day = item.get("day") or core.today_cairo().isoformat()
        core.add_entries(STORE.data, day, [entry])
        if items:
            st["pending"] = {"items": items}
        else:
            st.pop("pending", None)
        await STORE.save()
        await query.message.reply_text(entries_saved_text(dt.date.fromisoformat(day), [entry]))
        if items:
            await ask_next_question(update.effective_chat, uid)
        return

    if data.startswith("st:set:"):
        key = data.split(":", 2)[2]
        st = state_of(STORE.data, uid)
        st["pending"] = {"kind": "setting", "key": key}
        await STORE.save()
        labels = dict(core.MONEY_SETTINGS)
        if key == "overtime_start":
            await query.message.reply_text("اكتب الساعة اللي بعدها يبدأ الأوفر تايم، مثلاً 18:00")
        else:
            await query.message.reply_text(f"اكتب قيمة {labels.get(key, key)} بالأرقام.")
        return

    if data.startswith("sm:"):
        what = data.split(":", 1)[1]
        today = core.today_cairo()
        if what == "day":
            day = selected_day(STORE.data, uid).isoformat()
            await query.message.reply_text(core.day_summary(STORE.data, day))
        elif what == "week":
            start, end = core.week_bounds(today)
            await query.message.reply_text(core.range_summary(
                STORE.data, start, end, f"الأسبوع {start.day}/{start.month} — {end.day}/{end.month}"))
        elif what == "month":
            start, end = core.month_bounds(today)
            await query.message.reply_text(core.range_summary(
                STORE.data, start, end, f"شهر {today.month}/{today.year}"))
        elif what == "pay":
            await query.message.reply_text(core.pay_summary(STORE.data, today.year, today.month))
        elif what == "pdf":
            try:
                blob = pdfmake.build_pdf(STORE.data, today.year, today.month)
            except Exception as exc:  # noqa: BLE001
                log.exception("pdf failed: %s", exc)
                await query.message.reply_text("مش قادر أعمل الـ PDF دلوقتي.")
                return
            await query.message.reply_document(
                document=io.BytesIO(blob),
                filename=f"salary-{today.year}-{today.month:02d}.pdf",
                caption=f"📄 كشف شهر {today.month}/{today.year}",
            )
        return


# ---------------------------------------------------------------------------
# صفحة الصحة (Render محتاج بورت مفتوح)
# ---------------------------------------------------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        store = "store=on" if STORE.remote else "store=off"
        body = f"salary bot is alive | {store} | days={len(STORE.data.get('days', {}))}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_health_server() -> None:
    port = int(os.getenv("PORT", "8080"))
    try:
        server = HTTPServer(("0.0.0.0", port), HealthHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("health page on port %s", port)
    except OSError as exc:
        log.warning("health page not started (%s) - bot still works", exc)


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([
        BotCommand("start", "ابدأ"),
        BotCommand("today", "اليوم"),
        BotCommand("summary", "ملخص"),
        BotCommand("settings", "الإعدادات"),
        BotCommand("help", "مساعدة"),
    ])


def main() -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    asyncio.run(STORE.load())
    if not STORE.remote:
        log.warning("UPSTASH_REDIS_REST_URL/TOKEN مش متظبطين — البيانات هتضيع مع أي restart")

    start_health_server()

    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CommandHandler("pick", cmd_pick))
    app.add_handler(CommandHandler("law", cmd_law))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    log.info("salary bot is running")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()


# --------------------------------------------------------------------------
# أسئلة المجاميع (محلية هنا عشان متبقاش محتاجة تحديث core)
# --------------------------------------------------------------------------
_Q_WORDS = ["كام", "مجموع", "الحساب", "اجمالي", "قد ايه", "فاضل", "باقي", "توتال"]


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
        start, end = core.week_bounds(today)
        if q["metric"] == "spend":
            t = core.range_totals(ledger, start, end)
            return f"خرج الأسبوع: {core.money(t[core.EXPENSE])} ج"
        if q["metric"] == "income":
            t = core.range_totals(ledger, start, end)
            return f"دخل الأسبوع: {core.money(t[core.INCOME] + t[core.BONUS])} ج"
        return core.range_summary(ledger, start, end,
                                  f"الأسبوع {start.day}/{start.month} — {end.day}/{end.month}")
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
