# meta developer: @hardst1ly
# requires: cryptography
"""SmartBackup — encrypted snapshots of Hikka settings and local modules."""
import asyncio
import hashlib
import html
import io
import json
import os
import re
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


@loader.tds
class SmartBackupMod(loader.Module):
    """Зашифрованные резервные копии Hikka."""
    strings = {"name": "SmartBackup"}
    VERSION = "1.0.0"
    MARKER = "#SmartBackupV1"
    MAX_BYTES = 16 * 1024 * 1024
    SECRET_KEYS = re.compile(
        r"token|password|passwd|secret|session|api.?hash|api.?key|access.?key|private.?key|basic.?auth|auth.?key|credential",
        re.I,
    )

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("backup_chat", "", "ID приватного канала (-100...)."),
            loader.ConfigValue("interval_hours", 24, "Интервал автобэкапа, 1–168 часов.",
                               validator=loader.validators.Integer(minimum=1, maximum=168)),
            loader.ConfigValue("auto_backup", False, "Автоматические резервные копии.",
                               validator=loader.validators.Boolean()),
        )
        self._lock = asyncio.Lock()
        self._task = None
        self._retry_after = 0

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)
        self._root = Path.home() / ".local" / "share" / "smartbackup" / str(self._owner)
        self._task = asyncio.create_task(self._loop())

    async def on_unload(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    @staticmethod
    def _esc(value):
        return html.escape(str(value))

    def _cipher(self, create=False):
        path = self._root / "backup.key"
        if not path.exists():
            if not create:
                raise ValueError("Локальный ключ отсутствует. Восстанови свой backup.key на сервере.")
            if self.get("key_created", False):
                raise ValueError("Старый ключ потерян. Не создаю новый автоматически.")
            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
            self.set("key_created", True)
        return Fernet(path.read_bytes())

    def _sanitize(self, value):
        if isinstance(value, dict):
            return {str(k): self._sanitize(v) for k, v in value.items()
                    if not self.SECRET_KEYS.search(str(k))}
        if isinstance(value, (list, tuple)):
            return [self._sanitize(v) for v in value]
        return value

    def _snapshot(self):
        # Serialize database data, not Telegram session files or arbitrary directories.
        db = self._sanitize(dict(self._db))
        db.pop(self.__class__.__name__, None)
        raw = json.dumps(db, ensure_ascii=False, indent=2).encode("utf-8")
        if len(raw) > self.MAX_BYTES:
            raise ValueError("База превышает 16 МиБ")
        items = {"database.json": raw}
        base = getattr(loader, "LOADED_MODULES_DIR", None)
        if base:
            for path in sorted(Path(base).glob("**/*.py")):
                if path.is_symlink() or not path.is_file():
                    continue
                if not path.name.endswith(str(self._owner) + ".py"):
                    continue
                if path.stat().st_size > 1024 * 1024:
                    raise ValueError("Слишком большой локальный модуль: " + path.name)
                if "modules/" + path.name in items:
                    raise ValueError("Повторяющееся имя модуля: " + path.name)
                items["modules/" + path.name] = path.read_bytes()
        if sum(map(len, items.values())) > self.MAX_BYTES:
            raise ValueError("Данные резервной копии превышают 16 МиБ")
        manifest = {
            "format": 1, "owner": self._owner,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "files": {k: hashlib.sha256(v).hexdigest() for k, v in items.items()},
        }
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in items.items():
                z.writestr(name, data)
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        return archive.getvalue(), len(items) - 1

    async def _channel(self):
        raw = str(self.config["backup_chat"]).strip()
        if not raw:
            raise ValueError("Создай канал: .sbackup create")
        try:
            peer = int(raw)
        except ValueError:
            raise ValueError("В backup_chat нужен числовой ID канала")
        if peer >= 0:
            raise ValueError("Нужен отрицательный ID канала")
        try:
            entity = await self._client.get_entity(peer)
        except ValueError:
            entity = None
            async for dialog in self._client.iter_dialogs():
                if dialog.id == peer:
                    entity = dialog.entity
                    break
        if not isinstance(entity, types.Channel) or not entity.broadcast:
            raise ValueError("Выбери приватный канал")
        if getattr(entity, "username", None) or any(
            getattr(x, "active", False) for x in (getattr(entity, "usernames", None) or [])
        ):
            raise ValueError("Публичный канал не подходит")
        if not getattr(entity, "creator", False):
            raise ValueError("Нужен канал, владельцем которого являешься ты")
        return entity

    async def _backup(self):
        async with self._lock:
            entity = await self._channel()
            cipher = self._cipher(create=True)
            archive, count = self._snapshot()
            encrypted = cipher.encrypt(archive)
            data = io.BytesIO(encrypted)
            data.name = datetime.now(timezone.utc).strftime("hikka-%Y%m%d-%H%M%S.sbk")
            msg = await self._client.send_file(
                entity, data, force_document=True, parse_mode=None,
                caption=self.MARKER + "\n🔒 Зашифрованный бэкап Hikka\n"
                "Локальных модулей: {}\nРазмер: {:.1f} КиБ".format(count, len(encrypted) / 1024),
            )
            self.set("last_success", time.time())
            self.set("last_id", msg.id)
            self.set("error", "")
            return msg.id, count, len(encrypted)

    async def _loop(self):
        while True:
            try:
                if self.config["auto_backup"] and time.time() >= self._retry_after:
                    if time.time() - float(self.get("last_success", 0)) >= int(self.config["interval_hours"]) * 3600:
                        await self._backup()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.set("error", type(exc).__name__)
                self._retry_after = time.time() + max(300, int(getattr(exc, "seconds", 0) or 0))
            await asyncio.sleep(30)

    def _valid(self, msg):
        return bool(msg and getattr(msg, "document", None)
                    and (msg.raw_text or "").split("\n", 1)[0] == self.MARKER
                    and (getattr(msg.file, "name", "") or "").endswith(".sbk"))

    async def _read(self, arg):
        if not arg.isdigit() or not 0 < int(arg) < 2147483648:
            raise ValueError("Укажи ID бэкапа из .sbackup list")
        msg = await self._client.get_messages(await self._channel(), ids=int(arg))
        if not self._valid(msg):
            raise ValueError("Бэкап не найден")
        if (getattr(msg.file, "size", 0) or 0) > self.MAX_BYTES * 2:
            raise ValueError("Архив слишком большой")
        raw = await msg.download_media(file=bytes)
        if not raw or len(raw) > self.MAX_BYTES * 2:
            raise ValueError("Неверный размер архива")
        try:
            archive = self._cipher().decrypt(raw)
        except InvalidToken:
            raise ValueError("Ключ не подходит или архив повреждён")
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            entries = z.infolist()
            names = [e.filename for e in entries]
            if len(names) != len(set(names)) or len(names) > 10000:
                raise ValueError("Некорректный список файлов")
            if sum(e.file_size for e in entries) > self.MAX_BYTES + 2 * 1024 * 1024:
                raise ValueError("Слишком большой распакованный архив")
            if any(n not in ("manifest.json", "database.json")
                   and not re.fullmatch(r"modules/[^/\\]+\.py", n) for n in names):
                raise ValueError("Недопустимое имя файла в архиве")
            manifest = json.loads(z.read("manifest.json"))
            if manifest.get("format") != 1 or manifest.get("owner") != self._owner:
                raise ValueError("Формат или аккаунт не совпадает")
            files = manifest["files"]
            if set(files) != set(names) - {"manifest.json"} or "database.json" not in files:
                raise ValueError("Неполный архив")
            result = {}
            for name, digest in files.items():
                data = z.read(name)
                if hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError("Контрольная сумма не совпадает")
                result[name] = data
            if not isinstance(json.loads(result["database.json"]), dict):
                raise ValueError("Некорректная база")
        return manifest, result

    @loader.owner
    async def sbackupcmd(self, message):
        """[create/now/list/auto/status/verify/recover/key/help] — резервные копии."""
        try:
            if message.chat_id != self._owner:
                raise ValueError("Управление только в Избранном")
            raw = (utils.get_args_raw(message) or "help").strip()
            action, _, arg = raw.partition(" ")
            action, arg = action.lower(), arg.strip()
            if action == "create":
                async with self._lock:
                    if str(self.config["backup_chat"]).strip():
                        raise ValueError("Канал уже настроен. Измени backup_chat через .config")
                    self._cipher(create=True)
                    res = await self._client(functions.channels.CreateChannelRequest(
                        title=(arg or "SmartBackup")[:80], about="Зашифрованные личные резервные копии",
                        broadcast=True, megagroup=False))
                    channel = next(c for c in res.chats if isinstance(c, types.Channel))
                    self.config["backup_chat"] = str(tg_utils.get_peer_id(channel))
                out = "✅ Канал создан. <code>.sbackup now</code> — первый бэкап.\n<code>.sbackup key</code> — где лежит ключ."
            elif action == "now":
                bid, count, size = await self._backup()
                out = "✅ <b>Бэкап #{}</b>\n🔒 Зашифрован\n📦 {:.1f} КиБ\n📂 Локальных модулей: {}\n<code>.sbackup verify {}</code>".format(bid, size / 1024, count, bid)
            elif action == "list":
                page = int(arg or "1")
                if page < 1:
                    raise ValueError("Номер страницы от 1")
                entity = await self._channel()
                rows = []
                seen = 0
                async for msg in self._client.iter_messages(entity, limit=None):
                    if not self._valid(msg):
                        continue
                    seen += 1
                    if seen <= (page - 1) * 8:
                        continue
                    rows.append(msg)
                    if len(rows) == 9:
                        break
                out = "☁️ <b>SmartBackup · История</b>\n\n" + ("\n".join(
                    "🔒 <code>#{}</code> · {} · {:.1f} КиБ".format(m.id, m.date.strftime("%d.%m.%Y %H:%M"), (m.file.size or 0) / 1024)
                    for m in rows[:8]) or "Бэкапов нет")
                if len(rows) > 8:
                    out += "\n\n<code>.sbackup list {}</code> — дальше".format(page + 1)
            elif action == "auto":
                if arg not in ("on", "off"):
                    raise ValueError("Используй .sbackup auto on/off")
                if arg == "on":
                    await self._channel()
                    self._cipher(create=True)
                self.config["auto_backup"] = arg == "on"
                out = "✅ Автобэкап: " + ("включён" if arg == "on" else "выключен")
            elif action == "status":
                last = float(self.get("last_success", 0))
                stamp = datetime.fromtimestamp(last, timezone.utc).strftime("%d.%m.%Y %H:%M UTC") if last else "нет"
                out = "☁️ <b>SmartBackup</b>\nАвтобэкап: {}\nИнтервал: {} ч\nПоследний: {}\nОшибка: {}".format(
                    "вкл" if self.config["auto_backup"] else "выкл",
                    self.config["interval_hours"], stamp, self._esc(self.get("error", "") or "нет"))
            elif action == "key":
                out = "🔑 Ключ хранится только на сервере:\n<code>{}</code>\nСохрани отдельную защищённую копию ключа вручную. Без него архивы не восстановить.".format(self._esc(self._root / "backup.key"))
            elif action in ("verify", "recover"):
                manifest, files = await self._read(arg)
                if action == "verify":
                    out = "✅ Архив #{} расшифрован, контрольные суммы совпадают.\nФайлов: {}".format(arg, len(files))
                else:
                    folder = self._root / ("recovery-" + arg + "-" + str(time.time_ns()))
                    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
                    for name, data in files.items():
                        path = folder / name
                        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        with os.fdopen(fd, "wb") as f:
                            f.write(data)
                    out = "✅ Проверенные файлы извлечены локально:\n<code>{}</code>\nРабочая база не изменена. Модули не запущены. После восстановления удали распакованную копию вручную.".format(self._esc(folder))
            else:
                out = ("☁️ <b>SmartBackup v1.0.0</b>\n\n"
                       "<code>.sbackup create</code> — создать канал\n"
                       "<code>.sbackup now</code> — сделать бэкап\n"
                       "<code>.sbackup list [страница]</code> — история\n"
                       "<code>.sbackup auto on/off</code> — автобэкап\n"
                       "<code>.sbackup verify ID</code> — проверить архив\n"
                       "<code>.sbackup recover ID</code> — извлечь на сервере\n"
                       "<code>.sbackup key</code> — путь к ключу\n"
                       "<code>.sbackup status</code> — состояние\n"
                       "<code>.config SmartBackup</code> — канал и интервал")
            await utils.answer(message, out)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            await utils.answer(message, "❌ <b>SmartBackup:</b> " + self._esc(reason))
