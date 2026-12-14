import asyncio
import sqlite3
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import httpx
from telegram import Bot
from telegram.error import TelegramError

from .config import CRYPTO_PAY_API_TOKEN, logger
from .database import balance_of, cancel_balance_topup, confirm_balance_topup, create_balance_topup, db


class CryptoPayError(RuntimeError):
    pass


def crypto_pay_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="https://pay.crypt.bot/api/",
        headers={"Crypto-Pay-API-Token": CRYPTO_PAY_API_TOKEN},
        timeout=10.0,
    )


async def crypto_pay_request(client: httpx.AsyncClient, method: str, **params):
    try:
        response = await client.post(method, json=params)
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise CryptoPayError(f"Crypto Pay {method}: {type(exc).__name__}") from exc
    if not isinstance(data, dict) or data.get("ok") is not True or "result" not in data:
        raise CryptoPayError(f"Crypto Pay {method}: запрос отклонён")
    return data["result"]


def invoice_matches(topup_id: int, amount: int, invoice: dict) -> bool:
    if (invoice.get("payload") != f"balance:{topup_id}" or invoice.get("currency_type") != "fiat"
            or invoice.get("fiat") != "RUB"):
        return False
    try:
        return Decimal(str(invoice.get("amount"))) == Decimal(amount)
    except InvalidOperation:
        return False


def invoice_payment_url(invoice: dict) -> str:
    url = invoice.get("bot_invoice_url")
    if not isinstance(url, str):
        raise CryptoPayError("Crypto Pay не вернул адрес оплаты")
    try:
        parsed_url = urlsplit(url)
    except ValueError as exc:
        raise CryptoPayError("Crypto Pay вернул неожиданный адрес оплаты") from exc
    if parsed_url.scheme != "https" or parsed_url.netloc != "t.me":
        raise CryptoPayError("Crypto Pay вернул неожиданный адрес оплаты")
    return url


async def get_crypto_pay_invoices(client: httpx.AsyncClient, invoice_ids) -> list:
    result = await crypto_pay_request(client, "getInvoices", invoice_ids=",".join(map(str, invoice_ids)))
    invoices = result.get("items") if isinstance(result, dict) else result
    if not isinstance(invoices, list):
        raise CryptoPayError("Crypto Pay вернул неожиданный список счетов")
    return invoices


async def reopen_crypto_pay_invoice(topup) -> str | None:
    invoice_id = topup["crypto_pay_invoice_id"]
    async with crypto_pay_client() as client:
        invoices = await get_crypto_pay_invoices(client, [invoice_id])
    for invoice in invoices:
        if (isinstance(invoice, dict) and invoice.get("invoice_id") == invoice_id and invoice.get("status") == "active"
                and invoice_matches(topup["id"], topup["amount"], invoice)):
            return invoice_payment_url(invoice)
    return None


async def create_crypto_pay_invoice(user_id: int, amount: int) -> tuple[int, str]:
    if not CRYPTO_PAY_API_TOKEN:
        raise CryptoPayError("Crypto Pay не настроен")
    topup_id = create_balance_topup(user_id, amount, "crypto_pay")
    try:
        async with crypto_pay_client() as client:
            invoice = await crypto_pay_request(
                client, "createInvoice", currency_type="fiat", fiat="RUB", amount=str(amount),
                accepted_assets="USDT,TON",  # Crypto Pay uses TON as the API code for Gram.
                description=f"Пополнение баланса П-{topup_id}", payload=f"balance:{topup_id}",
                expires_in=1800, allow_comments=False,
            )
        if not isinstance(invoice, dict) or not invoice_matches(topup_id, amount, invoice):
            raise CryptoPayError("Crypto Pay вернул счёт с неверными реквизитами")
        invoice_id = invoice.get("invoice_id")
        if type(invoice_id) is not int or invoice_id <= 0:
            raise CryptoPayError("Crypto Pay не вернул данные для оплаты")
        url = invoice_payment_url(invoice)
        with db() as conn:
            saved = conn.execute(
                "UPDATE balance_topups SET crypto_pay_invoice_id = ? WHERE id = ? AND status = 'pending'",
                (invoice_id, topup_id),
            )
            if saved.rowcount != 1:
                raise CryptoPayError("Не удалось связать счёт с заявкой")
    except (CryptoPayError, ValueError, sqlite3.Error) as exc:
        cancel_balance_topup(topup_id)
        raise CryptoPayError("Не удалось создать счёт Crypto Pay") from exc
    return topup_id, url


async def check_crypto_pay_invoices(bot: Bot, client: httpx.AsyncClient) -> None:
    with db() as conn:
        topups = conn.execute(
            """SELECT id, amount, crypto_pay_invoice_id FROM balance_topups
               WHERE method = 'crypto_pay' AND status = 'pending' AND crypto_pay_invoice_id IS NOT NULL""",
        ).fetchall()
    for offset in range(0, len(topups), 100):
        pending = {row["crypto_pay_invoice_id"]: row for row in topups[offset:offset + 100]}
        invoices = await get_crypto_pay_invoices(client, pending)
        for invoice in invoices:
            if not isinstance(invoice, dict) or type(invoice.get("invoice_id")) is not int:
                continue
            invoice_id = invoice["invoice_id"]
            topup = pending.get(invoice_id)
            if topup is None or not invoice_matches(topup["id"], topup["amount"], invoice):
                continue
            if invoice.get("status") == "expired":
                with db() as conn:
                    conn.execute(
                        "UPDATE balance_topups SET status = 'cancelled' WHERE id = ? AND status = 'pending' AND crypto_pay_invoice_id = ?",
                        (topup["id"], invoice_id),
                    )
            elif invoice.get("status") == "paid":
                credited = confirm_balance_topup(topup["id"], 0, crypto_pay_invoice_id=invoice_id)
                if credited:
                    user_id = credited["user_id"]
                    try:
                        await bot.send_message(
                            chat_id=user_id,
                            text=f"✅ Crypto Pay: зачислено {credited['amount']} ₽. Баланс: {balance_of(user_id)} ₽.",
                        )
                    except TelegramError:
                        logger.warning("Не удалось уведомить клиента о пополнении Crypto Pay #%s", topup["id"])


async def run_crypto_pay_checks(bot: Bot) -> None:
    async with crypto_pay_client() as client:
        while True:
            try:
                await check_crypto_pay_invoices(bot, client)
            except (CryptoPayError, sqlite3.Error) as exc:
                logger.warning("Проверка счетов Crypto Pay прервана (%s)", type(exc).__name__)
            await asyncio.sleep(20)
