
import os
import logging
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import httpx
from fastapi import FastAPI, Header, HTTPException, Request

# ---------------- CONFIGURATION ----------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("holder_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip())
except ValueError:
    raise RuntimeError("ADMIN_ID must be a valid numeric Telegram ID")

CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "").strip()
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

WEBHOOK_PATH = "/telegram/webhook"

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace(
        "postgres://", "postgresql://", 1
    )

pool: asyncpg.Pool | None = None
http: httpx.AsyncClient | None = None
BOT_API = ""


# ---------------- TELEGRAM API ----------------

async def telegram(
    method: str,
    data: dict[str, Any] | None = None
) -> Any:

    if http is None:
        raise RuntimeError("HTTP client is not initialized")

    response = await http.post(
        f"{BOT_API}/{method}",
        json=data or {}
    )

    if response.is_error:
        log.error(
            "Telegram API error: method=%s status=%s response=%s",
            method,
            response.status_code,
            response.text
        )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError(
            f"Telegram API error in {method}: {result}"
        )

    return result.get("result")


async def send_message(
    chat_id: int,
    text: str,
    reply_markup=None
):

    data = {
        "chat_id": chat_id,
        "text": text
    }

    if reply_markup is not None:
        data["reply_markup"] = reply_markup

    return await telegram("sendMessage", data)


async def answer_callback(
    callback_id: str,
    text: str = "",
    alert: bool = False
):

    await telegram("answerCallbackQuery", {
        "callback_query_id": callback_id,
        "text": text,
        "show_alert": alert,
    })


# ---------------- DATABASE ----------------

