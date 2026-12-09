# meta developer: @hardst1ly
# requires: aiohttp
"""GitRelease — explicit Telegram file uploads to GitHub."""
import asyncio
import base64
import datetime
import html
import hashlib
import secrets
import time
import json
import re
import shlex
import tempfile
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp
from .. import loader, utils

__version__ = (3, 0, 0)


@loader.tds
class GitReleaseMod(loader.Module):
    """Загрузка файлов в GitHub Releases и репозиторий."""
    strings = {"name": "GitRelease"}
    MAX_ASSET = 100 * 1024 * 1024
    MAX_FILE = 10 * 1024 * 1024
    API = "https://api.github.com"

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("token", "", "GitHub PAT: Contents и Administration Read and write. Для управления всеми личными репозиториями выбери All repositories.",
                               validator=loader.validators.Hidden()),
            loader.ConfigValue("repo", "", "Целевой репозиторий owner/name."),
            loader.ConfigValue("branch", "", "Ветка (пусто — основная ветка)."),
            loader.ConfigValue("publish", False, "Публиковать релиз сразу после загрузки файла.",
                               validator=loader.validators.Boolean()),
        )
        self._lock = asyncio.Lock()
        self._pending_repo_change = None

    async def client_ready(self):
        self._owner = (await self._client.get_me()).id

    def _repo(self, value):
        value = str(value).strip()
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", value) or value.split("/")[1] in (".", ".."):
            raise ValueError("Укажи repo в .config GitRelease: owner/name")
        return value

    def _headers(self):
        token = str(self.config["token"]).strip()
        if not token:
            raise ValueError("Укажи token в .config GitRelease")
        return {"Authorization": "Bearer " + token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "GitRelease-Hikka"}

    async def _request(self, http, method, url, expected=(200,), **kwargs):
        async with http.request(method, url, allow_redirects=False, **kwargs) as r:
            if r.status not in expected:
                hints = {401: "проверь токен", 403: "недостаточно прав токена или лимит API",
                         404: "репозиторий/ветка не найдены либо нет доступа",
                         409: "конфликт или пустой репозиторий",
                         422: "проверь тег, ветку и имя файла",
                         429: "лимит API"}
                raise ValueError("GitHub HTTP {}: {}".format(r.status, hints.get(r.status, "операция не выполнена")))
            raw = bytearray()
            async for chunk in r.content.iter_chunked(65536):
                raw.extend(chunk)
                if len(raw) > 2 * 1024 * 1024:
                    raise ValueError("Слишком большой ответ GitHub")
            return json.loads(raw) if raw else {}

    async def _download(self, message, limit, folder):
        reply = await message.get_reply_message()
        if not reply or not getattr(reply, "document", None):
            raise ValueError("Ответь на сообщение с файлом (документом)")
        chat = await reply.get_chat()
        if getattr(reply, "noforwards", False) or getattr(chat, "noforwards", False):
            raise ValueError("Чат запрещает сохранение медиа")
        file = reply.file
        size = getattr(file, "size", None)
        if size is None or size < 1 or size > limit:
            raise ValueError("Размер файла должен быть от 1 байта до {} МиБ".format(limit // 1048576))
        name = str(getattr(file, "name", "") or "attachment.bin")
        name = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:180].strip(".") or "attachment.bin"
        if re.search(r"(^|[._-])(token|secret|credentials|session|id_rsa|id_ed25519)([._-]|$)", name, re.I) or name.lower().endswith((".pem", ".key")) or name.lower().startswith("env"):
            raise ValueError("Файл похож на секрет или сессию; не загружаю")
        path = Path(folder) / "upload.bin"
        written = await reply.download_media(file=str(path))
        if not written or not path.is_file() or not 0 < path.stat().st_size <= limit:
            raise ValueError("Не удалось скачать файл или превышен лимит")
        return name, path

    def _path(self, value):
        pieces = value.split("/")
        if len(value) > 240 or any(p in ("", ".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]+", p) for p in pieces):
            raise ValueError("Некорректный путь файла")
        if any(p.lower() in (".git", ".github") for p in pieces):
            raise ValueError("Служебные каталоги GitHub не изменяются")
        return "/".join(quote(p, safe="") for p in pieces)

    async def _release(self, http, repo, branch, name, path, tag, publish, notes):
        base = self.API + "/repos/" + repo
        tag = tag or ("build-" + datetime.datetime.utcnow().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6])
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", tag) or ".." in tag or tag.endswith(".") or tag.endswith(".lock"):
            raise ValueError("Тег: например v1.0.0")
        # Prevent an accidental release for an existing tag.
        async with http.get(base + "/git/ref/tags/" + quote(tag, safe=""), allow_redirects=False) as r:
            if r.status == 200:
                raise ValueError("Тег уже существует. Выбери другой.")
            if r.status != 404:
                raise ValueError("Не удалось проверить тег: HTTP " + str(r.status))
        release = await self._request(http, "POST", base + "/releases", (201,), json={
            "tag_name": tag, "target_commitish": branch, "name": tag,
            "body": notes or "Uploaded with GitRelease.", "draft": True,
            "prerelease": False,
        })
        rid = int(release["id"])
        edit_url = "https://github.com/" + repo + "/releases/edit/" + str(rid)
        try:
            upload_url = release["upload_url"].split("{", 1)[0]
            parsed = urlsplit(upload_url)
            if (parsed.scheme != "https" or parsed.netloc != "uploads.github.com"
                    or parsed.path != "/repos/" + repo + "/releases/" + str(rid) + "/assets"
                    or parsed.query or parsed.fragment):
                # Canonical repository capitalization may differ; repo is resolved from API.
                raise ValueError("Некорректный upload URL")
            with path.open("rb") as stream:
                asset = await self._request(http, "POST", upload_url, (201,),
                    params={"name": name},
                    headers={**self._headers(), "Content-Type": "application/octet-stream",
                             "Content-Length": str(path.stat().st_size)}, data=stream)
            if asset.get("state") != "uploaded" or asset.get("size") != path.stat().st_size:
                raise ValueError("GitHub не подтвердил загрузку")
            if publish:
                release = await self._request(http, "PATCH", base + "/releases/" + str(rid),
                                               json={"draft": False})
            return ("✅ Релиз опубликован" if publish else "✅ Черновик релиза создан",
                    "https://github.com/" + repo + "/releases/tag/" + quote(tag, safe="") if publish else edit_url,
                    tag)
        except Exception as exc:
            # Keep the draft for review/recovery; never delete user content.
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            raise ValueError("Релиз создан как черновик (проверь результат): " + edit_url + "\n" + reason)

    async def _file(self, http, repo, branch, name, path, dest):
        dest = dest or name
        encoded = self._path(dest)
        url = self.API + "/repos/" + repo + "/contents/" + encoded
        async with http.get(url, params={"ref": branch}, allow_redirects=False) as r:
            if r.status == 200:
                raise ValueError("Файл уже существует. Перезапись отключена.")
            if r.status != 404:
                raise ValueError("Не удалось проверить путь: HTTP " + str(r.status))
        obj = await self._request(http, "PUT", url, (201,), json={
            "message": "Add " + dest + " via GitRelease",
            "content": base64.b64encode(path.read_bytes()).decode("ascii"),
            "branch": branch,
        })
        sha = obj.get("commit", {}).get("sha", "")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("GitHub не вернул SHA коммита; проверь репозиторий")
        return "✅ Файл добавлен", "https://github.com/" + repo + "/blob/" + sha + "/" + encoded, sha[:8]

    async def _chat_result(self, message, body):
        body = str(body)
        if len(body) <= 3500:
            await utils.answer(message, html.escape(body))
        else:
            import io
            report = io.BytesIO(body.encode("utf-8"))
            report.name = "gitrelease.txt"
            await self._client.send_file(message.chat_id, report, reply_to=message.id)
            await utils.answer(message, "✅ Результат приложен файлом.")

    def _number(self, value):
        if not re.fullmatch(r"[1-9][0-9]{0,17}", value):
            raise ValueError("Укажи числовой ID")
        return int(value)

    def _ref(self, value):
        if (not re.fullmatch(r"[A-Za-z0-9_./-]{1,120}", value)
                or ".." in value or "//" in value or value.startswith(("/", "-", "."))
                or value.endswith(("/", ".", ".lock"))
                or any(p.startswith(".") or p.endswith(".lock") for p in value.split("/"))):
            raise ValueError("Некорректное имя ветки")
        return quote(value, safe="")

    async def _extra(self, message, action, args):
        if self._lock.locked():
            raise ValueError("Другая операция выполняется")
        repo_arg = str(self.config["repo"])
        if "--repo" in args:
            i = args.index("--repo")
            if i + 1 >= len(args):
                raise ValueError("После --repo укажи owner/name")
            repo_arg = args[i+1]
            args = args[:i] + args[i+2:]
        async with self._lock:
            async with aiohttp.ClientSession(headers=self._headers(),
                    timeout=aiohttp.ClientTimeout(total=900, connect=20, sock_read=180)) as http:
                user = await self._request(http, "GET", self.API + "/user")
                info = await self._owned_info(http, user["login"], repo_arg)
                repo = info["full_name"]
                base = self.API + "/repos/" + repo
                branch = str(self.config["branch"]).strip() if repo.casefold() == str(self.config["repo"]).casefold() else ""
                branch = branch or info["default_branch"]
                async def get(path, **params):
                    return await self._request(http, "GET", base + path, params=params)
                async def post(path, payload, expected=(201,)):
                    return await self._request(http, "POST", base + path, expected, json=payload)
                async def patch(path, payload):
                    return await self._request(http, "PATCH", base + path, json=payload)
                def page_arg(values):
                    if len(values) > 1:
                        raise ValueError("Укажи только номер страницы")
                    page = self._number(values[0]) if values else 1
                    if page > 10000:
                        raise ValueError("Слишком большая страница")
                    return page
                def count(low, high, syntax):
                    if not low <= len(args) <= high:
                        raise ValueError("Синтаксис: .git " + syntax)
                def summary(title, rows, page=None):
                    lines = [repo + " · " + title]
                    lines.extend(rows or ["Пусто"])
                    if page is not None:
                        lines.append("Страница " + str(page))
                    return "\n".join(lines)
                if action == "branches":
                    page = page_arg(args)
                    rows = await get("/branches", per_page=20, page=page)
                    out = summary("Ветки", [
                        ("★ " if x["name"] == info["default_branch"] else "• ") + x["name"]
                        + (" [protected]" if x.get("protected") else "") for x in rows], page)
                elif action == "branch":
                    count(1, 3, "branch new NAME [BASE] | use NAME | default NAME")
                    sub = args[0]
                    if sub == "new" and len(args) in (2, 3):
                        self._ref(args[1])
                        source = args[2] if len(args) == 3 else branch
                        ref = await get("/git/ref/heads/" + self._ref(source))
                        await post("/git/refs", {"ref": "refs/heads/" + args[1], "sha": ref["object"]["sha"]})
                        out = "✅ Создана ветка " + args[1] + " из " + source
                    elif sub in ("use", "default") and len(args) == 2:
                        await get("/branches/" + self._ref(args[1]))
                        if sub == "use":
                            self.config["repo"] = repo
                            self.config["branch"] = args[1]
                        else:
                            await patch("", {"default_branch": args[1]})
                        out = "✅ " + ("Активная" if sub == "use" else "Основная") + " ветка: " + args[1]
                    else:
                        raise ValueError("Синтаксис: .git branch new NAME [BASE] | use NAME | default NAME")
                elif action == "files":
                    count(0, 2, "files [PATH] [PAGE]")
                    path = args[0] if args else "/"
                    page = page_arg(args[1:])
                    data = await get("/contents/" + ("" if path == "/" else self._path(path)), ref=branch)
                    if not isinstance(data, list):
                        out = summary("Файл", [data["path"], "Размер: " + str(data.get("size", 0)), data.get("html_url", "")])
                    else:
                        data.sort(key=lambda x: (x.get("type") != "dir", x["name"].lower()))
                        out = summary(branch + ":" + path, [
                            ("📁 " if x["type"] == "dir" else "📄 ") + x["name"] for x in data[(page-1)*30:page*30]], page)
                elif action == "commits":
                    page = page_arg(args)
                    rows = await get("/commits", sha=branch, per_page=10, page=page)
                    out = summary("Коммиты · " + branch, [x["sha"][:8] + " · " + (x["commit"]["message"].splitlines() or [""])[0][:150] for x in rows], page)
                elif action == "replace":
                    count(1, 1, "replace PATH (ответ на файл)")
                    dest = self._path(args[0])
                    original = await self._request(http, "GET", base + "/contents/" + dest, params={"ref": branch}, headers={"Accept": "application/vnd.github.object+json"})
                    if not isinstance(original, dict) or original.get("type") != "file":
                        raise ValueError("Можно заменить только существующий файл")
                    with tempfile.TemporaryDirectory(prefix="gitrelease-") as folder:
                        _, path = await self._download(message, self.MAX_FILE, folder)
                        obj = await self._request(http, "PUT", base + "/contents/" + dest,
                            json={"message": "Update " + args[0] + " via GitRelease",
                                  "content": base64.b64encode(path.read_bytes()).decode("ascii"),
                                  "sha": original["sha"], "branch": branch})
                    out = "✅ Файл обновлён: " + args[0] + "\n" + obj["commit"]["html_url"]
                elif action == "releases":
                    page = page_arg(args)
                    rows = await get("/releases", per_page=10, page=page)
                    out = summary("Релизы", [str(x["id"]) + " · " + x["tag_name"] + (" [draft]" if x["draft"] else "") + " · файлов " + str(len(x.get("assets", []))) for x in rows], page)
                elif action == "assets":
                    count(1, 2, "assets RELEASE_ID [PAGE]")
                    rid = self._number(args[0])
                    page = page_arg(args[1:])
                    rows = await get("/releases/" + str(rid) + "/assets", per_page=20, page=page)
                    out = summary("Файлы релиза " + str(rid), [str(x["id"]) + " · " + x["name"] + " · " + str(x["size"]) + " B" for x in rows], page)
                elif action == "releaseedit":
                    count(2, 3, 'releaseedit ID "NAME" ["NOTES"]')
                    payload = {"name": args[1][:200]}
                    if len(args) == 3:
                        payload["body"] = args[2][:4000]
                    obj = await patch("/releases/" + str(self._number(args[0])), payload)
                    out = "✅ Релиз обновлён: " + obj["tag_name"] + "\n" + obj["html_url"]
                elif action == "releasepublish":
                    count(1, 1, "releasepublish RELEASE_ID")
                    obj = await patch("/releases/" + str(self._number(args[0])), {"draft": False})
                    out = "✅ Релиз опубликован: " + obj["tag_name"] + "\n" + obj["html_url"]
                elif action == "assetadd":
                    count(1, 1, "assetadd RELEASE_ID (ответ на файл)")
                    rid = self._number(args[0])
                    release = await get("/releases/" + str(rid))
                    url = release["upload_url"].split("{", 1)[0]
                    parsed = urlsplit(url)
                    if parsed.scheme != "https" or parsed.netloc != "uploads.github.com" or parsed.path != "/repos/" + repo + "/releases/" + str(rid) + "/assets" or parsed.query or parsed.fragment:
                        raise ValueError("Некорректный upload URL")
                    with tempfile.TemporaryDirectory(prefix="gitrelease-") as folder:
                        name, path = await self._download(message, self.MAX_ASSET, folder)
                        with path.open("rb") as stream:
                            asset = await self._request(http, "POST", url, (201,), params={"name": name},
                                headers={**self._headers(), "Content-Type": "application/octet-stream",
                                         "Content-Length": str(path.stat().st_size)}, data=stream)
                        if asset.get("state") != "uploaded" or asset.get("size") != path.stat().st_size:
                            raise ValueError("GitHub не подтвердил загрузку")
                    out = "✅ Файл добавлен: " + name + "\n" + release["html_url"]
                elif action == "issues":
                    page = page_arg(args)
                    rows = await get("/issues", state="open", per_page=20, page=page)
                    out = summary("Issues", ["#" + str(x["number"]) + " · " + x["title"][:160] for x in rows if "pull_request" not in x], page)
                elif action == "issue":
                    count(2, 3, 'issue new "TITLE" ["BODY"] | close N | reopen N')
                    sub = args[0]
                    if sub == "new":
                        obj = await post("/issues", {"title": args[1][:200], "body": args[2][:4000] if len(args) == 3 else ""})
                    elif sub in ("close", "reopen") and len(args) == 2:
                        url = "/issues/" + str(self._number(args[1]))
                        old = await get(url)
                        if "pull_request" in old:
                            raise ValueError("Это pull request, а не issue")
                        obj = await patch(url, {"state": "closed" if sub == "close" else "open"})
                    else:
                        raise ValueError("Синтаксис: .git issue new TITLE [BODY] | close N | reopen N")
                    out = "✅ Issue #" + str(obj["number"]) + " · " + obj["state"] + "\n" + obj["html_url"]
                elif action == "prs":
                    page = page_arg(args)
                    rows = await get("/pulls", state="open", per_page=15, page=page)
                    out = summary("Pull requests", ["#" + str(x["number"]) + " · " + x["title"][:160] + " · " + x["head"]["ref"] + " → " + x["base"]["ref"] for x in rows], page)
                elif action == "pr":
                    count(3, 4, 'pr HEAD BASE "TITLE" ["BODY"]')
                    self._ref(args[0])
                    self._ref(args[1])
                    obj = await post("/pulls", {"head": args[0], "base": args[1], "title": args[2][:200], "body": args[3][:4000] if len(args) == 4 else ""})
                    out = "✅ PR #" + str(obj["number"]) + "\n" + obj["html_url"]
                elif action == "workflows":
                    page = page_arg(args)
                    data = await get("/actions/workflows", per_page=20, page=page)
                    out = summary("Workflows", [str(x["id"]) + " · " + x["name"] + " · " + x["state"] for x in data["workflows"]], page)
                elif action == "runs":
                    page = page_arg(args)
                    data = await get("/actions/runs", per_page=10, page=page)
                    out = summary("Actions", [str(x["id"]) + " · " + x["name"] + " · " + str(x.get("conclusion") or x["status"]) + "\n" + x["html_url"] for x in data["workflow_runs"]], page)
                elif action in ("rerun", "stoprun"):
                    count(1, 1, action + " RUN_ID")
                    rid = self._number(args[0])
                    await post("/actions/runs/" + str(rid) + ("/rerun" if action == "rerun" else "/cancel"), {}, (201,) if action == "rerun" else (202,))
                    out = "✅ Запрос принят GitHub: " + action + " " + str(rid)
                else:
                    raise ValueError("Неизвестная команда")
                await self._chat_result(message, out)

    def _own_repo_name(self, login, value):
        name = self._repo(value if "/" in value else login + "/" + value)
        if name.split("/")[0].casefold() != login.casefold():
            raise ValueError("Управление доступно только для собственных репозиториев.")
        return name

    async def _owned_info(self, http, login, value):
        name = self._own_repo_name(login, value)
        info = await self._request(http, "GET", self.API + "/repos/" + name)
        if info.get("owner", {}).get("login", "").casefold() != login.casefold():
            raise ValueError("Репозиторий не принадлежит текущему владельцу токена.")
        return info

    def _token_hash(self):
        return hashlib.sha256(str(self.config["token"]).strip().encode()).hexdigest()

    async def _manage(self, message, action, args):
        if self._lock.locked():
            raise ValueError("Другая операция уже выполняется")
        async with self._lock:
            async with aiohttp.ClientSession(headers=self._headers(),
                    timeout=aiohttp.ClientTimeout(total=90, connect=15)) as http:
                user = await self._request(http, "GET", self.API + "/user")
                login = user["login"]
                if action == "repos":
                    if len(args) > 1 or (args and not args[0].isdigit()):
                        raise ValueError("Синтаксис: .git repos [страница]")
                    page = int(args[0]) if args else 1
                    if not 1 <= page <= 10000:
                        raise ValueError("Некорректная страница")
                    rows = await self._request(http, "GET", self.API + "/user/repos",
                        params={"affiliation": "owner", "visibility": "all",
                                "sort": "updated", "per_page": 15, "page": page})
                    lines = ["GitRelease · " + login + " · страница " + str(page)]
                    for item in rows:
                        if item.get("owner", {}).get("login", "").casefold() != login.casefold():
                            continue
                        lines.append(("🔒 " if item.get("private") else "🌐 ") + item["full_name"]
                                     + (" [архив]" if item.get("archived") else ""))
                    if len(rows) == 15:
                        lines.append(".git repos " + str(page + 1))
                    if len(lines) == 1:
                        lines.append("На этой странице нет репозиториев.")
                    await self._chat_result(message, "\n".join(lines))
                    return
                if action == "create":
                    if len(args) not in (1, 2) or (len(args) == 2 and args[1] not in ("private", "public")):
                        raise ValueError("Синтаксис: .git create NAME [private/public]")
                    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", args[0]) or args[0] in (".", ".."):
                        raise ValueError("Некорректное имя репозитория")
                    obj = await self._request(http, "POST", self.API + "/user/repos", (201,),
                        json={"name": args[0], "private": len(args) == 1 or args[1] == "private",
                              "auto_init": True})
                    await self._chat_result(message, "✅ Создан: " + obj["full_name"] + "\n" + obj["html_url"])
                    return
                if action == "cancel":
                    if args:
                        raise ValueError("Синтаксис: .git cancel")
                    self._pending_repo_change = None
                    await utils.answer(message, "✅ Подтверждение отменено.")
                    return
                if action == "confirm":
                    if len(args) != 1:
                        raise ValueError("Синтаксис: .git confirm КОД")
                    p = self._pending_repo_change
                    if not p or time.monotonic() > p["expires"] or p["token"] != self._token_hash():
                        self._pending_repo_change = None
                        raise ValueError("Нет действующего подтверждения.")
                    if message.chat_id != p["chat_id"]:
                        raise ValueError("Подтверждай в том же чате, где запрошена операция.")
                    if not secrets.compare_digest(args[0], p["code"]):
                        raise ValueError("Неверный код подтверждения.")
                    self._pending_repo_change = None
                    info = await self._owned_info(http, login, p["repo"])
                    if info["id"] != p["id"] or not info.get("permissions", {}).get("admin"):
                        raise ValueError("Репозиторий изменился или нет прав администратора.")
                    url = self.API + "/repos/" + info["full_name"]
                    if p["action"] == "delete":
                        await self._request(http, "DELETE", url, (204,))
                        result = "✅ Репозиторий удалён: " + info["full_name"]
                        if str(self.config["repo"]).casefold() == info["full_name"].casefold():
                            self.config["repo"] = ""
                    else:
                        obj = await self._request(http, "PATCH", url, json={"private": False})
                        result = "✅ Репозиторий открыт: " + obj["full_name"]
                    await self._chat_result(message, result)
                    return
                expected = 2 if action in ("rename", "desc") else 1
                if len(args) != expected:
                    raise ValueError("Смотри .git help: укажи репозиторий и параметр.")
                info = await self._owned_info(http, login, args[0])
                repo = info["full_name"]
                url = self.API + "/repos/" + repo
                if action == "info":
                    await self._chat_result(message, "\n".join([
                        repo, "🔒 Private" if info.get("private") else "🌐 Public",
                        "Ветка: " + str(info.get("default_branch")),
                        "Архив: " + str(bool(info.get("archived"))),
                        "⭐ " + str(info.get("stargazers_count", 0)),
                        str(info.get("description") or ""), info["html_url"]]))
                    return
                if action == "use":
                    self.config["repo"] = repo
                    self.config["branch"] = ""
                    await self._chat_result(message, "✅ Выбран репозиторий " + repo)
                    return
                if not info.get("permissions", {}).get("admin"):
                    raise ValueError("Для изменения нужны права администратора.")
                if action in ("delete", "public"):
                    code = secrets.token_hex(4)
                    self._pending_repo_change = {
                        "repo": repo, "id": info["id"], "action": action, "code": code,
                        "token": self._token_hash(), "expires": time.monotonic() + 120,
                        "chat_id": message.chat_id,
                    }
                    warning = ("Будет удалён весь репозиторий, включая историю и релизы."
                               if action == "delete" else
                               "Содержимое и история репозитория станут общедоступными.")
                    await self._chat_result(message, "⚠️ " + repo + "\n" + warning +
                        "\nПодтверждение в этом чате в течение 120 секунд:\n.git confirm " + code +
                        "\nОтмена: .git cancel")
                    return
                if action == "rename":
                    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", args[1]) or args[1] in (".", ".."):
                        raise ValueError("Некорректное новое имя")
                    payload = {"name": args[1]}
                elif action == "desc":
                    if len(args[1]) > 350:
                        raise ValueError("Описание не более 350 символов")
                    payload = {"description": args[1]}
                elif action == "private":
                    payload = {"private": True}
                elif action in ("archive", "unarchive"):
                    payload = {"archived": action == "archive"}
                else:
                    raise ValueError("Неизвестное действие")
                obj = await self._request(http, "PATCH", url, json=payload)
                if action == "rename" and str(self.config["repo"]).casefold() == repo.casefold():
                    self.config["repo"] = obj["full_name"]
                await self._chat_result(message, "✅ Настройки обновлены: " + obj["full_name"] + "\n" + obj["html_url"])

    @loader.owner
    async def gitcmd(self, message):
        """release [tag] [--publish] [--repo owner/name] [--notes "text"] | file [path] | status."""
        if not message.out or message.sender_id != self._owner:
            return
        try:
            args = shlex.split(utils.get_args_raw(message) or "help")
            action = args.pop(0).lower() if args else "help"
            if action in ("repos", "create", "info", "use", "rename", "desc", "private", "public", "archive", "unarchive", "delete", "confirm", "cancel"):
                await self._manage(message, action, args)
                return
            if action in ("branches", "branch", "files", "commits", "replace", "releases", "assets", "releaseedit", "releasepublish", "assetadd", "issues", "issue", "prs", "pr", "workflows", "runs", "rerun", "stoprun"):
                await self._extra(message, action, args)
                return
            if action == "help":
                await utils.answer(message,
                    "📦 <b>GitRelease v3.0</b>\n\n"
                    "<code>.git repos [page]</code> — список своих репозиториев\n"
                    "<code>.git create NAME [private/public]</code> — создать\n"
                    "<code>.git info NAME</code> · <code>.git use NAME</code>\n"
                    "<code>.git rename NAME NEW</code> · <code>.git desc NAME \"text\"</code>\n"
                    "<code>.git private NAME</code> · <code>.git public NAME</code>\n"
                    "<code>.git archive NAME</code> · <code>.git unarchive NAME</code>\n"
                    "<code>.git delete NAME</code> — запрос удаления\n"
                    "<code>.git confirm CODE</code> · <code>.git cancel</code>\n\n"
                    "<code>.git release</code> — черновик релиза с файлом\n"
                    "<code>.git release v1.0.0 --publish</code> — опубликованный релиз\n"
                    "<code>.git release v1.0.0 --notes \"Update\"</code> — описание\n"
                    "<code>.git file src/main.py</code> — коммит файла\n"
                    "<code>--repo owner/name</code> — другой репозиторий\n"
                    "\n<b>Ветки / файлы</b>\n"
                    "<code>.git branches</code> · <code>.git branch new NAME [BASE]</code>\n"
                    "<code>.git branch use NAME</code> · <code>.git branch default NAME</code>\n"
                    "<code>.git files [PATH] [PAGE]</code> · <code>.git commits</code>\n"
                    "<code>.git replace PATH</code> — ответ на файл, обновление коммитом\n"
                    "\n<b>Релизы</b>\n"
                    "<code>.git releases</code> · <code>.git assets ID</code>\n"
                    "<code>.git assetadd ID</code> — ответ на файл\n"
                    "<code>.git releaseedit ID \"NAME\" [\"NOTES\"]</code>\n"
                    "<code>.git releasepublish ID</code>\n"
                    "\n<b>Issues / PR / Actions</b>\n"
                    "<code>.git issues</code> · <code>.git issue new \"TITLE\" [\"BODY\"]</code>\n"
                    "<code>.git issue close N</code> · <code>.git issue reopen N</code>\n"
                    "<code>.git prs</code> · <code>.git pr HEAD BASE \"TITLE\"</code>\n"
                    "<code>.git workflows</code> · <code>.git runs</code>\n"
                    "<code>.git rerun ID</code> · <code>.git stoprun ID</code>\n"
                    "<code>.git status</code> — проверка доступа\n"
                    "<code>.config GitRelease</code> — настройки\n\n"
                    "Ответь на файл. Загружай только то, что разрешено публиковать. "
                    "Лимит: релиз 100 МиБ, коммит 10 МиБ. Обычная .git file не перезаписывает файлы; для обновления используй .git replace. Результаты видны в текущем чате, включая названия приватных репозиториев.")
                return
            if action not in ("release", "file", "status"):
                raise ValueError("Неизвестная команда. .git help")
            opts = {}
            positional = []
            while args:
                arg = args.pop(0)
                if arg in ("--repo", "--notes"):
                    if not args or arg in opts:
                        raise ValueError("Не указан или повторён параметр " + arg)
                    opts[arg] = args.pop(0)
                elif arg == "--publish":
                    opts[arg] = True
                elif arg.startswith("--"):
                    raise ValueError("Неизвестный параметр " + arg)
                else:
                    positional.append(arg)
            if len(positional) > 1 or (action == "status" and positional) or (action != "release" and ("--notes" in opts or "--publish" in opts)):
                raise ValueError("Проверь синтаксис: .git help")
            if len(opts.get("--notes", "")) > 4000:
                raise ValueError("Описание длиннее 4000 символов")
            repo = self._repo(opts.get("--repo", self.config["repo"]))
            if self._lock.locked():
                raise ValueError("Уже выполняется другая загрузка")
            async with self._lock:
                timeout = aiohttp.ClientTimeout(total=900, connect=20, sock_read=180)
                async with aiohttp.ClientSession(headers=self._headers(), timeout=timeout) as http:
                    info = await self._request(http, "GET", self.API + "/repos/" + repo)
                    repo = self._repo(info["full_name"])
                    branch = str(self.config["branch"]).strip() or info["default_branch"]
                    visibility = "private" if info.get("private") else "public"
                    if action == "status":
                        await utils.answer(message, "✅ <b>GitRelease</b>\nРепозиторий: " + html.escape(repo) +
                                           "\nВетка: " + html.escape(branch) + "\nДоступ: " + visibility +
                                           "\nАвтопубликация: " + ("да" if self.config["publish"] else "нет"))
                        return
                    with tempfile.TemporaryDirectory(prefix="gitrelease-") as folder:
                        name, path = await self._download(message, self.MAX_ASSET if action == "release" else self.MAX_FILE, folder)
                        await utils.answer(message, "📦 Загружаю <code>" + html.escape(name) + "</code> → " + html.escape(repo))
                        if action == "release":
                            result = await self._release(http, repo, branch, name, path,
                                positional[0] if positional else "", bool(self.config["publish"] or opts.get("--publish")),
                                opts.get("--notes", ""))
                        else:
                            result = await self._file(http, repo, branch, name, path, positional[0] if positional else "")
                    title, url, ref = result
                    await self._chat_result(message, title + "\n" + repo + "\n" + name + "\n" + ref + "\n" + url)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            await utils.answer(message, "❌ <b>GitRelease:</b> " + html.escape(reason))
