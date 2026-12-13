# meta developer: @hardst1ly
# scope: hikka_only
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Text-only manual BFG bridge for Hikka. No automatic farming."""
import asyncio
import re
import time
from collections import OrderedDict

from telethon.errors import FloodWaitError, MessageNotModifiedError
from .. import loader

__version__ = (2, 3, 0)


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

    _PROMO = re.compile(
        r"любишь\s+кофе|нажми\s*[,!:\-—]?\s*чтобы\s+выпить|"
        r"собери\s+(?:свой\s+)?гарем|"
        r"(?:^|\s)реклама\s*[:!]|"
        r"подпишись\s+на|подписывайся\s+на|"
        r"переходи\s+(?:по\s+ссылке|в\s+(?:бот|канал))|"
        r"рекламная\s+интеграция",
        re.IGNORECASE,
    )
    _URL = re.compile(
        r"(?i)(?:https?://|tg://|www\.)[^\s<>()]+|"
        r"(?<![\w@])(?:[\w-]+\.)+(?:[a-z]{2,24}|рф|рус|қаз)"
        r"(?![\w])(?:/[^\s<>()]*)?"
    )
    _MENTION = re.compile(r"(?<!\w)@[A-Za-z0-9_]{3,}")
    _LINK_TYPES = {"MessageEntityTextUrl", "MessageEntityUrl",
                   "MessageEntityEmail", "MessageEntityMention",
                   "MessageEntityMentionName", "InputMessageEntityMentionName"}
    _GAME_LINE = re.compile(
        r"^\s*[\W_]*(?:ник|деньги|баланс|йены|банк|биткоины|"
        r"кэш|уровень|опыт|клан|доход|налог|стоимость|"
        r"ресурс|количество|место|игрок)\s*[:：]|"
        r"^\s*[\W_]*\d+[.)]\s",
        re.IGNORECASE,
    )

    @classmethod
    def _clean_response(cls, text, entities=None):
        """Keep game text, discard promotional footers and clickable links."""
        links = [
            (int(e.offset), int(e.offset) + int(e.length))
            for e in (entities or [])
            if type(e).__name__ in cls._LINK_TYPES
        ]
        blocks, block = [], []
        offset = 0
        for raw in str(text or "").splitlines(keepends=True):
            line = raw.rstrip("\r\n")
            width = len(line.encode("utf-16-le")) // 2
            end = offset + width
            has_link = any(x < end and y > offset for x, y in links)
            offset += len(raw.encode("utf-16-le")) // 2
            if not line.strip():
                if block:
                    blocks.append(block)
                    block = []
                continue
            block.append((line, has_link or bool(cls._URL.search(line))))
        if block:
            blocks.append(block)

        cleaned = []
        for index, block in enumerate(blocks):
            # BFG often appends a separate promotional paragraph with a
            # hidden Telegram link. Do not copy that footer into the group.
            if (index > 0 and index == len(blocks) - 1
                    and len(block) <= 4 and any(link for _, link in block)
                    and not any(cls._GAME_LINE.search(line) for line, _ in block)):
                continue
            kept = []
            for line, linked in block:
                if cls._PROMO.search(line):
                    continue
                # Isolated linked last line may be an unrecognized ad.
                if (linked and index == len(blocks) - 1
                        and len(block) > 1 and line == block[-1][0]
                        and not cls._GAME_LINE.search(line)):
                    continue
                line = cls._URL.sub("", line)
                line = cls._MENTION.sub("", line).strip()
                if line and any(char.isalnum() for char in line):
                    kept.append(line)
            if kept:
                cleaned.append("\n".join(kept))
        return "\n\n".join(cleaned)

    async def _reply(self, origin, text):
        if self._closing:
            return
        # Plain text only: never propagate BFG's hyperlink entities.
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
        try:
            await origin.edit(chunks[0], parse_mode=None, link_preview=False)
        except MessageNotModifiedError:
            pass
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
        text = self._clean_response(response.raw_text, response.entities)
        await self._reply(origin, text or "BFG не прислал игрового текста без ссылок и рекламы.")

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
