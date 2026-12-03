# meta developer: @hardst1ly
"""LiveClock — Telegram profile clock with live server diagnostics."""
import asyncio
import html
import re
from datetime import datetime, timedelta, timezone

from telethon import functions, types, errors
from .. import loader, utils


@loader.tds
class HardLiveClockMod(loader.Module):
    """Часы [ЧЧ:ММ] в фамилии Telegram."""
    strings = {"name": "LiveClock"}
    VERSION = "1.1.0"

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("utc_offset", 5, "Смещение UTC. Казахстан: +5."),
        )
        self._task = None
        self._lock = asyncio.Lock()
        self._blocked = 0

    def _stamp(self):
        offset = float(self.config["utc_offset"])
        if not -12 <= offset <= 14:
            raise ValueError("UTC offset вне диапазона")
        return datetime.now(timezone(timedelta(hours=offset))).strftime("[%H:%M]")

    async def _profile(self):
        # Explicit MTProto request, not an entity cached by the Telegram client.
        users = await asyncio.wait_for(
            self._client(functions.users.GetUsersRequest([types.InputUserSelf()]),
                         flood_sleep_threshold=0), timeout=25)
        if not users:
            raise RuntimeError("Telegram не вернул профиль")
        return users[0].last_name or ""

    async def _write(self, name):
        await asyncio.wait_for(
            self._client(functions.account.UpdateProfileRequest(last_name=name),
                         flood_sleep_threshold=0), timeout=25)

    def _base(self):
        return self.get("original", "") or ""

    def _target(self):
        base = self._base()
        return (base[:56] + " " if base else "") + self._stamp()

    def _is_ours(self, current):
        base = self._base()
        return (current == base or current == self.get("last", base)
                or bool(re.fullmatch(
                    re.escape(base[:56] + " " if base else "") + r"\[\d{2}:\d{2}\]",
                    current)))

    async def client_ready(self):
        self._start()

    def _start(self):
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def on_unload(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def _flood(self, e):
        self._blocked = asyncio.get_running_loop().time() + e.seconds + 1
        self.set("error", "Telegram FloodWait: {} сек.".format(e.seconds))

    async def _tick(self):
        if not self.get("enabled", False):
            return
        if asyncio.get_running_loop().time() < self._blocked:
            return
        target = self._target()
        if self.get("last", None) == target:
            return
        current = await self._profile()
        if not self._is_ours(current):
            self.set("enabled", False)
            self.set("error", "Фамилия изменена вручную. Часы приостановлены.")
            return
        if current != target:
            await self._write(target)
        self.set("last", target)
        self.set("last_success", datetime.now(timezone.utc).isoformat())
        self.set("error", "")

    async def _loop(self):
        while True:
            try:
                async with self._lock:
                    await self._tick()
            except asyncio.CancelledError:
                raise
            except errors.FloodWaitError as e:
                self._flood(e)
            except Exception as e:
                self.set("error", "{}: {}".format(type(e).__name__, str(e)[:150]))
            # Check frequently, but write only once for each new minute.
            await asyncio.sleep(3)

    @loader.owner
    async def clockcmd(self, message):
        """on/off/status — включить/выключить/диагностика."""
        action = (utils.get_args_raw(message) or "status").strip().lower()
        self._start()
        try:
            async with self._lock:
                if action == "on":
                    if not self.get("enabled", False):
                        current = await self._profile()
                        if not self._is_ours(current):
                            current = re.sub(r"(?:^|\s)\[\d{2}:\d{2}\]$", "", current).rstrip()
                            self.set("original", current)
                        self.set("last", None)
                        self.set("enabled", True)
                    await self._tick()
                    await utils.answer(message, "🕒 LiveClock {} включён. {}".format(
                        self.VERSION, html.escape(self.get("error", "") or self.get("last", "") or "")))
                elif action == "off":
                    self.set("enabled", False)
                    current = await self._profile()
                    if self._is_ours(current) and current != self._base():
                        await self._write(self._base())
                    self.set("last", None)
                    self.set("error", "")
                    await utils.answer(message, "✅ Часы выключены.")
                elif action == "status":
                    current = await self._profile()
                    wait = max(0, int(self._blocked - asyncio.get_running_loop().time()))
                    await utils.answer(message, "🕒 <b>LiveClock {}</b>\n"
                        "Время: {}\nФамилия на сервере: <code>{}</code>\n"
                        "Режим: {}\nФоновая задача: {}\nПоследняя запись UTC: {}\n"
                        "Ограничение Telegram: {} сек.\nОшибка: {}".format(
                            self.VERSION, self._stamp(), html.escape(current),
                            "ON" if self.get("enabled", False) else "OFF",
                            "работает" if self._task and not self._task.done() else "остановлена",
                            html.escape(self.get("last_success", "ещё нет")),
                            wait, html.escape(self.get("error", "") or "нет")))
                else:
                    await utils.answer(message, "Используй .clock on / off / status")
        except errors.FloodWaitError as e:
            self._flood(e)
            await utils.answer(message, "⚠️ Telegram ограничил обновление на {} сек.".format(e.seconds))
        except Exception as e:
            self.set("error", "{}: {}".format(type(e).__name__, str(e)[:150]))
            await utils.answer(message, "❌ " + html.escape(self.get("error")))
