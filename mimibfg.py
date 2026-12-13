# meta developer: @hardst1ly
# scope: hikka_only
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Manual BFG bridge with owner-only original game actions."""
import asyncio
import html
import re
import time
from collections import OrderedDict

from telethon import events
from telethon.tl.types import KeyboardButtonCallback, KeyboardButton
from telethon.errors import FloodWaitError, MessageNotModifiedError
from .. import loader

__version__ = (2, 4, 1)


@loader.tds
class MiMiBFGMod(loader.Module):
    """Use !команда with original BFG game buttons, without ad links."""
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
        self._generation = 0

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
        """Filter ads without dropping linked player names or game paragraphs."""
        # Telegram offsets are UTF-16. Player mentions are not advertising.
        links = []
        for entity in entities or []:
            kind = type(entity).__name__
            if kind == "MessageEntityTextUrl":
                url = str(getattr(entity, "url", "") or "")
                if not re.match(r"tg://user\?id=\d+$", url, re.I):
                    links.append((entity.offset, entity.offset + entity.length))
            elif kind == "MessageEntityUrl":
                links.append((entity.offset, entity.offset + entity.length))

        blocks, block, offset = [], [], 0
        for raw in str(text or "").splitlines(keepends=True):
            line = raw.rstrip("\r\n")
            end = offset + len(line.encode("utf-16-le")) // 2
            linked = any(x < end and y > offset for x, y in links)
            offset += len(raw.encode("utf-16-le")) // 2
            if not line.strip():
                if block:
                    blocks.append(block)
                    block = []
                continue
            block.append((line, linked or bool(cls._URL.search(line))))
        if block:
            blocks.append(block)

        result = []
        for index, block in enumerate(blocks):
            # Strip a separate known promotional block, or a short linked
            # footer after actual game text. Never discard the first game
            # paragraph merely because a player name has a hyperlink.
            promo = any(cls._PROMO.search(line) for line, _ in block)
            game = any(cls._GAME_LINE.search(line) for line, _ in block)
            if not game and (promo and len(block) <= 4):
                # Mixed single paragraphs can contain both result and ad.
                # Only discard the whole paragraph if the first line is an ad.
                if cls._PROMO.search(block[0][0]):
                    continue
            if (result and index == len(blocks) - 1 and len(block) <= 2
                    and not game and all(link or cls._PROMO.search(line)
                                         for line, link in block)):
                continue
            kept = []
            for line, linked in block:
                if cls._PROMO.search(line):
                    continue
                line = cls._MENTION.sub("", cls._URL.sub("", line)).strip()
                if line:
                    kept.append(line)
            if kept:
                result.append("\n".join(kept))
        return "\n\n".join(result).strip()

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

    @classmethod
    def _button_signature(cls, button):
        raw = button.button
        label = str(getattr(raw, "text", "") or "").strip()
        if (not label or cls._PROMO.search(label) or cls._URL.search(label)
                or cls._MENTION.search(label)):
            return None
        if isinstance(raw, KeyboardButtonCallback):
            if getattr(raw, "requires_password", False):
                return None
            data = bytes(raw.data)
            if re.search(rb"(?:^|[_:-])(?:ads?|advert|promo)(?:$|[_:-])", data, re.I):
                return None
            return ("callback", label, data)
        if isinstance(raw, KeyboardButton):
            return ("text", label)
        return None

    def _markup(self, response, generation):
        rows = []
        for i, row in enumerate(response.buttons or []):
            buttons = []
            for j, button in enumerate(row):
                signature = self._button_signature(button)
                if signature is None:
                    continue
                buttons.append({
                    "text": signature[1][:64],
                    "callback": self._game_click,
                    "args": (generation, response.id, i, j, signature),
                })
            if buttons:
                rows.append(buttons)
        return rows

    def _game_text(self, response):
        raw = response.raw_text or getattr(response, "message", "") or ""
        text = self._clean_response(raw, response.entities)
        if text:
            return text
        if self._markup(response, self._generation):
            return "Выбери игровое действие:"
        if raw.strip():
            return "Получен ответ с рекламой или ссылками. Игровой текст не найден."
        if response.media:
            return "BFG прислал медиа без текста. Открой личку бота для просмотра."
        return "BFG прислал пустое сообщение."

    def _has_game_response(self, response):
        raw = response.raw_text or getattr(response, "message", "") or ""
        return bool(self._clean_response(raw, response.entities)
                    or self._markup(response, self._generation))

    @staticmethod
    def _inline_text(text):
        # Escape all original content: never introduce HTML links.
        result, units = [], 0
        for char in text:
            size = 2 if ord(char) > 0xFFFF else 1
            if units + size > 4050:
                result.append("\n…")
                break
            result.append(char)
            units += size
        return html.escape("".join(result))

    async def _request(self, bot, command):
        await self._throttle()
        async with self._client.conversation(bot, timeout=25, total_timeout=35,
                                             exclusive=True) as conv:
            sent = await conv.send_message(command, parse_mode=None)
            response = await conv.get_response(sent)
            if self._has_game_response(response):
                return response
            # Some commands first send an ad, an empty placeholder or media.
            # Wait for the actual result without sending the command twice.
            deadline = time.monotonic() + 6
            for _ in range(4):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    updated = await asyncio.wait_for(
                        conv.get_response(sent), timeout=remaining
                    )
                except asyncio.TimeoutError:
                    break
                response = updated
                if self._has_game_response(response):
                    return response
            # The bot may edit its original placeholder instead of replying.
            updated = await self._client.get_messages(bot, ids=response.id)
            return updated or response

    async def _send(self, origin, bot, command):
        self._generation += 1
        response = await self._request(bot, command)
        text = self._game_text(response)
        rows = self._markup(response, self._generation)
        if rows and not self._closing:
            # A regular user message cannot have inline buttons. Hikka
            # replaces it with an inline message only when actions exist.
            try:
                form = await self.inline.form(
                    text=self._inline_text(text),
                    message=origin,
                    reply_markup=rows,
                    force_me=True,
                    manual_security=True,
                    ttl=900,
                    silent=True,
                )
                if form:
                    return
            except Exception:
                pass
            text += "\n\nКнопки недоступны в этом чате."
        await self._reply(origin, text)

    async def _callback_response(self, bot, msg, i, j):
        future = asyncio.get_running_loop().create_future()
        new = events.NewMessage(chats=bot, incoming=True)
        edit = events.MessageEdited(chats=bot, incoming=True)
        async def on_new(event):
            if not future.done() and event.message.id > msg.id:
                future.set_result(event.message)
        async def on_edit(event):
            if not future.done() and event.message.id == msg.id:
                future.set_result(event.message)
        self._client.add_event_handler(on_new, new)
        self._client.add_event_handler(on_edit, edit)
        try:
            answer = await asyncio.wait_for(msg.click(i, j), 20)
            notice = self._clean_response(getattr(answer, "message", "") or "")
            try:
                response = await asyncio.wait_for(asyncio.shield(future), 5)
            except asyncio.TimeoutError:
                response = await self._client.get_messages(bot, ids=msg.id)
            return response, notice
        finally:
            self._client.remove_event_handler(on_new, new)
            self._client.remove_event_handler(on_edit, edit)
            if not future.done():
                future.cancel()

    async def _game_click(self, call, generation, message_id, i, j, expected):
        if self._closing or getattr(call.from_user, "id", None) != self._owner:
            return await call.answer("Только владелец аккаунта.", show_alert=True)
        if generation != self._generation:
            return await call.answer("Повтори игровую команду: кнопки устарели.", show_alert=True)
        if self._lock.locked():
            return await call.answer("Дождись предыдущего ответа.")
        async with self._lock:
            if generation != self._generation:
                return await call.answer("Кнопки устарели.", show_alert=True)
            self._generation += 1
            try:
                bot = await self._entity()
                msg = await self._client.get_messages(bot, ids=message_id)
                if (not msg or not msg.buttons or i >= len(msg.buttons)
                        or j >= len(msg.buttons[i])
                        or self._button_signature(msg.buttons[i][j]) != expected):
                    return await call.answer("BFG изменил кнопки. Повтори команду.", show_alert=True)
                await call.answer()
                if expected[0] == "text":
                    response = await self._request(bot, expected[1])
                    notice = ""
                else:
                    await self._throttle()
                    response, notice = await self._callback_response(bot, msg, i, j)
                if self._closing:
                    return
                if not response:
                    await call.edit("Нет нового ответа. Проверь BFG перед повтором.", reply_markup=[])
                    return
                text = self._game_text(response)
                if notice and notice not in text:
                    text = notice + "\n\n" + text
                await call.edit(
                    self._inline_text(text),
                    reply_markup=self._markup(response, self._generation),
                    disable_web_page_preview=True,
                )
            except FloodWaitError as exc:
                self._wait_until = time.monotonic() + max(1, exc.seconds)
                await call.edit("FloodWait: {} сек. Повтори команду позже.".format(exc.seconds), reply_markup=[])
            except Exception:
                await call.edit("Действие не подтверждено. Проверь ЛС BFG перед повтором.", reply_markup=[])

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
