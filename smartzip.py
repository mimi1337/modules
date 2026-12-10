# meta developer: @hardst1ly
import asyncio
import html
import stat
import tempfile
import zipfile
import tarfile
from pathlib import Path
from .. import loader, utils

@loader.tds
class SmartZipMod(loader.Module):
    """ZIP и TAR: создание, просмотр, безопасная распаковка."""
    strings = {"name": "SmartZip"}
    LIMIT = 100 * 1048576
    MAX_OUTPUT = 200 * 1048576
    MAX_FILES = 50

    def __init__(self):
        self._lock = asyncio.Lock()

    async def client_ready(self):
        self._owner = (await self._client.get_me()).id

    async def _source(self, message):
        reply = await message.get_reply_message()
        if not reply or not reply.file:
            raise ValueError("Ответь на файл или медиа")
        if not reply.out or reply.sender_id != self._owner or getattr(reply, "fwd_from", None):
            raise ValueError("Используй собственный файл, которым имеешь право делиться")
        if getattr(reply, "noforwards", False) or getattr(await reply.get_chat(), "noforwards", False):
            raise ValueError("Сохранение медиа запрещено")
        if not reply.file.size or reply.file.size > self.LIMIT:
            raise ValueError("Размер файла: максимум {} МиБ".format(self.LIMIT // 1048576))
        name = (reply.file.name or ("media" + (reply.file.ext or ".bin"))).replace("\\", "/").split("/")[-1]
        name = "".join(c for c in name if c.isprintable())[:180]
        return reply, name if name not in ("", ".", "..") else "file.bin"

    def _process(self, source, folder, name, action):
        if action == "pack":
            out = folder / (name + ".zip")
            with zipfile.ZipFile(str(out), "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                z.write(str(source), arcname=name)
            return [out], []
        is_zip = zipfile.is_zipfile(str(source))
        if not is_zip and not tarfile.is_tarfile(str(source)):
            raise ValueError("Поддерживаются ZIP, TAR, TAR.GZ, TAR.BZ2, TAR.XZ")
        archive = zipfile.ZipFile(str(source)) if is_zip else tarfile.open(str(source), "r:*")
        with archive:
            entries = []
            total = 0
            iterable = archive.infolist() if is_zip else archive
            for item in iterable:
                if len(entries) >= self.MAX_FILES:
                    raise ValueError("Слишком много элементов: максимум 50")
                path = item.filename if is_zip else item.name
                size = item.file_size if is_zip else item.size
                directory = item.is_dir() if is_zip else item.isdir()
                if is_zip:
                    mode = stat.S_IFMT(item.external_attr >> 16)
                    if mode not in (0, stat.S_IFREG, stat.S_IFDIR) or item.flag_bits & 1:
                        raise ValueError("Ссылки, специальные и зашифрованные файлы не поддерживаются")
                elif not (item.isfile() or item.isdir()):
                    raise ValueError("Ссылки и специальные файлы не поддерживаются")
                parts = path.replace("\\", "/").rstrip("/").split("/")
                if any(p in ("", ".", "..") or ":" in p or len(p) > 180 or not p.isprintable() for p in parts):
                    raise ValueError("Небезопасный путь внутри архива")
                if size < 0:
                    raise ValueError("Некорректный размер")
                total += size
                if total > self.MAX_OUTPUT:
                    raise ValueError("Распакованный размер превышает 200 МиБ")
                entries.append((item, parts, size, directory))
            listing = ["/".join(parts) + (" /" if directory else " · {} Б".format(size)) for _, parts, size, directory in entries]
            if action == "list":
                return [], listing
            files = []
            root = folder / "extracted"
            root.mkdir()
            remaining = self.MAX_OUTPUT
            for item, parts, size, directory in entries:
                if directory:
                    continue
                # Flatten into independent directories; never restore archive paths.
                target_dir = root / str(len(files))
                target_dir.mkdir()
                dest = target_dir / parts[-1]
                stream = archive.open(item) if is_zip else archive.extractfile(item)
                if stream is None:
                    raise ValueError("Не удалось прочитать файл")
                written = 0
                with stream, dest.open("xb") as out:
                    while True:
                        chunk = stream.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        remaining -= len(chunk)
                        if written > size or remaining < 0:
                            raise ValueError("Превышен лимит распаковки")
                        out.write(chunk)
                if written != size:
                    raise ValueError("Размер файла не совпадает с заголовком")
                files.append(dest)
            return files, listing

    @loader.owner
    async def zipcmd(self, message):
        """Ответ на файл: .zip pack / list / unpack."""
        if not message.out or message.sender_id != self._owner:
            return
        action = utils.get_args_raw(message).strip().lower()
        if action not in ("pack", "list", "unpack"):
            await utils.answer(message, "📦 <b>SmartZip</b>\n<code>.zip pack</code> — упаковать файл в ZIP\n<code>.zip list</code> — содержимое архива\n<code>.zip unpack</code> — распаковать\nZIP/TAR/GZ/BZ2/XZ. Ответом на свой файл. Результаты в Избранном.")
            return
        try:
            reply, name = await self._source(message)
            async with self._lock:
                await utils.answer(message, "📦 Обрабатываю…")
                with tempfile.TemporaryDirectory(prefix="smartzip-") as d:
                    folder = Path(d)
                    source = folder / "input"
                    await reply.download_media(file=str(source))
                    if not source.is_file() or source.stat().st_size > self.LIMIT:
                        raise ValueError("Файл отсутствует или превышает лимит")
                    files, listing = await asyncio.get_running_loop().run_in_executor(None, self._process, source, folder, name, action)
                    if action == "list":
                        report = folder / "contents.txt"
                        report.write_text("\n".join(listing) or "Пустой архив", encoding="utf-8")
                        files = [report]
                    for p in files:
                        await self._client.send_file("me", str(p), force_document=True)
            await utils.answer(message, "✅ SmartZip: {} файл(ов) в Избранном".format(len(files)))
        except Exception as e:
            await utils.answer(message, "❌ SmartZip: " + html.escape(str(e) if isinstance(e, ValueError) else type(e).__name__))
