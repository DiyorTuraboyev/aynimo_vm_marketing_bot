"""Proof of work behind "✅ Bajarildi".

Pressing "✅ Bajarildi" under a post no longer marks it done by itself. The button opens the
private chat with the bot (t.me/<bot>?start=done_<post id>), where the person sends a report:

  * VM        -> a comment (what was done) + photo(s) of the finished work;
  * MARKETING -> a comment + link(s) to the ads that were posted (photos optional).

"📤 Hisobotni yuborish" checks that everything required is there, posts the report in the group
as a reply under the product post, and only then marks the post done. The report is saved in
the database and goes into the weekly Excel ("Xodim izohi", "Reklama linklari", "Rasmlar").
"""
from __future__ import annotations

import asyncio
import logging
import re
from html import escape
from typing import TYPE_CHECKING

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart, Filter
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
    ReplyParameters,
)

from .captions import CAPTION_LIMIT, TEXT_LIMIT
from .config import DEPARTMENT_TITLES, now
from .sender import tg_retry

if TYPE_CHECKING:
    from .handlers import App

log = logging.getLogger(__name__)

router = Router(name="proofs")
router.message.filter(F.chat.type == "private")

START_PREFIX = "done_"
MAX_PHOTOS = 10  # one Telegram album
URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
ALBUM_WAIT = 1.5  # seconds: answer once per album, not once per photo

_album_replies: set[str] = set()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

async def deep_link(bot: Bot, post_id: int) -> str | None:
    try:
        me = await bot.me()
    except Exception as exc:
        log.warning("Could not get bot username: %s", exc)
        return None
    username = getattr(me, "username", None)
    return f"https://t.me/{username}?start={START_PREFIX}{post_id}" if username else None


def _lines(value: str | None) -> list[str]:
    return [x for x in (value or "").split("\n") if x]


def missing(department: str, proof) -> list[str]:
    """What is still needed before the report can be sent."""
    need = []
    if not (proof["comment"] or "").strip():
        need.append("✍️ izoh")
    if department == "VM" and not _lines(proof["photos"]):
        need.append("📷 kamida 1 ta rasm")
    if department == "MARKETING" and not _lines(proof["links"]):
        need.append("🔗 kamida 1 ta reklama linki")
    return need


def product_title(post) -> str:
    model = (post["model"] or "").strip()
    name = (post["name"] or "").strip()
    return " — ".join(x for x in (model, name) if x) or f"#{post['id']}"


def instructions(post) -> str:
    icon, title = DEPARTMENT_TITLES.get(post["department"], ("", post["department"]))
    lines = [
        f"{icon} <b>{title} vazifasi bo'yicha hisobot</b>",
        f"📦 {escape(product_title(post))}",
    ]
    if post["note"]:
        lines.append(f"📝 <i>{escape(post['note'])}</i>")
    lines += ["", "Quyidagilarni shu chatga yuboring:", "✍️ <b>Izoh</b> — nima qilindi (matn)"]
    if post["department"] == "VM":
        lines.append("📷 <b>Rasm</b> — bajarilgan ishning surati (1–10 ta)")
    else:
        lines.append("🔗 <b>Reklama linklari</b> — Instagram, Telegram, Facebook va h.k. postlar")
        lines.append("📷 Skrinshot — ixtiyoriy")
    lines += ["", "Hammasi tayyor bo'lgach <b>📤 Hisobotni yuborish</b> tugmasini bosing."]
    return "\n".join(lines)


def status_text(post, proof) -> str:
    comment = (proof["comment"] or "").strip()
    links = _lines(proof["links"])
    photos = _lines(proof["photos"])
    lines = [f"🗂 <b>Hisobot holati</b> · {escape(product_title(post))}", ""]
    lines.append(f"✍️ Izoh: {escape(comment[:300]) if comment else '—'}")
    if post["department"] == "MARKETING" or links:
        lines.append(f"🔗 Linklar: {len(links)} ta")
        lines.extend(f"   • {escape(link[:100])}" for link in links[:10])
    lines.append(f"📷 Rasmlar: {len(photos)} ta")
    need = missing(post["department"], proof)
    lines.append("")
    lines.append("❗ Yana kerak: " + ", ".join(need) if need else "✅ Hammasi tayyor — yuborishingiz mumkin.")
    return "\n".join(lines)


def proof_keyboard(post_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 Hisobotni yuborish", callback_data=f"proof:send:{post_id}")],
        [
            InlineKeyboardButton(text="🔄 Qaytadan", callback_data=f"proof:reset:{post_id}"),
            InlineKeyboardButton(text="❌ Bekor", callback_data=f"proof:cancel:{post_id}"),
        ],
    ])


