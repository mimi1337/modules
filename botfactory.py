# meta developer: @hardst1ly
# requires: aiohttp
import asyncio
import html
import io
import json
import os
import re
import signal
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import aiohttp
from .. import loader, utils

WORKER = "\"\"\"BotFactory worker. Run: python worker.py (from the bot project folder).\"\"\"\nimport asyncio\nimport json\nimport os\nimport re\nfrom pathlib import Path\n\nimport aiohttp\n\nROOT = Path(__file__).resolve().parent\n\n\ndef read(name):\n    return json.loads((ROOT / name).read_text(encoding=\"utf-8\"))\n\n\ndef status(**data):\n    p = ROOT / \".status.tmp\"\n    p.write_text(json.dumps(data), encoding=\"utf-8\")\n    p.replace(ROOT / \"status.json\")\n\n\nclass BotError(Exception):\n    def __init__(self, code):\n        self.code = code\n\n\nasync def run():\n    token = (ROOT / \"token\").read_text(encoding=\"utf-8\").strip()\n    cfg = read(\"bot.json\")\n    owner = int(cfg[\"owner\"])\n    count = 0\n    offset = None\n    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as session:\n        async def api(method, **data):\n            async with session.post(\"https://api.telegram.org/bot\" + token + \"/\" + method,\n                                    json=data, allow_redirects=False) as response:\n                obj = await response.json(content_type=None)\n                if not obj.get(\"ok\"):\n                    raise BotError(obj.get(\"error_code\", response.status))\n                return obj[\"result\"]\n\n        async def send(chat, text, buttons=None):\n            data = {\"chat_id\": chat, \"text\": text[:4000],\n                    \"link_preview_options\": {\"is_disabled\": True}}\n            if buttons:\n                data[\"reply_markup\"] = {\"inline_keyboard\": [\n                    [{\"text\": b[\"label\"], \"callback_data\": \"cmd:\" + b[\"target\"]}]\n                    for b in buttons[:10]]}\n            await api(\"sendMessage\", **data)\n\n        async def command(chat, cmd):\n            item = cfg[\"commands\"].get(cmd)\n            if item:\n                await send(chat, item[\"text\"], item.get(\"buttons\"))\n            elif cmd == \"/help\":\n                await send(chat, \"Команды:\\n\" + \"\\n\".join(sorted(cfg[\"commands\"])))\n            else:\n                await send(chat, \"Неизвестная команда. /help\")\n\n        me = await api(\"getMe\")\n        hook = await api(\"getWebhookInfo\")\n        if hook.get(\"url\"):\n            raise BotError(409)\n        first = True\n        while True:\n            try:\n                cfg = read(\"bot.json\")\n                args = {\"timeout\": 1 if first else 25,\n                        \"allowed_updates\": [\"message\", \"callback_query\"]}\n                if offset is not None:\n                    args[\"offset\"] = offset\n                updates = await api(\"getUpdates\", **args)\n                first = False\n                status(state=\"running\", username=me.get(\"username\"), processed=count)\n                for update in updates:\n                    offset = update[\"update_id\"] + 1\n                    try:\n                        m = update.get(\"message\") or {}\n                        cb = update.get(\"callback_query\")\n                        if cb:\n                            await api(\"answerCallbackQuery\", callback_query_id=cb[\"id\"])\n                            data = cb.get(\"data\", \"\")\n                            chat = (cb.get(\"message\") or {}).get(\"chat\", {}).get(\"id\")\n                            if chat and data.startswith(\"cmd:\"):\n                                await command(chat, data[4:])\n                        elif m:\n                            chat = m[\"chat\"][\"id\"]\n                            sender = (m.get(\"from\") or {}).get(\"id\")\n                            text = m.get(\"text\", \"\")\n                            head, _, tail = text.partition(\" \")\n                            cmd = head.split(\"@\", 1)[0].lower()\n                            if \"@\" in head and head.split(\"@\", 1)[1].lower() != me.get(\"username\", \"\").lower():\n                                continue\n                            if cfg[\"template\"] == \"feedback\" and cmd == \"/feedback\" and tail.strip():\n                                # Explicit submission, never silently forward ordinary messages.\n                                await send(owner, \"Обратная связь от пользователя {}:\\n{}\".format(sender, tail[:3000]))\n                                await send(chat, \"Сообщение отправлено владельцу.\")\n                            elif cfg[\"template\"] == \"files\" and cmd == \"/setfile\" and sender == owner and chat == owner:\n                                doc = (m.get(\"reply_to_message\") or {}).get(\"document\")\n                                if doc and (m.get(\"reply_to_message\") or {}).get(\"from\", {}).get(\"id\") == owner:\n                                    p = ROOT / \"shared-file.json\"\n                                    p.write_text(json.dumps({\"id\": doc[\"file_id\"]}), encoding=\"utf-8\")\n                                    await send(chat, \"Файл опубликован. Любой пользователь бота может скачать его через /file.\")\n                                else:\n                                    await send(chat, \"Ответь /setfile на свой документ в ЛС бота.\")\n                            elif cfg[\"template\"] == \"files\" and cmd == \"/file\":\n                                p = ROOT / \"shared-file.json\"\n                                if p.exists():\n                                    await api(\"sendDocument\", chat_id=chat, document=read(\"shared-file.json\")[\"id\"])\n                                else:\n                                    await send(chat, \"Файл ещё не опубликован.\")\n                            elif head.startswith(\"/\"):\n                                await command(chat, cmd)\n                        count += 1\n                    except BotError:\n                        pass\n                status(state=\"running\", username=me.get(\"username\"), processed=count)\n            except BotError as exc:\n                if exc.code in (401, 403, 409):\n                    raise\n                await asyncio.sleep(5)\n            except (aiohttp.ClientError, asyncio.TimeoutError):\n                await asyncio.sleep(5)\n\n\nif __name__ == \"__main__\":\n    os.umask(0o077)\n    try:\n        asyncio.run(run())\n    except BotError as exc:\n        status(state=\"error\", error=\"Telegram HTTP \" + str(exc.code))\n    except Exception as exc:\n        status(state=\"error\", error=type(exc).__name__)\n"

