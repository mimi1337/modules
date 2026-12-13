# meta developer: @hardst1ly
# scope: hikka_only
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Text-only manual BFG bridge for Hikka. No automatic farming."""
import asyncio
import time
from collections import OrderedDict

from telethon.errors import FloodWaitError, MessageNotModifiedError, RPCError
from .. import loader

__version__ = (2, 2, 0)


@loader.tds
class MiMiBFGMod(loader.Module):
    """Use !команда to play BFG from any chat. No inline interface."""
    strings = {"name": "MiMiBFG"}
    BOT = "@bforgame_bot"
    ALIASES = {"б": "баланс"}

    def __init__(self):
        self._owner = None
        self._bot = None
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._wait_until = 0.0
        self._closing = False
        self._seen = OrderedDict()

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)

    async def on_unload(self):
        self._closing = True
        self._seen.clear()

    async def _entity(self):
        if self._bot is None:
            bot = await self._client.get_entity(self.BOT)
            if not getattr(bot, "bot", False):
                raise ValueError("BFG не является ботом")
            self._bot = bot
        return self._bot

    async def _throttle(self):
        now = time.monotonic()
        if now < self._wait_until:
            raise ValueError("FloodWait: {} сек.".format(int(self._wait_until-now)+1))
        delay = self._last + 3.2 - now
        if delay > 0:
            await asyncio.sleep(delay)
        if self._closing:
            raise ValueError("Модуль выгружен")
        self._last = time.monotonic()

    async def _reply(self, origin, text, entities=None):
        if self._closing:
            return
        # Edit the original command instead of sending a second message.
        # Keep Telegram's UTF-16 limit without splitting surrogate pairs.
        text = str(text)
        chunks = []
        start = units = 0
        for index, char in enumerate(text):
            size = 2 if ord(char) > 0xFFFF else 1
            if units + size > 4096:
                chunks.append(text[start:index])
                start, units = index, 0
            units += size
        chunks.append(text[start:])
        # Preserve the original BFG formatting when it fits in one message.
        try:
            if len(chunks) == 1 and entities:
                try:
                    await origin.edit(chunks[0], formatting_entities=entities,
                                      link_preview=False)
                except RPCError as exc:
                    if getattr(exc, "code", None) != 400:
                        raise
                    await origin.edit(chunks[0], parse_mode=None, link_preview=False)
            else:
                await origin.edit(chunks[0], parse_mode=None, link_preview=False)
        except MessageNotModifiedError:
            pass
        # Only responses exceeding the Telegram message limit need extra messages.
        for chunk in chunks[1:]:
            if self._closing:
                break
            await origin.reply(chunk, parse_mode=None, link_preview=False)

    async def _send(self, origin, bot, command):
        await self._throttle()
        async with self._client.conversation(bot, timeout=25, total_timeout=35,
                                             exclusive=True) as conv:
            sent = await conv.send_message(command, parse_mode=None)
            response = await conv.get_response(sent)
        await self._reply(
            origin, response.raw_text or "Ответ BFG не содержит текста.",
            entities=response.entities if response.raw_text else None,
        )

    async def _dispatch(self, message, command):
        if self._closing or self._owner is None or not message.out or message.sender_id != self._owner:
            return
        if self._bot is not None and message.chat_id == self._bot.id:
            return
        if self._lock.locked():
            return await self._reply(message, "Дождись предыдущего ответа.")
        async with self._lock:
            try:
                if (not command or len(command) > 300 or
                        any(ord(c) < 32 for c in command)):
                    raise ValueError("Одна команда, до 300 символов.")
                bot = await self._entity()
                if message.chat_id == bot.id:
                    return
                command = self.ALIASES.get(command.casefold(), command)
                await self._reply(message, "⏳ BFG: " + command + "…")
                await self._send(message, bot, command)
            except FloodWaitError as exc:
                self._wait_until = time.monotonic() + max(1, exc.seconds)
                await self._reply(message, "FloodWait: {} сек. Автоповтора нет.".format(exc.seconds))
            except asyncio.TimeoutError:
                await self._reply(message, "Бот не ответил вовремя. Проверь ЛС BFG перед повтором.")
            except Exception as exc:
                await self._reply(message, "Ошибка: " + (str(exc)[:250] if isinstance(exc, ValueError) else type(exc).__name__))

    @loader.watcher("out", "only_messages", "no_media")
    async def watcher(self, message):
        if (self._closing or self._owner is None or not message.out
                or message.sender_id != self._owner
                or getattr(message, "fwd_from", None) or getattr(message, "via_bot_id", None)):
            return
        text = (message.raw_text or "").strip()
        if not text.startswith("!") or text.startswith("!!"):
            return
        command = text[1:].strip()
        if not command:
            return
        seen = (message.chat_id, message.id)
        if seen in self._seen:
            return
        self._seen[seen] = True
        while len(self._seen) > 512:
            self._seen.popitem(last=False)
        await self._dispatch(message, command)
