# meta developer: @hardst1ly
"""LiveClock for Hikka — local time in your Telegram last name."""
import asyncio
from datetime import datetime, timedelta, timezone

from telethon import functions, errors
from .. import loader, utils


@loader.tds
class HardLiveClockMod(loader.Module):
    """Часы [ЧЧ:ММ] в фамилии Telegram."""
    strings = {"name": "LiveClock"}

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("utc_offset", 5, "Смещение UTC в часах. Казахстан: +5."),
        )
        self._task = None
        self._lock = asyncio.Lock()
        self._blocked = 0

    def _stamp(self):
        offset = float(self.config["utc_offset"])
        if not -12 <= offset <= 14:
            raise ValueError("UTC offset должен быть между -12 и 14.")
        local = datetime.now(timezone(timedelta(hours=offset)))
        return local.strftime("[%H:%M]")

    async def client_ready(self):
        self._task = asyncio.create_task(self._loop())

    async def on_unload(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _tick(self):
        if not self.get("enabled", False):
            return
        if asyncio.get_running_loop().time() < self._blocked:
            return
        current = (await self._client.get_me()).last_name or ""
        base = self.get("original", "")
        last = self.get("last", base)
        if current not in (base, last):
            self.set("enabled", False)
            self.set("error", "Фамилия изменена вручную. Часы остановлены.")
            return
        stamp = self._stamp()
        target = (base[:24] + " " if base else "") + stamp
        if current != target:
            await self._client(functions.account.UpdateProfileRequest(last_name=target))
        self.set("last", target)
        self.set("error", "")

    async def _loop(self):
        while True:
            try:
                async with self._lock:
                    await self._tick()
            except asyncio.CancelledError:
                raise
            except errors.FloodWaitError as e:
                self._blocked = asyncio.get_running_loop().time() + e.seconds + 5
                self.set("error", "Telegram FloodWait: {} сек.".format(e.seconds))
            except Exception as e:
                self.set("error", type(e).__name__)
            await asyncio.sleep(max(5, 60 - datetime.now().second))

    @loader.owner
    async def clockcmd(self, message):
        """on/off/status — включить часы, отключить или проверить."""
        action = (utils.get_args_raw(message) or "status").strip().lower()
        try:
            async with self._lock:
                if action == "on":
                    if not self.get("enabled", False):
                        self._stamp()
                        current = (await self._client.get_me()).last_name or ""
                        self.set("original", current)
                        self.set("last", current)
                        self.set("enabled", True)
                    try:
                        await self._tick()
                    except errors.FloodWaitError as e:
                        self._blocked = asyncio.get_running_loop().time() + e.seconds + 5
                        self.set("error", "FloodWait: {} сек.".format(e.seconds))
                        await utils.answer(message, "⚠️ Часы включены, Telegram ограничил обновление.")
                        return
                    await utils.answer(message, "🕒 LiveClock: " + self._stamp())
                elif action == "off":
                    self.set("enabled", False)
                    current = (await self._client.get_me()).last_name or ""
                    if current == self.get("last", None):
                        await self._client(functions.account.UpdateProfileRequest(
                            last_name=self.get("original", "")
                        ))
                    self.set("error", "")
                    await utils.answer(message, "✅ Часы выключены.")
                elif action == "status":
                    await utils.answer(message, "🕒 <b>LiveClock</b> {}\n{}{}".format(
                        self._stamp(), "Включён" if self.get("enabled", False) else "Выключен",
                        "\n⚠️ " + self.get("error", "") if self.get("error", "") else ""
                    ))
                else:
                    await utils.answer(message, "Используй .clock on / off / status")
        except errors.FloodWaitError as e:
            await utils.answer(message, "⚠️ FloodWait {} сек. Повтори позже.".format(e.seconds))
        except Exception as e:
            await utils.answer(message, "❌ LiveClock: " + type(e).__name__)