def split_links(text: str, entities) -> tuple[str, list[str]]:
    """Separates links from the comment text. Uses Telegram's own link detection
    (it also finds bare "instagram.com/p/..." links) and falls back to a regex."""
    links: list[str] = []
    spans: list[str] = []
    for entity in entities or []:
        if entity.type == "url":
            value = entity.extract_from(text)
            links.append(value)
            spans.append(value)
        elif entity.type == "text_link" and entity.url:
            links.append(entity.url)
    for value in URL_RE.findall(text):
        if value not in links:
            links.append(value)
            spans.append(value)
    comment = text
    for value in spans:
        comment = comment.replace(value, " ")
    comment = "\n".join(" ".join(line.split()) for line in comment.splitlines()).strip()
    return comment, list(dict.fromkeys(links))


class HasDraft(Filter):
    """The person is filling in a report right now."""

    async def __call__(self, message: Message, app: App) -> bool | dict:
        if not message.from_user:
            return False
        proof = app.store.active_proof(message.from_user.id)
        if proof is None:
            return False
        post = app.store.get_post(proof["post_id"])
        return {"proof": proof, "post": post} if post is not None else False


# ---------------------------------------------------------------------------
# private chat: start, collect, send
# ---------------------------------------------------------------------------

@router.message(CommandStart(deep_link=True, magic=F.args.regexp(r"^done_\d+$")))
async def start_proof(message: Message, command: CommandObject, app: App) -> None:
    user = message.from_user
    post_id = int(command.args[len(START_PREFIX):])
    post = app.store.get_post(post_id)
    if post is None or not post["message_id"]:
        await message.answer("❌ Bu post topilmadi (o'chirilgan bo'lishi mumkin).")
        return
    department = post["department"]
    if not app.settings.can_confirm(department, user.id):
        _, title = DEPARTMENT_TITLES.get(department, ("", department))
        await message.answer(f"⛔ Bu {title} bo'limining vazifasi. Faqat {title} xodimlari hisobot beradi.")
        return
    if app.store.confirmations(post_id):
        await message.answer("✅ Bu vazifa allaqachon bajarildi deb belgilangan.")
        return
    app.store.proof_start(post_id, user.id, user.full_name)
    proof = app.store.proof(post_id, user.id)
    await message.answer(instructions(post))
    if proof["comment"] or proof["links"] or proof["photos"]:  # unfinished draft from before
        await message.answer(status_text(post, proof), reply_markup=proof_keyboard(post_id))


async def _reply_status(message: Message, app: App, post) -> None:
    proof = app.store.proof(post["id"], message.from_user.id)
    if proof is not None:
        await message.answer(status_text(post, proof), reply_markup=proof_keyboard(post["id"]))


async def _reply_status_once(message: Message, app: App, post) -> None:
    """An album arrives as several messages: answer once, after the last photo."""
    group = message.media_group_id
    if not group:
        return await _reply_status(message, app, post)
    key = f"{message.from_user.id}:{group}"
    if key in _album_replies:
        return
    _album_replies.add(key)
    try:
        await asyncio.sleep(ALBUM_WAIT)
        await _reply_status(message, app, post)
    finally:
        _album_replies.discard(key)


@router.message(F.photo, HasDraft())
async def proof_photo(message: Message, app: App, proof, post) -> None:
    photos = _lines(proof["photos"])
    if len(photos) >= MAX_PHOTOS:
        await message.answer(f"⚠️ Ko'pi bilan {MAX_PHOTOS} ta rasm. Ortiqchasi qabul qilinmadi.")
        return
    comment, links = split_links(message.caption or "", message.caption_entities)
    app.store.proof_add(post["id"], message.from_user.id, comment, links, [message.photo[-1].file_id])
    await _reply_status_once(message, app, post)


@router.message(F.document, HasDraft())
async def proof_document(message: Message) -> None:
    mime = (message.document.mime_type or "").lower()
    if mime.startswith("image/"):
        await message.answer("📷 Rasmni <b>fayl</b> emas, oddiy <b>rasm</b> sifatida yuboring (Photo).")
    else:
        await message.answer("Hisobot uchun faqat matn (izoh, linklar) va rasm qabul qilinadi.")


@router.message(F.text, ~F.text.startswith("/"), HasDraft())
async def proof_text(message: Message, app: App, proof, post) -> None:
    comment, links = split_links(message.text, message.entities)
    app.store.proof_add(post["id"], message.from_user.id, comment, links)
    await _reply_status(message, app, post)


