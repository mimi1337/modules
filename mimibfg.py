# meta developer: @hardst1ly
# scope: hikka_only
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Text-only manual BFG bridge for Hikka. No automatic farming."""
import asyncio
import re
import time
from collections import OrderedDict

from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl.types import KeyboardButton, KeyboardButtonCallback
from .. import loader, utils

__version__ = (2, 0, 0)


@loader.tds
class MiMiBFGMod(loader.Module):
    """Use !команда to play BFG from any chat. No inline interface."""
    strings = {"name": "MiMiBFG"}
    BOT = "@bforgame_bot"
    ALIASES = {"б": "баланс"}
    HELP = (
        "🎮 MiMi BFG 2.0\n\n"
        "!б / !баланс\n!банк\n!клан топ\n!ежедневный бонус\n"
        "!кэш\n!забрать кэш\n!профиль\n!инвентарь\n"
        "!моя шахта\n!копать железо\n!моя ферма\n!мой сад\n"
        "!мой бизнес\n!мой генератор\n!продать биткоины\n"
        "!ограбить казну\n!создать зелье 1\n\n"
        "Любая другая !команда отправляется в BFG без префикса.\n"
        "!меню → /start\n!bfghelp → эта справка\n"
        "!нажать 1 → первое доступное действие последнего ответа.\n"
        "Доступность игровых команд определяет оригинальный бот.\n"
        "Ответы в группе видны её участникам."
    )

    def __init__(self):
        self._owner = None
        self._bot = None
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._wait_until = 0.0
        self._closing = False
        self._screens = OrderedDict()
        self._seen = OrderedDict()

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)

    async def on_unload(self):
        self._closing = True
        self._screens.clear()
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

    @staticmethod
    def _key(message):
        header = getattr(message, "reply_to", None)
        topic = getattr(header, "reply_to_top_id", None)
        if not topic and getattr(header, "forum_topic", False):
            topic = getattr(header, "reply_to_msg_id", None)
        return (message.chat_id, topic or 0)

    @staticmethod
    def _signature(btn):
        raw = btn.button
        if isinstance(raw, KeyboardButtonCallback):
            if getattr(raw, "requires_password", False):
                return None
            return ("callback", raw.text, bytes(raw.data))
        if isinstance(raw, KeyboardButton):
            return ("text", raw.text)
        return None

    def _buttons(self, msg):
        found = []
        for i, row in enumerate(msg.buttons or []):
            for j, btn in enumerate(row):
                sig = self._signature(btn)
                if sig is not None:
                    found.append((i, j, sig))
        return found

    async def _reply(self, origin, text):
        if self._closing:
            return
        # Telegram text limit is measured in UTF-16 code units.
        text = str(text)
        for start in range(0, len(text), 1750):
            if self._closing:
                break
            await origin.reply("🎮 BFG\n\n" + text[start:start+1750],
                               parse_mode=None, link_preview=False)

    async def _show(self, origin, response, notice=""):
        key = self._key(origin)
        buttons = self._buttons(response)
        self._screens[key] = (response.id, buttons, time.monotonic())
        self._screens.move_to_end(key)
        while len(self._screens) > 64:
            self._screens.popitem(last=False)
        text = response.raw_text or ""
        if notice:
            text = notice + ("\n\n" + text if text else "")
        if not text:
            text = "Ответ не содержит текста."
        if response.media:
            text += "\n\n[Ответ содержит медиа; открой оригинальный бот для просмотра.]"
        if buttons:
            text += "\n\nДействия (текстовые команды):\n"
            text += "\n".join("!нажать {} — {}".format(n, sig[1][:120])
                              for n, (_, _, sig) in enumerate(buttons, 1))
        elif response.buttons:
            text += "\n\nЭти действия доступны в оригинальном боте."
        await self._reply(origin, text)

    async def _send(self, origin, bot, command):
        await self._throttle()
        async with self._client.conversation(bot, timeout=25, total_timeout=35,
                                             exclusive=True) as conv:
            sent = await conv.send_message(command, parse_mode=None)
            response = await conv.get_response(sent)
        await self._show(origin, response)

    async def _press(self, origin, bot, number):
        key = self._key(origin)
        screen = self._screens.get(key)
        if not screen or time.monotonic() - screen[2] > 900:
            raise ValueError("Действия устарели. Повтори исходную игровую команду.")
        message_id, buttons, _ = screen
        if not 1 <= number <= len(buttons):
            raise ValueError("Нет действия с таким номером")
        i, j, expected = buttons[number-1]
        await self._throttle()
        msg = await self._client.get_messages(bot, ids=message_id)
        if (not msg or not msg.buttons or i >= len(msg.buttons)
                or j >= len(msg.buttons[i]) or self._signature(msg.buttons[i][j]) != expected):
            self._screens.pop(key, None)
            raise ValueError("Бот изменил действия. Повтори исходную команду.")
        # Invalidate the action before sending to avoid accidental replay.
        self._screens.pop(key, None)
        if expected[0] == "text":
            return await self._send(origin, bot, expected[1])
        future = asyncio.get_running_loop().create_future()
        new_builder = events.NewMessage(chats=bot, incoming=True)
        edit_builder = events.MessageEdited(chats=bot, incoming=True)

        async def on_new(event):
            if not future.done() and event.message.id > message_id:
                future.set_result(event.message)

        async def on_edit(event):
            if not future.done() and event.message.id == message_id:
                future.set_result(event.message)

        self._client.add_event_handler(on_new, new_builder)
        self._client.add_event_handler(on_edit, edit_builder)
        try:
            answer = await asyncio.wait_for(msg.click(i, j), 20)
            notice = str(getattr(answer, "message", "") or "")
            try:
                response = await asyncio.wait_for(asyncio.shield(future), 5)
            except asyncio.TimeoutError:
                response = await self._client.get_messages(bot, ids=message_id) or msg
                if not notice:
                    notice = "Нового ответа нет. Показано текущее состояние."
            await self._show(origin, response, notice)
        finally:
            self._client.remove_event_handler(on_new, new_builder)
            self._client.remove_event_handler(on_edit, edit_builder)
            if not future.done():
                future.cancel()

    async def _dispatch(self, message, command):
        if self._closing or self._owner is None or not message.out or message.sender_id != self._owner:
            return
        if self._lock.locked():
            return await self._reply(message, "Дождись предыдущего ответа.")
        async with self._lock:
            try:
                if command.casefold() in ("bfghelp", "bfg help"):
                    return await self._reply(message, self.HELP)
                if (not command or len(command) > 300 or
                        any(ord(c) < 32 for c in command)):
                    raise ValueError("Одна команда, до 300 символов.")
                bot = await self._entity()
                if message.chat_id == bot.id:
                    return
                if command.casefold() == "меню":
                    command = "/start"
                match = re.fullmatch(r"нажать\s+([0-9]{1,3})", command, re.IGNORECASE)
                if match:
                    return await self._press(message, bot, int(match.group(1)))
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

    @loader.owner
    async def bfgcmd(self, message):
        """Text help, or .bfg <command> as an alternative to !command."""
        if not message.out or message.sender_id != self._owner:
            return
        command = (utils.get_args_raw(message) or "").strip()
        await self._dispatch(message, command or "bfghelp")
