import asyncio
import json
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, PreCheckoutQuery, SuccessfulPayment, Update, User

import httpx

from bot import crypto_pay, database, handlers, reminders, tickets, xui


class DatabaseIntegrityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enter_patch(patch.object(database, "DB_PATH", str(Path(temp.name) / "test.sqlite3")))
        database.init_db()
        self.user = User(10, "Client", False)
        database.upsert_user(self.user)
        database.upsert_user(User(20, "Referrer", False))

    def enter_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def test_crypto_pay_credits_only_verified_invoice_once(self):
        database.set_referrer(10, 20)
        bot = SimpleNamespace(send_message=AsyncMock())
        invoice = {
            "invoice_id": 55, "currency_type": "fiat", "fiat": "RUB", "amount": "200.00",
            "bot_invoice_url": "https://t.me/CryptoBot?start=test", "status": "active",
        }

        def api(request):
            self.assertEqual(request.headers["Crypto-Pay-API-Token"], "test-token")
            payload = json.loads(request.content)
            if request.url.path.endswith("/createInvoice"):
                self.assertEqual((payload["fiat"], payload["currency_type"], payload["amount"]), ("RUB", "fiat", "200"))
                self.assertEqual(payload["accepted_assets"], "USDT,TON")
                invoice["payload"] = payload["payload"]
                return httpx.Response(200, json={"ok": True, "result": invoice})
            self.assertEqual(payload["invoice_ids"], "55")
            return httpx.Response(200, json={"ok": True, "result": {"items": [invoice]}})

        def client():
            return httpx.AsyncClient(
                base_url="https://pay.crypt.bot/api/", transport=httpx.MockTransport(api),
                headers={"Crypto-Pay-API-Token": "test-token"},
            )

        with (
            patch.object(crypto_pay, "CRYPTO_PAY_API_TOKEN", "test-token"),
            patch.object(crypto_pay, "crypto_pay_client", side_effect=client),
            patch.object(database, "REFERRAL_PERCENT", 25),
        ):
            topup_id, url = await crypto_pay.create_crypto_pay_invoice(10, 200)
            self.assertEqual(url, invoice["bot_invoice_url"])
            self.assertIsNone(database.confirm_balance_topup(topup_id, 123))
            self.assertIsNone(database.cancel_balance_topup(topup_id))
            async with client() as api_client:
                await crypto_pay.check_crypto_pay_invoices(bot, api_client)
                invoice.update(status="paid", amount="199.00")
                await crypto_pay.check_crypto_pay_invoices(bot, api_client)
                bot.send_message.assert_not_awaited()
                self.assertEqual(database.balance_of(10), 0)
                invoice["amount"] = "200.00"
                await crypto_pay.check_crypto_pay_invoices(bot, api_client)
                await crypto_pay.check_crypto_pay_invoices(bot, api_client)

        bot.send_message.assert_awaited_once()
        self.assertEqual(database.balance_of(10), 200)
        self.assertEqual(database.balance_of(20), 50)

    async def test_subscription_reminders_follow_expiry_and_persist_delivery_and_opt_out(self):
        expiry = 1_800_000_000_000
        day = reminders.DAY_MS
        database.set_xui_link(10, "linked@example.test")
        panel_rows = [
            {"email": "Linked@Example.Test", "expiry_ms": expiry},
            {"email": "panel@example.test", "tgId": "20.0", "expiry_ms": expiry},
        ]
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(reminders, "XuiClient") as panel:
            panel.return_value.__aenter__.return_value.list_clients = AsyncMock(return_value=panel_rows)
            await reminders.send_due_subscription_reminders(bot, now_ms=expiry - 7 * day - 1)
            bot.send_message.assert_not_awaited()
            for days in (7, 3, 2, 1):
                if days == 3:
                    reminders.set_subscription_reminders(20, False)
                if days == 1:
                    reminders.set_subscription_reminders(20, True)
                now = expiry - days * day
                await reminders.send_due_subscription_reminders(bot, now_ms=now)
                await reminders.send_due_subscription_reminders(bot, now_ms=now + 1)
            await reminders.send_due_subscription_reminders(bot, now_ms=expiry)
            panel_rows[0]["expiry_ms"] += 30 * day
            await reminders.send_due_subscription_reminders(bot, now_ms=panel_rows[0]["expiry_ms"] - 7 * day)

        calls = bot.send_message.await_args_list
        self.assertEqual([call.kwargs["chat_id"] for call in calls], [10, 20, 10, 10, 10, 20, 10])
        subscription_id = database.list_user_subscriptions(10)[0]["id"]
        self.assertEqual(calls[-1].kwargs["reply_markup"].inline_keyboard[0][0].callback_data, f"subscription:renew:{subscription_id}")

    async def test_confirm_topup_once_across_concurrent_connections(self):
        database.set_referrer(10, 20)
        topup = database.create_balance_topup(10, 200, "manual")
        with patch.object(database, "REFERRAL_PERCENT", 25):
            outcomes = await asyncio.gather(*(asyncio.to_thread(database.confirm_balance_topup, topup, 123) for _ in range(4)))
        self.assertEqual(sum(row is not None for row in outcomes), 1)
        self.assertEqual(database.balance_of(10), 200)
        self.assertEqual(database.balance_of(20), 50)

    async def test_cannot_spend_the_same_balance_twice(self):
        database.add_balance_transaction(10, 300, "topup")
        outcomes = await asyncio.gather(*(asyncio.to_thread(database.spend_balance, 10, 200, "test") for _ in range(4)))
        self.assertEqual(outcomes.count(True), 1)
        self.assertEqual(database.balance_of(10), 100)

    def test_stars_topup_checks_payer_amount_method_and_charge_before_writing(self):
        first = database.create_balance_topup(10, 100, "stars")
        second = database.create_balance_topup(10, 100, "stars")
        manual = database.create_balance_topup(10, 100, "manual")
        self.assertIsNone(database.confirm_balance_topup(first, 0, "charge", stars_payment=(20, 100)))
        self.assertIsNone(database.confirm_balance_topup(first, 0, "charge", stars_payment=(10, 99)))
        self.assertIsNone(database.confirm_balance_topup(manual, 0, "charge", stars_payment=(10, 100)))
        self.assertIsNotNone(database.confirm_balance_topup(first, 0, "charge", stars_payment=(10, 100)))
        self.assertIsNone(database.confirm_balance_topup(second, 0, "charge", stars_payment=(10, 100)))
        self.assertEqual(database.balance_of(10), 100)

    def test_welcome_message_can_be_recorded_and_connection_closes(self):
        message = Message(1, datetime.now(timezone.utc), Chat(10, "private"), from_user=self.user, text="Инструкция")
        database.add_subscription_welcome_message(10, message)
        self.assertEqual(database.list_subscription_welcome_messages()[0]["content_type"], "text")
        with database.db() as connection:
            self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")

    async def test_stars_receipt_does_not_repeat_3x_ui_action(self):
        operations = (
            ("renewal", tickets.create_renewal_request, "try_auto_renew_after_stars_payment"),
            ("subscription", tickets.create_subscription_request, "try_auto_create_subscription_after_stars_payment"),
        )
        for kind, create_request, action_name in operations:
            with self.subTest(kind=kind):
                ticket_id = tickets.create_ticket(10)
                create_request(ticket_id, 10, "test", 1, 30, payment_method="stars")
                invoice = tickets.make_stars_payload(ticket_id, 50, kind)
                payment = SuccessfulPayment("XTR", 50, invoice, f"charge-{kind}", "provider")
                message = Message(
                    ticket_id, datetime.now(timezone.utc), Chat(10, "private"),
                    from_user=self.user, successful_payment=payment,
                )
                update = Update(ticket_id, message=message)
                with patch.object(handlers, action_name, new_callable=AsyncMock) as apply, patch.object(handlers, "log_message") as log:
                    await handlers.successful_payment_handler(update, SimpleNamespace())
                    await handlers.successful_payment_handler(update, SimpleNamespace())
                apply.assert_awaited_once()
                log.assert_called_once()
                precheckout = PreCheckoutQuery("test", self.user, "XTR", 50, invoice)
                with patch.object(PreCheckoutQuery, "answer", new_callable=AsyncMock) as answer:
                    await handlers.precheckout_callback(Update(ticket_id, pre_checkout_query=precheckout), SimpleNamespace())
                answer.assert_awaited_once_with(ok=False, error_message="Эта заявка уже оплачена.")

    async def test_stars_renewal_targets_subscription_saved_in_order(self):
        database.set_xui_link(10, "primary-vpn")
        database.add_user_subscription(10, "second-vpn")
        ticket_id = tickets.create_ticket(10)
        tickets.create_renewal_request(ticket_id, 10, "second-vpn", 1, 30, payment_method="stars")
        with (
            patch.object(handlers, "XuiClient") as panel,
            patch.object(handlers, "notify_user_about_successful_renewal", new_callable=AsyncMock),
            patch.object(handlers, "notify_admins_about_auto_stars_renewal", new_callable=AsyncMock),
        ):
            api = panel.return_value.__aenter__.return_value
            api.renew_client = AsyncMock(return_value={})
            self.assertTrue(await handlers.try_auto_renew_after_stars_payment(None, None, ticket_id, 10))
            api.renew_client.assert_awaited_once_with("second-vpn", 30)
        self.assertEqual(database.get_xui_link(10), "primary-vpn")

    async def test_stars_precheckout_does_not_wait_for_global_action_lock(self):
        processor = handlers.ChatUpdateProcessor()
        precheckout = PreCheckoutQuery("test", self.user, "XTR", 50, "renewal:1:50")
        answer = AsyncMock()
        async with processor.action_lock:
            await asyncio.wait_for(processor.process_update(Update(1, pre_checkout_query=precheckout), answer()), 1)
        answer.assert_awaited_once()

    async def test_xui_connection_is_closed_when_login_fails(self):
        client = xui.XuiClient.__new__(xui.XuiClient)
        client._logged_in = False
        client._client = SimpleNamespace(aclose=AsyncMock())
        with patch.object(client, "login", new_callable=AsyncMock, side_effect=xui.XuiApiError("login failed")):
            with self.assertRaises(xui.XuiApiError):
                async with client:
                    self.fail("The client must not enter the context after login fails")
        client._client.aclose.assert_awaited_once()