@router.message(F.video | F.animation | F.voice | F.video_note | F.sticker, HasDraft())
async def proof_other(message: Message) -> None:
    await message.answer("Hisobot uchun matn (izoh, linklar) va rasm yuboring.")


def group_text(post, proof, user_name: str) -> str:
    icon, title = DEPARTMENT_TITLES.get(post["department"], ("", post["department"]))
    lines = [
        f"📎 <b>{icon} {title} hisoboti</b> · {escape(product_title(post))}",
        f"👤 {escape(user_name)} · {now():%d.%m %H:%M}",
        "",
        f"✍️ {escape((proof['comment'] or '').strip())}",
    ]
    links = _lines(proof["links"])
    if links:
        lines.append("")
        lines.append("🔗 <b>Reklama linklari:</b>")
        lines.extend(f"• {escape(link)}" for link in links)
    return "\n".join(lines)


async def post_to_group(bot: Bot, post, proof, user_name: str) -> list[int]:
    """Posts the report under the product post. Returns the new message ids."""
    chat = post["chat_id"]
    chat = int(chat) if str(chat).lstrip("-").isdigit() else chat
    reply = ReplyParameters(message_id=post["message_id"], allow_sending_without_reply=True)
    text = group_text(post, proof, user_name)
    photos = _lines(proof["photos"])
    ids: list[int] = []

    if photos and len(text) <= CAPTION_LIMIT:
        if len(photos) == 1:
            msg = await tg_retry(lambda: bot.send_photo(chat, photos[0], caption=text, reply_parameters=reply))
            return [msg.message_id]
        media = [InputMediaPhoto(media=f, caption=text if i == 0 else None) for i, f in enumerate(photos)]
        msgs = await tg_retry(lambda: bot.send_media_group(chat, media=media, reply_parameters=reply))
        return [m.message_id for m in msgs]

    msg = await tg_retry(lambda: bot.send_message(chat, text[:TEXT_LIMIT], reply_parameters=reply))
    ids.append(msg.message_id)
    if photos:
        media = [InputMediaPhoto(media=f) for f in photos]
        msgs = await tg_retry(lambda: bot.send_media_group(chat, media=media, reply_parameters=reply))
        ids += [m.message_id for m in msgs]
    return ids


@router.callback_query(F.data.startswith("proof:"))
async def cb_proof(callback: CallbackQuery, bot: Bot, app: App) -> None:
    from .handlers import refresh_post, safe_answer  # local import avoids an import cycle

    _, action, raw_id = callback.data.split(":", 2)
    post_id = int(raw_id) if raw_id.isdigit() else 0
    user = callback.from_user
    post = app.store.get_post(post_id)
    proof = app.store.proof(post_id, user.id)
    if post is None or proof is None or proof["submitted_at"] is not None:
        await safe_answer(callback, "Bu hisobot endi faol emas.", alert=True)
        return

    if action == "cancel":
        app.store.proof_cancel(post_id, user.id)
        await callback.message.edit_text("❌ Hisobot bekor qilindi. Post bajarildi deb belgilanmadi.")
        return await safe_answer(callback, "Bekor qilindi")

    if action == "reset":
        app.store.proof_cancel(post_id, user.id)
        app.store.proof_start(post_id, user.id, user.full_name)
        await callback.message.edit_text("🔄 Hisobot tozalandi. Izoh va rasm/linklarni qaytadan yuboring.")
        return await safe_answer(callback, "Tozalandi")

    # action == "send"
    need = missing(post["department"], proof)
    if need:
        return await safe_answer(callback, "Yana kerak: " + ", ".join(need), alert=True)
    if not app.settings.can_confirm(post["department"], user.id):
        return await safe_answer(callback, "⛔ Bu sizning bo'limingiz vazifasi emas.", alert=True)

    try:
        message_ids = await post_to_group(bot, post, proof, user.full_name)
    except Exception as exc:
        log.exception("Proof for post %s could not be posted", post_id)
        await safe_answer(callback, f"Guruhga yuborib bo'lmadi: {exc}"[:190], alert=True)
        return
    for message_id in message_ids:  # deleted together with the post on Monday / by /clear
        app.store.add_run_message(post["run_id"], post["chat_id"], message_id)
    app.store.proof_submit(post_id, user.id, message_ids)
    app.store.add_confirmation(post_id, user.id, user.full_name)
    await refresh_post(bot, app, post_id)
    try:
        await callback.message.edit_text(
            f"✅ <b>Hisobot qabul qilindi</b> · {escape(product_title(post))}\n"
            "Guruhda post ostida chiqdi va vazifa bajarildi deb belgilandi. Rahmat!"
        )
    except TelegramBadRequest:
        pass
    await safe_answer(callback, "✅ Yuborildi")
