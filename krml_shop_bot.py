"""
KRML SHOP — бот-магазин (Stars, Premium и т.д.)
Оплата: CryptoBot (Crypto Pay API), промокоды, рассылка, админ-панель.

Установка:  pip install aiogram
Запуск:     python krml_shop_bot.py

Переменные окружения:
  BOT_TOKEN       токен бота от @BotFather
  CRYPTO_TOKEN    токен приложения из @CryptoBot -> Crypto Pay -> Create App
  ADMIN_IDS       ID админов через запятую, например 123456,789012
  CHANNEL         (необязательно) @канал для обязательной подписки
  SUPPORT         (необязательно) username поддержки без @
  CRYPTO_TESTNET  1 = тестовая сеть (@CryptoTestnetBot), по умолчанию 0
"""
import asyncio
import logging
import os
import sqlite3

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

def load_config(name="config.env"):
    """Читает настройки из файла config.env рядом со скриптом."""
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
CRYPTO_API = ("https://testnet-pay.crypt.bot/api" if os.getenv("CRYPTO_TESTNET") == "1"
              else "https://pay.crypt.bot/api")

# ---------- Каталог: категория -> {id: (название, цена в ₽)} ----------
CATALOG = {
    "stars": ("⭐ Telegram Stars", {
        "s50": ("50 звёзд", 90),
        "s100": ("100 звёзд", 170),
        "s500": ("500 звёзд", 800),
        "s1000": ("1000 звёзд", 1550),
    }),
    "premium": ("💎 Telegram Premium", {
        "p3": ("Premium 3 месяца", 1100),
        "p6": ("Premium 6 месяцев", 1500),
        "p12": ("Premium 12 месяцев", 2600),
    }),
    "other": ("🎁 Другое", {
        "g1": ("Подарок (пример)", 150),
    }),
}
ITEMS = {i: v for _, (_, items) in CATALOG.items() for i, v in items.items()}

