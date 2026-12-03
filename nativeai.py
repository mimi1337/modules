# meta developer: @hardst1ly
# requires: numpy
"""NativeAI — a locally trained neural model learning from opted-in group messages."""
import asyncio
import collections
import html
import hashlib
import json
import os
import tempfile
import io
import zipfile
from pathlib import Path
from html.parser import HTMLParser
import re
import time

import numpy as np
from telethon import types
from .. import loader, utils

TOKEN = re.compile(r"[\w]+|[.!?,:;]", re.UNICODE)


def tokens(text):
    return TOKEN.findall(text.lower())


class TelegramExportParser(HTMLParser):
    """Extract message text only from Telegram Desktop/AyuGram HTML exports."""
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.parts = []
        self.messages = []

    def _capturing(self):
        roles = [role for _, role in self.stack]
        return "text" in roles and "skip" not in roles

    def handle_starttag(self, tag, attrs):
        classes = set(dict(attrs).get("class", "").split())
        parent = self.stack[-1][1] if self.stack else ""
        role = ""
        if tag in ("script", "style", "noscript", "template") or parent == "skip":
            role = "skip"
        elif tag == "div" and {"message", "default"}.issubset(classes):
            role = "message"
        elif tag == "div" and parent == "message" and "body" in classes:
            role = "body"
        elif tag == "div" and parent == "body" and "text" in classes:
            role = "text"
            self.parts = []
        if self._capturing() and tag in ("br", "p", "div", "li"):
            self.parts.append(" ")
        if tag not in self.VOID:
            self.stack.append((tag, role))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self._capturing():
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                removed = self.stack[index:]
                del self.stack[index:]
                if any(role == "text" for _, role in removed):
                    text = " ".join("".join(self.parts).split())
                    if text:
                        self.messages.append(text)
                    self.parts = []
                break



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
    VERSION = "2.8.0"
    MAX_GROUP = 500
    MAX_GROUPS = 50
    MAX_STYLE = 3000
    STYLE_PER_GROUP = 50
    NOTICE = (
        "В этой группе включены автоматические ответы ИИ NektoTeam. "
        "Обучение в этой группе: !aijoin. Общая модель сленга для разных групп: !aiglobal. "
        "Остановить обучение и удалить свои данные: !aileave."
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
        self._owner_id = None
        self._style_model = None
        self._style_dirty = False
        self._style_revision = 0
        self._style_epoch = 0
        self._style_scan = asyncio.Lock()
        self._sending = set()
        self._file_error = ""

    def _groups(self):
        value = self.get("group_corpus_v2", {})
        return value if isinstance(value, dict) else {}

    def _save(self, data):
        self.set("group_corpus_v2", data)

    def _chat(self, message):
        return str(message.chat_id)

    def _chat_enabled(self):
        return bool(self.get("chat_enabled", True))

    def _style_mode(self):
        return self.get("style_mode", "all")

    def _style_rows(self):
        mode = self._style_mode()
        rows = []
        if mode in ("me", "all"):
            rows.extend(self.get("own_corpus_v26", []) or [])
        if mode in ("others", "all"):
            rows.extend({"text": x} for x in (self.get("imported_corpus_v26", []) or []))
            for gid, info in self._groups().items():
                if not info.get("enabled"):
                    continue
                allowed = set(info.get("global_members", []))
                for row in info.get("messages", []):
                    if row.get("user") in allowed and row.get("user") != str(self._owner_id):
                        rows.append(row)
        return rows[-self.MAX_STYLE:]

    def _record_owner(self, message, raw):
        if self._style_mode() not in ("me", "all"):
            return
        if getattr(message, "sender_id", None) != self._owner_id:
            return
        if not getattr(message, "out", False):
            return
        if raw.startswith((".", "!", "/", "🤖", "В этой группе включены")):
            return
        if getattr(message, "fwd_from", None) or getattr(message, "media", None):
            return
        gid, mid = self._chat(message), int(message.id)
        if mid in self._sent.get(gid, []):
            return
        text = self._clean(raw)
        if len(tokens(text)) < 2:
            return
        rows = self.get("own_corpus_v26", []) or []
        if any(x["chat"] == gid and x["id"] == mid for x in rows):
            return
        rows.append({"chat": gid, "id": mid, "text": text})
        self.set("own_corpus_v26", rows[-1500:])
        self._style_changed()

    def _model_path(self):
        return Path.home() / ".local" / "share" / "nativeai" / str(self._owner_id) / "nektoteam.npz"

    def _fingerprint(self):
        material = {"mode": self._style_mode(),
                    "texts": [x["text"] for x in self._style_rows()]}
        return hashlib.sha256(json.dumps(material, ensure_ascii=False,
                            separators=(",", ":")).encode("utf-8")).hexdigest()

    def _delete_checkpoint(self):
        try:
            self._model_path().unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            self._file_error = type(e).__name__

    def _save_checkpoint(self, model, fingerprint):
        path = self._model_path()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=str(path.parent), prefix=".nai-", delete=False) as fh:
                tmp = fh.name
                np.savez_compressed(fh, fingerprint=np.array(fingerprint),
                    words=np.array(model.words, dtype=np.str_), E=model.E,
                    W1=model.W1, b1=model.b1, W2=model.W2, b2=model.b2,
                    loss=np.array(model.loss), train_tokens=np.array(model.train_tokens))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, str(path))
            self._file_error = ""
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)

    def _load_checkpoint(self):
        path = self._model_path()
        if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            return None
        try:
            with np.load(str(path), allow_pickle=False) as z:
                if str(z["fingerprint"].item()) != self._fingerprint():
                    return None
                words = z["words"].tolist()
                if not isinstance(words, list) or not 2 <= len(words) <= TinyLM.VOCAB:
                    return None
                if words[:2] != ["<unk>", "<eos>"] or len(set(words)) != len(words):
                    return None
                model = TinyLM.__new__(TinyLM)
                model.rng = np.random.default_rng()
                model.words = words
                model.ids = {w:i for i,w in enumerate(words)}
                n = len(words)
                shapes = {"E": (n, TinyLM.EMBED),
                          "W1": (TinyLM.WINDOW * TinyLM.EMBED, TinyLM.HIDDEN),
                          "b1": (TinyLM.HIDDEN,), "W2": (TinyLM.HIDDEN, n), "b2": (n,)}
                for key, shape in shapes.items():
                    arr = np.asarray(z[key], dtype=np.float32)
                    if arr.shape != shape or not np.isfinite(arr).all():
                        return None
                    setattr(model, key, arr)
                model.loss = float(z["loss"].item())
                model.train_tokens = int(z["train_tokens"].item())
                return model
        except Exception:
            return None

    @staticmethod
    def _parse_html_bytes(raw):
        parser = TelegramExportParser()
        parser.feed(raw.decode("utf-8-sig"))
        parser.close()
        return parser.messages

    @classmethod
    def _parse_zip(cls, archive):
        # Read matching members directly, never extract files to disk.
        messages = []
        html_limit = 10 * 1024 * 1024
        total_limit = 32 * 1024 * 1024
        read_total = 0
        try:
            with zipfile.ZipFile(io.BytesIO(archive)) as z:
                entries = z.infolist()
                if len(entries) > 30000:
                    raise ValueError("В ZIP слишком много файлов (лимит 30000)")
                pages = []
                for info in entries:
                    path = info.filename.replace("\\", "/")
                    name = path.rsplit("/", 1)[-1]
                    if not info.is_dir() and re.fullmatch(
                        r"messages(?:[ _-]?\d+| ?\(\d+\))?\.html?", name, re.I
                    ):
                        pages.append(info)
                if not pages:
                    raise ValueError("В ZIP не найдены messages.html / messages2.html")
                if len(pages) > 100:
                    raise ValueError("Слишком много HTML-страниц (лимит 100)")
                if sum(p.file_size for p in pages) > total_limit:
                    raise ValueError("Суммарный размер HTML в ZIP превышает 32 МиБ")
                for info in sorted(pages, key=lambda p: p.filename):
                    if info.flag_bits & 1:
                        raise ValueError("ZIP с паролем не поддерживается")
                    if info.file_size > html_limit:
                        raise ValueError("Одна из HTML-страниц превышает 10 МиБ")
                    with z.open(info) as entry:
                        raw = entry.read(min(html_limit, total_limit - read_total) + 1)
                    if len(raw) > html_limit or read_total + len(raw) > total_limit:
                        raise ValueError("Превышен лимит распакованных HTML")
                    read_total += len(raw)
                    messages.extend(cls._parse_html_bytes(raw))
                    if len(messages) > 100000:
                        raise ValueError("В архиве больше 100000 текстовых сообщений")
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, UnicodeError) as e:
            raise ValueError("Не удалось прочитать ZIP/HTML: " + type(e).__name__) from e
        return messages

    async def _import_text(self, message):
        if self._chat(message) != str(self._owner_id):
            raise ValueError("Импорт выполняется только в Избранном")
        reply = await message.get_reply_message()
        if not reply or not getattr(reply, "file", None):
            raise ValueError("Ответь .nai import на разрешённый ZIP, HTML или TXT")
        name = (getattr(reply.file, "name", "") or "").lower()
        is_zip = name.endswith(".zip")
        is_html = name.endswith((".html", ".htm"))
        limit = (50 * 1024 * 1024 if is_zip else
                 10 * 1024 * 1024 if is_html else 256 * 1024)
        if not (is_zip or is_html or name.endswith(".txt")):
            raise ValueError("Поддерживаются ZIP, HTML-экспорты Telegram и TXT")
        if (getattr(reply.file, "size", 0) or 0) > limit:
            raise ValueError("Лимит: ZIP 50 МиБ, HTML 10 МиБ, TXT 256 КиБ")
        raw = await reply.download_media(file=bytes)
        if not raw or len(raw) > limit:
            raise ValueError("Пустой или слишком большой файл")
        try:
            if is_zip:
                extracted = await asyncio.get_running_loop().run_in_executor(
                    None, self._parse_zip, raw
                )
            elif is_html:
                extracted = await asyncio.get_running_loop().run_in_executor(
                    None, self._parse_html_bytes, raw
                )
            else:
                extracted = raw.decode("utf-8-sig").splitlines()
        except UnicodeError:
            raise ValueError("Нужна кодировка UTF-8")
        if not extracted:
            raise ValueError("Не найдены текстовые сообщения для обучения")
        lines = []
        for line in extracted:
            clean = self._clean(line)
            clean = re.sub(r"(?<![\w@])@[A-Za-z0-9_]{3,32}\b", "", clean)
            clean = re.sub(r"\b(?:t\.me|telegram\.me)/\S+", "", clean, flags=re.I)
            clean = " ".join(clean.split())
            if len(tokens(clean)) >= 2:
                lines.append(clean)
        if not lines:
            raise ValueError("Не найден пригодный текст для обучения")
        old = self.get("imported_corpus_v26", []) or []
        merged = list(dict.fromkeys(old + lines))[-self.MAX_STYLE:]
        added = len(set(merged) - set(old))
        self.set("imported_corpus_v26", merged)
        if merged != old:
            self._style_changed(erase=True)
        return len(extracted), added, len(merged)

    def _style_changed(self, erase=False):
        self._style_revision += 1
        self._style_dirty = True
        if erase:
            self._style_epoch += 1
            self._style_model = None
            self._delete_checkpoint()

    async def _fit_style(self):
        async with self._train_lock:
            if not self.get("train_all_enabled", False):
                return None
            revision, epoch = self._style_revision, self._style_epoch
            docs = [x["text"] for x in self._style_rows()]
            fingerprint = self._fingerprint()
            if sum(len(tokens(x)) for x in docs) < 40:
                return None
            model = await asyncio.get_running_loop().run_in_executor(None, TinyLM, docs, 260)
            if epoch != self._style_epoch or not self.get("train_all_enabled", False):
                return None
            self._style_model = model
            try:
                self._save_checkpoint(model, fingerprint)
            except OSError as e:
                self._file_error = type(e).__name__
            if revision == self._style_revision:
                self._style_dirty = False
            return model

    async def _train_all(self):
        if self._style_scan.locked():
            raise ValueError("Общее обучение уже запущено")
        async with self._style_scan:
            self.set("train_all_enabled", True)
            self._style_dirty = True
            groups, trained, total, errors = 0, 0, 0, 0
            # Existing local corpora remain isolated. New groups can join automatically.
            for gid, info in list(self._groups().items()):
                if not self.get("train_all_enabled", False):
                    break
                if not info.get("enabled"):
                    continue
                groups += 1
                total += len(info.get("messages", []))
                try:
                    await self._train(gid)
                    trained += 1
                except ValueError:
                    pass
                except Exception:
                    errors += 1
            model = await self._fit_style()
            return groups, errors, total, trained, model

    def _join_global(self, message):
        if not self.get("train_all_enabled", False):
            raise ValueError("Общее обучение не включено")
        gid, uid = self._chat(message), str(message.sender_id)
        data = self._groups()
        if gid not in data:
            if len(data) >= self.MAX_GROUPS:
                raise ValueError("Лимит групп")
            data[gid] = {"enabled": True, "learn_only": True, "auto": False,
                         "members": [], "messages": [], "global_members": []}
        info = data[gid]
        if not info.get("enabled"):
            raise ValueError("Владелец отключил эту группу")
        members = info.setdefault("members", [])
        allowed = info.setdefault("global_members", [])
        if uid not in members:
            members.append(uid)
        if uid not in allowed:
            allowed.append(uid)
        self._save(data)
        self._changed(gid)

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
        previous = data.get(chat, {})
        if not previous.get("enabled") or previous.get("learn_only"):
            # One transparent activation notice, without a greeting or repeated intro.
            await self._client.send_message(entity, self.NOTICE, parse_mode=None)
            data = self._groups()
            group = data.setdefault(chat, {"members": [], "messages": []})
            group["enabled"] = True
            group["auto"] = True
            group["learn_only"] = False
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
        self._style_changed(erase)
        if erase:
            self._epochs[chat] = self._epochs.get(chat, 0) + 1
            self._models.pop(chat, None)

    async def client_ready(self):
        self._owner_id = int((await self._client.get_me()).id)
        # v2.4 owner-only history is no longer needed.
        self.set("owner_style_v24", [])
        # No website corpus or v1 examples are used.
        self._dirty.update(k for k,v in self._groups().items() if v.get("enabled"))
        if self.get("train_all_enabled", False):
            self._style_model = self._load_checkpoint()
        self._style_dirty = bool(self.get("train_all_enabled", False) and self._style_rows() and self._style_model is None)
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
        group["global_members"] = [x for x in group.get("global_members", []) if x != user]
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
                if self._style_dirty and self.get("train_all_enabled", False):
                    try:
                        await self._fit_style()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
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

    @staticmethod
    def _casual(text):
        # Only present message text; no bot-name prefix or canned signatures.
        text = re.sub(r"\s+", " ", str(text or "")).strip()
        text = re.sub(r"^(?:🤖\s*)?(?:NektoTeam|NativeAI)\s*[:—-]\s*", "", text, flags=re.I)
        return text[:240].lower().rstrip(".")

    async def _answer(self, chat, prompt, generate=False):
        prompt = self._clean(prompt)
        if not prompt:
            return ""
        if not generate:
            normalized = " ".join(tokens(prompt)).strip(" .!?,:")
            if normalized in ("привет", "ку", "здарова", "дарова", "хай", "hello", "hi"):
                return "дарова"
            if normalized in ("салам", "сәлем"):
                return "салам"
            if normalized in ("кто ты", "ты кто", "как тебя зовут", "что ты", "ты бот"):
                return "я ии nektoteam"
            example = self._example(chat, prompt)
            if example:
                return self._casual(example)
        model = self._style_model or self._models.get(chat)
        if model is None:
            try:
                model = await self._train(chat)
            except ValueError:
                return ""
        text = self._casual(model.generate(prompt, limit=18))
        return text

    async def watcher(self, message):
        if not getattr(message, "is_group", False) or not getattr(message, "sender_id", None):
            return
        chat = self._chat(message)
        is_owner = getattr(message, "sender_id", None) == self._owner_id
        if is_owner and getattr(message, "out", False) and chat in self._sending:
            return
        raw = (getattr(message, "raw_text", "") or "").strip()
        if not raw:
            return
        if is_owner and self.get("train_all_enabled", False):
            self._record_owner(message, raw)
        cmd, _, content = raw.partition(" ")
        cmd = cmd.lower()
        if cmd == "!aiglobal":
            try:
                self._join_global(message)
                if self._chat_enabled():
                    await message.reply("ты разрешил обучение на своих сообщениях в общей модели сленга для разных групп. !aileave — удалить свои данные", parse_mode=None)
            except ValueError:
                pass
            return
        group = self._groups().get(chat, {})
        if not group.get("enabled"):
            return
        if cmd == "!aijoin":
            self._join(message)
            if self._chat_enabled():
                await message.reply("обучение включено. !aileave — отключить и удалить данные", parse_mode=None)
            return
        if cmd in ("!aileave", "!aiforget"):
            n = self._forget(message)
            if self._chat_enabled():
                await message.reply("твои сообщения больше не используются для обучения. удалено: {}. ии в группе остаётся включённым.".format(n), parse_mode=None)
            return
        if not (is_owner and getattr(message, "out", False)):
            self._record(message, raw)
        if group.get("learn_only") or not self._chat_enabled() or getattr(message, "out", False):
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
            if chat not in self._models and self._style_model is None:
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
            if not reply or not self._chat_enabled() or not self._groups().get(chat, {}).get("enabled"):
                return
            self._sending.add(chat)
            try:
                sent = await message.reply(reply, parse_mode=None, link_preview=False)
                cache = self._sent.setdefault(chat, [])
                cache.append(sent.id)
                del cache[:-40]
            finally:
                self._sending.discard(chat)
        except asyncio.CancelledError:
            raise
        except Exception:
            return
        finally:
            self._busy.discard(chat)

    @loader.owner
    async def naicmd(self, message):
        """set ID / unset ID / groups / enable / disable / auto on|off / train / ask / stats."""
        # Defense in depth: even if Hikka command permissions were changed,
        # only this account itself may execute management commands.
        if (not getattr(message, "out", False) or self._owner_id is None
                or getattr(message, "sender_id", None) != self._owner_id):
            return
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
            if cmd == "chat":
                if rest.lower() not in ("on", "off"):
                    raise ValueError("Используй .nai chat on или .nai chat off")
                self.set("chat_enabled", rest.lower() == "on")
                await utils.answer(message, "✅ Ответы ИИ во всех группах: {}\nОбучение не изменено.".format(rest.upper()))
            elif cmd == "import":
                found, added, total = await self._import_text(message)
                await utils.answer(message,
                    "✅ Импорт завершён\nТекстов найдено: {}\n"
                    "Новых примеров: {}\nВ корпусе: {}\n"
                    "Обучение: .nai train all".format(found, added, total))
            elif cmd == "model":
                path = self._model_path()
                if not path.is_file():
                    raise ValueError("Файл ещё не создан. .nai train all")
                await self._client.send_file("me", str(path), caption="NativeAI: веса и словарь (NPZ). Храни приватно.")
                await utils.answer(message, "✅ Файл отправлен в Избранное.")
            elif cmd == "train" and rest.lower() in ("me", "others", "all", "all off", "all clear"):
                if rest.lower() == "all off":
                    self.set("train_all_enabled", False)
                    self._style_epoch += 1
                    self._style_model = None
                    self._delete_checkpoint()
                    await utils.answer(message, "✅ Общее обучение остановлено. Локальные группы не изменены.")
                elif rest.lower() == "all clear":
                    self.set("train_all_enabled", False)
                    # Drop cross-group permission without deleting local opt-in data.
                    data = self._groups()
                    for info in data.values():
                        info["global_members"] = []
                    self._save(data)
                    self._style_epoch += 1
                    self._style_model = None
                    self._style_dirty = False
                    self.set("own_corpus_v26", [])
                    self.set("imported_corpus_v26", [])
                    self._delete_checkpoint()
                    await utils.answer(message, "✅ Общая модель и импортированный/свой корпус удалены. Локальные корпуса сохранены.")
                else:
                    mode = rest.lower()
                    if self._style_mode() != mode:
                        self.set("style_mode", mode)
                        self._style_changed(erase=True)
                    status = await utils.answer(message, "🧠 Обучение: {}. Собираю разрешённый корпус...".format(mode))
                    groups, errors, added, local, model = await self._train_all()
                    await utils.answer(status or message,
                        "✅ Общее обучение включено\nГрупп просмотрено: {}\n"
                        "Сообщений участников в группах: {}\nОбщий корпус сленга: {}\n"
                        "Локальных моделей: {}\nОшибок доступа: {}\nLoss: {}\n"
                        "Для диалогов: !aiglobal или разрешённый ZIP/HTML/TXT.\nФайл: {}".format(
                            groups, added, len(self._style_rows()), local, errors,
                            "{:.3f}".format(model.loss) if model else "мало данных",
                            "nektoteam.npz" if self._model_path().is_file() else (self._file_error or "пока нет")))
            elif cmd == "set":
                target = self._group_id(rest)
                title = await self._enable_group(target)
                await utils.answer(message, "✅ NativeAI: <b>{}</b>\nID: <code>{}</code>\n"
                    "Автообщение включено по умолчанию. !aijoin — обучение на сообщениях участника.\n"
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
                    result = await self._answer(chat, rest, cmd == "gen")
                    await utils.answer(message, html.escape(result) if result else "Пока недостаточно данных. .nai stats")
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
                    "Сообщений: {}/{}\nТокенов: {}\nАвтоответы: {}\nОбучение: {}\nLoss: {}\n"
                    "Общие ответы: {}\nTrain all: {}\nОбщий корпус сленга: {}".format(
                        self.VERSION, chat, "ON" if group.get("enabled") else "OFF",
                        len(group.get("members", [])), len(messages), self.MAX_GROUP,
                        sum(len(tokens(x["text"])) for x in messages),
                        "ON" if group.get("auto") else "OFF",
                        "нужны новые данные" if model is None else "модель в RAM",
                        "{:.3f}".format(model.loss) if model else "—",
                        "ON" if self._chat_enabled() else "OFF",
                        "ON" if self.get("train_all_enabled", False) else "OFF",
                        len(self._style_rows())))
            else:
                await utils.answer(message, "🤖 <b>NektoTeam 2.8</b> — локальная нейросеть\n\n"
                    "<code>.nai set -100...</code> — подключить группу по ID\n"
                    "<code>.nai unset ID</code> — отключить группу\n"
                    "<code>.nai groups</code> — список групп\n"
                    "<code>.nai enable</code> — включить в текущей группе\n"
                    "<code>.nai auto on/off</code> — разговор без команды\n"
                    "<code>.nai train</code> — обучение вручную\n"
                    "<code>.nai chat on/off</code> — включить/выключить все ответы\n"
                    "<code>.nai train me</code> — свой стиль\n"
                    "<code>.nai train others</code> — чужой стиль из разрешённого корпуса\n"
                    "<code>.nai train all</code> — оба источника\n"
                    "<code>.nai import</code> — импорт ZIP/HTML-экспорта Telegram или TXT в Избранном\n"
                    "<code>.nai model</code> — отправить NPZ в Избранное\n"
                    "<code>.nai train all off/clear</code> — остановить/очистить общий корпус\n"
                    "<code>.nai ask вопрос</code> — спросить\n"
                    "<code>.nai gen текст</code> — нейрогенерация\n"
                    "<code>.nai stats</code> — корпус и loss\n"
                    "<code>.nai disable</code> — остановить\n"
                    "<code>.nai clear</code> — удалить данные группы\n\n"
                    "Участники: !aijoin, !aiglobal, !aileave, !ai вопрос. "
                    "Новые обычные сообщения разрешивших участников автоматически идут в корпус. "
                    "Обучение запускается раз в минуту при новых данных. Без сайтов и API.")
        except ValueError as e:
            await utils.answer(message, "❌ " + html.escape(str(e)[:200]))
        except Exception as e:
            await utils.answer(message, "❌ NativeAI: " + html.escape(type(e).__name__))
