"""'🗂 Modellarni ko'rish' — browse the MODEL SHOW Excel one product card at a time.

Each card = product photo + every value from its Excel row, and three answer buttons:
🔥 Aksiyaga · 👍 Yaxshi model · 🔄 Transfer. Every answer is saved with the person's
nickname (@username) and can be downloaded as an Excel table.

Replacing the file: an admin sends a new MODEL SHOW Excel to the bot in private chat —
it becomes the active list (answers for the old file stay in the database).
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)

from .captions import CAPTION_LIMIT, escape
from .config import now

if TYPE_CHECKING:
    from .handlers import App

log = logging.getLogger(__name__)
router = Router(name="models")

CHOICES: dict[str, str] = {"a": "🔥 Aksiyaga", "y": "👍 Yaxshi model", "t": "🔄 Transfer"}
CHOICE_TITLES: dict[str, str] = {"a": "Aksiyaga", "y": "Yaxshi model", "t": "Transfer"}
NO_PHOTO_KEY = "__models_no_photo__"


class ModelsFormatError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Excel -> items
# ---------------------------------------------------------------------------

FIELDS: dict[str, tuple[str, ...]] = {
    "brand": ("бренд", "brand", "brend"),
    "category": ("категория", "category", "kategoriya"),
    "subcategory": ("подкатегория", "subcategory", "podkategoriya"),
    "model": ("модель", "model"),
    "name": ("наименование", "name", "nomi"),
    "price": ("price", "цена", "narx", "narxi"),
    "photo": ("photo_path", "photo path"),
    "stock_total": ("stock total", "total stock", "jami qoldiq"),
    "sales_total": ("sales total", "total sales", "jami sotuv"),
    "days_after_last_sale": ("days after last sale",),
    "lw_sale_qty": ("lw sale qty", "lw sales qty", "last week sale qty"),
}
IGNORED = {"photo", "rasm", "image", ""}  # the "Photo" placeholder column
STORE_RE = re.compile(
    r"^([sw]\d{1,2})\s*(stock|sales|last received date|shelf life|last sale date|days after last sale)$"
)
STORE_FIELD = {
    "stock": "stock", "sales": "sales", "last received date": "received", "shelf life": "shelf",
    "last sale date": "last_sale", "days after last sale": "days",
}


def _norm(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().lower()


def _field_of(header: str) -> str | None:
    for field, aliases in FIELDS.items():
        if header in aliases:
            return field
    return None


def _int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).replace(" ", "").replace(",", ".")
    try:
        return int(float(text))
    except ValueError:
        return None


def _date(value) -> str | None:
    """Real dates only: empty Excel dates come as 00:00 time / 1899 and mean "no date"."""
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date) and value.year >= 2000:
        return value.isoformat()
    return None


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y") if value.year >= 2000 else ""
    text = str(value).strip()
    return "" if text.startswith("=") else text  # formula without a saved value


def _header_row(rows: list[tuple]) -> int | None:
    for i, row in enumerate(rows):
        headers = {_norm(c) for c in row}
        if "photo_path" in headers and ({"модель", "model"} & headers):
            return i
    return None


def is_models_file(path: Path) -> bool:
    """True for a MODEL SHOW file (photo + model + store stock/sales, no Department/Comment)."""
    from openpyxl import load_workbook

    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception:
        return False
    try:
        rows = [tuple(r) for r in wb.worksheets[0].iter_rows(min_row=1, max_row=10, values_only=True)]
    finally:
        wb.close()
    i = _header_row(rows)
    if i is None:
        return False
    headers = {_norm(c) for c in rows[i]}
    if headers & {"department", "comment", "izoh", "bo'lim"}:
        return False
    return bool(headers & {"stock total", "sales total"} or any(STORE_RE.match(h) for h in headers))


def load_models(path: Path) -> list[dict]:
    """Every product row -> dict with all its values (stores grouped)."""
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = [tuple(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    finally:
        wb.close()
    head = _header_row(rows[:10])
    if head is None:
        raise ModelsFormatError("Modellar fayli emas: 'Модель' va 'PHOTO_PATH' ustunlari topilmadi.")

    columns = []  # (index, kind, key, original header)
    for i, raw in enumerate(rows[head]):
        header = _norm(raw)
        store = STORE_RE.match(header)
        if store:
            columns.append((i, "store", (store.group(1).upper(), STORE_FIELD[store.group(2)]), str(raw).strip()))
        elif (field := _field_of(header)) is not None:
            columns.append((i, "field", field, str(raw).strip()))
        elif header not in IGNORED:
            columns.append((i, "extra", header, str(raw).strip()))

    items = []
    for number, row in enumerate(rows[head + 1:], start=head + 2):
        item: dict = {"row": number, "stores": {}, "extra": []}
        for i, kind, key, title in columns:
            value = row[i] if i < len(row) else None
            if kind == "field":
                if key in ("price", "stock_total", "sales_total", "days_after_last_sale", "lw_sale_qty"):
                    item[key] = _int(value)
                else:
                    item[key] = _text(value)
            elif kind == "store":
                code, part = key
                store = item["stores"].setdefault(code, {})
                store[part] = _date(value) if part in ("received", "last_sale") else _int(value)
            elif (text := _text(value)):
                item["extra"].append([title, text])
        if not (item.get("model") or item.get("name")):
            continue  # empty line
        items.append(item)
    return items


def item_key(item: dict) -> str:
    return item.get("model") or f"row{item['row']}"


# ---------------------------------------------------------------------------
# caption
# ---------------------------------------------------------------------------

def _days_since(iso: str | None, today: date) -> int | None:
    return (today - date.fromisoformat(iso)).days if iso else None


def _short(iso: str | None, today: date) -> str:
    if not iso:
        return "—"
    return f"{date.fromisoformat(iso):%d.%m}({_days_since(iso, today)})"


def _money(value: int | None) -> str:
    return f"{value:,}".replace(",", " ") + " so'm" if value is not None else "—"


def build_caption(item: dict, position: str, today: date | None = None, limit: int = CAPTION_LIMIT) -> str:
    today = today or now().date()
    lines = [f"🗂 <b>{escape(position)}</b>"]
    lines.append(f"🏷 <b>{escape(item.get('model') or item.get('name') or '')}</b>")
    if item.get("name") and item.get("model"):
        lines.append(escape(item["name"]))
    if item.get("brand"):
        lines.append(f"🏢 Brend: <b>{escape(item['brand'])}</b>")
    cats = " › ".join(escape(c) for c in (item.get("category"), item.get("subcategory")) if c)
    if cats:
        lines.append(f"📂 {cats}")
    lines.append(f"💰 Narx: <b>{_money(item.get('price'))}</b>")

    stores = item.get("stores") or {}
    last_days = item.get("days_after_last_sale")
    if last_days is None:
        known = [d for s in stores.values() if (d := _days_since(s.get("last_sale"), today)) is not None]
        last_days = min(known) if known else None
    totals = [
        f"📦 Qoldiq: <b>{item['stock_total'] if item.get('stock_total') is not None else '—'}</b>",
        f"🛒 Sotuv: <b>{item['sales_total'] if item.get('sales_total') is not None else '—'}</b>",
    ]
    if item.get("lw_sale_qty") is not None:
        totals.append(f"LW sotuv: <b>{item['lw_sale_qty']}</b>")
    lines.append(" · ".join(totals))
    if last_days is not None:
        lines.append(f"🕒 Oxirgi sotuvdan: <b>{last_days} kun</b>")

    for title, value in item.get("extra") or []:
        lines.append(f"• {escape(title)}: {escape(value)}")

    table = []
    for code in sorted(stores):
        s = stores[code]
        if not any((s.get("stock"), s.get("sales"), s.get("received"), s.get("last_sale"))):
            continue
        stock = "" if s.get("stock") is None else s["stock"]
        sales = "" if s.get("sales") is None else s["sales"]
        table.append(
            f"{code:<4}{stock:>4}{sales:>4}  {_short(s.get('received'), today):<11}{_short(s.get('last_sale'), today)}"
        )
    head = "\n".join(lines)
    if table:
        title = f"{'':4}{'Qol':>4}{'Sot':>4}  {'Keldi(kun)':<11}Sotildi(kun)"
        while table:
            text = head + "\n<pre>" + escape("\n".join([title, *table])) + "</pre>"
            if len(text) <= limit:
                return text
            table = table[:-2] + ["…"] if len(table) > 1 else []
    return head[:limit]


# ---------------------------------------------------------------------------
# keyboards
# ---------------------------------------------------------------------------

def card_keyboard(set_id: int, idx: int, total: int, counts: dict[str, int], mine: str | None) -> InlineKeyboardMarkup:
    rows = []
    for code, label in CHOICES.items():
        mark = "✅ " if code == mine else ""
        rows.append([InlineKeyboardButton(
            text=f"{mark}{label} ({counts.get(code, 0)})", callback_data=f"md:{set_id}:{idx}:{code}")])
    rows.append([
        InlineKeyboardButton(text="◀️", callback_data=f"md:{set_id}:{idx}:p"),
        InlineKeyboardButton(text=f"{idx + 1}/{total}", callback_data=f"md:{set_id}:{idx}:i"),
        InlineKeyboardButton(text="▶️", callback_data=f"md:{set_id}:{idx}:n"),
    ])
    rows.append([
        InlineKeyboardButton(text="⏭ Javobsiz keyingisi", callback_data=f"md:{set_id}:{idx}:u"),
        InlineKeyboardButton(text="✖️ Yopish", callback_data=f"md:{set_id}:{idx}:x"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def menu_keyboard(app: App, user_id: int, set_id: int) -> InlineKeyboardMarkup:
    rows = [[
        InlineKeyboardButton(text="▶️ Boshidan", callback_data=f"md:{set_id}:0:o"),
        InlineKeyboardButton(text="⏭ Javobsizdan davom", callback_data=f"md:{set_id}:-1:u"),
    ]]
    if app.settings.is_admin(user_id):
        rows.append([InlineKeyboardButton(text="📥 Javoblar (Excel)", callback_data=f"mx:{set_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------------------------------------------------------------------------
# data helpers
# ---------------------------------------------------------------------------

def import_models(app: App, path: Path, uploaded_by: str) -> int:
    items = load_models(path)
    if not items:
        raise ModelsFormatError("Faylda birorta ham model topilmadi.")
    payload = [(item_key(i), json.dumps(i, ensure_ascii=False)) for i in items]
    return app.store.add_model_set(payload, path.name, uploaded_by)


def active_set(app: App):
    """The newest uploaded set; on first use the MODEL SHOW file shipped with the bot."""
    current = app.store.active_model_set()
    if current is None and app.settings.models_file and Path(app.settings.models_file).exists():
        try:
            import_models(app, Path(app.settings.models_file), "standart fayl")
        except Exception:
            log.exception("Could not import default models file")
        current = app.store.active_model_set()
    return current


def _counts(app: App, set_id: int, key: str, user_id: int) -> tuple[dict[str, int], str | None]:
    counts: dict[str, int] = {}
    mine = None
    for vote in app.store.model_votes(set_id, key):
        counts[vote["choice"]] = counts.get(vote["choice"], 0) + 1
        if vote["user_id"] == user_id:
            mine = vote["choice"]
    return counts, mine


def nickname(user) -> str:
    return f"@{user.username}" if getattr(user, "username", None) else (user.full_name or str(user.id))


# ---------------------------------------------------------------------------
# photos
# ---------------------------------------------------------------------------

_PREFETCH: dict[str, asyncio.Task] = {}
PREFETCH_KEEP = 4


async def fetch_photo_bytes(app: App, photo_path: str) -> bytes | None:
    """Downloads a photo from the media server (same as product posts)."""
    import aiohttp

    from .media import ImageFetcher

    async with aiohttp.ClientSession() as session:
        return await ImageFetcher(app.settings, session, parallel=1).fetch(photo_path)


def no_photo_bytes() -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (800, 800), (236, 236, 236))
    ImageDraw.Draw(img).text((330, 390), "Rasm yo'q", fill=(120, 120, 120))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=80)
    return out.getvalue()


def prefetch(app: App, photo_path: str | None) -> None:
    if not photo_path or photo_path in _PREFETCH or app.store.cached_file_id(photo_path):
        return
    while len(_PREFETCH) >= PREFETCH_KEEP:
        _PREFETCH.pop(next(iter(_PREFETCH))).cancel()
    _PREFETCH[photo_path] = asyncio.create_task(fetch_photo_bytes(app, photo_path))


async def _photo_source(app: App, photo_path: str | None) -> tuple[str, str | BufferedInputFile]:
    """(cache key, file_id or upload)."""
    key = photo_path or NO_PHOTO_KEY
    file_id = app.store.cached_file_id(key)
    if file_id:
        return key, file_id
    data = None
    if photo_path:
        task = _PREFETCH.pop(photo_path, None)
        try:
            if task is not None and not task.cancelled():
                data = await task
            if not data:
                data = await fetch_photo_bytes(app, photo_path)
        except Exception as exc:
            log.warning("Model photo %s: %s", photo_path, exc)
    if not data:
        key = NO_PHOTO_KEY
        file_id = app.store.cached_file_id(key)
        if file_id:
            return key, file_id
        data = no_photo_bytes()
    return key, BufferedInputFile(data, filename="model.jpg")


# ---------------------------------------------------------------------------
# showing a card
# ---------------------------------------------------------------------------

def card_view(app: App, set_row, idx: int, user_id: int) -> tuple[dict, str, InlineKeyboardMarkup]:
    row = app.store.model_item(set_row["id"], idx)
    item = json.loads(row["data"])
    counts, mine = _counts(app, set_row["id"], row["item_key"], user_id)
    caption = build_caption(item, f"{idx + 1}/{set_row['count']}", limit=CAPTION_LIMIT - 60)
    if mine:
        caption = caption.replace("\n", f"\nSizning javobingiz: <b>{CHOICES[mine]}</b>\n", 1)
    return item, caption, card_keyboard(set_row["id"], idx, set_row["count"], counts, mine)


async def show_card(bot: Bot, app: App, chat_id: int, set_row, idx: int, user_id: int,
                    message: Message | None = None, photo_changed: bool = True) -> None:
    item, caption, keyboard = card_view(app, set_row, idx, user_id)
    if message is not None and not photo_changed:
        try:
            await bot.edit_message_caption(chat_id=chat_id, message_id=message.message_id,
                                           caption=caption, reply_markup=keyboard)
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc).lower():
                raise
        return

    for attempt in range(2):
        key, photo = await _photo_source(app, item.get("photo"))
        try:
            if message is None:
                msg = await bot.send_photo(chat_id=chat_id, photo=photo, caption=caption, reply_markup=keyboard)
            else:
                msg = await bot.edit_message_media(
                    chat_id=chat_id, message_id=message.message_id,
                    media=InputMediaPhoto(media=photo, caption=caption), reply_markup=keyboard,
                )
        except TelegramBadRequest as exc:
            if "not modified" in str(exc).lower():
                break
            if isinstance(photo, str) and attempt == 0:  # stale file_id — upload again
                app.store.forget_file_id(key)
                continue
            raise
        if not isinstance(photo, str) and getattr(msg, "photo", None):
            app.store.cache_file_id(key, msg.photo[-1].file_id)
        break

    # next card's photo is downloaded while the person looks at this one
    nxt = app.store.model_item(set_row["id"], idx + 1)
    if nxt is not None:
        prefetch(app, json.loads(nxt["data"]).get("photo"))


def next_unanswered(app: App, set_row, after: int, user_id: int) -> int | None:
    done = app.store.answered_keys(set_row["id"], user_id)
    items = app.store.model_items(set_row["id"])
    order = items[after + 1:] + items[: after + 1]
    for row in order:
        if row["item_key"] not in done:
            return row["idx"]
    return None


def menu_text(app: App, set_row, user_id: int) -> str:
    answered = len(app.store.answered_keys(set_row["id"], user_id))
    created = datetime.strptime(set_row["created_at"], "%Y-%m-%d %H:%M:%S").strftime("%d.%m.%Y %H:%M")
    text = (
        "🗂 <b>Modellarni ko'rish</b>\n\n"
        f"📄 Fayl: <code>{escape(set_row['source_file'] or '')}</code>\n"
        f"🕒 Yuklangan: {created}\n"
        f"📦 Jami: <b>{set_row['count']}</b> ta model\n"
        f"✍️ Siz javob berdingiz: <b>{answered}</b> ta\n\n"
        "Har bir model ostida: 🔥 Aksiyaga · 👍 Yaxshi model · 🔄 Transfer.\n"
        "Javob bersangiz, keyingi model avtomatik ochiladi."
    )
    if app.settings.is_admin(user_id):
        text += "\n\n<i>Faylni almashtirish: yangi MODEL SHOW Excel faylni shu chatga yuboring.</i>"
    return text


# ---------------------------------------------------------------------------
# Excel with answers
# ---------------------------------------------------------------------------

def answers_excel(app: App, set_id: int) -> bytes:
    from openpyxl import Workbook

    items = {r["item_key"]: json.loads(r["data"]) for r in app.store.model_items(set_id)}
    votes = app.store.model_votes(set_id)

    wb = Workbook()
    ws = wb.active
    ws.title = "Javoblar"
    ws.append(["Модель", "Бренд", "Категория", "Подкатегория", "Narx", "Javob", "Nickname", "Ism", "User ID", "Vaqt"])
    for v in votes:
        it = items.get(v["item_key"], {})
        ws.append([
            it.get("model") or v["item_key"], it.get("brand"), it.get("category"), it.get("subcategory"),
            it.get("price"), CHOICE_TITLES.get(v["choice"], v["choice"]),
            f"@{v['username']}" if v["username"] else "", v["user_name"], v["user_id"], v["voted_at"],
        ])

    summary = wb.create_sheet("Modellar")
    header = ["Модель", "Бренд", "Категория", "Подкатегория", "Narx", "Qoldiq", "Sotuv"]
    for title in CHOICE_TITLES.values():
        header += [f"{title} (soni)", f"{title} (kim)"]
    summary.append(header)
    by_item: dict[str, dict[str, list[str]]] = {}
    for v in votes:
        who = f"@{v['username']}" if v["username"] else (v["user_name"] or str(v["user_id"]))
        by_item.setdefault(v["item_key"], {}).setdefault(v["choice"], []).append(who)
    for key, it in items.items():
        row = [it.get("model") or key, it.get("brand"), it.get("category"), it.get("subcategory"),
               it.get("price"), it.get("stock_total"), it.get("sales_total")]
        for code in CHOICE_TITLES:
            people = by_item.get(key, {}).get(code, [])
            row += [len(people), ", ".join(people)]
        summary.append(row)

    for sheet in wb.worksheets:
        for col in sheet.columns:
            width = max(len(str(c.value or "")) for c in col)
            sheet.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 50)
        sheet.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# handlers
# ---------------------------------------------------------------------------

async def _deny(callback: CallbackQuery) -> None:
    await callback.answer("⛔ Bu bo'lim faqat adminlar va VM / Marketing xodimlari uchun.", show_alert=True)


async def open_menu(bot: Bot, app: App, chat_id: int, user_id: int) -> None:
    set_row = active_set(app)
    if set_row is None:
        await bot.send_message(chat_id, "🗂 Modellar fayli hali yuklanmagan. Admin MODEL SHOW Excel "
                                        "faylni botga yuborishi kerak.")
        return
    await bot.send_message(chat_id, menu_text(app, set_row, user_id),
                           reply_markup=menu_keyboard(app, user_id, set_row["id"]))


@router.callback_query(F.data == "models:menu")
async def cb_models_menu(callback: CallbackQuery, bot: Bot, app: App) -> None:
    if not app.settings.can_view_models(callback.from_user.id):
        return await _deny(callback)
    await callback.answer()
    await open_menu(bot, app, callback.message.chat.id, callback.from_user.id)


@router.callback_query(F.data.startswith("md:"))
async def cb_model_card(callback: CallbackQuery, bot: Bot, app: App) -> None:
    user = callback.from_user
    if not app.settings.can_view_models(user.id):
        return await _deny(callback)
    try:
        _, set_id, idx, action = callback.data.split(":")
        set_id, idx = int(set_id), int(idx)
    except ValueError:
        return await callback.answer()

    set_row = active_set(app)
    if set_row is None or set_row["id"] != set_id:
        return await callback.answer("⚠️ Yangi modellar fayli yuklangan. /start → 🗂 Modellarni ko'rish",
                                     show_alert=True)
    total = set_row["count"]
    chat_id = callback.message.chat.id
    on_card = action not in ("o",) and not (action == "u" and idx < 0)  # menu buttons send a new card
    message = callback.message if on_card else None

    if action == "i":
        return await callback.answer(f"{idx + 1}-model, jami {total} ta")
    if action == "x":
        await callback.answer()
        try:
            await callback.message.delete()
        except TelegramBadRequest:
            pass
        return

    toast = None
    target, photo_changed = idx, True
    if action in CHOICES:
        row = app.store.model_item(set_id, idx)
        _, mine = _counts(app, set_id, row["item_key"], user.id)
        if mine == action:  # same button again = take the answer back
            app.store.set_model_vote(set_id, row["item_key"], user.id, user.full_name, user.username, None)
            toast, photo_changed = "Javob olib tashlandi", False
        else:
            app.store.set_model_vote(set_id, row["item_key"], user.id, user.full_name, user.username, action)
            toast = f"✅ Saqlandi: {CHOICE_TITLES[action]}"
            if idx + 1 < total:
                target = idx + 1  # next model opens automatically
            else:
                photo_changed = False
                toast += " — bu oxirgi model"
    elif action == "p":
        target = (idx - 1) % total
    elif action == "n":
        target = (idx + 1) % total
    elif action == "u":
        found = next_unanswered(app, set_row, idx, user.id)
        if found is None:
            return await callback.answer("🎉 Hamma modellarga javob berdingiz!", show_alert=True)
        target = found
    elif action == "o":
        target = 0

    try:
        await callback.answer(toast or None)
    except TelegramBadRequest:
        pass
    try:
        await show_card(bot, app, chat_id, set_row, target, user.id, message, photo_changed and target != idx)
    except Exception as exc:
        log.exception("Model card failed")
        await bot.send_message(chat_id, f"❌ Modelni ko'rsatib bo'lmadi: <code>{escape(str(exc))}</code>")


@router.callback_query(F.data.startswith("mx:"))
async def cb_models_excel(callback: CallbackQuery, bot: Bot, app: App) -> None:
    if not app.settings.is_admin(callback.from_user.id):
        return await callback.answer("⛔ Faqat adminlar uchun.", show_alert=True)
    try:
        set_id = int(callback.data.split(":", 1)[1])
    except ValueError:
        return await callback.answer()
    await callback.answer("Tayyorlanmoqda...")
    data = await asyncio.to_thread(answers_excel, app, set_id)
    votes = len(app.store.model_votes(set_id))
    await bot.send_document(
        callback.message.chat.id,
        BufferedInputFile(data, filename=f"model_javoblar_{now():%Y%m%d_%H%M}.xlsx"),
        caption=f"📥 Modellar bo'yicha javoblar: {votes} ta",
    )


async def handle_upload(bot: Bot, app: App, message: Message, path: Path) -> bool:
    """Called for every Excel an admin sends. Returns True if it was a MODEL SHOW file
    (then it replaces the active models list)."""
    if not await asyncio.to_thread(is_models_file, path):
        return False
    user = message.from_user
    try:
        set_id = await asyncio.to_thread(import_models, app, path, nickname(user))
    except Exception as exc:
        log.exception("Models import failed")
        await message.answer(f"❌ Modellar faylini o'qib bo'lmadi:\n<code>{escape(str(exc))}</code>")
        return True
    set_row = app.store.active_model_set()
    await message.answer(
        f"✅ <b>Modellar fayli yangilandi</b>: {set_row['count']} ta model.\n"
        "Endi 🗂 Modellarni ko'rish shu fayldan ishlaydi. Eski fayl javoblari saqlanib qoladi.",
        reply_markup=menu_keyboard(app, user.id, set_id),
    )
    return True
