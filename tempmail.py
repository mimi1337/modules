# meta developer: @hardst1ly
# requires: aiohttp
import asyncio
import html
import json
import re
import secrets

import aiohttp
from .. import loader, utils


@loader.tds
class TempMailMod(loader.Module):
    """Один временный почтовый ящик через https://mail.tm."""
    strings = {"name": "TempMail"}
    VERSION = "1.2.0"
    BASE = "https://api.mail.tm"

    def __init__(self):
        self._lock = asyncio.Lock()
        self._box = None
        self._seen = set()
        self._ids = []
        self._task = None

    async def client_ready(self):
        self._owner = (await self._client.get_me()).id

    async def on_unload(self):
        if self._task:
            self._task.cancel()
        self._box = None
        self._ids = []
        self._seen.clear()

    async def _api(self, method, path, payload=None, token=None):
        headers = {"Accept": "application/ld+json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.request(method, self.BASE + path, json=payload,
                                       headers=headers, allow_redirects=False) as response:
                if response.status == 429:
                    raise ValueError("Mail.tm: лимит запросов")
                if response.status not in (200, 201, 204):
                    raise ValueError("Mail.tm: HTTP {}".format(response.status))
                if response.status == 204:
                    return {}
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > 2 * 1048576:
                        raise ValueError("Слишком большой ответ API")
                return json.loads(data)

    def _require(self):
        if not self._box:
            raise ValueError("Нет активного ящика. Используй .tm new")

    @staticmethod
    def _id(value):
        value = str(value)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
            raise ValueError("Некорректный ID")
        return value

    async def _messages(self):
        self._require()
        result = await self._api("GET", "/messages?page=1", token=self._box["token"])
        return result.get("hydra:member", [])

    def _start_watch(self, message):
        if self._task:
            self._task.cancel()
        reply = getattr(message, "reply_to", None)
        topic_id = None
        if getattr(reply, "forum_topic", False):
            topic_id = getattr(reply, "reply_to_top_id", None) or getattr(reply, "reply_to_msg_id", None)
        self._task = asyncio.ensure_future(self._poll(message.chat_id, topic_id))

    @staticmethod
    def _format_mail(m, title):
        sender = str((m.get("from") or {}).get("address", ""))[:160]
        subject = str(m.get("subject") or "Без темы")[:160]
        body = str(m.get("text") or "Нет текстовой части письма")
        return "{}\n\nОт: {}\nТема: {}\n\n{}{}".format(
            title, sender, subject, body[:1500],
            "\n\n[Текст сокращён. Полный просмотр: .tm inbox / .tm read N]"
            if len(body) > 1500 else "")

    async def _poll(self, chat_id, topic_id):
        while True:
            await asyncio.sleep(15)
            async with self._lock:
                if not self._box:
                    return
                try:
                    messages = await self._messages()
                    fresh = [m for m in messages if m.get("id") and m["id"] not in self._seen]
                    for item in reversed(fresh):
                        mid = self._id(item["id"])
                        if mid in self._seen:
                            continue
                        mail = await self._api("GET", "/messages/" + mid, token=self._box["token"])
                        await self._client.send_message(
                            chat_id, self._format_mail(mail, "📩 ПРИШЛО СООБЩЕНИЕ"),
                            reply_to=topic_id, parse_mode=None, link_preview=False)
                        self._seen.add(mid)
                except Exception:
                    continue

    @loader.owner
    async def tmcmd(self, message):
        """new | address | inbox | read N | watch on/off | delete confirm | help."""
        if not message.out or message.sender_id != self._owner:
            return
        parts = (utils.get_args_raw(message) or "").strip().lower().split()
        action = parts[0] if parts else "help"
        try:
            async with self._lock:
                if action == "new" and len(parts) == 1:
                    if self._box:
                        raise ValueError("Ящик уже существует. .tm address")
                    domains = await self._api("GET", "/domains?page=1")
                    available = [d["domain"] for d in domains.get("hydra:member", [])
                                 if d.get("isActive") and not d.get("isPrivate") and d.get("domain")]
                    if not available:
                        raise ValueError("Mail.tm: нет доступных доменов")
                    address = "mimi" + secrets.token_hex(8) + "@" + available[0]
                    data = {"address": address, "password": secrets.token_urlsafe(32)}
                    account = await self._api("POST", "/accounts", data)
                    token = await self._api("POST", "/token", data)
                    self._box = {"address": address, "id": self._id(account["id"]), "token": token["token"]}
                    self._seen.clear()
                    self._ids = []
                    self._start_watch(message)
                    out = "📧 <b>TempMail</b>\n<code>" + html.escape(address) + "</code>\n\n🔔 Новые письма будут приходить в этот чат (проверка каждые 15 сек).\nУчастники чата увидят содержимое. После перезапуска модуля доступ теряется."
                elif action == "address" and len(parts) == 1:
                    self._require()
                    out = "📧 <code>" + html.escape(self._box["address"]) + "</code>"
                elif action == "inbox" and len(parts) == 1:
                    messages = [m for m in await self._messages() if m.get("id")][:10]
                    self._ids = [self._id(m["id"]) for m in messages]
                    lines = ["📬 TempMail · Входящие"]
                    for i, m in enumerate(messages, 1):
                        sender = (m.get("from") or {}).get("address", "")
                        lines.append("{}. {}\nОт: {}".format(i, str(m.get("subject") or "Без темы")[:120], str(sender)[:100]))
                    if not messages:
                        lines.append("Писем пока нет")
                    else:
                        lines.append("Читать: .tm read 1")
                    out = html.escape("\n\n".join(lines))
                elif action == "read" and len(parts) == 2:
                    self._require()
                    if not re.fullmatch(r"[0-9]{1,2}", parts[1]):
                        raise ValueError("Укажи номер письма из .tm inbox")
                    n = int(parts[1])
                    if not 1 <= n <= len(self._ids):
                        raise ValueError("Сначала .tm inbox, затем номер письма")
                    m = await self._api("GET", "/messages/" + self._ids[n - 1], token=self._box["token"])
                    body = str(m.get("text") or "Нет текстовой части письма")
                    header = "📨 {}\nОт: {}\n\n".format(str(m.get("subject") or "")[:160], str((m.get("from") or {}).get("address", ""))[:160])
                    out = html.escape(header + body[:3000] + ("\n\n[Текст сокращён]" if len(body) > 3000 else ""))
                elif action == "watch" and len(parts) == 2 and parts[1] in ("on", "off"):
                    if parts[1] == "on":
                        self._require()
                        self._seen = {m["id"] for m in await self._messages() if m.get("id")}
                        self._start_watch(message)
                        out = "✅ Автодоставка новых писем включена в этом чате (каждые 15 сек)"
                    else:
                        if self._task:
                            self._task.cancel()
                            self._task = None
                        out = "✅ Уведомления выключены"
                elif parts == ["delete", "confirm"]:
                    self._require()
                    await self._api("DELETE", "/accounts/" + self._box["id"], token=self._box["token"])
                    self._box = None
                    self._ids = []
                    self._seen.clear()
                    if self._task:
                        self._task.cancel()
                        self._task = None
                    out = "✅ Ящик удалён"
                else:
                    out = ("📧 <b>TempMail v1.2</b> · <a href=\"https://mail.tm\">Mail.tm</a>\n\n"
                           "<code>.tm new</code> — создать ящик и включить автодоставку\n"
                           "<code>.tm address</code> — адрес\n"
                           "<code>.tm inbox</code> — входящие\n"
                           "<code>.tm read 1</code> — прочитать письмо №1\n"
                           "<code>.tm watch on/off</code> — уведомления\n"
                           "<code>.tm delete confirm</code> — удалить ящик\n\n"
                           "Адрес и письма выводятся в чат команды; участники чата увидят результат. Один ящик, токен только в RAM. "
                           "После перезапуска доступ теряется.")
            await utils.answer(message, out)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            await utils.answer(message, "❌ TempMail: " + html.escape(reason))
