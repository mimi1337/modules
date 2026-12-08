# MiMi BotHost

Linux, Python 3.8+, Hikka running under a non-root account. For personal, trusted projects only. A venv and subprocess are not a security boundary. The IDE and bots currently share the Hikka OS account. For untrusted code, use a separate isolated VPS or a separately managed service account; this module does not provision one.

Install git, Python venv support and code-server using the official instructions: https://coder.com/docs/code-server/install . Ensure code-server is available on PATH for the Hikka service. No automatic sudo or shell installers are run by the module.

## First use (Saved Messages)
- .dlmod https://raw.githubusercontent.com/mimi1337/modules/main/bothost.py
- .bot create MyBot
- .bot web MyBot

By default code-server listens only on 127.0.0.1:8765 with a generated password. Read the password from the private config.yaml path shown by the command, using SSH as the service account. Never post the password or config in Telegram. On your own computer run:
```sh
ssh -N -L 8765:127.0.0.1:8765 USER@VPS
```
Use the link supplied by .bot web. Keep the SSH connection open.

For a direct public HTTPS URL, configure a reverse proxy with valid TLS and WebSocket support pointing to 127.0.0.1:8765, then set web_url in .config BotHost. Keep password authentication enabled. Do not expose the backend port. Follow https://coder.com/docs/code-server/guide/ .

## Commands
- .bot create NAME / .bot add NAME (reply to ZIP/PY) / .bot git URL [NAME]
- .bot web [NAME] / .bot web stop
- .bot entry NAME main.py
- .bot deps NAME (installs requirements.txt in separate venv)
- .bot start NAME / .bot stop NAME / .bot restart NAME
- .bot list / .bot info NAME / .bot logs NAME
- .bot autostart NAME on / .bot autorestart NAME on
- .bot update NAME (stopped GitHub projects; fast-forward only)
- .bot export NAME / .bot delete NAME confirm

Import does not execute code. Only install dependencies and run projects you trust. Logs may contain secrets; displayed Bot API tokens are redacted but other secrets may remain. Export skips common sensitive files, not embedded credentials. Do not share exports without inspection. IDE terminal is privileged as the Hikka user, not a sandbox.

Autostart runs after Hikka loads; it is not an independent systemd supervisor. Graceful unload stops tracked bot and IDE processes. Abrupt VPS/Hikka crashes can require manual cleanup. A GitHub commit does not establish that runtime tests passed.
