# -*- coding: utf-8 -*-
"""توليد PDF لكشف الشهر — عربي متصل من اليمين للشمال بخط Amiri."""
from __future__ import annotations

import datetime as dt
import io
import os
import re

import arabic_reshaper
from bidi.algorithm import get_display
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

import core

FONT_NAME = "Amiri"
_HERE = os.path.dirname(os.path.abspath(__file__))
FONT_PATH = next(
    (p for p in (os.path.join(_HERE, "assets", "Amiri-Regular.ttf"),
                 os.path.join(_HERE, "Amiri-Regular.ttf")) if os.path.exists(p)),
    os.path.join(_HERE, "assets", "Amiri-Regular.ttf"),
)

_ready = False


def _ensure_font() -> None:
    global _ready
    if _ready:
        return
    if not os.path.exists(FONT_PATH):
        raise RuntimeError("ملف الخط مش موجود: " + FONT_PATH)
    pdfmetrics.registerFont(TTFont(FONT_NAME, FONT_PATH))
    _ready = True


_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")


def ar(text) -> str:
    """تشكيل عربي + ترتيب RTL (من غير إيموجي، الخط ماعندهاش)."""
    clean = _EMOJI.sub("", str(text))
    return get_display(arabic_reshaper.reshape(clean))


def _style(size=11, leading=None, color=colors.black):
    return ParagraphStyle(
        "ar", fontName=FONT_NAME, fontSize=size, leading=leading or size + 5,
        alignment=TA_RIGHT, textColor=color, wordWrap="RTL",
    )


def build_pdf(ledger: dict, year: int, month: int) -> bytes:
    _ensure_font()
    start = dt.date(year, month, 1)
    nxt = dt.date(year + (month == 12), (month % 12) + 1, 1)
    end = nxt - dt.timedelta(days=1)
    totals = core.range_totals(ledger, start, end)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=15 * mm, leftMargin=15 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm)
    story = []
    h1 = _style(18)
    h2 = _style(13)
    body = _style(10)

    story.append(Paragraph(ar(f"كشف مرتبي — شهر {month}/{year}"), h1))
    story.append(Spacer(1, 6))

    # ملخص الشهر
    lines = []
    lines.append(f"خرج كله: {core.money(totals[core.EXPENSE])} ج")
    if totals["exp_home"]:
        lines.append(f"  البيت: {core.money(totals['exp_home'])} ج")
    if totals["exp_work"]:
        lines.append(f"  الشغل: {core.money(totals['exp_work'])} ج")
    if totals.get("exp_errand"):
        lines.append(f"  مأمورية: {core.money(totals['exp_errand'])} ج")
    if totals["exp_other"]:
        lines.append(f"  غير كده: {core.money(totals['exp_other'])} ج")
    lines.append(f"دخل كله: {core.money(totals[core.INCOME] + totals[core.BONUS])} ج")
    if totals[core.BONUS]:
        lines.append(f"بونص: {core.money(totals[core.BONUS])} ج")
    if totals.get("pending_bonus"):
        lines.append(f"بونص معلّق: {core.money(totals['pending_bonus'])} ج "
                     f"({totals.get('pending_n')}) — مش داخل الدخل")
    if totals[core.DEDUCTION]:
        lines.append(f"خصم: {core.money(totals[core.DEDUCTION])} ج")
    if totals[core.LATENESS]:
        lines.append(f"تأخير: {core.dur(totals[core.LATENESS])}")
    if totals[core.PERMISSION]:
        lines.append(f"أذونات: {core.dur(totals[core.PERMISSION])}")
    if totals[core.ABSENCE]:
        lines.append(f"غياب: {core.money(totals[core.ABSENCE])} يوم")
    if totals[core.OVERTIME]:
        lines.append(f"أوفر تايم: {core.money(totals[core.OVERTIME])} ساعة")
    if totals[core.DAYOFF]:
        lines.append(f"شغل أجازات: {core.money(totals[core.DAYOFF])} يوم")

    story.append(Paragraph(ar("الملخص"), h2))
    for line in lines:
        story.append(Paragraph(ar(line), body))
    story.append(Spacer(1, 8))

    # جدول الأيام
    rows = [[Paragraph(ar(x), body) for x in ("التاريخ", "خرج", "دخل", "تفاصيل")]]
    days = []
    d = start
    while d <= end:
        key = d.isoformat()
        if ledger.get("days", {}).get(key, {}).get("entries"):
            days.append(d)
        d += dt.timedelta(days=1)
    for d in days:
        t = core.day_totals(ledger, d.isoformat())
        entries = ledger["days"][d.isoformat()]["entries"]
        detail = [Paragraph(ar(core.entry_line(e).lstrip("• ").strip()), body) for e in entries]
        rows.append([
            Paragraph(ar(core.fmt_day(d)), body),
            Paragraph(ar(core.money(t[core.EXPENSE]) + " ج"), body),
            Paragraph(ar(core.money(t[core.INCOME] + t[core.BONUS]) + " ج"), body),
            detail,
        ])
    if len(rows) == 1:
        story.append(Paragraph(ar("مفيش حركات متسجلة في الشهر ده."), body))
    else:
        story.append(Paragraph(ar("اليوميات"), h2))
        table = Table(rows, colWidths=[32 * mm, 22 * mm, 22 * mm, 100 * mm], repeatRows=1)
        table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cccccc")),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f0f0f0")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(table)
        story.append(Spacer(1, 8))

    # حساب المرتب
    story.append(Paragraph(ar("حساب المرتب"), h2))
    for line in core.pay_summary(ledger, year, month).splitlines():
        if line.strip():
            story.append(Paragraph(ar(line.strip()), body))

    doc.build(story)
    return buf.getvalue()
