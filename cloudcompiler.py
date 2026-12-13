# meta developer: @hardst1ly
import asyncio
import hashlib
import html
import os
import re
import secrets
import shutil
import signal
import time
import zipfile
from collections import deque
from pathlib import Path

from .. import loader, utils


@loader.tds
class CloudCompilerMod(loader.Module):
    """Build trusted WebIDE projects from an inline panel."""
    strings = {"name": "CloudCompiler"}
    VERSION = "1.1.0"
    ROOT = Path("/data/runtime/cloudcompiler")
    LIMIT = 100 * 1024 * 1024
    TOOLS = ("gcc", "g++", "cmake", "make", "ninja", "cargo", "rustc", "go",
             "javac", "jar", "gradle", "x86_64-w64-mingw32-gcc", "x86_64-w64-mingw32-g++")

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("projects_dir", "/data/runtime/webide/projects", "WebIDE projects"),
            loader.ConfigValue("jobs", 4, "Parallel compiler jobs", validator=loader.validators.Integer(minimum=1, maximum=4)),
        )
        self._lock = asyncio.Lock()
        self._job = None
        self._proc = None
        self._task = None
        self._log = deque(maxlen=128)
        self._plans = {}
        self._clone_plans = {}
        self._artifacts = []
        self._result = "Нет сборок"
        self._closing = False

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)

    def _root(self):
        p = Path(str(self.config["projects_dir"])).expanduser()
        if os.geteuid() == 0 or not p.is_absolute() or not p.is_dir():
            raise ValueError("Нужна папка WebIDE и непривилегированный пользователь")
        return p.resolve()

    def _names(self):
        return sorted(p.name for p in self._root().iterdir() if p.is_dir() and not p.is_symlink()
                      and not p.name.startswith(".") and len(p.name) <= 150 and p.name.isprintable()
                      and "\\" not in p.name)

    def _project(self, name):
        if name not in self._names():
            raise ValueError("Проект не найден")
        return self._root() / name

    def _runtime(self):
        for p in (self.ROOT, self.ROOT / "home", self.ROOT / "cache", self.ROOT / "builds"):
            p.mkdir(mode=0o700, parents=True, exist_ok=True)
            if p.is_symlink() or not p.is_dir() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o077:
                raise ValueError("Небезопасная папка CloudCompiler")
        return self.ROOT

    def _env(self, out):
        r = self._runtime()
        env = {k: os.environ[k] for k in ("LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR") if k in os.environ}
        env.update(PATH=str(r / "home/.cargo/bin") + ":/usr/local/bin:/usr/bin:/bin",
                   HOME=str(r / "home"), XDG_CACHE_HOME=str(r / "cache"),
                   CARGO_HOME=str(r / "cache/cargo"), CARGO_TARGET_DIR=str(out / "cargo"),
                   GOCACHE=str(r / "cache/go-build"), GOMODCACHE=str(r / "cache/go-mod"),
                   GRADLE_USER_HOME=str(r / "cache/gradle"), TMPDIR=str(out / "tmp"),
                   GIT_TERMINAL_PROMPT="0", MAKEFLAGS="-j" + str(self.config["jobs"]))
        return env

    def _plans_for(self, p):
        choices = []
        def has(file):
            q = p / file
            return q.is_file() and not q.is_symlink()
        if has("CMakeLists.txt"):
            choices += [("cmake", "CMake · Linux"), ("cmake-win", "CMake · Windows x64")]
        if any(has(n) for n in ("Makefile", "makefile", "GNUmakefile")):
            choices.append(("make", "Make · Linux"))
        if has("Cargo.toml"):
            choices.append(("cargo", "Cargo · release"))
        if has("go.mod"):
            choices += [("go", "Go · Linux"), ("go-win", "Go · Windows x64")]
        if any(has(n) for n in ("build.gradle", "build.gradle.kts", "gradlew")):
            choices.append(("gradle", "Gradle · build"))
        for n in sorted(p.iterdir()):
            if n.is_file() and not n.is_symlink() and n.suffix.lower() in (".c", ".cc", ".cpp", ".cxx", ".java") and n.name.isprintable():
                choices.append(("single:" + n.name, n.name[:36] + " · Linux"))
                if n.suffix.lower() != ".java":
                    choices.append(("windows:" + n.name, n.name[:36] + " · Windows"))
            if len(choices) >= 28:
                break
        return choices

    def _commands(self, project, kind, out):
        j = str(self.config["jobs"])
        if kind in ("cmake", "cmake-win"):
            configure = ["cmake", "-S", str(project), "-B", str(out / "cmake"), "-DCMAKE_BUILD_TYPE=Release"]
            required = ["cmake", "make"]
            if kind.endswith("-win"):
                required += ["x86_64-w64-mingw32-gcc", "x86_64-w64-mingw32-g++"]
                configure += ["-DCMAKE_SYSTEM_NAME=Windows", "-DCMAKE_C_COMPILER=x86_64-w64-mingw32-gcc",
                              "-DCMAKE_CXX_COMPILER=x86_64-w64-mingw32-g++"]
            else:
                required += ["gcc", "g++"]
            return required, [configure, ["cmake", "--build", str(out / "cmake"), "--parallel", j]], [out / "cmake"]
        if kind == "make":
            return ["make"], [["make", "-j" + j]], [project]
        if kind == "cargo":
            return ["cargo", "rustc"], [["cargo", "build", "--release", "--jobs", j]], [out / "cargo/release"]
        if kind in ("go", "go-win"):
            return ["go"], [["go", "build", "-p", j, "-o", str(out / ("app.exe" if kind.endswith("-win") else "app")), "."]], [out]
        if kind == "gradle":
            wrapper = project / "gradlew"
            cmd = ["/bin/sh", str(wrapper)] if wrapper.is_file() and not wrapper.is_symlink() else ["gradle"]
            return ([] if cmd[0] == "/bin/sh" else ["gradle"]) + ["java"], [cmd + ["--no-daemon", "--max-workers=" + j, "build"]], [project / "build"]
        mode, sep, name = kind.partition(":")
        if sep and mode in ("single", "windows") and Path(name).name == name:
            p = project / name
            if not p.is_file() or p.is_symlink():
                raise ValueError("Исходник не найден")
            if p.suffix.lower() == ".java" and mode == "single":
                return ["javac", "jar"], [["javac", "-d", str(out / "classes"), str(p)],
                        ["jar", "cf", str(out / (p.stem + ".jar")), "-C", str(out / "classes"), "."]], [out]
            if p.suffix.lower() not in (".c", ".cc", ".cpp", ".cxx"):
                raise ValueError("Неподдерживаемый исходник")
            cc = "gcc" if p.suffix.lower() == ".c" else "g++"
            if mode == "windows":
                cc = "x86_64-w64-mingw32-" + cc
            return [cc], [[cc, "-O2", str(p), "-o", str(out / (p.stem + (".exe" if mode == "windows" else "")))]], [out]
        raise ValueError("Неизвестный профиль сборки")

    def _cb(self, title, ctx, action, *args):
        return {"text": title, "callback": self._panel, "args": (ctx, action) + args}

    def _sync(self):
        gs = self.lookup("GitSync")
        if not gs or not all(hasattr(gs, k) for k in ("_api", "_clone_repo", "_origin", "_projects", "_lock", "_token")):
            raise ValueError("Установи GitSync и подключи GitHub PAT")
        if not gs._token():
            raise ValueError("Подключи GitHub PAT через GitSync")
        if gs._projects().resolve() != self._root():
            raise ValueError("CloudCompiler и GitSync должны использовать одну папку projects_dir")
        return gs

    async def _github_menu(self, ctx, page=1):
        gs = self._sync()
        page = max(1, int(page))
        async with gs._lock:
            batch = await gs._api("GET", "/user/repos?sort=updated&direction=desc&per_page=8&page=" + str(page))
        if not isinstance(batch, list):
            raise ValueError("Некорректный ответ GitHub")
        rows = []
        for repo in batch:
            full = repo.get("full_name", "")
            if not isinstance(full, str) or not gs.REPO.fullmatch(full):
                continue
            rows.append([self._cb(("🔒 " if repo.get("private") else "🐙 ") + full[:52],
                                  ctx, "github_project", full, page)])
        nav = []
        if page > 1:
            nav.append(self._cb("◀", ctx, "github", page-1))
        if len(batch) == 8:
            nav.append(self._cb("▶", ctx, "github", page+1))
        if nav:
            rows.append(nav)
        rows += [[self._cb("📁 Локальные проекты", ctx, "main", 0)],
                 [self._cb("⚙ Последняя сборка", ctx, "status"), self._cb("🧰 Инструменты", ctx, "tools")],
                 [self._cb("🔄 Обновить", ctx, "github", page), {"text":"✖ Закрыть","action":"close"}]]
        return ("⚙ <b>CloudCompiler v1.1 · GitHub</b>\nСтраница: {}\n".format(page)
                + ("Выбери репозиторий." if batch else "Нет репозиториев на этой странице.")
                + "\nИмена приватных репозиториев видны в этом чате."), rows

    async def _github_project(self, ctx, repo, page):
        gs = self._sync()
        gs._url(repo)
        async with gs._lock:
            data = await gs._api("GET", "/repos/" + repo)
            if data.get("full_name", "").casefold() != repo.casefold() or not isinstance(data.get("id"), int):
                raise ValueError("GitHub не подтвердил репозиторий")
            repo = data["full_name"]
            # Match by actual origin, not by a similarly named folder.
            names = self._names()
            preferred = repo.replace("/", "--")
            if preferred in names:
                names.remove(preferred)
                names.insert(0, preferred)
            matches = []
            for name in names:
                p = self._project(name)
                if not (p / ".git").is_dir() or (p / ".git").is_symlink():
                    continue
                try:
                    origin = await gs._origin(p)
                except (ValueError, OSError):
                    continue
                if origin.casefold() == gs._url(repo).casefold():
                    matches.append(name)
            rows = []
            for name in matches[:8]:
                rows.append([self._cb("🔨 Локальная копия: " + name[:35], ctx, "project", name, 0)])
            if not matches:
                if (self._root() / preferred).exists() or (self._root() / preferred).is_symlink():
                    raise ValueError("Папка для клонирования занята другим проектом")
                now = time.monotonic()
                self._clone_plans = {k:v for k,v in self._clone_plans.items() if v[0] > now}
                if len(self._clone_plans) >= 30:
                    raise ValueError("Слишком много подтверждений")
                nonce = secrets.token_urlsafe(12)
                self._clone_plans[nonce] = (now+120, ctx, repo, data["id"], hashlib.sha256(gs._token().encode()).digest())
                rows.append([self._cb("📥 Клонировать в WebIDE", ctx, "github_clone", nonce)])
            rows.append([self._cb("⬅ GitHub", ctx, "github", page)])
            out = "🐙 <b>" + html.escape(repo) + "</b>\n" + ("🔒 Private" if data.get("private") else "🌐 Public")
            out += "\n" + ("Выбери локальную копию. Она может отличаться от GitHub; обнови через GitSync при необходимости." if matches else "Клонирование создаст локальную копию. Сборка выполняется только после отдельного подтверждения.")
            return out, rows

    def _main(self, ctx, page=0):
        names = self._names()
        pages = max(1, (len(names) + 7)//8)
        page = max(0, min(page, pages-1))
        rows = [[self._cb("📁 " + n[:40], ctx, "project", n, 0)] for n in names[page*8:(page+1)*8]]
        nav = []
        if page:
            nav.append(self._cb("◀", ctx, "main", page-1))
        if page+1 < pages:
            nav.append(self._cb("▶", ctx, "main", page+1))
        if nav:
            rows.append(nav)
        rows += [[self._cb("☁ Репозитории GitHub", ctx, "github", 1)],
                 [self._cb("⚙ Последняя сборка", ctx, "status"), self._cb("🧰 Инструменты", ctx, "tools")],
                 [self._cb("🔄 Обновить", ctx, "main", page), {"text":"✖ Закрыть","action":"close"}]]
        return "⚙ <b>CloudCompiler v1.1</b>\nПроекты: {} · {}/{}\n{}".format(len(names), page+1, pages, html.escape(self._result)), rows

    def _project_menu(self, ctx, name, page=0):
        choices = self._plans_for(self._project(name))
        pages = max(1,(len(choices)+7)//8)
        page = max(0,min(page,pages-1))
        rows = [[self._cb("🔨 " + label, ctx, "confirm", name, k)] for k,label in choices[page*8:(page+1)*8]]
        nav = []
        if page:
            nav.append(self._cb("◀", ctx, "project", name, page-1))
        if page+1<pages:
            nav.append(self._cb("▶", ctx, "project", name, page+1))
        if nav:
            rows.append(nav)
        rows.append([self._cb("⬅ Проекты",ctx,"main",0)])
        return "📁 <b>" + html.escape(name) + "</b>\n" + ("Выбери сборку." if choices else "Не найдены поддерживаемые файлы сборки."), rows

    def _status(self, ctx):
        running = self._task is not None and not self._task.done()
        data = self._redact(b"".join(self._log).decode("utf-8","replace"))[-1300:]
        out = "⚙ <b>CloudCompiler</b>\n" + html.escape(self._result)
        if self._job:
            out += "\n" + html.escape(self._job["name"]+" · "+self._job["kind"])
        if data:
            out += "\n<pre>" + html.escape(data) + "</pre>"
        rows = [[self._cb("🔄 Логи / статус",ctx,"status")]]
        if running:
            rows.append([self._cb("🛑 Отменить сборку",ctx,"cancel")])
        elif self._artifacts:
            rows.append([self._cb("📦 Артефакты ({})".format(len(self._artifacts)),ctx,"artifacts",0)])
        rows.append([self._cb("⬅ Проекты",ctx,"main",0)])
        return out, rows

    def _redact(self, s):
        s = re.sub(r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|[0-9]{6,15}:[A-Za-z0-9_-]{30,})","[REDACTED]",s)
        return re.sub(r"(https?://)[^/\s@]+@",r"\1[REDACTED]@",s)

    async def _kill(self, p):
        if p is None:
            return
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(p.wait(), 5)
        except asyncio.TimeoutError:
            pass
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await p.wait()

    async def _read(self, stream):
        while True:
            b = await stream.read(2048)
            if not b:
                return
            self._log.append(b)

    def _collect(self, roots, started, project):
        found = []
        visited = 0
        excluded = {".git","node_modules",".venv","venv",".gradle","__pycache__","CMakeFiles","deps","incremental",".fingerprint","tmp"}
        for root in roots:
            if not root.is_dir() or root.is_symlink():
                continue
            for base, dirs, files in os.walk(str(root), followlinks=False):
                dirs[:] = [n for n in dirs if n not in excluded and not n.startswith(".") and not (Path(base)/n).is_symlink()]
                for n in files:
                    visited += 1
                    if visited > 10000 or len(found)>=40:
                        return found
                    p=Path(base)/n
                    try:
                        if p.is_symlink() or not p.is_file() or n.startswith("."):
                            continue
                        st=p.stat()
                        if not 0<st.st_size<=self.LIMIT or st.st_mtime < started-2:
                            continue
                        with p.open("rb") as f:
                            head=f.read(4)
                        if head.startswith(b"MZ") or head==b"\x7fELF" or p.suffix.lower() in (".jar",".apk",".aar",".so",".dll",".a",".lib",".zip"):
                            found.append((p, st.st_size, st.st_mtime_ns, st.st_ino))
                    except OSError:
                        continue
        return found

    async def _build(self, name, kind, out, commands, roots):
        project = self._project(name)
        env = self._env(out)
        started = time.time()
        try:
            if kind == "go-win":
                env.update(GOOS="windows",GOARCH="amd64",CGO_ENABLED="0")
            for argv in commands:
                self._log.append(("$ " + " ".join(argv) + "\n").encode())
                self._proc = await asyncio.create_subprocess_exec(*argv,cwd=str(project),env=env,
                    stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT,start_new_session=True)
                p=self._proc
                reader=asyncio.ensure_future(self._read(p.stdout))
                try:
                    await asyncio.wait_for(p.wait(),900)
                    if p.returncode:
                        raise ValueError("Код завершения: " + str(p.returncode))
                finally:
                    await self._kill(p)
                    try:
                        await asyncio.wait_for(reader,3)
                    except asyncio.TimeoutError:
                        reader.cancel()
                    self._proc=None
            self._artifacts=self._collect(roots,started,project)
            self._result="✅ Сборка завершена · {} артефактов · {} сек.".format(len(self._artifacts),int(time.time()-started))
        except asyncio.CancelledError:
            await self._kill(self._proc)
            self._result="🛑 Сборка отменена"
            raise
        except Exception as exc:
            self._result="❌ " + (str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
        finally:
            self._proc=None

    async def _panel(self, call, ctx, action, *args):
        if getattr(getattr(call,"from_user",None),"id",None)!=self._owner:
            return await call.answer("Только владелец",show_alert=True)
        await call.answer()
        rows=[[self._cb("⬅ Проекты",ctx,"main",0)]]
        try:
            async with self._lock:
                if action=="github":
                    rows=[[self._cb("🔄 Повторить",ctx,"github",args[0])],[self._cb("📁 Локальные проекты",ctx,"main",0)]]
                    out,rows=await self._github_menu(ctx,*args)
                elif action=="github_project":
                    rows=[[self._cb("⬅ GitHub",ctx,"github",args[1])],[self._cb("📁 Локальные проекты",ctx,"main",0)]]
                    out,rows=await self._github_project(ctx,*args)
                elif action=="github_clone":
                    plan=self._clone_plans.pop(args[0],None)
                    if not plan or plan[0]<time.monotonic() or plan[1]!=ctx:
                        raise ValueError("Подтверждение истекло")
                    _,_,repo,rid,fingerprint=plan
                    gs=self._sync()
                    async with gs._lock:
                        if hashlib.sha256(gs._token().encode()).digest()!=fingerprint:
                            raise ValueError("PAT изменился")
                        data=await gs._api("GET","/repos/"+repo)
                        if data.get("id")!=rid or data.get("full_name")!=repo:
                            raise ValueError("Репозиторий изменился")
                        if shutil.disk_usage(str(self._runtime())).free<1024**3:
                            raise ValueError("Недостаточно места на /data")
                        await call.edit("📥 Клонирую "+html.escape(repo)+"…",reply_markup=[])
                        name=await gs._clone_repo(repo)
                    out,rows=self._project_menu(ctx,name,0)
                elif action=="main":
                    out,rows=self._main(ctx,*args)
                elif action=="project":
                    out,rows=self._project_menu(ctx,*args)
                elif action=="tools":
                    out="🧰 <b>Toolchain</b>\n"+"\n".join(("✅ " if shutil.which(t) else "❌ ")+t for t in self.TOOLS)
                    out+="\nОтсутствующие инструменты установи на VPS. Модуль не использует sudo."
                elif action=="status":
                    out,rows=self._status(ctx)
                elif action=="confirm":
                    name,kind=args
                    p=self._project(name)
                    if kind not in dict(self._plans_for(p)):
                        raise ValueError("Профиль изменился")
                    required,_,_=self._commands(p,kind,self.ROOT/"preview")
                    missing=[t for t in required if not shutil.which(t)]
                    if missing:
                        raise ValueError("Не установлено: "+", ".join(missing))
                    nonce=secrets.token_urlsafe(12)
                    self._plans={k:v for k,v in self._plans.items() if v[0]>time.monotonic()}
                    if len(self._plans)>=30:
                        raise ValueError("Слишком много подтверждений")
                    self._plans[nonce]=(time.monotonic()+120,name,kind,ctx)
                    out="🔨 <b>Подтвердить сборку</b>\n"+html.escape(name+" · "+kind)+"\nСкрипты сборки имеют права Hikka; запускай только свой доверенный код. Возможна загрузка зависимостей."
                    rows=[[self._cb("✅ Собрать",ctx,"start",nonce)],[self._cb("Отмена",ctx,"project",name,0)]]
                elif action=="start":
                    plan=self._plans.pop(args[0],None)
                    if not plan or plan[0]<time.monotonic() or plan[3]!=ctx:
                        raise ValueError("Подтверждение истекло")
                    if self._closing or (self._task and not self._task.done()):
                        raise ValueError("Уже выполняется сборка")
                    _,name,kind,_=plan
                    p=self._project(name)
                    r=self._runtime()
                    if shutil.disk_usage(str(r)).free<1024**3:
                        raise ValueError("Нужно минимум 1 ГиБ свободного места на /data")
                    outdir=r/"builds"/secrets.token_hex(8)
                    outdir.mkdir(mode=0o700)
                    (outdir/"tmp").mkdir(mode=0o700)
                    (outdir/"classes").mkdir(mode=0o700)
                    req,commands,roots=self._commands(p,kind,outdir)
                    missing=[t for t in req if not shutil.which(t)]
                    if missing:
                        raise ValueError("Не установлено: "+", ".join(missing))
                    self._job={"name":name,"kind":kind,"id":outdir.name}
                    self._artifacts=[]
                    self._log.clear()
                    self._result="🟢 Сборка запущена"
                    self._task=asyncio.ensure_future(self._build(name,kind,outdir,commands,roots))
                    out,rows=self._status(ctx)
                elif action=="cancel":
                    if self._task and not self._task.done():
                        self._task.cancel()
                        await asyncio.gather(self._task,return_exceptions=True)
                        self._result="🛑 Сборка отменена"
                    out,rows=self._status(ctx)
                elif action=="artifacts":
                    page=max(0,min(args[0],max(0,(len(self._artifacts)-1)//7)))
                    rows=[[self._cb("📥 "+a[0].name[:35],ctx,"download",self._job["id"],i)] for i,a in enumerate(self._artifacts) if page*7<=i<(page+1)*7]
                    nav=[]
                    if page: nav.append(self._cb("◀",ctx,"artifacts",page-1))
                    if (page+1)*7<len(self._artifacts): nav.append(self._cb("▶",ctx,"artifacts",page+1))
                    if nav: rows.append(nav)
                    rows.append([self._cb("⬅ Статус",ctx,"status")])
                    out="📦 <b>Артефакты последней сборки</b>\nВыбери файл для отправки в этот чат."
                elif action=="download":
                    jobid,i=args
                    if not self._job or jobid!=self._job["id"] or not 0<=i<len(self._artifacts):
                        raise ValueError("Список сборки устарел")
                    p,size,mtime,inode=self._artifacts[i]
                    if p.is_symlink() or not p.is_file():
                        raise ValueError("Файл удалён")
                    st=p.stat()
                    if (st.st_size,st.st_mtime_ns,st.st_ino)!=(size,mtime,inode):
                        raise ValueError("Файл изменился")
                    await self._client.send_file(ctx[0],str(p),caption="CloudCompiler: "+p.name,
                                                 force_document=True,reply_to=ctx[1],parse_mode=None)
                    out,rows=self._status(ctx)
                else:
                    raise ValueError("Неизвестное действие")
        except Exception as exc:
            out="❌ "+html.escape(self._redact(str(exc)) if isinstance(exc,ValueError) else type(exc).__name__)
        await call.edit(out,reply_markup=rows)

    async def on_unload(self):
        self._closing=True
        async with self._lock:
            if self._task and not self._task.done():
                self._task.cancel()
                await asyncio.gather(self._task,return_exceptions=True)
            await self._kill(self._proc)

    @loader.owner
    async def cccmd(self,message):
        """Open CloudCompiler inline menu."""
        if not message.out or message.sender_id!=self._owner:
            return
        try:
            ctx=(message.chat_id,utils.get_topic(message))
            try:
                out,rows=await self._github_menu(ctx)
            except Exception as exc:
                out,rows=self._main(ctx)
                out+="\nGitHub: "+html.escape(self._redact(str(exc)) if isinstance(exc,ValueError) else type(exc).__name__)
            await self.inline.form(text=out,message=message,reply_markup=rows,force_me=True,ttl=3600)
        except Exception as exc:
            await utils.answer(message,"❌ CloudCompiler: "+html.escape(str(exc) if isinstance(exc,ValueError) else type(exc).__name__))
