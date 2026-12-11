"""Weekly "how much was done" report: Telegram text + Excel file, and the Sunday scheduler."""
from __future__ import annotations

import asyncio
import io
import logging
from collections import Counter
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from .captions import TEXT_LIMIT, escape
from .config import DEPARTMENT_TITLES, DEPARTMENTS, now

if TYPE_CHECKING:
    from .handlers import App

log = logging.getLogger(__name__)

CHECK_EVERY_SECONDS = 60


def week_bounds(moment: datetime) -> tuple[datetime, datetime]:
    """Monday 00:00 of the week containing `moment`, and the next Monday 00:00."""
    start = (moment - timedelta(days=moment.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=7)


def _percent(done: int, total: int) -> str:
    return f"{round(done * 100 / total)}%" if total else "—"


def _bar(done: int, total: int, width: int = 10) -> str:
    filled = round(width * done / total) if total else 0
    return "🟩" * filled + "⬜" * (width - filled)


def product_key(row) -> tuple:
    """The same product of the same department = one task (even if sent again)."""
    return row["department"], (row["model"] or row["name"] or "").strip()


def latest_runs_by_department(rows) -> dict[str, int]:
    """For each department: the newest send that contains it = the current Excel file."""
    latest: dict[str, int] = {}
    for row in rows:
        latest[row["department"]] = max(latest.get(row["department"], 0), row["run_id"])
    return latest


def dedupe_rows(rows: list[dict]) -> list[dict]:
    """Only the products of the latest Excel file count (per department). Marks made on an
    older copy of the same product (earlier/test send) are carried over."""
    latest = latest_runs_by_department(rows)
    current = [r for r in rows if r["run_id"] == latest[r["department"]]]
    keys = {product_key(r) for r in current}

    done_by: dict[tuple, list[str]] = {}
    for row in sorted(rows, key=lambda r: (r["run_id"], r["message_id"] or 0)):
        key = product_key(row)
        if key not in keys:
            continue  # product is not in the latest file
        seen = done_by.setdefault(key, [])
        for person in (p for p in (row["done_by"] or "").split("; ") if p):
            name = person.rsplit(" (", 1)[0]
            if all(s.rsplit(" (", 1)[0] != name for s in seen):
                seen.append(person)

    result = []
    for row in current:
        row = dict(row)
        people = done_by.get(product_key(row), [])
        row["done_by"] = "; ".join(people) or None
        row["done_count"] = len(people)
        result.append(row)
    return result


def build_report(app: App, run_ids: list[int], title: str) -> tuple[str, bytes | None]:
    store = app.store
    rows = dedupe_rows([dict(r) for r in store.report_rows(run_ids)])
    current_keys = {product_key(r) for r in rows}
    if not rows:
        return f"📊 <b>{escape(title)}</b>\n\nBu davrda hech narsa yuborilmagan.", None

    lines = [f"📊 <b>{escape(title)}</b>", ""]
    by_dept = {dept: [r for r in rows if r["department"] == dept] for dept in DEPARTMENTS}

    for dept, part in by_dept.items():
        if not part:
            continue
        icon, name = DEPARTMENT_TITLES[dept]
        done = sum(1 for r in part if r["done_count"])
        lines.append(f"{icon} <b>{name}</b>: {done}/{len(part)} bajarildi ({_percent(done, len(part))})")
        lines.append(_bar(done, len(part)))

    # Short message only — the list of unfinished products is in the Excel file.
    people = Counter()
    counted: set[tuple] = set()
    for c in store.confirmation_rows(run_ids):
        if product_key(c) not in current_keys:
            continue  # product not in the latest file
        task = (c["user_id"], *product_key(c))
        if task in counted:  # same person marked two copies of the same product
            continue
        counted.add(task)
        people[(c["user_name"] or str(c["user_id"]), c["department"])] += 1
    if people:
        lines.append("")
        lines.append("👥 <b>Kim qancha bajardi:</b>")
        for (person, dept), count in people.most_common(15):
            icon, _ = DEPARTMENT_TITLES.get(dept, ("•", dept))
            lines.append(f"{icon} {escape(person)} — {count} ta")

    text = "\n".join(lines)
    if len(text) > TEXT_LIMIT:
        text = text[: text.rfind("\n", 0, TEXT_LIMIT - 10)] + "\n…"

    _attach_proofs(rows, store.proof_rows(run_ids))
    return text, _excel(rows, by_dept)


def _attach_proofs(rows: list[dict], proofs) -> None:
    """Adds what people reported (comment, ad links, number of photos) to each product row."""
    by_key: dict[tuple, dict[int, dict]] = {}
    for proof in proofs:  # oldest first: a newer report of the same person wins
        by_key.setdefault(product_key(proof), {})[proof["user_id"]] = dict(proof)
    for row in rows:
        people = list(by_key.get(product_key(row), {}).values())
        row["proof_comment"] = "\n".join(
            f"{p['user_name']}: {(p['comment'] or '').strip()}" for p in people if (p["comment"] or "").strip()
        ) or None
        links = [link for p in people for link in (p["links"] or "").split("\n") if link]
        row["proof_links"] = "\n".join(dict.fromkeys(links)) or None
        row["proof_photos"] = sum(len([f for f in (p["photos"] or "").split("\n") if f]) for p in people) or None


EXCEL_COLUMNS = [
    ("run_id", "Run"), ("week", "Hafta"), ("department", "Bo'lim"), ("excel_row", "Excel qator"),
    ("model", "Модель"), ("name", "Наименование"), ("region", "Hudud"), ("note", "Izoh"), ("chat_id", "Chat"),
    ("message_id", "Xabar ID"), ("created_at", "Yuborilgan"), ("status", "Holat"),
    ("done_count", "Bajarganlar soni"), ("done_by", "Kim bajardi"),
    ("proof_comment", "Xodim izohi"), ("proof_links", "Reklama linklari"), ("proof_photos", "Rasmlar soni"),
]


def _excel(rows: list[dict], by_dept: dict[str, list[dict]]) -> bytes:
    from openpyxl import Workbook  # lazy import keeps idle memory low

    wb = Workbook()
    summary = wb.active
    summary.title = "Xulosa"
    summary.append(["Bo'lim", "Jami", "Bajarildi", "Foiz"])
    for dept, part in by_dept.items():
        if part:
            done = sum(1 for r in part if r["done_count"])
            summary.append([dept, len(part), done, _percent(done, len(part))])

    sheet = wb.create_sheet("Mahsulotlar")
    sheet.append([title for _, title in EXCEL_COLUMNS])
    for r in rows:
        r = dict(r, status="✅ Bajarildi" if r["done_count"] else "⏳ Bajarilmagan")
        sheet.append([r.get(key) for key, _ in EXCEL_COLUMNS])

    for ws in wb.worksheets:
        for col in ws.columns:
            width = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 60)
        ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def is_private(chat_id) -> bool:
    return isinstance(chat_id, int) and chat_id > 0


