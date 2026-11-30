# meta developer: @hardst1ly
# requires: aiohttp
"""GitManager: GitHub repositories, files, commits, branches, issues and Gists for Hikka."""

import base64
import html
import re
import shlex
from urllib.parse import quote

import aiohttp
from .. import loader, utils


@loader.tds
class HardGitManagerMod(loader.Module):
    """GitHub из Telegram. Все действия доступны только владельцу Hikka."""

    strings = {"name": "GitManager"}

    HELP = (
        "🐙 <b>GitManager</b>\n"
        "Настройки: <code>.config GitManager</code> → github_token\n"
        "Репозиторий: <code>.gh repo</code>, <code>.gh use owner/repo</code>\n\n"
        "📂 <b>Файлы</b>\n"
        "<code>.gh ls [папка]</code>\n"
        "<code>.gh cat путь</code>\n"
        "<code>.gh put путь | текст</code> (или ответ на текст/файл)\n"
        "<code>.gh rm путь CONFIRM</code>\n\n"
        "🕘 <b>Коммиты и ветки</b>\n"
        "<code>.gh commits</code>\n"
        "<code>.gh branches</code>\n"
        "<code>.gh branch новая [из-ветки]</code>\n"
        "<code>.gh branch-del имя CONFIRM</code>\n\n"
        "📌 <b>Issues</b>\n"
        "<code>.gh issues</code>\n"
        "<code>.gh issue 12</code>\n"
        "<code>.gh issue-new | Заголовок</code>\n"
        "<code>.gh issue-comment 12 | Текст</code>\n"
        "<code>.gh issue-close 12 CONFIRM</code>\n\n"
        "🧩 <b>Gists</b>\n"
        "<code>.gh gists</code>\n"
        "<code>.gh gist | текст</code> (или ответ на текст/файл)\n"
        "<code>.gh gist-del ID CONFIRM</code>\n\n"
        "🌿 <code>.gh ref имя-ветки</code> — выбрать ветку"
    )

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("github_token", "", "GitHub PAT: Contents, Issues, Gists, Metadata"),
            loader.ConfigValue("repository", "mimi1337/modules", "Репозиторий owner/name"),
            loader.ConfigValue("branch", "main", "Ветка для файлов и коммитов"),
            loader.ConfigValue("gist_public", True, "Создавать публичные Gists"),
        )

    def _repo(self):
        value = str(self.config["repository"]).strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value):
            raise ValueError("Настрой repository в формате owner/repo.")
        return value

    @staticmethod
    def _path(value):
        value = value.strip().strip("/")
        if not value or value == "." or any(p in ("", ".", "..") for p in value.split("/")):
            raise ValueError("Укажи корректный относительный путь.")
        if len(value) > 500 or "\x00" in value or "\\" in value:
            raise ValueError("Некорректный путь.")
        return value

    @staticmethod
    def _branch(value):
        if not re.fullmatch(r"[A-Za-z0-9_./-]{1,180}", value) or (
            value.startswith("/") or value.endswith("/") or ".." in value or "//" in value
            or value.endswith(".") or value.endswith(".lock")
        ):
            raise ValueError("Некорректное имя ветки.")
        return value

    @staticmethod
    def _q(value, safe=""):
        return quote(str(value), safe=safe)

    @staticmethod
    def _esc(value):
        return html.escape(str(value))

    def _base(self):
        return "/repos/" + self._q(self._repo(), safe="/")

    async def _api(self, method, path, payload=None):
        token = str(self.config["github_token"]).strip()
        if not token:
            raise ValueError("Сначала настрой github_token: .config GitManager")
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45)) as session:
            async with session.request(
                method, "https://api.github.com" + path,
                headers=headers, json=payload
            ) as response:
                if response.status == 204:
                    return None
                try:
                    data = await response.json(content_type=None)
                except Exception:
                    data = {"message": (await response.text())[:200]}
                if response.status >= 400:
                    reason = data.get("message", "Ошибка API") if isinstance(data, dict) else str(data)[:200]
                    raise RuntimeError("GitHub {}: {}".format(response.status, reason))
                return data

    def _content_path(self, filename, branch=None):
        branch = branch or str(self.config["branch"]).strip()
        self._branch(branch)
        return self._base() + "/contents/" + self._q(filename, safe="/") + "?ref=" + self._q(branch)

    async def _input_text(self, message, inline):
        if inline:
            return "snippet.txt", inline
        reply = await message.get_reply_message()
        if not reply:
            raise ValueError("Добавь текст через | или ответь на текстовый файл.")
        attached = getattr(reply, "file", None)
        if attached and getattr(reply, "media", None):
            size = getattr(attached, "size", 0) or 0
            if size > 512 * 1024:
                raise ValueError("Лимит текстового файла 512 КБ.")
            raw = await reply.download_media(file=bytes)
            if not raw or len(raw) > 512 * 1024 or b"\x00" in raw:
                raise ValueError("Файл пустой, слишком большой или бинарный.")
            try:
                content = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise ValueError("Файл должен быть в UTF-8.")
            filename = getattr(attached, "name", None) or "snippet.txt"
            filename = str(filename).replace("\\", "/").split("/")[-1][:120]
            return filename or "snippet.txt", content
        text = getattr(reply, "raw_text", "") or ""
        if not text:
            raise ValueError("В ответе нет текста.")
        return "snippet.txt", text

    @loader.owner
    async def ghcmd(self, message):
        """help — GitHub repo/files/commits/branches/issues/Gists."""
        args = utils.get_args_raw(message).strip()
        head, sep, inline = args.partition(" | ")
        try:
            words = shlex.split(head)
        except ValueError:
            await utils.answer(message, "❌ Проверь кавычки в команде.")
            return
        op = words[0].lower() if words else "help"
        params = words[1:]
        if op in ("help", "?"):
            await utils.answer(message, self.HELP)
            return

        status = await utils.answer(message, "⏳ GitHub...")
        try:
            result = await self._dispatch(message, op, params, inline if sep else "")
            if result:
                await utils.answer(status, result[:3900])
        except (ValueError, RuntimeError, aiohttp.ClientError, TimeoutError) as exc:
            await utils.answer(status, "❌ " + self._esc(str(exc)[:700]))
        except Exception as exc:
            await utils.answer(status, "❌ Неожиданная ошибка: " + self._esc(str(exc)[:350]))

    async def _dispatch(self, message, op, args, inline):
        if op == "repo":
            info = await self._api("GET", self._base())
            return (
                "🐙 <b>{}</b>\n🌿 Ветка: <code>{}</code>\n"
                "🔒 {} | ⭐ {}\n<a href=\"{}\">Открыть</a>"
            ).format(
                self._esc(info["full_name"]), self._esc(self.config["branch"]),
                "Private" if info.get("private") else "Public",
                info.get("stargazers_count", 0),
                self._esc(info.get("html_url", ""),),
            )

        if op == "use":
            if len(args) != 1 or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", args[0]):
                raise ValueError("Пример: .gh use mimi1337/modules")
            info = await self._api("GET", "/repos/" + self._q(args[0], safe="/"))
            self.config["repository"] = info["full_name"]
            self.config["branch"] = info["default_branch"]
            return "✅ Репозиторий: <code>{}</code>; ветка: <code>{}</code>".format(
                self._esc(info["full_name"]), self._esc(info["default_branch"])
            )

        if op == "ref":
            if len(args) != 1:
                raise ValueError("Пример: .gh ref main")
            branch = self._branch(args[0])
            await self._api("GET", self._base() + "/branches/" + self._q(branch))
            self.config["branch"] = branch
            return "✅ Текущая ветка: <code>{}</code>".format(self._esc(branch))

        if op == "ls":
            folder = self._path(args[0]) if args else ""
            path = self._base() + "/contents"
            if folder:
                path += "/" + self._q(folder, safe="/")
            path += "?ref=" + self._q(self._branch(str(self.config["branch"])))
            items = await self._api("GET", path)
            if isinstance(items, dict):
                items = [items]
            lines = [
                ("📁 " if item.get("type") == "dir" else "📄 ") + self._esc(item.get("path", ""))
                for item in items[:45]
            ]
            return "📂 <b>Файлы</b>\n" + ("\n".join(lines) or "(пусто)")

        if op == "cat":
            if len(args) != 1:
                raise ValueError("Пример: .gh cat README.md")
            path = self._path(args[0])
            info = await self._api("GET", self._content_path(path))
            if info.get("type") != "file" or info.get("encoding") != "base64":
                raise ValueError("Это не обычный файл с доступным содержимым.")
            raw = base64.b64decode(info["content"]).decode("utf-8", "replace")
            preview = raw[:2450] + ("\n…(обрезано)" if len(raw) > 2450 else "")
            return "📄 <b>{}</b>\n<pre>{}</pre>".format(self._esc(path), self._esc(preview))

        if op == "put":
            if len(args) != 1:
                raise ValueError("Пример: .gh put src/main.py | print('hi')")
            path = self._path(args[0])
            _, content = await self._input_text(message, inline)
            if not content or len(content.encode("utf-8")) > 512 * 1024:
                raise ValueError("Нужен непустой текст до 512 КБ.")
            sha = None
            try:
                old = await self._api("GET", self._content_path(path))
                sha = old.get("sha")
                if old.get("type") != "file":
                    raise ValueError("Путь указывает не на файл.")
            except RuntimeError as exc:
                if "GitHub 404:" not in str(exc):
                    raise
            payload = {
                "message": "GitManager: " + ("update " if sha else "add ") + path,
                "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
                "branch": self._branch(str(self.config["branch"])),
            }
            if sha:
                payload["sha"] = sha
            info = await self._api("PUT", self._base() + "/contents/" + self._q(path, safe="/"), payload)
            return "✅ Файл {}: <code>{}</code>\nКоммит: <code>{}</code>".format(
                "обновлён" if sha else "создан", self._esc(path),
                self._esc(info["commit"]["sha"][:12]),
            )

        if op == "rm":
            if len(args) != 2 or args[1] != "CONFIRM":
                raise ValueError("Удаление: .gh rm путь CONFIRM")
            path = self._path(args[0])
            old = await self._api("GET", self._content_path(path))
            if old.get("type") != "file":
                raise ValueError("Можно удалить только файл.")
            result = await self._api("DELETE", self._base() + "/contents/" + self._q(path, safe="/"), {
                "message": "GitManager: delete " + path,
                "sha": old["sha"],
                "branch": self._branch(str(self.config["branch"])),
            })
            return "🗑 Файл удалён: <code>{}</code>\nКоммит: <code>{}</code>".format(
                self._esc(path), self._esc(result["commit"]["sha"][:12])
            )

        if op == "commits":
            branch = self._branch(str(self.config["branch"]))
            items = await self._api("GET", self._base() + "/commits?sha=" + self._q(branch) + "&per_page=10")
            lines = []
            for item in items:
                message = (item.get("commit", {}).get("message") or "").split("\n")[0][:105]
                lines.append("<code>{}</code> {}".format(self._esc(item["sha"][:9]), self._esc(message)))
            return "🕘 <b>Последние коммиты</b>\n" + ("\n".join(lines) or "(пусто)")

        if op == "branches":
            items = await self._api("GET", self._base() + "/branches?per_page=40")
            return "🌿 <b>Ветки</b>\n" + "\n".join(
                "<code>{}</code>{}".format(self._esc(x["name"]), " ✅" if x["name"] == self.config["branch"] else "")
                for x in items
            )

        if op == "branch":
            if not 1 <= len(args) <= 2:
                raise ValueError("Пример: .gh branch feature main")
            name = self._branch(args[0])
            parent = self._branch(args[1] if len(args) > 1 else str(self.config["branch"]))
            ref = await self._api("GET", self._base() + "/git/ref/heads/" + self._q(parent, safe="/"))
            await self._api("POST", self._base() + "/git/refs", {
                "ref": "refs/heads/" + name,
                "sha": ref["object"]["sha"],
            })
            return "✅ Создана ветка <code>{}</code> из <code>{}</code>".format(self._esc(name), self._esc(parent))

        if op == "branch-del":
            if len(args) != 2 or args[1] != "CONFIRM":
                raise ValueError("Удаление: .gh branch-del имя CONFIRM")
            name = self._branch(args[0])
            if name == str(self.config["branch"]):
                raise ValueError("Нельзя удалять выбранную ветку. Сначала .gh ref другая")
            info = await self._api("GET", self._base())
            if name == info.get("default_branch"):
                raise ValueError("Нельзя удалить ветку по умолчанию.")
            await self._api("DELETE", self._base() + "/git/refs/heads/" + self._q(name, safe="/"))
            return "🗑 Ветка удалена: <code>{}</code>".format(self._esc(name))

        if op == "issues":
            items = await self._api("GET", self._base() + "/issues?state=open&per_page=20")
            lines = [
                "#{} {}".format(x["number"], self._esc(x["title"][:125]))
                for x in items if "pull_request" not in x
            ]
            return "📌 <b>Открытые issues</b>\n" + ("\n".join(lines) or "(нет)")

        if op == "issue":
            if len(args) != 1 or not args[0].isdigit():
                raise ValueError("Пример: .gh issue 12")
            data = await self._api("GET", self._base() + "/issues/" + args[0])
            body = (data.get("body") or "")[:1550]
            return "📌 <b>#{}</b> {}\nСтатус: <code>{}</code>\n{}".format(
                data["number"], self._esc(data["title"]),
                self._esc(data["state"]), self._esc(body)
            )

        if op == "issue-new":
            title = inline.strip()
            if not title:
                raise ValueError("Пример: .gh issue-new | Исправить проблему")
            data = await self._api("POST", self._base() + "/issues", {"title": title[:250]})
            return "✅ Issue #{} создан: {}".format(data["number"], self._esc(data["html_url"]))

        if op == "issue-comment":
            if len(args) != 1 or not args[0].isdigit() or not inline.strip():
                raise ValueError("Пример: .gh issue-comment 12 | Текст")
            data = await self._api("POST", self._base() + "/issues/" + args[0] + "/comments", {"body": inline})
            return "✅ Комментарий: " + self._esc(data["html_url"])

        if op == "issue-close":
            if len(args) != 2 or not args[0].isdigit() or args[1] != "CONFIRM":
                raise ValueError("Пример: .gh issue-close 12 CONFIRM")
            data = await self._api("PATCH", self._base() + "/issues/" + args[0], {"state": "closed"})
            return "✅ Issue #{} закрыт.".format(data["number"])

        if op == "gists":
            items = await self._api("GET", "/gists?per_page=15")
            lines = []
            for x in items:
                files = ", ".join((x.get("files") or {}).keys())[:90]
                lines.append("<code>{}</code> — {}".format(self._esc(x["id"][:20]), self._esc(files)))
            return "🧩 <b>Твои Gists</b>\n" + ("\n".join(lines) or "(пусто)")

        if op == "gist":
            filename, content = await self._input_text(message, inline)
            if not content:
                raise ValueError("Текст пуст.")
            public = str(self.config["gist_public"]).lower() in ("true", "1", "yes")
            data = await self._api("POST", "/gists", {
                "description": "GitManager by @hardst1ly",
                "public": public,
                "files": {filename: {"content": content}},
            })
            info = next(iter((data.get("files") or {}).values()), {})
            return (
                "✅ <b>Gist создан</b>\n📄 <code>{}</code>\n"
                "🔗 {}\n📋 Raw: <code>{}</code>\n"
                "🗑 <code>.gh gist-del {} CONFIRM</code>"
            ).format(
                self._esc(filename), self._esc(data.get("html_url", "")),
                self._esc(info.get("raw_url", "")), self._esc(data["id"])
            )

        if op == "gist-del":
            if len(args) != 2 or args[1] != "CONFIRM" or not re.fullmatch(r"[0-9a-fA-F]{8,64}", args[0]):
                raise ValueError("Пример: .gh gist-del GIST_ID CONFIRM")
            await self._api("DELETE", "/gists/" + args[0])
            return "🗑 Gist удалён: <code>{}</code>".format(self._esc(args[0]))

        raise ValueError("Неизвестная команда. Используй .gh help")
