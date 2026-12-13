# meta developer: @hardst1ly
# requires: aiohttp
"""Host trusted Python projects from WebIDE without a web server."""
import asyncio
import hashlib
import html
import os
import re
import shlex
import signal
import sys
import time
from collections import deque
from pathlib import Path

from .. import loader, utils


@loader.tds
class PythonHostMod(loader.Module):
    """Запуск своих Python-проектов из WebIDE."""
    strings = {"name": "PythonHost"}
    VERSION = "1.0.0"
    RUNTIME = Path("/data/runtime/pythonhost")
    MAX_RUNNING = 5
    ENTRY_NAMES = ("main.py", "bot.py", "app.py", "run.py", "__main__.py")

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("projects_dir", "/data/runtime/webide/projects",
                               "Папка проектов WebIDE."),
            loader.ConfigValue("python", "/usr/bin/python3",
                               "Абсолютный путь к Python для отдельных venv."),
        )
        self._lock = asyncio.Lock()
        self._processes = {}
        self._readers = {}
        self._logs = {}
        self._started = {}
        self._entries = {}
        self._setup = None

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)

    async def on_unload(self):
        async with self._lock:
            for name in list(self._processes):
                await self._stop(name)
            if self._setup is not None:
                await self._terminate(self._setup)

    def _root(self):
        root = Path(str(self.config["projects_dir"])).expanduser()
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("Папка WebIDE не найдена. Создай проект в IDE или настрой projects_dir.")
        if os.geteuid() == 0:
            raise ValueError("Запуск PythonHost от root запрещён")
        return root.resolve()

    @staticmethod
    def _valid_name(name):
        if not name or len(name) > 150 or name in (".", "..") or "/" in name or "\\" in name or not name.isprintable():
            raise ValueError("Укажи имя папки проекта из .host list")
        return name

    def _project(self, name):
        root = self._root()
        p = root / self._valid_name(name)
        if p.is_symlink() or not p.is_dir() or p.resolve().parent != root:
            raise ValueError("Проект не найден: " + name)
        return p

    def _names(self):
        return sorted(p.name for p in self._root().iterdir()
                      if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
                      and p.name.isprintable() and len(p.name) <= 150)

    def _runtime(self, project):
        root = self.RUNTIME
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = hashlib.sha256(str(project.resolve()).encode("utf-8")).hexdigest()
        p = root / key
        for d in (root, p, p / "home"):
            d.mkdir(mode=0o700, exist_ok=True)
            if d.is_symlink() or not d.is_dir() or d.stat().st_uid != os.geteuid() or d.stat().st_mode & 0o077:
                raise ValueError("Небезопасные права каталога PythonHost: " + d.name)
        if (p / "venv").is_symlink():
            raise ValueError("venv не должен быть ссылкой")
        return p

    def _entry(self, project, requested=None):
        if requested:
            candidate = Path(requested)
            if candidate.is_absolute() or ".." in candidate.parts or candidate.suffix != ".py":
                raise ValueError("Точка входа: относительный путь к .py")
            path = project / candidate
            if not path.is_file() or project.resolve() not in path.resolve().parents:
                raise ValueError("Точка входа не найдена внутри проекта")
            return path.resolve()
        for name in self.ENTRY_NAMES:
            path = project / name
            if path.is_file() and project.resolve() in path.resolve().parents:
                return path.resolve()
        raise ValueError("Не найден main.py, bot.py, app.py или run.py. Укажи файл: .host start NAME src/main.py")

    @staticmethod
    def _env(runtime):
        env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR") if k in os.environ}
        env.update(HOME=str(runtime / "home"),
                   PATH=str(runtime / "venv/bin") + ":/usr/local/bin:/usr/bin:/bin",
                   VIRTUAL_ENV=str(runtime / "venv"),
                   PYTHONUNBUFFERED="1", PYTHONNOUSERSITE="1",
                   PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1")
        return env

    def _running(self, name):
        p = self._processes.get(name)
        return p is not None and p.returncode is None

    async def _collect(self, name, stream):
        log = self._logs.setdefault(name, deque(maxlen=128))
        while True:
            data = await stream.read(2048)
            if not data:
                return
            log.append(data)

    async def _terminate(self, proc):
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=8)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()

    async def _prepare_cmd(self, name, argv, project, runtime, timeout):
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(project), env=self._env(runtime), start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        self._setup = proc
        reader = asyncio.ensure_future(self._collect(name, proc.stdout))
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout)
            if proc.returncode != 0:
                raise ValueError("Подготовка окружения завершилась с кодом {}. .host logs {}".format(proc.returncode, shlex.quote(name)))
        except (asyncio.TimeoutError, asyncio.CancelledError):
            await self._terminate(proc)
            raise
        finally:
            self._setup = None
            try:
                await asyncio.wait_for(reader, timeout=2)
            except asyncio.TimeoutError:
                reader.cancel()

    async def _prepare(self, name, project, force=False):
        runtime = self._runtime(project)
        interpreter = Path(str(self.config["python"])).expanduser()
        if not interpreter.is_absolute() or not interpreter.is_file() or not os.access(str(interpreter), os.X_OK):
            raise ValueError("Python не найден. Настрой python в .config PythonHost")
        venv_python = runtime / "venv/bin/python"
        if not venv_python.is_file():
            await self._prepare_cmd(name, [str(interpreter), "-m", "venv", str(runtime / "venv")],
                                    project, runtime, 120)
        if not venv_python.is_file():
            raise ValueError("Не удалось создать venv. Установи python3-venv внутри контейнера.")
        req = project / "requirements.txt"
        stamp = runtime / "requirements.sha256"
        if req.exists():
            if not req.is_file() or req.is_symlink() or req.stat().st_size > 1024 * 1024:
                raise ValueError("requirements.txt должен быть обычным файлом до 1 МиБ")
            digest = hashlib.sha256(req.read_bytes()).hexdigest()
            previous = stamp.read_text(encoding="ascii").strip() if stamp.is_file() and not stamp.is_symlink() else ""
            if force or digest != previous:
                await self._prepare_cmd(name, [str(venv_python), "-m", "pip", "install",
                                                "--no-input", "-r", str(req)],
                                        project, runtime, 600)
                tmp = runtime / "requirements.new"
                if tmp.is_symlink() or stamp.is_symlink():
                    raise ValueError("Небезопасный файл состояния")
                tmp.write_text(digest, encoding="ascii")
                tmp.replace(stamp)
        return venv_python, runtime

    async def _start(self, name, requested=None):
        if self._running(name):
            raise ValueError("Уже работает. Используй .host restart")
        if sum(self._running(n) for n in self._processes) >= self.MAX_RUNNING:
            raise ValueError("Лимит: одновременно до 5 проектов")
        project = self._project(name)
        entry = self._entry(project, requested)
        old_reader = self._readers.pop(name, None)
        if old_reader and not old_reader.done():
            old_reader.cancel()
        self._logs[name] = deque(maxlen=128)
        python, runtime = await self._prepare(name, project)
        proc = await asyncio.create_subprocess_exec(
            str(python), "-u", str(entry), cwd=str(project), env=self._env(runtime),
            start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        self._processes[name] = proc
        self._entries[name] = str(entry.relative_to(project.resolve()))
        self._started[name] = time.monotonic()
        self._readers[name] = asyncio.ensure_future(self._collect(name, proc.stdout))
        await asyncio.sleep(1.5)
        if proc.returncode is not None:
            raise ValueError("Процесс завершился с кодом {}. .host logs {}".format(proc.returncode, shlex.quote(name)))

    async def _stop(self, name):
        p = self._processes.get(name)
        if p is not None:
            await self._terminate(p)
        task = self._readers.pop(name, None)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=2)
            except asyncio.TimeoutError:
                task.cancel()
        self._started.pop(name, None)

    def _status(self, name):
        p = self._processes.get(name)
        lines = ["🐍 <b>PythonHost · " + html.escape(name) + "</b>"]
        if self._running(name):
            lines.extend(["🟢 Процесс работает", "PID: " + str(p.pid),
                          "Аптайм: {} сек.".format(int(time.monotonic() - self._started[name])),
                          "Файл: <code>" + html.escape(self._entries[name]) + "</code>"])
        else:
            lines.append("⚫ Остановлен")
            if p is not None:
                lines.append("Код завершения: " + str(p.returncode))
        return "\n".join(lines)

    def _listing(self):
        names = self._names()
        return ("🐍 <b>PythonHost · Проекты WebIDE</b>\n\n" +
                ("\n".join(("🟢 " if self._running(n) else "⚫ ") +
                           "<code>" + html.escape(n) + "</code>" for n in names[:25])
                 if names else "Пока нет проектов. Создай папку в WebIDE.") +
                "\n\nЗапуск: <code>.host start ИМЯ</code>")

    @loader.owner
    async def hostcmd(self, message):
        """list | start NAME [FILE.py] | stop NAME | restart NAME [FILE.py] | logs NAME | status NAME | deps NAME."""
        if not message.out or message.sender_id != self._owner:
            return
        try:
            args = shlex.split(utils.get_args_raw(message) or "")
            action = args[0].lower() if args else "list"
            actions = ("start", "stop", "restart", "status", "logs", "deps")
            if len(args) == 1 and action not in actions + ("list", "help"):
                args = ["start", args[0]]
                action = "start"
            async with self._lock:
                if action == "list" and len(args) <= 1:
                    out = self._listing()
                elif action in actions and len(args) in ((2, 3) if action in ("start", "restart") else (2,)):
                    name = self._valid_name(args[1])
                    if action in ("start", "restart"):
                        self._project(name)
                        requested = args[2] if len(args) == 3 else self._entries.get(name)
                        if action == "restart":
                            await self._stop(name)
                        await utils.answer(message, "⏳ PythonHost: готовлю окружение и запускаю " + html.escape(name) + "…")
                        await self._start(name, requested)
                        out = self._status(name) + "\nIDE можно закрыть. Готовность приложения проверяй по логам."
                    elif action == "stop":
                        if name not in self._processes:
                            self._project(name)
                        await self._stop(name)
                        out = "🛑 PythonHost: " + html.escape(name) + " остановлен"
                    elif action == "status":
                        if name not in self._processes:
                            self._project(name)
                        out = self._status(name)
                    elif action == "logs":
                        if name not in self._logs:
                            self._project(name)
                        data = b"".join(self._logs.get(name, ())).decode("utf-8", "replace")
                        # Bound visible output; never send logs automatically to a group.
                        out = "📜 <b>" + html.escape(name) + " · логи</b>\n<pre>" + html.escape(data[-1600:] or "Лог пуст") + "</pre>"
                    else:
                        project = self._project(name)
                        if self._running(name):
                            raise ValueError("Сначала останови проект")
                        self._logs[name] = deque(maxlen=128)
                        await utils.answer(message, "📦 Устанавливаю зависимости из requirements.txt…")
                        await self._prepare(name, project, force=True)
                        out = "✅ Окружение подготовлено"
                else:
                    out = ("🐍 <b>PythonHost v1.0</b>\n\n"
                           "<code>.host list</code> — папки WebIDE\n"
                           "<code>.host NAME</code> — запустить\n"
                           "<code>.host start NAME [main.py]</code>\n"
                           "<code>.host stop NAME</code>\n"
                           "<code>.host restart NAME</code>\n"
                           "<code>.host status NAME</code>\n"
                           "<code>.host logs NAME</code>\n"
                           "<code>.host deps NAME</code>\n\n"
                           "Отдельные venv. requirements.txt устанавливается автоматически при изменении. "
                           "Запускай только свои доверенные проекты: процессы имеют права пользователя Hikka, это не песочница. "
                           "Логи видны участникам чата. Закрытие WebIDE не останавливает проекты. "
                           "При выгрузке PythonHost процессы останавливаются; автозапуска после рестарта Hikka пока нет.")
            await utils.answer(message, out)
        except Exception as exc:
            await utils.answer(message, "❌ PythonHost: " + html.escape(str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