# ---------- База данных ----------
db = sqlite3.connect("krml_shop.db")
db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY, username TEXT,
    joined TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER, username TEXT, item_id TEXT, recipient TEXT,
    price INTEGER, promo TEXT, invoice_id INTEGER,
    status TEXT DEFAULT 'pending',
    created TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS promos (
    code TEXT PRIMARY KEY, percent INTEGER, max_uses INTEGER DEFAULT 0,
    used INTEGER DEFAULT 0, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS promo_uses (code TEXT, user_id INTEGER);
""")
db.commit()

router = Router()
admin_router = Router()


class IsAdmin(BaseFilter):
    async def __call__(self, event) -> bool:
        return event.from_user.id in ADMINS


admin_router.message.filter(IsAdmin())
admin_router.callback_query.filter(IsAdmin())


class Order(StatesGroup):
    recipient = State()
    promo = State()


class Admin(StatesGroup):
    promo_add = State()
    broadcast = State()
    broadcast_confirm = State()


# ---------- CryptoBot API ----------
async def crypto(method: str, **params):
    async with aiohttp.ClientSession() as s:
        async with s.post(f"{CRYPTO_API}/{method}", json=params,
                          headers={"Crypto-Pay-API-Token": CRYPTO_TOKEN}) as r:
            data = await r.json()
    if not data.get("ok"):
        raise RuntimeError(f"CryptoPay error: {data}")
    return data["result"]


async def get_invoice_statuses(invoice_ids) -> dict:
    res = await crypto("getInvoices", invoice_ids=",".join(map(str, invoice_ids)))
    items = res["items"] if isinstance(res, dict) else res
    return {i["invoice_id"]: i["status"] for i in items}


# ---------- Вспомогательное ----------
def main_menu():
    kb = InlineKeyboardBuilder()
    for key, (title, _) in CATALOG.items():
        kb.button(text=title, callback_data=f"cat:{key}")
    kb.button(text="📦 Мои заказы", callback_data="my_orders")
    if SUPPORT:
        kb.button(text="💬 Поддержка", url=f"https://t.me/{SUPPORT}")
    kb.adjust(1)
    return kb.as_markup()


def category_menu(key):
    kb = InlineKeyboardBuilder()
    for iid, (name, price) in CATALOG[key][1].items():
        kb.button(text=f"{name} — {price} ₽", callback_data=f"buy:{iid}")
    kb.button(text="⬅️ Назад", callback_data="menu")
    kb.adjust(1)
    return kb.as_markup()


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if not CHANNEL:
        return True
    try:
        m = await bot.get_chat_member(CHANNEL, user_id)
        return m.status in ("member", "administrator", "creator")
    except Exception:
        return False


def check_promo(code: str, user_id: int):
    """Возвращает (процент, ошибка)."""
    row = db.execute("SELECT percent, max_uses, used, active FROM promos WHERE code=?",
                     (code.upper(),)).fetchone()
    if not row:
        return None, "Промокод не найден."
    percent, max_uses, used, active = row
    if not active:
        return None, "Промокод отключён."
    if max_uses and used >= max_uses:
        return None, "Лимит использований промокода исчерпан."
    if db.execute("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?",
                  (code.upper(), user_id)).fetchone():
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
    db.execute("INSERT INTO users (user_id, username) VALUES (?,?) "
               "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username",
               (msg.from_user.id, msg.from_user.username))
    db.commit()
    if not await is_subscribed(bot, msg.from_user.id):
        await msg.answer(f"Чтобы пользоваться {SHOP}, подпишитесь на {CHANNEL} и нажмите /start")
        return
    await msg.answer(f"Добро пожаловать в {SHOP}! 🛒\nЧто хотите купить?", reply_markup=main_menu())


@router.callback_query(F.data == "menu")
async def menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text("Что хотите купить?", reply_markup=main_menu())


@router.callback_query(F.data.startswith("cat:"))
async def show_category(cb: CallbackQuery):
    key = cb.data.split(":")[1]
    await cb.message.edit_text(CATALOG[key][0], reply_markup=category_menu(key))


@router.callback_query(F.data.startswith("buy:"))
async def buy(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.update_data(item_id=cb.data.split(":")[1])
    await state.set_state(Order.recipient)
    await cb.message.answer("Отправьте @username аккаунта, на который нужно зачислить:")
    await cb.answer()


@router.message(Order.recipient, F.text)
async def got_recipient(msg: Message, state: FSMContext):
    recipient = msg.text.strip()
    if not recipient.startswith("@") or len(recipient) < 3:
        await msg.answer("Нужен username в формате @name. Попробуйте ещё раз:")
        return
    await state.update_data(recipient=recipient)
    await state.set_state(Order.promo)
    kb = InlineKeyboardBuilder()
    kb.button(text="Пропустить ➡️", callback_data="promo_skip")
    await msg.answer("Есть промокод? Отправьте его или нажмите «Пропустить».",
                     reply_markup=kb.as_markup())


@router.message(Order.promo, F.text)
async def got_promo(msg: Message, state: FSMContext):
    code = msg.text.strip().upper()
    percent, err = check_promo(code, msg.from_user.id)
    if err:
        kb = InlineKeyboardBuilder()
        kb.button(text="Пропустить ➡️", callback_data="promo_skip")
        await msg.answer(f"{err}\nПопробуйте другой или нажмите «Пропустить».",
                         reply_markup=kb.as_markup())
        return
    await state.update_data(promo=code, percent=percent)
    await msg.answer(f"Промокод применён: скидка {percent}% 🎉")
    await finish_order(msg, state, msg.from_user)


@router.callback_query(Order.promo, F.data == "promo_skip")
async def promo_skip(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await finish_order(cb.message, state, cb.from_user)


async def finish_order(message: Message, state: FSMContext, user):
    data = await state.get_data()
    await state.clear()
    name, base = ITEMS[data["item_id"]]
    percent = data.get("percent", 0)
    price = max(1, base * (100 - percent) // 100)

    cur = db.execute(
        "INSERT INTO orders (user_id, username, item_id, recipient, price, promo, status) "
        "VALUES (?,?,?,?,?,?, 'pending')",
        (user.id, user.username, data["item_id"], data["recipient"], price, data.get("promo")))
    db.commit()
    oid = cur.lastrowid

    try:
        inv = await crypto("createInvoice", currency_type="fiat", fiat="RUB",
                           amount=str(price), description=f"{SHOP}: {name}",
                           payload=str(oid), expires_in=1800)
    except Exception:
        logging.exception("createInvoice failed")
        db.execute("UPDATE orders SET status='error' WHERE id=?", (oid,))
        db.commit()
        await message.answer("Не удалось создать счёт. Попробуйте позже.")
        return

    db.execute("UPDATE orders SET invoice_id=? WHERE id=?", (inv["invoice_id"], oid))
    db.commit()
    url = inv.get("bot_invoice_url") or inv.get("pay_url")

    kb = InlineKeyboardBuilder()
    kb.button(text="💳 Оплатить в CryptoBot", url=url)
    kb.button(text="🔄 Проверить оплату", callback_data=f"chk:{oid}")
    kb.adjust(1)
    await message.answer(
        f"Заказ #{oid}\nТовар: {name}\nПолучатель: {data['recipient']}\n"
        f"К оплате: {price} ₽" + (f" (скидка {percent}%)" if percent else "") +
        "\n\nСчёт действует 30 минут. Оплата проверяется автоматически.",
        reply_markup=kb.as_markup())


async def mark_paid(bot: Bot, oid: int):
    cur = db.execute("UPDATE orders SET status='paid' WHERE id=? AND status='pending'", (oid,))
    if cur.rowcount == 0:
        return False
    user_id, username, item_id, recipient, price, promo = db.execute(
        "SELECT user_id, username, item_id, recipient, price, promo FROM orders WHERE id=?",
        (oid,)).fetchone()
    if promo:
        db.execute("UPDATE promos SET used=used+1 WHERE code=?", (promo,))
        db.execute("INSERT INTO promo_uses (code, user_id) VALUES (?,?)", (promo, user_id))
    db.commit()

    await bot.send_message(user_id, f"Оплата по заказу #{oid} получена ✅ Скоро выдадим товар!")
    kb = InlineKeyboardBuilder()
    kb.button(text="📦 Выдано", callback_data=f"adm:done:{oid}")
    await notify_admins(
        bot,
        f"💰 Оплачен заказ #{oid}\n{ITEMS[item_id][0]} — {price} ₽\n"
        f"Получатель: {recipient}\nПокупатель: @{username} ({user_id})"
        + (f"\nПромокод: {promo}" if promo else ""),
        kb.as_markup())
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
        await cb.answer("Не удалось проверить, попробуйте позже", show_alert=True)
        return
    if st == "paid":
        await mark_paid(bot, oid)
        await cb.answer("Оплата найдена ✅")
    else:
        await cb.answer("Оплата пока не найдена", show_alert=True)


@router.callback_query(F.data == "my_orders")
async def my_orders(cb: CallbackQuery):
    rows = db.execute("SELECT id, item_id, status FROM orders WHERE user_id=? "
                      "ORDER BY id DESC LIMIT 10", (cb.from_user.id,)).fetchall()
    icons = {"pending": "⏳ ожидает оплаты", "paid": "💳 оплачен", "done": "✅ выполнен",
             "expired": "⌛ истёк", "error": "⚠️ ошибка"}
    text = "\n".join(f"#{i} {ITEMS[it][0]} — {icons.get(st, st)}" for i, it, st in rows)
    await cb.message.answer(text or "Заказов пока нет.")
    await cb.answer()


# ---------- Фоновая проверка счетов ----------
async def poller(bot: Bot):
    while True:
        await asyncio.sleep(20)
        try:
            rows = db.execute("SELECT id, invoice_id, user_id FROM orders "
                              "WHERE status='pending' AND invoice_id IS NOT NULL LIMIT 100").fetchall()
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
                        await bot.send_message(user_id, f"Счёт по заказу #{oid} истёк. Оформите заказ заново.")
                    except Exception:
                        pass
        except Exception:
            logging.exception("poller error")


# ---------- Админ-панель ----------
def admin_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 Статистика", callback_data="adm:stats")
    kb.button(text="📦 Ожидают выдачи", callback_data="adm:queue")
    kb.button(text="🎟 Промокоды", callback_data="adm:promos")
    kb.button(text="📢 Рассылка", callback_data="adm:bc")
    kb.adjust(2)
    return kb.as_markup()


@admin_router.message(Command("admin"))
async def admin_panel(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer(f"⚙️ Админ-панель {SHOP}", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "adm:menu")
async def admin_back(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text(f"⚙️ Админ-панель {SHOP}", reply_markup=admin_menu())


@admin_router.callback_query(F.data == "adm:stats")
async def admin_stats(cb: CallbackQuery):
    def q(sql):
        return db.execute(sql).fetchone()[0] or 0

    users = q("SELECT COUNT(*) FROM users")
    total = q("SELECT COUNT(*) FROM orders")
    pending = q("SELECT COUNT(*) FROM orders WHERE status='pending'")
    paid = q("SELECT COUNT(*) FROM orders WHERE status='paid'")
    done = q("SELECT COUNT(*) FROM orders WHERE status='done'")
    revenue = q("SELECT SUM(price) FROM orders WHERE status IN ('paid','done')")
    revenue_day = q("SELECT SUM(price) FROM orders WHERE status IN ('paid','done') "
                    "AND created >= datetime('now','-1 day')")
    text = (f"📊 Статистика {SHOP}\n\n"
            f"Пользователей: {users}\n"
            f"Заказов всего: {total}\n"
            f"Ожидают оплаты: {pending}\n"
            f"Ждут выдачи: {paid}\n"
            f"Выполнено: {done}\n"
            f"Выручка: {revenue} ₽\n"
            f"Выручка за 24ч: {revenue_day} ₽")
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Назад", callback_data="adm:menu")
    await cb.message.edit_text(text, reply_markup=kb.as_markup())


@admin_router.callback_query(F.data == "adm:queue")
async def admin_queue(cb: CallbackQuery):
    rows = db.execute("SELECT id, item_id, recipient, price FROM orders "
                      "WHERE status='paid' ORDER BY id LIMIT 10").fetchall()
    await cb.answer()
    if not rows:
        await cb.message.answer("Нет заказов, ожидающих выдачи ✅")
        return
    for oid, item_id, recipient, price in rows:
        kb = InlineKeyboardBuilder()
        kb.button(text="📦 Выдано", callback_data=f"adm:done:{oid}")
        await cb.message.answer(f"#{oid} {ITEMS[item_id][0]} — {price} ₽\nПолучатель: {recipient}",
                                reply_markup=kb.as_markup())


@admin_router.callback_query(F.data.startswith("adm:done:"))
async def admin_done(cb: CallbackQuery, bot: Bot):
    oid = int(cb.data.split(":")[2])
    cur = db.execute("UPDATE orders SET status='done' WHERE id=? AND status='paid'", (oid,))
    db.commit()
    if cur.rowcount == 0:
        await cb.answer("Уже выдано или не найден", show_alert=True)
        return
    user_id = db.execute("SELECT user_id FROM orders WHERE id=?", (oid,)).fetchone()[0]
    await bot.send_message(user_id, f"Заказ #{oid} выполнен 🎉 Спасибо, что выбрали {SHOP}!")
    await cb.message.edit_text(cb.message.text + "\n\n✅ Выдано")
    await cb.answer()


# --- промокоды ---
def promos_view():
    rows = db.execute("SELECT code, percent, max_uses, used FROM promos").fetchall()
    text = "🎟 Промокоды\n\n" + ("\n".join(
        f"{c} — {p}% ({u}/{m if m else '∞'})" for c, p, m, u in rows) or "Пока нет промокодов.")
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Создать", callback_data="adm:padd")
    for c, *_ in rows:
        kb.button(text=f"🗑 {c}", callback_data=f"adm:pdel:{c}")
    kb.button(text="⬅️ Назад", callback_data="adm:menu")
    kb.adjust(1, 2)
    return text, kb.as_markup()


@admin_router.callback_query(F.data == "adm:promos")
async def admin_promos(cb: CallbackQuery):
    text, kb = promos_view()
    await cb.message.edit_text(text, reply_markup=kb)


@admin_router.callback_query(F.data == "adm:padd")
async def admin_promo_add(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Admin.promo_add)
    await cb.message.answer("Отправьте: КОД ПРОЦЕНТ ЛИМИТ\nПример: SALE10 10 50\n"
                            "(лимит 0 = без ограничений)")
    await cb.answer()


@admin_router.message(Admin.promo_add, F.text)
async def admin_promo_save(msg: Message, state: FSMContext):
    try:
        code, percent, limit = msg.text.split()
        percent, limit = int(percent), int(limit)
        assert 1 <= percent <= 99 and limit >= 0
    except Exception:
        await msg.answer("Неверный формат. Пример: SALE10 10 50")
        return
    db.execute("INSERT OR REPLACE INTO promos (code, percent, max_uses, used, active) "
               "VALUES (?,?,?,COALESCE((SELECT used FROM promos WHERE code=?),0),1)",
               (code.upper(), percent, limit, code.upper()))
    db.commit()
    await state.clear()
    text, kb = promos_view()
    await msg.answer(f"Промокод {code.upper()} сохранён ✅\n\n" + text, reply_markup=kb)


@admin_router.callback_query(F.data.startswith("adm:pdel:"))
async def admin_promo_del(cb: CallbackQuery):
    db.execute("DELETE FROM promos WHERE code=?", (cb.data.split(":")[2],))
    db.commit()
    text, kb = promos_view()
    await cb.message.edit_text(text, reply_markup=kb)
    await cb.answer("Удалён")


# --- рассылка ---
@admin_router.callback_query(F.data == "adm:bc")
async def admin_bc(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Admin.broadcast)
    await cb.message.answer("Отправьте сообщение для рассылки (текст, фото, видео — как есть).\n"
                            "Отмена: /admin")
    await cb.answer()


@admin_router.message(Admin.broadcast)
async def admin_bc_preview(msg: Message, state: FSMContext):
    await state.update_data(chat_id=msg.chat.id, message_id=msg.message_id)
    await state.set_state(Admin.broadcast_confirm)
    total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    kb = InlineKeyboardBuilder()
    kb.button(text=f"✅ Отправить ({total})", callback_data="adm:bc_go")
    kb.button(text="❌ Отмена", callback_data="adm:menu")
    kb.adjust(1)
    await msg.answer("Отправить это сообщение всем пользователям?", reply_markup=kb.as_markup())


@admin_router.callback_query(Admin.broadcast_confirm, F.data == "adm:bc_go")
async def admin_bc_go(cb: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    await cb.message.edit_text("Рассылка запущена ⏳")
    asyncio.create_task(run_broadcast(bot, cb.from_user.id, data["chat_id"], data["message_id"]))
    await cb.answer()


async def run_broadcast(bot: Bot, admin_id: int, chat_id: int, message_id: int):
    ids = [r[0] for r in db.execute("SELECT user_id FROM users")]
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
        await asyncio.sleep(0.05)  # ~20 сообщений/сек, безопасно для лимитов
    await bot.send_message(admin_id, f"📢 Рассылка завершена\nДоставлено: {ok}\nНе доставлено: {fail}")


# ---------- Запуск ----------
async def main():
    logging.basicConfig(level=logging.INFO)
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_router)
    dp.include_router(router)
    asyncio.create_task(poller(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
