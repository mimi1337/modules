# meta developer: @hardst1ly
# requires: aiohttp
import asyncio
import base64
import html
import re
import secrets
import shutil
import stat
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web
from .. import loader, utils

__version__ = (1, 0, 0)

PAGE = r"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>MiMi JDec</title><style>
*{box-sizing:border-box}body{margin:0;background:#101318;color:#d3dae5;font:14px system-ui;height:100vh;display:flex;flex-direction:column}header{display:flex;align-items:center;gap:12px;padding:12px 18px;border-bottom:1px solid #2c3340;background:#171b22;flex-wrap:wrap}b{font-size:17px;color:#fff}.tag{color:#8cb9ff;font-size:12px}#status{color:#94a3b8;margin-left:auto}button,input{background:#202631;color:inherit;border:1px solid #343d4c;border-radius:6px;padding:8px;font:inherit}button{cursor:pointer}button:hover{background:#334155}main{display:flex;flex:1;min-height:0}aside{width:310px;min-width:180px;max-width:44vw;resize:horizontal;overflow:auto;border-right:1px solid #303744;padding:10px}aside input{width:100%;margin:5px 0}details{padding-left:12px}summary{cursor:pointer;color:#9bb1cd;padding:4px} .file{display:block;border:0;background:none;width:100%;text-align:left;font:13px monospace;overflow-wrap:anywhere;padding:5px}.file.active{background:#243a59;color:#a9d0ff}section{flex:1;min-width:0;display:flex;flex-direction:column}#tabs{display:flex;overflow:auto;background:#171b22;min-height:38px}#tabs button{border-radius:0;white-space:nowrap}#tabs .active{border-bottom:2px solid #60a5fa}#crumb{padding:9px;color:#9ca9bc;border-bottom:1px solid #303744;overflow-wrap:anywhere}#viewer{flex:1;overflow:auto;padding:12px 0;font:13px/1.65 ui-monospace,Consolas,monospace;white-space:pre;tab-size:4}.line{display:flex;min-width:max-content}.ln{display:inline-block;min-width:62px;color:#64748b;text-align:right;padding-right:18px;user-select:none}.kw{color:#c792ea}.str{color:#b5d99c}.num{color:#f0b479}.comment{color:#81909f}#hits{max-height:220px;overflow:auto}#hits button{display:block;width:100%;text-align:left;font-size:12px;overflow-wrap:anywhere}footer{padding:6px 12px;color:#94a3b8;border-top:1px solid #303744;font-size:12px}@media(max-width:600px){aside{width:38vw;min-width:120px}header{padding:8px}.ln{min-width:36px;padding-right:6px}}
</style></head><body><header><b>MiMi JDec</b><span class="tag">VINEFLOWER</span><button id="copy">Copy</button><button id="export">Export ZIP</button><span id="status">Loading...</span></header><main><aside><small>EXPLORER</small><input id="filter" placeholder="Filter classes"><input id="query" placeholder="Search source (Enter)" maxlength="100"><div id="hits"></div><div id="tree"></div></aside><section><div id="tabs"></div><div id="crumb">Select a class</div><div id="viewer"></div></section></main><footer>Static Java source viewer · read-only · local analysis</footer><script>
'use strict';
const $=x=>document.getElementById(x);
const api=location.pathname.replace(/\/$/,'')+'/api/';
let files=[],tabs=[],current=null,content='',seq=0;
async function req(path){const r=await fetch(api+path,{cache:'no-store',credentials:'same-origin'});if(!r.ok)throw Error('HTTP '+r.status);return r;}
function button(text,fn,cls){const b=document.createElement('button');b.textContent=text;b.onclick=fn;if(cls)b.className=cls;return b;}
function tree(){const root=$('tree');root.replaceChildren();const dirs=new Map([['',root]]);for(const f of files){if(!f.toLowerCase().includes($('filter').value.toLowerCase()))continue;const parts=f.split('/');let p='';for(const dir of parts.slice(0,-1)){const key=p+dir+'/';if(!dirs.has(key)){const d=document.createElement('details');const s=document.createElement('summary');s.textContent=dir;d.append(s);d.open=!!$('filter').value;dirs.get(p).append(d);dirs.set(key,d);}p=key;}dirs.get(p).append(button(parts.at(-1),()=>openFile(f),'file'+(current===f?' active':'')));}}
function drawTabs(){$('tabs').replaceChildren();for(const f of tabs){const b=button(f.split('/').at(-1),()=>openFile(f),current===f?'active':'');const close=document.createElement('span');close.textContent=' ×';close.onclick=e=>{e.stopPropagation();tabs=tabs.filter(x=>x!==f);if(current===f){current=null;content='';seq++;$('viewer').replaceChildren();$('crumb').textContent='Select a class';if(tabs.length)openFile(tabs.at(-1));}drawTabs();};b.append(close);$('tabs').append(b);}}
const tokens=/(\/\/.*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\b(?:package|import|public|private|protected|class|interface|enum|record|extends|implements|static|final|void|int|long|double|float|boolean|char|byte|short|new|return|if|else|for|while|switch|case|try|catch|throw|throws|null|true|false|this|super|abstract|synchronized)\b|\b\d+(?:\.\d+)?\b)/g;
function render(text){const frag=document.createDocumentFragment();let i=0;for(const line of text.split('\n')){const row=document.createElement('div');row.className='line';row.id='L'+(++i);const n=document.createElement('span');n.className='ln';n.textContent=i;row.append(n);const code=document.createElement('span');let last=0;for(const m of line.matchAll(tokens)){code.append(document.createTextNode(line.slice(last,m.index)));const s=document.createElement('span');s.className=m[0].startsWith('//')?'comment':/^["']/.test(m[0])?'str':/^\d/.test(m[0])?'num':'kw';s.textContent=m[0];code.append(s);last=m.index+m[0].length;}code.append(document.createTextNode(line.slice(last)||' '));row.append(code);frag.append(row);}$('viewer').replaceChildren(frag);}
async function openFile(f,line){const request=++seq;try{const r=await req('source?path='+encodeURIComponent(f));const text=await r.text();if(request!==seq)return;current=f;content=text;if(!tabs.includes(f)){tabs.push(f);if(tabs.length>20)tabs.shift();}drawTabs();tree();$('crumb').textContent=f;render(text);$('viewer').scrollTop=0;if(line)$('L'+line)?.scrollIntoView({block:'center'});}catch(e){$('status').textContent=e.message;}}
$('filter').oninput=tree;
$('query').onkeydown=async e=>{if(e.key!=='Enter')return;const q=e.target.value.trim();$('hits').replaceChildren();if(!q)return;try{const r=await req('search?q='+encodeURIComponent(q));const d=await r.json();for(const h of d.hits)$('hits').append(button(h.path+':'+h.line+' · '+h.text,()=>openFile(h.path,h.line)));if(!d.hits.length)$('hits').textContent='No matches';if(d.limited)$('hits').append(document.createTextNode(' (limited results)'));}catch(e){$('hits').textContent=e.message;}};
$('copy').onclick=async()=>{if(current)try{await navigator.clipboard.writeText(content);$('status').textContent='Copied';}catch(e){$('status').textContent='Clipboard unavailable';}};
$('export').onclick=()=>{location.href=api+'zip';};
(async()=>{try{const d=await(await req('index')).json();files=d.files;$('status').textContent=d.name+' · '+files.length+' sources';tree();if(files.length)openFile(files[0]);}catch(e){$('status').textContent=e.message;}})();
</script></body></html>"""


@loader.tds
class MiMiJDecMod(loader.Module):
    """Private web viewer for authorized Java analysis."""
    strings = {"name": "MiMiJDec"}
    MAX_INPUT = 32 * 1024 * 1024
    MAX_EXPANDED = 128 * 1024 * 1024
    MAX_SOURCE = 1024 * 1024
    TTL = 3600

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("vineflower", "/data/runtime/jdec/vineflower.jar", "Path to trusted Vineflower JAR"),
            loader.ConfigValue("public_url", "", "External HTTPS origin, e.g. https://jdec.example.com; empty for localhost"),
            loader.ConfigValue("password", "", "Web password (minimum 16 characters)", validator=loader.validators.Hidden()),
            loader.ConfigValue("bind", "127.0.0.1", "Listen address", validator=loader.validators.Choice(["127.0.0.1", "0.0.0.0"])),
            loader.ConfigValue("port", 8877, "Web port", validator=loader.validators.Integer(minimum=1024, maximum=65535)),
        )
        self._jobs = {}
        self._lock = asyncio.Lock()
        self._runner = None
        self._cleaner = None

    async def client_ready(self):
        self._owner = (await self._client.get_me()).id

    def _origin(self):
        url = str(self.config["public_url"]).strip().rstrip("/")
        if not url:
            if self.config["bind"] != "127.0.0.1":
                raise ValueError("Для внешнего доступа укажи HTTPS public_url")
            return "http://127.0.0.1:" + str(self.config["port"])
        p = urlsplit(url)
        if p.scheme != "https" or not p.hostname or p.username or p.password or p.path or p.query or p.fragment:
            raise ValueError("public_url должен быть HTTPS origin без пути")
        return url

    def _password(self):
        password = str(self.config["password"])
        if len(password) < 16 or len(password) > 200 or not password.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in password):
            raise ValueError("Установи отдельный ASCII-пароль 16–200 символов в .config MiMiJDec")
        return password

    @web.middleware
    async def _auth(self, request, handler):
        try:
            expected = "Basic " + base64.b64encode(("jdec:" + self._password()).encode()).decode()
            auth = secrets.compare_digest(request.headers.get("Authorization", "").encode(), expected.encode())
        except ValueError:
            auth = False
        if not auth:
            response = web.Response(status=401, text="Authentication required",
                                    headers={"WWW-Authenticate": 'Basic realm="MiMi JDec", charset="UTF-8"'})
        else:
            try:
                response = await handler(request)
            except web.HTTPException as exc:
                response = exc
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        })
        return response

    async def _start(self):
        self._password()
        self._origin()
        if self._runner:
            return
        app = web.Application(middlewares=[self._auth])
        app.router.add_get("/jdec/{job}", self._page)
        app.router.add_get("/jdec/{job}/api/{action}", self._api)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, self.config["bind"], self.config["port"]).start()
        except Exception:
            await runner.cleanup()
            raise
        self._runner = runner
        self._cleaner = asyncio.create_task(self._cleanup_loop())

    def _purge(self, all_jobs=False):
        for key, job in list(self._jobs.items()):
            if all_jobs or job["expires"] < time.monotonic():
                self._jobs.pop(key, None)
                job["temp"].cleanup()

    async def _cleanup_loop(self):
        while True:
            await asyncio.sleep(60)
            self._purge()

    async def _stop(self):
        if self._cleaner:
            self._cleaner.cancel()
            await asyncio.gather(self._cleaner, return_exceptions=True)
            self._cleaner = None
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        self._purge(True)

    async def on_unload(self):
        async with self._lock:
            await self._stop()

    def _job(self, request):
        job = self._jobs.get(request.match_info["job"])
        if not job or job["expires"] < time.monotonic():
            raise web.HTTPNotFound(text="Job expired")
        return job

    async def _page(self, request):
        self._job(request)
        return web.Response(text=PAGE, content_type="text/html")

    async def _api(self, request):
        job = self._job(request)
        action = request.match_info["action"]
        if action == "index":
            return web.json_response({"name": job["name"], "files": job["files"]})
        if action == "zip":
            # Bounded archive; memory response avoids deletion races during transfer.
            return web.Response(body=job["zip"].read_bytes(), content_type="application/zip",
                                headers={"Content-Disposition": 'attachment; filename="sources.zip"'})
        if action == "source":
            path = request.query.get("path", "")
            if path not in job["file_set"]:
                raise web.HTTPNotFound()
            with zipfile.ZipFile(job["zip"]) as z:
                if z.getinfo(path).file_size > self.MAX_SOURCE:
                    raise web.HTTPRequestEntityTooLarge(max_size=self.MAX_SOURCE, actual_size=z.getinfo(path).file_size)
                return web.Response(text=z.read(path).decode("utf-8", "replace"), content_type="text/plain")
        if action == "search":
            q = request.query.get("q", "").strip().casefold()
            if not q or len(q) > 100:
                raise web.HTTPBadRequest()
            hits, size = [], 0
            limited = False
            with zipfile.ZipFile(job["zip"]) as z:
                for path in job["files"]:
                    n = z.getinfo(path).file_size
                    if n > self.MAX_SOURCE:
                        limited = True
                        continue
                    if size + n > 8 * 1024 * 1024:
                        limited = True
                        break
                    size += n
                    for i, line in enumerate(z.read(path).decode("utf-8", "replace").splitlines(), 1):
                        if q in line.casefold():
                            hits.append({"path": path, "line": i, "text": line.strip()[:160]})
                            if len(hits) >= 100:
                                return web.json_response({"hits": hits, "limited": True})
            return web.json_response({"hits": hits, "limited": limited})
        raise web.HTTPNotFound()

    def _archive(self, path, output=False):
        names = set()
        files = []
        total = 0
        with zipfile.ZipFile(path) as z:
            entries = z.infolist()
            if len(entries) > 12000:
                raise ValueError("Too many archive entries")
            for x in entries:
                n = x.filename.rstrip("/")
                if not n or n.startswith("/") or "\\" in n or ":" in n or any(p in ("", ".", "..") for p in n.split("/")) or any(ord(c) < 32 for c in n) or len(n) > 500:
                    raise ValueError("Unsafe archive path")
                if n in names or stat.S_ISLNK(x.external_attr >> 16) or x.flag_bits & 1:
                    raise ValueError("Duplicate, symlink or encrypted archive entry")
                names.add(n)
                total += x.file_size
                if total > self.MAX_EXPANDED or x.file_size > 16 * 1024 * 1024:
                    raise ValueError("Archive expanded size limit")
                if not x.is_dir() and n.endswith(".java" if output else ".class"):
                    if not output:
                        with z.open(x) as stream:
                            if stream.read(4) != b"\xca\xfe\xba\xbe":
                                raise ValueError("Invalid class file")
                    files.append(n)
        if not files:
            raise ValueError("No Java sources" if output else "JAR contains no classes")
        return sorted(files)

    async def _decompile(self, message):
        if self._lock.locked():
            raise ValueError("Another job is running")
        async with self._lock:
            self._purge()
            if len(self._jobs) >= 3:
                raise ValueError("Maximum 3 active jobs; use .jdec clear")
            java = shutil.which("java")
            vf = Path(str(self.config["vineflower"])).expanduser().resolve()
            if not java or not vf.is_file():
                raise ValueError("Install Java 17+ and trusted Vineflower JAR first")
            reply = await message.get_reply_message()
            if not reply or not reply.document:
                raise ValueError("Ответь на .jar или .class файл")
            if getattr(reply, "noforwards", False) or getattr(await reply.get_chat(), "noforwards", False):
                raise ValueError("Protected media")
            name = str(reply.file.name or "")
            ext = Path(name).suffix.lower()
            if ext not in (".jar", ".class"):
                raise ValueError("Only .jar or .class; ZIP input disabled")
            size = reply.file.size or 0
            if not 0 < size <= self.MAX_INPUT:
                raise ValueError("File limit: 32 MiB")
            await self._start()
            temp = tempfile.TemporaryDirectory(prefix="mimijdec-")
            keep = False
            try:
                root = Path(temp.name)
                source = root / ("input" + ext)
                await reply.download_media(file=str(source))
                if not source.is_file() or not 0 < source.stat().st_size <= self.MAX_INPUT:
                    raise ValueError("Download failed or file too large")
                if ext == ".jar":
                    self._archive(source)
                else:
                    with source.open("rb") as f:
                        if f.read(4) != b"\xca\xfe\xba\xbe":
                            raise ValueError("Invalid class file")
                await utils.answer(message, "☕ <b>MiMi JDec</b> · Vineflower decompiling...")
                dest = root / "sources.zip"
                if ext == ".jar":
                    # Use an output archive, not extraction to a filesystem.
                    proc = await asyncio.create_subprocess_exec(java, "-Xmx512m", "-XX:ActiveProcessorCount=2",
                        "-jar", str(vf), "--file", "--skip-extra-files=true", "--thread-count=2",
                        str(source), str(dest), cwd=str(root), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                else:
                    # Wrap the class in an archive so the output layout is identical.
                    jar = root / "single.jar"
                    with zipfile.ZipFile(jar, "w", zipfile.ZIP_DEFLATED) as z:
                        z.write(source, "Input.class")
                    proc = await asyncio.create_subprocess_exec(java, "-Xmx512m", "-XX:ActiveProcessorCount=2",
                        "-jar", str(vf), "--file", "--skip-extra-files=true", "--thread-count=2",
                        str(jar), str(dest), cwd=str(root), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=180)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                    raise
                if proc.returncode or not dest.is_file() or dest.stat().st_size > 32 * 1024 * 1024:
                    raise ValueError("Vineflower failed or output too large")
                files = self._archive(dest, output=True)
                source.unlink()
                if ext == ".class":
                    jar.unlink()
                key = secrets.token_urlsafe(18)
                self._jobs[key] = {"temp": temp, "zip": dest, "name": name[:180], "files": files,
                                   "file_set": set(files), "expires": time.monotonic() + self.TTL}
                keep = True
                url = self._origin() + "/jdec/" + key
                await utils.answer(message, "✅ <b>MiMi JDec</b>\n" + html.escape(name[:180]) + "\nJava sources: " +
                    str(len(files)) + "\n<a href=\"" + html.escape(url, quote=True) +
                    "\">Open Web Viewer</a>\nLogin: <code>jdec</code> · password from config\nSession: 60 min")
            finally:
                if not keep:
                    temp.cleanup()

    @loader.owner
    async def jdeccmd(self, message):
        """Reply to JAR/CLASS | status | clear | stop | help."""
        if not message.out or message.sender_id != self._owner:
            return
        arg = (utils.get_args_raw(message) or "").strip().lower()
        try:
            if arg == "help":
                await utils.answer(message, "<b>MiMi JDec</b>\n<code>.jdec</code> reply to JAR/CLASS\n<code>.jdec status</code>\n<code>.jdec clear</code>\n<code>.jdec stop</code>\n<code>.config MiMiJDec</code>\nAuthorized analysis only. No ZIP input.")
            elif arg == "status":
                self._purge()
                await utils.answer(message, "<b>MiMi JDec</b>\nJava: " + ("OK" if shutil.which("java") else "Missing") +
                    "\nVineflower: " + ("OK" if Path(str(self.config["vineflower"])).is_file() else "Missing") +
                    "\nWeb: " + ("Running" if self._runner else "Stopped") + "\nJobs: " + str(len(self._jobs)))
            elif arg in ("stop", "clear"):
                async with self._lock:
                    if arg == "stop":
                        await self._stop()
                    else:
                        self._purge(True)
                await utils.answer(message, "✅ " + ("Web stopped; jobs cleared" if arg == "stop" else "Jobs cleared"))
            elif not arg:
                await self._decompile(message)
            else:
                raise ValueError("Unknown command: .jdec help")
        except Exception as exc:
            await utils.answer(message, "❌ <b>MiMi JDec:</b> " + html.escape(str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
