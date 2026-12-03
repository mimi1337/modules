# meta developer: @hardst1ly
# requires: aiohttp numpy
"""NativeAI: small trainable neural language model from scratch, no LLM API."""

import asyncio
import collections
import html
import ipaddress
import re
import socket
import time
import uuid
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import aiohttp
import numpy as np
from aiohttp.abc import AbstractResolver
from .. import loader, utils


class PublicResolver(AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=family, type=socket.SOCK_STREAM
        )
        result = []
        for af, _, proto, _, address in records:
            ip = ipaddress.ip_address(address[0])
            mapped = getattr(ip, "ipv4_mapped", None)
            if (not ip.is_global or ip.is_multicast or ip.is_reserved
                    or (mapped is not None and not mapped.is_global)):
                raise ValueError("Локальные и специальные IP запрещены")
            result.append(dict(hostname=host, host=address[0], port=port,
                               family=af, proto=proto, flags=socket.AI_NUMERICHOST))
        if not result:
            raise ValueError("Нет публичного IP")
        return result

    async def close(self):
        pass


class TextPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "head", "svg", "template"):
            self.skip.append(tag)
        elif not self.skip and tag in ("p", "br", "div", "li", "h1", "h2", "h3", "article", "section"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.skip and self.skip[-1] == tag:
            self.skip.pop()
        elif not self.skip and tag in ("p", "div", "li", "article", "section"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def text(self):
        return "\n".join(x for x in
                         (" ".join(line.split()) for line in "".join(self.parts).splitlines()) if x)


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
    """Локальный обучаемый ИИ: сайты, примеры диалога, собственная нейросеть NumPy."""
    strings = {"name": "NativeAI"}
    VERSION = "1.0.0"
    MAX_SITES = 12
    MAX_FACTS = 150
    NOTICE = (
        "🤖 NativeAI включён владельцем аккаунта. Это локальный экспериментальный ИИ. "
        "Обращение: !ai вопрос. Для добровольного обучения: !ailearn вопрос | ответ. "
        "Добавляйте только несекретные данные; ответы могут использоваться в этом чате. "
        "Удалить свои примеры: !aiforget. Обычные сообщения не сохраняются."
    )

    def __init__(self):
        self._models = {}
        self._lock = asyncio.Lock()
        self._last = {}
        self._busy = set()

    def _sites(self):
        return self.get("sites", {}) or {}

    def _facts(self):
        return self.get("facts", []) or []

    def _chats(self):
        return self.get("chats", []) or []

    def _chat(self, message):
        return str(message.chat_id)

    @staticmethod
    def _id():
        return uuid.uuid4().hex[:8]

    @staticmethod
    def _safe_url(value):
        u = urlsplit(value.strip())
        if (u.scheme not in ("http", "https") or not u.hostname or
                u.username is not None or u.password is not None or
                u.port not in (None, 80 if u.scheme == "http" else 443)):
            raise ValueError("Нужен публичный HTTP(S) URL без логина и нестандартного порта")
        host = u.hostname.rstrip(".").lower()
        if host == "localhost" or host.endswith((".local", ".localhost", ".internal")):
            raise ValueError("Локальный адрес запрещён")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError("Используй публичное доменное имя, а не IP")
        return u._replace(fragment="").geturl()

    async def _read(self, url):
        connector = aiohttp.TCPConnector(
            resolver=PublicResolver(), use_dns_cache=False, family=socket.AF_UNSPEC
        )
        async with aiohttp.ClientSession(connector=connector, trust_env=False,
                                         timeout=aiohttp.ClientTimeout(total=25)) as session:
            for i in range(4):
                url = self._safe_url(url)
                async with session.get(url, allow_redirects=False) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location")
                        if not loc or i == 3:
                            raise ValueError("Слишком много редиректов")
                        url = urljoin(url, loc)
                        continue
                    if resp.status != 200:
                        raise ValueError("HTTP {}".format(resp.status))
                    kind = resp.content_type
                    if kind not in ("text/plain", "text/html", "application/xhtml+xml"):
                        raise ValueError("Нужна текстовая или HTML-страница")
                    body = bytearray()
                    async for part in resp.content.iter_chunked(16384):
                        body.extend(part)
                        if len(body) > 524288:
                            raise ValueError("Страница превышает 512 КиБ")
                    try:
                        content = body.decode(resp.charset or "utf-8", errors="replace")
                    except LookupError:
                        content = body.decode("utf-8", errors="replace")
                    if kind != "text/plain":
                        parser = TextPage()
                        parser.feed(content)
                        content = parser.text()
                    content = content.strip()[:24000]
                    if len(tokens(content)) < 40:
                        raise ValueError("Слишком мало текста; JavaScript не исполняется")
                    return urlsplit(url)._replace(query="", fragment="").geturl()[:300], content
        raise ValueError("Страница недоступна")

    def _invalidate(self, chat=None):
        if chat is None:
            self._models.clear()
        else:
            self._models.pop(chat, None)

    def _documents(self, chat):
        docs = [v["question"] + ". " + v["answer"] for v in self._facts() if v["chat"] == chat]
        docs += [v["text"] for v in self._sites().values()]
        return docs

    async def _train(self, chat):
        async with self._lock:
            docs = self._documents(chat)
            model = await asyncio.get_running_loop().run_in_executor(None, TinyLM, docs)
            if docs != self._documents(chat):
                raise ValueError("База изменилась во время обучения, повтори .nai train")
            self._models[chat] = model
            while len(self._models) > 4:
                self._models.pop(next(iter(self._models)), None)
            return model

    @staticmethod
    def _match(a, b):
        x = set(tokens(a)) - {".", ",", "?", "!", "что", "как", "это", "где", "the", "is"}
        y = set(tokens(b))
        if not x or not y:
            return 0.0
        return len(x & y) / len(x)

    def _retrieve(self, chat, question):
        best = (0.0, None, None)
        for item in self._facts():
            if item["chat"] != chat:
                continue
            score = self._match(question, item["question"])
            if score >= 0.6 and score > best[0]:
                best = (score, item["answer"], "пример " + item["id"])
        if best[1]:
            return best[1], best[2]
        for sid, item in self._sites().items():
            for line in re.split(r"\n+|(?<=[.!?])\s+", item["text"]):
                if len(line) < 20:
                    continue
                score = self._match(question, line)
                if score > best[0] and score >= 0.5:
                    best = (score, line[:850], "сайт " + sid)
        return best[1], best[2]

    async def _answer(self, message, question, force_generate=False):
        chat = self._chat(message)
        question = question.strip()[:1000]
        if not question:
            raise ValueError("Напиши вопрос")
        if not force_generate:
            answer, source = self._retrieve(chat, question)
            if answer:
                return "🤖 NativeAI\n" + answer + "\nИсточник: " + source
        model = self._models.get(chat)
        if model is None:
            try:
                model = await self._train(chat)
            except ValueError:
                return "🤖 NativeAI: пока мало обучающих данных. Добавь сайт или примеры."
        generated = model.generate(question)
        if not generated:
            return "🤖 NativeAI: пока не могу сформировать ответ."
        return "🤖 NativeAI · экспериментальная генерация\n" + generated + "\n(Не проверенный факт.)"

    def _learn(self, message, raw):
        q, sep, a = raw.partition("|")
        q, a = q.strip(), a.strip()
        if not sep or not q or not a or len(q) > 500 or len(a) > 1200:
            raise ValueError("Формат: вопрос | ответ (до 500 / 1200 символов)")
        facts = self._facts()
        if len(facts) >= self.MAX_FACTS:
            raise ValueError("База примеров заполнена")
        chat = self._chat(message)
        facts.append(dict(id=self._id(), chat=chat, user=str(message.sender_id),
                          question=q, answer=a))
        self.set("facts", facts)
        self._invalidate(chat)

    def _forget(self, message):
        chat, user = self._chat(message), str(message.sender_id)
        facts = self._facts()
        remaining = [v for v in facts if not (v["chat"] == chat and v["user"] == user)]
        self.set("facts", remaining)
        self._invalidate(chat)
        return len(facts) - len(remaining)

    async def watcher(self, message):
        # Only explicitly enabled group chats; only direct commands, no passive logging.
        if not getattr(message, "is_group", False) or getattr(message, "out", False):
            return
        chat = self._chat(message)
        if chat not in self._chats() or not getattr(message, "sender_id", None):
            return
        raw = (getattr(message, "raw_text", "") or "").strip()
        if not raw:
            return
        command, _, content = raw.partition(" ")
        command = command.lower()
        if command not in ("!ai", "!ailearn", "!aiforget"):
            return
        if command == "!aiforget":
            count = self._forget(message)
            await message.reply("🤖 NativeAI: удалено примеров: {}".format(count), parse_mode=None)
            return
        if chat in self._busy or time.monotonic() - self._last.get(chat, -100) < 8:
            return
        self._busy.add(chat)
        self._last[chat] = time.monotonic()
        try:
            if command == "!ailearn":
                self._learn(message, content)
                reply = "🤖 NativeAI: пример сохранён. Память обновлена."
            else:
                reply = await self._answer(message, content)
            await message.reply(reply[:3500], parse_mode=None, link_preview=False)
        except ValueError as exc:
            await message.reply("🤖 NativeAI: " + str(exc)[:180], parse_mode=None)
        finally:
            self._busy.discard(chat)

    @loader.owner
    async def naicmd(self, message):
        """add URL / train / ask / gen / teach / enable / disable / stats / sites / drop / forget."""
        raw = (utils.get_args_raw(message) or "").strip()
        action, _, rest = raw.partition(" ")
        action, rest = action.lower(), rest.strip()
        chat = self._chat(message)
        try:
            if action == "add":
                sites = self._sites()
                if len(sites) >= self.MAX_SITES:
                    raise ValueError("Лимит 12 сайтов. Удали старый .nai drop ID")
                url, text = await self._read(rest)
                sites = self._sites()
                if len(sites) >= self.MAX_SITES:
                    raise ValueError("Лимит сайтов")
                sid = self._id()
                sites[sid] = {"url": url, "text": text}
                self.set("sites", sites)
                self._invalidate()
                await utils.answer(message, "✅ Сайт сохранён <code>{}</code> · {} токенов. "
                                   "Для обучения: <code>.nai train</code>".format(sid, len(tokens(text))))
            elif action == "train":
                model = await self._train(chat)
                await utils.answer(message, "🧠 Нейросеть обучена\nТокенов: {}\nСловарь: {}\n"
                                   "Train loss: {:.3f}\nAPI: нет".format(
                                       model.train_tokens, len(model.words), model.loss))
            elif action in ("ask", "gen"):
                result = await self._answer(message, rest, action == "gen")
                await utils.answer(message, html.escape(result))
            elif action == "teach":
                self._learn(message, rest)
                await utils.answer(message, "✅ Пример сохранён для этого чата.")
            elif action == "enable":
                if not getattr(message, "is_group", False):
                    raise ValueError("Включай только в нужной группе")
                if chat not in self._chats():
                    await message.respond(self.NOTICE, parse_mode=None)
                    self.set("chats", self._chats() + [chat])
                await utils.answer(message, "✅ NativeAI включён в этой группе.")
            elif action == "disable":
                self.set("chats", [x for x in self._chats() if x != chat])
                self._invalidate(chat)
                await utils.answer(message, "✅ Ответы в группе отключены.")
            elif action == "forget":
                await utils.answer(message, "✅ Удалено твоих примеров: {}".format(self._forget(message)))
            elif action == "clear":
                self.set("facts", [x for x in self._facts() if x["chat"] != chat])
                self._invalidate(chat)
                await utils.answer(message, "✅ Все примеры этого чата удалены.")
            elif action == "drop":
                sites = self._sites()
                if rest not in sites:
                    raise ValueError("Нет такого ID. .nai sites")
                sites.pop(rest)
                self.set("sites", sites)
                self._invalidate()
                await utils.answer(message, "✅ Сайт удалён.")
            elif action == "sites":
                lines = ["📚 <b>Сайты NativeAI</b>"]
                lines += ["<code>{}</code> {}".format(k, html.escape(v["url"]))
                          for k, v in self._sites().items()]
                await utils.answer(message, "\n".join(lines)[:3800])
            elif action == "stats":
                model = self._models.get(chat)
                await utils.answer(message, "🧠 NativeAI {}\nСайты: {}\nПримеры чата: {}\n"
                                   "Модель в памяти: {}\nВнешние LLM: нет".format(
                    self.VERSION, len(self._sites()),
                    sum(1 for x in self._facts() if x["chat"] == chat),
                    "обучена" if model else "не обучена"
                ))
            else:
                await utils.answer(message,
                    "🧠 <b>NativeAI — своя нейросеть</b>\n\n"
                    "<code>.nai add URL</code> — добавить текст сайта\n"
                    "<code>.nai train</code> — обучить модель\n"
                    "<code>.nai ask вопрос</code> — поиск ответа + генерация\n"
                    "<code>.nai gen текст</code> — чистая нейрогенерация\n"
                    "<code>.nai teach вопрос | ответ</code> — пример\n"
                    "<code>.nai enable / disable</code> — ответы в группе\n"
                    "<code>.nai sites / drop ID</code> — управление сайтами\n"
                    "<code>.nai stats / forget / clear</code> — память\n\n"
                    "В группе: !ai вопрос, !ailearn вопрос | ответ, !aiforget.\n"
                    "Модель маленькая, без API; веса в RAM, корпус в базе Hikka. "
                    "Возможны бессмысленные ответы.")
        except (ValueError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            await utils.answer(message, "❌ " + html.escape(str(exc)[:220]))
        except Exception as exc:
            await utils.answer(message, "❌ NativeAI: " + html.escape(type(exc).__name__))
