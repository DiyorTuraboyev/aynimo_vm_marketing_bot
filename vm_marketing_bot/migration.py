"""Group -> supergroup upgrades.

Turning on Topics (or some other settings) makes Telegram upgrade a group to a
supergroup with a NEW chat id. Every request to the old id then fails with
"group chat was upgraded to a supergroup chat".

This request middleware catches that error, remembers old id -> new id (in the
database, so it survives restarts), and repeats the request with the new id.
From then on every request to the old id is sent to the new one, so GROUP_CHAT_ID
keeps working. (Updating GROUP_CHAT_ID to the new id is still recommended.)
"""
from __future__ import annotations

import logging

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramMigrateToChat

from .storage import Storage

log = logging.getLogger(__name__)

PREFIX = "migrated:"


class ChatMigration(BaseRequestMiddleware):
    def __init__(self, store: Storage):
        self.store = store
        self.moved: dict[str, int] = {old: int(new) for old, new in store.kv_with_prefix(PREFIX).items()}

    def resolve(self, chat_id):
        return self.moved.get(str(chat_id), chat_id)

    async def __call__(self, make_request, bot, method):
        chat_id = getattr(method, "chat_id", None)
        if chat_id is not None and str(chat_id) in self.moved:
            method.chat_id = self.moved[str(chat_id)]
        try:
            return await make_request(bot, method)
        except TelegramMigrateToChat as exc:
            if chat_id is None:
                raise
            new_id = exc.migrate_to_chat_id
            self.moved[str(chat_id)] = new_id
            self.store.set_kv(PREFIX + str(chat_id), str(new_id))
            from . import topics

            topics._forum_cache.clear()  # the new supergroup may have Topics on
            log.warning("Chat %s was upgraded to supergroup %s — using the new id. "
                        "Set GROUP_CHAT_ID=%s in the settings.", chat_id, new_id, new_id)
            method.chat_id = new_id
            return await make_request(bot, method)
