# Holder Anonymous Bot 

Python Telegram bot using **FastAPI + Telegram Bot API + PostgreSQL**.
It does not use Telethon, MTProto, or a proxy.

## Features

- `/start` and personal `/link`
- Anonymous text messages and replies
- `/stop`
- Reply-based `/block` and `/unblock`
- Channel membership check
- Admin `/stats` and `/logs`
- Message reports to the configured admin
- PostgreSQL persistence

> Transparency: this bot forwards users' message content to the recipient and also stores it and sends a report to the configured admin. Tell users clearly before they use the bot.

## Requirements

- Python 3.11+
- A public HTTPS URL for the FastAPI app
- PostgreSQL database
- A Telegram bot token
- The bot must be an administrator in the required channel to reliably check membership.

## Environment variables

Configure these in your hosting provider's environment-variable settings:

- `BOT_TOKEN`: a newly generated bot token
- `ADMIN_ID`: numeric Telegram user ID of the admin
- `CHANNEL_USERNAME`: for example `@watch_holder_team`
- `CHANNEL_LINK`: channel invite/public URL
- `DATABASE_URL`: PostgreSQL connection URL
- `WEBHOOK_URL`: public base URL, without a trailing slash, e.g. `https://example.com`
- `WEBHOOK_SECRET`: random secret, 1–256 chars; use letters, numbers, `_` and `-`

Never commit `.env` or real credentials to GitHub.

## Run locally

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
```

Set environment variables, then run:

```bash
uvicorn main:app --host 0.0.0.0 --port 8000
```

The app configures Telegram's webhook on startup at:

`WEBHOOK_URL/telegram/webhook`

Check the service:

`GET /`

## Hosting

Use a hosting service that supports:
1. A continuously available HTTP web service (FastAPI/ASGI)
2. Public HTTPS inbound requests
3. Outbound HTTPS requests to `api.telegram.org`
4. A persistent PostgreSQL service

Set the start command to:

```bash
uvicorn main:app --host 0.0.0.0 --port $PORT
```

If your host does not provide `$PORT`, configure the port it documents.

A host that only runs static websites or sleeps/stops web processes is not suitable for a reliable webhook bot.

## Important behavior and limitations

- This version forwards text messages only. Photos, videos, documents, stickers, and voice messages are not forwarded.
- A recipient generally must have opened the bot and pressed Start before the bot can message them.
- The bot must be an admin in the channel for membership checks.
- The webhook endpoint checks Telegram's `X-Telegram-Bot-Api-Secret-Token` header.
- Logs show timestamps in UTC.
- Admin message reporting is retained from the original project; remove it only if you intentionally change the privacy behavior and inform users.
