# meta developer: @hardst1ly
# requires: aiohttp
"""GitHub Actions Tracker for Hikka: Saved Messages build alerts and error excerpts."""

import asyncio
import datetime
import html
import re
from urllib.parse import urlparse

import aiohttp
from .. import loader, utils


@loader.tds
class HardActionsTrackerMod(loader.Module):
    """Уведомления о GitHub Actions в Избранное с ошибками сборки и стикером."""

    strings = {"name": "ActionsTracker"}
    REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    MAX_REPOS = 12
    MAX_SEEN = 100
    VERSION = "1.6.0"

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue(
                "github_token", "",
                "GitHub PAT для приватных репозиториев/увеличения лимитов API. Не отправляй токен в чат.",
            ),
            loader.ConfigValue("interval_seconds", 60, "Частота запросов GitHub API. Без токена рекомендовано 60+ секунд."),
            loader.ConfigValue("notify_cancelled", False, "Уведомлять об отменённых сборках"),
        )
        self._poll_task = None
        self._poll_lock = asyncio.Lock()
        self._session = None
        self._stopping = False
        self._errors = {}
        self._animation_task = None
        self._animation_phase = 0

    def _repos(self):
        value = self.get("repositories", {})
        return value if isinstance(value, dict) else {}

    def _save_repos(self, repositories):
        self.set("repositories", repositories)

    def _tracked_runs(self):
        saved = self.get("tracked_runs", {})
        return saved if isinstance(saved, dict) else {}

    def _save_runs(self, tracked):
        self.set("tracked_runs", tracked)

    @staticmethod
    def _parse_run_url(raw):
        match = re.search(
            r"https://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/actions/runs/(\d+)",
            str(raw or ""), flags=re.I
        )
        if not match:
            return None
        return "{}/{}".format(match.group(1), match.group(2)), int(match.group(3))

    async def _fetch_run(self, repository, run_id):
        info = await self._request(
            "/repos/{}/actions/runs/{}".format(repository, int(run_id))
        )
        if not isinstance(info, dict) or int(info.get("id", 0)) != int(run_id):
            raise RuntimeError("Запуск GitHub Actions не найден.")
        return info

    async def _track_run(self, repository, run_id):
        info = await self._fetch_run(repository, run_id)
        key = "{}#{}".format(repository, run_id)
        tracked = self._tracked_runs()
        if key in tracked:
            return info, False
        if len(tracked) >= 16:
            raise ValueError("Лимит 16 отдельных запусков. Используй .gact untrack URL")
        data = {"repository": repository, "id": run_id, "done": False,
                "message_id": None, "run": self._compact_run(info)}
        if self._completed(info):
            # Explicitly tracking a finished run should still yield its result once.
            await self._notify(repository, info)
            data["done"] = True
        else:
            compact = self._compact_run(info)
            compact["_step_info"] = await self._current_step(repository, info)
            sent = await self._client.send_message(
                "me", self._progress_text(repository, compact),
                parse_mode="html", link_preview=False
            )
            data["message_id"] = sent.id
            data["run"] = compact
        tracked[key] = data
        self._save_runs(tracked)
        return info, True

    async def _check_tracked_runs(self):
        for key, stored in list(self._tracked_runs().items()):
            if stored.get("done"):
                continue
            repository = stored["repository"]
            run_id = stored["id"]
            try:
                info = await self._fetch_run(repository, run_id)
                tracked = self._tracked_runs()
                if key not in tracked:
                    continue
                entry = tracked[key]
                if self._completed(info):
                    mid = entry.get("message_id")
                    if self._should_notify(info, self.config["notify_cancelled"]):
                        await self._notify(repository, info, mid)
                    elif mid:
                        try:
                            await self._client.edit_message(
                                "me", int(mid),
                                "⏹️ Запуск {} завершён: {}".format(
                                    run_id, self._esc(info.get("conclusion"))
                                ), parse_mode="html"
                            )
                        except Exception:
                            pass
                    entry["done"] = True
                else:
                    compact = self._compact_run(info)
                    compact["_step_info"] = await self._current_step(repository, info)
                    entry["run"] = compact
                    if not entry.get("message_id"):
                        sent = await self._client.send_message(
                            "me", self._progress_text(repository, compact),
                            parse_mode="html", link_preview=False
                        )
                        entry["message_id"] = sent.id
                self._save_runs(tracked)
                self._errors.pop(key, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._errors[key] = str(exc)[:220]

    def _token(self):
        return str(self.config["github_token"] or "").strip()

    @staticmethod
    def _esc(value):
        return html.escape(str(value), quote=True)

    @staticmethod
    def _time(value):
        if not value:
            return "неизвестно"
        try:
            dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return dt.strftime("%d.%m.%Y %H:%M UTC")
        except (ValueError, TypeError):
            return str(value)[:40]

    @staticmethod
    def _repo_key(value):
        """Extract owner/repo from GitHub repo, workflow, run URL, or pasted Markdown."""
        value = str(value or "").strip()
        # Accept even fenced code blocks, Markdown links, line breaks and BOM.
        match = re.search(
            r"(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)",
            value, flags=re.I
        )
        if match:
            value = match.group(1) + "/" + match.group(2)
        else:
            value = value.strip(" \t\n\r\x60<>[]()")
        if value.endswith(".git"):
            value = value[:-4]
        if not HardActionsTrackerMod.REPO_RE.fullmatch(value):
            raise ValueError(
                "Ссылка не распознана. Пример: https://github.com/mimi1337/freshGram-new/actions"
            )
        return value

    async def client_ready(self):
        self._stopping = False
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35))
        self._poll_task = asyncio.create_task(self._monitor())
        self._animation_task = asyncio.create_task(self._animate_progress())

    async def on_unload(self):
        self._stopping = True
        tasks = [t for t in (self._poll_task, self._animation_task) if t]
        self._poll_task = None
        self._animation_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _request(self, endpoint, text=False, max_bytes=1100000):
        """Requests only to the configured GitHub API; no arbitrary URL input."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35))
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "Hikka-ActionsTracker",
        }
        if self._token():
            headers["Authorization"] = "Bearer " + self._token()
        url = "https://api.github.com" + endpoint
        async with self._session.get(url, headers=headers, allow_redirects=True) as resp:
            if resp.status >= 400:
                if resp.status == 403 and resp.headers.get("X-RateLimit-Remaining") == "0":
                    raise RuntimeError("Лимит GitHub API исчерпан. Добавь github_token в .config ActionsTracker")
                try:
                    data = await resp.json(content_type=None)
                    reason = data.get("message", "") if isinstance(data, dict) else ""
                except Exception:
                    reason = resp.reason
                raise RuntimeError("GitHub HTTP {}: {}".format(resp.status, str(reason)[:160]))
            if text:
                data = await resp.content.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError("Лог больше лимита, открой ссылку на Actions")
                return data.decode("utf-8", errors="replace")
            return await resp.json(content_type=None)

    def _run_endpoint(self, repository):
        return "/repos/{}/actions/runs?per_page=25".format(repository)

    async def _runs(self, repository):
        data = await self._request(self._run_endpoint(repository))
        if not isinstance(data, dict):
            raise RuntimeError("Неверный ответ GitHub Actions")
        return data.get("workflow_runs", []) or []

    @staticmethod
    def _run_key(run):
        return "{}:{}".format(run.get("id"), run.get("run_attempt", 1))

    @staticmethod
    def _completed(run):
        return run.get("status") == "completed" and bool(run.get("conclusion"))

    @staticmethod
    def _should_notify(run, notify_cancelled):
        conclusion = run.get("conclusion")
        if conclusion == "success":
            return True
        if conclusion in ("failure", "timed_out", "action_required", "startup_failure"):
            return True
        return bool(notify_cancelled and conclusion in ("cancelled", "skipped", "neutral"))

    async def _failure_info(self, repository, run):
        run_id = run.get("id")
        try:
            data = await self._request(
                "/repos/{}/actions/runs/{}/jobs?per_page=100".format(repository, run_id)
            )
        except Exception as exc:
            return "Не удалось получить шаги: {}".format(str(exc)[:180]), ""
        jobs = data.get("jobs", []) if isinstance(data, dict) else []
        failed = next(
            (j for j in jobs if j.get("conclusion") in ("failure", "timed_out", "startup_failure")),
            None
        )
        if not failed:
            return "GitHub не указал упавший job (см. Actions).", ""
        steps = failed.get("steps", []) or []
        step = next(
            (s for s in steps if s.get("conclusion") in ("failure", "timed_out")), None
        )
        job_name = failed.get("name") or "unnamed job"
        name = step.get("name") if step else "шаг неизвестен"
        summary = "Job: {}\nШаг: {}".format(job_name, name)
        excerpt = ""
        try:
            log = await self._request(
                "/repos/{}/actions/jobs/{}/logs".format(repository, failed["id"]), text=True
            )
            excerpt = self._extract_error(log)
        except Exception:
            pass
        return summary, excerpt

    def _extract_error(self, log):
        """Extract a tiny useful tail, avoiding whole logs and obvious credentials."""
        ansi = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
        candidates = []
        pattern = re.compile(
            r"(?:\berror\b|\bfatal\b|\bfailed\b|traceback|exception|"
            r"cannot find|not found|no such file|exit code|build failure|"
            r"compilation failure|npm ERR|error CS\d+)", re.I
        )
        for raw in log.splitlines()[-1000:]:
            line = ansi.sub("", raw).strip()
            if not line or not pattern.search(line):
                continue
            line = re.sub(
                r"(?i)\b(token|password|secret|api[_-]?key|authorization)\s*[:=]\s*\S+",
                r"\1=[REDACTED]", line
            )
            if self._token():
                line = line.replace(self._token(), "[REDACTED]")
            if re.search(r"(?i)(bearer\s+[A-Za-z0-9._-]+)", line):
                line = re.sub(r"(?i)bearer\s+[A-Za-z0-9._-]+", "Bearer [REDACTED]", line)
            candidates.append(line[-250:])
        unique = []
        for x in candidates[-12:]:
            if x not in unique:
                unique.append(x)
        return "\n".join(unique[-4:])[:850]

    async def _send_sticker(self):
        saved_id = self.get("success_sticker_message", None)
        if not saved_id:
            return
        try:
            message = await self._client.get_messages("me", ids=int(saved_id))
            if message and getattr(message, "sticker", None):
                await self._client.send_file("me", message.media)
        except Exception:
            # Notification already delivered; sticker is optional.
            pass

    async def _current_step(self, repository, run):
        """GitHub REST: workflow jobs -> steps (step.status is in_progress/completed)."""
        try:
            data = await self._request(
                "/repos/{}/actions/runs/{}/jobs?per_page=100".format(
                    repository, int(run["id"])
                )
            )
            jobs = data.get("jobs", []) if isinstance(data, dict) else []
            if not jobs:
                return "⏳ Jobs ещё не появились в GitHub API"
            current = next((j for j in jobs if j.get("status") == "in_progress"), None)
            if current is None:
                current = next((j for j in jobs if j.get("status") in ("queued", "waiting", "pending")), None)
            if current is None:
                return "⏳ Jobs завершены, ожидается итог workflow"
            name = self._esc((current.get("name") or "job")[:100])
            steps = current.get("steps") or []
            total = len(steps)
            step = next((x for x in steps if x.get("status") == "in_progress"), None)
            if step is None:
                step = next((x for x in steps if x.get("status") in ("queued", "pending")), None)
            done = len([x for x in steps if x.get("status") == "completed"])
            if step:
                label = self._esc((step.get("name") or "шаг")[:120])
                number = step.get("number") or "?"
                return "🔧 Job: <b>{}</b>\n📍 Шаг {}/{}: <b>{}</b>\n✅ Завершено шагов: {}".format(
                    name, number, total or "?", label, done
                )
            return "🔧 Job: <b>{}</b>\n⏳ Ожидаем текущий шаг ({} из {} завершено)".format(
                name, done, total or "?"
            )
        except Exception as exc:
            return "⚠️ Шаг временно недоступен: {}".format(self._esc(str(exc)[:110]))

    def _progress_text(self, repository, run, phase=0):
        dots = "." * (phase % 3 + 1)
        url = run.get("html_url") or "https://github.com/{}/actions".format(repository)
        return (
            "🔨 <b>GitHub Actions — сборка идёт{}</b>\n\n"
            "📦 <code>{}</code>\n"
            "⚙️ {}\n"
            "🌿 <code>{}</code>\n"
            "⏳ Статус: <b>{}</b>\n"
            "{}\n"
            "🔗 <a href=\"{}\">Открыть Actions</a>"
        ).format(
            dots, self._esc(repository), self._esc(run.get("name") or "Workflow"),
            self._esc(run.get("head_branch") or "?"),
            self._esc(run.get("status") or "queued"),
            run.get("_step_info", "⏳ Получаю информацию о шагах..."),
            self._esc(url),
        )

    async def _animate_progress(self):
        """Edit the same Saved Messages bubble, never send a stream of messages."""
        while not self._stopping:
            try:
                await asyncio.sleep(8)
                self._animation_phase = (self._animation_phase + 1) % 3
                for repository, state in list(self._repos().items()):
                    active = state.get("active", {}) or {}
                    # Limit edits to one active run per repository per tick.
                    for key, info in list(active.items())[:1]:
                        mid = info.get("message_id")
                        if not mid:
                            continue
                        try:
                            await self._client.edit_message(
                                "me", int(mid),
                                self._progress_text(repository, info["run"], self._animation_phase),
                                parse_mode="html", link_preview=False
                            )
                        except Exception:
                            pass
                for key, info in list(self._tracked_runs().items()):
                    if info.get("done") or not info.get("message_id"):
                        continue
                    try:
                        await self._client.edit_message(
                            "me", int(info["message_id"]),
                            self._progress_text(
                                info["repository"], info["run"], self._animation_phase
                            ), parse_mode="html", link_preview=False
                        )
                    except Exception:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(10)

    async def _announce_running(self, repository, run, current, repositories):
        key = self._run_key(run)
        active = current.setdefault("active", {})
        if key in active:
            info = active[key]
            compact = self._compact_run(run)
            compact["_step_info"] = await self._current_step(repository, run)
            info["run"] = compact
            self._save_repos(repositories)
            return
        compact = self._compact_run(run)
        compact["_step_info"] = await self._current_step(repository, run)
        sent = await self._client.send_message(
            "me", self._progress_text(repository, compact), parse_mode="html",
            link_preview=False
        )
        active[key] = {"message_id": sent.id, "run": compact}
        self._save_repos(repositories)

    @staticmethod
    def _compact_run(run):
        return {k: run.get(k) for k in (
            "id", "run_attempt", "name", "head_branch", "status", "html_url"
        )}

    async def _notify(self, repository, run, progress_message_id=None):
        conclusion = run.get("conclusion") or "unknown"
        good = conclusion == "success"
        icon = "✅" if good else "❌"
        heading = "УСПЕХ — СБОРКА ГОТОВА!" if good else "СБОРКА РАЗВАЛИЛАСЬ!"
        workflow = self._esc(run.get("name") or "Actions")
        branch = self._esc(run.get("head_branch") or "?")
        sha = self._esc((run.get("head_sha") or "")[:8])
        url = self._esc(run.get("html_url") or "")
        message = (
            "{} <b>{}</b>\n\n"
            "📦 Репозиторий: <code>{}</code>\n"
            "⚙️ Workflow: <b>{}</b>\n"
            "🌿 Ветка: <code>{}</code>\n"
            "🔖 Commit: <code>{}</code>\n"
            "🔁 Попытка: {}\n"
            "🕒 {}\n"
        ).format(
            icon, heading, self._esc(repository), workflow, branch, sha,
            run.get("run_attempt", 1), self._time(run.get("updated_at")),
        )
        if not good:
            message += "\n📌 Статус: <b>{}</b>\n".format(self._esc(conclusion))
            if conclusion == "failure":
                summary, excerpt = await self._failure_info(repository, run)
                message += "\n<b>Причина:</b>\n<code>{}</code>\n".format(
                    self._esc(summary[:450])
                )
                if excerpt:
                    message += "\n<b>Фрагмент лога:</b>\n<pre>{}</pre>\n".format(
                        self._esc(excerpt)
                    )
                else:
                    message += "Подробный текст ошибки не получен — проверь Actions.\n"
            else:
                message += "Подробности — в GitHub Actions.\n"
        if url.startswith("https://github.com/"):
            message += '\n🔗 <a href="{}">Открыть сборку</a>'.format(url)
        if progress_message_id:
            try:
                await self._client.edit_message(
                    "me", int(progress_message_id), message,
                    parse_mode="html", link_preview=False
                )
            except Exception:
                # If the progress message was deleted, send the final result separately.
                await self._client.send_message(
                    "me", message, parse_mode="html", link_preview=False
                )
        else:
            await self._client.send_message(
                "me", message, parse_mode="html", link_preview=False
            )
        if good:
            await self._send_sticker()

    async def _check_repo(self, repository, initial=False):
        runs = await self._runs(repository)
        repositories = self._repos()
        if repository not in repositories:
            return 0
        current = repositories[repository]
        known = list(current.get("seen", []))
        known_set = set(known)
        active = current.setdefault("active", {})
        fresh = initial or not current.get("bootstrapped", False)

        # Only pre-existing completed runs are ignored when adding a repo.
        if fresh:
            for run in runs:
                if self._completed(run):
                    key = self._run_key(run)
                    if key not in known_set:
                        known.append(key)
                        known_set.add(key)
            current["seen"] = known[-self.MAX_SEEN:]
            current["bootstrapped"] = True

        # Announce jobs that are still running, including runs already active
        # when the repo was initially added.
        for run in reversed(runs):
            if self._completed(run):
                continue
            if run.get("status") not in ("queued", "in_progress", "waiting", "pending", "requested"):
                continue
            key = self._run_key(run)
            if "{}#{}".format(repository, run.get("id")) in self._tracked_runs():
                continue
            if key not in known_set:
                await self._announce_running(repository, run, current, repositories)

        count = 0
        for run in reversed(runs):
            if not self._completed(run):
                continue
            key = self._run_key(run)
            if "{}#{}".format(repository, run.get("id")) in self._tracked_runs():
                if key in active:
                    active.pop(key, None)
                    self._save_repos(repositories)
                continue
            if key in known_set:
                if key in active:
                    active.pop(key, None)
                    self._save_repos(repositories)
                continue
            progress_id = active.get(key, {}).get("message_id")
            if self._should_notify(run, self.config["notify_cancelled"]):
                await self._notify(repository, run, progress_id)
                count += 1
            elif progress_id:
                try:
                    await self._client.edit_message(
                        "me", int(progress_id),
                        "⏹️ Сборка {} завершена: {}".format(
                            self._esc(repository), self._esc(run.get("conclusion"))
                        ), parse_mode="html"
                    )
                except Exception:
                    pass
            known.append(key)
            known_set.add(key)
            current["seen"] = known[-self.MAX_SEEN:]
            active.pop(key, None)
            self._save_repos(repositories)

        current["last_check"] = self._time(datetime.datetime.now(
            datetime.timezone.utc).isoformat())
        self._save_repos(repositories)
        return count

    async def _check_all(self):
        async with self._poll_lock:
            await self._check_tracked_runs()
            for name in list(self._repos()):
                try:
                    await self._check_repo(name)
                    self._errors.pop(name, None)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._errors[name] = str(exc)[:250]

    async def _monitor(self):
        while not self._stopping:
            try:
                await self._check_all()
                delay = max(15, min(int(self.config["interval_seconds"]), 3600))
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(60)

    @loader.owner
    async def gactcmd(self, message):
        """add/remove/list/check/status/sticker/test — управление GitHub Actions Tracker."""
        # Read raw Telegram text, not get_args_raw: Hikka may return only one line.
        full = (getattr(message, "raw_text", None) or getattr(message, "message", "") or "")
        raw = re.sub(r"^\s*[./!]gact(?:@\w+)?\b", "", full, count=1, flags=re.I).strip()
        if raw == full.strip():
            raw = utils.get_args_raw(message).strip()
        args = raw.split()
        cmd = args[0].lower() if args else "list"
        known = ("add", "remove", "del", "list", "status", "check", "ping", "untrack", "track",
                 "sticker", "test", "help", "?", "version", "step", "progress")
        # A pasted GitHub URL is an 'add' command, whether on one line or many.
        if cmd not in known:
            if re.search(r"github\.com/", raw, flags=re.I):
                args = ["add", raw]
                cmd = "add"
        elif cmd == "add" and len(args) >= 2:
            args = ["add", raw[len(args[0]):].strip()]
        if cmd == "list" and not args:
            reply = await message.get_reply_message()
            reply_text = getattr(reply, "raw_text", "") or "" if reply else ""
            if re.search(r"github\.com/", reply_text, flags=re.I):
                args = ["add", reply_text]
                cmd = "add"
        try:
            if cmd == "version":
                await utils.answer(message, "✅ ActionsTracker v{}".format(self.VERSION))
                return
            if cmd in ("help", "?"):
                await utils.answer(
                    message,
                    "📡 <b>ActionsTracker v1.6.0</b>\n\n"
                    "<code>.gact https://github.com/owner/repo/actions</code> — URL напрямую\n"
                    "<code>.gact add https://github.com/owner/repo</code> — весь репозиторий\n"
                    "<code>.gact track https://github.com/owner/repo/actions/runs/123</code> — только один запуск\n"
                    "<code>.gact untrack URL</code> — убрать отдельный запуск\n"
                    "Или ответь <code>.gact</code> на сообщение со ссылкой.\n"
                    "<code>.gact remove owner/repo</code> — перестать следить\n"
                    "<code>.gact list</code> — репозитории\n"
                    "<code>.gact status</code> — состояние и ошибки\n"
                    "<code>.gact check</code> — проверить сейчас\n"
                    "<code>.gact step</code> — текущий job и шаг сборки\n"
                    "<code>.gact step URL</code> — шаг конкретного запуска\n"
                    "<code>.gact sticker</code> — ответом на стикер выбрать победный стикер\n"
                    "<code>.gact sticker off</code> — без стикера\n"
                    "<code>.gact test success</code> — тестовое уведомление и стикер\n"
                    "<code>.gact test failure</code> — тестовая ошибка\n"
                    "<code>.gact ping</code> — тест доставки в Избранное\n\n"
                    "⚙️ Токен (если нужен): <code>.config ActionsTracker</code>.\n"
                    "Уведомления приходят в Избранное при завершении новых сборок."
                )
                return
            if cmd in ("add", "track"):
                candidate = " ".join(args[1:])
                run_target = self._parse_run_url(candidate)
                if run_target:
                    async with self._poll_lock:
                        run, created = await self._track_run(*run_target)
                    await utils.answer(
                        message,
                        ("✅ Отслеживаю именно запуск <code>#{}</code>.\n"
                         "📦 <code>{}</code>\n"
                         "⏳ Статус: <b>{}</b>\n"
                         "Сообщение о запуске отправлено в Избранное.").format(
                            run_target[1], self._esc(run_target[0]),
                            self._esc(run.get("conclusion") or run.get("status")),
                        ) if created else "ℹ️ Этот запуск уже отслеживается."
                    )
                    return
                if cmd == "track":
                    raise ValueError("Для отдельной сборки нужна ссылка /actions/runs/ID")
                if len(args) != 2:
                    raise ValueError("Пример: .gact https://github.com/mimi1337/freshGram-new/actions")
                name = self._repo_key(args[1])
                async with self._poll_lock:
                    repos = self._repos()
                    if name in repos:
                        raise ValueError("Этот репозиторий уже отслеживается.")
                    if len(repos) >= self.MAX_REPOS:
                        raise ValueError("Лимит: 12 репозиториев.")
                    repos[name] = {"seen": [], "bootstrapped": False}
                    # First API read must succeed before persist (checks access).
                    await self._runs(name)
                    self._save_repos(repos)
                    await self._check_repo(name, initial=True)
                await utils.answer(
                    message, "✅ Слежение за <code>{}</code> включено.\n"
                    "Старые завершённые сборки пропущены. Новые уведомления будут "
                    "приходить в Избранное.".format(self._esc(name))
                )
                return
            if cmd == "untrack":
                found = self._parse_run_url(" ".join(args[1:]))
                if not found:
                    raise ValueError("Используй .gact untrack https://github.com/owner/repo/actions/runs/123")
                key = "{}#{}".format(*found)
                tracked = self._tracked_runs()
                if key not in tracked:
                    raise ValueError("Этот запуск не отслеживается.")
                tracked.pop(key, None)
                self._save_runs(tracked)
                await utils.answer(message, "✅ Остановил слежение за запуском #{}".format(found[1]))
                return
            if cmd in ("remove", "del"):
                if len(args) != 2:
                    raise ValueError("Пример: .gact remove https://github.com/owner/repo")
                name = self._repo_key(args[1])
                repos = self._repos()
                if name not in repos:
                    raise ValueError("Репозиторий не отслеживается.")
                del repos[name]
                self._save_repos(repos)
                self._errors.pop(name, None)
                await utils.answer(message, "🗑️ Слежение выключено: <code>{}</code>".format(
                    self._esc(name)))
                return
            if cmd in ("list", "status"):
                repos = self._repos()
                lines = ["📡 <b>GitHub Actions Tracker v{}</b>".format(self.VERSION), ""]
                if not repos:
                    lines.append("Пока пусто. Добавь: <code>.gact add https://github.com/owner/repo</code>")
                for repo, state in repos.items():
                    lines.append(
                        "📦 <code>{}</code>\n🕒 {}\n{}".format(
                            self._esc(repo),
                            self._esc(state.get("last_check", "ещё не проверялся")),
                            "⚠️ " + self._esc(self._errors[repo]) if repo in self._errors else "✅ Мониторинг работает"
                        )
                    )
                tracked = self._tracked_runs()
                if tracked:
                    lines.append("\n🎯 <b>Отдельные запуски:</b>")
                    for info in tracked.values():
                        lines.append("<code>{} #{}</code> · {}".format(
                            self._esc(info["repository"]), info["id"],
                            "завершён" if info.get("done") else "отслеживается"
                        ))
                if cmd == "status":
                    lines += [
                        "",
                        "⏱ Интервал: {} сек.".format(
                            max(15, int(self.config["interval_seconds"]))
                        ),
                        "🎉 Стикер: {}".format(
                            "настроен" if self.get("success_sticker_message", None) else "не задан"
                        ),
                        "🔐 GitHub токен: {}".format(
                            "настроен" if self._token() else "не задан (публичные репозитории)"
                        ),
                    ]
                await utils.answer(message, "\n".join(lines)[:4000])
                return
            if cmd == "ping":
                saved = await self._client.send_message(
                    "me", "📬 <b>ActionsTracker v1.6.0</b>\n"
                    "Тест связи: уведомления в Избранное работают ✅",
                    parse_mode="html", link_preview=False
                )
                await utils.answer(
                    message, "✅ Отправил тест в Избранное (ID {}).".format(saved.id)
                )
                return
            if cmd in ("step", "progress"):
                target = self._parse_run_url(" ".join(args[1:]))
                if target:
                    run = await self._fetch_run(*target)
                    step = await self._current_step(target[0], run)
                    await utils.answer(
                        message, "🎯 <b>Запуск #{}</b>\n📦 <code>{}</code>\n"
                        "Статус: <b>{}</b>\n{}".format(
                            target[1], self._esc(target[0]),
                            self._esc(run.get("conclusion") or run.get("status")), step
                        )
                    )
                    return
                repos = self._repos()
                if not repos:
                    raise ValueError("Добавь репозиторий командой .gact add URL")
                selected = self._repo_key(" ".join(args[1:])) if len(args) > 1 else None
                if selected and selected not in repos:
                    raise ValueError("Этот репозиторий не отслеживается.")
                names = [selected] if selected else list(repos)
                lines = ["🔎 <b>Текущие шаги GitHub Actions</b>"]
                for name in names:
                    runs = await self._runs(name)
                    active_runs = [x for x in runs if x.get("status") != "completed"]
                    if not active_runs:
                        lines.append("\n📦 <code>{}</code>: сейчас активных сборок нет".format(
                            self._esc(name)
                        ))
                        continue
                    run = active_runs[0]
                    step = await self._current_step(name, run)
                    lines.append("\n📦 <code>{}</code>\n⚙️ {}\n{}".format(
                        self._esc(name), self._esc(run.get("name") or "Workflow"), step
                    ))
                await utils.answer(message, "\n".join(lines)[:3900])
                return
            if cmd == "check":
                await utils.answer(message, "🔄 Проверяю GitHub Actions...")
                await self._check_all()
                errors = self._errors
                if errors:
                    await utils.answer(
                        message,
                        "⚠️ Проверка закончилась с ошибками:\n" +
                        "\n".join("<code>{}</code>: {}".format(
                            self._esc(k), self._esc(v)) for k, v in errors.items())[:2500]
                    )
                else:
                    await utils.answer(message, "✅ Проверено. Новые завершённые сборки "
                                               "отправлены в Избранное (если были).")
                return
            if cmd == "sticker":
                if len(args) == 2 and args[1] == "off":
                    self.set("success_sticker_message", None)
                    await utils.answer(message, "✅ Стикер отключён.")
                    return
                if len(args) != 1:
                    raise ValueError("Ответь командой .gact sticker на стикер.")
                reply = await message.get_reply_message()
                if not reply or not getattr(reply, "sticker", None):
                    raise ValueError("Ответь на стикер командой .gact sticker")
                me = (await self._client.get_me()).id
                if getattr(reply, "chat_id", None) == me:
                    saved = reply
                else:
                    saved = await self._client.forward_messages("me", reply)
                    if isinstance(saved, list):
                        saved = saved[0]
                self.set("success_sticker_message", saved.id)
                await utils.answer(message, "🎉 Стикер настроен! Буду отправлять после успеха.")
                return
            if cmd == "test":
                if len(args) != 2 or args[1] not in ("success", "failure"):
                    raise ValueError("Пример: .gact test success")
                example = {
                    "id": 123,
                    "run_attempt": 1,
                    "name": "Test workflow",
                    "head_branch": "main",
                    "head_sha": "0123456789abcdef",
                    "status": "completed",
                    "conclusion": "success" if args[1] == "success" else "cancelled",
                    "updated_at": datetime.datetime.now(
                        datetime.timezone.utc).isoformat(),
                    "html_url": "",
                }
                if args[1] == "failure":
                    await self._client.send_message(
                        "me",
                        "❌ <b>ТЕСТ: СБОРКА РАЗВАЛИЛАСЬ!</b>\n\n"
                        "📦 Репозиторий: <code>DEMO/ActionsTracker</code>\n"
                        "⚙️ Workflow: <b>Test workflow</b>\n"
                        "📌 Статус: <b>failure</b>\n"
                        "<b>Причина:</b> <code>Job: build / Шаг: Compile</code>\n"
                        "<b>Фрагмент лога:</b>\n"
                        "<pre>error: demo compilation failed (тестовое уведомление)</pre>",
                        parse_mode="html", link_preview=False
                    )
                else:
                    await self._notify("DEMO/ActionsTracker", example)
                await utils.answer(message, "✅ Тест отправлен в Избранное.")
                return
            raise ValueError("Неизвестная команда. Справка: .gact help")
        except (ValueError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            await utils.answer(message, "❌ " + self._esc(str(exc)[:400]))
        except Exception as exc:
            await utils.answer(message, "❌ Ошибка ActionsTracker: {}: {}".format(
                self._esc(type(exc).__name__), self._esc(str(exc)[:240])
            ))
