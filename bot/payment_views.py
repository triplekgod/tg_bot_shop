import html

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .database import db


TOPUP_METHODS = {"p2p": "P2P-перевод", "crypto": "Криптоперевод", "crypto_pay": "Crypto Pay", "stars": "Telegram Stars"}
TOPUP_STATUSES = {"pending": "Ожидает оплаты или проверки", "confirmed": "Зачислено", "cancelled": "Отменено или истекло"}


def topup_dashboard() -> tuple[str, InlineKeyboardMarkup]:
    with db() as conn:
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM balance_topups GROUP BY status").fetchall())
    pending = counts.get("pending", 0)
    completed = sum(counts.values()) - pending
    return (
        f"<b>💳 Пополнения</b>\n\nТекущие заявки: <b>{pending}</b>\nЗавершённые: <b>{completed}</b>",
        InlineKeyboardMarkup([
            [InlineKeyboardButton("Текущие заявки", callback_data="topups:pending:1")],
            [InlineKeyboardButton("История пополнений", callback_data="topups:history:1")],
        ]),
    )


def topup_history_page(
    page: int, *, kind: str = "history", user_id: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    size = 8
    if user_id is not None:
        where, params = "user_id = ?", (user_id,)
        title, callback = "🧾 Мои пополнения", "mytopups:list"
    elif kind == "pending":
        where, params = "status = 'pending'", ()
        title, callback = "🕐 Текущие пополнения", "topups:pending"
    else:
        where, params = "status != 'pending'", ()
        title, callback = "🧾 История пополнений", "topups:history"
    with db() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM balance_topups WHERE {where}", params).fetchone()[0]
        pages = max(1, (total + size - 1) // size)
        page = min(max(page, 1), pages)
        rows = conn.execute(
            f"""SELECT id, user_id, amount, method, status, created_at, crypto_pay_invoice_id FROM balance_topups
                WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?""", (*params, size, (page - 1) * size),
        ).fetchall()
    text = [f"<b>{title}</b>", f"Страница {page}/{pages} · всего {total}" if rows else "Пополнений пока нет."]
    buttons = []
    for row in rows:
        method = html.escape(TOPUP_METHODS.get(row["method"], row["method"]))
        status = html.escape(TOPUP_STATUSES.get(row["status"], row["status"]))
        date = html.escape(row["created_at"][:10])
        client = f" · клиент <code>{row['user_id']}</code>" if user_id is None else ""
        text.append(f"<b>П-{row['id']} · {row['amount']} ₽</b> · {status}\n{method} · {date}{client}")
        if user_id is None:
            buttons.append([InlineKeyboardButton(f"Открыть П-{row['id']}", callback_data=f"topupshow:{row['id']}:{kind}:{page}")])
        elif row["method"] == "crypto_pay" and row["status"] == "pending" and row["crypto_pay_invoice_id"]:
            buttons.append([InlineKeyboardButton(f"Оплатить П-{row['id']}", callback_data=f"mytopups:pay:{row['id']}")])
    navigation = []
    if page > 1:
        navigation.append(InlineKeyboardButton("⬅️ Назад", callback_data=f"{callback}:{page - 1}"))
    if page < pages:
        navigation.append(InlineKeyboardButton("Вперёд ➡️", callback_data=f"{callback}:{page + 1}"))
    if navigation:
        buttons.append(navigation)
    back = "mytopups:balance" if user_id is not None else "topupsmenu:show"
    buttons.append([InlineKeyboardButton("⬅️ К балансу" if user_id is not None else "⬅️ К пополнениям", callback_data=back)])
    return "\n\n".join(text), InlineKeyboardMarkup(buttons)
