# meta developer: @hardst1ly
# scope: hikka_only
# requires: cryptography
"""MiMi BackupAll: encrypted full Hikka snapshots in a private forum."""
import asyncio
import hashlib
import html
import io
import json
import os
import re
import secrets
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
try:
    from hikkatl import functions, types, utils as tg_utils
except ImportError:
    from telethon import functions, types, utils as tg_utils
from .. import loader, utils

__version__ = (1, 1, 0)


@loader.tds
class MiMiBackupAllMod(loader.Module):
    """Полный зашифрованный бэкап Hikka в топик Backups."""
    strings = {"name": "MiMiBackupAll"}
    MAGIC = b"MIMIBACKUP1\n"
    LIMIT = 64 * 1024 * 1024

    def __init__(self):
        self._lock = asyncio.Lock()

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)
        self._legacy_root = Path(loader.LOADED_MODULES_DIR).resolve().parent / "mimi_backup_keys" / str(self._owner)
        self._root = self._legacy_root

    def _roots(self):
        saved = self.get("key_root", "")
        roots = []
        if saved:
            roots.append(Path(saved))
        roots.extend([
            self._legacy_root,
            Path("/data") / "mimi_backup_keys" / str(self._owner),
            Path.home() / ".local" / "share" / "mimi_backup_keys" / str(self._owner),
            Path(loader.LOADED_MODULES_DIR) / ".mimi_backup_keys" / str(self._owner),
        ])
        return list(dict.fromkeys(roots))

    def _key(self, create=False):
        roots = self._roots()
        errors = []
        # Always recover an existing key before attempting a new location.
        for root in roots:
            path = root / "backup.key"
            try:
                if path.is_symlink():
                    raise ValueError("Ключ не должен быть символической ссылкой.")
                raw = path.read_bytes()
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append("{}: {}".format(path, exc.strerror or type(exc).__name__))
                continue
            cipher = Fernet(raw)
            self._root = root
            self.set("key_root", str(root))
            self.set("key_created", True)
            return cipher
        if not create or self.get("key_created", False):
            raise ValueError("Старый ключ недоступен. Новый не создаю: " + "; ".join(errors or ["backup.key не найден"]))
        # Don't replace a potentially existing but unreadable key.
        if any((root / "backup.key").exists() for root in roots):
            raise ValueError("Существующий ключ недоступен. Проверь права файла.")
        for root in roots:
            path = root / "backup.key"
            try:
                # Do not create directories outside the app or user data.
                if str(root).startswith("/data/"):
                    if not Path("/data").is_dir():
                        continue
                root.mkdir(parents=True, exist_ok=True, mode=0o700)
                if root.is_symlink() or root.stat().st_uid != os.getuid():
                    raise PermissionError("Каталог не принадлежит текущему пользователю")
                os.chmod(str(root), 0o700)
                key = Fernet.generate_key()
                fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as file:
                    file.write(key)
                    file.flush()
                    os.fsync(file.fileno())
                self._root = root
                self.set("key_root", str(root))
                self.set("key_created", True)
                return Fernet(key)
            except FileExistsError:
                raise ValueError("Ключ уже существует. Повтори команду.")
            except OSError as exc:
                errors.append("{}: {}".format(path, exc.strerror or type(exc).__name__))
                # If a key was created but writing failed, never silently
                # generate a second key in a different directory.
                if path.exists():
                    raise ValueError("Не удалось записать ключ: " + str(path))
        raise ValueError("Нет доступного каталога для ключа: " + "; ".join(errors))

    @staticmethod
    def _forum_request(name, entity, **kwargs):
        # Older MTProto layers use channels, newer layers use messages.
        for namespace, arg in ((functions.channels, "channel"), (functions.messages, "peer")):
            cls = getattr(namespace, name, None)
            if cls is not None:
                return cls(**{arg: entity}, **kwargs)
        raise ValueError("Версия Telegram-библиотеки не поддерживает топики.")

    async def _forum(self, peer_override=None):
        peer = peer_override or self.get("backup_chat", 0)
        if not peer:
            result = await self._client(functions.channels.CreateChannelRequest(
                title="MiMi Hikka Backups",
                about="Личные зашифрованные резервные копии",
                megagroup=True, broadcast=False,
            ))
            entity = next(c for c in result.chats if isinstance(c, types.Channel))
            peer = tg_utils.get_peer_id(entity)
            self.set("backup_chat", peer)
        else:
            try:
                entity = await self._client.get_entity(int(peer))
            except ValueError:
                entity = None
                async for dialog in self._client.iter_dialogs():
                    if dialog.id == int(peer):
                        entity = dialog.entity
                        break
                if entity is None:
                    raise ValueError("Приватная группа бэкапов не найдена.")
        full = await self._client(functions.channels.GetFullChannelRequest(entity))
        entity = next((c for c in full.chats
                       if isinstance(c, types.Channel) and c.id == entity.id), entity)
        if (not entity.megagroup or not entity.creator
                or getattr(entity, "username", None)
                or any(getattr(u, "active", False) for u in (getattr(entity, "usernames", None) or []))
                or getattr(full.full_chat, "participants_count", None) != 1):
            raise ValueError("Группа бэкапов должна быть приватной, только с твоим аккаунтом.")
        if not getattr(entity, "forum", False):
            if peer_override:
                raise ValueError("У выбранной группы должны быть включены темы.")
            await self._client(functions.channels.ToggleForumRequest(channel=entity, enabled=True))
        # Query by title to recover cleanly if creation succeeded before a restart.
        result = await self._client(self._forum_request(
            "GetForumTopicsRequest", entity, q="Backups",
            offset_date=None, offset_id=0, offset_topic=0, limit=50,
        ))
        topic = next((t for t in result.topics
                      if getattr(t, "title", None) == "Backups" and not getattr(t, "closed", False)), None)
        if topic:
            topic_id = topic.id
        else:
            result = await self._client(self._forum_request(
                "CreateForumTopicRequest", entity, title="Backups",
                random_id=secrets.randbits(63),
            ))
            topic_id = None
            for update in getattr(result, "updates", []):
                msg = getattr(update, "message", None)
                if isinstance(getattr(msg, "action", None), types.MessageActionTopicCreate):
                    topic_id = msg.id
                    break
            if not topic_id:
                result = await self._client(self._forum_request(
                    "GetForumTopicsRequest", entity, q="Backups",
                    offset_date=None, offset_id=0, offset_topic=0, limit=50,
                ))
                topic_id = next((t.id for t in result.topics
                                 if getattr(t, "title", None) == "Backups"
                                 and not getattr(t, "closed", False)), None)
            if not topic_id:
                raise ValueError("Не удалось получить ID топика Backups.")
        self.set("backup_chat", tg_utils.get_peer_id(entity))
        self.set("prefer_saved", False)
        return entity, int(topic_id)

    @staticmethod
    def _json(data):
        return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")

    def _snapshot(self):
        # Called on the event loop: copy the live DB and module references
        # before running slow pip/archive operations in an executor.
        items = {"database.json": self._json(dict(self._db))}
        try:
            urls = self.lookup("Loader").get("loaded_modules", {})
        except Exception:
            urls = {}
        items["db_mods.json"] = self._json(urls)
        modules, missing, external = [], [], set()
        root = Path(loader.LOADED_MODULES_DIR)
        for mod in list(self.allmodules.modules):
            name = mod.__class__.__name__
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                missing.append(name)
                continue
            origin = str(getattr(mod, "__origin__", "") or "")
            core = origin.startswith("<core")
            folder = "core" if core else "modules"
            filename = name + ".py" if core else "{}_{}.py".format(name, self._owner)
            archive_name = folder + "/" + filename
            source = None
            saved = root / filename
            try:
                if not core and saved.is_file() and not saved.is_symlink():
                    if saved.stat().st_size <= 4 * 1024 * 1024:
                        source = saved.read_bytes()
            except OSError:
                # Try the in-memory source loader instead.
                pass
            if source is None:
                pymod = sys.modules.get(mod.__class__.__module__)
                source_loader = getattr(pymod, "__loader__", None)
                getter = getattr(source_loader, "get_source", None)
                if getter:
                    try:
                        value = getter(pymod.__name__)
                        if isinstance(value, str):
                            source = value.encode("utf-8")
                        elif isinstance(value, bytes):
                            source = value
                    except Exception:
                        pass
            if source and len(source) <= 4 * 1024 * 1024:
                items[archive_name] = source
                modules.append({"name": name, "path": archive_name, "origin": origin, "core": core})
                if not core:
                    external.add(filename)
            else:
                missing.append(name)
        # Also keep saved but currently unloaded local modules of this account.
        for path in sorted(root.glob("*_{}.py".format(self._owner))):
            if path.name in external or path.is_symlink() or not path.is_file():
                continue
            try:
                if path.stat().st_size > 4 * 1024 * 1024:
                    missing.append(path.name)
                    continue
                items["modules/" + path.name] = path.read_bytes()
            except OSError:
                missing.append(path.name)
                continue
            modules.append({"name": path.stem, "path": "modules/" + path.name,
                            "origin": "local", "core": False})
        return items, modules, missing

    @classmethod
    def _package(cls, snapshot, cipher, owner):
        items, modules, missing = snapshot
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "freeze", "--all"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=90, check=False,
        )
        if proc.returncode:
            raise ValueError("pip freeze завершился ошибкой. Неполный архив не отправлен.")
        items["requirements.txt"] = proc.stdout
        # A standard Hikka module backup for convenient manual restoration.
        modzip = io.BytesIO()
        with zipfile.ZipFile(modzip, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("db_mods.json", items["db_mods.json"])
            for name, value in items.items():
                if name.startswith("modules/"):
                    archive.writestr(name.split("/", 1)[1], value)
        items["mods.zip"] = modzip.getvalue()
        if sum(len(value) for value in items.values()) > cls.LIMIT:
            raise ValueError("Бэкап превышает лимит 64 МиБ.")
        manifest = {
            "format": 1, "owner": owner,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "python": sys.version, "modules": modules,
            "missing_sources": missing,
            "files": {name: hashlib.sha256(value).hexdigest() for name, value in items.items()},
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, value in items.items():
                archive.writestr(name, value)
            archive.writestr("manifest.json", cls._json(manifest))
        encrypted = cls.MAGIC + cipher.encrypt(buf.getvalue())
        return encrypted, manifest

    @classmethod
    def _package_heroku(cls, snapshot, owner):
        """Native Heroku ZIP layout; intentionally not Fernet encrypted."""
        items, modules, missing = snapshot
        original = json.loads(items["database.json"])
        db = {}
        excluded = {"hikka.inline", "heroku.inline", "MiMiBackupAllMod", "MiMiBackupAll"}
        for key, value in original.items():
            if key in excluded:
                continue
            target = "heroku." + key[6:] if key.startswith("hikka.") else key
            if target in db:
                raise ValueError("Конфликт разделов базы: " + target)
            db[target] = value
        # Heroku needs to initialize its own inline bot and service chat.
        # Retain normal module settings; do not migrate backup destinations.
        for name in ("HikkaBackupMod", "HerokuBackupMod"):
            db.pop(name, None)

        urls = json.loads(items["db_mods.json"])
        if not isinstance(urls, dict):
            raise ValueError("Некорректный список модулей.")
        skip = {"MiMiBackupAllMod", "MiMiBackupAll"}
        urls = {k: v for k, v in urls.items() if k not in skip}
        modzip = io.BytesIO()
        count = 0
        with zipfile.ZipFile(modzip, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("db_mods.json", cls._json(urls))
            for name, source in items.items():
                if not name.startswith("modules/"):
                    continue
                filename = name.split("/", 1)[1]
                if filename in {"{}_{}.py".format(k, owner) for k in skip}:
                    continue
                z.writestr(filename, source)
                count += 1

        proc = subprocess.run(
            [sys.executable, "-m", "pip", "freeze", "--all"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=90, check=False,
        )
        if proc.returncode:
            raise ValueError("pip freeze завершился ошибкой.")
        db_bytes = cls._json(db)
        mod_bytes = modzip.getvalue()
        if len(db_bytes) + len(mod_bytes) + len(proc.stdout) > cls.LIMIT:
            raise ValueError("Бэкап превышает 64 МиБ.")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("db.json", db_bytes)
            archive.writestr("mods.zip", mod_bytes)
            archive.writestr("requirements.txt", proc.stdout)
            archive.writestr("migration.json", cls._json({
                "source": "Hikka", "target": "Heroku", "owner": owner,
                "missing_sources": missing,
                "external_sources": count,
                "inline_settings_excluded": True,
                "warning": "Native restoreall does not install requirements.txt",
            }))
        # Check the exact layout read by Heroku's restoreall command.
        with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as z:
            if z.testzip() is not None:
                raise ValueError("Ошибка проверки архива.")
            with zipfile.ZipFile(io.BytesIO(z.read("mods.zip"))) as inner:
                if inner.testzip() is not None:
                    raise ValueError("Ошибка проверки архива модулей.")
        return buf.getvalue(), count, len(missing)

    async def _export_heroku(self, message):
        await utils.answer(message, "📦 Создаю архив для Heroku…")
        snapshot = self._snapshot()
        raw, count, missing = await asyncio.get_running_loop().run_in_executor(
            None, self._package_heroku, snapshot, self._owner,
        )
        data = io.BytesIO(raw)
        data.name = datetime.now(timezone.utc).strftime("heroku-%Y%m%d-%H%M%S.backup")
        await self._client.send_file(
            "me", data, force_document=True, parse_mode=None, silent=True,
            caption=("Heroku migration\n"
                     "Исходников: {} | Недоступно: {}\n"
                     "В Heroku ответь .restoreall\n"
                     "⚠ Архив НЕ зашифрован. Не пересылай другим."
                     ).format(count, missing),
        )
        await utils.answer(message, (
            "✅ <b>Heroku-архив в Избранном.</b>\n"
            "Ответь на него командой <code>.restoreall</code> в Heroku.\n"
            "⚠️ База заменяется полностью; зависимости устанавливаются отдельно.\n"
            "Архив не зашифрован."
        ))

    @loader.owner
    async def backupallcmd(self, message):
        """[heroku|saved|forum|-100ID] — полный бэкап или экспорт в Heroku."""
        if message.chat_id != self._owner:
            return await utils.answer(message, "🔒 Запусти .backupall в Избранном.")
        if self._lock.locked():
            return await utils.answer(message, "Резервное копирование уже выполняется.")
        async with self._lock:
            stage = "начало"
            try:
                arg = (utils.get_args_raw(message) or "").strip().lower()
                if arg == "heroku":
                    stage = "экспорт Heroku"
                    return await self._export_heroku(message)
                await utils.answer(message, "📦 Собираю резервную копию Hikka…")
                stage = "ключ шифрования"
                cipher = self._key(create=True)
                stage = "место сохранения"
                if arg not in ("", "saved", "forum") and not re.fullmatch(r"-100[0-9]+", arg):
                    raise ValueError("Используй .backupall [heroku|saved|forum|-100ID]")
                entity, topic_id, fallback = "me", None, False
                if arg == "saved":
                    self.set("prefer_saved", True)
                elif arg or not self.get("prefer_saved", False):
                    try:
                        entity, topic_id = await self._forum(int(arg) if arg.startswith("-100") else None)
                    except Exception as exc:
                        if type(exc).__name__ != "ChannelsTooMuchError":
                            raise
                        self.set("prefer_saved", True)
                        fallback = True
                stage = "база и модули"
                snapshot = self._snapshot()
                stage = "pip и архив"
                encrypted, manifest = await asyncio.get_running_loop().run_in_executor(
                    None, self._package, snapshot, cipher, self._owner,
                )
                data = io.BytesIO(encrypted)
                data.name = datetime.now(timezone.utc).strftime("hikka-%Y%m%d-%H%M%S.backup")
                count = len(manifest["modules"])
                missing = len(manifest["missing_sources"])
                caption = (
                    "🔐 MiMi BackupAll\n"
                    "База + модули + pip\n"
                    "Исходники: {} | Недоступно: {}\n"
                    "Размер: {:.2f} МиБ"
                ).format(count, missing, len(encrypted) / 1048576)
                stage = "отправка файла"
                kwargs = {"reply_to": topic_id} if topic_id is not None else {}
                sent = await self._client.send_file(
                    entity, data, caption=caption, force_document=True,
                    parse_mode=None, silent=True, **kwargs,
                )
                if topic_id is not None:
                    link = "https://t.me/c/{}/{}/{}".format(entity.id, topic_id, sent.id)
                    destination = "<a href='{}'>Backups</a>".format(link)
                else:
                    destination = "Избранное"
                warning = ("\n⚠️ Telegram: лимит каналов. Использовано Избранное."
                           if fallback else "")
                await utils.answer(message, (
                    "✅ <b>Бэкап сохранён</b>\n"
                    "📁 {}\n"
                    "📦 {:.2f} МиБ · {} исходников\n"
                    "⚠️ Недоступно исходников: {}\n"
                    "🔑 <code>.backupkey</code> — путь к ключу{}"
                ).format(destination, len(encrypted) / 1048576, count, missing, warning))
            except ValueError as exc:
                await utils.answer(message, "❌ " + html.escape(stage + ": " + str(exc)))
            except OSError as exc:
                detail = "{}: {} {}".format(type(exc).__name__, exc.strerror or "", exc.filename or "")
                await utils.answer(message, "❌ BackupAll: " + html.escape(stage + ": " + detail))
            except Exception as exc:
                await utils.answer(message, "❌ BackupAll: " + html.escape(stage + ": " + type(exc).__name__))

    @loader.owner
    async def backupkeycmd(self, message):
        """Путь к локальному ключу (сохрани его отдельно)."""
        if message.chat_id != self._owner:
            return await utils.answer(message, "🔒 Только в Избранном.")
        try:
            self._key()
        except (ValueError, OSError) as exc:
            return await utils.answer(message, "❌ " + html.escape(str(exc)))
        await utils.answer(message, (
            "🔑 <b>Ключ шифрования</b>\n<code>{}</code>\n\n"
            "Скопируй файл через SFTP на отдельный защищённый носитель. "
            "Без этого файла расшифровать .backup нельзя."
        ).format(html.escape(str(self._root / "backup.key"))))

    @classmethod
    def _unpack(cls, raw, cipher, root, owner):
        if not raw.startswith(cls.MAGIC):
            raise ValueError("Неверный формат .backup.")
        try:
            plain = cipher.decrypt(raw[len(cls.MAGIC):])
        except InvalidToken:
            raise ValueError("Неверный ключ или повреждённый архив.")
        with zipfile.ZipFile(io.BytesIO(plain)) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if (len(names) != len(set(names)) or len(names) > 10000
                    or sum(e.file_size for e in entries) > cls.LIMIT + 8 * 1024 * 1024):
                raise ValueError("Некорректный или слишком большой архив.")
            manifest = json.loads(archive.read("manifest.json"))
            if manifest.get("format") != 1 or manifest.get("owner") != owner:
                raise ValueError("Архив другого аккаунта или формата.")
            expected = manifest["files"]
            if set(expected) != set(names) - {"manifest.json"}:
                raise ValueError("Неполный архив.")
            if not {"database.json", "mods.zip", "requirements.txt"} <= set(expected):
                raise ValueError("Нет обязательных файлов.")
            for name, digest in expected.items():
                if not re.fullmatch(r"(?:database\.json|db_mods\.json|requirements\.txt|mods\.zip|(?:core|modules)/[A-Za-z0-9_]+\.py)", name):
                    raise ValueError("Недопустимый путь в архиве.")
                if hashlib.sha256(archive.read(name)).hexdigest() != digest:
                    raise ValueError("Контрольная сумма не совпадает.")
            folder = root / ("recovery-" + str(time.time_ns()))
            folder.mkdir(parents=True, mode=0o700, exist_ok=False)
            for name in names:
                destination = folder / name
                destination.parent.mkdir(mode=0o700, exist_ok=True)
                fd = os.open(str(destination), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as file:
                    file.write(archive.read(name))
        return folder

    @loader.owner
    async def backupunpackcmd(self, message):
        """Ответом на .backup в Избранном — проверить и распаковать на сервере."""
        if message.chat_id != self._owner:
            return await utils.answer(message, "🔒 Только в Избранном.")
        try:
            reply = await message.get_reply_message()
            file = getattr(reply, "file", None)
            if not file or not (file.name or "").endswith(".backup"):
                raise ValueError("Ответь на файл .backup в Избранном.")
            if not file.size or file.size > self.LIMIT * 2:
                raise ValueError("Недопустимый размер архива.")
            cipher = self._key()
            raw = await reply.download_media(bytes)
            if not raw or len(raw) > self.LIMIT * 2:
                raise ValueError("Не удалось скачать архив.")
            folder = await asyncio.get_running_loop().run_in_executor(
                None, self._unpack, raw, cipher, self._root, self._owner,
            )
            await utils.answer(message, (
                "✅ Архив проверен и распакован:\n<code>{}</code>\n"
                "Текущие настройки и пакеты не изменены."
            ).format(html.escape(str(folder))))
        except ValueError as exc:
            await utils.answer(message, "❌ " + html.escape(str(exc)))
        except Exception as exc:
            await utils.answer(message, "❌ BackupAll: " + html.escape(type(exc).__name__))
