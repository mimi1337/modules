# meta developer: @hardst1ly
# requires: aiohttp
import asyncio
import html
import json
import re
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp
from .. import loader, utils


@loader.tds
class CloudBuildMod(loader.Module):
    """Управление сборками своих проектов через GitHub Actions."""
    strings = {"name": "CloudBuild"}
    VERSION = "1.0.0"
    API = "https://api.github.com"
    MAX_FILE = 100 * 1024 * 1024
    MAX_TOTAL = 200 * 1024 * 1024

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("token", "", "Fine-grained GitHub PAT: Actions read/write для своих репозиториев.",
                               validator=loader.validators.Hidden()),
            loader.ConfigValue("auto_download", True, "Отправлять артефакты в чат запуска после успеха.",
                               validator=loader.validators.Boolean()),
            loader.ConfigValue("interval", 20, "Интервал проверки статуса (сек).",
                               validator=loader.validators.Integer(minimum=15, maximum=120)),
        )
        self._tasks = {}
        self._lock = asyncio.Lock()
        self._download_lock = asyncio.Lock()

    async def client_ready(self):
        self._owner = (await self._client.get_me()).id

    async def on_unload(self):
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()

    def _headers(self):
        token = self.config["token"].strip()
        if not token:
            raise ValueError("Укажи token в .config CloudBuild")
        return {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"}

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
        for j in jobs.get("jobs", [])[:8]:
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
            for _ in range(max(1, 7200 // self.config["interval"])):
                try:
                    run, report = await self._report(item)
                    failures = 0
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
                            await self._artifacts(item, chat, topic)
                        return
                except Exception as exc:
                    failures += 1
                    if failures >= 3:
                        raise exc
                await asyncio.sleep(self.config["interval"])
            await self._send(chat, topic, "⏳ Мониторинг остановлен через 2 часа. .build status")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._send(chat, topic, "❌ CloudBuild: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__))

    def _start_watch(self, key, item, message, attempt=1):
        old = self._tasks.get(key)
        if old and not old.done():
            old.cancel()
        self._tasks = {k: t for k, t in self._tasks.items() if not t.done() and k != key}
        self._tasks[key] = asyncio.ensure_future(self._watch(item, message.chat_id, self._topic(message), attempt))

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
                if action == "add" and 3 <= len(args) <= 5:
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
                                                   {"ref": p["ref"], "return_run_details": True})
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
                    out = ("☁️ <b>CloudBuild v1.0</b>\n"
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
