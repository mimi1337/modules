# meta developer: @hardst1ly
# requires: aiohttp
import asyncio
import html
import json
import os
import re
import secrets
import shutil
import signal
import stat
import time
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, quote, parse_qs

import aiohttp
try:
    from herokutl.tl.types import MessageEntitySpoiler, MessageEntityTextUrl
except ImportError:
    try:
        from hikkatl.tl.types import MessageEntitySpoiler, MessageEntityTextUrl
    except ImportError:
        from telethon.tl.types import MessageEntitySpoiler, MessageEntityTextUrl
from .. import loader, utils


@loader.tds
class WebIDEMod(loader.Module):
    """Личный VS Code в браузере через code-server."""
    strings = {"name": "WebIDE"}
    VERSION = "1.3.0"

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("root", "/data/runtime/webide", "Постоянная папка IDE и проектов."),
            loader.ConfigValue("port", 8765, "Порт code-server.",
                               validator=loader.validators.Integer(minimum=1024, maximum=65535)),
            loader.ConfigValue("instabox_access", True, "Временная приватная ссылка Instabox через host helper (порт 8765).",
                               validator=loader.validators.Boolean()),
            loader.ConfigValue("public_url", "", "Свой HTTPS-адрес доверенного reverse proxy. Не вставляй секретные URL."),
            loader.ConfigValue("docker_bind", False, "Слушать интерфейсы контейнера. Только при защищённом прокси или публикации порта на localhost хоста.",
                               validator=loader.validators.Boolean()),
        )
        self._proc = None
        self._lock = asyncio.Lock()
        self._started = 0
        self._port = None
        self._token_url = None
        self._password = None

    async def client_ready(self):
        self._owner = (await self._client.get_me()).id

    async def on_unload(self):
        async with self._lock:
            try:
                await self._close()
            except Exception:
                pass

    def _root(self):
        root = Path(str(self.config["root"])).expanduser()
        if not root.is_absolute():
            raise ValueError("root должен быть абсолютным путём")
        if os.geteuid() == 0:
            raise ValueError("Не запускай IDE от root. Используй непривилегированного пользователя.")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink() or root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o077:
            raise ValueError("Папка IDE должна принадлежать текущему пользователю и иметь права 700")
        for name in ("projects", "user-data", "extensions", "home"):
            p = root / name
            p.mkdir(mode=0o700, exist_ok=True)
            if p.is_symlink() or not p.is_dir() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o077:
                raise ValueError("Небезопасная папка IDE: " + name)
        return root

    def _env(self, root):
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
        env["HOME"] = str(root / "home")
        env["XDG_CONFIG_HOME"] = str(root / "home" / ".config")
        env["XDG_DATA_HOME"] = str(root / "home" / ".local/share")
        return env

    def _config_path(self, root):
        p = root / "config.yaml"
        cfg = {}
        if p.exists() or p.is_symlink():
            if p.is_symlink() or not p.is_file() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o077:
                raise ValueError("config.yaml должен принадлежать владельцу IDE и иметь права 600")
            try:
                cfg = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(cfg, dict):
                    raise ValueError()
            except Exception:
                raise ValueError("Используй исходный JSON-совместимый config.yaml")
        # Generate a fresh secret for each actual code-server process.
        password = secrets.token_urlsafe(24)
        cfg.pop("hashed-password", None)
        cfg.update({"auth": "password", "password": password, "cert": False})
        fd, tmp = tempfile.mkstemp(prefix=".config-", dir=str(root))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(cfg, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, str(p))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return p, password

    def _running(self):
        return self._proc is not None and self._proc.returncode is None

    async def _health(self, port):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as session:
                async with session.get("http://127.0.0.1:{}/healthz".format(port), allow_redirects=False) as r:
                    return r.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def _access(self, command):
        socket_path = "/data/runtime/webide-access/control.sock"
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(socket_path), timeout=3)
        except (OSError, asyncio.TimeoutError):
            raise ValueError("Host helper недоступен. Запусти webide_host_helper.py на VPS")
        try:
            writer.write((command + "\n").encode("ascii"))
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=90)
            if not raw or len(raw) > 8192:
                raise ValueError("Некорректный ответ host helper")
            result = json.loads(raw)
            if not result.get("ok"):
                raise ValueError("Instabox: " + str(result.get("error") or "операция не удалась"))
            if command == "publish":
                url = str(result.get("url") or "")
                p = urlsplit(url)
                if (p.scheme != "https" or not p.hostname or not p.hostname.endswith(".instabox.tech")
                        or not p.hostname.startswith("8765-") or p.username or p.password
                        or p.fragment or p.port not in (None, 443)
                        or not parse_qs(p.query).get("_token")):
                    raise ValueError("Instabox не вернул проверенную приватную ссылку")
                return url
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _open_access(self):
        if not self.config["instabox_access"]:
            return
        if self._port != 8765:
            raise ValueError("Instabox helper настроен только на порт 8765")
        if not self._token_url:
            try:
                self._token_url = await self._access("publish")
            except Exception:
                await self._stop()
                raise

    async def _close(self):
        revoke = self.config["instabox_access"] or bool(self._token_url)
        self._token_url = None
        await self._stop()
        if revoke:
            try:
                await self._access("revoke")
            except Exception:
                raise ValueError("IDE остановлена, но отзыв ссылки не подтверждён. На VPS: instabox port unpublish hikka 8765")

    async def _start(self):
        if self._running():
            return
        executable = shutil.which("code-server")
        if not executable:
            raise ValueError("code-server не установлен. Инструкция: https://coder.com/docs/code-server/install")
        root = self._root()
        port = int(self.config["port"])
        # Do not adopt or kill a different service already listening on the port.
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 2)
        except (OSError, asyncio.TimeoutError):
            pass
        else:
            writer.close()
            await writer.wait_closed()
            raise ValueError("Порт уже занят. Останови старую IDE или выбери другой port.")
        if self.config["instabox_access"] and port != 8765:
            raise ValueError("Instabox helper настроен только на порт 8765")
        cfg, password = self._config_path(root)
        self._token_url = None
        self._password = None
        bind = "0.0.0.0" if self.config["docker_bind"] or self.config["instabox_access"] else "127.0.0.1"
        self._proc = await asyncio.create_subprocess_exec(
            executable, "--config", str(cfg), "--auth", "password",
            "--bind-addr", "{}:{}".format(bind, port),
            "--user-data-dir", str(root / "user-data"),
            "--extensions-dir", str(root / "extensions"),
            "--disable-telemetry", str(root / "projects"),
            env=self._env(root), cwd=str(root / "projects"),
            start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        self._port = port
        self._started = time.monotonic()
        try:
            for _ in range(30):
                if not self._running():
                    raise ValueError("code-server завершился. Проверь версию и зависимости.")
                if await self._health(port):
                    self._password = password
                    return
                await asyncio.sleep(1)
            raise ValueError("code-server не ответил на /healthz")
        except BaseException:
            await self._stop()
            raise

    async def _stop(self):
        self._password = None
        p = self._proc
        if p is None:
            return
        if p.returncode is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(p.wait(), 10)
            except asyncio.TimeoutError:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await p.wait()
        self._proc = None
        self._port = None

    def _url(self, folder=None):
        if self.config["instabox_access"]:
            if not self._token_url:
                raise ValueError("Приватная ссылка не создана")
            url = self._token_url
            if folder:
                url += "&folder=" + quote(str(folder), safe="")
            return url
        url = str(self.config["public_url"]).strip()
        if url:
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or parsed.query or parsed.fragment):
                raise ValueError("public_url: только обычный HTTPS-адрес без токенов")
            url = url.rstrip("/") + "/"
        else:
            url = "http://127.0.0.1:{}/".format(self._port or self.config["port"])
        if folder:
            url += "?folder=" + quote(str(folder), safe="")
        return url

    @staticmethod
    def _repo_name(value):
        value = value.strip()
        if "://" in value:
            p = urlsplit(value)
            if (p.scheme != "https" or p.netloc.lower() != "github.com"
                    or p.query or p.fragment):
                raise ValueError("Нужна ссылка https://github.com/owner/repo")
            value = p.path.strip("/")
        if value.endswith(".git"):
            value = value[:-4]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", value):
            raise ValueError("Формат: ссылка GitHub или owner/repo")
        owner, name = value.split("/")
        if name in (".", ".."):
            raise ValueError("Некорректное имя проекта")
        return owner, name

    async def _clone(self, repo):
        owner, name = self._repo_name(repo)
        repo = owner + "/" + name
        root = self._root()
        projects = root / "projects"
        dest = projects / name
        legacy = projects / (owner + "--" + name)
        if legacy.exists() or legacy.is_symlink():
            raise ValueError("Папка уже существует: " + legacy.name)
        if dest.exists() or dest.is_symlink():
            dest = legacy
            if dest.exists() or dest.is_symlink():
                raise ValueError("Папка уже существует: " + dest.name)
        git = shutil.which("git")
        if not git:
            raise ValueError("Git не установлен")
        env = self._env(root)
        env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": "/dev/null"})
        proc = await asyncio.create_subprocess_exec(
            git, "-c", "core.hooksPath=/dev/null", "-c", "protocol.file.allow=never",
            "clone", "--depth", "1", "--no-recurse-submodules",
            "https://github.com/" + repo + ".git", str(dest),
            env=env, start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.wait_for(proc.wait(), 180)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.wait()
            raise
        if proc.returncode:
            raise ValueError("Git clone завершился ошибкой. Поддерживаются публичные репозитории.")
        return dest

    @loader.owner
    async def idecmd(self, message):
        """start | open [project] | stop | clone <GitHub URL or owner/repo> | projects | status | help."""
        if not message.out:
            return
        args = (utils.get_args_raw(message) or "").strip().split()
        action = args[0].lower() if args else "help"
        try:
            async with self._lock:
                if action in ("start", "open") and len(args) <= 2:
                    root = self._root()
                    folder = root / "projects"
                    if len(args) == 2:
                        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,150}", args[1]) or args[1] in (".", ".."):
                            raise ValueError("Некорректное имя проекта")
                        folder = root / "projects" / args[1]
                        if not folder.is_dir() or folder.is_symlink():
                            raise ValueError("Проект не найден")
                    await self._start()
                    await self._open_access()
                    url = self._url(folder)
                    if not self._password:
                        raise ValueError("Пароль сессии недоступен. Выполни .ide stop и .ide start.")
                    label = "Открыть VS Code"
                    prefix = label + "\nПароль: "
                    text = prefix + self._password
                    # Telegram native spoiler entities, independent of Markdown dialect.
                    entities = [
                        MessageEntityTextUrl(offset=0, length=len(label), url=url),
                        MessageEntitySpoiler(offset=len(prefix), length=len(self._password)),
                    ]
                    return await message.edit(text, formatting_entities=entities, link_preview=False)
                elif action == "stop" and len(args) == 1:
                    revoke = self.config["instabox_access"] or bool(self._token_url)
                    await self._close()
                    out = "🛑 WebIDE остановлена" + ("\n🔒 Публикация порта отозвана" if revoke else "")
                elif action == "clone" and len(args) == 2:
                    await utils.answer(message, "📥 Клонирую проект…")
                    dest = await self._clone(args[1])
                    out = "✅ <code>projects/" + html.escape(dest.name) + "</code>"
                elif action == "projects" and len(args) == 1:
                    root = self._root()
                    names = sorted(p.name for p in (root / "projects").iterdir() if p.is_dir() and not p.is_symlink())
                    out = "📁 <b>Проекты</b>\n" + ("\n".join("<code>" + html.escape(n[:150]) + "</code>" for n in names[:30]) or "Пока пусто")
                elif action == "status" and len(args) == 1:
                    running = self._running()
                    out = "💻 <b>MiMi WebIDE</b>\n" + ("🟢 Работает\nPID: {}\nАптайм: {} сек.\nПорт: {}".format(self._proc.pid, int(time.monotonic() - self._started), self._port) if running else "⚫ Остановлена")
                    if running:
                        out += "\nHealth: " + ("OK" if await self._health(self._port) else "нет ответа")
                else:
                    out = ("💻 <b>MiMi WebIDE v1.3</b>\n\n"
                           "<code>.ide start</code> — запустить\n"
                           "<code>.ide open [проект]</code> — открыть\n"
                           "<code>.ide clone URL</code> — клонировать публичный GitHub-репозиторий\n"
                           "<code>.ide projects</code> — проекты\n"
                           "<code>.ide status</code> — состояние\n"
                           "<code>.ide stop</code> — остановить\n"
                           "<code>.config WebIDE</code> — настройки\n\n"
                           "Новый пароль при каждом запуске процесса; .ide open использует текущий. Пароль выводится спойлером. "
                           "IDE запускается отдельным процессом, но не является песочницей: её терминал имеет права пользователя Hikka. "
                           "Instabox: host helper выдаёт новую ссылку при запуске и отзывает её при .ide stop. Закрытие вкладки не останавливает IDE. Без helper нужен защищённый прокси или SSH forwarding.")
            await utils.answer(message, out, link_preview=False)
        except Exception as exc:
            await utils.answer(message, "❌ WebIDE: " + html.escape(str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
