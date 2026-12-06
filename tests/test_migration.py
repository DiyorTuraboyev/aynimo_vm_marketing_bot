"""Group upgraded to supergroup: the bot follows the new chat id by itself."""
import asyncio

from aiogram.exceptions import TelegramMigrateToChat
from aiogram.methods import SendMessage

from vm_marketing_bot.migration import ChatMigration
from vm_marketing_bot.storage import Storage

OLD, NEW = -5211229425, -1005915279077


def test_request_is_repeated_with_new_id_and_remembered(tmp_path):
    store = Storage(tmp_path / "m.db")
    calls = []

    async def make_request(bot, method):
        calls.append(method.chat_id)
        if method.chat_id == OLD:
            raise TelegramMigrateToChat(method=method, message="upgraded", migrate_to_chat_id=NEW)
        return "ok"

    mw = ChatMigration(store)
    assert asyncio.run(mw(make_request, None, SendMessage(chat_id=OLD, text="x"))) == "ok"
    assert calls == [OLD, NEW]

    # after a restart the mapping is still known: the old id is never tried again
    calls.clear()
    mw2 = ChatMigration(store)
    assert asyncio.run(mw2(make_request, None, SendMessage(chat_id=OLD, text="y"))) == "ok"
    assert calls == [NEW]
    assert mw2.resolve(OLD) == NEW and mw2.resolve(123) == 123
