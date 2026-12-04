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
    VERSION = "1.3.0"
    MARKER = "#SmartStorage"
    PAGE_SIZE = 8
    CATEGORIES = {
        "photo": ("🖼", "Фото"), "video": ("🎬", "Видео"),
        "audio": ("🎵", "Аудио"), "archive": ("🗜", "Архивы"),
        "document": ("📄", "Документы"), "app": ("📦", "Программы"),
        "other": ("📎", "Другое"),
    }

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

    def _category(self, msg):
        name = self._name(msg).lower()
        mime = getattr(msg.file, "mime_type", "") or ""
        if getattr(msg, "photo", None) or mime.startswith("image/"):
            return "photo"
        if getattr(msg, "video", None) or mime.startswith("video/"):
            return "video"
        if getattr(msg, "voice", None) or getattr(msg, "audio", None) or mime.startswith("audio/"):
            return "audio"
        if name.endswith((".zip", ".rar", ".7z", ".tar", ".gz", ".xz", ".bz2")):
            return "archive"
        if name.endswith((".exe", ".msi", ".apk", ".appx", ".dll", ".jar", ".deb")):
            return "app"
        if mime.startswith("text/") or name.endswith((".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".json", ".md", ".csv", ".py", ".js", ".html")):
            return "document"
        return "other"

    @staticmethod
    def _note(msg):
        return next((line[2:].strip() for line in (msg.raw_text or "").splitlines()
                     if line.startswith("📝 ")), "")

    def _stamp(self, msg):
        return msg.date.astimezone(timezone.utc).strftime("%d.%m.%Y %H:%M UTC")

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

    async def _scan(self, entity, before=0):
        # Telethon paginates history internally; never load the entire channel into RAM.
        async for msg in self._client.iter_messages(entity, limit=None, offset_id=before, wait_time=1):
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
            icon, category = self.CATEGORIES[self._category(reply)]
            note = " ".join(arg.split())[:220]
            caption = (
                self.MARKER + "\n"
                "📁 " + name + "\n"
                "📦 Размер: " + size + "\n"
                "📂 Категория: " + category + "\n"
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
                "✅ <b>Файл сохранён в SmartStorage</b>\n\n"
                "{} <b>{}</b>\n"
                "🔖 Номер: <code>#{}</code>\n"
                "📦 Размер: <b>{}</b>\n"
                "📂 Категория: {}\n"
                "☁️ Хранилище: {}\n\n"
                "<i>В Избранном:</i>\n"
                "<code>.save get {}</code> — получить\n"
                "<code>.save list</code> — каталог".format(
                    icon, self._esc(name), saved.id, self._esc(size),
                    self._esc(category), self._esc(entity.title), saved.id))
        except Exception as exc:
            await self._error(message, exc)

    async def _list(self, message, arg="", query=None):
        await self._saved_only(message)
        entity = await self._entity()
        parts = arg.split()
        category = None
        page = 1
        before = 0
        if query is not None:
            query = query.strip()
            if query.startswith("--before "):
                cursor = query.split(maxsplit=2)
                if len(cursor) != 3 or not cursor[1].isdigit():
                    raise ValueError("Пример: .save find --before 42 zip")
                before = int(cursor[1])
                query = cursor[2].strip()
            if not query:
                raise ValueError("Напиши .save find название, например .save find zip")
        else:
            if parts and parts[0].lower() in self.CATEGORIES:
                category = parts.pop(0).lower()
            if len(parts) == 2 and parts[0] == "before" and parts[1].isdigit():
                before = int(parts[1])
                if before == 0:
                    raise ValueError("Номер файла должен быть больше нуля")
            elif parts:
                if len(parts) != 1 or not parts[0].isdigit() or int(parts[0]) < 1:
                    raise ValueError("Пример: .save list 2 или .save list archive 2. Категории: .save types")
                page = int(parts[0])
        if not 0 <= before < 2147483648:
            raise ValueError("Некорректный номер файла")
        start = (page - 1) * self.PAGE_SIZE
        found = []
        count = 0
        async for msg in self._scan(entity, before=before):
            if category and self._category(msg) != category:
                continue
            if query and query.casefold() not in (self._name(msg) + "\n" + msg.raw_text).casefold():
                continue
            if count >= start:
                found.append(msg)
            count += 1
            if len(found) > self.PAGE_SIZE:
                break
        more = len(found) > self.PAGE_SIZE
        found = found[:self.PAGE_SIZE]
        label = ("Поиск: " + self._esc(query[:100]) if query else
                 self.CATEGORIES[category][1] if category else "Все файлы")
        location = ("До #" + str(before)) if before else ("Страница " + str(page))
        lines = ["☁️ <b>SmartStorage · Каталог</b>",
                 "📂 {} | {}".format(label, location), ""]
        if not found:
            lines.extend(["📭 <b>Больше файлов не найдено.</b>",
                          "<code>.save list</code> — в начало каталога"])
        for msg in found:
            icon, kind = self.CATEGORIES[self._category(msg)]
            lines.append("{} <code>#{}</code> · <b>{}</b>\n"
                         "    {} · {}".format(icon, msg.id,
                         self._esc(self._name(msg)),
                         self._size(getattr(msg.file, "size", 0)),
                         msg.date.strftime("%d.%m.%Y")))
            note = self._note(msg)
            if note:
                lines.append("    📝 <i>{}</i>".format(self._esc(note[:75])))
            lines.append("")
        suffix = (" " + category) if category else ""
        if page > 1 and not query and not before:
            lines.append("◀ <code>.save list{} {}</code>".format(suffix, page - 1))
        if more:
            last = found[-1].id
            if query:
                lines.append("▶ <code>.save find --before {} {}</code>".format(last, self._esc(query)))
            else:
                lines.append("▶ <code>.save list{} before {}</code>".format(suffix, last))
        elif found:
            lines.append("✓ Конец результатов")
        lines.extend(["", "<code>.save list</code> — в начало",
                      "<code>.save get ID</code> — получить файл",
                      "<code>.save types</code> — категории",
                      "<i>Доступна вся история хранилища.</i>"])
        await utils.answer(message, "\n".join(lines))

    async def _types(self, message):
        await self._saved_only(message)
        lines = ["📂 <b>Категории SmartStorage</b>", ""]
        for key, (icon, label) in self.CATEGORIES.items():
            lines.append("{} <b>{}</b> — <code>.save list {}</code>".format(icon, label, key))
        lines.append("\n<code>.save list</code> — все файлы")
        await utils.answer(message, "\n".join(lines))

    async def _info(self, message, arg):
        """ID — подробности файла."""
        try:
            await self._saved_only(message)
            entity = await self._entity()
            msg = await self._record(entity, arg.strip().lstrip("#"))
            stamp = self._stamp(msg)
            icon, category = self.CATEGORIES[self._category(msg)]
            details = "\n".join(line for line in msg.raw_text.splitlines()[1:] if not line.startswith("🔖 Номер:") and not line.startswith("📂 Категория:"))
            await utils.answer(message,
                "☁️ <b>Карточка файла #{}</b>\n\n"
                "{} Категория: {}\n{}\n🕓 Добавлен: {}\n\n"
                "<code>.save get {}</code> — получить\n"
                "<code>.save edit {} описание</code> — изменить описание\n"
                "<code>.save link {}</code> — ссылка".format(
                    msg.id, icon, category, self._esc(details), stamp,
                    msg.id, msg.id, msg.id))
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
            await utils.answer(message, "⏳ <b>SmartStorage:</b> подсчитываю файлы во всей истории…")
            count, size = 0, 0
            counts = dict.fromkeys(self.CATEGORIES, 0)
            async for msg in self._scan(entity):
                counts[self._category(msg)] += 1
                count += 1
                size += getattr(msg.file, "size", 0) or 0
            await utils.answer(message,
                "☁️ <b>SmartStorage</b>\n"
                "Канал: <b>{}</b>\nID: <code>{}</code>\n"
                "Файлов: <b>{}</b>\nОбъём: <b>{}</b>\n"
                "\n<b>По категориям</b>\n{}\n\n"
                "<i>Статистика всей доступной истории канала.</i>".format(
                    self._esc(entity.title), tg_utils.get_peer_id(entity), count,
                    self._size(size), "\n".join("{} {} — {}".format(icon, label, counts[key])
                    for key, (icon, label) in self.CATEGORIES.items())))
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
        configured = bool(str(self.config["storage_chat"]).strip())
        await utils.answer(message,
            "☁️ <b>SmartStorage v1.3.0</b>\n"
            + ("🟢 Хранилище настроено\n\n" if configured else
               "🟡 Хранилище не настроено\n"
               "В Избранном напиши <code>.save create</code>.\n\n") +
            "<b>📥 Сохранение</b>\n"
            "<code>.save</code> — ответом на файл\n"
            "<code>.save add исходники #MiMi</code> — с описанием\n\n"
            "<b>📂 Каталог (в Избранном)</b>\n"
            "<code>.save list</code> — все файлы без лимита истории\n"
            "<code>.save types</code> — категории\n"
            "<code>.save list archive</code> — архивы\n"
            "<code>.save find zip</code> — поиск по всей истории\n"
            "<code>.save 42</code> — получить файл №42\n"
            "<code>.save info 42</code> — карточка файла\n\n"
            "<b>⚙️ Управление (в Избранном)</b>\n"
            "<code>.save edit 42 текст</code> — описание\n"
            "<code>.save link 42</code> — ссылка\n"
            "<code>.save del 42</code> — удаление с подтверждением\n"
            "<code>.save stats</code> — объём и статистика\n"
            "<code>.save create [название]</code> — создать канал\n"
            "<code>.config SmartStorage</code> — выбрать канал\n\n"
            "<i>42 — пример номера. Используй номер из каталога.</i>")

    @loader.owner
    async def savecmd(self, message):
        """[list/types/find/get/info/add/edit/del/link/stats/create/help] — файловое хранилище."""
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
                await self._list(message, arg)
            elif action in ("find", "search"):
                await self._list(message, query=arg)
            elif action in ("types", "categories"):
                await self._types(message)
            elif action == "info":
                await self._info(message, arg)
            elif action == "get":
                await self._get(message, arg)
            elif action.lstrip("#").isdigit() and not arg:
                await self._get(message, action)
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
