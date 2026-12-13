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
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, urlencode
import aiohttp
from .. import loader, utils


@loader.tds
class CloudDesktopMod(loader.Module):
    """Personal XFCE desktop via noVNC. Only for a trusted owner."""
    strings = {"name": "CloudDesktop"}
    VERSION = "1.0.0"
    PORT = 8766
    VNC_PORT = 5966
    DISPLAY = ":66"
    ROOT = Path("/data/runtime/clouddesktop")
    INSTALL = "docker exec -u 0 hikka sh -c 'apt-get update && apt-get install -y --no-install-recommends xfce4 xfce4-terminal dbus-x11 tigervnc-standalone-server tigervnc-tools novnc websockify xauth x11-utils fonts-dejavu'"

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("geometry", "1280x720", "Desktop resolution, e.g. 1920x1080."),
            loader.ConfigValue("instabox_access", True, "Use separate CloudDesktop private port helper.",
                               validator=loader.validators.Boolean()),
        )
        self._lock = asyncio.Lock()
        self._processes = []
        self._monitor = None
        self._url = None
        self._password = None
        self._started = 0

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)

    def _root(self):
        if os.geteuid() == 0:
            raise ValueError("Не запускай CloudDesktop от root")
        for p in (self.ROOT, self.ROOT / "home", self.ROOT / "run"):
            p.mkdir(mode=0o700, parents=True, exist_ok=True)
            st = p.lstat()
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                raise ValueError("Небезопасная папка: " + p.name)
        return self.ROOT

    def _env(self, root):
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
        env.update(HOME=str(root / "home"), DISPLAY=self.DISPLAY,
                   XAUTHORITY=str(root / "run" / "Xauthority"),
                   XDG_RUNTIME_DIR=str(root / "run"), XDG_CONFIG_HOME=str(root / "home" / ".config"),
                   XDG_DATA_HOME=str(root / "home" / ".local/share"),
                   XDG_CACHE_HOME=str(root / "home" / ".cache"),
                   USER=os.environ.get("USER", "desktop"), LOGNAME=os.environ.get("USER", "desktop"),
                   SHELL="/bin/bash")
        return env

    def _deps(self):
        needed = ("Xtigervnc", "tigervncpasswd", "xfce4-session", "dbus-run-session", "websockify", "xauth", "xdpyinfo")
        missing = [n for n in needed if not shutil.which(n)]
        if not Path("/usr/share/novnc/vnc.html").is_file():
            missing.append("novnc")
        return missing

    async def _access(self, cmd):
        path = "/data/runtime/clouddesktop-access/control.sock"
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(path), 3)
        except (OSError, asyncio.TimeoutError):
            raise ValueError("CloudDesktop host helper недоступен. Запусти clouddesktop_host_helper.py на VPS.")
        try:
            writer.write((cmd + "\n").encode("ascii"))
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), 90)
            if not raw or len(raw) > 8192:
                raise ValueError("Некорректный ответ helper")
            data = json.loads(raw)
            if data.get("ok") is not True:
                raise ValueError("Instabox: " + str(data.get("error", "error")))
            if cmd == "publish":
                url = str(data.get("url", ""))
                u = urlsplit(url)
                if (u.scheme != "https" or not u.hostname or not u.hostname.endswith(".instabox.tech")
                        or not u.hostname.startswith("8766-") or u.username or u.password or u.fragment
                        or u.port not in (None, 443) or not parse_qs(u.query).get("_token")):
                    raise ValueError("Не подтверждена приватная ссылка")
                # Keep the provider token at the initial landing URL. A cookie-based
                # provider session must permit subsequent noVNC WebSocket requests.
                return url
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _port_open(self, port):
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1)
        except (OSError, asyncio.TimeoutError):
            return False
        w.close()
        await w.wait_closed()
        return True

    def _running(self):
        return len(self._processes) == 3 and all(p.returncode is None for p in self._processes)

    async def _run_short(self, args, env, data=None):
        p = await asyncio.create_subprocess_exec(*args, env=env,
                stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
        try:
            out, _ = await asyncio.wait_for(p.communicate(data), 5)
        except BaseException:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await p.wait()
            raise
        return p.returncode, out

    def _write_private(self, path, data):
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)

    async def _spawn(self, args, env, name):
        log = self.ROOT / "run" / (name + ".log")
        fd = os.open(str(log), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out:
            p = await asyncio.create_subprocess_exec(*args, env=env, cwd=env["HOME"],
                start_new_session=True, stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=out)
        self._processes.append(p)
        return p

    async def _health(self):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as s:
                async with s.get("http://127.0.0.1:8766/vnc.html", allow_redirects=False) as r:
                    return r.status == 200
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return False

    async def _stop(self, revoke=True):
        monitor = self._monitor
        self._monitor = None
        if monitor and monitor is not asyncio.current_task():
            monitor.cancel()
        processes, self._processes = self._processes, []
        for p in reversed(processes):
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        if processes:
            try:
                await asyncio.wait_for(asyncio.gather(*(p.wait() for p in processes)), 8)
            except asyncio.TimeoutError:
                pass
            for p in reversed(processes):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await asyncio.gather(*(p.wait() for p in processes), return_exceptions=True)
        self._url = self._password = None
        for filename in ("vnc.pass", "Xauthority"):
            try:
                (self.ROOT / "run" / filename).unlink()
            except FileNotFoundError:
                pass
        if revoke:
            await self._access("revoke")

    async def _watch(self):
        try:
            while True:
                await asyncio.sleep(3)
                async with self._lock:
                    if not self._running():
                        try:
                            await self._stop(bool(self._url) or self.config["instabox_access"])
                        except Exception:
                            pass
                        return
        except asyncio.CancelledError:
            return

    async def _start(self):
        if self._running():
            return
        if self._processes:
            await self._stop(bool(self._url))
        missing = self._deps()
        if missing:
            raise ValueError("Не установлено: " + ", ".join(missing) + "\nКоманда на хосте:\n" + self.INSTALL)
        root = self._root()
        geometry = str(self.config["geometry"])
        m = re.fullmatch(r"([0-9]{3,4})x([0-9]{3,4})", geometry)
        if not m or not 640 <= int(m[1]) <= 2560 or not 480 <= int(m[2]) <= 1440:
            raise ValueError("Разрешение от 640x480 до 2560x1440")
        if await self._port_open(self.PORT) or await self._port_open(self.VNC_PORT):
            raise ValueError("Порт уже занят. Другие процессы не останавливаю.")
        if Path("/tmp/.X66-lock").exists() or Path("/tmp/.X11-unix/X66").exists():
            raise ValueError("Display :66 занят; проверь старый VNC вручную")
        if self.config["instabox_access"] and not Path("/data/runtime/clouddesktop-access/control.sock").is_socket():
            raise ValueError("Сначала запусти CloudDesktop host helper")
        env = self._env(root)
        self._password = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") for _ in range(8))
        publish_attempted = False
        try:
            code, passwd = await self._run_short(["tigervncpasswd", "-f"], env, (self._password + "\n").encode())
            if code or len(passwd) != 8:
                raise ValueError("Не удалось создать VNC password")
            self._write_private(root / "run" / "vnc.pass", passwd)
            self._write_private(root / "run" / "Xauthority", b"")
            code, _ = await self._run_short(["xauth", "-f", env["XAUTHORITY"], "add", self.DISPLAY,
                                              "MIT-MAGIC-COOKIE-1", secrets.token_hex(16)], env)
            if code:
                raise ValueError("xauth error")
            vnc = await self._spawn(["Xtigervnc", self.DISPLAY, "-geometry", geometry, "-depth", "24",
                "-rfbport", str(self.VNC_PORT), "-localhost", "-SecurityTypes", "VncAuth",
                "-PasswordFile", str(root / "run" / "vnc.pass"), "-auth", env["XAUTHORITY"],
                "-nolisten", "tcp", "-AlwaysShared=0"], env, "vnc")
            for _ in range(25):
                if vnc.returncode is not None:
                    raise ValueError("TigerVNC завершился; .desktop logs")
                code, _ = await self._run_short(["xdpyinfo", "-display", self.DISPLAY], env)
                if code == 0 and await self._port_open(self.VNC_PORT):
                    break
                await asyncio.sleep(0.4)
            else:
                raise ValueError("TigerVNC не готов; .desktop logs")
            xfce = await self._spawn(["dbus-run-session", "--", "xfce4-session"], env, "xfce")
            # Raw RFB is never exposed. noVNC still requires the fresh VNC password.
            bind = "0.0.0.0" if self.config["instabox_access"] else "127.0.0.1"
            web = await self._spawn(["websockify", "--web=/usr/share/novnc",
                    bind + ":" + str(self.PORT), "127.0.0.1:" + str(self.VNC_PORT)], env, "novnc")
            for _ in range(25):
                if not self._running():
                    raise ValueError("XFCE/noVNC завершился; .desktop logs")
                if await self._health():
                    break
                await asyncio.sleep(0.5)
            else:
                raise ValueError("noVNC не ответил; .desktop logs")
            if self.config["instabox_access"]:
                publish_attempted = True
                self._url = await self._access("publish")
            self._started = time.monotonic()
            self._monitor = asyncio.ensure_future(self._watch())
        except BaseException:
            try:
                await self._stop(publish_attempted)
            except Exception:
                pass
            raise

    def _link(self):
        if not self._running() or not self._password:
            raise ValueError("Сначала .desktop start")
        if self._url:
            u = urlsplit(self._url)
            # preserve Instabox's private token on initial page request.
            link = u._replace(path="/vnc.html", query=u.query + "&autoconnect=1&resize=scale").geturl()
        else:
            link = "http://127.0.0.1:8766/vnc.html?autoconnect=1&resize=scale"
        return ("🖥 <b>CloudDesktop</b>\n<a href=\"" + html.escape(link, quote=True) + "\">Открыть рабочий стол</a>\n"
                "VNC-пароль: <code>" + html.escape(self._password) + "</code>\n"
                "Не пересылай ссылку и пароль. Доступ только для владельца.\n"
                "<code>.desktop stop</code> — выключить и отозвать ссылку." +
                ("\nЛокальный режим: нужен защищённый SSH-туннель." if not self._url else ""))

    async def on_unload(self):
        async with self._lock:
            try:
                await self._stop(bool(self._url))
            except Exception:
                pass

    @loader.owner
    async def desktopcmd(self, message):
        """start | open | stop | status | logs | help"""
        if not message.out or message.sender_id != self._owner:
            return
        action = (utils.get_args_raw(message) or "help").strip().lower()
        if action in ("start", "open", "logs") and message.chat_id != self._owner:
            await utils.answer(message, "🔒 Ссылка, пароль и логи доступны только в Избранном.")
            return
        try:
            async with self._lock:
                if action in ("start", "open"):
                    if action == "start":
                        await utils.answer(message, "🖥 Запускаю XFCE…")
                        await self._start()
                    out = self._link()
                elif action == "stop":
                    revoke = bool(self._url) or bool(self.config["instabox_access"])
                    try:
                        await self._stop(revoke)
                    except Exception:
                        raise ValueError("Desktop остановлен, отзыв ссылки не подтверждён. На хосте: instabox port unpublish hikka 8766")
                    out = "🛑 CloudDesktop остановлен" + ("\nПриватная публикация отозвана." if revoke else "")
                elif action == "status":
                    out = "🖥 <b>CloudDesktop v1.0</b>\n"
                    out += ("🟢 Работает\nАптайм: {} сек.\nРазрешение: {}\nnoVNC: {}".format(
                        int(time.monotonic()-self._started), html.escape(str(self.config["geometry"])),
                        "OK" if await self._health() else "нет ответа") if self._running() else "⚫ Остановлен")
                    missing = self._deps()
                    if missing:
                        out += "\nНе установлено: " + html.escape(", ".join(missing))
                elif action == "logs":
                    root = self._root()
                    lines = []
                    for n in ("vnc", "xfce", "novnc"):
                        p = root / "run" / (n + ".log")
                        if p.is_file() and not p.is_symlink():
                            with p.open("rb") as f:
                                f.seek(max(0, p.stat().st_size-1400))
                                data = f.read(1400).decode("utf-8", "replace")
                            if self._password:
                                data = data.replace(self._password, "[REDACTED]")
                            if self._url:
                                data = data.replace(self._url, "[REDACTED]")
                            lines.append(n + ":\n" + data[-800:])
                    out = "<pre>" + html.escape("\n\n".join(lines) or "Нет логов") + "</pre>"
                else:
                    out = ("🖥 <b>CloudDesktop v1.0</b>\n"
                           "<code>.desktop start</code> — запуск в Избранном\n"
                           "<code>.desktop open</code> — приватная ссылка в Избранном\n"
                           "<code>.desktop stop</code> — остановка\n"
                           "<code>.desktop status</code> — состояние\n"
                           "<code>.desktop logs</code> — диагностика в Избранном\n"
                           "<code>.config CloudDesktop</code> — разрешение и доступ\n\n"
                           "Только личный доверенный рабочий стол: не песочница, права пользователя Hikka. "
                           "Не запускай неизвестные программы. Не публикуй noVNC без защищённого HTTPS-прокси.")
            await utils.answer(message, out, link_preview=False)
        except Exception as exc:
            await utils.answer(message, "❌ CloudDesktop: " + html.escape(str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
