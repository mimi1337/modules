# meta developer: @hardst1ly
# requires: psutil
"""MiMi BotHost: owner-only Python project hosting and local code-server."""
import asyncio
import html
import io
import json
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import psutil
from .. import loader, utils


@loader.tds
class MiMiBotHostMod(loader.Module):
    """Личный хостинг доверенных Python-проектов и VS Code Web."""
    strings = {"name": "BotHost"}
    VERSION = "1.2.0"
    LIMIT = 32 * 1024 * 1024
    LOG_LIMIT = 1024 * 1024
    NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}\Z")
    REPO = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?\Z")
    TOKEN = re.compile(r"\b\d{5,15}:[A-Za-z0-9_-]{25,}\b")

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("web_url", "", "HTTPS URL reverse proxy для VS Code. Пусто = SSH-туннель."),
            loader.ConfigValue("docker_bind", False, "Для Docker с портом 127.0.0.1:8765:8765. Не публикуй IDE напрямую в интернет.", validator=loader.validators.Boolean()),
            loader.ConfigValue("web_port", 8765, "Локальный порт code-server.",
                               validator=loader.validators.Integer(minimum=1024, maximum=65535)),
            loader.ConfigValue("max_projects", 20, "Максимум проектов.",
                               validator=loader.validators.Integer(minimum=1, maximum=100)),
        )
        self._lock = asyncio.Lock()
        self._runs = {}
        self._web = None
        self._web_port = None
        self._web_bind = None
        self._task = None

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)
        self.root = Path.home() / ".local" / "share" / "mimi-bothost" / str(self._owner)
        self.projects = self.root / "projects"
        self.runtime = self.root / "runtime"
        for p in (self.root, self.projects, self.runtime):
            p.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._task = asyncio.create_task(self._monitor())

    @staticmethod
    def _esc(x):
        return html.escape(str(x))

    @staticmethod
    def _unprivileged():
        if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() == 0:
            raise ValueError("Нужен Linux и непривилегированный пользователь Hikka. Запуск кода от root запрещён.")

    def _db_projects(self):
        return self.get("projects_v1", {}) or {}

    def _set_project(self, name, data):
        db = self._db_projects()
        db[name] = data
        self.set("projects_v1", db)

    def _name(self, name):
        if not self.NAME.fullmatch(name or ""):
            raise ValueError("Имя: 1–40 символов, латиница, цифры, - и _")
        return name

    def _path(self, name):
        p = self.projects / self._name(name)
        if p.is_symlink() or p.resolve().parent != self.projects.resolve():
            raise ValueError("Недопустимый путь проекта")
        return p

    def _project(self, name):
        path = self._path(name)
        data = self._db_projects().get(name)
        if data is None or not path.is_dir():
            raise ValueError("Проект не найден. .bot list")
        return path, data

    def _new(self, name):
        path = self._path(name)
        if path.exists() or name in self._db_projects():
            raise ValueError("Имя уже занято")
        if len(self._db_projects()) >= int(self.config["max_projects"]):
            raise ValueError("Достигнут лимит проектов в .config")
        return path

    def _run_dir(self, name):
        p = self.runtime / self._name(name)
        if p.is_symlink() or p.resolve().parent != self.runtime.resolve():
            raise ValueError("Недопустимый путь runtime")
        p.mkdir(mode=0o700, exist_ok=True)
        return p

    def _env(self):
        env = {k: v for k, v in os.environ.items()
               if k in ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")}
        env.update({"PYTHONUNBUFFERED": "1", "PYTHONNOUSERSITE": "1"})
        return env

    async def _terminate(self, proc):
        if proc is None:
            return
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 8)
            except asyncio.TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.wait()

    async def _exec(self, args, cwd, timeout=300):
        self._unprivileged()
        with tempfile.TemporaryFile() as output:
            proc = await asyncio.create_subprocess_exec(
                *args, cwd=str(cwd), env=self._env(), stdin=asyncio.subprocess.DEVNULL,
                stdout=output, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
            try:
                await asyncio.wait_for(proc.wait(), timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                await self._terminate(proc)
                raise
            if proc.returncode:
                output.seek(max(0, output.seek(0, 2) - 1200))
                detail = self.TOKEN.sub("[TOKEN]", output.read().decode("utf-8", "replace"))
                raise ValueError("Команда завершилась с кодом {}:\n{}".format(proc.returncode, detail))

    def _unzip(self, raw, target):
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            items = z.infolist()
            if len(items) > 3000 or sum(i.file_size for i in items) > 128 * 1024 * 1024:
                raise ValueError("ZIP слишком большой после распаковки")
            seen = set()
            for item in items:
                name = item.filename.replace("\\", "/")
                parts = name.rstrip("/").split("/")
                if (not parts or any(x in ("", ".", "..") or ":" in x for x in parts)
                        or name.startswith("/") or stat.S_ISLNK(item.external_attr >> 16)
                        or item.flag_bits & 1):
                    raise ValueError("Небезопасная запись ZIP")
                path = target.joinpath(*parts)
                if path in seen:
                    raise ValueError("Повторяющийся путь ZIP")
                seen.add(path)
                if item.is_dir():
                    path.mkdir(parents=True, exist_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(item) as inp, path.open("xb") as out:
                        shutil.copyfileobj(inp, out, 65536)
        children = list(target.iterdir())
        if len(children) == 1 and children[0].is_dir():
            wrapper = children[0]
            for child in wrapper.iterdir():
                if child.name == wrapper.name:
                    raise ValueError("Вложенная папка с конфликтующим именем")
                child.rename(target / child.name)
            wrapper.rmdir()

    def _entry(self, path, data):
        raw = data.get("entry", "main.py")
        relative = Path(raw)
        if relative.is_absolute() or ".." in relative.parts or relative.suffix != ".py":
            raise ValueError("Точка входа должна быть Python-файлом внутри проекта")
        entry = (path / relative).resolve()
        if path.resolve() not in entry.parents or not entry.is_file():
            raise ValueError("Файл запуска не найден. .bot entry NAME main.py")
        return entry

    def _pick_entry(self, path):
        for name in ("main.py", "bot.py", "app.py", "run.py"):
            if (path / name).is_file():
                return name
        return "main.py"

    async def _import(self, message, name, repo=None, blank=False):
        self._unprivileged()
        target = self._new(name)
        tmp = Path(tempfile.mkdtemp(prefix=".import-", dir=str(self.projects)))
        try:
            if repo:
                if not self.REPO.fullmatch(repo):
                    raise ValueError("Поддерживаются HTTPS-ссылки на GitHub-репозитории")
                await self._exec(["git", "clone", "--depth", "1", "--", repo, str(tmp)], self.projects)
            elif blank:
                (tmp / "main.py").write_text(
                    'def main():\n    print("MiMi BotHost: edit main.py in VS Code")\n\n'
                    'if __name__ == "__main__":\n    main()\n', encoding="utf-8")
                (tmp / "requirements.txt").touch()
            else:
                reply = await message.get_reply_message()
                file = getattr(reply, "file", None)
                filename = (getattr(file, "name", "") or "").lower()
                if not filename.endswith((".zip", ".py")):
                    raise ValueError("Ответь .bot add NAME на ZIP или PY")
                if getattr(reply, "noforwards", False) or getattr(await reply.get_chat(), "noforwards", False):
                    raise ValueError("Исходный чат запрещает пересылку")
                if (getattr(file, "size", 0) or 0) > self.LIMIT:
                    raise ValueError("Файл больше 32 МиБ")
                raw = await reply.download_media(file=bytes)
                if not raw or len(raw) > self.LIMIT:
                    raise ValueError("Некорректный размер файла")
                if filename.endswith(".zip"):
                    await asyncio.get_running_loop().run_in_executor(None, self._unzip, raw, tmp)
                else:
                    (tmp / "main.py").write_bytes(raw)
            entry = self._pick_entry(tmp)
            tmp.rename(target)
            self._set_project(name, {"entry": entry, "repo": repo or "", "auto": False,
                                     "restart": False, "desired": False})
        finally:
            if tmp.exists():
                shutil.rmtree(str(tmp))
        return "✅ Проект <b>{}</b> создан.\n<code>.bot web {}</code> — IDE\n<code>.bot deps {}</code> — зависимости\n<code>.bot start {}</code> — запуск".format(name, name, name, name)

    async def _venv(self, name):
        path, _ = self._project(name)
        venv = self._run_dir(name) / "venv"
        python = venv / "bin" / "python"
        if not python.is_file():
            await self._exec([sys.executable, "-m", "venv", str(venv)], path)
        return python

    async def _deps(self, name):
        path, _ = self._project(name)
        if self._online(name):
            raise ValueError("Сначала останови бота")
        python = await self._venv(name)
        req = path / "requirements.txt"
        if req.exists():
            if req.resolve().parent != path.resolve() or not req.is_file():
                raise ValueError("Некорректный requirements.txt")
            await self._exec([str(python), "-m", "pip", "install", "-r", str(req)], path, 900)
        return "✅ Окружение готово: " + name

    def _online(self, name):
        item = self._runs.get(name)
        return bool(item and item["proc"].returncode is None)

    async def _drain(self, proc, log):
        # Keep a bounded local tail. Bot API tokens are redacted when displaying logs.
        with log.open("ab") as f:
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                f.write(chunk)
                f.flush()
                if f.tell() > self.LOG_LIMIT:
                    with log.open("rb") as old:
                        old.seek(-self.LOG_LIMIT // 2, 2)
                        tail = old.read()
                    f.seek(0)
                    f.truncate()
                    f.write(tail)
                    f.flush()

    async def _start(self, name):
        self._unprivileged()
        if self._online(name):
            return
        path, data = self._project(name)
        entry = self._entry(path, data)
        python = await self._venv(name)
        log = self._run_dir(name) / "bot.log"
        proc = await asyncio.create_subprocess_exec(
            str(python), "-u", str(entry), cwd=str(path), env=self._env(),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        old = self._runs.get(name)
        if old:
            old["drain"].cancel()
            await asyncio.gather(old["drain"], return_exceptions=True)
        self._runs[name] = {"proc": proc, "since": time.time(),
                            "drain": asyncio.create_task(self._drain(proc, log))}
        data["desired"] = True
        self._set_project(name, data)

    async def _stop(self, name, desired=True):
        _, data = self._project(name)
        if desired:
            data["desired"] = False
            self._set_project(name, data)
        item = self._runs.pop(name, None)
        if item:
            await self._terminate(item["proc"])
            item["drain"].cancel()
            await asyncio.gather(item["drain"], return_exceptions=True)

    async def _monitor(self):
        await asyncio.sleep(3)
        attempted = set()
        while True:
            try:
                async with self._lock:
                    for name, data in self._db_projects().items():
                        item = self._runs.get(name)
                        if name not in attempted:
                            attempted.add(name)
                            if data.get("auto") and not item:
                                try:
                                    await self._start(name)
                                except Exception:
                                    await self._client.send_message("me", "BotHost: автозапуск не удался: " + name)
                        elif item and item["proc"].returncode is not None and not item.get("reported"):
                            item["reported"] = True
                            try:
                                await self._client.send_message("me", "BotHost: {} завершён, код {}".format(name, item["proc"].returncode))
                            except Exception:
                                pass
                            item["retry"] = time.time() + 30
                        elif (item and item["proc"].returncode is not None and data.get("restart")
                              and data.get("desired") and time.time() >= item.get("retry", float("inf"))):
                            item["retry"] = time.time() + 60
                            try:
                                await self._start(name)
                            except Exception:
                                pass
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(5)

    async def _web_start(self, name=""):
        self._unprivileged()
        folder = self._project(name)[0] if name else self.projects
        url = str(self.config["web_url"]).strip()
        if url:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("web_url должен быть HTTPS URL без пароля и query")
        port = int(self.config["web_port"])
        bind = "0.0.0.0" if self.config["docker_bind"] else "127.0.0.1"
        if self._web and self._web.returncode is None and (self._web_port != port or self._web_bind != bind):
            raise ValueError("Порт изменён. Сначала .bot web stop, затем .bot web")
        binary = shutil.which("code-server")
        if not binary:
            raise ValueError("code-server не установлен в окружении Hikka. Установи его по https://coder.com/docs/code-server/install и проверь PATH.")
        webdir = self.root / "ide"
        webdir.mkdir(mode=0o700, exist_ok=True)
        config = webdir / "config.yaml"
        if not config.exists():
            fd = os.open(str(config), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write("bind-addr: 127.0.0.1:{}\nauth: password\npassword: {}\ncert: false\n".format(port, secrets.token_hex(24)))
        # Explicit bind/auth flags prevent accidental public or passwordless access.
        if self._web is None or self._web.returncode is not None:
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1)
            except (OSError, asyncio.TimeoutError):
                pass
            else:
                writer.close()
                await writer.wait_closed()
                raise ValueError("Локальный порт занят. Измени web_port в .config.")
            with (webdir / "web.log").open("wb") as log:
                self._web = await asyncio.create_subprocess_exec(
                    binary, "--config", str(config), "--bind-addr", bind + ":" + str(port),
                    "--auth", "password", "--user-data-dir", str(webdir / "data"),
                    "--extensions-dir", str(webdir / "extensions"), str(self.projects),
                    env=self._env(), cwd=str(self.projects), stdin=asyncio.subprocess.DEVNULL,
                    stdout=log, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
            self._web_port = port
            self._web_bind = bind
            ready = False
            for _ in range(30):
                if self._web.returncode is not None:
                    break
                try:
                    _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1)
                    writer.close()
                    await writer.wait_closed()
                    ready = True
                    break
                except (OSError, asyncio.TimeoutError):
                    await asyncio.sleep(0.5)
            if not ready:
                await self._terminate(self._web)
                self._web = None
                raise ValueError("code-server не запустился. Лог: " + str(webdir / "web.log"))
        base = url or "http://127.0.0.1:{}".format(port)
        link = base.rstrip("/") + "/?" + urlencode({"folder": str(folder)})
        return ('🧑‍💻 <b>MiMi BotHost · VS Code</b>\n<a href="{}">Открыть IDE</a>\n'
                '🔑 Пароль находится в локальном файле:\n<code>{}</code>\n'
                '{}\n<code>.bot web stop</code> — выключить IDE').format(
                    self._esc(link), self._esc(config),
                    "Доступ через настроенный HTTPS reverse proxy." if url else
                    "Сначала подключи SSH-туннель: ssh -L {0}:127.0.0.1:{0} USER@VPS".format(port))

    async def _export(self, name):
        path, _ = self._project(name)
        buf = io.BytesIO()
        total = 0
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for p in path.rglob("*"):
                rel = p.relative_to(path)
                if any(x.startswith(".") or x in ("venv", "__pycache__", "node_modules") for x in rel.parts):
                    continue
                if p.is_symlink() or not p.is_file() or p.suffix.lower() in (".session", ".key", ".pem", ".log"):
                    continue
                size = p.stat().st_size
                total += size
                if total > self.LIMIT:
                    raise ValueError("Экспорт больше 32 МиБ")
                z.write(str(p), str(rel))
        buf.seek(0)
        buf.name = name + ".zip"
        await self._client.send_file("me", buf, caption="Исходники " + name + ". Проверь код на встроенные секреты.", force_document=True)

    async def on_unload(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        for name in list(self._runs):
            try:
                await self._stop(name, desired=False)
            except Exception:
                pass
        await self._terminate(self._web)

    @loader.owner
    async def botcmd(self, message):
        """[web/create/add/git/deps/start/stop/restart/list/info/logs/entry/autostart/autorestart/update/export/delete]"""
        try:
            if not message.out or message.sender_id != self._owner:
                raise ValueError("Управление доступно только владельцу аккаунта")
            raw = (utils.get_args_raw(message) or "help").strip()
            action, _, rest = raw.partition(" ")
            action, rest = action.lower(), rest.strip()
            name, _, arg = rest.partition(" ")
            arg = arg.strip()
            async with self._lock:
                if action == "web":
                    if rest == "stop":
                        await self._terminate(self._web)
                        self._web = None
                        out = "✅ IDE остановлена"
                    else:
                        out = await self._web_start(rest)
                elif action in ("create", "add"):
                    out = await self._import(message, self._name(name), blank=action == "create")
                elif action == "git":
                    repo = name
                    if not self.REPO.fullmatch(repo):
                        raise ValueError("Используй .bot git https://github.com/owner/repo [NAME]")
                    default = repo.rstrip("/").rsplit("/", 1)[-1]
                    if default.endswith(".git"):
                        default = default[:-4]
                    out = await self._import(message, self._name(arg or default), repo=repo)
                elif action == "list":
                    rows = ["🖥 <b>MiMi BotHost</b>\n"]
                    for n in sorted(self._db_projects()):
                        rows.append(("🟢 " if self._online(n) else "⚫ ") + "<code>" + self._esc(n) + "</code>")
                    out = "\n".join(rows) + "\n\n<code>.bot info NAME</code> · <code>.bot web</code>"
                elif action in ("start", "stop", "restart", "deps", "info", "logs", "entry",
                                "autostart", "autorestart", "update", "export", "delete"):
                    path, data = self._project(name)
                    if action == "start":
                        await self._start(name)
                        out = "🟢 Запущен: " + name
                    elif action == "stop":
                        await self._stop(name)
                        out = "⚫ Остановлен: " + name
                    elif action == "restart":
                        await self._stop(name)
                        await self._start(name)
                        out = "✅ Перезапущен: " + name
                    elif action == "deps":
                        out = await self._deps(name)
                    elif action == "entry":
                        updated = dict(data, entry=arg)
                        self._entry(path, updated)
                        self._set_project(name, updated)
                        out = "✅ Файл запуска: " + self._esc(arg)
                    elif action in ("autostart", "autorestart"):
                        if arg not in ("on", "off"):
                            raise ValueError("Укажи on или off")
                        data["auto" if action == "autostart" else "restart"] = arg == "on"
                        self._set_project(name, data)
                        out = "✅ " + action + ": " + arg
                    elif action == "update":
                        if self._online(name) or not data.get("repo"):
                            raise ValueError("Останови GitHub-проект перед обновлением")
                        await self._exec(["git", "pull", "--ff-only"], path)
                        out = "✅ Обновлено. При необходимости: .bot deps " + name
                    elif action == "logs":
                        log = self._run_dir(name) / "bot.log"
                        if not log.exists():
                            raise ValueError("Логов пока нет")
                        with log.open("rb") as f:
                            f.seek(max(0, log.stat().st_size - 2500))
                            text = f.read().decode("utf-8", "replace")
                        out = "<b>Логи " + name + "</b>\n<pre>" + self._esc(self.TOKEN.sub("[TOKEN]", text)) + "</pre>"
                    elif action == "info":
                        item = self._runs.get(name)
                        out = "<b>📦 " + name + "</b>\nСтатус: " + ("online" if self._online(name) else "offline")
                        out += "\nВход: " + self._esc(data["entry"]) + "\nАвтозапуск: " + str(data.get("auto", False))
                        out += "\nАвтоперезапуск: " + str(data.get("restart", False))
                        if self._online(name):
                            try:
                                proc = psutil.Process(item["proc"].pid)
                                cpu1 = proc.cpu_times()
                                start = time.monotonic()
                                await asyncio.sleep(0.2)
                                cpu2 = proc.cpu_times()
                                cpu = 100 * ((cpu2.user + cpu2.system) - (cpu1.user + cpu1.system)) / max(0.01, time.monotonic() - start)
                                out += "\nPID: {}\nRAM: {:.1f} МиБ\nCPU: {:.1f}%\nUptime: {} сек.".format(
                                    proc.pid, proc.memory_info().rss / 1048576, cpu, int(time.time() - item["since"]))
                            except psutil.Error:
                                pass
                    elif action == "export":
                        await self._export(name)
                        out = "✅ Архив отправлен"
                    else:
                        if arg != "confirm":
                            out = "⚠️ Удаление проекта и окружения: <code>.bot delete {} confirm</code>".format(name)
                        else:
                            await self._stop(name)
                            shutil.rmtree(str(path))
                            shutil.rmtree(str(self._run_dir(name)))
                            db = self._db_projects()
                            db.pop(name, None)
                            self.set("projects_v1", db)
                            out = "✅ Проект удалён"
                else:
                    out = ("🖥 <b>MiMi BotHost v1.2</b>\n\n"
                           "<code>.bot web [NAME]</code> — VS Code\n"
                           "<code>.bot web stop</code> — закрыть IDE\n"
                           "<code>.bot create NAME</code> — новый проект\n"
                           "<code>.bot add NAME</code> — reply ZIP/PY\n"
                           "<code>.bot git URL [NAME]</code> — GitHub\n"
                           "<code>.bot deps NAME</code> — venv + зависимости\n"
                           "<code>.bot entry NAME bot.py</code> — файл запуска\n"
                           "<code>.bot start/stop/restart NAME</code>\n"
                           "<code>.bot list</code> · <code>.bot info NAME</code>\n"
                           "<code>.bot logs NAME</code> — логи\n"
                           "<code>.bot autostart NAME on/off</code>\n"
                           "<code>.bot autorestart NAME on/off</code>\n"
                           "<code>.bot update NAME</code> — Git pull\n"
                           "<code>.bot export NAME</code> — исходники\n"
                           "<code>.bot delete NAME</code> — удалить\n"
                           "<code>.config BotHost</code> — веб-настройки\n\n"
                           "<i>Только доверенный код. venv не является песочницей.</i>")
            if action in ("web", "logs") and not (action == "web" and rest == "stop") and message.chat_id != self._owner:
                await self._client.send_message("me", out, parse_mode="html", link_preview=False)
                await utils.answer(message, "✅ Результат отправлен в Избранное (приватные данные).")
            else:
                await utils.answer(message, out)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            await utils.answer(message, "❌ <b>BotHost:</b> " + self._esc(self.TOKEN.sub("[TOKEN]", reason)))
