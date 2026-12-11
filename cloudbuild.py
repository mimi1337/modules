# meta developer: @hardst1ly
# requires: aiohttp
import asyncio
import base64
import html
import importlib
import json
import re
import secrets
import time
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp
from .. import loader, utils


@loader.tds
class CloudBuildMod(loader.Module):
    """Управление сборками своих проектов через GitHub Actions."""
    strings = {"name": "CloudBuild"}
    VERSION = "1.2.0"
    API = "https://api.github.com"
    INTERVAL = 5
    MAX_FILE = 100 * 1024 * 1024
    MAX_TOTAL = 200 * 1024 * 1024

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("token", "", "Fine-grained GitHub PAT: Actions read/write, Contents read для своих репозиториев.",
                               validator=loader.validators.Hidden()),
            loader.ConfigValue("auto_download", True, "Отправлять артефакты в чат запуска после успеха.",
                               validator=loader.validators.Boolean()),
        )
        self._tasks = {}
        self._menus = {}
        self._lock = asyncio.Lock()
        self._download_lock = asyncio.Lock()

    async def client_ready(self):
        self._owner = (await self._client.get_me()).id

    async def on_unload(self):
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
        self._menus.clear()

    def _headers(self):
        token = self.config["token"].strip()
        if not token:
            raise ValueError("Укажи token в .config CloudBuild")
        return {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2026-03-10"}

    async def _api(self, method, path, payload=None):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as http:
            async with http.request(method, self.API + path, headers=self._headers(),
                                    json=payload, allow_redirects=False) as r:
                if r.status == 204 or r.status == 202:
                    return {}
                if r.status not in (200, 201):
                    raise ValueError("GitHub HTTP {}. Проверь права токена, workflow и лимиты.".format(r.status))
                data = bytearray()
                async for chunk in r.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > 4 * 1048576:
                        raise ValueError("Ответ GitHub слишком большой")
                return json.loads(data)

    @staticmethod
    def _repo(value):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", value):
            raise ValueError("Репозиторий: owner/repo")
        if value.split("/")[1] in (".", ".."):
            raise ValueError("Некорректный репозиторий")
        return value

    async def _choose_menu(self, message, repo):
        info = await self._api("GET", "/repos/" + repo)
        if not (info.get("permissions") or {}).get("push"):
            raise ValueError("Нужен доступ на запись к своему репозиторию")
        ref = str(info.get("default_branch") or "main")
        data = await self._api("GET", "/repos/" + repo + "/actions/workflows?per_page=100")
        choices = {}
        for w in data.get("workflows", []):
            if w.get("state") != "active":
                continue
            name = str(w.get("name") or w.get("path") or "")[:100]
            label = (name + " " + str(w.get("path", ""))).lower()
            if re.search(r"deploy|publish|release|security|codeql|dependabot|cleanup|delete|destroy", label):
                continue
            if not re.search(r"build|compile|package|сборк|билд|компиляц", label):
                continue
            wid = str(int(w["id"]))
            choices[wid] = name
            if len(choices) >= 20:
                break
        if not choices:
            raise ValueError("Не найдено активных build workflows. Можно указать имя YAML: .build " + repo + " build.yml")
        key = self._key(message)
        now = time.monotonic()
        self._menus = {k: v for k, v in self._menus.items() if v["expires"] > now and k != key}
        while len(self._menus) >= 30:
            self._menus.pop(next(iter(self._menus)))
        nonce = secrets.token_hex(12)
        self._menus[key] = {"nonce": nonce, "expires": now + 600, "choices": choices,
                            "repo": repo, "ref": ref, "chat": message.chat_id,
                            "topic": self._topic(message)}
        rows = []
        for wid, name in choices.items():
            emoji = "🪟" if re.search(r"windows|win64|win32", name, re.I) else "🐧" if re.search(r"linux|ubuntu", name, re.I) else "🛠"
            rows.append([{"text": emoji + " " + name[:55], "callback": self._menu_build,
                          "args": (key, nonce, wid)}])
        rows.append([{"text": "❌ Отмена", "callback": self._menu_build, "args": (key, nonce, "")}])
        try:
            form = await self.inline.form(
                text="☁️ <b>CloudBuild</b>\n\n📁 <code>" + html.escape(repo) +
                     "</code>\n🌿 Ветка: <code>" + html.escape(ref) +
                     "</code>\n\nВыбери сборку. Запуск только после нажатия.",
                message=message, reply_markup=rows, force_me=True, ttl=600)
        except Exception:
            form = False
        if not form:
            self._menus.pop(key, None)
            await self._send(message.chat_id, self._topic(message),
                             "Inline-меню недоступно. Выбери сборку командой:\n" +
                             "\n".join(".build " + repo + " " + wid + " — " + name for wid, name in choices.items()))

    async def _menu_build(self, call, key, nonce, wid):
        if getattr(getattr(call, "from_user", None), "id", None) != self._owner:
            await call.answer("Только владелец", show_alert=True)
            return
        # A form can be consumed exactly once; replacing it invalidates old buttons.
        async with self._lock:
            menu = self._menus.get(key)
            if not menu or menu["nonce"] != nonce or menu["expires"] <= time.monotonic():
                await call.answer("Меню устарело. Введи .build ещё раз", show_alert=True)
                return
            if wid and wid not in menu["choices"]:
                await call.answer("Неизвестная сборка", show_alert=True)
                return
            old = self._tasks.get(key)
            if wid and old and not old.done():
                await call.answer("В этом чате уже идёт сборка", show_alert=True)
                return
            self._menus.pop(key, None)
            try:
                await call.answer("Запускаю…" if wid else "Отменено")
            except Exception:
                pass
            if not wid:
                await call.edit("❌ CloudBuild: выбор отменён", reply_markup=[])
                return
            repo, ref, name = menu["repo"], menu["ref"], menu["choices"][wid]
            try:
                await call.edit("☁️ <b>CloudBuild</b>\nЗапускаю " + html.escape(name) + "…", reply_markup=[])
            except Exception:
                pass
            try:
                data = await self._api("POST", "/repos/" + repo + "/actions/workflows/" + wid + "/dispatches", {"ref": ref})
                if not data.get("workflow_run_id"):
                    raise ValueError("GitHub принял запрос без ID. Проверь https://github.com/" + repo + "/actions; не запускай повторно вслепую.")
                item = {"name": name, "repo": repo, "run": int(data["workflow_run_id"])}
                self._remember(key, item)
                self._start_watch_at(key, item, menu["chat"], menu["topic"])
                result = "✅ Запущено: " + name + "\nПроверка статуса каждые 5 сек."
            except Exception as exc:
                result = "❌ CloudBuild: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
            try:
                await call.edit(html.escape(result), reply_markup=[])
            except Exception:
                await self._send(menu["chat"], menu["topic"], result)

    async def _discover(self, repo, requested=None):
        info = await self._api("GET", "/repos/" + repo)
        if not (info.get("permissions") or {}).get("push"):
            raise ValueError("Нужен доступ на запись к своему репозиторию")
        ref = str(info.get("default_branch") or "main")
        base = "/repos/" + repo
        if requested and requested not in ("windows", "linux"):
            if not re.fullmatch(r"[0-9]+|[A-Za-z0-9_.-]+\.ya?ml", requested):
                raise ValueError("Укажи ID или имя workflow-файла")
            w = await self._api("GET", base + "/actions/workflows/" + quote(requested, safe=""))
            if w.get("state") != "active":
                raise ValueError("Workflow отключён")
            return ref, str(w["id"]), str(w.get("name") or requested)
        importlib.invalidate_caches()
        try:
            yaml = importlib.import_module("yaml")
        except ImportError:
            raise ValueError("PyYAML недоступен. Можно указать имя workflow явно: .build " + repo + " build.yml")
        listing = await self._api("GET", base + "/actions/workflows?per_page=100")
        candidates = []
        skipped = []
        errors = []
        for w in listing.get("workflows", [])[:100]:
            if w.get("state") != "active":
                continue
            wid = str(w["id"])
            path = str(w.get("path", ""))
            name = str(w.get("name") or path)
            if not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", path):
                continue
            label = (name + " " + path).lower()
            if requested and requested not in label:
                continue
            if re.search(r"deploy|publish|release|security|codeql|dependabot|cleanup|delete", label):
                continue
            try:
                obj = await self._api("GET", base + "/contents/" + quote(path, safe="/") + "?ref=" + quote(ref, safe=""))
                if not obj.get("content"):
                    raise ValueError("API не вернул содержимое YAML")
                raw = base64.b64decode(obj["content"])
                if len(raw) > 131072:
                    continue
                doc = yaml.safe_load(raw)
                if not isinstance(doc, dict):
                    continue
                trigger = doc.get("on", doc.get(True))
                if isinstance(trigger, dict):
                    if "workflow_dispatch" not in trigger:
                        continue
                    inputs = (trigger.get("workflow_dispatch") or {}).get("inputs", {})
                    if any(isinstance(v, dict) and v.get("required") and "default" not in v for v in inputs.values()):
                        skipped.append(name)
                        continue
                elif not (trigger == "workflow_dispatch" or isinstance(trigger, list) and "workflow_dispatch" in trigger):
                    continue
                jobs = doc.get("jobs") or {}
                if not isinstance(jobs, dict):
                    continue
                job_labels = " ".join(str(k) + " " + str(v.get("name", "")) for k, v in jobs.items() if isinstance(v, dict))
                if re.search(r"deploy|publish|release|destroy", job_labels, re.I):
                    continue
                if not re.search(r"build|compile|package|сборк|билд|компиляц", label + " " + job_labels, re.I):
                    continue
                candidates.append((wid, name))
            except (ValueError, TypeError, AttributeError, yaml.YAMLError) as exc:
                errors.append(name[:80] + ": " + (str(exc)[:150] if isinstance(exc, ValueError) else type(exc).__name__))
                continue
        if not candidates:
            raise ValueError("Не найден подходящий workflow. " + ("Ошибки чтения: " + "; ".join(errors[:4]) if errors else "Проверь workflow_dispatch и Contents: Read.") + (" Требуют inputs: " + ", ".join(skipped)[:200] if skipped else "") + "\nМожно выбрать файл явно: .build " + repo + " ИМЯ.yml")
        if len(candidates) > 1 and not requested:
            windows = [c for c in candidates if re.search(r"windows|win64|win32", c[1], re.I)]
            if len(windows) == 1:
                return ref, windows[0][0], windows[0][1]
        if len(candidates) > 1:
            raise ValueError("Несколько сборок. Выбери одну командой .build " + repo + " ID:\n" + "\n".join(i + " · " + n[:100] for i, n in candidates[:15]))
        return ref, candidates[0][0], candidates[0][1]

    @staticmethod
    def _topic(message):
        r = getattr(message, "reply_to", None)
        if getattr(r, "forum_topic", False):
            return getattr(r, "reply_to_top_id", None) or getattr(r, "reply_to_msg_id", None)
        return None

    def _key(self, message):
        return "{}:{}".format(message.chat_id, self._topic(message) or 0)

    def _projects(self):
        return self.get("projects_v1", {}) or {}

    def _current(self, key):
        item = (self.get("runs_v1", {}) or {}).get(key)
        if not item:
            raise ValueError("В этом чате ещё нет сборки. .build start NAME или .build attach NAME RUN_ID")
        return item

    def _remember(self, key, item):
        runs = self.get("runs_v1", {}) or {}
        runs[key] = item
        while len(runs) > 50:
            runs.pop(next(iter(runs)))
        self.set("runs_v1", runs)

    @staticmethod
    def _runpath(item):
        return "/repos/{}/actions/runs/{}".format(item["repo"], int(item["run"]))

    async def _send(self, chat, topic, text):
        return await self._client.send_message(chat, text, reply_to=topic, parse_mode=None, link_preview=False)

    async def _report(self, item):
        base = self._runpath(item)
        run = await self._api("GET", base)
        jobs = await self._api("GET", base + "/jobs?per_page=30&filter=latest")
        lines = ["☁️ CloudBuild · " + item["name"],
                 "{} · #{} · {}".format(item["repo"], item["run"], run.get("head_branch", "")),
                 "Статус: " + str(run.get("conclusion") or run.get("status") or "?"), ""]
        all_jobs = jobs.get("jobs", [])
        steps = [step for j in all_jobs for step in j.get("steps", [])]
        if steps:
            done = sum(step.get("status") == "completed" for step in steps)
            bars = int(10 * done / len(steps))
            lines.append("{}{} · {}/{} известных шагов".format("█" * bars, "░" * (10 - bars), done, len(steps)))
        for j in all_jobs[:8]:
            state = j.get("conclusion") or j.get("status")
            symbol = "✅" if state == "success" else "❌" if state in ("failure", "cancelled", "timed_out") else "⏭" if state == "skipped" else "⏳" if state == "in_progress" else "▫️"
            lines.append("{} {} · {}".format(symbol, str(j.get("name", ""))[:90], state))
            if state == "in_progress":
                for step in j.get("steps", []):
                    if step.get("status") == "in_progress":
                        lines.append("   ↳ " + str(step.get("name", ""))[:100])
                        break
        lines.append("https://github.com/{}/actions/runs/{}".format(item["repo"], item["run"]))
        return run, "\n".join(lines)

    async def _file(self, path, target, limit):
        # Never send the PAT to the signed storage URL.
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as http:
            async with http.get(self.API + path, headers=self._headers(), allow_redirects=False) as r:
                if r.status != 302:
                    raise ValueError("Скачивание GitHub: HTTP {}".format(r.status))
                url = r.headers.get("Location", "")
            p = urlsplit(url)
            host = p.hostname or ""
            allowed = (host.endswith(".blob.core.windows.net") or
                       host.endswith(".actions.githubusercontent.com") or
                       host.endswith(".githubusercontent.com"))
            if p.scheme != "https" or not allowed or p.username or p.password or p.port not in (None, 443):
                raise ValueError("Неподдерживаемый адрес хранилища GitHub")
            async with http.get(url, allow_redirects=False) as r:
                if r.status != 200:
                    raise ValueError("Хранилище GitHub: HTTP {}".format(r.status))
                size = 0
                with target.open("xb") as out:
                    async for chunk in r.content.iter_chunked(65536):
                        size += len(chunk)
                        if size > limit:
                            raise ValueError("Превышен лимит скачивания")
                        out.write(chunk)
                return size

    async def _artifacts(self, item, chat, topic):
        async with self._download_lock:
            result = await self._api("GET", self._runpath(item) + "/artifacts?per_page=30")
            total = 0
            count = 0
            for a in result.get("artifacts", [])[:10]:
                if a.get("expired"):
                    continue
                size = int(a.get("size_in_bytes") or 0)
                if size > self.MAX_FILE or total + size > self.MAX_TOTAL:
                    await self._send(chat, topic, "⚠️ Пропущен крупный артефакт: " + str(a.get("name", ""))[:100])
                    continue
                name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(a.get("name", "artifact")))[:90].strip(".") or "artifact"
                aid = int(a["id"])
                with tempfile.TemporaryDirectory(prefix="cloudbuild-") as d:
                    target = Path(d) / ("{}-{}.zip".format(name, aid))
                    total += await self._file("/repos/{}/actions/artifacts/{}/zip".format(item["repo"], aid),
                                              target, min(self.MAX_FILE, self.MAX_TOTAL - total))
                    await self._client.send_file(chat, str(target), force_document=True, reply_to=topic)
                    count += 1
            await self._send(chat, topic, "📦 CloudBuild: отправлено архивов — {}".format(count))

    async def _watch(self, item, chat, topic, expected_attempt=1):
        status_message = None
        previous = ""
        failures = 0
        try:
            for _ in range(max(1, 7200 // self.INTERVAL)):
                try:
                    run, report = await self._report(item)
                    if report != previous:
                        if status_message is None:
                            status_message = await self._send(chat, topic, report)
                        else:
                            try:
                                await status_message.edit(report, parse_mode=None, link_preview=False)
                            except Exception:
                                status_message = await self._send(chat, topic, report)
                        previous = report
                    if run.get("status") == "completed" and int(run.get("run_attempt") or 1) >= expected_attempt:
                        if run.get("conclusion") == "success" and self.config["auto_download"]:
                            try:
                                await self._artifacts(item, chat, topic)
                            except Exception:
                                await self._send(chat, topic, "⚠️ Сборка успешна, скачивание не завершено. .build download")
                        return
                    failures = 0
                except Exception as exc:
                    failures += 1
                    if failures >= 3:
                        raise exc
                await asyncio.sleep(self.INTERVAL)
            await self._send(chat, topic, "⏳ Мониторинг остановлен через 2 часа. .build status")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._send(chat, topic, "❌ CloudBuild: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__))

    def _start_watch(self, key, item, message, attempt=1):
        self._start_watch_at(key, item, message.chat_id, self._topic(message), attempt)

    def _start_watch_at(self, key, item, chat, topic, attempt=1):
        old = self._tasks.get(key)
        if old and not old.done():
            old.cancel()
        self._tasks = {k: t for k, t in self._tasks.items() if not t.done() and k != key}
        self._tasks[key] = asyncio.ensure_future(self._watch(item, chat, topic, attempt))

    @loader.owner
    async def buildcmd(self, message):
        """add NAME OWNER/REPO [WORKFLOW] [REF] | workflows NAME | start NAME | list | status | logs | cancel | retry | download."""
        if not message.out or message.sender_id != self._owner:
            return
        args = (utils.get_args_raw(message) or "").strip().split()
        action = args[0].lower() if args else "help"
        key = self._key(message)
        try:
            async with self._lock:
                projects = self._projects()
                if args and ("/" in args[0]) and len(args) <= 2:
                    target = args[0]
                    if target.startswith("https://github.com/"):
                        parsed = urlsplit(target)
                        if parsed.netloc != "github.com":
                            raise ValueError("Нужна ссылка github.com")
                        target = parsed.path.strip("/")
                        if target.endswith("/actions"):
                            target = target[:-len("/actions")]
                    if target.endswith(".git"):
                        target = target[:-4]
                    repo = self._repo(target)
                    old = self._tasks.get(key)
                    if old and not old.done():
                        raise ValueError("В этом чате уже идёт мониторинг. .build status или .build unwatch")
                    if len(args) == 1:
                        await self._choose_menu(message, repo)
                        return
                    self._menus.pop(key, None)
                    await utils.answer(message, "🔎 CloudBuild: ищу сборку…")
                    ref, workflow, name = await self._discover(repo, args[1])
                    data = await self._api("POST", "/repos/" + repo + "/actions/workflows/" + workflow + "/dispatches", {"ref": ref})
                    if not data.get("workflow_run_id"):
                        raise ValueError("GitHub принял запрос без ID. Проверь Actions: " + "https://github.com/" + repo + "/actions. Не запускай повторно вслепую.")
                    item = {"name": name[:100], "repo": repo, "run": int(data["workflow_run_id"])}
                    self._remember(key, item)
                    self._start_watch(key, item, message)
                    out = "✅ Запущено: " + html.escape(name[:100]) + " · " + html.escape(ref) + "\nОбновление каждые 5 сек."
                elif action == "add" and 3 <= len(args) <= 5:
                    name, repo = args[1].lower(), self._repo(args[2])
                    if not re.fullmatch(r"[a-z0-9_-]{1,40}", name):
                        raise ValueError("NAME: латиница, цифры, _ или -")
                    if len(projects) >= 30 and name not in projects:
                        raise ValueError("Максимум 30 проектов")
                    if name in projects:
                        raise ValueError("Имя уже занято. .build remove NAME")
                    info = await self._api("GET", "/repos/" + repo)
                    ref = args[4] if len(args) == 5 else str(info.get("default_branch") or "main")
                    workflow = args[3] if len(args) >= 4 else ""
                    if workflow and not re.fullmatch(r"(?:[0-9]+|[A-Za-z0-9_.-]+\.ya?ml)", workflow):
                        raise ValueError("Укажи ID или имя workflow-файла")
                    if workflow:
                        w = await self._api("GET", "/repos/{}/actions/workflows/{}".format(repo, quote(workflow, safe="")))
                        workflow = str(w["id"])
                    projects[name] = {"repo": repo, "workflow": workflow, "ref": ref}
                    self.set("projects_v1", projects)
                    out = "✅ Проект добавлен: " + name + ". .build workflows " + name
                elif action == "list" and len(args) == 1:
                    out = "☁️ <b>CloudBuild</b>\n" + ("\n".join(html.escape("{} · {} · {}".format(n, p["repo"], p["ref"])) for n, p in projects.items()) or "Нет проектов")
                elif action == "remove" and len(args) == 2:
                    if projects.pop(args[1].lower(), None) is None:
                        raise ValueError("Проект не найден")
                    self.set("projects_v1", projects)
                    out = "✅ Проект удалён из списка (репозиторий не изменён)"
                elif action in ("workflows", "set", "start", "attach") or (len(args) == 1 and action in projects):
                    if action in projects and len(args) == 1:
                        name = action
                        action = "start"
                    elif len(args) >= 2:
                        name = args[1].lower()
                    else:
                        raise ValueError("Укажи имя проекта")
                    p = projects.get(name)
                    if not p:
                        raise ValueError("Проект не найден")
                    base = "/repos/" + p["repo"]
                    if action == "workflows" and len(args) == 2:
                        data = await self._api("GET", base + "/actions/workflows?per_page=50")
                        out = "<b>Workflows</b>\n" + "\n".join(html.escape("{} · {} · {}".format(w["id"], w.get("name", ""), w.get("state", ""))) for w in data.get("workflows", [])) + "\n<code>.build set " + html.escape(name) + " ID</code>"
                    elif action == "set" and len(args) in (3, 4):
                        if not re.fullmatch(r"[0-9]+|[A-Za-z0-9_.-]+\.ya?ml", args[2]):
                            raise ValueError("Некорректный workflow")
                        w = await self._api("GET", base + "/actions/workflows/" + quote(args[2], safe=""))
                        p["workflow"] = str(w["id"])
                        if len(args) == 4:
                            p["ref"] = args[3]
                        self.set("projects_v1", projects)
                        out = "✅ Workflow настроен"
                    elif action in ("start", "attach"):
                        if action == "start":
                            if not p["workflow"]:
                                raise ValueError("Выбери workflow: .build workflows " + name)
                            data = await self._api("POST", base + "/actions/workflows/" + p["workflow"] + "/dispatches",
                                                   {"ref": p["ref"]})
                            if not data.get("workflow_run_id"):
                                raise ValueError("Запрос принят, но ID не получен. Проверь Actions и используй .build attach NAME RUN_ID. Не запускай повторно вслепую.")
                            rid = int(data["workflow_run_id"])
                        else:
                            if len(args) != 3 or not args[2].isdigit():
                                raise ValueError(".build attach NAME RUN_ID")
                            rid = int(args[2])
                            await self._api("GET", base + "/actions/runs/" + str(rid))
                        item = {"name": name, "repo": p["repo"], "run": rid}
                        self._remember(key, item)
                        self._start_watch(key, item, message)
                        out = "✅ Сборка #{} подключена. Статус и артефакты — в этом чате.".format(rid)
                    else:
                        raise ValueError("Неверные аргументы")
                elif action in ("status", "logs", "cancel", "retry", "download", "unwatch") and len(args) == 1:
                    item = self._current(key)
                    path = self._runpath(item)
                    if action == "status":
                        _, report = await self._report(item)
                        out = html.escape(report)
                    elif action == "cancel":
                        await self._api("POST", path + "/cancel")
                        out = "✅ Запрошена отмена"
                    elif action == "retry":
                        run = await self._api("GET", path)
                        if run.get("status") != "completed":
                            raise ValueError("Сборка ещё не завершена")
                        attempt = int(run.get("run_attempt") or 1) + 1
                        await self._api("POST", path + "/rerun")
                        self._start_watch(key, item, message, attempt)
                        out = "✅ Повторная сборка запрошена"
                    elif action == "unwatch":
                        task = self._tasks.pop(key, None)
                        if task:
                            task.cancel()
                        out = "✅ Мониторинг остановлен, сборка GitHub продолжится"
                    elif action == "download":
                        await self._artifacts(item, message.chat_id, self._topic(message))
                        return
                    else:
                        with tempfile.TemporaryDirectory(prefix="cloudbuild-logs-") as d:
                            target = Path(d) / ("logs-{}.zip".format(item["run"]))
                            await self._file(path + "/logs", target, 30 * 1048576)
                            await self._client.send_file(message.chat_id, str(target), force_document=True, reply_to=self._topic(message))
                        out = "✅ Логи отправлены в текущий чат"
                else:
                    out = ("☁️ <b>CloudBuild v1.2</b>\n"
                           "<code>.build OWNER/REPO</code> — меню выбора сборки\n"
                           "<code>.build https://github.com/OWNER/REPO</code>\n"
                           "<code>.build OWNER/REPO windows</code> / <code>linux</code> — платформа\n"
                           "<code>.build OWNER/REPO ID</code> или имя YAML — прямой выбор\n"
                           "<code>.build add NAME OWNER/REPO [WORKFLOW] [REF]</code>\n"
                           "<code>.build workflows NAME</code>\n<code>.build set NAME ID [REF]</code>\n"
                           "<code>.build start NAME</code> / <code>.build NAME</code>\n"
                           "<code>.build attach NAME RUN_ID</code>\n"
                           "<code>.build list</code> / <code>.build remove NAME</code>\n"
                           "<code>.build status</code> · <code>.build logs</code>\n"
                           "<code>.build cancel</code> · <code>.build retry</code>\n"
                           "<code>.build download</code> · <code>.build unwatch</code>\n\n"
                           "Токен: .config CloudBuild. Используй свои репозитории и доверенные workflows. "
                           "Сборки могут расходовать квоту Actions. Артефакты и логи увидят участники чата; не публикуй приватные данные. "
                           "ZIP до 100 МиБ; мониторинг до 2 часов. При перезапуске модуля мониторинг останавливается.")
            await utils.answer(message, out)
        except Exception as exc:
            await utils.answer(message, "❌ CloudBuild: " + html.escape(str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
