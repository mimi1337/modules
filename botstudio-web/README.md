# BotStudio Web

Standalone web dashboard for Telegram Bot API bots by @hardst1ly. **Not a Hikka module**.

## Features
Password login, bot creation from BotFather token, start/stop, command and button editor, import/export without tokens, JSON persistence.

## Install on Ubuntu VPS

1. Install Python 3.8+, python3-venv, git and Caddy.
2. Clone the repo and install requirements:

    git clone https://github.com/mimi1337/modules.git
    cd modules/botstudio-web
    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt

3. Set environment variables and start:

    export BOTSTUDIO_PASSWORD='YOUR_LONG_RANDOM_PASSWORD'
    export BOTSTUDIO_HOST='127.0.0.1'
    export BOTSTUDIO_PORT='8765'
    export BOTSTUDIO_SECURE_COOKIE='1'
    .venv/bin/python server.py

For persistent operation use a dedicated systemd service and an EnvironmentFile (chmod 600). **Never commit the password or data/ folder to GitHub.**

## HTTPS

Set a DNS A record for e.g. panel.example.com to your VPS. Caddyfile:

    panel.example.com {
        reverse_proxy 127.0.0.1:8765
    }

Reload Caddy and open https://panel.example.com. Keep the backend bound to 127.0.0.1; do not expose port 8765 publicly. For local HTTP testing only, set BOTSTUDIO_SECURE_COOKIE=0.

## Migrating from Hikka BotStudio

This app runs independently from Hikka. Re-add your bot token in the web panel. You can export commands/buttons from the old Hikka module with .bsexport ID, and import the JSON in this web dashboard. **Stop the old Hikka bot before starting the same bot here**, or Telegram getUpdates polling conflicts will occur.

## Security

The login password is only read from BOTSTUDIO_PASSWORD. Session cookies use HttpOnly + SameSite=Strict and are signed. Mutating requests require CSRF token. Bot tokens remain in private data/bots.json (mode 0600) on the server, never returned to the web UI.

## API

GET /api/me, POST /api/login, POST /api/logout, GET/POST /api/bots, PUT/DELETE /api/bots/{id}, POST /api/bots/{id}/start, POST /api/bots/{id}/stop.
