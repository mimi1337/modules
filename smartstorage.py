# meta developer: @hardst1ly
"""SmartStorage — private Telegram file vault and numbered catalog."""
import asyncio
import html
from datetime import timezone

from telethon import functions, types, utils as tg_utils, errors
from .. import loader, utils


@loader.tds
class SmartStorageMod(loader.Module):
    """Личное файловое хранилище Telegram."""
    strings = {"name": "SmartStorage"}
    VERSION = "1.1.0"
    MARKER = "#SmartStorage"
    SCAN_LIMIT = 2000
    PAGE_SIZE = 10

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue(
                "storage_chat", "",
                "ID приватного канала/группы, например -1001234567890. "
                "Участники выбранного чата смогут видеть файлы.",
            ),
        )
        self._lock = asyncio.Lock()

    @staticmethod
    def _esc(value):
        return html.escape(str(value))

    @staticmethod
    def _size(value):
        value = float(value or 0)
        for unit in ("Б", "КиБ", "МиБ", "ГиБ"):
            if value < 1024 or unit == "ГиБ":
                return "{:.1f} {}".format(value, unit)
            value /= 1024

    @staticmethod
    def _name(msg):
        file = getattr(msg, "file", None)
        name = getattr(file, "name", None)
        if not name:
            ext = getattr(file, "ext", None) or ""
            name = "photo" + (ext or ".jpg") if msg.photo else "file" + ext
        return " ".join(str(name).split())[:180]

    @staticmethod
    def _media(msg):
        return bool(msg and (getattr(msg, "document", None) or getattr(msg, "photo", None)))

    def _ours(self, msg):
        return self._media(msg) and (msg.raw_text or "").split("\n", 1)[0] == self.MARKER

    async def _saved_only(self, message):
        me = await self._client.get_me()
        if message.chat_id != me.id:
            raise ValueError("Эту команду используй в Избранном")

    async def _entity(self):
        raw = str(self.config["storage_chat"]).strip()
        if not raw:
            raise ValueError("Сначала .save create или .config SmartStorage → storage_chat")
        try:
            number = int(raw)
        except ValueError:
            raise ValueError("Укажи числовой ID приватного канала или группы")
        if number >= 0:
            raise ValueError("Нужен отрицательный ID канала/группы, обычно -100...")
        try:
            entity = await self._client.get_entity(number)
        except (ValueError, TypeError):
            entity = None
            async for dialog in self._client.iter_dialogs():
                if dialog.id == number:
                    entity = dialog.entity
                    break
            if entity is None:
                raise ValueError("Чат не найден. Вступи в него и проверь ID")
        if not isinstance(entity, (types.Channel, types.Chat)):
            raise ValueError("Хранилищем может быть только канал или группа")
        if getattr(entity, "username", None) or any(
            getattr(x, "active", False) for x in (getattr(entity, "usernames", None) or [])
        ):
            raise ValueError("Для хранения файлов выбери приватный чат без публичного username")
        return entity

    async def _error(self, message, exc):
        if isinstance(exc, errors.FloodWaitError):
            reason = "Telegram FloodWait: {} сек.".format(exc.seconds)
        elif isinstance(exc, ValueError):
            reason = str(exc)
        else:
            reason = "{}: {}".format(type(exc).__name__, str(exc)[:250])
        await utils.answer(message, "❌ <b>SmartStorage:</b> " + self._esc(reason))

    async def _record(self, entity, raw):
        if not raw.isdigit() or not 0 < int(raw) < 2147483648:
            raise ValueError("Укажи номер файла, например 42")
        msg = await self._client.get_messages(entity, ids=int(raw))
        if not self._ours(msg):
            raise ValueError("Файл не найден в выбранном хранилище")
        return msg

    async def _scan(self, entity):
        async for msg in self._client.iter_messages(entity, limit=self.SCAN_LIMIT):
            if self._ours(msg):
                yield msg

    async def _create(self, message, arg):
        """[название] — создать приватный канал и настроить хранилище."""
        try:
            await self._saved_only(message)
            async with self._lock:
                if str(self.config["storage_chat"]).strip():
                    raise ValueError("Хранилище уже настроено. Для нового сначала очисти storage_chat в .config")
                title = (arg.strip() or "SmartStorage")[:80]
                result = await self._client(functions.channels.CreateChannelRequest(
                    title=title, about="Личное файловое хранилище SmartStorage",
                    broadcast=True, megagroup=False,
                ))
                channel = next((c for c in result.chats if isinstance(c, types.Channel)), None)
                if channel is None:
                    raise ValueError("Telegram не вернул созданный канал")
                peer = str(tg_utils.get_peer_id(channel))
                self.config["storage_chat"] = peer
                await utils.answer(message,
                    "☁️ <b>SmartStorage создан</b>\n"
                    "Канал: <b>{}</b>\nID: <code>{}</code>\n"
                    "Ответь <code>.save</code> на файл.".format(self._esc(title), peer))
        except Exception as exc:
            await self._error(message, exc)

    async def _save(self, message, arg):
        """[описание / #теги] — ответом на файл сохранить в хранилище."""
        try:
            reply = await message.get_reply_message()
            if not self._media(reply):
                raise ValueError("Ответь на документ, фото, видео или голосовое")
            chat = await reply.get_chat()
            if getattr(chat, "noforwards", False) or getattr(reply, "noforwards", False):
                raise ValueError("В исходном чате запрещено сохранение/пересылка")
            entity = await self._entity()
            name = self._name(reply)
            file = reply.file
            mime = getattr(file, "mime_type", None) or ("image/jpeg" if reply.photo else "unknown")
            size = self._size(getattr(file, "size", 0))
            note = " ".join(arg.split())[:220]
            caption = (
                self.MARKER + "\n"
                "📁 " + name + "\n"
                "📦 Размер: " + size + "\n"
                "🧩 Тип: " + str(mime)[:80] +
                ("\n📝 " + note if note else "")
            )
            async with self._lock:
                saved = await self._client.send_file(
                    entity, reply.media, caption=caption, parse_mode=None
                )
                try:
                    await saved.edit(caption.replace(self.MARKER, self.MARKER + "\n🔖 Номер: #" + str(saved.id), 1), parse_mode=None)
                except Exception:
                    # The upload succeeded; the message ID remains its catalog number.
                    pass
            await utils.answer(message,
                "✅ <b>Файл сохранён</b> · <code>#{}</code>".format(saved.id))
        except Exception as exc:
            await self._error(message, exc)

    async def _list(self, message, arg="", query=None):
        await self._saved_only(message)
        entity = await self._entity()
        raw = arg.strip()
        page = 1
        if query is None:
            if raw:
                if not raw.isdigit() or not 1 <= int(raw) <= 200:
                    raise ValueError("Номер страницы: 1–200")
                page = int(raw)
        elif not query:
            raise ValueError("Укажи имя файла, расширение или тег")
        start = (page - 1) * self.PAGE_SIZE
        found = []
        count = 0
        async for msg in self._scan(entity):
            if query and query.casefold() not in (self._name(msg) + "\n" + msg.raw_text).casefold():
                continue
            if count >= start:
                found.append(msg)
            count += 1
            if len(found) > self.PAGE_SIZE:
                break
        more = len(found) > self.PAGE_SIZE
        found = found[:self.PAGE_SIZE]
        if not found:
            await utils.answer(message, "📂 <b>Ничего не найдено.</b>")
            return
        lines = ["☁️ <b>SmartStorage | {}</b>".format(
            "Поиск" if query else "Страница " + str(page)), ""]
        for msg in found:
            lines.append("<code>#{}</code> · <b>{}</b>\n    <i>{}</i>".format(
                msg.id, self._esc(self._name(msg)),
                self._esc(self._size(getattr(msg.file, "size", 0)))))
        if more and not query:
            lines.append("\nСледующая: <code>.save list {}</code>".format(page + 1))
        elif more:
            lines.append("\nПоказано 10 результатов. Уточни запрос.")
        lines.append("\n<code>.save get ID</code> · <code>.save info ID</code>")
        lines.append("<i>Поиск по последним {} сообщениям канала.</i>".format(self.SCAN_LIMIT))
        await utils.answer(message, "\n".join(lines))

    async def _list_cmd(self, message, arg):
        """[страница] — каталог файлов."""
        try:
            await self._list(message, arg)
        except Exception as exc:
            await self._error(message, exc)

    async def _find_cmd(self, message, arg):
        """запрос — поиск по имени, описанию, типу и тегам."""
        try:
            await self._list(message, query=arg.strip())
        except Exception as exc:
            await self._error(message, exc)

    async def _info(self, message, arg):
        """ID — подробности файла."""
        try:
            await self._saved_only(message)
            entity = await self._entity()
            msg = await self._record(entity, arg.strip().lstrip("#"))
            stamp = msg.date.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
            await utils.answer(message,
                "☁️ <b>Файл #{}</b>\n{}\n🕓 Добавлен: {}\n"
                "<code>.save get {}</code>".format(
                    msg.id, self._esc(msg.raw_text), stamp, msg.id))
        except Exception as exc:
            await self._error(message, exc)

    async def _get(self, message, arg):
        """ID — получить файл в Избранное."""
        try:
            await self._saved_only(message)
            entity = await self._entity()
            msg = await self._record(entity, arg.strip().lstrip("#"))
            await self._client.send_file("me", msg.media,
                                         caption="SmartStorage #{}".format(msg.id),
                                         parse_mode=None)
            await utils.answer(message, "✅ Файл <code>#{}</code> получен".format(msg.id))
        except Exception as exc:
            await self._error(message, exc)

    async def _stats(self, message):
        """Статистика файлового хранилища."""
        try:
            await self._saved_only(message)
            entity = await self._entity()
            count, size = 0, 0
            async for msg in self._scan(entity):
                count += 1
                size += getattr(msg.file, "size", 0) or 0
            await utils.answer(message,
                "☁️ <b>SmartStorage</b>\n"
                "Канал: <b>{}</b>\nID: <code>{}</code>\n"
                "Файлов: <b>{}</b>\nОбъём: <b>{}</b>\n"
                "<i>Статистика последних {} сообщений канала.</i>".format(
                    self._esc(entity.title), tg_utils.get_peer_id(entity), count,
                    self._size(size), self.SCAN_LIMIT))
        except Exception as exc:
            await self._error(message, exc)

    async def _edit(self, message, arg):
        await self._saved_only(message)
        parts = arg.split(maxsplit=1)
        if len(parts) != 2 or not parts[1].strip():
            raise ValueError("Используй .save edit ID новое описание #тег")
        async with self._lock:
            entity = await self._entity()
            msg = await self._record(entity, parts[0].lstrip("#"))
            note = " ".join(parts[1].split())[:220]
            lines = [x for x in msg.raw_text.splitlines() if not x.startswith("📝 ")]
            lines.append("📝 " + note)
            await msg.edit("\n".join(lines), parse_mode=None)
        await utils.answer(message, "✅ Описание файла <code>#{}</code> обновлено".format(msg.id))

    async def _delete(self, message, arg):
        await self._saved_only(message)
        parts = arg.split()
        if not parts or len(parts) > 2 or (len(parts) == 2 and parts[1] != "confirm"):
            raise ValueError("Используй .save del ID")
        async with self._lock:
            entity = await self._entity()
            msg = await self._record(entity, parts[0].lstrip("#"))
            if len(parts) == 1:
                await utils.answer(message,
                    "⚠️ Удалить <b>{}</b> · <code>#{}</code> из хранилища?\n"
                    "Для подтверждения: <code>.save del {} confirm</code>".format(
                        self._esc(self._name(msg)), msg.id, msg.id))
                return
            await self._client.delete_messages(entity, [msg.id])
        await utils.answer(message, "🗑 Файл <code>#{}</code> удалён".format(msg.id))

    async def _link(self, message, arg):
        await self._saved_only(message)
        entity = await self._entity()
        msg = await self._record(entity, arg.strip().lstrip("#"))
        if not isinstance(entity, types.Channel):
            raise ValueError("Ссылка t.me/c доступна только для каналов и супергрупп")
        url = "https://t.me/c/{}/{}".format(entity.id, msg.id)
        await utils.answer(message, '🔗 <a href="{}">Открыть файл #{}</a>\n'
                           '<i>Ссылка работает для участников хранилища.</i>'.format(url, msg.id))

    async def _help(self, message):
        await utils.answer(message,
            "☁️ <b>SmartStorage v1.1.0</b>\n\n"
            "<code>.save</code> — ответом на файл сохранить\n"
            "<code>.save add описание #теги</code> — сохранить с описанием\n"
            "<code>.save create [название]</code> — создать приватный канал\n"
            "<code>.save list [страница]</code> — каталог\n"
            "<code>.save find запрос</code> — поиск\n"
            "<code>.save info ID</code> — подробности\n"
            "<code>.save get ID</code> — получить файл в Избранное\n"
            "<code>.save edit ID описание</code> — изменить описание и теги\n"
            "<code>.save link ID</code> — ссылка на запись\n"
            "<code>.save del ID</code> — удалить с подтверждением\n"
            "<code>.save stats</code> — статистика\n"
            "<code>.config SmartStorage</code> — настроить канал\n\n"
            "<i>Управление из Избранного. Сохранять можно из других чатов. "
            "Номер файла — ID сообщения в канале.</i>")

    @loader.owner
    async def savecmd(self, message):
        """[list/find/get/info/add/edit/del/link/stats/create/help] — файловое хранилище."""
        raw = (utils.get_args_raw(message) or "").strip()
        action, _, arg = raw.partition(" ")
        action = action.lower()
        arg = arg.strip()
        try:
            if not raw:
                reply = await message.get_reply_message()
                if self._media(reply):
                    await self._save(message, "")
                else:
                    await self._help(message)
            elif action == "add":
                await self._save(message, arg)
            elif action == "create":
                await self._create(message, arg)
            elif action == "list":
                await self._list_cmd(message, arg)
            elif action in ("find", "search"):
                await self._find_cmd(message, arg)
            elif action == "info":
                await self._info(message, arg)
            elif action == "get":
                await self._get(message, arg)
            elif action == "edit":
                await self._edit(message, arg)
            elif action in ("del", "delete"):
                await self._delete(message, arg)
            elif action == "link":
                await self._link(message, arg)
            elif action == "stats":
                await self._stats(message)
            elif action == "help":
                await self._help(message)
            elif self._media(await message.get_reply_message()):
                await self._save(message, raw)
            else:
                raise ValueError("Неизвестная команда. Справка: .save help")
        except Exception as exc:
            await self._error(message, exc)
