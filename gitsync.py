# meta developer: @hardst1ly
# requires: aiohttp
"""GitSync: explicit Git operations for trusted WebIDE projects."""
import asyncio
import html
import json
import os
import re
import shlex
import shutil
import signal
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from .. import loader, utils


@loader.tds
class GitSyncMod(loader.Module):
    """GitHub + WebIDE: clone, commit, push, pull, branches."""
    strings = {"name": "GitSync"}
    VERSION = "1.1.0"
    ROOT = Path("/data/runtime/gitsync")
    LIMIT = 2 * 1024 * 1024
    REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}\Z")
    SECRET = re.compile(
        rb"gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{25,}|"
        rb"\b[0-9]{6,15}:[A-Za-z0-9_-]{30,}\b|"
        rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
        rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
        rb"\bsk-(?:proj-)?[A-Za-z0-9_-]{24,}|"
        rb"(?i:\b(?:api[_-]?key|access[_-]?token|bot[_-]?token|password|secret[_-]?key)\s*[:=]\s*[\"'][^\"'\r\n]{12,}[\"'])"
    )

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("projects_dir", "/data/runtime/webide/projects", "Папка проектов WebIDE."),
            loader.ConfigValue("author_name", "", "Имя автора Git. Если пусто, используется git config user.name проекта."),
            loader.ConfigValue("author_email", "", "Email автора Git, можно GitHub noreply."),
        )
        self._lock = asyncio.Lock()
        self._active = None

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)

    async def on_unload(self):
        if self._active:
            await self._terminate(self._active)

    def _root(self):
        p = self.ROOT
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.geteuid() == 0 or p.is_symlink() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o077:
            raise ValueError("GitSync требует непривилегированного пользователя и каталог 700")
        return p

    def _write(self, path, data, mode=0o600):
        fd, tmp = tempfile.mkstemp(dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
                os.fchmod(f.fileno(), mode)
            os.replace(tmp, str(path))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _token(self):
        p = self._root() / "token"
        if not p.exists() and not p.is_symlink():
            return ""
        if p.is_symlink() or not p.is_file() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o077:
            raise ValueError("Файл токена должен иметь права 600")
        return p.read_text(encoding="utf-8").strip()

    def _projects(self):
        p = Path(str(self.config["projects_dir"])).expanduser()
        if not p.is_absolute():
            raise ValueError("projects_dir должен быть абсолютным")
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        if p.is_symlink() or not p.is_dir():
            raise ValueError("Некорректный каталог проектов")
        return p.resolve()

    def _project(self, name):
        if not name or len(name) > 150 or not name.isprintable() or name.startswith(".") or "/" in name or "\\" in name:
            raise ValueError("Укажи имя папки проекта")
        p = self._projects() / name
        if p.is_symlink() or not p.is_dir():
            raise ValueError("Проект не найден: " + name)
        return p

    def _url(self, repo):
        if not self.REPO.fullmatch(repo) or repo.split("/")[1] in (".", ".."):
            raise ValueError("Формат owner/repo")
        return "https://github.com/" + repo + ".git"

    def _safe_url(self, value):
        p = urlsplit(value)
        if (p.scheme != "https" or p.netloc.lower() != "github.com" or p.query or p.fragment
                or not p.path.startswith("/") or p.path.count("/") != 2):
            raise ValueError("origin должен быть HTTPS-адресом GitHub без токена")
        repo = p.path[1:]
        if repo.endswith(".git"):
            repo = repo[:-4]
        return self._url(repo)

    def _env(self, network):
        root = self._root()
        ask = root / "askpass.sh"
        self._write(ask, '#!/bin/sh\ncase "$1" in\n*Username*) printf "%s\\n" "x-access-token";;\n*Password*) printf "%s\\n" "$GS_TOKEN";;\n*) exit 1;;\nesac\n', 0o700)
        env = {k: os.environ[k] for k in ("TZ", "SSL_CERT_FILE", "SSL_CERT_DIR") if k in os.environ}
        env.update(PATH="/usr/local/bin:/usr/bin:/bin", HOME=str(root),
                   LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                   GIT_TERMINAL_PROMPT="0", GIT_ASKPASS=str(ask), GIT_PAGER="cat",
                   GIT_LFS_SKIP_SMUDGE="1")
        env["GS_TOKEN"] = self._token() if network else ""
        return env

    async def _terminate(self, p):
        if p.returncode is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await p.wait()

    async def _read(self, stream, limit):
        data = bytearray()
        while True:
            block = await stream.read(16384)
            if not block:
                return bytes(data)
            data.extend(block)
            if len(data) > limit:
                raise ValueError("Вывод Git слишком большой; используй терминал WebIDE")

    async def _git(self, cwd, *args, network=False, check=True, limit=None, timeout=90):
        git = shutil.which("git")
        if not git:
            raise ValueError("Git не установлен")
        opts = ["-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
                "-c", "core.fsmonitor=false", "-c", "protocol.file.allow=never",
                "-c", "protocol.ext.allow=never", "-c", "http.followRedirects=false",
                "-c", "commit.gpgsign=false", "-c", "core.quotePath=false"]
        for key, conf in (("user.name", "author_name"), ("user.email", "author_email")):
            value = str(self.config[conf]).strip()
            if value:
                opts.extend(["-c", key + "=" + value])
        p = await asyncio.create_subprocess_exec(
            git, *opts, "--literal-pathspecs", *args, cwd=str(cwd), env=self._env(network),
            start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self._active = p
        tasks = [asyncio.ensure_future(self._read(p.stdout, limit or self.LIMIT)),
                 asyncio.ensure_future(self._read(p.stderr, 128 * 1024)),
                 asyncio.ensure_future(p.wait())]
        try:
            out, err, code = await asyncio.wait_for(asyncio.gather(*tasks), timeout)
        except BaseException:
            await self._terminate(p)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            self._active = None
        if code and check:
            error = self._redact(err.decode("utf-8", "replace"))[-700:].strip()
            raise ValueError("Git: " + (error or "код " + str(code)))
        return code, out

    def _redact(self, text):
        token = self._token()
        if token:
            text = text.replace(token, "[REDACTED]")
        text = re.sub(r"(https?://)[^/\s@]+@", r"\1[REDACTED]@", text)
        return self.SECRET.sub(b"[REDACTED]", text.encode("utf-8", "replace")).decode("utf-8", "replace")

    async def _txt(self, p, *args, **kwargs):
        _, b = await self._git(p, *args, **kwargs)
        return b.decode("utf-8", "replace").strip()

    async def _repo(self, name):
        p = self._project(name)
        if not (p / ".git").is_dir() or (p / ".git").is_symlink():
            raise ValueError("Это не Git-репозиторий. .gs init " + shlex.quote(name))
        top = await self._txt(p, "rev-parse", "--show-toplevel")
        if Path(top).resolve() != p.resolve():
            raise ValueError("Не совпадает корень Git")
        return p

    async def _branch(self, p):
        b = await self._txt(p, "symbolic-ref", "--short", "HEAD")
        if not b or b.startswith("-"):
            raise ValueError("Нужна обычная ветка, не detached HEAD")
        return b

    async def _origin(self, p):
        urls = []
        for args in (("remote", "get-url", "--all", "origin"),
                     ("remote", "get-url", "--push", "--all", "origin")):
            lines = (await self._txt(p, *args)).splitlines()
            if len(lines) != 1:
                raise ValueError("Поддерживается ровно один HTTPS origin")
            urls.append(self._safe_url(lines[0]))
        if urls[0] != urls[1]:
            raise ValueError("Fetch и push должны вести в один GitHub-репозиторий")
        return urls[0]

    @staticmethod
    def _blocked(path):
        parts = path.replace("\\", "/").lower().split("/")
        base = parts[-1]
        if any(x in (".git", ".venv", "venv", "node_modules", "__pycache__", ".cache", ".ssh", ".aws", ".gnupg") for x in parts):
            return True
        if any(x == ".env" or (x.startswith(".env.") and x not in (".env.example", ".env.sample", ".env.template")) for x in parts):
            return True
        return (base.endswith((".pem", ".key", ".p12", ".pfx", ".session", ".session-journal", ".sqlite", ".sqlite3", ".db", ".log"))
                or base in ("token", "tokens.json", "secrets.json", "credentials.json", "config.yaml",
                            "id_rsa", "id_ed25519", ".netrc", ".npmrc", ".pypirc", "service-account.json")
                or base.startswith(("secret-", "credentials-")))

    def _scan(self, data, path):
        if self.SECRET.search(data):
            raise ValueError("Возможный секрет: " + path + ". Удали секрет перед коммитом/push.")
        if b"\x00" in data:
            # Binary content cannot be reliably reviewed by a text-only guard.
            raise ValueError("Бинарный файл требует ручной проверки в WebIDE: " + path)

    @staticmethod
    def _paths(data):
        return [os.fsdecode(x) for x in data.split(b"\0") if x]

    async def _staged(self, p):
        _, raw = await self._git(p, "diff", "--cached", "--name-only", "-z",
                                 "--no-renames", "--diff-filter=ACMRT")
        names = self._paths(raw)
        if len(names) > 300:
            raise ValueError("Слишком много файлов для проверки. Сделай несколько коммитов.")
        for path in names:
            if self._blocked(path):
                raise ValueError("Запрещённый файл в индексе: " + path)
            _, data = await self._git(p, "show", ":" + path)
            self._scan(data, path)

    async def _commit(self, p, msg):
        if not msg or len(msg) > 250:
            raise ValueError("Сообщение коммита: 1–250 символов")
        self._scan(msg.encode("utf-8"), "commit message")
        # Verify identity before changing the index.
        for key in ("user.name", "user.email"):
            if not await self._txt(p, "config", "--get", key, check=False):
                raise ValueError("Укажи author_name и author_email в .config GitSync")
        await self._staged(p)
        _, raw = await self._git(p, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
        paths, skipped = [], []
        for row in self._paths(raw):
            if len(row) < 4:
                continue
            status, path = row[:2], row[3:]
            if status in ("DD", "AU", "UD", "UA", "DU", "AA", "UU"):
                raise ValueError("Сначала разреши конфликт в WebIDE")
            if self._blocked(path):
                skipped.append(path)
                continue
            paths.append(path)
        if len(paths) > 300:
            raise ValueError("Слишком много файлов; используй терминал WebIDE")
        # Check candidate files before staging to avoid placing obvious secrets in the index.
        for path in paths:
            f = p / path
            if f.is_symlink():
                raise ValueError("Символическая ссылка требует ручной проверки: " + path)
            if f.is_file():
                if p.resolve() not in f.resolve().parents or f.stat().st_size > self.LIMIT:
                    raise ValueError("Файл вне проекта или слишком большой: " + path)
                self._scan(f.read_bytes(), path)
        for i in range(0, len(paths), 50):
            await self._git(p, "add", "-A", "--", *paths[i:i+50])
        await self._staged(p)
        code, _ = await self._git(p, "diff", "--cached", "--quiet", check=False)
        if code == 0:
            return "Нет безопасных изменений для коммита" + ("\nПропущено файлов: " + str(len(skipped)) if skipped else "")
        if code != 1:
            raise ValueError("Не удалось проверить индекс")
        await self._git(p, "commit", "-m", msg, "--no-verify")
        sha = await self._txt(p, "rev-parse", "--short", "HEAD")
        return "✅ Коммит " + sha + ("\nПропущено файлов: " + str(len(skipped)) if skipped else "")

    async def _push(self, p):
        await self._origin(p)
        branch = await self._branch(p)
        # Refresh actual origin branches before inspecting unpublished commits.
        await self._git(p, "fetch", "--no-tags", "--prune", "origin",
                        "+refs/heads/*:refs/remotes/origin/*", network=True, timeout=180)
        revs = (await self._txt(p, "rev-list", "--max-count=101", "HEAD", "--not", "--remotes=origin")).splitlines()
        if len(revs) > 100:
            raise ValueError("Больше 100 неопубликованных коммитов: проверь историю вручную")
        seen = 0
        for rev in revs:
            self._scan((await self._txt(p, "show", "-s", "--format=%B", rev)).encode("utf-8"), "commit message")
            _, raw = await self._git(p, "diff-tree", "--root", "-m", "--no-commit-id",
                                     "--name-only", "--no-renames", "--diff-filter=ACMRT", "-r", "-z", rev)
            for path in set(self._paths(raw)):
                seen += 1
                if seen > 500:
                    raise ValueError("Слишком много файлов в истории; ручная проверка обязательна")
                if self._blocked(path):
                    raise ValueError("Небезопасный файл в неопубликованной истории: " + path)
                _, blob = await self._git(p, "show", rev + ":" + path)
                self._scan(blob, path)
        await self._git(p, "push", "--no-verify", "-u", "origin",
                        "HEAD:refs/heads/" + branch, network=True, timeout=180)
        return "✅ Push: " + branch + "\nПроверено новых коммитов: " + str(len(revs))

    async def _pull(self, p):
        await self._origin(p)
        branch = await self._branch(p)
        if await self._txt(p, "status", "--porcelain", "--untracked-files=no"):
            raise ValueError("Сначала сохрани изменения. Pull только с чистыми отслеживаемыми файлами.")
        await self._git(p, "fetch", "--no-tags", "origin", "refs/heads/" + branch, network=True, timeout=180)
        await self._git(p, "merge", "--ff-only", "FETCH_HEAD")
        return "✅ Pull: " + branch

    async def _api(self, method, endpoint, payload=None, token=None):
        token = self._token() if token is None else token
        if not token:
            raise ValueError("Сначала привяжи GitHub PAT в Избранном")
        headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as session:
            async with session.request(method, "https://api.github.com" + endpoint,
                                       json=payload, headers=headers, allow_redirects=False) as response:
                if response.status not in (200, 201):
                    raise ValueError("GitHub API HTTP " + str(response.status))
                return await response.json()

    async def _create(self, name, repo_name, private=True):
        p = self._project(name)
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repo_name) or repo_name in (".", ".."):
            raise ValueError("Некорректное имя репозитория")
        if not (p / ".git").exists():
            await self._git(p, "init", "-b", "main")
        await self._repo(name)
        if "origin" in (await self._txt(p, "remote")).splitlines():
            raise ValueError("origin уже существует")
        result = await self._api("POST", "/user/repos", {"name": repo_name, "private": private, "auto_init": False})
        url = self._url(result["full_name"])
        try:
            await self._git(p, "remote", "add", "origin", url)
        except Exception:
            raise ValueError("Репозиторий создан, но origin не добавлен: " + url)
        return "✅ Создан " + ("приватный" if private else "публичный") + " репозиторий: " + url + "\norigin подключён. Следом Commit и Push."

    async def _dashboard(self, name):
        p = self._project(name)
        prefix = "🐙 <b>GitSync · " + html.escape(name) + "</b>"
        if not (p / ".git").exists():
            return prefix + "\n📁 Локальный проект, Git ещё не настроен.\nСоздай репозиторий или инициализируй Git."
        p = await self._repo(name)
        branch = await self._branch(p)
        status = await self._txt(p, "status", "--short", "--branch")
        remotes = (await self._txt(p, "remote")).splitlines()
        return (prefix + "\n🌿 " + html.escape(branch)
                + "\n" + ("🔗 origin подключён" if "origin" in remotes else "⚪ origin не настроен")
                + "\n<pre>" + html.escape(self._redact(status)[:1800]) + "</pre>")

    def _cb(self, text, name, action, *extra):
        return {"text": text, "callback": self._panel, "args": (name, action, *extra)}

    def _buttons(self, name):
        p = self._project(name)
        back = self._cb("⬅ Проекты", name, "menu")
        if not (p / ".git").exists():
            return [[self._cb("➕ Создать репозиторий", name, "create_menu")],
                    [self._cb("📁 Git init", name, "init")], [back]]
        return [[self._cb("📤 Push", name, "push_confirm"), self._cb("📥 Pull", name, "pull")],
                [self._cb("📝 Commit", name, "commit_confirm"), self._cb("🔍 Diff stat", name, "diff")],
                [self._cb("🌿 Ветки", name, "branches"), self._cb("📜 История", name, "history")],
                [self._cb("➕ Создать репозиторий", name, "create_menu"), self._cb("💻 WebIDE", name, "ide")],
                [back, self._cb("🔄 Обновить", name, "status")]]

    def _menu(self, page=0):
        projects = sorted(p for p in self._projects().iterdir()
                          if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
                          and len(p.name) <= 150 and p.name.isprintable() and "\\" not in p.name)
        pages = max(1, (len(projects) + 7) // 8)
        page = max(0, min(page, pages - 1))
        rows = [[self._cb(("🐙 " if (p / ".git").is_dir() else "📁 ") + p.name[:45], p.name, "status")]
                for p in projects[page*8:(page+1)*8]]
        nav = []
        if page:
            nav.append(self._cb("◀", "", "menu", page-1))
        if page+1 < pages:
            nav.append(self._cb("▶", "", "menu", page+1))
        if nav:
            rows.append(nav)
        rows.append([self._cb("➕ Новый репозиторий", "", "new_help"),
                     self._cb("🔄 Обновить", "", "menu", page)])
        return ("🐙 <b>GitSync v1.1</b>\n" +
                ("🟢 PAT настроен" if self._token() else "⚪ PAT не настроен") +
                "\nПроекты WebIDE: {} · {}/{}\n".format(len(projects), page+1, pages) +
                ("Выбери проект." if projects else "Создай папку в IDE или используй .gs create NAME."), rows)

    async def _panel(self, call, name, action, *extra):
        if getattr(getattr(call, "from_user", None), "id", None) != self._owner:
            await call.answer("Только владелец", show_alert=True)
            return
        await call.answer()
        rows = [[self._cb("⬅ Проекты", "", "menu")]]
        try:
            async with self._lock:
                if action == "menu":
                    out, rows = self._menu(extra[0] if extra else 0)
                elif action == "new_help":
                    out = ("➕ <b>Новый репозиторий</b>\n"
                           "<code>.gs create myproject</code>\n"
                           "Создаст локальную папку (если её нет) и приватный репозиторий GitHub.\n"
                           "Для существующей папки просто выбери её в меню.")
                elif action == "create_menu":
                    p = self._project(name)
                    if (p / ".git").exists():
                        await self._repo(name)
                        if "origin" in (await self._txt(p, "remote")).splitlines():
                            raise ValueError("origin уже существует; новый репозиторий не нужен")
                    if not self.REPO.fullmatch("owner/" + name):
                        raise ValueError("Имя GitHub отличается от папки. Используй .gs create " + shlex.quote(name) + " repo-name")
                    out = ("➕ <b>Создать репозиторий: " + html.escape(name) + "</b>\n"
                           "Выбери видимость. Исходники не отправляются автоматически.")
                    rows = [[self._cb("🔒 Private", name, "create_confirm", True),
                             self._cb("🌐 Public", name, "create_confirm", False)],
                            [self._cb("⬅ Назад", name, "status")]]
                elif action == "create_confirm":
                    private = bool(extra[0])
                    out = "Создать " + ("приватный" if private else "публичный") + " репозиторий <b>" + html.escape(name) + "</b> в аккаунте подключённого PAT?"
                    rows = [[self._cb("✅ Создать", name, "create_do", private),
                             self._cb("Отмена", name, "status")]]
                elif action == "create_do":
                    out = html.escape(await self._create(name, name, bool(extra[0])))
                    rows = self._buttons(name)
                elif action == "init":
                    p = self._project(name)
                    if (p / ".git").exists() or (p / ".git").is_symlink():
                        raise ValueError("Git уже инициализирован")
                    await self._git(p, "init", "-b", "main")
                    out, rows = await self._dashboard(name), self._buttons(name)
                elif action == "status":
                    out, rows = await self._dashboard(name), self._buttons(name)
                else:
                    p = await self._repo(name)
                    rows = self._buttons(name)
                    if action in ("push_confirm", "commit_confirm"):
                        if action == "push_confirm":
                            origin = await self._origin(p)
                            out = "📤 Отправить коммиты в <code>" + html.escape(origin) + "</code>?"
                            target = "push"
                        else:
                            status = await self._txt(p, "status", "--short")
                            out = ("📝 Создать коммит с сообщением <code>Update</code>?\n"
                                   "<pre>" + html.escape(self._redact(status)[:1500] or "Нет изменений") + "</pre>"
                                   "\nСвой текст: <code>.gs commit " + html.escape(shlex.quote(name)) + " MESSAGE</code>")
                            target = "commit"
                        rows = [[self._cb("✅ Подтвердить", name, target),
                                 self._cb("Отмена", name, "status")]]
                    elif action == "push":
                        out = html.escape(await self._push(p))
                    elif action == "pull":
                        out = html.escape(await self._pull(p))
                    elif action == "commit":
                        out = html.escape(await self._commit(p, "Update"))
                    elif action == "ide":
                        out = "Открыть проект: <code>.ide open " + html.escape(name) + "</code>"
                    elif action == "diff":
                        out = "<pre>" + html.escape(self._redact(await self._txt(p, "diff", "--stat", "HEAD", check=False))[:1800] or "Нет изменений") + "</pre>"
                    elif action == "branches":
                        out = "<pre>" + html.escape(self._redact(await self._txt(p, "branch", "-a", "--no-color"))[:1800]) + "</pre>"
                    elif action == "history":
                        out = "<pre>" + html.escape(self._redact(await self._txt(p, "log", "-10", "--oneline", check=False))[:1800]) + "</pre>"
                    else:
                        out = await self._dashboard(name)
        except Exception as exc:
            try:
                error = self._redact(str(exc)) if isinstance(exc, ValueError) else type(exc).__name__
            except Exception:
                error = type(exc).__name__
            out = "❌ " + html.escape(error)
            try:
                if name:
                    rows = self._buttons(name)
            except Exception:
                pass
        await call.edit(out, reply_markup=rows)

    @loader.owner
    async def gscmd(self, message):
        """list | clone owner/repo | open NAME | commit NAME TEXT | push NAME | pull NAME | help."""
        if not message.out or message.sender_id != self._owner:
            return
        raw = (utils.get_args_raw(message) or "").strip()
        try:
            args = shlex.split(raw)
            action = args[0].lower() if args else "list"
            async with self._lock:
                if action == "token":
                    if message.chat_id != self._owner:
                        raise ValueError("Токен только в Избранном. Если уже отправил его в группу, отзови на GitHub.")
                    if len(args) != 2:
                        raise ValueError(".gs token TOKEN")
                    token = args[1]
                    await message.delete()
                    try:
                        if not re.fullmatch(r"(?:ghp_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{25,})", token):
                            raise ValueError("Нужен GitHub personal access token")
                        user = await self._api("GET", "/user", token=token)
                        self._write(self._root() / "token", token)
                        result = "✅ GitHub подключён: @" + str(user["login"])
                    except Exception as exc:
                        result = "❌ " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                    await self._client.send_message(message.chat_id, result, parse_mode=None)
                    return
                if action == "logout" and len(args) == 1:
                    path = self._root() / "token"
                    if path.exists() or path.is_symlink():
                        path.unlink()
                    out = "✅ Локальный PAT удалён. Для полного отзыва удали его на GitHub."
                elif (action == "list" and len(args) == 1) or not args:
                    out, rows = self._menu()
                    await self.inline.form(text=out, message=message, reply_markup=rows, force_me=True, ttl=600)
                    return
                elif action == "clone" and len(args) == 2:
                    url = self._url(args[1])
                    name = args[1].replace("/", "--")
                    root = self._projects()
                    dest = root / name
                    if dest.exists() or dest.is_symlink():
                        raise ValueError("Папка уже существует")
                    await utils.answer(message, "📥 Клонирую репозиторий…")
                    await self._git(root, "clone", "--no-recurse-submodules", "--", url, str(dest), network=True, timeout=240)
                    await self._origin(await self._repo(name))
                    out = "✅ Проект: <code>" + html.escape(name) + "</code>\n<code>.ide open " + html.escape(name) + "</code>"
                elif action == "init" and len(args) == 2:
                    p = self._project(args[1])
                    if (p / ".git").exists() or (p / ".git").is_symlink():
                        raise ValueError("Git уже инициализирован")
                    await self._git(p, "init", "-b", "main")
                    out = "✅ Git инициализирован"
                elif action == "create" and len(args) in (2, 3):
                    name = args[1]
                    repo = args[2] if len(args) == 3 else name
                    self._url("owner/" + repo)
                    if not self.REPO.fullmatch("owner/" + name) or name in (".", "..") or name.startswith("."):
                        raise ValueError("Имя папки: латиница, цифры, -, _, точка")
                    if not self._token():
                        raise ValueError("Сначала привяжи GitHub PAT")
                    dest = self._projects() / name
                    if not dest.exists() and not dest.is_symlink():
                        dest.mkdir(mode=0o700)
                    out = html.escape(await self._create(name, repo))
                    await self.inline.form(text=out, message=message, reply_markup=self._buttons(name), force_me=True, ttl=600)
                    return
                elif action == "remote" and len(args) == 3:
                    p = await self._repo(args[1])
                    if "origin" in (await self._txt(p, "remote")).splitlines():
                        raise ValueError("origin уже существует; меняй его вручную в WebIDE")
                    await self._git(p, "remote", "add", "origin", self._url(args[2]))
                    out = "✅ origin добавлен"
                elif action == "open" and len(args) == 2:
                    await self.inline.form(text=await self._dashboard(args[1]), message=message,
                                           reply_markup=self._buttons(args[1]), force_me=True, ttl=600)
                    return
                elif action == "commit" and len(args) >= 3:
                    await utils.answer(message, "🔍 Проверяю файлы и создаю коммит…")
                    out = html.escape(await self._commit(await self._repo(args[1]), " ".join(args[2:])))
                elif action in ("push", "pull") and len(args) == 2:
                    await utils.answer(message, "⏳ Git " + action + "…")
                    p = await self._repo(args[1])
                    out = html.escape(await (self._push(p) if action == "push" else self._pull(p)))
                elif action == "status" and len(args) == 2:
                    out = await self._dashboard(args[1])
                elif action in ("diff", "history", "branches") and len(args) == 2:
                    p = await self._repo(args[1])
                    if action == "diff":
                        if message.chat_id == self._owner:
                            _, b = await self._git(p, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "HEAD", check=False)
                        else:
                            _, b = await self._git(p, "diff", "--stat", "HEAD", check=False)
                    elif action == "history":
                        _, b = await self._git(p, "log", "-15", "--oneline", check=False)
                    else:
                        _, b = await self._git(p, "branch", "-a", "--no-color")
                    out = "<pre>" + html.escape(self._redact(b.decode("utf-8", "replace"))[:2800] or "Пусто") + "</pre>"
                    if action == "diff" and message.chat_id != self._owner:
                        out += "\nВ группе только статистика; полный diff — в Избранном или IDE."
                elif action in ("branch", "switch") and len(args) == 3:
                    p = await self._repo(args[1])
                    branch = args[2]
                    if branch.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_./-]{1,100}", branch):
                        raise ValueError("Некорректное имя ветки")
                    await self._git(p, "check-ref-format", "--branch", branch)
                    if await self._txt(p, "status", "--porcelain", "--untracked-files=no"):
                        raise ValueError("Сначала сохрани изменения")
                    await self._git(p, "switch", "-c", branch) if action == "branch" else await self._git(p, "switch", "--no-guess", branch)
                    out = "✅ Ветка: " + html.escape(branch)
                else:
                    out = ("🐙 <b>GitSync v1.1</b>\n"
                           "<code>.gs list</code> · <code>.gs open NAME</code>\n"
                           "<code>.gs clone owner/repo</code>\n"
                           "<code>.gs token TOKEN</code> — только Избранное\n"
                           "<code>.gs logout</code>\n"
                           "<code>.gs init NAME</code>\n"
                           "<code>.gs create NAME [REPO]</code> — приватный GitHub repo\n"
                           "<code>.gs remote NAME owner/repo</code>\n"
                           "<code>.gs commit NAME Update</code>\n"
                           "<code>.gs push NAME</code> · <code>.gs pull NAME</code>\n"
                           "<code>.gs status NAME</code> · <code>.gs diff NAME</code>\n"
                           "<code>.gs history NAME</code> · <code>.gs branches NAME</code>\n"
                           "<code>.gs branch NAME feature</code> · <code>.gs switch NAME main</code>\n"
                           "Автор: .config GitSync. Только доверенные проекты. Проверка секретов эвристическая, бинарные/крупные файлы требуют ручной проверки. Авто-push и force-push отключены.")
            await utils.answer(message, out, link_preview=False)
        except Exception as exc:
            try:
                error = self._redact(str(exc)) if isinstance(exc, ValueError) else type(exc).__name__
            except Exception:
                error = type(exc).__name__
            await utils.answer(message, "❌ GitSync: " + html.escape(error))
