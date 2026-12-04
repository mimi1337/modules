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
    VERSION = "1.0.0"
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
            raise ValueError("Сначала .sscreate или .config SmartStorage → storage_chat")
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

    @loader.owner
    async def sscreatecmd(self, message):
        """[название] — создать приватный канал и настроить хранилище."""
        try:
            await self._saved_only(message)
            async with self._lock:
                if str(self.config["storage_chat"]).strip():
                    raise ValueError("Хранилище уже настроено. Для нового сначала очисти storage_chat в .config")
                title = (utils.get_args_raw(message) or "SmartStorage").strip()[:80]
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
                    "Ответь <code>.sssave</code> на файл.".format(self._esc(title), peer))
        except Exception as exc:
            await self._error(message, exc)

    @loader.owner
    async def sssavecmd(self, message):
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
            note = " ".join((utils.get_args_raw(message) or "").split())[:220]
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
            await utils.answer(message,
                "✅ <b>Файл сохранён</b> · <code>#{}</code>".format(saved.id))
        except Exception as exc:
            await self._error(message, exc)

    async def _list(self, message, query=None):
        await self._saved_only(message)
        entity = await self._entity()
        raw = (utils.get_args_raw(message) or "").strip()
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
            lines.append("\nСледующая: <code>.sslist {}</code>".format(page + 1))
        elif more:
            lines.append("\nПоказано 10 результатов. Уточни запрос.")
        lines.append("\n<code>.ssget ID</code> · <code>.ssinfo ID</code>")
        lines.append("<i>Поиск по последним {} сообщениям канала.</i>".format(self.SCAN_LIMIT))
        await utils.answer(message, "\n".join(lines))

    @loader.owner
    async def sslistcmd(self, message):
        """[страница] — каталог файлов."""
        try:
            await self._list(message)
        except Exception as exc:
            await self._error(message, exc)

    @loader.owner
    async def ssfindcmd(self, message):
        """запрос — поиск по имени, описанию, типу и тегам."""
        try:
            await self._list(message, (utils.get_args_raw(message) or "").strip())
        except Exception as exc:
            await self._error(message, exc)

    @loader.owner
    async def ssinfocmd(self, message):
        """ID — подробности файла."""
        try:
            await self._saved_only(message)
            entity = await self._entity()
            msg = await self._record(entity, (utils.get_args_raw(message) or "").strip().lstrip("#"))
            stamp = msg.date.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
            await utils.answer(message,
                "☁️ <b>Файл #{}</b>\n{}\n🕓 Добавлен: {}\n"
                "<code>.ssget {}</code>".format(
                    msg.id, self._esc(msg.raw_text), stamp, msg.id))
        except Exception as exc:
            await self._error(message, exc)

    @loader.owner
    async def ssgetcmd(self, message):
        """ID — получить файл в Избранное."""
        try:
            await self._saved_only(message)
            entity = await self._entity()
            msg = await self._record(entity, (utils.get_args_raw(message) or "").strip().lstrip("#"))
            await self._client.send_file("me", msg.media,
                                         caption="SmartStorage #{}".format(msg.id),
                                         parse_mode=None)
            await utils.answer(message, "✅ Файл <code>#{}</code> получен".format(msg.id))
        except Exception as exc:
            await self._error(message, exc)

    @loader.owner
    async def ssstatscmd(self, message):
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

    @loader.owner
    async def sshelpcmd(self, message):
        """Справка SmartStorage."""
        await utils.answer(message,
            "☁️ <b>SmartStorage v1.0.0</b>\n\n"
            "<code>.sscreate [название]</code> — создать канал\n"
            "<code>.config SmartStorage</code> — настроить ID\n"
            "<code>.sssave [описание #теги]</code> — ответом на файл\n"
            "<code>.sslist [страница]</code> — каталог\n"
            "<code>.ssfind запрос</code> — поиск\n"
            "<code>.ssinfo ID</code> — подробности\n"
            "<code>.ssget ID</code> — получить файл\n"
            "<code>.ssstats</code> — статистика\n\n"
            "<i>Управление из Избранного. Сохранять можно из других чатов. "
            "Номер файла — ID сообщения в канале. "
            "Участники выбранной группы увидят сохранённые файлы.</i>")
