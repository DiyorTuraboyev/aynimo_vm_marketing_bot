"""Group behaviour: the bot only manages ITS OWN messages.

Messages written by people (texts, commands, "X joined" notices, ...) are never deleted.
The bot deletes only what it sent itself: last week's product posts (Monday cleanup,
/clear) and its own short helper replies below.

  * /chatid in the group -> the bot answers with the chat ID; its answer disappears after 1 minute.
  * other commands in the group -> a short reply with a button that opens the private chat
    with the bot (commands work there); the reply disappears after 1 minute.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, F, Router
from aiogram.types import Message

log = logging.getLogger(__name__)

router = Router(name="group")
router.message.filter(F.chat.type.in_({"group", "supergroup"}))

REPLY_SECONDS = 60


async def _delete(bot: Bot, chat_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as exc:  # no rights / already deleted
        log.debug("Could not delete %s in %s: %s", message_id, chat_id, exc)


async def _delete_later(bot: Bot, chat_id: int, message_ids: list[int], seconds: int) -> None:
    await asyncio.sleep(seconds)
    for message_id in message_ids:
        await _delete(bot, chat_id, message_id)


@router.message(F.text.regexp(r"^/chatid(@\w+)?(\s|$)"))
async def chatid_in_group(message: Message, bot: Bot) -> None:
    user = message.from_user
    reply = await message.answer(
        f"Chat ID: <code>{message.chat.id}</code>\n"
        + (f"Sizning ID: <code>{user.id}</code>\n" if user else "")
        + f"<i>Bu xabar {REPLY_SECONDS} soniyada o'chadi.</i>"
    )
    # only the bot's own answer is removed; the person's /chatid stays
    asyncio.create_task(_delete_later(bot, message.chat.id, [reply.message_id], REPLY_SECONDS))


@router.message(F.text.startswith("/"))
async def command_in_group(message: Message, bot: Bot) -> None:
    """Commands work in the private chat with the bot: show a button that opens it.
    The person's message is left alone; only the bot's reply disappears later."""
    from .reports import bot_chat_keyboard

    markup = await bot_chat_keyboard(bot)
    if markup is None:
        return
    try:
        reply = await bot.send_message(
            message.chat.id,
            f"Buyruqlar bot bilan shaxsiy chatda ishlaydi 👇\n<i>Bu xabar {REPLY_SECONDS} soniyada o'chadi.</i>",
            reply_markup=markup,
            message_thread_id=getattr(message, "message_thread_id", None),
        )
    except Exception as exc:
        log.debug("Could not send bot link in %s: %s", message.chat.id, exc)
        return
    asyncio.create_task(_delete_later(bot, message.chat.id, [reply.message_id], REPLY_SECONDS))
