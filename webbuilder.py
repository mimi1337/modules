# meta developer: @hardst1ly
# requires: aiohttp
import asyncio
import hashlib
import html
import os
import re
import secrets
import shutil
import signal
import time
from collections import deque
from pathlib import Path
from urllib.parse import quote, urlsplit

from aiohttp import web
from .. import loader, utils


@loader.tds
class WebBuilderMod(loader.Module):
    """Private WebIDE previews and trusted web application deployments."""
    strings = {"name":"WebBuilder"}
    VERSION = "1.3.1"
    ROOT = Path("/data/runtime/webbuilder")
    MAX_RUNNING = 3
    STATIC_EXT = {".html",".htm",".css",".js",".mjs",".json",".png",".jpg",".jpeg",".gif",
                  ".webp",".avif",".svg",".ico",".woff",".woff2",".ttf",".otf",".wasm",".mp4",".webm",".mp3",".ogg"}
    DENY = {"node_modules","venv",".venv","__pycache__","src","tests","config","secrets","credentials"}
    DENY_FILES = {"package.json","package-lock.json","composer.json","config.json","credentials.json","secrets.json","tsconfig.json"}

    def __init__(self):
        self.config=loader.ModuleConfig(
            loader.ConfigValue("projects_dir","/data/runtime/webide/projects","Legacy setting; WebIDE is required"),
            loader.ConfigValue("workspace_dir","","Folder explicitly selected in WebIDE; empty = default projects directory"),
            loader.ConfigValue("hidden_projects","test\nsh1ro","Excluded project names, one per line. Files are not deleted."),
            loader.ConfigValue("python","/usr/bin/python3","Python executable for separate venv"),
        )
        self._lock=asyncio.Lock()
        self._sites={}
        self._plans={}
        self._closing=False

    async def client_ready(self):
        self._owner=int((await self._client.get_me()).id)

    def _default_root(self):
        ide=self.lookup("WebIDE")
        if not ide or not hasattr(ide,"_root"):
            raise ValueError("Загрузи WebIDE: без него список проектов недоступен")
        return (ide._root()/"projects").resolve()

    def _checked_workspace(self,value):
        default=self._default_root()
        if not isinstance(value,str) or len(value)>1000:
            raise ValueError("Некорректный путь папки IDE")
        p=Path(value)
        if (not p.is_absolute() or ".." in p.parts or p.is_symlink()
                or not p.is_dir() or os.geteuid()==0):
            raise ValueError("Нужна существующая абсолютная папка IDE без symlink")
        q=p.resolve()
        if q!=p or q.stat().st_uid!=os.geteuid():
            raise ValueError("Папка должна принадлежать пользователю IDE, без symlink")
        if q==default or default in q.parents:
            if any(x.startswith(".") or x.lower() in self.DENY for x in q.relative_to(default).parts):
                raise ValueError("Служебная папка не может быть сайтом")
            return q
        # An explicitly chosen workspace outside the default is allowed only in
        # user data, never a broad/system directory or module-private runtime.
        home=Path.home().resolve()
        data=Path("/data").resolve()
        if not ((home in q.parents or data in q.parents) and len(q.parts)>=3):
            raise ValueError("Выбери отдельную папку проекта внутри /data или домашнего каталога")
        protected=(default.parent,self.ROOT.resolve(),Path("/data/runtime/gitsync").resolve(),
                   Path("/data/runtime").resolve())
        for x in protected:
            if q==x or q in x.parents or (x!=Path("/data/runtime").resolve() and x in q.parents):
                raise ValueError("Служебная папка не может быть сайтом")
        if any(x.startswith(".") or x.lower() in self.DENY for x in q.parts[1:]):
            raise ValueError("Скрытая или служебная папка")
        return q

    def _root(self):
        value=str(self.config["workspace_dir"]).strip()
        return self._checked_workspace(value) if value else self._default_root()

    async def _set_workspace(self,value):
        async with self._lock:
            p=self._checked_workspace(value)
            try:
                previous=self._root()
            except (ValueError,OSError):
                previous=None
            if p!=previous:
                if any(self._active(s) for s in self._sites.values()):
                    raise ValueError("Сначала останови активные сайты в .web")
                self._sites.clear()
                self._plans.clear()
            self.config["workspace_dir"]=str(p)
            return {"root":str(p),"projects":self._names()[:300]}

    def _direct_site(self,p):
        return any(f.is_file() and not f.is_symlink() and not f.name.startswith(".")
                   and (f.suffix.lower() in (".html",".htm") or f.name in ("package.json","app.py","main.py"))
                   for f in p.iterdir())

    def _hidden(self):
        return {n.strip() for n in str(self.config["hidden_projects"]).splitlines() if n.strip()}

    def _names(self):
        root=self._root()
        hidden=self._hidden()
        names=[]
        if "." not in hidden and self._direct_site(root):
            names.append(".")
        for p in sorted(root.iterdir(),key=lambda p:p.name.casefold()):
            if (p.name in hidden or not p.is_dir() or p.is_symlink() or p.name.startswith(".") or
                    p.name.lower() in self.DENY or len(p.name)>150 or
                    not p.name.isprintable() or "\\" in p.name):
                continue
            if self._active(self._sites.get(p.name,{})) or self._profiles(p):
                names.append(p.name)
        if "." not in hidden and self._active(self._sites.get(".",{})) and "." not in names:
            names.insert(0,".")
        return names

    def _project(self,name):
        if not isinstance(name,str) or not name or len(name)>150 or not name.isprintable():
            raise ValueError("Проект не найден")
        if name in self._hidden():
            raise ValueError("Проект исключён из WebBuilder")
        root=self._root()
        if name==".":
            return root
        if name.startswith(".") or "/" in name or "\\" in name or name.lower() in self.DENY:
            raise ValueError("Некорректный проект")
        p=root/name
        if not p.is_dir() or p.is_symlink() or p.resolve().parent!=root:
            raise ValueError("Проект удалён или перемещён")
        return p

    def _runtime(self,p):
        key=hashlib.sha256(str(p).encode()).hexdigest()
        for d in (self.ROOT,self.ROOT/key,self.ROOT/key/"home",self.ROOT/key/"cache"):
            d.mkdir(mode=0o700,parents=True,exist_ok=True)
            if d.is_symlink() or not d.is_dir() or d.stat().st_uid!=os.geteuid() or d.stat().st_mode & 0o077:
                raise ValueError("Небезопасный каталог WebBuilder")
        return self.ROOT/key

    def _static_root(self,p,folder):
        if not isinstance(folder,str) or len(folder)>500:
            raise ValueError("Некорректная папка сайта")
        rel=Path(folder)
        if rel.is_absolute() or any(x==".." or x.startswith(".") or x.lower() in self.DENY for x in rel.parts):
            raise ValueError("Папка сайта должна быть внутри проекта")
        root=p/rel
        if any(p.joinpath(*rel.parts[:i]).is_symlink() for i in range(1,len(rel.parts)+1)):
            raise ValueError("Символические ссылки запрещены")
        if not root.is_dir() or (root.resolve()!=p.resolve() and p.resolve() not in root.resolve().parents):
            raise ValueError("Папка сайта не найдена")
        return root

    def _scan_static(self,p):
        found=[]
        pages=[]
        visited=0
        for base,dirs,files in os.walk(str(p),followlinks=False):
            root=Path(base)
            rel=root.relative_to(p)
            dirs[:]=sorted(n for n in dirs if not n.startswith(".") and n.lower() not in self.DENY
                           and not (root/n).is_symlink() and len(rel.parts)<5)
            visited+=1
            if visited>1500 or (len(found)>=24 and len(pages)>=24):
                break
            if len(found)<24 and "index.html" in files and not (root/"index.html").is_symlink():
                found.append(str(rel))
            for name in sorted(files):
                if len(pages)>=24:break
                f=root/name
                if (name.startswith(".") or not name.isprintable() or "\\" in name or name=="index.html"
                        or f.suffix.lower() not in (".html",".htm") or f.is_symlink() or not f.is_file()):
                    continue
                value=str(f.relative_to(p))
                if len(value)<=500:pages.append(value)
        return sorted(found,key=lambda x:(x not in (".","dist","build","public"),x)), pages

    def _static_profiles(self,p):
        return self._scan_static(p)[0]

    def _html_target(self,p,value):
        if not isinstance(value,str) or len(value)>500:
            raise ValueError("Некорректный HTML-файл")
        rel=Path(value)
        root=self._static_root(p,str(rel.parent))
        entry=rel.name
        if (not entry or entry.startswith(".") or "\\" in entry or not entry.isprintable()
                or rel.suffix.lower() not in (".html",".htm") or (root/entry).is_symlink()
                or not (root/entry).is_file()):
            raise ValueError("HTML-файл не найден")
        return root,entry

    def _profiles(self,p):
        folders,pages=self._scan_static(p)
        rows=[("static:"+folder,"Статический сайт · "+folder) for folder in folders]
        rows.extend(("html:"+page,"HTML · "+page) for page in pages)
        if (p/"package.json").is_file() and not (p/"package.json").is_symlink():
            rows.append(("npm","npm ci + build → dist/build"))
        for name in ("app.py","main.py"):
            f=p/name
            if f.is_file() and not f.is_symlink():
                rows.extend([("flask:"+name,"Flask · "+name),("asgi:"+name,"FastAPI / ASGI · "+name)])
        return rows

    def _env(self,r,port):
        env={k:os.environ[k] for k in ("LANG","LC_ALL","TZ","SSL_CERT_FILE","SSL_CERT_DIR") if k in os.environ}
        env.update(PATH=str(r/"venv/bin")+":/usr/local/bin:/usr/bin:/bin",
                   HOME=str(r/"home"), XDG_CACHE_HOME=str(r/"cache"), npm_config_cache=str(r/"cache/npm"),
                   PIP_CACHE_DIR=str(r/"cache/pip"), PIP_NO_INPUT="1",PIP_DISABLE_PIP_VERSION_CHECK="1",
                   PYTHONNOUSERSITE="1",PYTHONUNBUFFERED="1",PORT=str(port),HOST="127.0.0.1",
                   NODE_ENV="production",FLASK_DEBUG="0")
        return env

    def _cb(self,text,ctx,action,*args):
        return {"text":text,"callback":self._panel,"args":(ctx,action)+args}

    def _active(self,s):
        task=s.get("task")
        proc=s.get("proc")
        return bool(task and not task.done()) or bool(s.get("runner")) or bool(proc and proc.returncode is None)

    def _main(self,ctx,page=0):
        names=self._names()
        pages=max(1,(len(names)+7)//8)
        page=max(0,min(page,pages-1))
        rows=[[self._cb(("🟢 " if self._active(self._sites.get(n,{})) else "📁 ")+(self._root().name if n=="." else n)[:40],ctx,"project",n)] for n in names[page*8:(page+1)*8]]
        nav=[]
        if page: nav.append(self._cb("◀",ctx,"main",page-1))
        if page+1<pages: nav.append(self._cb("▶",ctx,"main",page+1))
        if nav: rows.append(nav)
        rows.append([self._cb("🔄 Обновить",ctx,"main",page),{"text":"✖ Закрыть","action":"close"}])
        count=sum(self._active(s) for s in self._sites.values())
        rows.insert(-1,[self._cb("📂 Папка IDE",ctx,"workspace")])
        out="🌐 <b>WebBuilder v1.3.1</b>\nСайты: {} · {}/{}\nАктивные: {}/{}\nПапка: <code>{}</code>".format(len(names),page+1,pages,count,self.MAX_RUNNING,html.escape(str(self._root())))
        if not names:
            out+="\nНет поддерживаемых сайтов. Выбери реальную папку через WebIDE."
        return out,rows

    def _project_menu(self,ctx,name):
        p=self._project(name)
        s=self._sites.get(name,{})
        out="🌐 <b>"+html.escape(p.name if name=="." else name)+"</b>\n"+html.escape(s.get("state","Остановлен"))
        if s.get("port"):
            out+="\nЛокальный порт: "+str(s["port"])
        rows=[]
        if self._active(s):
            rows.append([self._cb("🌐 Открыть",ctx,"open",name),self._cb("🛑 Остановить",ctx,"stop",name)])
        else:
            rows.extend([[self._cb("🚀 "+label,ctx,"confirm",name,kind)] for kind,label in self._profiles(p)])
        if s:
            rows.append([self._cb("📜 Логи",ctx,"logs",name)])
        if not self._active(s):
            rows.append([self._cb("🗑 Убрать из списка",ctx,"hide_confirm",name)])
        rows.append([self._cb("🔄 Обновить",ctx,"project",name),self._cb("⬅ Проекты",ctx,"main",0)])
        return out,rows

    async def _port(self):
        used={s.get("port") for s in self._sites.values() if self._active(s)}
        for port in range(18080,18096):
            if port in used: continue
            try:
                r,w=await asyncio.wait_for(asyncio.open_connection("127.0.0.1",port),0.5)
            except OSError:
                return port
            except asyncio.TimeoutError:
                continue
            else:
                w.close()
                await w.wait_closed()
        raise ValueError("Нет свободных локальных портов")

    async def _kill(self,p):
        if not p:return
        try:os.killpg(p.pid,signal.SIGTERM)
        except ProcessLookupError:pass
        try:await asyncio.wait_for(p.wait(),5)
        except asyncio.TimeoutError:pass
        try:os.killpg(p.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        await p.wait()

    async def _read(self,s,stream):
        while True:
            data=await stream.read(2048)
            if not data:return
            s["log"].append(data)

    async def _run(self,s,args,p,env):
        s["log"].append(("$ "+" ".join(args)+"\n").encode())
        proc=await asyncio.create_subprocess_exec(*args,cwd=str(p),env=env,start_new_session=True,
                    stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT)
        s["proc"]=proc
        reader=asyncio.ensure_future(self._read(s,proc.stdout))
        try:
            await asyncio.wait_for(proc.wait(),600)
            if proc.returncode:
                raise ValueError("Подготовка: код "+str(proc.returncode))
        finally:
            await self._kill(proc)
            try:await asyncio.wait_for(reader,2)
            except asyncio.TimeoutError:reader.cancel()
            s["proc"]=None

    async def _static(self,s,root,entry="index.html"):
        if root.is_symlink() or not root.is_dir() or not (root/entry).is_file() or (root/entry).is_symlink():
            raise ValueError("Не найден HTML-файл")
        root=root.resolve()
        async def handler(request):
            rel=request.match_info.get("path","") or entry
            if rel.endswith("/"):rel+="index.html"
            parts=Path(rel).parts
            if not parts or Path(rel).is_absolute() or any(x in (".","..") or x.startswith(".") or x.lower() in self.DENY for x in parts):
                raise web.HTTPNotFound()
            f=root.joinpath(*parts)
            if any(root.joinpath(*parts[:i]).is_symlink() for i in range(1,len(parts)+1)):
                raise web.HTTPNotFound()
            if root not in f.resolve().parents or not f.is_file():
                # SPA fallback only for extensionless routes.
                if Path(rel).suffix:raise web.HTTPNotFound()
                f=root/entry
            if f.is_symlink() or f.suffix.lower() not in self.STATIC_EXT or f.name.lower() in self.DENY_FILES:
                raise web.HTTPNotFound()
            if f.stat().st_size>64*1024*1024:
                raise web.HTTPRequestEntityTooLarge(max_size=64*1024*1024,actual_size=f.stat().st_size)
            return web.FileResponse(f,headers={"X-Content-Type-Options":"nosniff","Cache-Control":"no-store","Referrer-Policy":"no-referrer"})
        app=web.Application()
        app.router.add_get("/{path:.*}",handler)
        runner=web.AppRunner(app,access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner,"127.0.0.1",s["port"]).start()
        except BaseException:
            await runner.cleanup()
            raise
        s["runner"]=runner
        s["entry"]=entry
        s["state"]="🟢 Статический сайт запущен"

    async def _deploy(self,name,kind,s):
        try:
            p=self._project(name)
            if kind.startswith("static:"):
                await self._static(s,self._static_root(p,kind.split(":",1)[1]))
                return
            if kind.startswith("html:"):
                root,entry=self._html_target(p,kind.split(":",1)[1])
                await self._static(s,root,entry)
                return
            r=self._runtime(p)
            env=self._env(r,s["port"])
            if kind=="npm":
                if not shutil.which("npm"):
                    raise ValueError("npm не установлен внутри Hikka")
                if not (p/"package-lock.json").is_file() or (p/"package-lock.json").is_symlink():
                    raise ValueError("Нужен package-lock.json: npm ci")
                env["NODE_ENV"]="development"
                await self._run(s,["npm","ci","--no-audit","--no-fund"],p,env)
                env["NODE_ENV"]="production"
                await self._run(s,["npm","run","build"],p,env)
                for folder in ("dist","build"):
                    if (p/folder/"index.html").is_file():
                        await self._static(s,p/folder)
                        return
                raise ValueError("После npm build нет dist/index.html или build/index.html")
            mode,file=kind.split(":",1)
            if mode not in ("flask","asgi") or file not in ("app.py","main.py"):
                raise ValueError("Неизвестный профиль")
            python=Path(str(self.config["python"]))
            if not python.is_absolute() or not python.is_file() or not os.access(str(python),os.X_OK):
                raise ValueError("Python не найден")
            venv=r/"venv"
            if venv.is_symlink():raise ValueError("venv не должен быть ссылкой")
            exe=venv/"bin/python"
            if not exe.is_file():
                await self._run(s,[str(python),"-m","venv",str(venv)],p,env)
            req=p/"requirements.txt"
            if req.is_file():
                if req.is_symlink() or req.stat().st_size>1024*1024:raise ValueError("Небезопасный requirements.txt")
                digest=hashlib.sha256(req.read_bytes()).hexdigest()
                stamp=r/"requirements.sha256"
                if stamp.is_symlink():raise ValueError("Небезопасный stamp")
                if not stamp.is_file() or stamp.read_text()!=digest:
                    await self._run(s,[str(exe),"-m","pip","install","-r",str(req)],p,env)
                    stamp.write_text(digest)
            module=Path(file).stem
            if mode=="flask":
                argv=[str(exe),"-m","flask","--app",module+":app","run","--host","127.0.0.1","--port",str(s["port"]),"--no-debugger","--no-reload"]
            else:
                argv=[str(exe),"-m","uvicorn",module+":app","--host","127.0.0.1","--port",str(s["port"]),"--proxy-headers","--forwarded-allow-ips","127.0.0.1"]
            proc=await asyncio.create_subprocess_exec(*argv,cwd=str(p),env=env,start_new_session=True,
                  stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.STDOUT)
            s["proc"]=proc
            reader=asyncio.ensure_future(self._read(s,proc.stdout))
            try:
                for _ in range(30):
                    if proc.returncode is not None:raise ValueError("Приложение завершилось: "+str(proc.returncode))
                    try:
                        _,w=await asyncio.wait_for(asyncio.open_connection("127.0.0.1",s["port"]),1)
                    except (OSError,asyncio.TimeoutError):
                        await asyncio.sleep(0.5)
                    else:
                        w.close()
                        await w.wait_closed()
                        s["state"]="🟢 Приложение запущено"
                        break
                else:raise ValueError("Приложение не открыло порт")
                await proc.wait()
                s["state"]="⚫ Завершено: "+str(proc.returncode)
            finally:
                await self._kill(proc)
                try:await asyncio.wait_for(reader,2)
                except asyncio.TimeoutError:reader.cancel()
                s["proc"]=None
        except asyncio.CancelledError:
            s["state"]="⚫ Остановлен"
            raise
        except Exception as exc:
            s["state"]="❌ "+(str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
        finally:
            if not s.get("runner") and s.get("proc"):
                await self._kill(s["proc"])
                s["proc"]=None

    async def _stop(self,name):
        s=self._sites.get(name)
        if not s:return
        task=s.get("task")
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
        if s.get("runner"):
            await s["runner"].cleanup()
            s["runner"]=None
        if s.get("proc"):
            await self._kill(s["proc"])
            s["proc"]=None
        s["state"]="⚫ Остановлен"

    def _url(self,s):
        if not s.get("runner") and s.get("state")!="🟢 Приложение запущено":
            raise ValueError("Приложение ещё не готово")
        ide=self.lookup("WebIDE")
        if not ide or not ide._running():
            raise ValueError("Сначала открой WebIDE. Preview использует его защищённый прокси.")
        u=urlsplit(ide._url())
        if u.scheme!="https" or not u.hostname or u.username or u.password or u.fragment:
            raise ValueError("Нужен настроенный приватный HTTPS WebIDE")
        path=u.path.rstrip("/")+"/proxy/"+str(s["port"])+"/"
        if s.get("entry") and s["entry"]!="index.html":
            path+=quote(s["entry"],safe="")
        return u._replace(path=path).geturl()

    async def _ide_preview(self,request):
        op=request.get("op")
        name=request.get("name")
        if not isinstance(name,str):
            raise ValueError("Выбери проект WebIDE")
        async with self._lock:
            p=self._project(name)
            if op=="preview_list":
                return {"folders":self._static_profiles(p),"path":str(p)}
            if op=="preview_stop":
                s=self._sites.get(name,{})
                if s.get("kind","").startswith(("static:","html:")):
                    await self._stop(name)
                else:
                    raise ValueError("Нет запущенного статического preview")
                return {"stopped":True}
            folder=request.get("folder")
            root=self._static_root(p,folder)
            entry=request.get("entry","index.html")
            if not isinstance(entry,str) or Path(entry).name!=entry or not entry.lower().endswith((".html",".htm")):
                raise ValueError("Выбери HTML-файл")
            file=root/entry
            if file.is_symlink() or not file.is_file():
                raise ValueError("HTML-файл не найден")
            # Require a live authenticated IDE before starting any server.
            ide=self.lookup("WebIDE")
            if not ide or not ide._running():
                raise ValueError("WebIDE не запущена")
            kind="static:"+str(root.relative_to(p))
            s=self._sites.get(name,{})
            if self._active(s) and (s.get("kind")!=kind or s.get("entry")!=entry):
                if not s.get("kind","").startswith(("static:","html:")):
                    raise ValueError("Сначала останови активное приложение через WebBuilder")
                await self._stop(name)
            if not self._active(s):
                if self._closing or sum(self._active(x) for x in self._sites.values())>=self.MAX_RUNNING:
                    raise ValueError("Лимит: три сайта")
                s={"state":"⏳ Подготовка","port":await self._port(),"log":deque(maxlen=128),
                   "runner":None,"proc":None,"kind":kind}
                self._sites[name]=s
                await self._static(s,root,entry=entry)
            elif not s.get("runner"):
                raise ValueError("Preview запускается, повтори")
            return {"url":self._url(s)}

    def _redact(self,s):
        s=re.sub(r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|[0-9]{6,15}:[A-Za-z0-9_-]{30,})","[REDACTED]",s)
        return re.sub(r"(https?://)[^/\s@]+@",r"\1[REDACTED]@",s)

    async def _panel(self,call,ctx,action,*args):
        if getattr(getattr(call,"from_user",None),"id",None)!=self._owner:
            return await call.answer("Только владелец",show_alert=True)
        await call.answer()
        rows=[[self._cb("⬅ Проекты",ctx,"main",0)]]
        try:
            async with self._lock:
                if action=="main":
                    out,rows=self._main(ctx,*args)
                elif action=="workspace":
                    out="📂 <b>Рабочая папка IDE</b>\nВ браузерной IDE нажми <b>Website Folder</b> и выбери папку, в которой находятся сайты. Затем обнови .web.\nПо умолчанию: <code>"+html.escape(str(self._default_root()))+"</code>"
                    rows=[[self._cb("↩ Папка по умолчанию",ctx,"workspace_reset")],[self._cb("⬅ Проекты",ctx,"main",0)]]
                elif action=="workspace_reset":
                    if any(self._active(s) for s in self._sites.values()):raise ValueError("Сначала останови сайты")
                    self.config["workspace_dir"]=""
                    self._sites.clear()
                    self._plans.clear()
                    out,rows=self._main(ctx,0)
                elif action=="project":
                    out,rows=self._project_menu(ctx,*args)
                elif action=="hide_confirm":
                    name=args[0]
                    p=self._project(name)
                    if self._active(self._sites.get(name,{})):raise ValueError("Сначала останови сайт")
                    out="🗑 Убрать <b>"+html.escape(p.name)+"</b> из списка?\nФайлы на диске останутся без изменений."
                    rows=[[self._cb("✅ Убрать",ctx,"hide",name)],[self._cb("Отмена",ctx,"project",name)]]
                elif action=="hide":
                    name=args[0]
                    if self._active(self._sites.get(name,{})):raise ValueError("Сначала останови сайт")
                    if not isinstance(name,str) or not name or len(name)>150 or not name.isprintable() or "/" in name or "\\" in name:
                        raise ValueError("Некорректное имя проекта")
                    hidden=self._hidden() | {name}
                    self.config["hidden_projects"]="\n".join(sorted(hidden))
                    self._sites.pop(name,None)
                    self._plans={k:v for k,v in self._plans.items() if v[1]!=name}
                    out,rows=self._main(ctx,0)
                elif action=="confirm":
                    name,kind=args
                    p=self._project(name)
                    if kind not in dict(self._profiles(p)):raise ValueError("Профиль изменился")
                    self._plans={k:v for k,v in self._plans.items() if v[0]>time.monotonic()}
                    if len(self._plans)>=30:raise ValueError("Слишком много подтверждений")
                    nonce=secrets.token_urlsafe(12)
                    self._plans[nonce]=(time.monotonic()+120,name,kind,ctx)
                    out="🚀 <b>Подтвердить деплой</b>\n"+html.escape(name+" · "+kind)+"\nТолько доверенный код. Доступ через WebIDE, не публичный хостинг. Скрипты имеют права Hikka; сайт работает на origin IDE."
                    rows=[[self._cb("✅ Запустить",ctx,"deploy",nonce)],[self._cb("Отмена",ctx,"project",name)]]
                elif action=="deploy":
                    plan=self._plans.pop(args[0],None)
                    if not plan or plan[0]<time.monotonic() or plan[3]!=ctx:raise ValueError("Подтверждение истекло")
                    _,name,kind,_=plan
                    p=self._project(name)
                    if self._closing or self._active(self._sites.get(name,{})):raise ValueError("Уже запущен")
                    if sum(self._active(s) for s in self._sites.values())>=self.MAX_RUNNING:raise ValueError("Лимит: три сайта")
                    if kind not in dict(self._profiles(p)):raise ValueError("Профиль изменился")
                    if not kind.startswith(("static:","html:")) and shutil.disk_usage(str(self._runtime(p))).free<1024**3:raise ValueError("Мало места на /data")
                    s={"state":"⏳ Подготовка","port":await self._port(),"log":deque(maxlen=128),"runner":None,"proc":None,"kind":kind}
                    self._sites[name]=s
                    s["task"]=asyncio.ensure_future(self._deploy(name,kind,s))
                    out,rows=self._project_menu(ctx,name)
                elif action=="stop":
                    await self._stop(args[0])
                    out,rows=self._project_menu(ctx,args[0])
                elif action=="open":
                    if ctx[0]!=self._owner:raise ValueError("Секретная ссылка только в Избранном. Открой там панель .web.")
                    name=args[0]
                    s=self._sites.get(name,{})
                    url=self._url(s)
                    out="🌐 <b>"+html.escape(name)+"</b>\nПриватный preview. Не пересылай ссылку."
                    rows=[[{"text":"🌐 Открыть сайт","url":url}],[self._cb("⬅ Проект",ctx,"project",name)]]
                elif action=="logs":
                    name=args[0]
                    s=self._sites.get(name,{})
                    log=self._redact(b"".join(s.get("log",())).decode("utf-8","replace"))[-1500:]
                    out="📜 <b>"+html.escape(name)+"</b>\n<pre>"+html.escape(log or "Лог пуст")+"</pre>"
                    rows=[[self._cb("🔄 Обновить",ctx,"logs",name),self._cb("⬅ Проект",ctx,"project",name)]]
                else:raise ValueError("Неизвестное действие")
        except Exception as exc:
            out="❌ "+html.escape(self._redact(str(exc)) if isinstance(exc,ValueError) else type(exc).__name__)
        await call.edit(out,reply_markup=rows)

    async def on_unload(self):
        self._closing=True
        async with self._lock:
            for name in list(self._sites):
                await self._stop(name)

    @loader.owner
    async def webcmd(self,message):
        """Open WebBuilder inline menu."""
        if not message.out or message.sender_id!=self._owner:return
        try:
            ctx=(message.chat_id,utils.get_topic(message))
            out,rows=self._main(ctx)
            await self.inline.form(text=out,message=message,reply_markup=rows,force_me=True,ttl=3600)
        except Exception as exc:
            await utils.answer(message,"❌ WebBuilder: "+html.escape(str(exc) if isinstance(exc,ValueError) else type(exc).__name__))
