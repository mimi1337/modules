# meta developer: @hardst1ly
"""BotStudio Web — standalone bot manager (Python 3.8+, aiohttp)."""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import tempfile
import time
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web

BASE = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("BOTSTUDIO_DATA", str(BASE / "data")))
DB_PATH = DATA_DIR / "bots.json"
SECRET_PATH = DATA_DIR / ".secret"
PASSWORD = os.getenv("BOTSTUDIO_PASSWORD", "")
HOST = os.getenv("BOTSTUDIO_HOST", "127.0.0.1")
PORT = int(os.getenv("BOTSTUDIO_PORT", "8765"))
SECURE_COOKIE = os.getenv("BOTSTUDIO_SECURE_COOKIE", "0") == "1"
PAGES_ORIGIN = "https://mimi1337.github.io"
ALLOWED_ORIGIN = os.getenv("BOTSTUDIO_ALLOWED_ORIGIN", PAGES_ORIGIN).rstrip("/")
if not ALLOWED_ORIGIN.startswith("https://"):
    raise SystemExit("BOTSTUDIO_ALLOWED_ORIGIN must be an HTTPS origin.")
BOT_TOKEN_RE = re.compile(r"^\d{5,20}:[A-Za-z0-9_-]{20,}$")
COMMAND_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
MAX_BOTS = 10
LOG = logging.getLogger("botstudio")


def write_private(path, data):
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix=".bs-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def clean_bot(bot):
    return {
        "id": bot["id"],
        "username": bot["username"],
        "enabled": bot.get("enabled", False),
        "commands": bot.get("commands", {}),
        "buttons": bot.get("buttons", {}),
        "error": bot.get("error", ""),
    }


def validate_config(obj):
    if not isinstance(obj, dict):
        raise ValueError("Ожидается JSON-объект")
    commands = obj.get("commands")
    buttons = obj.get("buttons")
    if not isinstance(commands, dict) or not isinstance(buttons, dict) or len(commands) > 50:
        raise ValueError("Не больше 50 команд, формат commands/buttons: object")
    for name, text in commands.items():
        if not isinstance(name, str) or not COMMAND_RE.fullmatch(name):
            raise ValueError("Некорректное имя команды: " + str(name)[:32])
        if not isinstance(text, str) or not 0 < len(text) <= 3000:
            raise ValueError("Ответ команды должен быть длиной 1–3000 символов")
    for name, items in buttons.items():
        if name not in commands or not isinstance(items, list) or len(items) > 16:
            raise ValueError("Кнопки привязываются к команде, максимум 16 на команду")
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("title"), str) or not isinstance(item.get("reply"), str):
                raise ValueError("Некорректная кнопка")
            if not 0 < len(item["title"]) <= 45 or not 0 < len(item["reply"]) <= 3000:
                raise ValueError("Длина названия кнопки 1–45, ответа 1–3000")
    return {"commands": commands, "buttons": buttons}