async def init_database():

    global pool

    pool = await asyncpg.create_pool(
        DATABASE_URL,
        min_size=1,
        max_size=5
    )

    async with pool.acquire() as conn:

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS active_targets (
                user_id BIGINT PRIMARY KEY,
                target_id BIGINT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS reply_map (
                receiver_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                sender_id BIGINT NOT NULL,
                PRIMARY KEY (receiver_id, message_id)
            );

            CREATE TABLE IF NOT EXISTS blocked_users (
                owner_id BIGINT NOT NULL,
                sender_id BIGINT NOT NULL,
                PRIMARY KEY (owner_id, sender_id)
            );

            CREATE TABLE IF NOT EXISTS message_logs (
                id BIGSERIAL PRIMARY KEY,
                sender_id BIGINT NOT NULL,
                receiver_id BIGINT NOT NULL,
                message TEXT NOT NULL,
                message_type TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)

    log.info("Database initialized successfully")


async def get_target(user_id: int):

    async with pool.acquire() as conn:

        return await conn.fetchval(
            "SELECT target_id FROM active_targets WHERE user_id=$1",
            user_id
        )


async def set_target(user_id: int, target_id: int):

    async with pool.acquire() as conn:

        await conn.execute("""
            INSERT INTO active_targets(user_id, target_id)
            VALUES($1, $2)
            ON CONFLICT(user_id)
            DO UPDATE SET target_id=EXCLUDED.target_id
        """, user_id, target_id)


async def remove_target(user_id: int):

    async with pool.acquire() as conn:

        await conn.execute(
            "DELETE FROM active_targets WHERE user_id=$1",
            user_id
        )


async def is_blocked(owner_id: int, sender_id: int) -> bool:

    async with pool.acquire() as conn:

        result = await conn.fetchval("""
            SELECT EXISTS(
                SELECT 1 FROM blocked_users
                WHERE owner_id=$1 AND sender_id=$2
            )
        """, owner_id, sender_id)

        return bool(result)


async def block_user(owner_id: int, sender_id: int):

    async with pool.acquire() as conn:

        await conn.execute("""
            INSERT INTO blocked_users(owner_id, sender_id)
            VALUES($1, $2)
            ON CONFLICT DO NOTHING
        """, owner_id, sender_id)


async def unblock_user(owner_id: int, sender_id: int):

    async with pool.acquire() as conn:

        await conn.execute("""
            DELETE FROM blocked_users
            WHERE owner_id=$1 AND sender_id=$2
        """, owner_id, sender_id)


async def save_reply(
    receiver_id: int,
    message_id: int,
    sender_id: int
):

    async with pool.acquire() as conn:

        await conn.execute("""
            INSERT INTO reply_map(receiver_id, message_id, sender_id)
            VALUES($1, $2, $3)
            ON CONFLICT(receiver_id, message_id)
            DO UPDATE SET sender_id=EXCLUDED.sender_id
        """, receiver_id, message_id, sender_id)


async def get_reply_sender(receiver_id: int, message_id: int):

    async with pool.acquire() as conn:

        return await conn.fetchval("""
            SELECT sender_id FROM reply_map
            WHERE receiver_id=$1 AND message_id=$2
        """, receiver_id, message_id)


async def log_message(
    sender_id: int,
    receiver_id: int,
    message: str,
    message_type: str
):

    async with pool.acquire() as conn:

        await conn.execute("""
            INSERT INTO message_logs(
                sender_id, receiver_id, message, message_type
            )
            VALUES($1, $2, $3, $4)
        """, sender_id, receiver_id, message, message_type)

    report = (
        "📩 MESSAGE REPORT\n\n"
        f"Type: {message_type}\n"
        f"Sender ID: {sender_id}\n"
        f"Receiver ID: {receiver_id}\n\n"
        f"Message:\n{message[:3500]}"
    )

    try:
        await send_message(ADMIN_ID, report)

    except Exception:
        log.exception("Could not send message report to admin")


# ---------------- MEMBERSHIP ----------------

async def check_membership(user_id: int) -> bool | None:

    try:

        member = await telegram("getChatMember", {
            "chat_id": CHANNEL_USERNAME,
            "user_id": user_id,
        })

        status = member.get("status")

        if status in ("creator", "administrator", "member"):
            return True

        if status == "restricted":
            return bool(member.get("is_member"))

        return False

    except Exception:

        log.exception(
            "Membership check failed for user %s",
            user_id
        )

        return None


async def send_join_message(chat_id: int):

    await send_message(
        chat_id,
        "🔒 برای استفاده از ربات باید عضو کانال ما باشید.\n\n"
        "ابتدا عضو کانال شوید و سپس دکمه بررسی عضویت را بزنید.",
        reply_markup={
            "inline_keyboard": [
                [{
                    "text": "📢 عضویت در کانال",
                    "url": CHANNEL_LINK
                }],
                [{
                    "text": "✅ بررسی عضویت",
                    "callback_data": "check_membership"
                }],
            ]
        },
    )


async def require_membership(
    user_id: int,
    chat_id: int
) -> bool:

    if user_id == ADMIN_ID:
        return True

    result = await check_membership(user_id)

    if result is False:

        await send_join_message(chat_id)
        return False

    if result is None:

        await send_message(
            chat_id,
            "⚠️ امکان بررسی عضویت وجود ندارد. لطفاً بعداً دوباره تلاش کنید."
        )

        return False

    return True


# ---------------- CALLBACK HANDLER ----------------

async def handle_callback(update: dict):

    callback = update["callback_query"]

    data = callback.get("data", "")
    user_id = callback["from"]["id"]

    message = callback.get("message")

    if not message:
        await answer_callback(
            callback["id"],
            "این درخواست دیگر معتبر نیست.",
            True
        )
        return

    chat_id = message["chat"]["id"]

    if data == "check_membership":

        if user_id == ADMIN_ID:

            await answer_callback(
                callback["id"],
                "دسترسی مدیر تأیید شد."
            )

            return

        result = await check_membership(user_id)

        if result is True:

            await answer_callback(
                callback["id"],
                "عضویت شما تأیید شد."
            )

            await send_message(
                chat_id,
                "✅ عضویت شما تأیید شد!\n\n"
                "حالا دستور /start را ارسال کنید."
            )

        elif result is False:

            await answer_callback(
                callback["id"],
                "هنوز عضو کانال نشده‌اید!",
                True
            )

        else:

            await answer_callback(
                callback["id"],
                "خطا در بررسی عضویت. بعداً تلاش کنید.",
                True
            )


# ---------------- MESSAGE HANDLER ----------------

async def handle_message(message: dict):

    chat = message.get("chat", {})

    if chat.get("type") != "private":
        return

    if not message.get("from"):
        return

    user_id = message["from"]["id"]
    chat_id = chat["id"]

    text = (message.get("text") or "").strip()

    if not text:

        await send_message(
            chat_id,
            "فعلاً فقط پیام متنی پشتیبانی می‌شود."
        )

        return

    if not await require_membership(user_id, chat_id):
        return

    parts = text.split(maxsplit=1)

    command = parts[0].split("@")[0].lower()
    payload = parts[1].strip() if len(parts) > 1 else ""

    # START

    if command == "/start":

        if payload.isdigit():

            target_id = int(payload)

            if target_id == user_id:

                await send_message(
                    chat_id,
                    "❌ نمی‌توانید به خودتان پیام بدهید."
                )

                return

            await set_target(user_id, target_id)

            await send_message(
                chat_id,
                "✅ آماده ارسال پیام ناشناس هستید!\n\n"
                "پیام خود را ارسال کنید.\n"
                "برای توقف /stop را بزنید."
            )

            return

        await send_message(
            chat_id,
            "👋 به Holder Anonymous Bot خوش آمدید!\n\n"
            "/link - دریافت لینک اختصاصی\n"
            "/stop - توقف ارسال پیام\n"
            "/block - مسدود کردن فرستنده (با Reply)\n"
            "/unblock - رفع مسدودیت (با Reply)\n\n"
        )

        return

    # LINK

    if command == "/link":

        me = await telegram("getMe")

        username = me.get("username")

        await send_message(
            chat_id,
            f"🔗 لینک اختصاصی شما:\n\n"
            f"https://t.me/{username}?start={user_id}"
        )

        return

    # STOP

    if command == "/stop":

        await remove_target(user_id)

        await send_message(
            chat_id,
            "🛑 ارسال پیام متوقف شد."
        )

        return

    # BLOCK / UNBLOCK

    if command in ("/block", "/unblock"):

        replied = message.get("reply_to_message")

        if not replied:

            instruction = (
                "برای مسدود کردن، روی پیام دریافتی Reply کنید."
                if command == "/block"
                else "برای رفع مسدودیت، روی پیام قبلی فرستنده Reply کنید."
            )

            await send_message(chat_id, instruction)

            return

        original_sender = await get_reply_sender(
            user_id,
            replied["message_id"]
        )

        if original_sender is None:

            await send_message(
                chat_id,
                "اطلاعات فرستنده پیدا نشد."
            )

            return

        if command == "/block":

            await block_user(user_id, original_sender)

            await send_message(
                chat_id,
                "🚫 فرستنده مسدود شد."
            )

        else:

            await unblock_user(user_id, original_sender)

            await send_message(
                chat_id,
                "✅ مسدودیت برداشته شد."
            )

        return

    # ADMIN STATS

    if user_id == ADMIN_ID and command == "/stats":

        async with pool.acquire() as conn:

            messages_count = await conn.fetchval(
                "SELECT COUNT(*) FROM message_logs"
            )

            active_count = await conn.fetchval(
                "SELECT COUNT(*) FROM active_targets"
            )

        await send_message(
            chat_id,
            "📊 BOT STATISTICS\n\n"
            f"Active messaging sessions: {active_count}\n"
            f"Total messages: {messages_count}"
        )

        return

    # ADMIN LOGS

    if user_id == ADMIN_ID and command == "/logs":

        async with pool.acquire() as conn:

            rows = await conn.fetch("""
                SELECT id, sender_id, receiver_id, message,
                       message_type,
                       to_char(
                           created_at AT TIME ZONE 'UTC',
                           'YYYY-MM-DD HH24:MI:SS'
                       ) AS created_at
                FROM message_logs
                ORDER BY id DESC
                LIMIT 10
            """)

        if not rows:

            await send_message(
                chat_id,
                "هیچ گزارشی ثبت نشده است."
            )

            return

        report = "📋 LAST 10 MESSAGES\n\n"

        for row in rows:

            report += (
                f"ID: {row['id']}\n"
                f"From: {row['sender_id']}\n"
                f"To: {row['receiver_id']}\n"
                f"Type: {row['message_type']}\n"
                f"Time (UTC): {row['created_at']}\n"
                f"Message: {row['message'][:200]}\n"
                "----------------------\n"
            )

        await send_message(chat_id, report[:4000])

        return

    # REPLY TO ANONYMOUS MESSAGE

    reply = message.get("reply_to_message")

    if reply:

        original_sender = await get_reply_sender(
            user_id,
            reply["message_id"]
        )

        if original_sender is not None:

            if await is_blocked(original_sender, user_id):

                await send_message(
                    chat_id,
                    "❌ این کاربر شما را مسدود کرده است."
                )

                return

            try:

                sent = await send_message(
                    original_sender,
                    "💬 پاسخ ناشناس:\n\n" + text
                )

                await save_reply(
                    original_sender,
                    sent["message_id"],
                    user_id
                )

                await log_message(
                    user_id,
                    original_sender,
                    text,
                    "REPLY"
                )

                await send_message(
                    chat_id,
                    "✅ پاسخ شما ارسال شد."
                )

            except Exception:

                log.exception("Reply delivery failed")

                await send_message(
                    chat_id,
                    "❌ ارسال پاسخ ناموفق بود."
                )

            return

    # NEW ANONYMOUS MESSAGE

    target_id = await get_target(user_id)

    if target_id is None:

        await send_message(
            chat_id,
            "ابتدا از طریق لینک اختصاصی یک کاربر وارد شوید."
        )

        return

    if await is_blocked(target_id, user_id):

        await send_message(
            chat_id,
            "❌ شما توسط این کاربر مسدود شده‌اید."
        )

        return

    try:

        sent = await send_message(
            target_id,
            "📩 پیام ناشناس جدید:\n\n" + text
        )

        await save_reply(
            target_id,
            sent["message_id"],
            user_id
        )

        await log_message(
            user_id,
            target_id,
            text,
            "NEW MESSAGE"
        )

        await send_message(
            chat_id,
            "✅ پیام شما با موفقیت ارسال شد."
        )

    except Exception:

        log.exception("Message delivery failed")

        await send_message(
            chat_id,
            "❌ ارسال پیام ناموفق بود. "
            "ممکن است کاربر هنوز ربات را Start نکرده باشد."
        )


# ---------------- APPLICATION LIFESPAN ----------------

@asynccontextmanager
async def lifespan(app: FastAPI):

    global http, BOT_API, pool

    required = {
        "BOT_TOKEN": BOT_TOKEN,
        "ADMIN_ID": ADMIN_ID,
        "CHANNEL_USERNAME": CHANNEL_USERNAME,
        "CHANNEL_LINK": CHANNEL_LINK,
        "DATABASE_URL": DATABASE_URL,
        "WEBHOOK_URL": WEBHOOK_URL,
        "WEBHOOK_SECRET": WEBHOOK_SECRET,
    }

    missing = [
        key for key, value in required.items()
        if not value
    ]

    if missing:

        raise RuntimeError(
            "Missing environment variables: "
            + ", ".join(missing)
        )

    if not WEBHOOK_URL.startswith("https://"):

        raise RuntimeError(
            "WEBHOOK_URL must start with https://"
        )

    BOT_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

    http = httpx.AsyncClient(timeout=20.0)

    try:

        await init_database()

        webhook_result = await telegram("setWebhook", {
            "url": WEBHOOK_URL + WEBHOOK_PATH,
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": [
                "message",
                "callback_query"
            ],
            "drop_pending_updates": False,
        })

        log.info(
            "Webhook configured successfully: %s",
            webhook_result
        )

        yield

    finally:

        if pool:
            await pool.close()
            pool = None

        if http:
            await http.aclose()
            http = None


# ---------------- FASTAPI ----------------

app = FastAPI(
    title="Holder Anonymous Bot",
    lifespan=lifespan
)


@app.get("/")
async def health():

    return {
        "status": "ok",
        "service": "Holder Anonymous Bot"
    }


@app.post(WEBHOOK_PATH)
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(
        default=None
    ),
):

    if x_telegram_bot_api_secret_token != WEBHOOK_SECRET:

        raise HTTPException(
            status_code=403,
            detail="Invalid webhook secret"
        )

    update = await request.json()

    try:

        if "callback_query" in update:

            await handle_callback(update)

        elif "message" in update:

            await handle_message(update["message"])

    except Exception:

        log.exception("Update processing failed")

    return {"ok": True}
