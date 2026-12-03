# meta developer: @hardst1ly
# requires: numpy
"""NativeAI — a locally trained neural model learning from opted-in group messages."""
import asyncio
import collections
import html
import re
import time

import numpy as np
from telethon import types
from .. import loader, utils

TOKEN = re.compile(r"[\w]+|[.!?,:;]", re.UNICODE)


def tokens(text):
    return TOKEN.findall(text.lower())


class TinyLM:
    """Trained word embeddings + context MLP + softmax, with manual backprop."""
    WINDOW = 3
    EMBED = 24
    HIDDEN = 48
    VOCAB = 512

    def __init__(self, documents, batches=160):
        self.rng = np.random.default_rng(42)
        stream = []
        for doc in documents:
            stream.extend(tokens(doc) + ["<eos>"])
            if len(stream) >= 30000:
                break
        stream = stream[:30000]
        if len(stream) < 40:
            raise ValueError("Нужно минимум 40 токенов обучающего текста")
        counts = collections.Counter(w for w in stream if w != "<eos>")
        self.words = ["<unk>", "<eos>"] + [w for w, _ in counts.most_common(self.VOCAB - 2)]
        self.ids = {w: i for i, w in enumerate(self.words)}
        n = len(self.words)
        ids = np.array([self.ids.get(w, 0) for w in stream], dtype=np.int64)
        contexts = np.lib.stride_tricks.sliding_window_view(ids, self.WINDOW + 1)
        x, y = contexts[:, :-1], contexts[:, -1]
        self.E = self.rng.normal(0, 0.1, (n, self.EMBED)).astype(np.float32)
        self.W1 = self.rng.normal(0, 0.1, (self.WINDOW * self.EMBED, self.HIDDEN)).astype(np.float32)
        self.b1 = np.zeros(self.HIDDEN, np.float32)
        self.W2 = self.rng.normal(0, 0.1, (self.HIDDEN, n)).astype(np.float32)
        self.b2 = np.zeros(n, np.float32)
        self.train_tokens = len(stream)
        self.loss = 0.0
        for _ in range(batches):
            selected = self.rng.integers(0, len(x), size=min(32, len(x)))
            a, target = x[selected], y[selected]
            flat = self.E[a].reshape(len(a), -1)
            hidden = np.tanh(flat @ self.W1 + self.b1)
            logits = hidden @ self.W2 + self.b2
            logits -= logits.max(axis=1, keepdims=True)
            prob = np.exp(logits)
            prob /= prob.sum(axis=1, keepdims=True)
            self.loss = float(-np.log(prob[np.arange(len(a)), target] + 1e-9).mean())
            d2 = prob.copy()
            d2[np.arange(len(a)), target] -= 1
            d2 /= len(a)
            d1 = (d2 @ self.W2.T) * (1 - hidden * hidden)
            de = (d1 @ self.W1.T).reshape(len(a), self.WINDOW, self.EMBED)
            rate = 0.12
            self.W2 -= rate * (hidden.T @ d2)
            self.b2 -= rate * d2.sum(axis=0)
            self.W1 -= rate * (flat.T @ d1)
            self.b1 -= rate * d1.sum(axis=0)
            np.add.at(self.E, a, -rate * de)

    def generate(self, prompt, limit=25):
        context = [self.ids.get(w, 0) for w in tokens(prompt)][-self.WINDOW:]
        context = ([1] * self.WINDOW + context)[-self.WINDOW:]
        output = []
        for _ in range(limit):
            flat = self.E[np.array(context)].reshape(1, -1)
            logits = (np.tanh(flat @ self.W1 + self.b1) @ self.W2 + self.b2)[0]
            logits[0] = -1e9
            if len(output) < 4:
                logits[1] = -1e9
            # Small top-k sample rather than always repeating the most common word.
            k = min(8, len(logits))
            best = np.argsort(logits)[-k:]
            p = np.exp((logits[best] - logits[best].max()) / 0.85)
            p /= p.sum()
            nxt = int(self.rng.choice(best, p=p))
            if nxt == 1:
                break
            output.append(self.words[nxt])
            context = (context + [nxt])[-self.WINDOW:]
        return re.sub(r"\s+([.!?,:;])", r"\1", " ".join(output)).strip()


