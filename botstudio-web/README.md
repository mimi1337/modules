# BotStudio Web — GitHub Pages + API

**Веб-интерфейс (GitHub Pages):** https://mimi1337.github.io/modules/botstudio-web/

Автор: @hardst1ly. Это обычный веб-сайт, не Telegram Mini App и не Hikka-модуль.

## Как устроено

GitHub Pages раздаёт только HTML, CSS и JavaScript. Для запуска/остановки Telegram-ботов, безопасного хранения токенов и работы Telegram Bot API нужен сервер Python (API).

### 1. Включить GitHub Pages

Repo `mimi1337/modules` → Settings → Pages → Deploy from a branch → `main` / `(root)`. После успешной публикации зайди на https://mimi1337.github.io/modules/botstudio-web/

### 2. Запустить API на Ubuntu VPS

```bash
git clone https://github.com/mimi1337/modules.git
cd modules/botstudio-web
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
export BOTSTUDIO_PASSWORD='УКАЖИ_ДЛИННЫЙ_СЛУЧАЙНЫЙ_ПАРОЛЬ'
export BOTSTUDIO_HOST='127.0.0.1'
export BOTSTUDIO_PORT='8765'
export BOTSTUDIO_ALLOWED_ORIGIN='https://mimi1337.github.io'
.venv/bin/python server.py
```

Для постоянной работы используй systemd и закрытый EnvironmentFile (chmod 600); не оставляй процесс в SSH-терминале.

### 3. Домен и HTTPS для API

GitHub Pages работает через HTTPS и браузер **не разрешит** обращаться к HTTP API. Нужен HTTPS-адрес API на VPS (например `https://api.example.com`) с DNS-записью на IP сервера.

Caddyfile:

```caddyfile
api.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

Для Caddy открой порты 80/443, выполни `sudo systemctl reload caddy` и проверь сертификат. **Не открывай 8765 наружу.** В веб-панели вставь `https://api.example.com` в поле API и войди с `BOTSTUDIO_PASSWORD`.

API ограничивает CORS на `BOTSTUDIO_ALLOWED_ORIGIN`, использует подписанные Bearer-сессии и не отправляет Telegram-токены в браузер.

### Перенос ботов из Hikka

Это отдельный проект. Экспортируй настройки старой Hikka командой `.bsexport ID`, затем импортируй JSON через новую веб-панель. Переподключи токен от BotFather. **Останови старый Hikka polling** до запуска бота через новую панель, иначе будет конфликт Telegram `getUpdates`.

### Безопасность

Токены лежат в `data/bots.json` на VPS, права `0600`. Папка `data/` добавлена в `.gitignore`. Пароль необходимо хранить вне GitHub. Не передавай токены и пароль в публичных сообщениях. Сеанс браузера хранится в `sessionStorage` и истекает через 12 часов.

## API

`POST /api/login`, `GET /api/me`, `POST /api/logout`, `GET/POST /api/bots`, `PUT/DELETE /api/bots/{id}`, `POST /api/bots/{id}/start`, `POST /api/bots/{id}/stop`.
