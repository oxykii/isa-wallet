import asyncio
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qsl, quote

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           MenuButtonWebApp, Message, WebAppInfo)

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])          # твой Telegram id (только ты можешь /mint)
PUBLIC_URL = os.environ["PUBLIC_URL"].rstrip("/")  # https-адрес этого сервера
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", "wallet.db")

COINS = ["USDT", "TON", "GRAM"]
NOTE = "Демо-монеты из игры. Реальной стоимости не имеют, вывести их нельзя."

bot = Bot(BOT_TOKEN)
dp = Dispatcher()
BOT_USERNAME = ""

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row


def init_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT);
    CREATE TABLE IF NOT EXISTS balances(
        user_id INTEGER, coin TEXT, cents INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(user_id, coin));
    CREATE TABLE IF NOT EXISTS checks(
        code TEXT PRIMARY KEY, creator INTEGER, coin TEXT, cents INTEGER,
        status TEXT, claimed_by INTEGER);
    CREATE TABLE IF NOT EXISTS history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, ts INTEGER,
        coin TEXT, cents INTEGER, note TEXT);
    """)
    db.commit()


# ---------- helpers ----------
def fmt(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def parse_amount(s: str):
    try:
        d = Decimal(s.replace(",", ".")).quantize(Decimal("0.01"))
    except (InvalidOperation, AttributeError):
        return None
    if d <= 0 or d > Decimal("1000000000"):
        return None
    return int(d * 100)


def upsert_user(uid: int, name: str):
    with db:
        db.execute("INSERT INTO users(id,name) VALUES(?,?) "
                   "ON CONFLICT(id) DO UPDATE SET name=excluded.name", (uid, name))


def get_balances(uid: int) -> dict:
    rows = db.execute("SELECT coin,cents FROM balances WHERE user_id=?", (uid,)).fetchall()
    return {r["coin"]: r["cents"] for r in rows}


def change(uid: int, coin: str, delta: int, note: str):
    """Меняет баланс. Бросает ValueError, если уйдёт в минус."""
    cur = get_balances(uid).get(coin, 0)
    if cur + delta < 0:
        raise ValueError("insufficient")
    with db:
        db.execute("INSERT INTO balances(user_id,coin,cents) VALUES(?,?,?) "
                   "ON CONFLICT(user_id,coin) DO UPDATE SET cents=cents+?",
                   (uid, coin, delta, delta))
        db.execute("INSERT INTO history(user_id,ts,coin,cents,note) VALUES(?,?,?,?,?)",
                   (uid, int(time.time()), coin, delta, note))


def open_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть Isa Wallet", web_app=WebAppInfo(url=PUBLIC_URL))]])


# ---------- bot ----------
@dp.message(CommandStart())
async def start(m: Message, command: CommandObject):
    upsert_user(m.from_user.id, m.from_user.first_name)
    arg = command.args or ""
    if arg.startswith("c_"):
        code = arg[2:]
        row = db.execute("SELECT * FROM checks WHERE code=?", (code,)).fetchone()
        if not row or row["status"] != "active":
            await m.answer("Этот чек уже получен или отменён.")
            return
        if row["creator"] == m.from_user.id:
            await m.answer("Это твой чек. Перешли его другу, а не открывай сам.")
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Получить", callback_data=f"cl:{code}")]])
        await m.answer(f"🧾 Чек на {fmt(row['cents'])} {row['coin']}\n\n{NOTE}", reply_markup=kb)
        return
    await m.answer("Isa Wallet — демо-кошелёк с игрушечными монетами.\n\n"
                   "/send 10 — отправить монеты чеком\n/balance — баланс\n\n" + NOTE,
                   reply_markup=open_kb())


@dp.message(Command("balance"))
async def balance(m: Message):
    upsert_user(m.from_user.id, m.from_user.first_name)
    b = get_balances(m.from_user.id)
    lines = [f"{c}: {fmt(b.get(c, 0))}" for c in COINS]
    await m.answer("Твой баланс (демо):\n" + "\n".join(lines))


@dp.message(Command("mint"))
async def mint(m: Message, command: CommandObject):
    if m.from_user.id != OWNER_ID:
        return
    args = (command.args or "").split()
    cents = parse_amount(args[0]) if args else None
    coin = args[1].upper() if len(args) > 1 else "USDT"
    if not cents or coin not in COINS:
        await m.answer("Формат: /mint 100 USDT")
        return
    change(m.from_user.id, coin, cents, "Начисление (админ)")
    await m.answer(f"Начислено {fmt(cents)} {coin}")


@dp.message(Command("send", "sand"))
async def send_cmd(m: Message, command: CommandObject):
    upsert_user(m.from_user.id, m.from_user.first_name)
    args = (command.args or "").split()
    cents = parse_amount(args[0]) if args else None
    if not cents:
        await m.answer("Формат: /send 10 или /send 10 USDT")
        return
    if len(args) > 1:
        coin = args[1].upper()
        if coin not in COINS:
            await m.answer("Монета не найдена. Доступны: " + ", ".join(COINS))
            return
        await make_check(m, m.from_user.id, coin, cents)
        return
    rows = [[InlineKeyboardButton(text=c, callback_data=f"mk:{c}:{cents}") for c in COINS]]
    await m.answer(f"Какую монету отправить? Сумма: {fmt(cents)}",
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def make_check(target: Message, uid: int, coin: str, cents: int):
    code = secrets.token_urlsafe(8)
    try:
        change(uid, coin, -cents, "Создан чек")
    except ValueError:
        await target.answer(f"Недостаточно {coin}. Твой баланс: {fmt(get_balances(uid).get(coin, 0))}")
        return
    with db:
        db.execute("INSERT INTO checks(code,creator,coin,cents,status) VALUES(?,?,?,?,'active')",
                   (code, uid, coin, cents))
    link = f"https://t.me/{BOT_USERNAME}?start=c_{code}"
    share = ("https://t.me/share/url?url=" + quote(link)
             + "&text=" + quote(f"🧾 Демо-чек на {fmt(cents)} {coin}"))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отправить другу", url=share)],
        [InlineKeyboardButton(text="Отменить чек", callback_data=f"cx:{code}")]])
    await target.answer(f"🧾 Демо-чек на {fmt(cents)} {coin}\n\n"
                        f"Получить: {link}\n\n{NOTE}",
                        reply_markup=kb)


@dp.callback_query(F.data.startswith("mk:"))
async def cb_make(cb: CallbackQuery):
    _, coin, cents = cb.data.split(":")
    if coin in COINS:
        await make_check(cb.message, cb.from_user.id, coin, int(cents))
    await cb.answer()


@dp.callback_query(F.data.startswith("cx:"))
async def cb_cancel(cb: CallbackQuery):
    code = cb.data[3:]
    row = db.execute("SELECT * FROM checks WHERE code=?", (code,)).fetchone()
    if not row or row["creator"] != cb.from_user.id:
        await cb.answer("Это не твой чек", show_alert=True)
        return
    if row["status"] != "active":
        await cb.answer("Чек уже получен или отменён", show_alert=True)
        return
    with db:
        db.execute("UPDATE checks SET status='cancelled' WHERE code=?", (code,))
    change(row["creator"], row["coin"], row["cents"], "Чек отменён")
    await cb.message.edit_text("Чек отменён, монеты вернулись на баланс.")
    await cb.answer()


@dp.callback_query(F.data.startswith("cl:"))
async def cb_claim(cb: CallbackQuery):
    code = cb.data[3:]
    upsert_user(cb.from_user.id, cb.from_user.first_name)
    row = db.execute("SELECT * FROM checks WHERE code=?", (code,)).fetchone()
    if not row or row["status"] != "active":
        await cb.answer("Чек уже получен или отменён", show_alert=True)
        return
    if row["creator"] == cb.from_user.id:
        await cb.answer("Нельзя получить свой чек", show_alert=True)
        return
    with db:
        db.execute("UPDATE checks SET status='claimed', claimed_by=? WHERE code=?",
                   (cb.from_user.id, code))
    change(cb.from_user.id, row["coin"], row["cents"], "Получен чек")
    await cb.message.edit_text(f"✅ Получено {fmt(row['cents'])} {row['coin']} (демо).",
                               reply_markup=open_kb())
    await cb.answer()
    try:
        await bot.send_message(row["creator"],
                               f"{cb.from_user.first_name} получил твой чек на "
                               f"{fmt(row['cents'])} {row['coin']}.")
    except Exception:
        pass


# ---------- web / API ----------
def check_init_data(init_data: str):
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        got_hash = pairs.pop("hash")
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got_hash):
            return None
        if time.time() - int(pairs.get("auth_date", 0)) > 86400:
            return None
        return json.loads(pairs["user"])
    except Exception:
        return None


async def api_me(request: web.Request):
    body = await request.json()
    user = check_init_data(body.get("initData", ""))
    if not user:
        return web.json_response({"error": "bad_init_data"}, status=401)
    upsert_user(user["id"], user.get("first_name", "User"))
    b = get_balances(user["id"])
    hist = db.execute("SELECT ts,coin,cents,note FROM history WHERE user_id=? "
                      "ORDER BY id DESC LIMIT 30", (user["id"],)).fetchall()
    return web.json_response({
        "name": user.get("first_name", ""),
        "coins": COINS,
        "balances": {c: b.get(c, 0) for c in COINS},
        "history": [dict(r) for r in hist],
    })


async def index(request: web.Request):
    return web.FileResponse(os.path.join(os.path.dirname(__file__), "index.html"),
                            headers={"Cache-Control": "no-store"})


async def main():
    global BOT_USERNAME
    init_db()
    BOT_USERNAME = (await bot.get_me()).username
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
        text="Isa Wallet", web_app=WebAppInfo(url=PUBLIC_URL)))

    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_post("/api/me", api_me)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
