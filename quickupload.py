# meta developer: @hardst1ly
# requires: aiohttp
import asyncio
import html
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
import aiohttp
from .. import loader, utils

@loader.tds
class QuickUploadMod(loader.Module):
    """Временные ссылки на собственные файлы."""
    strings = {"name": "QuickUpload"}
    LIMIT = 100 * 1048576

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

    @loader.owner
    async def upcmd(self, message):
        """Ответ на файл: .up [1h/12h/24h/72h] confirm."""
        if not message.out or message.sender_id != self._owner:
            return
        args = utils.get_args_raw(message).lower().split()
        if args not in (["confirm"], *([t, "confirm"] for t in ("1h", "12h", "24h", "72h"))):
            await utils.answer(message, "☁️ <b>QuickUpload</b>\nОтветь на свой файл: <code>.up 24h confirm</code>\nСрок: 1h / 12h / 24h / 72h. По умолчанию 24h.\nФайл попадёт на Litterbox; любой обладатель ссылки сможет скачать его. Ссылка придёт в Избранное. Не загружай секреты.")
            return
        ttl = args[0] if len(args) == 2 else "24h"
        try:
            reply, name = await self._source(message)
            async with self._lock:
                await utils.answer(message, "☁️ Загружаю файл…")
                with tempfile.TemporaryDirectory(prefix="quickupload-") as d:
                    p = Path(d) / "upload"
                    await reply.download_media(file=str(p))
                    if not p.is_file() or p.stat().st_size > self.LIMIT:
                        raise ValueError("Файл отсутствует или превышает лимит")
                    with p.open("rb") as stream:
                        form = aiohttp.FormData()
                        form.add_field("reqtype", "fileupload")
                        form.add_field("time", ttl)
                        form.add_field("fileToUpload", stream, filename=name, content_type="application/octet-stream")
                        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600)) as session:
                            async with session.post("https://litterbox.catbox.moe/resources/internals/api.php", data=form, allow_redirects=False) as response:
                                if response.status != 200:
                                    raise ValueError("Litterbox: HTTP {}".format(response.status))
                                data = await response.content.read(4097)
                    link = data.decode("utf-8").strip()
                    parsed = urlsplit(link)
                    if len(data) > 4096 or parsed.scheme != "https" or parsed.netloc != "litter.catbox.moe" or not parsed.path or any(c.isspace() for c in link):
                        raise ValueError("Сервис не вернул ожидаемую ссылку")
                    await self._client.send_message("me", "☁️ QuickUpload\n{}\nСрок: {}\n{}".format(name, ttl, link), parse_mode=None, link_preview=False)
            await utils.answer(message, "✅ Ссылка отправлена в Избранное")
        except Exception as e:
            await utils.answer(message, "❌ QuickUpload: " + html.escape(str(e) if isinstance(e, ValueError) else type(e).__name__))
