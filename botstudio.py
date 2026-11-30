# meta developer: @hardst1ly
# requires: aiohttp
"""BotStudio — создание и управление Telegram-ботами из Hikka."""
import asyncio
import base64
import html
import json
import logging
import re
from io import BytesIO

import aiohttp
from .. import loader, utils

LOG = logging.getLogger(__name__)
CMD = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]{0,31}$")
TOKEN = re.compile(r"^\d{5,20}:[A-Za-z0-9_-]{20,}$")


@loader.tds
class BotStudioMod(loader.Module):
    """No-code конструктор Telegram-ботов с кнопками."""

    strings = {"name": "BotStudio"}
    MINIAPP_URL = "https://mimi1337.github.io/modules/botstudio/"

    def __init__(self):
        self.tasks = {}
        self.sessions = {}
        self.offsets = {}
        self.errors = {}
        self.active = False

    def bots(self):
        return self.get("bots", {}) or {}

    def save(self, data):
        self.set("bots", data)

    @staticmethod
    def esc(value):
        return html.escape(str(value))

    async def client_ready(self):
        self.owner_id = (await self._client.get_me()).id
        self.active = True
        for ident, bot in self.bots().items():
            if bot.get("enabled"):
                self.start(ident)

    async def on_unload(self):
        self.active = False
        for task in self.tasks.values():
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        for session in self.sessions.values():
            if not session.closed:
                await session.close()
        self.tasks.clear()
        self.sessions.clear()

    def getbot(self, ident):
        bot = self.bots().get(ident)
        if not bot:
            raise ValueError("Неизвестный ID бота. Посмотри .bslist")
        return bot

    def start(self, ident):
        task = self.tasks.get(ident)
        if self.active and (task is None or task.done()):
            self.tasks[ident] = asyncio.create_task(self.poll(ident))

    async def stop(self, ident):
        task = self.tasks.pop(ident, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        session = self.sessions.pop(ident, None)
        if session and not session.closed:
            await session.close()

    async def api(self, ident, method, payload=None):
        bot = self.getbot(ident)
        session = self.sessions.get(ident)
        if session is None or session.closed:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45))
            self.sessions[ident] = session
        token = bot["token"]
        async with session.post("https://api.telegram.org/bot" + token + "/" + method,
                                json=payload or {}) as response:
            try:
                body = await response.json(content_type=None)
            except Exception:
                raise RuntimeError("Telegram API: invalid response")
            if not body.get("ok"):
                error = str(body.get("description", "unknown error")).replace(token, "[REDACTED]")
                raise RuntimeError(error[:160])
            return body["result"]

    @staticmethod
    def render(text, user):
        first = str(user.get("first_name") or "друг")
        username = str(user.get("username") or "")
        return (text.replace("{first_name}", first)
                    .replace("{username}", username)
                    .replace("{user}", "@" + username if username else first)
                    .replace("{id}", str(user.get("id", ""))))

    def keyboard(self, bot, command):
        buttons = bot.get("buttons", {}).get(command, [])
        if not buttons:
            return None
        return {"inline_keyboard": [[{"text": item["title"], "callback_data": "bs:" + command + ":" + str(i)}]
                                    for i, item in enumerate(buttons)]}

    async def send(self, ident, chat, text, keyboard=None):
        payload = {"chat_id": chat, "text": text[:4096]}
        if keyboard:
            payload["reply_markup"] = keyboard
        await self.api(ident, "sendMessage", payload)

    async def process(self, ident, event):
        bot = self.bots().get(ident)
        if not bot:
            return
        msg = event.get("message")
        if msg:
            sender = msg.get("from") or {}
            chat = msg.get("chat") or {}
            if "web_app_data" in msg:
                if sender.get("id") == self.owner_id and chat.get("type") == "private":
                    await self.ui_update(ident, msg["web_app_data"].get("data", ""))
                return
            content = msg.get("text", "")
            if not content.startswith("/"):
                return
            name = content.split()[0][1:].split("@")[0].lower()
            if name == "panel":
                if sender.get("id") == self.owner_id and chat.get("type") == "private":
                    selection = content.split(maxsplit=1)
                    chosen = selection[1].strip() if len(selection) > 1 else ident
                    await self.send_panel(ident, chosen, chat["id"])
                return
            response = bot.get("commands", {}).get(name)
            if response is None:
                return
            await self.send(ident, msg["chat"]["id"], self.render(response, msg.get("from", {})),
                            self.keyboard(bot, name))
            return
        cb = event.get("callback_query")
        if not cb:
            return
        parts = str(cb.get("data", "")).split(":")
        if len(parts) != 3 or parts[0] != "bs":
            return
        name = parts[1]
        try:
            pos = int(parts[2])
            item = bot.get("buttons", {}).get(name, [])[pos]
            if pos < 0:
                raise IndexError()
        except (ValueError, IndexError):
            await self.api(ident, "answerCallbackQuery", {"callback_query_id": cb["id"], "text": "Кнопка устарела"})
            return
        await self.api(ident, "answerCallbackQuery", {"callback_query_id": cb["id"]})
        if cb.get("message"):
            await self.send(ident, cb["message"]["chat"]["id"], self.render(item["reply"], cb.get("from", {})))

    async def poll(self, ident):
        delay = 2
        while self.active and self.bots().get(ident, {}).get("enabled"):
            try:
                updates = await self.api(ident, "getUpdates", {
                    "offset": self.offsets.get(ident, 0), "timeout": 25,
                    "limit": 40, "allowed_updates": ["message", "callback_query"]
                })
                delay = 2
                self.errors.pop(ident, None)
                for event in updates:
                    self.offsets[ident] = max(self.offsets.get(ident, 0), event["update_id"] + 1)
                    try:
                        await self.process(ident, event)
                    except Exception as exc:
                        LOG.warning("BotStudio event processing error: %s", type(exc).__name__)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.errors[ident] = str(exc)[:180]
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    def panel_buttons(self):
        buttons = []
        for ident, bot in list(self.bots().items())[:5]:
            buttons.append([{"text": ("🟢 " if bot["enabled"] else "⚪ ") + "@" + bot["username"],
                             "callback": self.select, "args": (ident,)}])
        buttons.append([{"text": "🔄 Обновить", "callback": self.refresh},
                        {"text": "❔ Помощь", "callback": self.inlinehelp}])
        return buttons

    async def only_owner(self, call):
        me = await self._client.get_me()
        if call.from_user.id != me.id:
            await call.answer("Нет доступа", show_alert=True)
            return False
        return True

    async def refresh(self, call):
        if not await self.only_owner(call):
            return
        lines = ["🤖 <b>BotStudio</b>"]
        for ident, bot in self.bots().items():
            lines.append(("🟢 " if bot["enabled"] else "⚪ ") + "@" + self.esc(bot["username"]) +
                         " — <code>" + ident + "</code>")
        if len(lines) == 1:
            lines.append("Ботов нет. <code>.bsadd TOKEN</code>")
        await call.edit("\n".join(lines), reply_markup=self.panel_buttons())

    async def select(self, call, ident):
        if not await self.only_owner(call):
            return
        bot = self.bots().get(ident)
        if not bot:
            await call.answer("Бот удалён")
            return
        lines = ["🤖 <b>@" + self.esc(bot["username"]) + "</b>", "ID: <code>" + ident + "</code>",
                 "Запущен: " + ("да" if bot["enabled"] else "нет"),
                 "Команды: " + ", ".join("/" + x for x in bot["commands"]),
                 "\nРедактор: <code>.bscommand " + ident + " start | Привет!</code>",
                 "<code>.bsbutton " + ident + " start | О нас | Информация</code>"]
        await call.edit("\n".join(lines), reply_markup=[
            [{"text": "⏹ Остановить" if bot["enabled"] else "▶️ Запустить",
              "callback": self.toggle, "args": (ident,)}],
            [{"text": "⬅️ Назад", "callback": self.refresh}]
        ])

    async def toggle(self, call, ident):
        if not await self.only_owner(call):
            return
        bots = self.bots()
        if ident not in bots:
            await call.answer("Бот удалён")
            return
        bots[ident]["enabled"] = not bots[ident]["enabled"]
        self.save(bots)
        if bots[ident]["enabled"]:
            self.start(ident)
        else:
            await self.stop(ident)
        await self.select(call, ident)

    async def inlinehelp(self, call):
        if not await self.only_owner(call):
            return
        await call.edit(self.helptext(), reply_markup=[[{"text": "⬅️ Назад", "callback": self.refresh}]])

    @staticmethod
    def helptext():
        return (
            "🤖 <b>BotStudio</b>\n"
            "<code>.bs</code> — панель с кнопками\n"
            "<code>.bsadd TOKEN</code> — подключить бота (только Избранное)\n"
            "<code>.bslist</code> — список\n"
            "<code>.bsstart ID</code> / <code>.bsstop ID</code> — управление\n"
            "<code>.bscommand ID start | Привет, {first_name}!</code>\n"
            "<code>.bscommand ID help | Справка</code>\n"
            "<code>.bsuncommand ID help</code> — удалить команду\n"
            "<code>.bsbutton ID start | Каталог | Вот каталог</code>\n"
            "<code>.bsbuttons ID start</code> — кнопки команды\n"
            "<code>.bsunbutton ID start 1</code> — удалить кнопку\n"
            "<code>.bsexport ID</code> — экспорт JSON без токена\n"
            "<code>.bsimport ID</code> — импорт JSON ответом на файл\n"
            "<code>.bsstatus ID</code> — состояние\n"
            "<code>.bsdelete ID CONFIRM</code> — удалить конфигурацию\n"
            "Подстановки: {first_name}, {username}, {user}, {id}.\n"
            "Mini App: напиши /panel своему запущенному боту в ЛС.\n"
            "Для работы боту нельзя иметь вебхук или другой процесс getUpdates."
        )

    @loader.owner
    async def bscmd(self, message):
        """Открыть Mini App через личный чат с управляемым ботом (без inline.form)."""
        bots = self.bots()
        if not bots:
            await utils.answer(
                message,
                "🤖 <b>BotStudio</b>\\n"
                "Ботов пока нет. Добавь первого: <code>.bsadd TOKEN</code> "
                "в Избранном, затем запусти его: <code>.bsstart ID</code>."
            )
            return
        args = utils.get_args_raw(message).strip()
        if args and args not in bots:
            await utils.answer(message, "❌ Неизвестный ID. Список: <code>.bslist</code>")
            return
        chosen = args or next((k for k, v in bots.items() if v.get("enabled")), next(iter(bots)))
        transport = next((k for k, v in bots.items() if v.get("enabled")), None)
        if transport is None:
            await utils.answer(
                message,
                "⚠️ Все боты выключены. Включи одного: "
                "<code>.bsstart {}</code>, затем <code>.bs</code>.".format(chosen)
            )
            return
        if not self.active:
            await utils.answer(message, "❌ BotStudio ещё не запущен. Перезагрузи модуль.")
            return
        try:
            await self.send_panel(transport, chosen, self.owner_id)
            await utils.answer(
                message,
                "✅ Панель отправлена в ЛС от <b>@{}</b>.\\n"
                "Открой этого бота в Telegram и нажми кнопку "
                "<b>«🛠 Открыть BotStudio»</b>.\\n"
                "Если диалог пуст, сначала нажми /start у бота.".format(
                    self.esc(bots[transport]["username"])
                )
            )
        except Exception as exc:
            await utils.answer(
                message, "❌ Не удалось отправить панель: " + self.esc(str(exc)[:180])
            )

    @loader.owner
    async def bshelpcmd(self, message):
        """Все команды."""
        await utils.answer(message, self.helptext())

    @loader.owner
    async def bsaddcmd(self, message):
        """TOKEN — добавить бота по токену BotFather."""
        token = utils.get_args_raw(message).strip()
        if not TOKEN.fullmatch(token):
            await utils.answer(message, "❌ Используй .bsadd TOKEN (в Избранном)")
            return
        # Remove the message containing the token, including in Saved Messages.
        try:
            await message.delete()
        except Exception:
            pass
        async def notify(text):
            await self._client.send_message(message.chat_id, text, parse_mode="html")
        bots = self.bots()
        if len(bots) >= 5:
            await notify("❌ Лимит: 5 ботов")
            return
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                async with session.post("https://api.telegram.org/bot" + token + "/getMe") as response:
                    data = await response.json(content_type=None)
            if not data.get("ok"):
                raise ValueError()
        except Exception:
            await notify("❌ Telegram не принял токен")
            return
        ident = str(data["result"]["id"])
        if ident in bots:
            await notify("❌ Бот уже добавлен")
            return
        name = data["result"].get("username", "unknown")
        bots[ident] = {"token": token, "username": name, "enabled": False,
                       "commands": {"start": "Привет, {first_name}!"}, "buttons": {}}
        self.save(bots)
        await notify("✅ @{} добавлен!\nID: <code>{}</code>\nЗапуск: <code>.bsstart {}</code>".format(
            self.esc(name), ident, ident))

    @loader.owner
    async def bslistcmd(self, message):
        """Список ботов."""
        bots = self.bots()
        rows = ["🤖 <b>Мои боты</b>"]
        for ident, bot in bots.items():
            rows.append(("🟢 " if bot["enabled"] else "⚪ ") + "@" + self.esc(bot["username"]) + " — <code>" + ident + "</code>")
        await utils.answer(message, "\n".join(rows) if bots else "Нет ботов. .bsadd TOKEN")

    @loader.owner
    async def bsstartcmd(self, message):
        """ID — включить бота."""
        ident = utils.get_args_raw(message).strip()
        if ident not in self.bots():
            await utils.answer(message, "❌ Бот не найден")
            return
        bots = self.bots()
        bots[ident]["enabled"] = True
        self.save(bots)
        self.start(ident)
        await utils.answer(message, "▶️ Запущен. Ошибки: <code>.bsstatus {}</code>".format(ident))

    @loader.owner
    async def bsstopcmd(self, message):
        """ID — остановить бота."""
        ident = utils.get_args_raw(message).strip()
        if ident not in self.bots():
            await utils.answer(message, "❌ Бот не найден")
            return
        bots = self.bots()
        bots[ident]["enabled"] = False
        self.save(bots)
        await self.stop(ident)
        await utils.answer(message, "⏹ Бот остановлен")

    @loader.owner
    async def bsdeletecmd(self, message):
        """ID CONFIRM — удалить бота из конструктора."""
        parts = utils.get_args_raw(message).split()
        if len(parts) != 2 or parts[1] != "CONFIRM" or parts[0] not in self.bots():
            await utils.answer(message, "❌ .bsdelete ID CONFIRM")
            return
        ident = parts[0]
        bots = self.bots()
        bots[ident]["enabled"] = False
        self.save(bots)
        await self.stop(ident)
        bots.pop(ident)
        self.save(bots)
        await utils.answer(message, "🗑 Конфигурация удалена (сам бот в BotFather остался)")

    @loader.owner
    async def bscommandcmd(self, message):
        """ID command | текст — добавить/изменить команду."""
        head, sep, value = utils.get_args_raw(message).partition(" | ")
        args = head.split()
        if not sep or len(args) != 2 or not CMD.fullmatch(args[1]) or not 0 < len(value) <= 3000:
            await utils.answer(message, "❌ .bscommand ID start | Привет, {first_name}!")
            return
        ident, name = args[0], args[1].lower()
        bots = self.bots()
        if ident not in bots:
            await utils.answer(message, "❌ Бот не найден")
            return
        commands = bots[ident]["commands"]
        if len(commands) >= 50 and name not in commands:
            await utils.answer(message, "❌ Лимит: 50 команд")
            return
        commands[name] = value
        self.save(bots)
        await utils.answer(message, "✅ /{} сохранена".format(name))

    @loader.owner
    async def bsuncommandcmd(self, message):
        """ID command — удалить команду."""
        args = utils.get_args_raw(message).split()
        if len(args) != 2 or args[0] not in self.bots() or args[1] not in self.bots()[args[0]]["commands"]:
            await utils.answer(message, "❌ .bsuncommand ID help")
            return
        bots = self.bots()
        bots[args[0]]["commands"].pop(args[1])
        bots[args[0]]["buttons"].pop(args[1], None)
        self.save(bots)
        await utils.answer(message, "✅ Команда удалена")

    @loader.owner
    async def bsbuttoncmd(self, message):
        """ID command | Название | Ответ — добавить кнопку."""
        chunks = utils.get_args_raw(message).split(" | ", 2)
        if len(chunks) != 3:
            await utils.answer(message, "❌ .bsbutton ID start | Каталог | Вот каталог")
            return
        args = chunks[0].split()
        if len(args) != 2 or not CMD.fullmatch(args[1]):
            await utils.answer(message, "❌ Укажи ID и имя команды")
            return
        ident, name = args[0], args[1].lower()
        title, reply = chunks[1].strip(), chunks[2].strip()
        bots = self.bots()
        if ident not in bots or name not in bots[ident]["commands"]:
            await utils.answer(message, "❌ Сначала создай команду .bscommand")
            return
        if not 0 < len(title) <= 45 or not 0 < len(reply) <= 3000:
            await utils.answer(message, "❌ Название до 45, ответ до 3000 символов")
            return
        items = bots[ident]["buttons"].setdefault(name, [])
        if len(items) >= 16:
            await utils.answer(message, "❌ Максимум 16 кнопок на команду")
            return
        items.append({"title": title, "reply": reply})
        self.save(bots)
        await utils.answer(message, "✅ Кнопка добавлена")

    @loader.owner
    async def bsbuttonscmd(self, message):
        """ID command — список кнопок."""
        args = utils.get_args_raw(message).split()
        if len(args) != 2 or args[0] not in self.bots():
            await utils.answer(message, "❌ .bsbuttons ID start")
            return
        items = self.bots()[args[0]]["buttons"].get(args[1], [])
        lines = ["{}. {}".format(i, self.esc(b["title"])) for i, b in enumerate(items, 1)]
        await utils.answer(message, "🔘 Кнопки:\n" + ("\n".join(lines) or "(пусто)"))

    @loader.owner
    async def bsunbuttoncmd(self, message):
        """ID command number — удалить кнопку."""
        args = utils.get_args_raw(message).split()
        if len(args) != 3 or not args[2].isdigit() or args[0] not in self.bots():
            await utils.answer(message, "❌ .bsunbutton ID start 1")
            return
        bots = self.bots()
        items = bots[args[0]]["buttons"].get(args[1], [])
        i = int(args[2]) - 1
        if i < 0 or i >= len(items):
            await utils.answer(message, "❌ Кнопка не найдена")
            return
        items.pop(i)
        self.save(bots)
        await utils.answer(message, "✅ Кнопка удалена")

    @loader.owner
    async def bsstatuscmd(self, message):
        """ID — состояние и последняя ошибка."""
        ident = utils.get_args_raw(message).strip()
        if ident not in self.bots():
            await utils.answer(message, "❌ Бот не найден")
            return
        bot = self.bots()[ident]
        task = self.tasks.get(ident)
        await utils.answer(message, "🤖 @{}\nВключён: {}\nPolling: {}\nОшибка: <code>{}</code>".format(
            self.esc(bot["username"]), bot["enabled"], bool(task and not task.done()),
            self.esc(self.errors.get(ident, "нет"))))

    @loader.owner
    async def bsexportcmd(self, message):
        """ID — экспорт JSON без токена."""
        ident = utils.get_args_raw(message).strip()
        if ident not in self.bots():
            await utils.answer(message, "❌ Бот не найден")
            return
        bot = self.bots()[ident]
        export = {"format": "BotStudio-v1", "commands": bot["commands"], "buttons": bot["buttons"]}
        file = BytesIO(json.dumps(export, indent=2, ensure_ascii=False).encode("utf-8"))
        file.name = "botstudio_{}.json".format(ident)
        await self._client.send_file(message.chat_id, file, caption="📦 Конфигурация без токена")

    @loader.owner
    async def bsimportcmd(self, message):
        """ID — импорт JSON из ответа на файл."""
        ident = utils.get_args_raw(message).strip()
        if ident not in self.bots():
            await utils.answer(message, "❌ Бот не найден")
            return
        reply = await message.get_reply_message()
        if not reply or not getattr(reply, "file", None) or (reply.file.size or 0) > 131072:
            await utils.answer(message, "❌ Ответь на JSON-файл до 128 КБ")
            return
        try:
            data = json.loads((await reply.download_media(file=bytes)).decode("utf-8-sig"))
            if not isinstance(data, dict) or data.get("format") != "BotStudio-v1":
                raise ValueError("Неверный формат")
            commands, buttons = data["commands"], data["buttons"]
            if not isinstance(commands, dict) or len(commands) > 50 or not isinstance(buttons, dict):
                raise ValueError("Некорректные данные")
            if any(not CMD.fullmatch(k) or not isinstance(v, str) or not 0 < len(v) <= 3000 for k, v in commands.items()):
                raise ValueError("Некорректные команды")
            for name, values in buttons.items():
                if name not in commands or not isinstance(values, list) or len(values) > 16:
                    raise ValueError("Некорректные кнопки")
                for item in values:
                    if (not isinstance(item, dict) or not isinstance(item.get("title"), str) or not isinstance(item.get("reply"), str)
                        or not 0 < len(item["title"]) <= 45 or not 0 < len(item["reply"]) <= 3000):
                        raise ValueError("Некорректная кнопка")
            bots = self.bots()
            bots[ident]["commands"] = commands
            bots[ident]["buttons"] = buttons
            self.save(bots)
            await utils.answer(message, "✅ Импортировано {} команд".format(len(commands)))
        except Exception as exc:
            await utils.answer(message, "❌ Импорт не удался: " + self.esc(str(exc)[:180]))

    def miniapp_snapshot(self, chosen):
        bots = self.bots()
        if chosen not in bots:
            raise ValueError("Такого бота нет. Используй /panel ID из .bslist")
        results = []
        for ident, bot in bots.items():
            entry = {"id": ident, "username": bot["username"], "enabled": bool(bot["enabled"]),
                     "commands": {}, "buttons": {}, "loaded": ident == chosen}
            if ident == chosen:
                entry["commands"] = bot.get("commands", {})
                entry["buttons"] = bot.get("buttons", {})
            results.append(entry)
        result = {"bots": results, "selected": chosen, "truncated": False}
        def encoded(obj):
            raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        data = encoded(result)
        # Telegram keyboard URL length is limited on some clients.
        if len(data) > 1700:
            entry = next(x for x in results if x["id"] == chosen)
            saved_commands = dict(entry["commands"])
            saved_buttons = dict(entry["buttons"])
            entry["commands"], entry["buttons"] = {}, {}
            result["truncated"] = True
            for name, reply in saved_commands.items():
                entry["commands"][name] = reply
                entry["buttons"][name] = saved_buttons.get(name, [])
                if len(encoded(result)) > 1700:
                    entry["commands"].pop(name, None)
                    entry["buttons"].pop(name, None)
                    break
            data = encoded(result)
        if len(data) > 1900:
            raise ValueError("Слишком много данных для Mini App. Сократи команды через Hikka.")
        return self.MINIAPP_URL + "#state=" + data

    async def send_panel(self, from_ident, chosen, chat_id):
        try:
            url = self.miniapp_snapshot(chosen)
            await self.api(from_ident, "sendMessage", {
                "chat_id": chat_id,
                "text": "🛠 BotStudio — панель управления\nНажми кнопку ниже, чтобы открыть Mini App.\nПосле сохранения панель закроется. Открой её снова для свежих данных.",
                "reply_markup": {
                    "keyboard": [[{"text": "🛠 Открыть BotStudio", "web_app": {"url": url}}]],
                    "resize_keyboard": True,
                    "is_persistent": True
                }
            })
        except Exception as exc:
            await self.send(from_ident, chat_id, "❌ Mini App: " + str(exc)[:160])

    async def ui_update(self, from_ident, data):
        if len(data.encode("utf-8")) > 4096:
            return
        try:
            payload = json.loads(data)
            ops = payload.get("ops")
            if (payload.get("v") != 1 or not isinstance(ops, list)
                or not (1 <= len(ops) <= 30)):
                raise ValueError("Некорректный пакет изменений")
            bots = json.loads(json.dumps(self.bots()))
            original_enabled = {ident: b["enabled"] for ident, b in bots.items()}
            for op in ops:
                if not isinstance(op, dict):
                    raise ValueError("Некорректное действие")
                kind = op.get("type")
                if kind == "bot_add":
                    token = op.get("token", "")
                    if not isinstance(token, str) or not TOKEN.fullmatch(token):
                        raise ValueError("Некорректный токен BotFather")
                    if len(bots) >= 5:
                        raise ValueError("Максимум 5 ботов")
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                        async with session.post("https://api.telegram.org/bot" + token + "/getMe") as response:
                            data = await response.json(content_type=None)
                    if not data.get("ok"):
                        raise ValueError("Telegram не принял токен BotFather")
                    ident = str(data["result"]["id"])
                    if ident in bots:
                        raise ValueError("Этот бот уже добавлен")
                    bots[ident] = {
                        "token": token, "username": data["result"].get("username", "unknown"),
                        "enabled": False,
                        "commands": {"start": "Привет, {first_name}!"},
                        "buttons": {}
                    }
                    continue
                if op.get("id") not in bots:
                    raise ValueError("Неизвестный бот")
                ident = op["id"]
                bot = bots[ident]
                if kind == "bot_del":
                    if ident == from_ident:
                        raise ValueError("Нельзя удалить бота, через которого открыта эта панель")
                    bot["enabled"] = False
                    # stop is performed below after committing the updated configuration
                    bots.pop(ident)
                    continue
                if kind == "toggle":
                    if type(op.get("enabled")) is not bool:
                        raise ValueError("Некорректный статус")
                    bot["enabled"] = op["enabled"]
                elif kind == "command_put":
                    name, content = op.get("name"), op.get("text")
                    if (not isinstance(name, str) or not CMD.fullmatch(name)
                        or not isinstance(content, str) or not 0 < len(content) <= 3000):
                        raise ValueError("Некорректная команда")
                    commands = bot.setdefault("commands", {})
                    if name not in commands and len(commands) >= 50:
                        raise ValueError("Лимит 50 команд")
                    commands[name] = content
                elif kind == "command_del":
                    name = op.get("name")
                    if not isinstance(name, str):
                        raise ValueError("Некорректное имя команды")
                    bot.setdefault("commands", {}).pop(name, None)
                    bot.setdefault("buttons", {}).pop(name, None)
                elif kind == "button_add":
                    name, title, reply = op.get("name"), op.get("title"), op.get("reply")
                    if (name not in bot.get("commands", {}) or
                        not isinstance(title, str) or not 0 < len(title) <= 45 or
                        not isinstance(reply, str) or not 0 < len(reply) <= 3000):
                        raise ValueError("Некорректная кнопка")
                    items = bot.setdefault("buttons", {}).setdefault(name, [])
                    if len(items) >= 16:
                        raise ValueError("Максимум 16 кнопок")
                    items.append({"title": title, "reply": reply})
                elif kind == "button_del":
                    name, index = op.get("name"), op.get("index")
                    items = bot.setdefault("buttons", {}).get(name, [])
                    if type(index) is not int or index < 0 or index >= len(items):
                        raise ValueError("Кнопка уже удалена или её номер изменился")
                    items.pop(index)
                else:
                    raise ValueError("Неизвестное действие")
            self.save(bots)
            for ident in original_enabled:
                if ident not in bots and ident != from_ident:
                    await self.stop(ident)
            for ident, bot in bots.items():
                if bot["enabled"] and not original_enabled.get(ident):
                    self.start(ident)
                if not bot["enabled"] and original_enabled.get(ident) and ident != from_ident:
                    await self.stop(ident)
            await self.send(from_ident, self.owner_id,
                            "✅ BotStudio: сохранено изменений — {}.\n"
                            "Открой /panel ещё раз, чтобы обновить данные.".format(len(ops)))
        except Exception as exc:
            await self.send(from_ident, self.owner_id, "❌ BotStudio: " + str(exc)[:240])
