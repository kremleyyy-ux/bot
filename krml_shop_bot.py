"""
KRML SHOP v2.0 — технологичный магазин цифровых товаров и услуг Telegram.
Полностью совместим с текущей базой krml_shop.db и переменными окружения Bothost.
"""
import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder


def load_config(name="config.env"):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_config()

SHOP = "KRML SHOP"
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CRYPTO_TOKEN = os.getenv("CRYPTO_TOKEN", "")
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
CHANNEL = os.getenv("CHANNEL", "")
SUPPORT = os.getenv("SUPPORT", "")
REF_PERCENT = 5  # % кэшбэка на баланс пригласившему с покупок друга
CRYPTO_API = (
    "https://crypt.bot"
    if os.getenv("CRYPTO_TESTNET") == "1"
    else "https://crypt.bot"
)

DEFAULT_CATALOG = [
    ("stars", "⭐ Telegram Stars", [
        ("s50", "50 звёзд", 90, "Быстрое пополнение баланса звёзд по @username."),
        ("s100", "100 звёзд", 170, "Быстрое пополнение баланса звёзд по @username."),
        ("s500", "500 звёзд", 800, "Выгодный пакет звёзд для подарков и реакций."),
        ("s1000", "1000 звёзд", 1550, "Максимальный пакет звёзд по лучшей цене."),
    ]),
    ("premium", "💎 Telegram Premium", [
        ("p3", "Premium 3 месяца", 1100, "Официальная подписка Telegram Premium на 3 месяца."),
        ("p6", "Premium 6 месяцев", 1500, "Официальная подписка Telegram Premium на 6 месяцев."),
        ("p12", "Premium 12 месяцев", 2600, "Годовая подписка Telegram Premium со скидкой."),
    ]),
    ("other", "🎁 Другое", [
        ("g1", "Подарок (пример)", 150, "Цифровой подарок в Telegram."),
    ]),
]

