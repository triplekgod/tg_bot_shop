import asyncio
import re
import sqlite3
import time
from datetime import datetime

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Forbidden, RetryAfter, TelegramError

from .backup import MOSCOW_TIME
from .config import XUI_BASE_URL, logger
from .database import db
from .xui import XuiApiError, XuiClient, safe_int


DAY_MS = 24 * 60 * 60 * 1000
REMINDER_DAYS = {7: "7 дней", 3: "3 дня", 2: "2 дня", 1: "1 день"}


def set_subscription_reminders(user_id: int, enabled: bool) -> bool:
    with db() as conn:
        return conn.execute(
            "UPDATE users SET subscription_reminders_enabled = ? WHERE user_id = ?", (int(enabled), user_id),
        ).rowcount > 0


async def send_due_subscription_reminders(bot: Bot, *, now_ms: int | None = None) -> None:
    with db() as conn:
        recipients = conn.execute(
            """SELECT u.user_id, s.id AS subscription_id, s.xui_email, s.display_name FROM users u
               LEFT JOIN xui_links l ON l.telegram_user_id = u.user_id
               LEFT JOIN user_subscriptions s ON s.user_id = u.user_id
                   AND (s.purchased = 1 OR s.xui_email = l.xui_email)
               WHERE u.is_banned = 0 AND u.subscription_reminders_enabled = 1""",
        ).fetchall()
    if not recipients:
        return

    async with XuiClient() as api:
        clients = await api.list_clients()
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    expires_by_email: dict[str, int] = {}
    emails_by_user: dict[int, str] = {}
    for client in clients:
        email = str(client.get("email") or "").strip().casefold()
        if not email or email == "без email":
            continue
        for token in re.findall(r"-?\d+(?:\.\d+)?", str(client.get("tgId") or "")):
            integer, _, fraction = token.partition(".")
            if not integer.startswith("-") and not fraction.strip("0"):
                emails_by_user.setdefault(int(integer), email)
        expiry_ms = safe_int(client.get("expiry_ms"))
        if client.get("enabled", True) and expiry_ms > 0:
            expires_by_email[email] = min(expiry_ms, expires_by_email.get(email, expiry_ms))

    for recipient in recipients:
        user_id = recipient["user_id"]
        subscription_id = recipient["subscription_id"]
        local_email = (recipient["xui_email"] or "").strip().casefold()
        email = local_email or emails_by_user.get(user_id)
        expiry_ms = expires_by_email.get(email, 0)
        remaining = expiry_ms - now_ms
        days = (remaining + DAY_MS - 1) // DAY_MS
        if remaining <= 0 or days not in REMINDER_DAYS:
            continue

        key = (user_id, email, expiry_ms, days)
        with db() as conn:
            eligible = conn.execute(
                """SELECT 1 FROM users u LEFT JOIN xui_links l ON l.telegram_user_id = u.user_id
                   WHERE u.user_id = ? AND u.is_banned = 0 AND u.subscription_reminders_enabled = 1
                   AND NOT EXISTS (SELECT 1 FROM subscription_reminders_sent
                                   WHERE user_id = u.user_id AND email = ? AND expiry_ms = ? AND days_before = ?)
                   AND ((? IS NULL AND l.xui_email IS NULL) OR EXISTS (
                        SELECT 1 FROM user_subscriptions s WHERE s.id = ? AND s.user_id = u.user_id
                        AND (s.purchased = 1 OR s.xui_email = l.xui_email)))""",
                (*key, subscription_id, subscription_id),
            ).fetchone()
        if not eligible:
            continue

        expires = datetime.fromtimestamp(expiry_ms / 1000, tz=MOSCOW_TIME)
        callback = f"subscription:renew:{subscription_id}" if subscription_id else "subscription:renew"
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Продлить подписку", callback_data=callback)]])
        label = f"Подписка №{subscription_id}" if subscription_id else "Подписка"
        if recipient["display_name"]:
            label += f" «{recipient['display_name']}»"
        try:
            await bot.send_message(
                chat_id=user_id,
                text=(f"До окончания подписки — {REMINDER_DAYS[days]}.\n"
                      f"{label} действует до {expires:%d.%m.%Y %H:%M} МСК.\n\n"
                      "Продлите её, чтобы сохранить доступ."),
                reply_markup=keyboard,
            )
        except Forbidden:
            continue
        except RetryAfter:
            raise
        except TelegramError as exc:
            logger.warning("Не удалось отправить напоминание пользователю %s (%s)", user_id, type(exc).__name__)
            continue
        with db() as conn:
            conn.execute("INSERT OR IGNORE INTO subscription_reminders_sent VALUES (?, ?, ?, ?)", key)


async def run_subscription_reminders(bot: Bot) -> None:
    if not XUI_BASE_URL:
        return
    while True:
        try:
            await send_due_subscription_reminders(bot)
        except (XuiApiError, sqlite3.Error, RetryAfter) as exc:
            logger.warning("Проверка напоминаний о подписке прервана (%s)", type(exc).__name__)
        await asyncio.sleep(30 * 60)