async def bot_chat_keyboard(bot: Bot) -> InlineKeyboardMarkup | None:
    """A link button that opens the private chat with the bot (t.me/<bot>)."""
    try:
        me = await bot.me()
    except Exception as exc:
        log.debug("Could not get bot username: %s", exc)
        return None
    if not getattr(me, "username", None):
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🤖 Bot bilan chat", url=f"https://t.me/{me.username}"),
    ]])


async def send_report(bot: Bot, app: App, chat_id, run_ids: list[int], title: str) -> None:
    from . import topics

    text, data = await asyncio.to_thread(build_report, app, run_ids, title)
    markup = None if is_private(chat_id) else await bot_chat_keyboard(bot)
    thread = await topics.thread_for(bot, app.store, chat_id, "REPORT", app.settings.use_topics)
    try:
        await bot.send_message(chat_id, text, message_thread_id=thread, reply_markup=markup)
    except Exception as exc:
        if thread is None or not topics.is_thread_error(exc):
            raise
        topics.forget(app.store, chat_id, "REPORT")  # topic deleted — recreate
        thread = await topics.thread_for(bot, app.store, chat_id, "REPORT", app.settings.use_topics)
        await bot.send_message(chat_id, text, message_thread_id=thread, reply_markup=markup)
    if data:
        name = f"hisobot_{now():%Y%m%d_%H%M}.xlsx"
        await bot.send_document(chat_id, BufferedInputFile(data, filename=name), message_thread_id=thread)


def week_title(start: datetime) -> str:
    end = start + timedelta(days=6)
    return f"Haftalik hisobot · {start.isocalendar().week}-hafta ({start:%d.%m}–{end:%d.%m.%Y})"


async def send_week_report(bot: Bot, app: App, chat_id, moment: datetime | None = None) -> bool:
    start, end = week_bounds(moment or now())
    runs = app.store.runs_between(start, end)
    await send_report(bot, app, chat_id, [r["id"] for r in runs], week_title(start))
    return bool(runs)


async def maybe_send_weekly_report(bot: Bot, app: App) -> None:
    settings = app.settings
    moment = now()
    if not settings.report_enabled:
        return
    if moment.weekday() != settings.report_weekday or moment.time() < settings.report_time:
        return

    start, end = week_bounds(moment)
    runs = app.store.runs_between(start, end)
    if not runs or all(r["report_sent_at"] for r in runs):
        return  # nothing sent this week, or already reported

    run_ids = [r["id"] for r in runs]
    target = settings.weekly_report_chat()
    chats = [target] if target is not None else app.store.run_chats(run_ids)
    for chat in dict.fromkeys(chats):
        try:
            await send_report(bot, app, chat, run_ids, week_title(start))
        except Exception:
            log.exception("Weekly report to %s failed", chat)
    app.store.mark_report_sent(run_ids)
    log.info("Weekly report sent for runs %s", run_ids)


async def weekly_report_loop(bot: Bot, app: App) -> None:
    """Checks every minute; sends once per week on REPORT_DAY after REPORT_TIME.
    If the bot was offline at that moment it sends as soon as it starts (same day)."""
    from .cleanup import maybe_monday_cleanup  # local import: cleanup imports this module

    while True:
        try:
            await maybe_send_weekly_report(bot, app)
        except Exception:
            log.exception("Weekly report check failed")
        try:
            await maybe_monday_cleanup(bot, app)
        except Exception:
            log.exception("Monday cleanup check failed")
        await asyncio.sleep(CHECK_EVERY_SECONDS)