class Studio:
    def __init__(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(DATA_DIR, 0o700)
        if SECRET_PATH.exists():
            self.secret = bytes.fromhex(SECRET_PATH.read_text().strip())
        else:
            self.secret = secrets.token_bytes(32)
            fd = os.open(str(SECRET_PATH), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(self.secret.hex())
        try:
            self.bots = json.loads(DB_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.bots = {}
        if not isinstance(self.bots, dict):
            raise RuntimeError("Неверный формат bots.json")
        self.lock = asyncio.Lock()
        self.tasks = {}
        self.offsets = {}
        self.client = None
        self.attempts = {}

    def save(self):
        write_private(DB_PATH, self.bots)

    def sign(self, text):
        return hmac.new(self.secret, text.encode(), hashlib.sha256).hexdigest()

    def new_session(self):
        expiry = str(int(time.time()) + 60 * 60 * 12)
        nonce = secrets.token_hex(16)
        body = expiry + "." + nonce
        return body + "." + self.sign(body), nonce

    def validate_session(self, value):
        try:
            expiry, nonce, signature = value.split(".", 2)
            body = expiry + "." + nonce
            if int(expiry) < time.time() or not hmac.compare_digest(signature, self.sign(body)):
                return None
            return nonce
        except (AttributeError, ValueError):
            return None

    async def tg(self, token, method, payload=None):
        async with self.client.post("https://api.telegram.org/bot" + token + "/" + method, json=payload or {}) as resp:
            result = await resp.json(content_type=None)
            if not isinstance(result, dict) or not result.get("ok"):
                desc = str(result.get("description", "Telegram API error")) if isinstance(result, dict) else "Telegram API error"
                raise RuntimeError(desc.replace(token, "[redacted]")[:180])
            return result["result"]

    async def boot(self, app):
        self.client = ClientSession(timeout=ClientTimeout(total=40))
        for ident, bot in self.bots.items():
            if bot.get("enabled"):
                self.start(ident)

    async def shutdown(self, app):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.client:
            await self.client.close()

    def start(self, ident):
        task = self.tasks.get(ident)
        if task is None or task.done():
            self.tasks[ident] = asyncio.create_task(self.poll(ident))

    async def stop(self, ident):
        task = self.tasks.pop(ident, None)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def poll(self, ident):
        delay = 2
        while ident in self.bots and self.bots[ident].get("enabled"):
            bot = self.bots[ident]
            try:
                if delay == 2 and ident not in self.offsets:
                    info = await self.tg(bot["token"], "getWebhookInfo")
                    if info.get("url"):
                        raise RuntimeError("У бота активен webhook. Удали его в прежнем хостинге.")
                result = await self.tg(bot["token"], "getUpdates", {
                    "offset": self.offsets.get(ident, 0),
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                    "limit": 50
                })
                delay = 2
                bot["error"] = ""
                for update in result:
                    self.offsets[ident] = update["update_id"] + 1
                    try:
                        await self.handle_update(bot, update)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        LOG.warning("Update failed for %s: %s", ident, type(exc).__name__)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                bot["error"] = str(exc)[:180].replace(bot["token"], "[redacted]")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    @staticmethod
    def personalized(text, sender):
        name = str(sender.get("first_name", "друг"))
        username = str(sender.get("username", ""))
        return (text.replace("{first_name}", name)
                    .replace("{username}", username)
                    .replace("{user}", "@" + username if username else name)
                    .replace("{id}", str(sender.get("id", ""))))

    async def handle_update(self, bot, update):
        msg = update.get("message")
        if msg:
            text = msg.get("text", "")
            if not text.startswith("/"):
                return
            cmd = text.split()[0][1:].split("@")[0].lower()
            if cmd not in bot["commands"]:
                return
            buttons = bot.get("buttons", {}).get(cmd, [])
            markup = {"inline_keyboard": [
                [{"text": button["title"], "callback_data": "bs:" + cmd + ":" + str(i)}]
                for i, button in enumerate(buttons)
            ]} if buttons else None
            data = {
                "chat_id": msg["chat"]["id"],
                "text": self.personalized(bot["commands"][cmd], msg.get("from", {}))[:4096]
            }
            if markup:
                data["reply_markup"] = markup
            await self.tg(bot["token"], "sendMessage", data)
        cb = update.get("callback_query")
        if cb:
            parts = str(cb.get("data", "")).split(":")
            if len(parts) != 3 or parts[0] != "bs":
                return
            try:
                index = int(parts[2])
                item = bot.get("buttons", {}).get(parts[1], [])[index]
                if index < 0:
                    raise IndexError
            except (ValueError, IndexError):
                await self.tg(bot["token"], "answerCallbackQuery", {
                    "callback_query_id": cb["id"], "text": "Кнопка устарела"
                })
                return
            await self.tg(bot["token"], "answerCallbackQuery", {"callback_query_id": cb["id"]})
            if cb.get("message"):
                await self.tg(bot["token"], "sendMessage", {
                    "chat_id": cb["message"]["chat"]["id"],
                    "text": self.personalized(item["reply"], cb.get("from", {}))[:4096]
                })


studio = None


def http_error(message, status=400):
    return web.json_response({"error": message}, status=status)


@web.middleware
async def security(request, handler):
    origin = request.headers.get("Origin", "")
    cors = origin == ALLOWED_ORIGIN
    if request.method == "OPTIONS" and request.path.startswith("/api/"):
        response = web.Response(status=204) if cors else http_error("Origin not allowed", 403)
    else:
        if request.path.startswith("/api/"):
            if origin and not cors:
                return http_error("Origin not allowed", 403)
            if request.path not in ("/api/login", "/api/me"):
                token = request.headers.get("Authorization", "")
                if not token.startswith("Bearer ") or not studio.validate_session(token[7:]):
                    response = http_error("Требуется вход", 401)
                else:
                    response = await handler(request)
            else:
                response = await handler(request)
        else:
            response = await handler(request)
    if isinstance(response, web.StreamResponse):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        if cors:
            response.headers["Access-Control-Allow-Origin"] = ALLOWED_ORIGIN
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
            response.headers["Vary"] = "Origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; connect-src 'self'; img-src 'self'; frame-ancestors 'none'"
        )
    return response


async def index(request):
    return web.FileResponse(BASE / "index.html")


async def static_js(request):
    return web.FileResponse(BASE / "app.js")


async def login(request):
    ip = request.remote or "unknown"
    now = time.monotonic()
    attempts = [v for v in studio.attempts.get(ip, []) if now - v < 300]
    if len(attempts) >= 8:
        return http_error("Слишком много попыток. Попробуй позже.", 429)
    try:
        payload = await request.json()
    except Exception:
        return http_error("Некорректный JSON")
    password = payload.get("password", "")
    if not isinstance(password, str) or not hmac.compare_digest(
        hashlib.sha256(password.encode()).digest(), hashlib.sha256(PASSWORD.encode()).digest()
    ):
        attempts.append(now)
        studio.attempts[ip] = attempts
        return http_error("Неверный пароль", 401)
    studio.attempts.pop(ip, None)
    session, nonce = studio.new_session()
    return web.json_response({"ok": True, "session": session})



async def me(request):
    bearer = request.headers.get("Authorization", "")
    if not bearer.startswith("Bearer ") or not studio.validate_session(bearer[7:]):
        return web.json_response({"authenticated": False}, status=401)
    return web.json_response({"authenticated": True})


async def logout(request):
    return web.json_response({"ok": True})


async def list_bots(request):
    return web.json_response({"bots": [clean_bot(bot) for bot in studio.bots.values()]})


async def create_bot(request):
    try:
        data = await request.json()
        token = data.get("token", "")
        if not isinstance(token, str) or not BOT_TOKEN_RE.fullmatch(token):
            raise ValueError("Некорректный токен BotFather")
        async with studio.lock:
            if len(studio.bots) >= MAX_BOTS:
                raise ValueError("Лимит: 10 ботов")
            result = await studio.tg(token, "getMe")
            ident = str(result["id"])
            if ident in studio.bots:
                raise ValueError("Этот бот уже добавлен")
            studio.bots[ident] = {
                "id": ident, "token": token, "username": result.get("username", "unknown"),
                "enabled": False, "commands": {"start": "Привет, {first_name}!"},
                "buttons": {}
            }
            studio.save()
            return web.json_response(clean_bot(studio.bots[ident]), status=201)
    except (ValueError, RuntimeError) as exc:
        return http_error(str(exc))


async def edit_bot(request):
    ident = request.match_info["ident"]
    try:
        payload = await request.json()
        cfg = validate_config(payload)
        async with studio.lock:
            if ident not in studio.bots:
                return http_error("Бот не найден", 404)
            studio.bots[ident].update(cfg)
            studio.save()
            return web.json_response(clean_bot(studio.bots[ident]))
    except ValueError as exc:
        return http_error(str(exc))


async def toggle_bot(request):
    ident = request.match_info["ident"]
    action = request.match_info["action"]
    if ident not in studio.bots:
        return http_error("Бот не найден", 404)
    async with studio.lock:
        bot = studio.bots[ident]
        bot["enabled"] = action == "start"
        studio.save()
        if action == "start":
            studio.start(ident)
        else:
            await studio.stop(ident)
    return web.json_response(clean_bot(bot))


async def delete_bot(request):
    ident = request.match_info["ident"]
    async with studio.lock:
        if ident not in studio.bots:
            return http_error("Бот не найден", 404)
        studio.bots[ident]["enabled"] = False
        await studio.stop(ident)
        studio.bots.pop(ident)
        studio.save()
    return web.json_response({"ok": True})


def main():
    global studio
    if len(PASSWORD) < 12:
        raise SystemExit("Set BOTSTUDIO_PASSWORD (at least 12 characters) before starting.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    studio = Studio()
    app = web.Application(middlewares=[security], client_max_size=1024 * 1024)
    app.on_startup.append(studio.boot)
    app.on_cleanup.append(studio.shutdown)
    app.router.add_get("/", index)
    app.router.add_get("/app.js", static_js)
    app.router.add_post("/api/login", login)
    app.router.add_get("/api/me", me)
    app.router.add_post("/api/logout", logout)
    app.router.add_get("/api/bots", list_bots)
    app.router.add_post("/api/bots", create_bot)
    app.router.add_put("/api/bots/{ident}", edit_bot)
    app.router.add_post("/api/bots/{ident}/{action:start|stop}", toggle_bot)
    app.router.add_delete("/api/bots/{ident}", delete_bot)
    LOG.info("BotStudio Web listening on %s:%d", HOST, PORT)
    web.run_app(app, host=HOST, port=PORT, print=None)


if __name__ == "__main__":
    main()
