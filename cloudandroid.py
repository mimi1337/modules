# meta developer: @hardst1ly
import asyncio
import html
import io
import os
import platform
import re
import shutil
import tempfile
from pathlib import Path

from .. import loader, utils


@loader.tds
class CloudAndroidMod(loader.Module):
    """Private Android development device via a dedicated local ADB connection."""
    strings = {"name": "CloudAndroid"}
    VERSION = "0.1.0"
    TARGET = "127.0.0.1:15555"
    SERVER_PORT = "15037"
    MAX_APK = 100 * 1024 * 1024

    def __init__(self):
        self._lock = asyncio.Lock()
        self._owner = None
        self._connected = False

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)

    def _cb(self, label, action, reply_id=0):
        return {"text": label, "callback": self._panel, "args": (action, reply_id)}

    def _rows(self, reply_id=0):
        rows = [
            [self._cb("🔍 Диагностика", "diagnose"), self._cb("🔄 Статус", "status")],
            [self._cb("🔌 Подключить", "connect"), self._cb("🔌 Отключить", "disconnect")],
            [self._cb("📸 Скриншот", "screen"), self._cb("📱 Приложения", "apps")],
            [self._cb("🏠 Home", "home"), self._cb("⬅ Back", "back")],
        ]
        if reply_id:
            rows.append([self._cb("📦 Установить APK", "install_confirm", reply_id)])
        rows.append([{"text": "✖ Закрыть", "action": "close"}])
        return rows

    def _title(self, detail=""):
        return ("🤖 <b>MiMi CloudAndroid v" + self.VERSION + "</b>\n"
                + ("🟢 ADB подключён" if self._connected else "⚪ ADB не подключён")
                + "\nAndroid: отдельный ReDroid backend\n" + detail)

    def _env(self):
        return {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}

    async def _adb(self, *args, timeout=25, device=True, limit=1024*1024):
        exe = shutil.which("adb")
        if not exe:
            raise ValueError("ADB не установлен внутри Hikka: нужен пакет adb")
        argv = [exe, "-P", self.SERVER_PORT]
        if device:
            argv += ["-s", self.TARGET]
        proc = await asyncio.create_subprocess_exec(
            *argv, *args, env=self._env(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        async def read(stream, cap):
            out = bytearray()
            while True:
                data = await stream.read(65536)
                if not data:
                    return bytes(out)
                out.extend(data)
                if len(out) > cap:
                    raise ValueError("Ответ ADB слишком большой")
        tasks = [asyncio.ensure_future(read(proc.stdout, limit)),
                 asyncio.ensure_future(read(proc.stderr, 65536))]
        try:
            out, err = await asyncio.wait_for(asyncio.gather(*tasks), timeout)
            await asyncio.wait_for(proc.wait(), 5)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if proc.returncode:
            raise ValueError((err or out).decode("utf-8", "replace")[-500:] or "ADB error")
        return out

    async def _reachable(self):
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", 15555), 2)
        except (OSError, asyncio.TimeoutError):
            return False
        writer.close()
        await writer.wait_closed()
        return True

    async def _diagnose(self):
        binder = any(Path(p).exists() for p in ("/dev/binder", "/dev/binderfs", "/dev/hwbinder"))
        kvm = Path("/dev/kvm").exists() and os.access("/dev/kvm", os.R_OK | os.W_OK)
        try:
            fs = Path("/proc/filesystems").read_text()
            binder = binder or "binder" in fs
        except OSError:
            pass
        def mark(value):
            return "✅" if value else "❌"
        return (
            "🔍 <b>Диагностика внутри Hikka</b>\n"
            "Архитектура: <code>" + html.escape(platform.machine()) + "</code>\n"
            "Ядро: <code>" + html.escape(platform.release()) + "</code>\n"
            + mark(shutil.which("adb")) + " ADB\n"
            + mark(shutil.which("scrcpy")) + " scrcpy (необязательно)\n"
            + mark(shutil.which("docker")) + " Docker CLI (не используется модулем)\n"
            + mark(binder) + " Binder виден в контейнере\n"
            + mark(kvm) + " Доступ к /dev/kvm\n"
            + mark(await self._reachable()) + " Локальный Android endpoint 15555\n\n"
            "Отсутствие Binder/KVM внутри Hikka не доказывает их отсутствие на VPS. "
            "ReDroid запускается отдельно на хосте.")

    async def _status(self):
        self._connected = False
        if not await self._reachable():
            return self._title("Backend не доступен. Проверь диагностику.")
        try:
            state = (await self._adb("get-state")).decode().strip()
            self._connected = state == "device"
        except (ValueError, OSError, asyncio.TimeoutError):
            return self._title("Нажми «Подключить».")
        if not self._connected:
            return self._title("ADB: " + html.escape(state))
        version = (await self._adb("shell", "getprop", "ro.build.version.release")).decode().strip()
        boot = (await self._adb("shell", "getprop", "sys.boot_completed")).decode().strip()
        return self._title("Версия Android: <code>" + html.escape(version) + "</code>\n"
                           + ("✅ Загрузка завершена" if boot == "1" else "⏳ Android загружается"))

    async def _require(self):
        if not await self._reachable():
            self._connected = False
            raise ValueError("Локальный Android endpoint недоступен")
        state = (await self._adb("get-state")).decode().strip()
        self._connected = state == "device"
        if not self._connected:
            raise ValueError("Сначала подключи Android")

    async def _apk(self, reply_id):
        if not reply_id:
            raise ValueError("Ответь .android на свой APK в Избранном")
        msg = await self._client.get_messages(self._owner, ids=reply_id)
        if not msg or not msg.document or not msg.file or not (msg.file.name or "").lower().endswith(".apk"):
            raise ValueError("APK не найден")
        if not 0 < msg.document.size <= self.MAX_APK:
            raise ValueError("Лимит APK: 100 MiB")
        return msg

    async def _panel(self, call, action, reply_id=0):
        if getattr(getattr(call, "from_user", None), "id", None) != self._owner:
            return await call.answer("Только владелец", show_alert=True)
        await call.answer()
        rows = self._rows(reply_id)
        try:
            async with self._lock:
                if action == "diagnose":
                    out = await self._diagnose()
                elif action == "status":
                    out = await self._status()
                elif action == "connect":
                    if not await self._reachable():
                        raise ValueError("Android backend не запущен или не настроен локальный канал 15555")
                    await self._adb("connect", self.TARGET, device=False)
                    out = await self._status()
                elif action == "disconnect":
                    if shutil.which("adb"):
                        await self._adb("disconnect", self.TARGET, device=False)
                    self._connected = False
                    out = self._title("ADB отключён. Android на хосте не остановлен.")
                elif action == "screen":
                    await self._require()
                    png = await self._adb("exec-out", "screencap", "-p", limit=16*1024*1024)
                    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                        raise ValueError("Android не вернул PNG")
                    fp = io.BytesIO(png)
                    fp.name = "android.png"
                    await self._client.send_file(self._owner, fp, caption="🤖 CloudAndroid")
                    out = self._title("Скриншот отправлен в Избранное.")
                elif action == "apps":
                    await self._require()
                    raw = await self._adb("shell", "pm", "list", "packages", "-3")
                    apps = sorted(x[8:] for x in raw.decode("utf-8", "replace").splitlines() if x.startswith("package:"))
                    out = self._title("Установлено: " + str(len(apps)) + "\n<pre>"
                                      + html.escape("\n".join(apps)[:1800] or "Нет сторонних приложений") + "</pre>")
                elif action in ("home", "back"):
                    await self._require()
                    await self._adb("shell", "input", "keyevent", "3" if action == "home" else "4")
                    out = self._title("Команда отправлена.")
                elif action == "install_confirm":
                    msg = await self._apk(reply_id)
                    out = self._title("Установить <b>" + html.escape(msg.file.name) + "</b>?\n"
                                      "Только доверенный APK, на собственный Android.")
                    rows = [[self._cb("✅ Установить", "install", reply_id)],
                            [self._cb("Отмена", "status", reply_id)]]
                elif action == "install":
                    await self._require()
                    msg = await self._apk(reply_id)
                    with tempfile.TemporaryDirectory(prefix="cloudandroid-") as tmp:
                        apk = Path(tmp) / "app.apk"
                        await self._client.download_media(msg, file=str(apk))
                        if not apk.is_file() or apk.stat().st_size != msg.document.size:
                            raise ValueError("APK скачан не полностью")
                        result = await self._adb("install", "-r", str(apk), timeout=180)
                    out = self._title(html.escape(result.decode("utf-8", "replace")[-500:]))
                else:
                    raise ValueError("Неизвестное действие")
        except Exception as exc:
            out = self._title("❌ " + html.escape(str(exc)[:500] if isinstance(exc, ValueError) else type(exc).__name__))
        await call.edit(out, reply_markup=rows)

    async def on_unload(self):
        async with self._lock:
            if self._connected and shutil.which("adb"):
                try:
                    await self._adb("disconnect", self.TARGET, device=False, timeout=5)
                except Exception:
                    pass
            self._connected = False

    @loader.owner
    async def androidcmd(self, message):
        """Open CloudAndroid in Saved Messages; reply to an APK to install."""
        if not message.out or message.sender_id != self._owner:
            return
        if message.chat_id != self._owner:
            return await utils.answer(message, "🔒 Открой .android в Избранном.")
        reply = await message.get_reply_message()
        reply_id = reply.id if reply and reply.document and reply.file and (reply.file.name or "").lower().endswith(".apk") else 0
        await self.inline.form(text=self._title(), message=message,
                               reply_markup=self._rows(reply_id), force_me=True, ttl=3600)