@loader.tds
class HardNativeAIMod(loader.Module):
    """Своя нейросеть, которая учится на переписке группы без сторонних API."""
    strings = {"name": "NativeAI"}
    VERSION = "2.2.0"
    MAX_GROUP = 500
    MAX_GROUPS = 10
    NOTICE = (
        "Привет! Я ИИ NektoTeam 🤖\n"
        "Я локальная нейросеть, учусь общаться и могу поддержать разговор. "
        "Можешь написать мне NektoTeam, !ai или ответить на моё сообщение.\n\n"
        "Если хочешь помочь мне обучаться на твоих обычных сообщениях, "
        "напиши !aijoin один раз. !aileave — остановить обучение и удалить свои данные. "
        "Не отправляй секретные данные. Иногда я могу ошибаться."
    )

    def __init__(self):
        self._models = {}
        self._tasks = {}
        self._revisions = {}
        self._epochs = {}
        self._dirty = set()
        self._last = {}
        self._busy = set()
        self._sent = {}
        self._worker = None
        self._train_lock = asyncio.Lock()

    def _groups(self):
        value = self.get("group_corpus_v2", {})
        return value if isinstance(value, dict) else {}

    def _save(self, data):
        self.set("group_corpus_v2", data)

    def _chat(self, message):
        return str(message.chat_id)

    @staticmethod
    def _group_id(value):
        value = str(value or "").strip()
        if not re.fullmatch(r"-100[0-9]{6,18}|-[0-9]{1,18}", value):
            raise ValueError("Нужен отрицательный ID группы, например -1001234567890")
        return str(int(value))

    async def _enable_group(self, chat):
        data = self._groups()
        if chat not in data and len(data) >= self.MAX_GROUPS:
            raise ValueError("Лимит 10 групп")
        # Resolve through the logged-in Telegram account; only real group chats.
        entity = await self._client.get_entity(int(chat))
        if not (isinstance(entity, types.Chat) or
                (isinstance(entity, types.Channel) and getattr(entity, "megagroup", False))):
            raise ValueError("Указанный ID не является доступной группой")
        if not data.get(chat, {}).get("enabled") or not data.get(chat, {}).get("intro_v22"):
            intro = await self._client.send_message(entity, self.NOTICE, parse_mode=None)
            cache = self._sent.setdefault(chat, [])
            cache.append(intro.id)
            del cache[:-40]
            data = self._groups()
            group = data.setdefault(chat, {"members": [], "messages": []})
            group["enabled"] = True
            group["auto"] = True
            group["intro_v22"] = True
            self._save(data)
            self._changed(chat)
        self.set("selected_group", chat)
        return getattr(entity, "title", None) or chat

    def _disable_group(self, chat):
        data = self._groups()
        if chat not in data:
            raise ValueError("Эта группа не подключена")
        data[chat]["enabled"] = False
        data[chat]["auto"] = False
        self._save(data)
        self._changed(chat, erase=True)
        if self.get("selected_group", None) == chat:
            self.set("selected_group", None)


    def _changed(self, chat, erase=False):
        self._revisions[chat] = self._revisions.get(chat, 0) + 1
        self._dirty.add(chat)
        if erase:
            self._epochs[chat] = self._epochs.get(chat, 0) + 1
            self._models.pop(chat, None)

    async def client_ready(self):
        # No website corpus or v1 examples are used.
        self._dirty.update(k for k,v in self._groups().items() if v.get("enabled"))
        self._worker = asyncio.create_task(self._loop())

    async def on_unload(self):
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _clean(text):
        text = re.sub(r"https?://\S+", "", text)
        text = re.sub(r"(?i)\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b", "", text)
        text = re.sub(r"\+?\d[\d\s().-]{8,}\d", "", text)
        return " ".join(text.split())[:400].strip()

    def _record(self, message, raw):
        chat, user = self._chat(message), str(message.sender_id)
        data = self._groups()
        group = data.get(chat)
        if not group or not group.get("enabled") or user not in group.get("members", []):
            return
        if raw.startswith(("!", ".", "/", "🤖")) or getattr(message, "fwd_from", None):
            return
        if getattr(message, "media", None):
            return
        clean = self._clean(raw)
        if len(tokens(clean)) < 2:
            return
        history = group.setdefault("messages", [])
        mid = int(message.id)
        if any(x["id"] == mid for x in history):
            return
        reply_id = getattr(message, "reply_to_msg_id", None)
        history.append({"id": mid, "user": user, "text": clean,
                        "reply": int(reply_id) if reply_id else None})
        if len(history) > self.MAX_GROUP:
            del history[:-self.MAX_GROUP]
            # Eviction must also invalidate weights trained on dropped messages.
            self._changed(chat, erase=True)
        else:
            self._changed(chat)
        self._save(data)

    def _join(self, message):
        chat, user = self._chat(message), str(message.sender_id)
        data = self._groups()
        group = data.get(chat)
        if not group or not group.get("enabled"):
            raise ValueError("ИИ ещё не включён в группе")
        members = group.setdefault("members", [])
        if user not in members:
            members.append(user)
            self._save(data)

    def _forget(self, message):
        chat, user = self._chat(message), str(message.sender_id)
        data = self._groups()
        group = data.get(chat)
        if not group:
            return 0
        old = group.get("messages", [])
        group["messages"] = [x for x in old if x["user"] != user]
        group["members"] = [x for x in group.get("members", []) if x != user]
        self._save(data)
        self._changed(chat, erase=True)
        return len(old) - len(group["messages"])

    def _documents(self, chat):
        group = self._groups().get(chat, {})
        messages = group.get("messages", [])
        by_id = {x["id"]: x for x in messages}
        docs = []
        for x in messages:
            parent = by_id.get(x.get("reply"))
            if parent:
                docs.append(parent["text"] + " " + x["text"])
            else:
                docs.append(x["text"])
        return docs

    async def _fit(self, chat):
        async with self._train_lock:
            revision = self._revisions.get(chat, 0)
            epoch = self._epochs.get(chat, 0)
            docs = self._documents(chat)
            if sum(len(tokens(doc)) for doc in docs) < 40:
                raise ValueError("Мало данных — нужно хотя бы 40 токенов сообщений")
            model = await asyncio.get_running_loop().run_in_executor(None, TinyLM, docs, 260)
            group = self._groups().get(chat, {})
            if not group.get("enabled") or epoch != self._epochs.get(chat, 0):
                raise ValueError("Данные удалены или обучение отключено; результат отброшен")
            self._models[chat] = model
            if revision == self._revisions.get(chat, 0):
                self._dirty.discard(chat)
            return model

    async def _train(self, chat):
        task = self._tasks.get(chat)
        if task is None or task.done():
            task = asyncio.create_task(self._fit(chat))
            self._tasks[chat] = task
        return await asyncio.shield(task)

    async def _loop(self):
        while True:
            try:
                await asyncio.sleep(60)
                for chat in list(self._dirty):
                    if not self._groups().get(chat, {}).get("enabled"):
                        self._dirty.discard(chat)
                        continue
                    try:
                        await self._train(chat)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # A short corpus is normal while the group gathers text.
                        pass
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(10)

    @staticmethod
    def _similarity(a, b):
        stop = {"что", "как", "это", "где", "и", "в", "на", "а", "у", "ты", "я"}
        x = {w for w in tokens(a) if len(w) > 1} - stop
        y = {w for w in tokens(b) if len(w) > 1} - stop
        if not x or not y:
            return 0.0
        return len(x & y) / len(x | y)

    def _example(self, chat, question):
        # Learn from naturally occurring reply pairs; no hand-written Q/A needed.
        messages = self._groups().get(chat, {}).get("messages", [])
        by_id = {x["id"]: x for x in messages}
        best = (0.45, None)
        for x in messages:
            parent = by_id.get(x.get("reply"))
            if parent is None:
                continue
            score = self._similarity(question, parent["text"])
            if score > best[0]:
                best = (score, x["text"])
        return best[1]

    async def _answer(self, chat, prompt, generate=False):
        prompt = self._clean(prompt)
        if not prompt:
            raise ValueError("Напиши вопрос")
        if not generate:
            normalized = " ".join(tokens(prompt)).strip(" .!?,:")
            if not normalized or normalized in ("привет", "ку", "здарова", "дарова", "хай", "hello", "hi", "салам", "сәлем"):
                return "🤖 NektoTeam: Привет! Я локальный ИИ NektoTeam. Как дела?"
            if normalized in ("кто ты", "ты кто", "как тебя зовут", "что ты", "ты бот"):
                return "🤖 NektoTeam: Я экспериментальная нейросеть, обучаюсь на примерах общения в этой группе."
            example = self._example(chat, prompt)
            if example:
                return "🤖 NektoTeam · пример из этой группы:\n" + example
        model = self._models.get(chat)
        if model is None:
            try:
                model = await self._train(chat)
            except ValueError as e:
                return "🤖 NektoTeam: Пока учусь разговаривать. Мне нужно больше обучающих примеров."
        text = model.generate(prompt, limit=24)
        return ("🤖 NektoTeam · экспериментальный ответ:\n" + text
                if text else "🤖 NektoTeam: пока не могу ответить.")

    async def watcher(self, message):
        if not getattr(message, "is_group", False) or not getattr(message, "sender_id", None):
            return
        chat = self._chat(message)
        group = self._groups().get(chat, {})
        if not group.get("enabled"):
            return
        raw = (getattr(message, "raw_text", "") or "").strip()
        if not raw:
            return
        cmd, _, content = raw.partition(" ")
        cmd = cmd.lower()
        if cmd == "!aijoin":
            self._join(message)
            await message.reply("🤖 Обучение на твоих новых сообщениях включено. !aileave — удалить их.", parse_mode=None)
            return
        if cmd in ("!aileave", "!aiforget"):
            n = self._forget(message)
            await message.reply("🤖 Обучение на твоих сообщениях отключено. Удалено: {}".format(n), parse_mode=None)
            return
        self._record(message, raw)
        if getattr(message, "out", False):
            return
        replied_to = getattr(message, "reply_to_msg_id", None)
        named = bool(re.match(r"^(?:@?nektoteam|некто(?:тим)?)(?:[\s,:!?]|$)", raw, re.I))
        addressed = cmd == "!ai" or named or bool(replied_to and replied_to in self._sent.get(chat, []))
        auto = group.get("auto", False)
        if not addressed:
            if not auto:
                return
            if raw.startswith(("!", ".", "/", "🤖")) or len(tokens(raw)) < 3:
                return
            if chat not in self._models:
                return
        cooldown = 60 if not addressed else 8
        if chat in self._busy or time.monotonic() - self._last.get(chat, -100) < cooldown:
            return
        self._busy.add(chat)
        self._last[chat] = time.monotonic()
        try:
            prompt = content if cmd == "!ai" else raw
            if named:
                prompt = re.sub(r"^(?:@?nektoteam|некто(?:тим)?)[\s,:!?]*", "", raw, flags=re.I).strip()
            reply = await self._answer(chat, prompt or "привет")
            if not self._groups().get(chat, {}).get("enabled"):
                return
            sent = await message.reply(reply[:2000], parse_mode=None, link_preview=False)
            cache = self._sent.setdefault(chat, [])
            cache.append(sent.id)
            del cache[:-40]
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        finally:
            self._busy.discard(chat)

    @loader.owner
    async def naicmd(self, message):
        """set ID / unset ID / groups / enable / disable / auto on|off / train / ask / stats."""
        raw = (utils.get_args_raw(message) or "").strip()
        cmd, _, rest = raw.partition(" ")
        cmd, rest = cmd.lower(), rest.strip()
        here = self._chat(message)
        chat = here
        data = self._groups()
        selected = self.get("selected_group", None)
        # Remote management from Saved Messages or another unconfigured chat.
        # Conversation retrieval and data deletion still operate in their own group.
        if cmd in ("stats", "train", "auto", "disable") and not data.get(here, {}).get("enabled") and selected:
            chat = selected
        group = data.get(chat, {})
        try:
            if cmd == "set":
                target = self._group_id(rest)
                title = await self._enable_group(target)
                await utils.answer(message, "✅ NativeAI: <b>{}</b>\nID: <code>{}</code>\n"
                    "NektoTeam представился в новой группе. Автообщение включено по умолчанию. !aijoin — обучение на сообщениях участника.\n"
                    "Управление: .nai stats / train / auto on".format(html.escape(title), target))
            elif cmd == "unset":
                target = self._group_id(rest) if rest else (selected or here)
                self._disable_group(target)
                await utils.answer(message, "✅ Группа <code>{}</code> отключена.".format(html.escape(target)))
            elif cmd == "groups":
                lines = ["🧠 <b>Группы NativeAI</b>"]
                for gid, info in data.items():
                    lines.append("<code>{}</code> · {} · сообщений: {}{}".format(
                        html.escape(gid), "ON" if info.get("enabled") else "OFF",
                        len(info.get("messages", [])), " · выбрана" if gid == selected else ""))
                await utils.answer(message, "\n".join(lines) if data else "Группы не подключены. .nai set -100...")
            elif cmd == "enable":
                if not getattr(message, "is_group", False):
                    raise ValueError("Выполни .nai enable в группе или .nai set -100...")
                title = await self._enable_group(here)
                await utils.answer(message, "✅ NativeAI включён в <b>{}</b>. !aijoin — разрешение обучения.".format(html.escape(title)))
            elif cmd == "disable":
                self._disable_group(chat)
                await utils.answer(message, "✅ Обучение и ответы остановлены: <code>{}</code>".format(html.escape(chat)))
            elif cmd == "auto":
                if not group.get("enabled") or rest not in ("on", "off"):
                    raise ValueError("Сначала .nai enable, затем .nai auto on/off")
                group["auto"] = rest == "on"
                self._save(data)
                await utils.answer(message, "✅ Автоответы: " + rest.upper() + ". Не чаще раза в минуту.")
            elif cmd in ("train", "ask", "gen"):
                if not group.get("enabled"):
                    raise ValueError("Включи ИИ в группе: .nai enable")
                if cmd == "train":
                    model = await self._train(chat)
                    await utils.answer(message, "🧠 Обучено локально\nТокенов: {}\nСловарь: {}\nLoss: {:.3f}".format(
                        model.train_tokens, len(model.words), model.loss))
                else:
                    await utils.answer(message, html.escape(await self._answer(chat, rest, cmd == "gen")))
            elif cmd == "forget":
                await utils.answer(message, "✅ Удалено твоих сообщений: {}".format(self._forget(message)))
            elif cmd == "clear":
                data.pop(chat, None)
                self._save(data)
                if self.get("selected_group", None) == chat:
                    self.set("selected_group", None)
                self._changed(chat, erase=True)
                await utils.answer(message, "✅ Корпус, разрешения и модель этой группы удалены.")
            elif cmd == "stats":
                model = self._models.get(chat)
                messages = group.get("messages", [])
                await utils.answer(message, "🧠 NativeAI {}\nГруппа: {} · {}\nУчастников: {}\n"
                    "Сообщений: {}/{}\nТокенов: {}\nАвтоответы: {}\nОбучение: {}\nLoss: {}".format(
                        self.VERSION, chat, "ON" if group.get("enabled") else "OFF",
                        len(group.get("members", [])), len(messages), self.MAX_GROUP,
                        sum(len(tokens(x["text"])) for x in messages),
                        "ON" if group.get("auto") else "OFF",
                        "нужны новые данные" if model is None else "модель в RAM",
                        "{:.3f}".format(model.loss) if model else "—"))
            else:
                await utils.answer(message, "🤖 <b>NektoTeam 2.2</b> — локальная нейросеть\n\n"
                    "<code>.nai set -100...</code> — подключить группу по ID\n"
                    "<code>.nai unset ID</code> — отключить группу\n"
                    "<code>.nai groups</code> — список групп\n"
                    "<code>.nai enable</code> — включить в текущей группе\n"
                    "<code>.nai auto on/off</code> — разговор без команды\n"
                    "<code>.nai train</code> — обучение вручную\n"
                    "<code>.nai ask вопрос</code> — спросить\n"
                    "<code>.nai gen текст</code> — нейрогенерация\n"
                    "<code>.nai stats</code> — корпус и loss\n"
                    "<code>.nai disable</code> — остановить\n"
                    "<code>.nai clear</code> — удалить данные группы\n\n"
                    "Участники: !aijoin, !aileave, !ai вопрос. "
                    "Новые обычные сообщения разрешивших участников автоматически идут в корпус. "
                    "Обучение запускается раз в минуту при новых данных. Без сайтов и API.")
        except ValueError as e:
            await utils.answer(message, "❌ " + html.escape(str(e)[:200]))
        except Exception as e:
            await utils.answer(message, "❌ NativeAI: " + html.escape(type(e).__name__))
