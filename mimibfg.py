# meta developer: @hardst1ly
# scope: hikka_only
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Manual BFG client. No automated farming, balance simulation or background requests."""
import asyncio
import html
import secrets
import time

from telethon import events
from telethon.errors import FloodWaitError
from telethon.tl.types import KeyboardButton, KeyboardButtonCallback
from .. import loader, utils


@loader.tds
class MiMiBFGMod(loader.Module):
    """Play your BFG account in any chat using a personal inline panel."""
    strings = {"name": "MiMiBFG"}
    VERSION = "1.0.0"
    BOT = "@bforgame_bot"
    PAGE_SIZE = 8
    TEXT_SIZE = 2200
    # Shortcuts from the supplied BFG source and common menu entry points.
    MENUS = {
        "account": ("👤 Аккаунт", (
            ("💰 Баланс", "Баланс"), ("👤 Профиль", "Профиль"),
            ("🎒 Инвентарь", "Инвентарь"), ("📋 Меню", "/start"),
            ("📚 Команды", "Помощь"), ("🏆 Топ", "Топ"),
            ("📜 Правила", "Правила"),
        )),
        "income": ("💵 Доходы", (
            ("💵 Кэш", "Кэш"), ("📥 Забрать кэш", "Забрать кэш"),
            ("🖥 Ферма", "Моя ферма"), ("🌱 Сад", "Мой сад"),
            ("🏢 Бизнес", "Мой бизнес"), ("⚡ Генератор", "Мой генератор"),
            ("🪙 Продать биткоины", "Продать биткоины"),
        )),
        "mine": ("⛏ Шахта", (
            ("⛏ Моя шахта", "Моя шахта"), ("🪨 Железо", "копать железо"),
            ("🟡 Золото", "копать золото"), ("💎 Алмазы", "копать алмазы"),
            ("🟣 Аметисты", "копать аметисты"), ("🔹 Аквамарин", "копать аквамарин"),
            ("🟢 Изумруды", "копать изумруды"), ("🌌 Материя", "копать материю"),
            ("⚡ Плазма", "копать плазму"), ("🧪 Создать зелье 1", "Создать зелье 1"),
        )),
        "bonuses": ("🎁 Бонусы", (
            ("🎁 Ежедневный бонус", "Ежедневный бонус"),
            ("🏛 Казна", "Ограбить казну"),
        )),
    }

    def __init__(self):
        self._owner = None
        self._bot = None
        self._lock = asyncio.Lock()
        self._session = None
        self._rev = 0
        self._last_action = 0.0
        self._wait_until = 0.0
        self._closing = False
        self._result = None
        self._notice = ""
        self._last_command = ""
        self._expected = {}

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)

    async def on_unload(self):
        self._closing = True
        self._session = None

    def _owner_call(self, call):
        return (not self._closing and
                getattr(getattr(call, "from_user", None), "id", None) == self._owner)

    async def _entity(self):
        if self._bot is None:
            entity = await self._client.get_entity(self.BOT)
            if not getattr(entity, "bot", False):
                raise ValueError("BFG не является ботом")
            self._bot = entity
        return self._bot

    def _valid(self, token, rev):
        return not self._closing and self._session == token and self._rev == rev

    def _cb(self, label, action, *args):
        return {"text": label[:60], "callback": self._panel,
                "args": (self._session, self._rev, action) + args}

    def _input_button(self):
        return {"text": "⌨ Своя команда", "input": "Введите команду BFG",
                "handler": self._input, "args": (self._session, self._rev)}

    def _header(self):
        return "🎮 <b>MiMi BFG · " + self.VERSION + "</b>\n"

    def _home(self):
        rows = [
            [self._cb("👤 Аккаунт", "menu", "account"), self._cb("💵 Доходы", "menu", "income")],
            [self._cb("⛏ Шахта", "menu", "mine"), self._cb("🎁 Бонусы", "menu", "bonuses")],
            [self._cb("📋 Меню BFG", "send", "/start"), self._cb("📨 Последний ответ", "result", 0, 0)],
            [self._input_button()],
            [{"text": "Оригинальный бот", "url": "https://t.me/bforgame_bot"},
             {"text": "✖ Закрыть", "action": "close"}],
        ]
        return (self._header() + "\nТвой настоящий аккаунт BFG. Команды уходят в личку боту, "
                "ответы отображаются здесь.\n\n🔒 Управление только владельцем. "
                "В группе ответы и баланс видны участникам.", rows)

    def _menu(self, key):
        title, items = self.MENUS[key]
        buttons = [self._cb(label, "send", cmd) for label, cmd in items]
        rows = [buttons[i:i+2] for i in range(0, len(buttons), 2)]
        rows += [[self._input_button()], [self._cb("⬅ Главное меню", "home")]]
        out = self._header() + "\n<b>" + title + "</b>\nВыбери действие."
        if key == "income":
            out += "\nКэш и его получение — текстовые команды; их поддержку определяет сам BFG."
        return out, rows

    @staticmethod
    def _signature(button):
        raw = button.button
        if isinstance(raw, KeyboardButtonCallback):
            if getattr(raw, "requires_password", False):
                return None
            return ("callback", raw.text, bytes(raw.data))
        if isinstance(raw, KeyboardButton):
            return ("text", raw.text)
        return None

    def _render(self, page=0, text_page=0):
        msg = self._result
        if msg is None:
            out, rows = self._home()
            return out + "\n\nОтветов пока нет.", rows
        text = msg.raw_text or "(Ответ содержит медиа или кнопки без текста.)"
        chunks = [text[i:i+self.TEXT_SIZE] for i in range(0, len(text), self.TEXT_SIZE)] or [""]
        text_page = max(0, min(int(text_page), len(chunks)-1))
        out = self._header() + "\n<b>Ответ BFG</b>\n"
        if self._last_command:
            out += "Действие: <code>" + html.escape(self._last_command[:120]) + "</code>\n"
        if self._notice:
            out += "ℹ️ " + html.escape(self._notice[:300]) + "\n"
        out += "\n" + html.escape(chunks[text_page])
        if len(chunks) > 1:
            out += "\n\nТекст: {}/{}".format(text_page+1, len(chunks))
        flat = []
        self._expected = {}
        for i, row in enumerate(msg.buttons or []):
            for j, btn in enumerate(row):
                sig = self._signature(btn)
                if sig is not None:
                    flat.append((i, j, btn.text, sig))
        pages = max(1, (len(flat)+self.PAGE_SIZE-1)//self.PAGE_SIZE)
        page = max(0, min(int(page), pages-1))
        rows = []
        for i, j, label, sig in flat[page*self.PAGE_SIZE:(page+1)*self.PAGE_SIZE]:
            self._expected[(i, j)] = sig
            rows.append([self._cb(label, "click", msg.id, i, j)])
        nav = []
        if page:
            nav.append(self._cb("◀ Кнопки", "result", page-1, text_page))
        if page+1 < pages:
            nav.append(self._cb("Кнопки ▶", "result", page+1, text_page))
        if nav:
            rows.append(nav)
        nav = []
        if text_page:
            nav.append(self._cb("◀ Текст", "result", page, text_page-1))
        if text_page+1 < len(chunks):
            nav.append(self._cb("Текст ▶", "result", page, text_page+1))
        if nav:
            rows.append(nav)
        rows += [[self._cb("🔄 Обновить ответ", "refresh"), self._input_button()],
                 [self._cb("⬅ Главное меню", "home")]]
        if not flat and msg.buttons:
            out += "\n\nНекоторые кнопки требуют открытия оригинального бота."
        return out, rows

    async def _throttle(self):
        now = time.monotonic()
        if now < self._wait_until:
            raise ValueError("FloodWait: повтори через {} сек.".format(int(self._wait_until-now)+1))
        delay = self._last_action + 3.2 - now
        if delay > 0:
            await asyncio.sleep(delay)
        self._last_action = time.monotonic()

    async def _send(self, command):
        if (not isinstance(command, str) or not command.strip() or len(command) > 300
                or any(ord(c) < 32 for c in command)):
            raise ValueError("Введите одну команду длиной до 300 символов")
        bot = await self._entity()
        await self._throttle()
        self._last_command = command.strip()
        self._notice = ""
        # Do not automatically repeat a possibly successful command on timeout.
        async with self._client.conversation(bot, timeout=25, total_timeout=35, exclusive=True) as conv:
            sent = await conv.send_message(self._last_command)
            response = await conv.get_response(sent)
        self._result = response
        return self._render()

    async def _click(self, message_id, i, j):
        if not self._result or self._result.id != message_id:
            raise ValueError("Кнопка устарела. Обнови ответ.")
        expected = self._expected.get((i, j))
        if expected is None:
            raise ValueError("Кнопка устарела")
        bot = await self._entity()
        await self._throttle()
        message = await self._client.get_messages(bot, ids=message_id)
        if not message or not message.buttons or i >= len(message.buttons) or j >= len(message.buttons[i]):
            raise ValueError("Бот изменил кнопки. Нажми «Обновить ответ».")
        btn = message.buttons[i][j]
        if self._signature(btn) != expected:
            raise ValueError("Бот изменил кнопку. Обнови ответ.")
        if expected[0] == "text":
            return await self._send(btn.text)

        self._last_command = btn.text
        self._notice = ""
        future = asyncio.get_running_loop().create_future()
        new_builder = events.NewMessage(chats=bot, incoming=True)
        edit_builder = events.MessageEdited(chats=bot, incoming=True)

        async def on_new(event):
            if event.message.id > message_id and not future.done():
                future.set_result(event.message)

        async def on_edit(event):
            if event.message.id == message_id and not future.done():
                future.set_result(event.message)

        self._client.add_event_handler(on_new, new_builder)
        self._client.add_event_handler(on_edit, edit_builder)
        try:
            answer = await asyncio.wait_for(message.click(i, j), 20)
            if getattr(answer, "message", None):
                self._notice = str(answer.message)
            try:
                self._result = await asyncio.wait_for(asyncio.shield(future), 5)
            except asyncio.TimeoutError:
                updated = await self._client.get_messages(bot, ids=message_id)
                self._result = updated or message
                if not self._notice:
                    self._notice = "Бот не прислал нового сообщения. Показан текущий ответ."
        finally:
            self._client.remove_event_handler(on_new, new_builder)
            self._client.remove_event_handler(on_edit, edit_builder)
            if not future.done():
                future.cancel()
        return self._render()

    async def _refresh(self):
        if not self._result:
            raise ValueError("Сначала отправь команду")
        bot = await self._entity()
        await self._throttle()
        updated = await self._client.get_messages(bot, ids=self._result.id)
        if not updated:
            raise ValueError("Сообщение BFG больше недоступно")
        self._result = updated
        self._notice = ""
        return self._render()

    async def _execute(self, call, token, rev, action, *args):
        if not self._owner_call(call):
            return await call.answer("Только владелец", show_alert=True)
        if not self._valid(token, rev):
            return await call.answer("Открой новую панель .bfg", show_alert=True)
        if self._lock.locked():
            return await call.answer("Дождись ответа BFG", show_alert=True)
        try:
            await call.answer()
        except Exception:
            pass
        async with self._lock:
            if not self._valid(token, rev):
                return
            self._rev += 1
            try:
                if action == "home":
                    out, rows = self._home()
                elif action == "menu":
                    out, rows = self._menu(args[0])
                elif action == "result":
                    out, rows = self._render(*args)
                elif action == "send":
                    out, rows = await self._send(args[0])
                elif action == "click":
                    out, rows = await self._click(*args)
                elif action == "refresh":
                    out, rows = await self._refresh()
                else:
                    raise ValueError("Неизвестное действие")
            except FloodWaitError as exc:
                self._wait_until = time.monotonic() + max(1, exc.seconds)
                out, rows = self._home()
                out += "\n\n⏳ FloodWait: {} сек. Автоповторов нет.".format(exc.seconds)
            except asyncio.TimeoutError:
                out, rows = self._home()
                out += "\n\n⏳ Нет ответа вовремя. Проверь диалог с BFG перед повтором."
            except Exception as exc:
                out, rows = self._home()
                out += "\n\n❌ " + html.escape(str(exc)[:300] if isinstance(exc, ValueError) else type(exc).__name__)
            if not self._closing and self._session == token:
                await call.edit(out, reply_markup=rows)

    async def _panel(self, call, token, rev, action, *args):
        await self._execute(call, token, rev, action, *args)

    async def _input(self, call, query, token, rev):
        await self._execute(call, token, rev, "send", str(query).strip())

    @loader.owner
    async def bfgcmd(self, message):
        """Open manual BFG client or .bfg <command> in any chat."""
        if self._closing or not message.out or message.sender_id != self._owner:
            return
        if self._lock.locked():
            return await utils.answer(message, "⏳ Дождись ответа BFG.")
        async with self._lock:
            self._session = secrets.token_urlsafe(12)
            self._rev = 0
            self._result = None
            self._expected = {}
            self._notice = ""
            self._last_command = ""
            command = (utils.get_args_raw(message) or "").strip()
            try:
                if command:
                    out, rows = await self._send(command)
                else:
                    out, rows = self._home()
            except FloodWaitError as exc:
                self._wait_until = time.monotonic() + max(1, exc.seconds)
                out, rows = self._home()
                out += "\n\n⏳ FloodWait: {} сек.".format(exc.seconds)
            except asyncio.TimeoutError:
                out, rows = self._home()
                out += "\n\n⏳ Бот не ответил. Проверь его ЛС перед повтором."
            except Exception as exc:
                out, rows = self._home()
                out += "\n\n❌ " + html.escape(str(exc)[:300] if isinstance(exc, ValueError) else type(exc).__name__)
            await self.inline.form(text=out, message=message, reply_markup=rows,
                                   force_me=True, ttl=3600)
