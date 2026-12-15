# meta developer: @hardst1ly
"""MiMi Me: local, incremental learning from the owner's Telegram messages."""
import asyncio
import contextlib
import html
import os
import re
import sqlite3
import stat
import time
from pathlib import Path

from .. import loader, utils

__version__ = (1, 0, 0)

# Best-effort privacy filter. This is not a general secret detector.
SECRET = re.compile(
    r"(?i)(?:\b(?:password|passwd|пароль|api[ _-]?key|access[ _-]?token|"
    r"private[ _-]?key|seed phrase|код подтверждения|verification code|"
    r"one.time password|otp)\b|"
    r"\b(?:ibk_|ibp_|sk-|ghp_|github_pat_|xox[baprs]-)[A-Za-z0-9_-]{8,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b|"
    r"https?://\S*[?&](?:_?token|key|secret|password|auth|code)=|"
    r"\bBearer\s+[A-Za-z0-9._~-]{8,})"
)
EMOJI = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
WORD = re.compile(r"[^\W\d_]+", re.UNICODE)


@loader.tds
class MiMiMeMod(loader.Module):
    """Локальная память собственного стиля общения. Без автоответов и внешнего API."""
    strings = {"name": "MiMiMe"}

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("history_limit", 500, "Сколько своих сообщений изучать за проход в каждом чате.",
                               validator=loader.validators.Integer(minimum=10, maximum=5000)),
            loader.ConfigValue("max_samples", 100000, "Максимум локальных примеров.",
                               validator=loader.validators.Integer(minimum=1000, maximum=200000)),
        )
        self._scan_task = None
        self._enabled = False
        self._db_local = None
        self._owner = None
        self._progress = {"chats": 0, "read": 0, "new": 0, "errors": 0}
        self._last = "Не запускалось"
        self._lock = asyncio.Lock()

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)
        self._excluded = {int(v) for v in self.get("excluded", [])}
        # Deliberately do not include Saved Messages, service chats or bot DMs.
        self._excluded.add(self._owner)
        self._excluded.add(777000)
        self._open_db()
        self._enabled = bool(self.get("enabled", False))
        if self._enabled:
            self._begin_scan()

    def _open_db(self):
        roots = (Path("/data/runtime/mimime"), Path.home() / ".local/share/mimime")
        for base in roots:
            if str(base).startswith("/data/") and not Path("/data").is_dir():
                continue
            db = None
            try:
                root = base / str(self._owner)
                root.mkdir(mode=0o700, parents=True, exist_ok=True)
                info = root.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    continue
                path = root / "memory.sqlite3"
                fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                        raise OSError("Unsafe database permissions")
                finally:
                    os.close(fd)
                db = sqlite3.connect(str(path), timeout=3)
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("PRAGMA secure_delete=ON")
                db.execute("""CREATE TABLE IF NOT EXISTS samples (
                    chat INTEGER NOT NULL, mid INTEGER NOT NULL,
                    kind TEXT NOT NULL, target INTEGER,
                    reply_mid INTEGER, ts INTEGER NOT NULL, text TEXT NOT NULL,
                    chars INTEGER NOT NULL, words INTEGER NOT NULL,
                    emoji INTEGER NOT NULL, question INTEGER NOT NULL,
                    lowercase INTEGER NOT NULL,
                    PRIMARY KEY(chat,mid))""")
                db.execute("CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts)")
                db.execute("CREATE INDEX IF NOT EXISTS samples_target ON samples(target,ts)")
                db.commit()
                self._db_local = db
                self._path = path
                return
            except (OSError, sqlite3.Error):
                if db:
                    db.close()
        raise ValueError("Нет безопасной доступной папки для базы MiMi Me.")

    def _text(self, message):
        if getattr(message, "action", None) or getattr(message, "via_bot_id", None):
            return None
        if getattr(message, "fwd_from", None):
            return None
        text = (getattr(message, "raw_text", None) or "").strip()
        if not text or len(text) > 10000 or SECRET.search(text):
            return None
        try:
            prefix = self.get_prefix()
        except Exception:
            prefix = "."
        if text.startswith((".", "/", "!", "#")) or (prefix and text.startswith(prefix)):
            return None
        if text.isdecimal() or len(text.split()) == 1 and len(text) > 40:
            return None
        # Links can contain credentials not recognized by the regex.
        if re.search(r"https?://|tg://", text, re.I):
            return None
        return text[:2000]

    def _own(self, message):
        # Require actual owner attribution. Anonymous posts are ambiguous,
        # even when a channel belongs to the owner.
        return bool(getattr(message, "out", False) or getattr(message, "sender_id", None) == self._owner) and getattr(message, "sender_id", None) == self._owner

    @staticmethod
    def _kind(message):
        if getattr(message, "is_group", False):
            return "group"
        if getattr(message, "is_channel", False):
            return "channel"
        return "private"

    async def _target(self, message, chat, kind):
        target = chat if kind == "private" and chat > 0 else None
        reply_mid = getattr(message, "reply_to_msg_id", None)
        if reply_mid:
            try:
                reply = await asyncio.wait_for(message.get_reply_message(), timeout=4)
                if reply and getattr(reply, "chat_id", None) == chat:
                    value = getattr(reply, "sender_id", None)
                    if isinstance(value, int):
                        target = value
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        return target, reply_mid

    async def _learn(self, message, *, live=False):
        if not self._enabled or not self._db_local or not self._own(message):
            return False
        if live and getattr(message, "edit_date", None):
            return False
        chat = getattr(message, "chat_id", None)
        mid = getattr(message, "id", None)
        if not isinstance(chat, int) or not isinstance(mid, int) or chat in self._excluded:
            return False
        text = self._text(message)
        if not text:
            return False
        kind = self._kind(message)
        if kind == "private":
            try:
                peer = await asyncio.wait_for(message.get_chat(), timeout=4)
                if peer is None or getattr(peer, "bot", False):
                    return False
            except asyncio.CancelledError:
                raise
            except Exception:
                return False
        # Avoid fetching reply context again for known records.
        if self._db_local.execute("SELECT 1 FROM samples WHERE chat=? AND mid=?", (chat, mid)).fetchone():
            return False
        target, reply_mid = await self._target(message, chat, kind)
        if not self._enabled or not self._db_local or chat in self._excluded:
            return False
        date = getattr(message, "date", None)
        ts = int(date.timestamp()) if date else int(time.time())
        letters = [c for c in text if c.isalpha()]
        row = (chat, mid, kind, target, reply_mid, ts, text, len(text),
               len(WORD.findall(text)), int(bool(EMOJI.search(text))),
               int("?" in text), int(bool(letters) and not any(c.isupper() for c in letters)))
        db = self._db_local
        cur = db.execute("INSERT OR IGNORE INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
        if cur.rowcount:
            db.execute("""DELETE FROM samples WHERE rowid IN (
                SELECT rowid FROM samples ORDER BY ts DESC, rowid DESC LIMIT -1 OFFSET ?)""",
                       (int(self.config["max_samples"]),))
        db.commit()
        return bool(cur.rowcount)

    def _begin_scan(self):
        if self._scan_task and not self._scan_task.done():
            return
        self._progress = {"chats": 0, "read": 0, "new": 0, "errors": 0}
        self._last = "Сканирование"
        self._scan_task = self.create_task(self._scan(), name="mimime-history")

    async def _scan(self):
        try:
            async for dialog in self._client.iter_dialogs():
                if not self._enabled:
                    break
                chat = getattr(dialog, "id", None)
                if chat in self._excluded or getattr(dialog.entity, "bot", False):
                    continue
                self._progress["chats"] += 1
                try:
                    # Telegram-side filtering: only the owner's messages.
                    # Broadcast/anonymous posts without owner attribution are skipped.
                    async for m in self._client.iter_messages(
                        dialog.entity, from_user="me", limit=int(self.config["history_limit"]), wait_time=1
                    ):
                        if not self._enabled or chat in self._excluded:
                            break
                        self._progress["read"] += 1
                        if await self._learn(m):
                            self._progress["new"] += 1
                        if self._progress["read"] % 25 == 0:
                            await asyncio.sleep(0.1)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._progress["errors"] += 1
                    if "FloodWait" in type(exc).__name__:
                        delay = int(getattr(exc, "seconds", 60))
                        self._last = "Telegram FloodWait: {} сек.".format(delay)
                        # Don't repeatedly hammer Telegram when rate-limited.
                        return
                await asyncio.sleep(0.4)
            self._last = "История обработана" if self._enabled else "Остановлено"
        except asyncio.CancelledError:
            self._last = "Остановлено"
            raise
        except Exception as exc:
            self._last = "Сканирование прервано: " + type(exc).__name__

    async def _cancel_scan(self):
        task = self._scan_task
        self._scan_task = None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @loader.watcher("out")
    async def watcher(self, message):
        if not self._enabled:
            return
        try:
            await self._learn(message, live=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Don't expose private message contents in the userbot log.
            self._progress["errors"] += 1

    def _stats(self):
        db = self._db_local
        n, chats, targets, avg, words, emoji, question, lower = db.execute(
            """SELECT count(*),count(DISTINCT chat),count(DISTINCT target),
               avg(chars),avg(words),avg(emoji),avg(question),avg(lowercase) FROM samples"""
        ).fetchone()
        kinds = dict(db.execute("SELECT kind,count(*) FROM samples GROUP BY kind").fetchall())
        p = self._progress
        return (
            "🧠 <b>MiMi Me</b>\n"
            "Обучение: {}\nИстория: {}\n"
            "Примеров: {} · Чатов: {} · Собеседников: {}\n"
            "Лички: {} · Группы: {} · Каналы: {}\n"
            "Стиль: {:.0f} симв. / {:.1f} слов\n"
            "Эмодзи: {:.0%} · Вопросы: {:.0%} · Нижний регистр: {:.0%}\n"
            "Проход: {} чатов / {} сообщений / +{} / {} ошибок"
        ).format("ON" if self._enabled else "OFF", html.escape(self._last),
                 n, chats, targets, kinds.get("private", 0), kinds.get("group", 0), kinds.get("channel", 0),
                 avg or 0, words or 0, emoji or 0, question or 0, lower or 0,
                 p["chats"], p["read"], p["new"], p["errors"])

    def get_examples(self, chat_id, target_id=None, limit=12):
        """Local retrieval interface for a future model; never sends messages."""
        if not self._db_local:
            return []
        count = min(50, max(1, int(limit)))
        rows = self._db_local.execute(
            """SELECT text FROM samples ORDER BY
               CASE WHEN chat=? AND target=? THEN 0 WHEN chat=? THEN 1
                    WHEN target=? THEN 2 ELSE 3 END,ts DESC LIMIT ?""",
            (chat_id, target_id, chat_id, target_id, count)).fetchall()
        return [r[0] for r in rows]

    @loader.owner
    async def mecmd(self, message):
        """on | off | stats | rescan | exclude | include | clear confirm"""
        if not getattr(message, "out", False):
            return
        arg = (utils.get_args_raw(message) or "stats").strip().lower()
        async with self._lock:
            try:
                if arg == "on":
                    self._enabled = True
                    self.set("enabled", True)
                    self._begin_scan()
                    out = "🧠 Обучение включено. История + новые сообщения."
                elif arg == "off":
                    self._enabled = False
                    self.set("enabled", False)
                    await self._cancel_scan()
                    out = "⏹ Обучение выключено."
                elif arg == "rescan":
                    if not self._enabled:
                        raise ValueError("Сначала .me on")
                    self._begin_scan()
                    out = "🧠 Сканирование истории."
                elif arg == "exclude":
                    chat = int(message.chat_id)
                    self._excluded.add(chat)
                    self.set("excluded", sorted(self._excluded))
                    self._db_local.execute("DELETE FROM samples WHERE chat=?", (chat,))
                    self._db_local.commit()
                    out = "✅ Чат исключён, его примеры удалены."
                elif arg == "include":
                    chat = int(message.chat_id)
                    if chat in (self._owner, 777000):
                        raise ValueError("Избранное и служебный чат не изучаются.")
                    self._excluded.discard(chat)
                    self.set("excluded", sorted(self._excluded))
                    out = "✅ Чат включён."
                elif arg == "clear confirm":
                    self._enabled = False
                    self.set("enabled", False)
                    await self._cancel_scan()
                    self._db_local.execute("DELETE FROM samples")
                    self._db_local.commit()
                    self._db_local.execute("VACUUM")
                    out = "✅ Локальная память очищена. Обучение выключено."
                elif arg in ("stats", "status"):
                    out = self._stats()
                else:
                    out = ("<code>.me on</code> — история + новые сообщения\n"
                           "<code>.me off</code> — стоп\n<code>.me stats</code> — статистика\n"
                           "<code>.me rescan</code> — новый проход\n"
                           "<code>.me exclude</code> / <code>.me include</code> — текущий чат\n"
                           "<code>.me clear confirm</code> — очистить память")
                await utils.answer(message, out)
            except Exception as exc:
                await utils.answer(message, "❌ MiMi Me: " + html.escape(str(exc) if isinstance(exc, ValueError) else type(exc).__name__))

    async def on_unload(self):
        self._enabled = False
        await self._cancel_scan()
        if self._db_local:
            self._db_local.close()
            self._db_local = None