@loader.tds
class BotFactoryMod(loader.Module):
    """Конструктор личных Telegram-ботов, без веб-сервера."""
    strings = {"name": "BotFactory"}
    VERSION = "1.0.0"
    ROOT = Path("/data/runtime/botfactory")
    TEMPLATES = {
        "custom": ("Конструктор", {"/start": "Привет! Это мой бот."}),
        "feedback": ("Обратная связь", {"/start": "Напиши /feedback текст, чтобы отправить сообщение владельцу."}),
        "files": ("Файловый бот", {"/start": "Напиши /file для получения опубликованного файла."}),
        "group": ("Помощник группы", {"/start": "Привет! /rules — правила группы.", "/rules": "Уважайте участников группы."}),
    }

    def __init__(self):
        self._lock = asyncio.Lock()
        self._procs = {}
        self._started = {}

    def _root(self):
        self.ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.ROOT.is_symlink() or self.ROOT.stat().st_uid != os.geteuid() or self.ROOT.stat().st_mode & 0o077:
            raise ValueError("Каталог BotFactory должен принадлежать пользователю Hikka и иметь права 700")
        return self.ROOT

    def _name(self, name):
        name = name.lower()
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", name):
            raise ValueError("Имя: 1–32 символа, латиница, цифры, _ или -")
        return name

    def _dir(self, name):
        p = self._root() / self._name(name)
        if not p.is_dir() or p.is_symlink() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o077:
            raise ValueError("Бот не найден")
        return p

    def _write(self, p, text):
        fd, tmp = tempfile.mkstemp(dir=str(p.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(text)
            os.replace(tmp, str(p))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _cfg(self, name):
        return json.loads((self._dir(name) / "bot.json").read_text(encoding="utf-8"))

    def _save(self, name, cfg):
        self._write(self._dir(name) / "bot.json", json.dumps(cfg, ensure_ascii=False, indent=2))

    def _names(self):
        return sorted(p.name for p in self._root().iterdir()
                      if p.is_dir() and not p.is_symlink() and re.fullmatch(r"[a-z0-9_-]{1,32}", p.name)
                      and (p / "bot.json").is_file())

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)
        for name in self._names():
            try:
                if self._cfg(name).get("autostart") and (self._dir(name) / "token").is_file():
                    await self._start(name, wait=False)
            except Exception:
                pass

    async def on_unload(self):
        async with self._lock:
            for name in list(self._procs):
                await self._stop(name)

    def _running(self, name):
        p = self._procs.get(name)
        return p is not None and p.returncode is None

    def _create(self, name, kind):
        name = self._name(name)
        if kind not in self.TEMPLATES:
            raise ValueError("Шаблоны: custom, feedback, files, group")
        if len(self._names()) >= 10:
            raise ValueError("Максимум 10 ботов")
        p = self._root() / name
        if p.exists() or p.is_symlink():
            raise ValueError("Имя уже занято")
        p.mkdir(mode=0o700)
        commands = {k: {"text": v, "buttons": []} for k, v in self.TEMPLATES[kind][1].items()}
        self._save(name, {"owner": self._owner, "template": kind, "commands": commands, "autostart": False})
        self._write(p / "worker.py", WORKER)
        return name

    async def _validate_token(self, token):
        if not re.fullmatch(r"[0-9]{5,20}:[A-Za-z0-9_-]{25,100}", token):
            raise ValueError("Некорректный формат токена BotFather")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.post("https://api.telegram.org/bot" + token + "/getMe", allow_redirects=False) as response:
                obj = await response.json(content_type=None)
                if not obj.get("ok") or not obj.get("result", {}).get("is_bot"):
                    raise ValueError("Telegram отклонил токен")
                return obj["result"]

    async def _start(self, name, wait=True):
        if self._running(name):
            return "Уже запущен"
        p = self._dir(name)
        if not (p / "token").is_file():
            raise ValueError("Сначала привяжи токен в Избранном: .factory token " + name + " TOKEN")
        for other in self._names():
            if other != name and self._running(other) and self._cfg(other).get("bot_id") == self._cfg(name).get("bot_id"):
                raise ValueError("Этот токен уже используется другим ботом BotFactory")
        self._write(p / "worker.py", WORKER)
        old = p / "status.json"
        if old.exists():
            old.unlink()
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
        env["HOME"] = str(p)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(p / "worker.py"), cwd=str(p), env=env,
            start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        self._procs[name] = proc
        self._started[name] = time.monotonic()
        if wait:
            for _ in range(40):
                if old.exists():
                    state = self._state(name)
                    if state.get("state") == "running":
                        return "Запущен @" + str(state.get("username", ""))
                    if state.get("state") == "error":
                        await self._stop(name)
                        raise ValueError(str(state.get("error", "Ошибка запуска")))
                if proc.returncode is not None:
                    raise ValueError("Процесс завершился")
                await asyncio.sleep(.25)
        return "Процесс запущен, готовность ещё не подтверждена"

    async def _stop(self, name):
        p = self._procs.pop(name, None)
        if p and p.returncode is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(p.wait(), 5)
            except asyncio.TimeoutError:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await p.wait()
        self._started.pop(name, None)

    def _state(self, name):
        try:
            return json.loads((self._dir(name) / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _dashboard(self, name):
        cfg = self._cfg(name)
        st = self._state(name)
        running = self._running(name)
        state = ("🟢 Работает" if st.get("state") == "running" else "⏳ Запускается") if running else "⚫ Остановлен"
        return ("🤖 <b>BotFactory · " + html.escape(name) + "</b>\n" + state +
                "\n@" + html.escape(str(cfg.get("username") or "токен не привязан")) +
                "\nКоманд: " + str(len(cfg["commands"])) +
                "\nОбработано обновлений за запуск: " + str(st.get("processed", 0)) +
                "\nАвтозапуск: " + ("вкл" if cfg.get("autostart") else "выкл") +
                ("\nАптайм: {} сек.".format(int(time.monotonic() - self._started[name])) if running else "") +
                ("\nОшибка: " + html.escape(str(st["error"])) if st.get("error") else "") +
                "\n<code>.factory cmd " + html.escape(name) + " /hello Привет!</code>")

    def _buttons(self, name):
        return [[{"text": "▶ Запустить", "callback": self._panel, "args": (name, "start")},
                 {"text": "⏹ Стоп", "callback": self._panel, "args": (name, "stop")}],
                [{"text": "🔄 Перезапуск", "callback": self._panel, "args": (name, "restart")},
                 {"text": "📊 Обновить", "callback": self._panel, "args": (name, "status")}],
                [{"text": "📝 Команды", "callback": self._panel, "args": (name, "commands")},
                 {"text": "⚙ Автозапуск", "callback": self._panel, "args": (name, "auto")}]]
 
    async def _panel(self, call, name, action):
        if getattr(getattr(call, "from_user", None), "id", None) != self._owner:
            await call.answer("Только владелец", show_alert=True)
            return
        await call.answer("Выполняю…")
        async with self._lock:
            try:
                cfg = self._cfg(name)
                if action in ("stop", "restart"):
                    await self._stop(name)
                if action in ("start", "restart"):
                    await self._start(name)
                if action == "auto":
                    cfg["autostart"] = not cfg.get("autostart")
                    self._save(name, cfg)
                if action == "commands":
                    text = "<b>Команды " + html.escape(name) + "</b>\n" + "\n".join(html.escape(k) for k in sorted(cfg["commands"]))
                    text += "\n<code>.factory cmd " + html.escape(name) + " /hello Текст</code>"
                else:
                    text = self._dashboard(name)
            except Exception as exc:
                text = "❌ " + html.escape(str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
            await call.edit(text, reply_markup=self._buttons(name))

    async def _template(self, call, kind):
        if getattr(getattr(call, "from_user", None), "id", None) != self._owner:
            await call.answer("Только владелец", show_alert=True)
            return
        await call.answer()
        await call.edit("🤖 <b>" + html.escape(self.TEMPLATES[kind][0]) +
                        "</b>\nСоздай бота командой:\n<code>.factory create mybot " + kind +
                        "</code>\nЗатем привяжи токен BotFather в Избранном.", reply_markup=[])

    @staticmethod
    def _command(cmd):
        if not re.fullmatch(r"/[a-z0-9_]{1,32}", cmd):
            raise ValueError("Команда: /hello (латиница, цифры, _)")
        if cmd in ("/feedback", "/file", "/setfile", "/help"):
            raise ValueError("Эта команда зарезервирована")
        return cmd

    @loader.owner
    async def factorycmd(self, message):
        """create [NAME TYPE] | token NAME TOKEN | list | open NAME | cmd NAME /command TEXT | button NAME /command LABEL | /target."""
        if not message.out or message.sender_id != self._owner:
            return
        raw = (utils.get_args_raw(message) or "").strip()
        a = raw.split(maxsplit=3)
        action = a[0].lower() if a else "help"
        try:
            async with self._lock:
                if action == "create" and len(a) == 1:
                    rows = [[{"text": label, "callback": self._template, "args": (kind,)}]
                            for kind, (label, _) in self.TEMPLATES.items()]
                    await self.inline.form(text="🤖 <b>BotFactory</b>\nВыбери шаблон:", message=message,
                                           reply_markup=rows, force_me=True, ttl=600)
                    return
                if action == "create" and len(a) in (2, 3):
                    name = self._create(a[1], a[2].lower() if len(a) == 3 else "custom")
                    out = "✅ Бот создан: <code>" + name + "</code>\nПолучи токен у @BotFather, затем в Избранном:\n<code>.factory token " + name + " TOKEN</code>"
                elif action == "token":
                    if message.chat_id != self._owner:
                        raise ValueError("Токен вводи только в Избранном. Если уже отправил в группу, отзови его через BotFather.")
                    if len(a) != 3:
                        raise ValueError(".factory token NAME TOKEN")
                    name = self._name(a[1])
                    token = a[2]
                    # Remove credential-bearing command before doing network work.
                    await message.delete()
                    try:
                        cfg = self._cfg(name)
                        if self._running(name):
                            raise ValueError("Сначала останови бота")
                        me = await self._validate_token(token)
                        for other in self._names():
                            if other != name and self._cfg(other).get("bot_id") == me["id"]:
                                raise ValueError("Этот бот уже привязан к другому проекту")
                        self._write(self._dir(name) / "token", token)
                        cfg.update(bot_id=me["id"], username=me.get("username", ""))
                        self._save(name, cfg)
                        result = "✅ Токен привязан. .factory open " + name
                    except Exception as exc:
                        result = "❌ " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                    await self._client.send_message(message.chat_id, result, parse_mode=None)
                    return
                elif action == "list" and len(a) == 1:
                    out = "🤖 <b>BotFactory</b>\n" + ("\n".join(("🟢 " if self._running(n) else "⚫ ") + n for n in self._names()) or "Нет ботов")
                elif action == "open" and len(a) == 2:
                    name = self._name(a[1])
                    await self.inline.form(text=self._dashboard(name), message=message,
                                           reply_markup=self._buttons(name), force_me=True, ttl=600)
                    return
                elif action in ("start", "stop", "restart", "status") and len(a) == 2:
                    name = self._name(a[1])
                    self._dir(name)
                    if action in ("stop", "restart"):
                        await self._stop(name)
                    if action in ("start", "restart"):
                        await self._start(name)
                    out = self._dashboard(name)
                elif action == "cmd" and len(a) == 4:
                    name, cmd = self._name(a[1]), self._command(a[2].lower())
                    cfg = self._cfg(name)
                    if len(a[3]) > 3000 or (cmd not in cfg["commands"] and len(cfg["commands"]) >= 50):
                        raise ValueError("Лимит: 50 команд, 3000 символов в ответе")
                    item = cfg["commands"].get(cmd, {})
                    cfg["commands"][cmd] = {"text": a[3], "buttons": item.get("buttons", [])}
                    self._save(name, cfg)
                    out = "✅ Команда " + html.escape(cmd) + " сохранена"
                elif action == "delcmd" and len(a) == 3:
                    name = self._name(a[1])
                    cfg = self._cfg(name)
                    cmd = a[2].lower()
                    cfg["commands"].pop(cmd, None)
                    for item in cfg["commands"].values():
                        item["buttons"] = [b for b in item.get("buttons", []) if b["target"] != cmd]
                    self._save(name, cfg)
                    out = "✅ Команда удалена"
                elif action == "button" and len(a) == 4:
                    name, cmd = self._name(a[1]), a[2].lower()
                    cfg = self._cfg(name)
                    label, sep, target = a[3].partition("|")
                    label, target = label.strip(), target.strip().lower()
                    if not sep or not label or len(label) > 40 or cmd not in cfg["commands"] or target not in cfg["commands"]:
                        raise ValueError(".factory button NAME /start Название | /hello (обе команды должны существовать)")
                    buttons = cfg["commands"][cmd].setdefault("buttons", [])
                    if len(buttons) >= 10:
                        raise ValueError("Максимум 10 кнопок")
                    buttons.append({"label": label, "target": target})
                    self._save(name, cfg)
                    out = "✅ Кнопка добавлена"
                elif action == "clearbuttons" and len(a) == 3:
                    name = self._name(a[1])
                    cfg = self._cfg(name)
                    if a[2] not in cfg["commands"]:
                        raise ValueError("Команда не найдена")
                    cfg["commands"][a[2]]["buttons"] = []
                    self._save(name, cfg)
                    out = "✅ Кнопки очищены"
                elif action == "export" and len(a) == 2:
                    name = self._name(a[1])
                    cfg = self._cfg(name)
                    # Never export credentials, runtime files or Telegram file IDs.
                    cfg.pop("bot_id", None)
                    cfg.pop("username", None)
                    cfg["autostart"] = False
                    data = io.BytesIO()
                    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as z:
                        z.writestr("worker.py", WORKER)
                        z.writestr("bot.json", json.dumps(cfg, ensure_ascii=False, indent=2))
                        z.writestr("requirements.txt", "aiohttp\n")
                        z.writestr("README.txt", "Create a local token file with your own BotFather token, chmod 600 token, install requirements and run python worker.py. Set owner in bot.json to your Telegram user ID. Never share token.")
                    data.seek(0)
                    data.name = name + ".zip"
                    r = getattr(message, "reply_to", None)
                    topic = (getattr(r, "reply_to_top_id", None) or getattr(r, "reply_to_msg_id", None)) if getattr(r, "forum_topic", False) else None
                    await self._client.send_file(message.chat_id, data, force_document=True, reply_to=topic)
                    out = "✅ Исходники отправлены без токена"
                else:
                    out = ("🤖 <b>BotFactory v1.0</b>\n"
                           "<code>.factory create</code> — шаблоны\n"
                           "<code>.factory create NAME custom</code> — создать\n"
                           "<code>.factory token NAME TOKEN</code> — только в Избранном\n"
                           "<code>.factory list</code> · <code>.factory open NAME</code>\n"
                           "<code>.factory start NAME</code> · <code>.factory stop NAME</code>\n"
                           "<code>.factory cmd NAME /hello Привет!</code>\n"
                           "<code>.factory button NAME /start Привет | /hello</code>\n"
                           "<code>.factory delcmd NAME /hello</code>\n"
                           "<code>.factory clearbuttons NAME /start</code>\n"
                           "<code>.factory export NAME</code>\n\n"
                           "Шаблоны: custom, feedback, files, group. Боты отвечают пользователям публично; /feedback явно отправляет текст владельцу. "
                           "Не используй токен работающего в другом сервисе бота. Процессы не являются песочницами.")
            await utils.answer(message, out)
        except Exception as exc:
            await utils.answer(message, "❌ BotFactory: " + html.escape(str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
