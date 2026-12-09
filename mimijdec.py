# meta developer: @hardst1ly
# requires: aiohttp
import asyncio
import contextlib
import os
import resource
import html
import re
import secrets
import shutil
import stat
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit, unquote

from aiohttp import web, ClientSession, ClientTimeout
from .. import loader, utils

__version__ = (2, 1, 1)

PAGE = r"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>MiMi JDec</title><style>
*{box-sizing:border-box}body{margin:0;background:#101318;color:#d3dae5;font:14px system-ui;height:100vh;display:flex;flex-direction:column}header{display:flex;align-items:center;gap:12px;padding:12px 18px;border-bottom:1px solid #2c3340;background:#171b22;flex-wrap:wrap}b{font-size:17px;color:#fff}.tag{color:#8cb9ff;font-size:12px}#status{color:#94a3b8;margin-left:auto}button,input{background:#202631;color:inherit;border:1px solid #343d4c;border-radius:6px;padding:8px;font:inherit}button{cursor:pointer}button:hover{background:#334155}main{display:flex;flex:1;min-height:0}aside{width:310px;min-width:180px;max-width:44vw;resize:horizontal;overflow:auto;border-right:1px solid #303744;padding:10px}aside input{width:100%;margin:5px 0}details{padding-left:12px}summary{cursor:pointer;color:#9bb1cd;padding:4px} .file{display:block;border:0;background:none;width:100%;text-align:left;font:13px monospace;overflow-wrap:anywhere;padding:5px}.file.active{background:#243a59;color:#a9d0ff}section{flex:1;min-width:0;display:flex;flex-direction:column}#tabs{display:flex;overflow:auto;background:#171b22;min-height:38px}#tabs button{border-radius:0;white-space:nowrap}#tabs .active{border-bottom:2px solid #60a5fa}#crumb{padding:9px;color:#9ca9bc;border-bottom:1px solid #303744;overflow-wrap:anywhere}#viewer{flex:1;overflow:auto;padding:12px 0;font:13px/1.65 ui-monospace,Consolas,monospace;white-space:pre;tab-size:4}.line{display:flex;min-width:max-content}.ln{display:inline-block;min-width:62px;color:#64748b;text-align:right;padding-right:18px;user-select:none}.kw{color:#c792ea}.str{color:#b5d99c}.num{color:#f0b479}.comment{color:#81909f}#hits{max-height:220px;overflow:auto}#hits button{display:block;width:100%;text-align:left;font-size:12px;overflow-wrap:anywhere}footer{padding:6px 12px;color:#94a3b8;border-top:1px solid #303744;font-size:12px}@media(max-width:600px){aside{width:38vw;min-width:120px}header{padding:8px}.ln{min-width:36px;padding-right:6px}}
</style></head><body><header><b>MiMi JDec</b><span class="tag">VINEFLOWER</span><input id="upload" type="file" accept=".jar,.class" hidden><button id="choose">Open JAR</button><button id="copy">Copy</button><button id="export">Export ZIP</button><span id="status">Loading...</span></header><main><aside><small>EXPLORER</small><input id="filter" placeholder="Filter classes"><input id="query" placeholder="Search source (Enter)" maxlength="100"><div id="hits"></div><div id="tree"></div></aside><section><div id="tabs"></div><div id="crumb">Select a class</div><div id="viewer"></div></section></main><footer>Static Java source viewer · read-only · local analysis</footer><script>
'use strict';
const $=x=>document.getElementById(x);
const api='/api/';
let files=[],tabs=[],current=null,content='',seq=0;
async function req(path,opts={}){const r=await fetch(api+path,{cache:'no-store',credentials:'same-origin',...opts});if(!r.ok)throw Error((await r.text()).slice(0,250)||'HTTP '+r.status);return r;}
async function login(){const token=location.hash.slice(1);if(!token)return;history.replaceState(null,'',location.pathname);await req('auth',{method:'POST',headers:{'X-JDec-Token':token}});}
async function refresh(){seq++;files=[];tabs=[];current=null;content='';$('viewer').replaceChildren();$('hits').replaceChildren();$('crumb').textContent='Select a class';drawTabs();const d=await(await req('index')).json();files=d.files;$('status').textContent=d.name+' · '+files.length+' sources';tree();if(files.length)openFile(files[0]);}
let busy=false;
async function upload(f){if(!f||busy)return;if(!/\.(jar|class)$/i.test(f.name)||f.size>32*1024*1024||!f.size){$('status').textContent='Choose JAR/CLASS ≤32 MiB';return;}busy=true;$('choose').disabled=true;$('export').disabled=true;$('status').textContent='Uploading / decompiling…';try{await req('upload',{method:'POST',headers:{'Content-Type':'application/octet-stream','X-JDec-Filename':encodeURIComponent(f.name),'X-JDec-Upload':'1'},body:f});await refresh();}catch(e){$('status').textContent=e.message;}finally{busy=false;$('choose').disabled=false;$('export').disabled=false;$('upload').value='';}}
$('choose').onclick=()=>$('upload').click();
$('upload').onchange=e=>upload(e.target.files[0]);
document.addEventListener('dragover',e=>e.preventDefault());document.addEventListener('drop',e=>{e.preventDefault();upload(e.dataTransfer.files[0]);});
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
(async()=>{try{await login();await refresh();}catch(e){$('status').textContent=e.message;}})();
</script></body></html>"""


@loader.tds
class MiMiJDecMod(loader.Module):
    """Private web viewer for authorized Java analysis."""
    strings = {"name": "MiMiJDec"}
    MAX_INPUT = 32 * 1024 * 1024
    MAX_EXPANDED = 128 * 1024 * 1024
    MAX_SOURCE = 1024 * 1024
    COOKIE_MAX_AGE = 365 * 24 * 3600

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("vineflower", "/data/runtime/jdec/vineflower.jar", "Trusted Vineflower JAR"),
            loader.ConfigValue("public_url", "", "Optional HTTPS origin; blank = Cloudflare Quick Tunnel"),
            loader.ConfigValue("port", 8877, "Local port", validator=loader.validators.Integer(minimum=1024, maximum=65535)),
        )
        self._lock = asyncio.Lock()
        self._upload_lock = asyncio.Lock()
        self._runner = None
        self._tunnel = None
        self._reader = None
        self._origin_url = ""
        self._token = ""
        self._session = ""
        self._job_data = None
        self._worker = None
        self._generation = 0
        self._health_id = ""
        self._last_probe = "Not checked"

    async def client_ready(self):
        self._owner = (await self._client.get_me()).id

    async def _auth(self, request, handler):
        try:
            if request.path in ("/", "/healthz") and request.method == "GET":
                response = await handler(request)
            elif request.path == "/api/auth" and request.method == "POST":
                response = await handler(request)
            elif not self._session or not secrets.compare_digest(request.cookies.get("jdec_session", "").encode(), self._session.encode()):
                response = web.Response(status=401, text="Session expired. Run .java start.")
            else:
                response = await handler(request)
        except web.HTTPException as exc:
            response = exc
        except Exception:
            response = web.Response(status=500, text="Operation failed")
        response.headers.update({
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        })
        return response

    async def _login(self, request):
        supplied = request.headers.get("X-JDec-Token", "")
        if not self._token or not secrets.compare_digest(supplied.encode(), self._token.encode()):
            raise web.HTTPUnauthorized(text="Link used or expired. Run .java start.")
        self._token = ""
        self._session = secrets.token_urlsafe(32)
        response = web.json_response({"ok": True})
        response.set_cookie("jdec_session", self._session, secure=True, httponly=True,
                            samesite="Strict", max_age=self.COOKIE_MAX_AGE, path="/")
        return response

    async def _health(self, request):
        return web.Response(text=self._health_id)

    async def _probe(self, url, attempts=1):
        async with ClientSession(timeout=ClientTimeout(total=5), trust_env=False) as client:
            for i in range(attempts):
                try:
                    async with client.get(url + "/healthz", allow_redirects=False) as response:
                        body = await response.content.read(256)
                        if response.status == 200 and body.decode("utf-8", "replace") == self._health_id:
                            self._last_probe = "HTTP 200 OK"
                            return True
                        self._last_probe = "HTTP " + str(response.status)
                        if response.status == 200:
                            self._last_probe += " (unexpected response)"
                except Exception as exc:
                    self._last_probe = type(exc).__name__ + ": " + str(exc)[:200]
                if i + 1 < attempts:
                    await asyncio.sleep(1)
        return False

    async def _page(self, request):
        return web.Response(text=PAGE, content_type="text/html")

    async def _read_tunnel(self, proc, ready):
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                found = re.search(rb"https://[a-z0-9-]+\.trycloudflare\.com\b", line)
                if found and not ready.done():
                    ready.set_result(found.group().decode("ascii"))
            if not ready.done():
                ready.set_exception(ValueError("Cloudflare tunnel exited; check provider network policy"))
        except asyncio.CancelledError:
            raise
        except Exception:
            if not ready.done():
                ready.set_exception(ValueError("Cloudflare tunnel output failed"))

    async def _start(self):
        if self._runner and (not self._tunnel or self._tunnel.returncode is None):
            if await self._probe(self._origin_url):
                return
            raise ValueError("Web is running but public URL is unreachable. Check .java status; use .java stop before restarting.")
        await self._stop()
        if not shutil.which("java") or not Path(str(self.config["vineflower"])).is_file():
            raise ValueError("Install Java and Vineflower first")
        origin = str(self.config["public_url"]).strip().rstrip("/")
        if origin:
            p = urlsplit(origin)
            if p.scheme != "https" or not p.hostname or p.username or p.password or p.path or p.query or p.fragment:
                raise ValueError("public_url must be an HTTPS origin")
        elif not shutil.which("cloudflared"):
            raise ValueError("cloudflared not installed; install official package inside Hikka")
        # Keep aiohttp's middleware marker on a plain function, independent of
        # Hikka's method wrappers. Health check does not depend on module handlers.
        @web.middleware
        async def middleware(request, handler):
            if request.path == "/healthz" and request.method == "GET":
                return web.Response(text=self._health_id, headers={"Cache-Control": "no-store"})
            return await self._auth(request, handler)
        async def health(request):
            return web.Response(text=self._health_id, headers={"Cache-Control": "no-store"})
        app = web.Application(middlewares=[middleware], client_max_size=self.MAX_INPUT)
        self._health_id = secrets.token_hex(16)
        app.router.add_get("/", self._page)
        app.router.add_get("/healthz", health)
        app.router.add_post("/api/auth", self._login)
        app.router.add_post("/api/upload", self._upload)
        app.router.add_get("/api/{action}", self._api)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
        await runner.setup()
        self._runner = runner
        try:
            await web.TCPSite(runner, "127.0.0.1", self.config["port"]).start()
            if not await self._probe("http://127.0.0.1:" + str(self.config["port"]), attempts=3):
                raise ValueError("Local HTTP: " + self._last_probe)
            if not origin:
                self._tunnel = await asyncio.create_subprocess_exec(
                    shutil.which("cloudflared"), "tunnel", "--no-autoupdate",
                    "--url", "http://127.0.0.1:" + str(self.config["port"]),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                ready = asyncio.get_running_loop().create_future()
                self._reader = asyncio.create_task(self._read_tunnel(self._tunnel, ready))
                origin = await asyncio.wait_for(ready, 35)
            if not await self._probe(origin, attempts=8):
                raise ValueError("Public HTTPS: " + self._last_probe + ". Check hosting/tunnel logs and network policy.")
            self._origin_url = origin
        except BaseException:
            await self._stop()
            raise

    async def _stop(self):
        self._token = self._session = self._origin_url = ""
        self._generation += 1
        if self._tunnel:
            if self._tunnel.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self._tunnel.terminate()
                try:
                    await asyncio.wait_for(self._tunnel.wait(), 5)
                except asyncio.TimeoutError:
                    self._tunnel.kill()
                    await self._tunnel.wait()
            self._tunnel = None
        if self._reader:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            self._reader = None
        if self._worker and not self._worker.done():
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        self._clear()

    def _clear(self):
        if self._job_data:
            self._job_data["temp"].cleanup()
            self._job_data = None

    async def on_unload(self):
        async with self._lock:
            await self._stop()

    async def _api(self, request):
        job = self._job_data
        action = request.match_info["action"]
        if action == "index":
            return web.json_response({"name": job["name"], "files": job["files"]} if job else {"name": "Drop a JAR or CLASS", "files": []})
        if not job:
            raise web.HTTPNotFound(text="Upload a file first")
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

    @staticmethod
    def _limits():
        resource.setrlimit(resource.RLIMIT_FSIZE, (40 * 1024 * 1024, 40 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    async def _upload(self, request):
        if request.headers.get("X-JDec-Upload") != "1":
            raise web.HTTPForbidden()
        if self._upload_lock.locked():
            raise web.HTTPConflict(text="Another upload is running")
        name = unquote(request.headers.get("X-JDec-Filename", ""))[:180]
        ext = Path(name).suffix.lower()
        if ext not in (".jar", ".class"):
            raise web.HTTPBadRequest(text="Only JAR and CLASS")
        if request.content_length is not None and not 0 < request.content_length <= self.MAX_INPUT:
            raise web.HTTPBadRequest(text="File limit: 32 MiB")
        async with self._upload_lock:
            generation = self._generation
            self._worker = asyncio.current_task()
            temp = tempfile.TemporaryDirectory(prefix="mimijdec-")
            keep = False
            proc = None
            try:
                root = Path(temp.name)
                source = root / ("input" + ext)
                size = 0
                with source.open("wb") as stream:
                    async for chunk in request.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > self.MAX_INPUT:
                            raise ValueError("File limit: 32 MiB")
                        stream.write(chunk)
                if not size:
                    raise ValueError("Empty file")
                if ext == ".jar":
                    self._archive(source)
                else:
                    with source.open("rb") as stream:
                        if stream.read(4) != b"\xca\xfe\xba\xbe":
                            raise ValueError("Invalid class")
                    jar = root / "single.jar"
                    with zipfile.ZipFile(jar, "w", zipfile.ZIP_DEFLATED) as z:
                        z.write(source, "Input.class")
                    source = jar
                dest = root / "sources.zip"
                proc = await asyncio.create_subprocess_exec(shutil.which("java"), "-Xmx512m",
                    "-XX:ActiveProcessorCount=2", "-jar", str(Path(str(self.config["vineflower"])).resolve()),
                    "--file", "--skip-extra-files=true", "--thread-count=2", str(source), str(dest),
                    cwd=str(root), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root),
                         "LANG": "C.UTF-8"}, preexec_fn=self._limits)
                await asyncio.wait_for(proc.wait(), 180)
                if proc.returncode or not dest.is_file() or dest.stat().st_size > self.MAX_INPUT:
                    raise ValueError("Vineflower failed or output too large")
                files = self._archive(dest, output=True)
                if generation != self._generation or not self._session:
                    raise ValueError("Session closed")
                for p in (root / "input.jar", root / "input.class", root / "single.jar"):
                    if p.exists():
                        p.unlink()
                self._clear()
                self._job_data = {"temp": temp, "zip": dest, "name": name, "files": files, "file_set": set(files)}
                keep = True
                return web.json_response({"ok": True, "count": len(files)})
            except (ValueError, zipfile.BadZipFile, asyncio.TimeoutError) as exc:
                raise web.HTTPBadRequest(text=str(exc) or "Decompilation timeout")
            finally:
                if proc and proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
                if not keep:
                    temp.cleanup()
                self._worker = None

    @loader.owner
    async def javacmd(self, message):
        """start | stop | status | clear"""
        if not message.out or message.sender_id != self._owner:
            return
        action = (utils.get_args_raw(message) or "help").strip().lower()
        try:
            async with self._lock:
                if action == "start":
                    await self._start()
                    self._token = secrets.token_urlsafe(32)
                    self._session = ""
                    self._generation += 1
                    url = self._origin_url + "/#" + self._token
                    await message.edit("☕ <b>MiMi JDec</b>\n<a href=\"" + html.escape(url, quote=True) +
                        "\">Open Java Studio</a>\nОдноразовая ссылка · доступ до .java stop\nЗагрузи JAR в браузере.\n"
                        "Не пересылай ссылку. <code>.java stop</code> — закрыть.", parse_mode="html", link_preview=False)
                elif action == "stop":
                    await self._stop()
                    await utils.answer(message, "✅ Web stopped. Access revoked.")
                elif action == "clear":
                    if self._upload_lock.locked():
                        raise ValueError("Upload running")
                    self._clear()
                    await utils.answer(message, "✅ Project cleared")
                elif action == "status":
                    running = bool(self._runner and (not self._tunnel or self._tunnel.returncode is None))
                    local_ok = bool(self._runner and await self._probe("http://127.0.0.1:" + str(self.config["port"])))
                    public_ok = bool(running and self._origin_url and await self._probe(self._origin_url))
                    await utils.answer(message, "☕ <b>MiMi JDec</b>\nWeb: " + ("Running" if running else "Stopped") +
                        "\nLocal HTTP: " + ("OK" if local_ok else "Unavailable") +
                        "\nPublic HTTPS: " + ("OK" if public_ok else "Unavailable") +
                        "\nJava: " + ("OK" if shutil.which("java") else "Missing") +
                        "\nVineflower: " + ("OK" if Path(str(self.config["vineflower"])).is_file() else "Missing") +
                        "\nLast probe: " + html.escape(self._last_probe) +
                        "\nCloudflared: " + ("OK" if shutil.which("cloudflared") else "Missing") +
                        "\nProject: " + ("Loaded" if self._job_data else "Empty"))
                else:
                    await utils.answer(message, "<b>MiMi JDec</b>\n<code>.java start</code> — web\n<code>.java stop</code> — close\n<code>.java status</code> — status\n<code>.java clear</code> — clear project")
        except Exception as exc:
            await utils.answer(message, "❌ <b>MiMi JDec:</b> " + html.escape(str(exc) if isinstance(exc, ValueError) else type(exc).__name__))

    @loader.owner
    async def jdeccmd(self, message):
        """Alias for .java."""
        await self.javacmd(message)
