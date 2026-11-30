# meta developer: @hardst1ly
"""ModuleWorkshop: develop, version, validate and install Hikka modules in Telegram."""
import ast
import datetime
import difflib
import hashlib
import html
import io
import re

from .. import loader, utils


@loader.tds
class HardModuleWorkshopMod(loader.Module):
    """Редактор Hikka-модулей с проверкой Python и историей версий."""

    strings = {"name": "ModuleWorkshop"}
    MAX_PROJECTS = 20
    MAX_BYTES = 65536
    MAX_HISTORY = 10
    NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,31}$")

    HELP = (
        "🧩 <b>ModuleWorkshop</b> · @hardst1ly\n\n"
        "<code>.mw</code> — список проектов и панель\n"
        "<code>.mw new Name</code> — создать проект из шаблона\n"
        "<code>.mw import Name</code> — импорт .py (ответом на файл)\n"
        "<code>.mw edit Name</code> — заменить код из файла или текста в ответе\n"
        "<code>.mw show Name</code> — исходник .py файлом\n"
        "<code>.mw check Name</code> — Python AST + проверка структуры Hikka\n"
        "<code>.mw history Name</code> — история версий\n"
        "<code>.mw diff Name 1 2</code> — сравнение версий\n"
        "<code>.mw restore Name 2</code> — восстановить версию\n"
        "<code>.mw install Name CONFIRM</code> — установить через Loader Hikka\n"
        "<code>.mw delete Name CONFIRM</code> — удалить проект\n"
        "<code>.mw rename Name NewName</code> — переименовать проект\n\n"
        "📝 Редактирование: пришли Python-файл в Telegram или текстовое сообщение,"
        " ответь на него командой <code>.mw edit Name</code>.\n"
        "Вся история хранится в базе Hikka. Проверка синтаксиса НЕ гарантирует"
        " безопасность Python-кода."
    )

    def _projects(self):
        data = self.get("projects", {})
        return data if isinstance(data, dict) else {}

    def _save(self, projects):
        self.set("projects", projects)

    def _stamp(self):
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def _validate_name(self, name):
        if not self.NAME.fullmatch(name):
            raise ValueError("Имя: 2–32 символа, латиница/цифры/_, начинается с буквы.")
        return name

    def _project(self, name):
        name = self._validate_name(name)
        p = self._projects().get(name)
        if p is None:
            raise ValueError("Проект не найден. Список: .mw")
        return p

    @staticmethod
    def _escape(value):
        return html.escape(str(value), quote=False)

    @staticmethod
    def _short(text, limit=3200):
        return text[:limit] + ("…" if len(text) > limit else "")

    @staticmethod
    def _digest(text):
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]

    def _validate_source(self, source):
        if not source or not source.strip():
            raise ValueError("Пустой исходник.")
        if len(source.encode("utf-8")) > self.MAX_BYTES:
            raise ValueError("Максимальный размер файла — 64 КиБ.")
        if "\x00" in source:
            raise ValueError("Бинарный файл не поддерживается.")
        try:
            tree = ast.parse(source, filename="module.py")
            compile(tree, "module.py", "exec")
        except SyntaxError as e:
            raise ValueError(
                "Python: строка {}, столбец {}: {}".format(
                    e.lineno or "?", e.offset or "?", e.msg
                )
            )
        except (ValueError, TypeError) as e:
            raise ValueError("Не удалось разобрать код: " + str(e)[:160])
        modules = []
        command_count = 0
        for node in tree.body:
            if not isinstance(node, (ast.ClassDef,)):
                continue
            found_module = False
            for base in node.bases:
                if isinstance(base, ast.Attribute) and base.attr == "Module":
                    found_module = True
                elif isinstance(base, ast.Name) and base.id == "Module":
                    found_module = True
            if not found_module:
                continue
            modules.append(node.name)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name.endswith("cmd") or any(
                        isinstance(deco, ast.Call)
                        and isinstance(deco.func, ast.Attribute)
                        and deco.func.attr == "command"
                        or isinstance(deco, ast.Attribute) and deco.attr == "command"
                        for deco in item.decorator_list
                    ):
                        command_count += 1
        warnings = []
        if not modules:
            warnings.append("Не найден класс, наследующий loader.Module.")
        if len(modules) > 1:
            warnings.append("Несколько классов Module — загрузчик может выбрать не тот.")
        if not re.search(r"#\s*meta developer:", source):
            warnings.append("Нет строки # meta developer.")
        if "exec(" in source or "eval(" in source:
            warnings.append("Найдены exec/eval: проверь вручную.")
        return {
            "classes": modules,
            "commands": command_count,
            "warnings": warnings,
            "digest": self._digest(source),
        }

    def _new_template(self, name):
        return (
            "# meta developer: @hardst1ly\n"
            '"""Модуль {}, созданный через ModuleWorkshop."""\n\n'
            "from .. import loader, utils\n\n\n"
            "@loader.tds\n"
            "class {}Mod(loader.Module):\n"
            '    """Пример модуля."""\n\n'
            '    strings = {{"name": "{}"}}\n\n'
            "    @loader.command()\n"
            "    async def {}cmd(self, message):\n"
            '        """Тестовая команда."""\n'
            '        await utils.answer(message, "✅ Работает!")\n'
        ).format(name, name, name, name.lower())

    def _commit(self, p, source, note):
        current = p.get("source", "")
        if current == source:
            return False
        history = p.setdefault("history", [])
        history.append({
            "version": p.get("version", 0) + 1,
            "source": source,
            "date": self._stamp(),
            "note": note[:70],
            "sha": self._digest(source),
        })
        if len(history) > self.MAX_HISTORY:
            del history[:-self.MAX_HISTORY]
        p["source"] = source
        p["version"] = history[-1]["version"]
        p["updated"] = history[-1]["date"]
        return True

    async def _reply_source(self, message):
        reply = await message.get_reply_message()
        if not reply:
            raise ValueError("Ответь на сообщение с Python-кодом или файлом .py.")
        file = getattr(reply, "file", None)
        if file and getattr(reply, "media", None):
            filename = (getattr(file, "name", None) or "").lower()
            if not filename.endswith(".py"):
                raise ValueError("Нужен файл с расширением .py.")
            if (getattr(file, "size", None) or 0) > self.MAX_BYTES:
                raise ValueError("Файл больше 64 КиБ.")
            raw = await reply.download_media(file=bytes)
            if raw is None or len(raw) > self.MAX_BYTES:
                raise ValueError("Файл превышает лимит 64 КиБ.")
            try:
                return raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise ValueError("Нужна кодировка UTF-8.")
        text = getattr(reply, "raw_text", None) or ""
        if not text.strip():
            raise ValueError("В сообщении нет исходного кода.")
        return text

    @staticmethod
    def _file(data, filename):
        file = io.BytesIO(data.encode("utf-8"))
        file.name = filename
        return file

    async def _send_source(self, message, source, name, caption):
        await self._client.send_file(
            message.chat_id,
            self._file(source, name + ".py"),
            caption=caption,
            reply_to=getattr(message, "id", None),
        )

    @loader.owner
    async def mwcmd(self, message):
        """help/new/import/edit/check/show/history/diff/restore/install/delete/rename"""
        args = utils.get_args_raw(message).strip().split()
        action = args[0].lower() if args else "list"
        params = args[1:]
        if action in ("help", "?"):
            await utils.answer(message, self.HELP)
            return
        try:
            if action in ("list", "projects"):
                projects = self._projects()
                lines = ["🧩 <b>ModuleWorkshop</b> · @hardst1ly", ""]
                if projects:
                    for name, p in sorted(projects.items()):
                        lines.append("📦 <code>{}</code> · v{} · <code>{}</code>".format(
                            self._escape(name), p.get("version", 0),
                            self._escape(self._digest(p.get("source", "")))
                        ))
                else:
                    lines.append("Нет проектов. <code>.mw new MyModule</code>")
                lines.append("\nСправка: <code>.mw help</code>")
                await utils.answer(message, "\n".join(lines))
                return

            if action == "new":
                if len(params) != 1:
                    raise ValueError("Используй .mw new Name")
                name = self._validate_name(params[0])
                projects = self._projects()
                if name in projects:
                    raise ValueError("Проект с таким именем уже есть.")
                if len(projects) >= self.MAX_PROJECTS:
                    raise ValueError("Максимум 20 проектов.")
                source = self._new_template(name)
                self._validate_source(source)
                p = {"source": "", "version": 0, "history": [], "updated": ""}
                self._commit(p, source, "initial template")
                projects[name] = p
                self._save(projects)
                await utils.answer(message, "✅ Создан <code>{}</code> · v1\n"
                                   "Получить файл: <code>.mw show {}</code>".format(name, name))
                return

            if action == "import":
                if len(params) != 1:
                    raise ValueError("Ответь на .py: .mw import Name")
                name = self._validate_name(params[0])
                projects = self._projects()
                if name in projects:
                    raise ValueError("Проект уже существует. Используй .mw edit Name")
                if len(projects) >= self.MAX_PROJECTS:
                    raise ValueError("Максимум 20 проектов.")
                source = await self._reply_source(message)
                info = self._validate_source(source)
                p = {"source": "", "version": 0, "history": [], "updated": ""}
                self._commit(p, source, "import")
                projects[name] = p
                self._save(projects)
                await utils.answer(message, "✅ Импортирован <code>{}</code> · v1\n"
                                   "Класс: <code>{}</code>".format(
                                       self._escape(name),
                                       self._escape(", ".join(info["classes"]) or "не найден")
                                   ))
                return

            if action == "edit":
                if len(params) != 1:
                    raise ValueError("Используй .mw edit Name ответом на .py или код")
                name = params[0]
                p = self._project(name)
                source = await self._reply_source(message)
                info = self._validate_source(source)
                if not self._commit(p, source, "edit"):
                    await utils.answer(message, "ℹ️ Код не изменился.")
                    return
                projects = self._projects()
                projects[name] = p
                self._save(projects)
                await utils.answer(message, "✅ <code>{}</code> · версия {} · SHA <code>{}</code>\n"
                                   "Команд: {}".format(
                                       self._escape(name), p["version"], info["digest"],
                                       info["commands"]
                                   ))
                return

            if action in ("show", "export"):
                if len(params) != 1:
                    raise ValueError("Пример: .mw show MyModule")
                name = params[0]
                p = self._project(name)
                await self._send_source(
                    message, p["source"], name,
                    "📄 {} · v{} · SHA {}".format(name, p["version"], self._digest(p["source"]))
                )
                return

            if action == "check":
                if len(params) != 1:
                    raise ValueError("Пример: .mw check MyModule")
                p = self._project(params[0])
                info = self._validate_source(p["source"])
                txt = (
                    "✅ <b>Python syntax OK</b>\n"
                    "Проект: <code>{}</code> · v{}\n"
                    "Классы: <code>{}</code>\nКоманд: {}\n"
                    "SHA-256: <code>{}</code>\nРазмер: {} байт"
                ).format(
                    self._escape(params[0]), p["version"],
                    self._escape(", ".join(info["classes"]) or "не найден"),
                    info["commands"], info["digest"],
                    len(p["source"].encode("utf-8")),
                )
                if info["warnings"]:
                    txt += "\n\n⚠️ " + "\n⚠️ ".join(map(self._escape, info["warnings"]))
                txt += "\n\n<i>Проверка не запускает Python и не гарантирует безопасность.</i>"
                await utils.answer(message, txt)
                return

            if action in ("history", "versions"):
                if len(params) != 1:
                    raise ValueError("Пример: .mw history Name")
                p = self._project(params[0])
                lines = ["🕘 <b>Версии {}</b>".format(self._escape(params[0]))]
                for h in reversed(p.get("history", [])):
                    lines.append("v{} · <code>{}</code> · {} · {}".format(
                        h["version"], h["sha"], h["date"], self._escape(h["note"])
                    ))
                lines.append("\n<code>.mw restore {} 2</code> — откат".format(self._escape(params[0])))
                await utils.answer(message, "\n".join(lines))
                return

            if action == "diff":
                if len(params) != 3 or not params[1].isdigit() or not params[2].isdigit():
                    raise ValueError("Пример: .mw diff Name 1 2")
                p = self._project(params[0])
                versions = {str(v["version"]): v for v in p.get("history", [])}
                if params[1] not in versions or params[2] not in versions:
                    raise ValueError("Одна из версий недоступна в истории.")
                first, second = versions[params[1]], versions[params[2]]
                diff = "".join(difflib.unified_diff(
                    first["source"].splitlines(True), second["source"].splitlines(True),
                    fromfile="v" + params[1], tofile="v" + params[2]
                ))
                if not diff:
                    await utils.answer(message, "ℹ️ Различий нет.")
                    return
                f = io.BytesIO(diff.encode("utf-8"))
                f.name = "{}_v{}_v{}.diff".format(params[0], params[1], params[2])
                await self._client.send_file(message.chat_id, f, caption="🔍 Сравнение версий")
                return

            if action == "restore":
                if len(params) != 2 or not params[1].isdigit():
                    raise ValueError("Пример: .mw restore Name 2")
                p = self._project(params[0])
                saved = next(
                    (v for v in p.get("history", []) if v["version"] == int(params[1])),
                    None
                )
                if not saved:
                    raise ValueError("Версия больше не хранится (максимум 10).")
                source = saved["source"]
                self._validate_source(source)
                if not self._commit(p, source, "restore v" + params[1]):
                    await utils.answer(message, "ℹ️ Это уже текущая версия.")
                    return
                projects = self._projects()
                projects[params[0]] = p
                self._save(projects)
                await utils.answer(message, "✅ Восстановлена v{} → создана новая v{}".format(
                    params[1], p["version"]
                ))
                return

            if action == "rename":
                if len(params) != 2:
                    raise ValueError("Пример: .mw rename Old New")
                old = params[0]
                self._project(old)
                new = self._validate_name(params[1])
                projects = self._projects()
                if new in projects:
                    raise ValueError("Имя занято.")
                projects[new] = projects.pop(old)
                self._save(projects)
                await utils.answer(message, "✅ {} → {} (только имя проекта, не класс Python)".format(
                    self._escape(old), self._escape(new)
                ))
                return

            if action == "delete":
                if len(params) != 2 or params[1] != "CONFIRM":
                    raise ValueError("Удаление: .mw delete Name CONFIRM")
                name = params[0]
                self._project(name)
                projects = self._projects()
                del projects[name]
                self._save(projects)
                await utils.answer(message, "🗑 Удалён проект <code>{}</code>. "
                                   "Установленный модуль Hikka НЕ удалён.".format(self._escape(name)))
                return

            if action == "install":
                if len(params) != 2 or params[1] != "CONFIRM":
                    raise ValueError("Установка: .mw install Name CONFIRM\n"
                                     "⚠️ Python-код получит права твоего юзербота.")
                name = params[0]
                p = self._project(name)
                report = self._validate_source(p["source"])
                if not report["classes"]:
                    raise ValueError("Нет класса loader.Module. Установка отменена.")
                if len(report["classes"]) != 1:
                    raise ValueError("Нужен один класс loader.Module.")
                core = self.lookup("loader")
                if core is None or not callable(getattr(core, "load_module", None)):
                    raise RuntimeError("Штатный загрузчик Hikka недоступен.")
                await utils.answer(message, "⏳ Установка <code>{}</code> v{}..."
                                   "\n⚠️ Выполняется Python-код проекта.".format(
                                       self._escape(name), p["version"]
                                   ))
                # Reuse the official Hikka loader instead of custom exec().
                # save_fs=True asks Hikka to persist the loaded module.
                await core.load_module(
                    p["source"], message, origin="<module-workshop {}>".format(name),
                    save_fs=True
                )
                return

            raise ValueError("Неизвестная команда. Справка: .mw help")
        except (ValueError, RuntimeError) as exc:
            await utils.answer(message, "❌ " + self._escape(str(exc)))
        except Exception as exc:
            await utils.answer(message, "❌ Ошибка ModuleWorkshop: {}: {}".format(
                self._escape(type(exc).__name__), self._escape(str(exc)[:200])
            ))