# ---------- База данных + мягкая миграция ----------
db = sqlite3.connect("krml_shop.db")
db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    balance INTEGER DEFAULT 0,
    referrer_id INTEGER,
    is_banned INTEGER DEFAULT 0,
    joined TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS categories (
    key TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    sort_order INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    cat_key TEXT NOT NULL,
    name TEXT NOT NULL,
    price INTEGER NOT NULL,
    description TEXT DEFAULT '',
    active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    username TEXT,
    item_id TEXT,
    item_name TEXT,
    recipient TEXT,
    price INTEGER,
    promo TEXT,
    invoice_id INTEGER,
    pay_method TEXT DEFAULT 'crypto',
    status TEXT DEFAULT 'pending',
    created TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS promos (
    code TEXT PRIMARY KEY,
    percent INTEGER,
    max_uses INTEGER DEFAULT 0,
    used INTEGER DEFAULT 0,
    active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS promo_uses (code TEXT, user_id INTEGER);
""")


def migrate_db():
    u_cols = {r[1] for r in db.execute("PRAGMA table_info(users)")}
    if "balance" not in u_cols:
        db.execute("ALTER TABLE users ADD COLUMN balance INTEGER DEFAULT 0")
    if "referrer_id" not in u_cols:
        db.execute("ALTER TABLE users ADD COLUMN referrer_id INTEGER")
    if "is_banned" not in u_cols:
        db.execute("ALTER TABLE users ADD COLUMN is_banned INTEGER DEFAULT 0")

    o_cols = {r[1] for r in db.execute("PRAGMA table_info(orders)")}
    if "item_name" not in o_cols:
        db.execute("ALTER TABLE orders ADD COLUMN item_name TEXT")
    if "pay_method" not in o_cols:
        db.execute("ALTER TABLE orders ADD COLUMN pay_method TEXT DEFAULT 'crypto'")

    if db.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0:
        for idx, (ckey, ctitle, citems) in enumerate(DEFAULT_CATALOG):
            db.execute(
                "INSERT INTO categories (key, title, sort_order) VALUES (?,?,?)",
                (ckey, ctitle, idx),
            )
            for iid, iname, iprice, idesc in citems:
                db.execute(
                    "INSERT INTO items (id, cat_key, name, price, description, active) VALUES (?,?,?,?,?,1)",
                    (iid, ckey, iname, iprice, idesc),
                )
    db.commit()


migrate_db()

router = Router()
admin_router = Router()


class IsAdmin(BaseFilter):
    async def __call__(self, event) -> bool:
        return event.from_user.id in ADMINS


class NotBanned(BaseFilter):
    async def __call__(self, event) -> bool:
        row = db.execute("SELECT is_banned FROM users WHERE user_id=?", (event.from_user.id,)).fetchone()
        return not (row and row[0] == 1)


admin_router.message.filter(IsAdmin())
admin_router.callback_query.filter(IsAdmin())
router.message.filter(NotBanned())
router.callback_query.filter(NotBanned())


class OrderFSM(StatesGroup):
    recipient = State()
    promo = State()


class AdminFSM(StatesGroup):
    promo_add = State()
    broadcast = State()
    broadcast_confirm = State()
    cat_add = State()
    item_add = State()
    item_edit_price = State()
    item_edit_desc = State()
    user_search = State()
    user_balance = State()


# ---------- CryptoBot API ----------
async def crypto(method: str, **params):
    async with aiohttp.ClientSession() as s:
        async with s.post(
            f"{CRYPTO_API}/{method}",
            json=params,
            headers={"Crypto-Pay-API-Token": CRYPTO_TOKEN},
        ) as r:
            data = await r.json()
    if not data.get("ok"):
        raise RuntimeError(f"CryptoPay error: {data}")
    return data["result"]


async def get_invoice_statuses(invoice_ids) -> dict:
    res = await crypto("getInvoices", invoice_ids=",".join(map(str, invoice_ids)))
    items = res["items"] if isinstance(res, dict) else res
    return {i["invoice_id"]: i["status"] for i in items}


# ---------- Хелперы интерфейса ----------
def esc(text) -> str:
    return html.escape(str(text or ""))


async def safe_edit(target, text: str, reply_markup=None):
    msg = target.message if isinstance(target, CallbackQuery) else target
    try:
        await msg.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest:
        await msg.answer(text, reply_markup=reply_markup)


def get_item(item_id: str):
    return db.execute(
        "SELECT id, cat_key, name, price, description FROM items WHERE id=? AND active=1",
        (item_id,),
    ).fetchone()


def main_menu_kb():
    kb = InlineKeyboardBuilder()
    cats = db.execute("SELECT key, title FROM categories ORDER BY sort_order, rowid").fetchall()
    for key, title in cats:
        kb.button(text=title, callback_data=f"cat:{key}")
    kb.button(text="👤 Профиль", callback_data="profile")
    kb.button(text="📦 Мои заказы", callback_data="my_orders")
    if SUPPORT:
        kb.button(text="💬 Поддержка", url=f"https://t.me/{SUPPORT.lstrip('@')}")
    sizes = [1] * len(cats) + [2] + ([1] if SUPPORT else [])
    kb.adjust(*sizes)
    return kb.as_markup()


def main_menu_text(user_id: int) -> str:
    row = db.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
    bal = row[0] if row else 0
    return (
        f"⚡ <b>{esc(SHOP)}</b> — магазин цифровых товаров\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<blockquote>Мгновенное оформление, оплата через CryptoBot и быстрая доставка.</blockquote>\n\n"
        f"💰 Ваш баланс: <b>{bal} ₽</b>\n"
        f"👇 Выберите нужную категорию:"
    )


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if not CHANNEL:
        return True
    try:
        m = await bot.get_chat_member(CHANNEL, user_id)
        return m.status in ("member", "administrator", "creator")
    except Exception:
        return False


def check_promo(code: str, user_id: int):
    row = db.execute(
        "SELECT percent, max_uses, used, active FROM promos WHERE code=?",
        (code.upper(),),
    ).fetchone()
    if not row:
        return None, "Промокод не найден."
    percent, max_uses, used, active = row
    if not active:
        return None, "Промокод отключён."
    if max_uses and used >= max_uses:
        return None, "Лимит использований промокода исчерпан."
    if db.execute(
        "SELECT 1 FROM promo_uses WHERE code=? AND user_id=?",
        (code.upper(), user_id),
    ).fetchone():
        return None, "Вы уже использовали этот промокод."
    return percent, None


async def notify_admins(bot: Bot, text: str, reply_markup=None):
    for aid in ADMINS:
        try:
            await bot.send_message(aid, text, reply_markup=reply_markup)
        except Exception:
            logging.warning("Не удалось написать админу %s", aid)


# ---------- Клиентская часть ----------
@router.message(CommandStart())
async def start(msg: Message, bot: Bot, state: FSMContext):
    await state.clear()
    uid = msg.from_user.id
    uname = msg.from_user.username

    ref_id = None
    parts = (msg.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            cand = int(parts[1][4:])
            if cand != uid:
                ref_id = cand
        except ValueError:
            pass

    exists = db.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone()
    if not exists:
        db.execute(
            "INSERT INTO users (user_id, username, referrer_id) VALUES (?,?,?)",
            (uid, uname, ref_id),
        )
        if ref_id:
            try:
                await bot.send_message(
                    ref_id,
                    f"🎉 По вашей ссылке зарегистрировался новый пользователь!\n"
                    f"Вы будете получать {REF_PERCENT}% на баланс с каждой его покупки.",
                )
            except Exception:
                pass
    else:
        db.execute("UPDATE users SET username=? WHERE user_id=?", (uname, uid))
    db.commit()

    if not await is_subscribed(bot, uid):
        kb = InlineKeyboardBuilder()
        kb.button(text="📢 Подписаться", url=f"https://t.me/{CHANNEL.lstrip('@')}")
        kb.button(text="✅ Я подписался", callback_data="menu")
        kb.adjust(1)
        await msg.answer(
            f"🔒 Для доступа к {esc(SHOP)} подпишитесь на наш канал:",
            reply_markup=kb.as_markup(),
        )
        return

    await msg.answer(main_menu_text(uid), reply_markup=main_menu_kb())


@router.callback_query(F.data == "menu")
async def menu(cb: CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    if not await is_subscribed(bot, cb.from_user.id):
        await cb.answer("Сначала подпишитесь на канал!", show_alert=True)
        return
    await safe_edit(cb, main_menu_text(cb.from_user.id), reply_markup=main_menu_kb())
    await cb.answer()


@router.callback_query(F.data.startswith("cat:"))
async def show_category(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    cat = db.execute("SELECT title FROM categories WHERE key=?", (key,)).fetchone()
    if not cat:
        await cb.answer("Категория не найдена", show_alert=True)
        return
    items = db.execute(
        "SELECT id, name, price FROM items WHERE cat_key=? AND active=1 ORDER BY price, rowid",
        (key,),
    ).fetchall()
    kb = InlineKeyboardBuilder()
    for iid, name, price in items:
        kb.button(text=f"{name} • {price} ₽", callback_data=f"item:{iid}")
    kb.button(text="⬅️ В главное меню", callback_data="menu")
    kb.adjust(1)
    text = (
        f"📂 {esc(cat[0])}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Выберите позицию для просмотра и оформления:"
    )
    await safe_edit(cb, text, reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("item:"))
async def show_item(cb: CallbackQuery):
    iid = cb.data.split(":", 1)[1]
    item = get_item(iid)
    if not item:
        await cb.answer("Товар временно недоступен", show_alert=True)
        return
    _, cat_key, name, price, desc = item
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🛒 Купить за {price} ₽", callback_data=f"buy:{iid}")
    kb.button(text="⬅️ Назад в категорию", callback_data=f"cat:{cat_key}")
    kb.adjust(1)
    text = (
        f"🏷 {esc(name)}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{esc(desc or 'Быстрая доставка и гарантия качества.')}\n\n"
        f"💳 Стоимость: {price} ₽"
    )
    await safe_edit(cb, text, reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("buy:"))
async def buy_start(cb: CallbackQuery, state: FSMContext):
    iid = cb.data.split(":", 1)[1]
    item = get_item(iid)
    if not item:
        await cb.answer("Товар не найден", show_alert=True)
        return
    await state.clear()
    await state.update_data(item_id=iid)
    await state.set_state(OrderFSM.recipient)
    kb = InlineKeyboardBuilder()
    if cb.from_user.username:
        kb.button(
            text=f"👤 На себя (@{cb.from_user.username})",
            callback_data=f"rec_self:{cb.from_user.username}",
        )
    kb.button(text="❌ Отмена", callback_data=f"item:{iid}")
    kb.adjust(1)
    await safe_edit(
        cb,
        f"✍️ Укажите получателя\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Товар: {esc(item[2])}\n\n"
        f"Отправьте в чат @username аккаунта, на который нужно оформить заказ, или нажмите кнопку ниже:",
        reply_markup=kb.as_markup(),
    )
    await cb.answer()


@router.callback_query(OrderFSM.recipient, F.data.startswith("rec_self:"))
async def got_recipient_btn(cb: CallbackQuery, state: FSMContext):
    recipient = "@" + cb.data.split(":", 1)[1]
    await state.update_data(recipient=recipient)
    await ask_promo(cb, state)
    await cb.answer()


@router.message(OrderFSM.recipient, F.text)
async def got_recipient_msg(msg: Message, state: FSMContext):
    recipient = msg.text.strip()
    if not recipient.startswith("@") or len(recipient) < 3 or " " in recipient:
        await msg.answer("⚠️ Введите корректный username в формате @username:")
        return
    await state.update_data(recipient=recipient)
    await ask_promo(msg, state)


async def ask_promo(target, state: FSMContext):
    await state.set_state(OrderFSM.promo)
    kb = InlineKeyboardBuilder()
    kb.button(text="Продолжить без промокода ➡️", callback_data="promo_skip")
    kb.button(text="❌ Отмена", callback_data="menu")
    kb.adjust(1)
    text = (
        "🎟 Активация промокода\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Если у вас есть промокод на скидку — отправьте его сообщением.\n"
        "Иначе нажмите кнопку ниже:"
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, reply_markup=kb.as_markup())
    else:
        await target.answer(text, reply_markup=kb.as_markup())


@router.message(OrderFSM.promo, F.text)
async def got_promo(msg: Message, state: FSMContext):
    code = msg.text.strip().upper()
    percent, err = check_promo(code, msg.from_user.id)
    if err:
        kb = InlineKeyboardBuilder()
        kb.button(text="Продолжить без промокода ➡️", callback_data="promo_skip")
        await msg.answer(f"⚠️ {esc(err)}\nВведите другой код или нажмите кнопку ниже:", reply_markup=kb.as_markup())
        return
    await state.update_data(promo=code, percent=percent)
    await show_checkout(msg, state, msg.from_user)


@router.callback_query(OrderFSM.promo, F.data == "promo_skip")
async def promo_skip(cb: CallbackQuery, state: FSMContext):
    await show_checkout(cb, state, cb.from_user)
    await cb.answer()


async def show_checkout(target, state: FSMContext, user):
    data = await state.get_data()
    item = get_item(data["item_id"])
    if not item:
        await state.clear()
        return
    _, _, name, base_price, _ = item
    percent = data.get("percent", 0)
    final_price = max(1, base_price * (100 - percent) // 100)
    await state.update_data(final_price=final_price, item_name=name)
    bal_row = db.execute("SELECT balance FROM users WHERE user_id=?", (user.id,)).fetchone()
    bal = bal_row[0] if bal_row else 0
    kb = InlineKeyboardBuilder()
    kb.button(text=f"💎 Оплатить через CryptoBot ({final_price} ₽)", callback_data="pay:crypto")
    if bal >= final_price:
        kb.button(text=f"💰 Оплатить с баланса ({bal} ₽)", callback_data="pay:balance")
    kb.button(text="❌ Отменить заказ", callback_data="menu")
    kb.adjust(1)
    promo_line = f"🎟 Промокод: {esc(data['promo'])} (-{percent}%)\n" if percent else ""
    text = (
        f"🧾 Подтверждение заказа\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 Товар: {esc(name)}\n"
        f"👤 Получатель: {esc(data['recipient'])}\n"
        f"{promo_line}"
        f"💳 Итого к оплате: {final_price} ₽\n\n"
        f"Выберите удобный способ оплаты:"
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, reply_markup=kb.as_markup())
    else:
        await target.answer(text, reply_markup=kb.as_markup())


@router.callback_query(F.data == "pay:balance")
async def pay_with_balance(cb: CallbackQuery, bot: Bot, state: FSMContext):
    data = await state.get_data()
    if not data.get("item_id"):
        await cb.answer("Сессия заказа устарела, оформите заново", show_alert=True)
        return
    uid = cb.from_user.id
    price = data["final_price"]
    bal_row = db.execute("SELECT balance FROM users WHERE user_id=?", (uid,)).fetchone()
    bal = bal_row[0] if bal_row else 0
    if bal < price:
        await cb.answer("Недостаточно средств на балансе", show_alert=True)
        return
    await state.clear()
    db.execute("UPDATE users SET balance = balance - ? WHERE user_id=?", (price, uid))
    cur = db.execute(
        "INSERT INTO orders (user_id, username, item_id, item_name, recipient, price, promo, pay_method, status) "
        "VALUES (?,?,?,?,?,?,?, 'balance', 'pending')",
        (uid, cb.from_user.username, data["item_id"], data["item_name"], data["recipient"], price, data.get("promo")),
    )
    db.commit()
    oid = cur.lastrowid
    await mark_paid(bot, oid)
    await safe_edit(
        cb,
        f"✅ Заказ #{oid} оплачен с баланса!\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Товар: {esc(data['item_name'])}\n"
        f"Получатель: {esc(data['recipient'])}\n\n"
        f"Администратор уже получил уведомление и скоро выполнит заказ.",
        reply_markup=main_menu_kb(),
    )
    await cb.answer("Оплачено!")


@router.callback_query(F.data == "pay:crypto")
async def pay_with_crypto(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("item_id"):
        await cb.answer("Сессия заказа устарела, оформите заново", show_alert=True)
        return
    await state.clear()
    uid = cb.from_user.id
    price = data["final_price"]
    name = data["item_name"]
    cur = db.execute(
        "INSERT INTO orders (user_id, username, item_id, item_name, recipient, price, promo, pay_method, status) "
        "VALUES (?,?,?,?,?,?,?, 'crypto', 'pending')",
        (uid, cb.from_user.username, data["item_id"], name, data["recipient"], price, data.get("promo")),
    )
    db.commit()
    oid = cur.lastrowid
    try:
        inv = await crypto(
            "createInvoice",
            currency_type="fiat",
            fiat="RUB",
            amount=str(price),
            description=f"{SHOP}: {name} (#{oid})",
            payload=str(oid),
            expires_in=1800,
        )
    except Exception:
        logging.exception("createInvoice failed")
        db.execute("UPDATE orders SET status='error' WHERE id=?", (oid,))
        db.commit()
        await safe_edit(cb, "⚠️ Не удалось создать счёт в CryptoBot. Попробуйте позже.", reply_markup=main_menu_kb())
        await cb.answer()
        return
    db.execute("UPDATE orders SET invoice_id=? WHERE id=?", (inv["invoice_id"], oid))
    db.commit()
    url = inv.get("bot_invoice_url") or inv.get("pay_url")
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 Перейти к оплате", url=url)
    kb.button(text="🔄 Проверить оплату", callback_data=f"chk:{oid}")
    kb.button(text="⬅️ В главное меню", callback_data="menu")
    kb.adjust(1)
    await safe_edit(
        cb,
        f"🧾 Счёт на оплату — Заказ #{oid}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 Товар: {esc(name)}\n"
        f"👤 Получатель: {esc(data['recipient'])}\n"
        f"💵 К оплате: {price} ₽\n\n"
        f"Счёт действителен 30 минут. После перевода бот автоматически подтвердит оплату.",
        reply_markup=kb.as_markup(),
    )
    await cb.answer()


async def mark_paid(bot: Bot, oid: int):
    cur = db.execute("UPDATE orders SET status='paid' WHERE id=? AND status='pending'", (oid,))
    if cur.rowcount == 0:
        return False
    row = db.execute(
        "SELECT user_id, username, item_id, item_name, recipient, price, promo, pay_method FROM orders WHERE id=?",
        (oid,),
    ).fetchone()
    user_id, username, item_id, item_name, recipient, price, promo, pay_method = row
    title = item_name or item_id
    if promo:
        db.execute("UPDATE promos SET used=used+1 WHERE code=?", (promo,))
        db.execute("INSERT INTO promo_uses (code, user_id) VALUES (?,?)", (promo, user_id))
    ref_row = db.execute("SELECT referrer_id FROM users WHERE user_id=?", (user_id,)).fetchone()
    if ref_row and ref_row[0] and REF_PERCENT > 0:
        bonus = max(1, price * REF_PERCENT // 100)
        db.execute("UPDATE users SET balance = balance + ? WHERE user_id=?", (bonus, ref_row[0]))
        try:
            await bot.send_message(
                ref_row[0],
                f"💸 Реферальный бонус!\n"
                f"Ваш реферал совершил покупку на {price} ₽.\n"
                f"На ваш баланс начислено: +{bonus} ₽",
            )
        except Exception:
            pass
    db.commit()
    if pay_method == "crypto":
        try:
            await bot.send_message(
                user_id,
                f"✅ Оплата по заказу #{oid} получена!\n"
                f"Товар: {esc(title)}\n"
                f"Получатель: {esc(recipient)}\n\n"
                f"Ожидайте выдачи в ближайшее время.",
            )
        except Exception:
            pass
    kb = InlineKeyboardBuilder()
    kb.button(text="📦 Отметить выдачу", callback_data=f"adm:done:{oid}")
    if username:
        kb.button(text="✉️ Написать клиенту", url=f"https://t.me/{username}")
    kb.adjust(1)
    await notify_admins(
        bot,
        f"💰 Новый оплаченный заказ #{oid}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📦 Товар: {esc(title)} — {price} ₽\n"
        f"🎯 Получатель: {esc(recipient)}\n"
        f"👤 Покупатель: @{esc(username or 'без_ника')} ({user_id})\n"
        f"💳 Способ: {'CryptoBot' if pay_method == 'crypto' else 'Баланс'}"
        + (f"\n🎟 Промокод: {esc(promo)}" if promo else ""),
        kb.as_markup(),
    )
    return True


@router.callback_query(F.data.startswith("chk:"))
async def check_payment(cb: CallbackQuery, bot: Bot):
    oid = int(cb.data.split(":")[1])
    row = db.execute("SELECT invoice_id, status, user_id FROM orders WHERE id=?", (oid,)).fetchone()
    if not row or row[2] != cb.from_user.id:
        await cb.answer("Заказ не найден", show_alert=True)
        return
    invoice_id, status, _ = row
    if status != "pending":
        await cb.answer(f"Статус заказа: {status}", show_alert=True)
        return
    try:
        st = (await get_invoice_statuses([invoice_id])).get(invoice_id)
    except Exception:
        await cb.answer("Не удалось проверить оплату, попробуйте через пару секунд", show_alert=True)
        return
    if st == "paid":
        await mark_paid(bot, oid)
        await cb.answer("Оплата подтверждена ✅", show_alert=True)
    else:
        await cb.answer("Оплата пока не поступила ⏳", show_alert=True)


# ---------- Профиль и история заказов ----------
@router.callback_query(F.data == "profile")
async def user_profile(cb: CallbackQuery, bot: Bot):
    uid = cb.from_user.id
    user_row = db.execute("SELECT balance, joined FROM users WHERE user_id=?", (uid,)).fetchone()
    bal = user_row[0] if user_row else 0
    joined = (user_row[1] if user_row and user_row[1] else "")[:10]
    orders_cnt, spent = db.execute(
        "SELECT COUNT(), COALESCE(SUM(price),0) FROM orders WHERE user_id=? AND status IN ('paid','done')",
        (uid,),
    ).fetchone()
    refs_cnt = db.execute("SELECT COUNT() FROM users WHERE referrer_id=?", (uid,)).fetchone()[0]
    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start=ref_{uid}"
    kb = InlineKeyboardBuilder()
    kb.button(text="📦 История заказов", callback_data="my_orders")
    kb.button(text="⬅️ В главное меню", callback_data="menu")
    kb.adjust(1)
    text = (
        f"👤 Личный кабинет\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 Ваш ID: {uid}\n"
        f"📅 В магазине с: {esc(joined)}\n"
        f"💰 Баланс: {bal} ₽\n"
        f"🛍 Успешных покупок: {orders_cnt} (на {spent} ₽)\n\n"
        f"🤝 Реферальная программа ({REF_PERCENT}%)\n"
        f"Приглашено друзей: {refs_cnt}\n"
        f"Ваша ссылка (нажмите, чтобы скопировать):\n"
        f"{ref_link}"
    )
    await safe_edit(cb, text, reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(F.data == "my_orders")
async def my_orders(cb: CallbackQuery):
    rows = db.execute(
        "SELECT id, item_id, item_name, recipient, price, status FROM orders "
        "WHERE user_id=? ORDER BY id DESC LIMIT 10",
        (cb.from_user.id,),
    ).fetchall()
    icons = {
        "pending": "⏳ Ожидает оплаты",
        "paid": "💳 Оплачен (в работе)",
        "done": "✅ Выполнен",
        "expired": "⌛ Счёт истёк",
        "error": "⚠️ Ошибка",
    }
    lines = []
    for oid, iid, iname, rec, price, st in rows:
        title = iname or iid
        lines.append(f"• #{oid} {esc(title)} ({price} ₽) → {esc(rec)}\n  {icons.get(st, st)}")
    kb = InlineKeyboardBuilder()
    kb.button(text="👤 Профиль", callback_data="profile")
    kb.button(text="⬅️ В главное меню", callback_data="menu")
    kb.adjust(2)
    body = "\n\n".join(lines) if lines else "У вас пока нет оформленных заказов."
    await safe_edit(cb, f"📦 Последние заказы\n━━━━━━━━━━━━━━━━━━━━\n{body}", reply_markup=kb.as_markup())
    await cb.answer()


# ---------- Фоновая проверка счетов ----------
async def poller(bot: Bot):
    while True:
        await asyncio.sleep(20)
        try:
            rows = db.execute(
                "SELECT id, invoice_id, user_id FROM orders "
                "WHERE status='pending' AND pay_method='crypto' AND invoice_id IS NOT NULL LIMIT 100"
            ).fetchall()
            if not rows:
                continue
            statuses = await get_invoice_statuses([r[1] for r in rows])
            for oid, inv, user_id in rows:
                st = statuses.get(inv)
                if st == "paid":
                    await mark_paid(bot, oid)
                elif st == "expired":
                    db.execute("UPDATE orders SET status='expired' WHERE id=? AND status='pending'", (oid,))
                    db.commit()
                    try:
                        await bot.send_message(user_id, f"⌛ Счёт по заказу #{oid} истёк. Вы можете оформить заказ заново.")
                    except Exception:
                        pass
        except Exception:
            logging.exception("poller error")


# ---------- Админ-панель ----------
def admin_menu_kb():
    pending_delivery = db.execute("SELECT COUNT(*) FROM orders WHERE status='paid'").fetchone()[0]
    kb = InlineKeyboardBuilder()
    kb.button(text=f"📦 Очередь выдачи ({pending_delivery})", callback_data="adm:queue")
    kb.button(text="📊 Статистика", callback_data="adm:stats")
    kb.button(text="🛍 Каталог и цены", callback_data="adm:catalog")
    kb.button(text="👥 Пользователи", callback_data="adm:users")
    kb.button(text="🎟 Промокоды", callback_data="adm:promos")
    kb.button(text="📢 Рассылка", callback_data="adm:bc")
    kb.button(text="🏠 В магазин", callback_data="menu")
    kb.adjust(1, 2, 2, 1, 1)
    return kb.as_markup()


@admin_router.message(Command("admin"))
async def admin_panel(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer(
        f"⚙️ Панель управления {esc(SHOP)}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Выберите раздел администрирования:",
        reply_markup=admin_menu_kb(),
    )


@admin_router.callback_query(F.data == "adm:menu")
async def admin_back(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(
        cb,
        f"⚙️ Панель управления {esc(SHOP)}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Выберите раздел администрирования:",
        reply_markup=admin_menu_kb(),
    )
    await cb.answer()


@admin_router.callback_query(F.data == "adm:stats")
async def admin_stats(cb: CallbackQuery):
    def q(sql):
        return db.execute(sql).fetchone()[0] or 0

    users = q("SELECT COUNT() FROM users")
    users_day = q("SELECT COUNT() FROM users WHERE joined >= datetime('now','-1 day')")
    total = q("SELECT COUNT() FROM orders")
    paid = q("SELECT COUNT() FROM orders WHERE status='paid'")
    done = q("SELECT COUNT(*) FROM orders WHERE status='done'")
    rev_all = q("SELECT SUM(price) FROM orders WHERE status IN ('paid','done')")
    rev_week = q("SELECT SUM(price) FROM orders WHERE status IN ('paid','done') AND created >= datetime('now','-7 day')")
    rev_day = q("SELECT SUM(price) FROM orders WHERE status IN ('paid','done') AND created >= datetime('now','-1 day')")
    text = (
        f"📊 Аналитика {esc(SHOP)}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Пользователей: {users} (+{users_day} за 24ч)\n"
        f"📦 Всего заказов: {total}\n"
        f"⏳ Ждут выдачи: {paid}\n"
        f"✅ Выполнено: {done}\n\n"
        f"💰 Выручка:\n"
        f"• За 24 часа: {rev_day} ₽\n"
        f"• За 7 дней: {rev_week} ₽\n"
        f"• За всё время: {rev_all} ₽"
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="🔄 Обновить", callback_data="adm:stats")
    kb.button(text="⬅️ В админку", callback_data="adm:menu")
    kb.adjust(1)
    await safe_edit(cb, text, reply_markup=kb.as_markup())
    await cb.answer()


@admin_router.callback_query(F.data == "adm:queue")
async def admin_queue(cb: CallbackQuery):
    rows = db.execute(
        "SELECT id, user_id, username, item_id, item_name, recipient, price FROM orders "
        "WHERE status='paid' ORDER BY id LIMIT 10"
    ).fetchall()
    await cb.answer()
    if not rows:
        kb = InlineKeyboardBuilder()
        kb.button(text="⬅️ В админку", callback_data="adm:menu")
        await safe_edit(cb, "✅ Очередь выдачи пуста! Все оплаченные заказы выполнены.", reply_markup=kb.as_markup())
        return
    for oid, uid, uname, iid, iname, recipient, price in rows:
        kb = InlineKeyboardBuilder()
        kb.button(text="📦 Выдано", callback_data=f"adm:done:{oid}")
        if uname:
            kb.button(text="✉️ Написать", url=f"https://t.me/{uname}")
        kb.adjust(2)
        await cb.message.answer(
            f"📌 Заказ #{oid}\n"
            f"Товар: {esc(iname or iid)} ({price} ₽)\n"
            f"Получатель: {esc(recipient)}\n"
            f"Клиент: @{esc(uname or 'без_ника')} ({uid})",
            reply_markup=kb.as_markup(),
        )


@admin_router.callback_query(F.data.startswith("adm:done:"))
async def admin_done(cb: CallbackQuery, bot: Bot):
    oid = int(cb.data.split(":")[2])
    cur = db.execute("UPDATE orders SET status='done' WHERE id=? AND status='paid'", (oid,))
    db.commit()
    if cur.rowcount == 0:
        await cb.answer("Заказ уже выполнен или не найден", show_alert=True)
        return
    user_id = db.execute("SELECT user_id FROM orders WHERE id=?", (oid,)).fetchone()[0]
    try:
        await bot.send_message(
            user_id,
            f"🎉 Заказ #{oid} успешно выполнен!\nСпасибо, что выбираете {esc(SHOP)}!",
        )
    except Exception:
        pass
    await cb.message.edit_text(cb.message.html_text + "\n\n✅ Статус: Выдано")
    await cb.answer("Отмечено как выданное ✅")


# ---------- Управление каталогом из админки ----------
@admin_router.callback_query(F.data == "adm:catalog")
async def admin_catalog(cb: CallbackQuery):
    cats = db.execute("SELECT key, title FROM categories ORDER BY sort_order, rowid").fetchall()
    kb = InlineKeyboardBuilder()
    for key, title in cats:
        kb.button(text=f"📂 {title}", callback_data=f"adm:cat:{key}")
    kb.button(text="➕ Добавить категорию", callback_data="adm:cat_add")
    kb.button(text="⬅️ В админку", callback_data="adm:menu")
    kb.adjust(1)
    await safe_edit(
        cb,
        "🛍 Управление каталогом\n━━━━━━━━━━━━━━━━━━━━\nВыберите категорию для редактирования товаров:",
        reply_markup=kb.as_markup(),
    )
    await cb.answer()


@admin_router.callback_query(F.data == "adm:cat_add")
async def admin_cat_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFSM.cat_add)
    await cb.message.answer("Введите название новой категории (например: 🎮 Игры):\nОтмена: /admin")
    await cb.answer()


@admin_router.message(AdminFSM.cat_add, F.text)
async def admin_cat_save(msg: Message, state: FSMContext):
    title = msg.text.strip()
    key = f"c{int(datetime.now().timestamp())}"
    db.execute("INSERT INTO categories (key, title) VALUES (?,?)", (key, title))
    db.commit()
    await state.clear()
    await msg.answer(f"✅ Категория {esc(title)} создана!", reply_markup=admin_menu_kb())


@admin_router.callback_query(F.data.startswith("adm:cat:"))
async def admin_cat_view(cb: CallbackQuery):
    key = cb.data.split(":", 2)[2]
    cat = db.execute("SELECT title FROM categories WHERE key=?", (key,)).fetchone()
    if not cat:
        await cb.answer("Категория не найдена", show_alert=True)
        return
    items = db.execute("SELECT id, name, price FROM items WHERE cat_key=? AND active=1", (key,)).fetchall()
    kb = InlineKeyboardBuilder()
    for iid, name, price in items:
        kb.button(text=f"✏️ {name} — {price} ₽", callback_data=f"adm:itm:{iid}")
    kb.button(text="➕ Добавить товар сюда", callback_data=f"adm:itm_add:{key}")
    kb.button(text="🗑 Удалить категорию", callback_data=f"adm:cat_del:{key}")
    kb.button(text="⬅️ К категориям", callback_data="adm:catalog")
    kb.adjust(1)
    await safe_edit(cb, f"📂 {esc(cat[0])}\nВыберите товар или добавьте новый:", reply_markup=kb.as_markup())
    await cb.answer()


@admin_router.callback_query(F.data.startswith("adm:cat_del:"))
async def admin_cat_del(cb: CallbackQuery):
    key = cb.data.split(":", 2)[2]
    db.execute("UPDATE items SET active=0 WHERE cat_key=?", (key,))
    db.execute("DELETE FROM categories WHERE key=?", (key,))
    db.commit()
    await cb.answer("Категория удалена 🗑")
    await admin_catalog(cb)


@admin_router.callback_query(F.data.startswith("adm:itm_add:"))
async def admin_item_add(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":", 2)[2]
    await state.update_data(cat_key=key)
    await state.set_state(AdminFSM.item_add)
    await cb.message.answer(
        "Отправьте новый товар в формате:\n"
        "Название | Цена | Описание\n\n"
        "Пример:\n250 звёзд | 420 | Быстрое пополнение по юзернейму",
    )
    await cb.answer()


@admin_router.message(AdminFSM.item_add, F.text)
async def admin_item_save(msg: Message, state: FSMContext):
    parts = [p.strip() for p in msg.text.split("|")]
    if len(parts) < 2 or not parts[1].isdigit():
        await msg.answer("⚠️ Неверный формат. Пример: 250 звёзд | 420 | Описание товара")
        return
    data = await state.get_data()
    iid = f"i{int(datetime.now().timestamp())}"
    name = parts[0]
    price = int(parts[1])
    desc = parts[2] if len(parts) > 2 else ""
    db.execute(
        "INSERT INTO items (id, cat_key, name, price, description, active) VALUES (?,?,?,?,?,1)",
        (iid, data["cat_key"], name, price, desc),
    )
    db.commit()
    await state.clear()
    await msg.answer(f"✅ Товар {esc(name)} ({price} ₽) добавлен!", reply_markup=admin_menu_kb())


@admin_router.callback_query(F.data.startswith("adm:itm:"))
async def admin_item_view(cb: CallbackQuery):
    iid = cb.data.split(":", 2)[2]
    item = get_item(iid)
    if not item:
        await cb.answer("Товар не найден", show_alert=True)
        return
    _, cat_key, name, price, desc = item
    kb = InlineKeyboardBuilder()
    kb.button(text="💵 Изменить цену", callback_data=f"adm:itm_prc:{iid}")
    kb.button(text="📝 Изменить описание", callback_data=f"adm:itm_dsc:{iid}")
    kb.button(text="🗑 Удалить товар", callback_data=f"adm:itm_del:{iid}")
    kb.button(text="⬅️ Назад", callback_data=f"adm:cat:{cat_key}")
    kb.adjust(1)
    await safe_edit(
        cb,
        f"🏷 {esc(name)}\nЦена: {price} ₽\nОписание: {esc(desc)}",
        reply_markup=kb.as_markup(),
    )
    await cb.answer()


@admin_router.callback_query(F.data.startswith("adm:itm_prc:"))
async def admin_item_price_start(cb: CallbackQuery, state: FSMContext):
    iid = cb.data.split(":", 2)[2]
    await state.update_data(edit_iid=iid)
    await state.set_state(AdminFSM.item_edit_price)
    await cb.message.answer("Введите новую цену в рублях (только число):")
    await cb.answer()


@admin_router.message(AdminFSM.item_edit_price, F.text)
async def admin_item_price_save(msg: Message, state: FSMContext):
    if not msg.text.strip().isdigit():
        await msg.answer("⚠️ Введите целое число (например: 250):")
        return
    data = await state.get_data()
    new_price = int(msg.text.strip())
    db.execute("UPDATE items SET price=? WHERE id=?", (new_price, data["edit_iid"]))
    db.commit()
    await state.clear()
    await msg.answer(f"✅ Цена обновлена на {new_price} ₽!", reply_markup=admin_menu_kb())


@admin_router.callback_query(F.data.startswith("adm:itm_dsc:"))
async def admin_item_desc_start(cb: CallbackQuery, state: FSMContext):
    iid = cb.data.split(":", 2)[2]
    await state.update_data(edit_iid=iid)
    await state.set_state(AdminFSM.item_edit_desc)
    await cb.message.answer("Введите новое описание товара:")
    await cb.answer()


@admin_router.message(AdminFSM.item_edit_desc, F.text)
async def admin_item_desc_save(msg: Message, state: FSMContext):
    data = await state.get_data()
    db.execute("UPDATE items SET description=? WHERE id=?", (msg.text.strip(), data["edit_iid"]))
    db.commit()
    await state.clear()
    await msg.answer("✅ Описание товара обновлено!", reply_markup=admin_menu_kb())


@admin_router.callback_query(F.data.startswith("adm:itm_del:"))
async def admin_item_del(cb: CallbackQuery):
    iid = cb.data.split(":", 2)[2]
    db.execute("UPDATE items SET active=0 WHERE id=?", (iid,))
    db.commit()
    await cb.answer("Товар удалён 🗑")
    await admin_catalog(cb)


# ---------- Управление пользователями ----------
@admin_router.callback_query(F.data == "adm:users")
async def admin_users(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFSM.user_search)
    await cb.message.answer("🔍 Отправьте ID пользователя или его @username для поиска:")
    await cb.answer()


@admin_router.message(AdminFSM.user_search, F.text)
async def admin_user_found(msg: Message, state: FSMContext):
    q = msg.text.strip().lstrip("@")
    if q.isdigit():
        row = db.execute("SELECT user_id FROM users WHERE user_id=?", (int(q),)).fetchone()
    else:
        row = db.execute("SELECT user_id FROM users WHERE LOWER(username)=LOWER(?)", (q,)).fetchone()
    if not row:
        await msg.answer("❌ Пользователь не найден в базе. Попробуйте снова или нажмите /admin")
        return
    await state.clear()
    await send_user_card(msg, row[0])


async def send_user_card(target, uid: int):
    uid, uname, bal, banned, joined = db.execute(
        "SELECT user_id, username, balance, is_banned, joined FROM users WHERE user_id=?",
        (uid,),
    ).fetchone()
    orders_cnt = db.execute(
        "SELECT COUNT(*) FROM orders WHERE user_id=? AND status IN ('paid','done')",
        (uid,),
    ).fetchone()[0]
    kb = InlineKeyboardBuilder()
    kb.button(text="💰 Изменить баланс", callback_data=f"adm:ubal:{uid}")
    kb.button(
        text=("✅ Разбанить" if banned else "🚫 Забанить"),
        callback_data=f"adm:uban:{uid}",
    )
    kb.button(text="⬅️ В админку", callback_data="adm:menu")
    kb.adjust(1)
    text = (
        f"👤 Карточка клиента\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🆔 ID: {uid}\n"
        f"👤 Ник: @{esc(uname or 'нет')}\n"
        f"💰 Баланс: {bal} ₽\n"
        f"🛍 Покупок: {orders_cnt}\n"
        f"Статус: {'🚫 Заблокирован' if banned else '🟢 Активен'}"
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, reply_markup=kb.as_markup())
    else:
        await target.answer(text, reply_markup=kb.as_markup())


@admin_router.callback_query(F.data.startswith("adm:uban:"))
async def admin_user_ban(cb: CallbackQuery):
    uid = int(cb.data.split(":")[2])
    db.execute("UPDATE users SET is_banned = 1 - is_banned WHERE user_id=?", (uid,))
    db.commit()
    await send_user_card(cb, uid)
    await cb.answer("Статус обновлён")


@admin_router.callback_query(F.data.startswith("adm:ubal:"))
async def admin_user_bal_ask(cb: CallbackQuery, state: FSMContext):
    uid = int(cb.data.split(":")[2])
    await state.update_data(target_uid=uid)
    await state.set_state(AdminFSM.user_balance)
    await cb.message.answer(
        "Введите сумму изменения баланса:\n"
        "• +500 — начислить 500 ₽\n"
        "• -200 — списать 200 ₽\n"
        "• 1000 — установить ровно 1000 ₽",
    )
    await cb.answer()


@admin_router.message(AdminFSM.user_balance, F.text)
async def admin_user_bal_save(msg: Message, state: FSMContext):
    raw = msg.text.strip()
    data = await state.get_data()
    uid = data["target_uid"]
    try:
        if raw.startswith("+"):
            db.execute("UPDATE users SET balance = balance + ? WHERE user_id=?", (int(raw[1:]), uid))
        elif raw.startswith("-"):
            db.execute("UPDATE users SET balance = MAX(0, balance - ?) WHERE user_id=?", (int(raw[1:]), uid))
        else:
            db.execute("UPDATE users SET balance = ? WHERE user_id=?", (int(raw), uid))
        db.commit()
    except ValueError:
        await msg.answer("⚠️ Неверный формат числа.")
        return
    await state.clear()
    await send_user_card(msg, uid)


# ---------- Промокоды ----------
def promos_view():
    rows = db.execute("SELECT code, percent, max_uses, used FROM promos").fetchall()
    lines = [f"• {esc(c)} — {p}% ({u}/{m if m else '∞'})" for c, p, m, u in rows]
    text = "🎟 Управление промокодами\n━━━━━━━━━━━━━━━━━━━━\n" + ("\n".join(lines) or "Активных промокодов нет.")
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Создать промокод", callback_data="adm:padd")
    for c, *_ in rows:
        kb.button(text=f"🗑 Удалить {c}", callback_data=f"adm:pdel:{c}")
    kb.button(text="⬅️ В админку", callback_data="adm:menu")
    kb.adjust(1)
    return text, kb.as_markup()


@admin_router.callback_query(F.data == "adm:promos")
async def admin_promos(cb: CallbackQuery):
    text, kb = promos_view()
    await safe_edit(cb, text, reply_markup=kb)
    await cb.answer()


@admin_router.callback_query(F.data == "adm:padd")
async def admin_promo_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFSM.promo_add)
    await cb.message.answer(
        "Отправьте данные промокода в формате:\n"
        "КОД ПРОЦЕНТ ЛИМИТ\n\n"
        "Пример: KRML15 15 100 (лимит 0 = без ограничений)",
    )
    await cb.answer()


@admin_router.message(AdminFSM.promo_add, F.text)
async def admin_promo_save(msg: Message, state: FSMContext):
    try:
        code, percent, limit = msg.text.split()
        percent, limit = int(percent), int(limit)
        assert 1 <= percent <= 99 and limit >= 0
    except Exception:
        await msg.answer("⚠️ Неверный формат. Пример: KRML15 15 100")
        return
    db.execute(
        "INSERT OR REPLACE INTO promos (code, percent, max_uses, used, active) "
        "VALUES (?,?,?,COALESCE((SELECT used FROM promos WHERE code=?),0),1)",
        (code.upper(), percent, limit, code.upper()),
    )
    db.commit()
    await state.clear()
    text, kb = promos_view()
    await msg.answer(f"✅ Промокод {esc(code.upper())} сохранён!\n\n" + text, reply_markup=kb)


@admin_router.callback_query(F.data.startswith("adm:pdel:"))
async def admin_promo_del(cb: CallbackQuery):
    db.execute("DELETE FROM promos WHERE code=?", (cb.data.split(":")[2],))
    db.commit()
    text, kb = promos_view()
    await safe_edit(cb, text, reply_markup=kb)
    await cb.answer("Удалён 🗑")


# ---------- Рассылка ----------
@admin_router.callback_query(F.data == "adm:bc")
async def admin_bc(cb: CallbackQuery, state: FSMContext):
    await state.set_state(AdminFSM.broadcast)
    await cb.message.answer("📢 Отправьте пост для рассылки (текст, фото, видео или кружок):\nОтмена: /admin")
    await cb.answer()


@admin_router.message(AdminFSM.broadcast)
async def admin_bc_preview(msg: Message, state: FSMContext):
    await state.update_data(chat_id=msg.chat.id, message_id=msg.message_id)
    await state.set_state(AdminFSM.broadcast_confirm)
    total = db.execute("SELECT COUNT(*) FROM users WHERE is_banned=0").fetchone()[0]
    kb = InlineKeyboardBuilder()
    kb.button(text=f"🚀 Запустить рассылку ({total} чел.)", callback_data="adm:bc_go")
    kb.button(text="❌ Отмена", callback_data="adm:menu")
    kb.adjust(1)
    await msg.answer("Подтвердите запуск рассылки:", reply_markup=kb.as_markup())


@admin_router.callback_query(AdminFSM.broadcast_confirm, F.data == "adm:bc_go")
async def admin_bc_go(cb: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    await safe_edit(cb, "⏳ Рассылка запущена... Вы получите отчёт по завершении.")
    asyncio.create_task(run_broadcast(bot, cb.from_user.id, data["chat_id"], data["message_id"]))
    await cb.answer()


async def run_broadcast(bot: Bot, admin_id: int, chat_id: int, message_id: int):
    ids = [r[0] for r in db.execute("SELECT user_id FROM users WHERE is_banned=0")]
    ok = fail = 0
    for uid in ids:
        try:
            await bot.copy_message(uid, chat_id, message_id)
            ok += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            try:
                await bot.copy_message(uid, chat_id, message_id)
                ok += 1
            except Exception:
                fail += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            fail += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.05)
    await bot.send_message(
        admin_id,
        f"📢 Рассылка завершена\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ Доставлено: {ok}\n"
        f"❌ Не доставлено: {fail}",
    )


# ---------- Запуск ----------
async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_router)
    dp.include_router(router)
    asyncio.create_task(poller(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
