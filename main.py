import html
import logging
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import telebot
from flask import Flask, jsonify, request
from flask_cors import CORS
from telebot.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
)
from waitress import serve
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = int(os.environ["ADMIN_CHAT_ID"])
ALLOWED_ORIGIN = os.getenv("ALLOWED_ORIGIN", "*")
DATABASE_URL = os.getenv(
    "DATABASE_URL"
)  # Render'da Postgres; bo'lmasa SQLite (faqat kompyuterda sinash uchun)
LOW_STOCK = 10
TZ = ZoneInfo("Asia/Tashkent")

# Birinchi ishga tushganda bazaga yoziladigan boshlang'ich ro'yxat.
# Keyin narx va qoldiqni bot orqali o'zgartirasiz (/price, /stock, /add).
SEED = [
    ("avokado", "meva", "Avokado", 90000, "kg", "🥑", 50),
    ("olma", "meva", "Qizil olma", 12000, "kg", "🍎", 100),
    ("banan", "meva", "Banan", 18000, "kg", "🍌", 100),
    ("apelsin", "meva", "Apelsin", 20000, "kg", "🍊", 100),
    ("uzum", "meva", "Shirin uzum", 25000, "kg", "🍇", 60),
    ("anor", "meva", "Anor", 30000, "kg", "🍎", 60),
    ("limon", "meva", "Limon", 25000, "kg", "🍋", 60),
    ("qulupnay", "meva", "Qulupnay", 45000, "kg", "🍓", 30),
    ("pomidor", "sabzavot", "Pomidor", 10000, "kg", "🍅", 100),
    ("bodring", "sabzavot", "Bodring", 8000, "kg", "🥒", 100),
    ("sabzi", "sabzavot", "Sabzi", 4000, "kg", "🥕", 150),
    ("kartoshka", "sabzavot", "Kartoshka", 5000, "kg", "🥔", 200),
    ("piyoz", "sabzavot", "Piyoz", 4000, "kg", "🧅", 150),
    ("qalampir", "sabzavot", "Bolgar qalampiri", 15000, "kg", "🫑", 50),
    ("baqlajon", "sabzavot", "Baqlajon", 9000, "kg", "🍆", 50),
    ("kokat", "sabzavot", "Ko'kat bog'lami", 3000, "dona", "🌿", 80),
]
PHONE_RE = re.compile(r"^\+?[0-9\s\-()]{9,18}$")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")
app = Flask(__name__)
CORS(app, origins=ALLOWED_ORIGIN)

# ----------------------------- Baza -----------------------------
if DATABASE_URL:
    import psycopg2

    PH, ID_COL = "%s", "SERIAL PRIMARY KEY"
else:
    import sqlite3

    PH, ID_COL = "?", "INTEGER PRIMARY KEY AUTOINCREMENT"


class Cur:
    def __init__(self, c):
        self.c = c

    def x(self, q, a=()):
        self.c.execute(q.replace("?", PH), a)
        return self.c


@contextmanager
def db():
    conn = (
        psycopg2.connect(DATABASE_URL)
        if DATABASE_URL
        else sqlite3.connect(os.getenv("DB_PATH", "avocado.db"))
    )
    try:
        yield Cur(conn.cursor())
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as c:
        c.x(
            "CREATE TABLE IF NOT EXISTS products (id TEXT PRIMARY KEY, cat TEXT, name TEXT, price INTEGER, "
            "unit TEXT, emoji TEXT, stock DOUBLE PRECISION DEFAULT 0, sort INTEGER DEFAULT 0)"
        )
        c.x(
            f"CREATE TABLE IF NOT EXISTS orders (id {ID_COL}, created_at TEXT, name TEXT, phone TEXT, "
            "address TEXT, note TEXT, total INTEGER, status TEXT)"
        )
        c.x(
            "CREATE TABLE IF NOT EXISTS order_items (order_id INTEGER, product_id TEXT, "
            "qty DOUBLE PRECISION, amount INTEGER)"
        )
        for i, p in enumerate(SEED):
            c.x(
                "INSERT INTO products (id,cat,name,price,unit,emoji,stock,sort) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT (id) DO NOTHING",
                (*p, i),
            )


# --------------------------- Yordamchilar ---------------------------
def som(n):
    return f"{int(n):,}".replace(",", " ") + " so'm"


def num(q):
    return f"{float(q):.2f}".rstrip("0").rstrip(".")


def order_text(oid):
    with db() as c:
        o = c.x(
            "SELECT id,created_at,name,phone,address,note,total FROM orders WHERE id=?",
            (oid,),
        ).fetchone()
        its = c.x(
            "SELECT p.emoji,p.name,p.unit,oi.qty,oi.amount FROM order_items oi "
            "JOIN products p ON p.id=oi.product_id WHERE oi.order_id=?",
            (oid,),
        ).fetchall()
    lines = [f"{e} {html.escape(n)} — {num(q)} {u} = {som(a)}" for e, n, u, q, a in its]
    return (
        f"🛒 <b>Buyurtma #{o[0]}</b>  <i>{o[1][5:16]}</i>\n\n"
        f"👤 {html.escape(o[2])}\n📞 {html.escape(o[3])}\n📍 {html.escape(o[4])}\n"
        + (f"💬 {html.escape(o[5])}\n" if o[5] else "")
        + "\n"
        + "\n".join(lines)
        + f"\n\n💰 <b>Jami: {som(o[6])}</b>"
    )


def order_kb(oid):
    kb = InlineKeyboardMarkup()
    kb.row(
        InlineKeyboardButton("✅ Qabul qilish", callback_data=f"ok:{oid}"),
        InlineKeyboardButton("❌ Bekor qilish", callback_data=f"no:{oid}"),
    )
    return kb


def stats_text(days):
    if days:
        start = ts_start(now() - timedelta(days=days - 1))
        label = "Bugun" if days == 1 else f"Oxirgi {days} kun"
    else:
        start, label = "0000", "Hammasi"
    with db() as c:
        cnt, rev = c.x(
            "SELECT COUNT(*), COALESCE(SUM(total),0) FROM orders "
            "WHERE status='accepted' AND created_at>=?",
            (start,),
        ).fetchone()
        canc = c.x(
            "SELECT COUNT(*) FROM orders WHERE status='cancelled' AND created_at>=?",
            (start,),
        ).fetchone()[0]
        new = c.x("SELECT COUNT(*) FROM orders WHERE status='new'").fetchone()[0]
        rows = c.x(
            "SELECT p.emoji,p.name,p.unit,SUM(oi.qty),SUM(oi.amount) FROM order_items oi "
            "JOIN orders o ON o.id=oi.order_id JOIN products p ON p.id=oi.product_id "
            "WHERE o.status='accepted' AND o.created_at>=? "
            "GROUP BY p.id,p.emoji,p.name,p.unit ORDER BY 5 DESC",
            (start,),
        ).fetchall()
    t = (
        f"📊 <b>Statistika: {label}</b>\n\n💰 Daromad: <b>{som(rev)}</b>\n"
        f"✅ Qabul qilingan buyurtmalar: {cnt}\n❌ Bekor qilingan: {canc}\n⏳ Javob kutayotgan: {new}\n"
    )
    if rows:
        t += "\n<b>Sotilgan mahsulotlar:</b>\n" + "\n".join(
            f"{e} {html.escape(n)}: {num(q)} {u} ({som(a)})" for e, n, u, q, a in rows
        )
    else:
        t += "\nHali sotuv yo'q."
    return t


def stats_kb():
    kb = InlineKeyboardMarkup()
    kb.row(
        *[
            InlineKeyboardButton(t, callback_data=f"stat:{d}")
            for t, d in (("Bugun", 1), ("7 kun", 7), ("30 kun", 30), ("Hammasi", 0))
        ]
    )
    return kb


def now():
    return datetime.now(TZ)


def ts_start(d):
    return d.strftime("%Y-%m-%d 00:00:00")


# ------------------------- Telegram bot (admin) -------------------------
MENU = ReplyKeyboardMarkup(resize_keyboard=True)
MENU.row("📊 Statistika", "📦 Ombor")
MENU.row("🧾 Yangi buyurtmalar", "ℹ️ Yordam")

HELP = (
    "<b>Buyruqlar</b>\n"
    "/stock <code>id son</code>: qoldiqni belgilash\n"
    "/add <code>id son</code>: omborga qo'shish\n"
    "/price <code>id narx</code>: narxni o'zgartirish\n\n"
    "Masalan: <code>/add avokado 20</code>\n"
    "Mahsulot id'lari «📦 Ombor» ro'yxatida ko'rinadi."
)


def admin(fn):
    def wrapper(m):
        if m.chat.id != ADMIN_CHAT_ID:
            return bot.send_message(m.chat.id, "Bu bot faqat do'kon admini uchun.")
        return fn(m)

    return wrapper


@bot.message_handler(commands=["start", "help"])
@admin
def start(m):
    bot.send_message(
        m.chat.id, "🥑 <b>Avocado</b> admin paneli.\n\n" + HELP, reply_markup=MENU
    )


@bot.message_handler(func=lambda m: m.text == "ℹ️ Yordam")
@admin
def help_(m):
    bot.send_message(m.chat.id, HELP)


@bot.message_handler(func=lambda m: m.text == "📊 Statistika")
@admin
def stats(m):
    bot.send_message(m.chat.id, stats_text(1), reply_markup=stats_kb())


@bot.callback_query_handler(func=lambda c: c.data.startswith("stat:"))
def stats_cb(c):
    if c.from_user.id != ADMIN_CHAT_ID:
        return bot.answer_callback_query(c.id)
    try:
        bot.edit_message_text(
            stats_text(int(c.data[5:])),
            c.message.chat.id,
            c.message.message_id,
            reply_markup=stats_kb(),
        )
    except telebot.apihelper.ApiTelegramException:
        pass  # matn o'zgarmagan bo'lsa Telegram xato beradi
    bot.answer_callback_query(c.id)


@bot.message_handler(func=lambda m: m.text == "📦 Ombor")
@admin
def stock(m):
    with db() as c:
        rows = c.x(
            "SELECT id,emoji,name,unit,stock,price FROM products ORDER BY sort"
        ).fetchall()
    out = ["📦 <b>Ombor qoldig'i</b>\n"]
    for pid, e, n, u, s, pr in rows:
        flag = "❌ tugagan" if s <= 0 else ("⚠️ oz qoldi" if s <= LOW_STOCK else "")
        out.append(
            f"{e} {html.escape(n)}: <b>{num(s)} {u}</b> ({som(pr)}) {flag}\n<code>{pid}</code>"
        )
    bot.send_message(m.chat.id, "\n".join(out))


@bot.message_handler(commands=["stock", "add", "price"])
@admin
def change(m):
    parts = m.text.split()
    cmd = parts[0].lstrip("/").split("@")[0]
    try:
        pid, val = parts[1], float(parts[2].replace(",", "."))
        assert val >= 0
    except (IndexError, ValueError, AssertionError):
        return bot.send_message(m.chat.id, "Format: <code>/" + cmd + " id son</code>")
    q = {
        "stock": "UPDATE products SET stock=? WHERE id=?",
        "add": "UPDATE products SET stock=stock+? WHERE id=?",
        "price": "UPDATE products SET price=? WHERE id=?",
    }[cmd]
    with db() as c:
        if not c.x(q, (int(val) if cmd == "price" else val, pid)).rowcount:
            return bot.send_message(
                m.chat.id, "Bunday id topilmadi. «📦 Ombor» ro'yxatini ko'ring."
            )
        n, u, s, pr = c.x(
            "SELECT name,unit,stock,price FROM products WHERE id=?", (pid,)
        ).fetchone()
    bot.send_message(m.chat.id, f"✅ {html.escape(n)}: {num(s)} {u}, narxi {som(pr)}")


@bot.message_handler(func=lambda m: m.text == "🧾 Yangi buyurtmalar")
@admin
def pending(m):
    with db() as c:
        ids = [
            r[0]
            for r in c.x(
                "SELECT id FROM orders WHERE status='new' ORDER BY id LIMIT 10"
            ).fetchall()
        ]
    if not ids:
        return bot.send_message(m.chat.id, "Javob kutayotgan buyurtma yo'q ✅")
    for oid in ids:
        bot.send_message(m.chat.id, order_text(oid), reply_markup=order_kb(oid))


@bot.callback_query_handler(func=lambda c: c.data.startswith(("ok:", "no:")))
def decide(c):
    if c.from_user.id != ADMIN_CHAT_ID:
        return bot.answer_callback_query(c.id, "Ruxsat yo'q", show_alert=True)
    accept, oid = c.data.startswith("ok:"), int(c.data[3:])
    with db() as cur:
        changed = cur.x(
            "UPDATE orders SET status=? WHERE id=? AND status='new'",
            ("accepted" if accept else "cancelled", oid),
        ).rowcount
        if changed and not accept:  # bekor qilinsa, mahsulot omborga qaytadi
            for pid, q in cur.x(
                "SELECT product_id,qty FROM order_items WHERE order_id=?", (oid,)
            ).fetchall():
                cur.x("UPDATE products SET stock=stock+? WHERE id=?", (q, pid))
    if not changed:
        return bot.answer_callback_query(
            c.id, "Bu buyurtma allaqachon hal qilingan", show_alert=True
        )
    status = (
        "✅ <b>Qabul qilindi</b>"
        if accept
        else "❌ <b>Bekor qilindi</b> (ombor tiklandi)"
    )
    bot.edit_message_text(
        c.message.html_text + "\n\n" + status,
        c.message.chat.id,
        c.message.message_id,
        reply_markup=None,
    )
    bot.answer_callback_query(c.id, "Saqlandi")


# --------------------------- Sayt uchun API ---------------------------
@app.get("/health")
def health():
    return "ok"


@app.get("/products")
def products():
    with db() as c:
        rows = c.x(
            "SELECT id,cat,name,price,unit,emoji,stock FROM products ORDER BY sort"
        ).fetchall()
    keys = ("id", "cat", "name", "price", "unit", "emoji", "stock")
    return jsonify([dict(zip(keys, r)) for r in rows])


def bad(msg, code=400):
    return jsonify({"error": msg}), code


class OutOfStock(Exception):
    pass


@app.post("/order")
def order():
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return bad("Noto'g'ri so'rov")
    name, phone = str(d.get("name", "")).strip(), str(d.get("phone", "")).strip()
    address, note = (
        str(d.get("address", "")).strip(),
        str(d.get("note", "")).strip()[:200],
    )
    items = d.get("items")
    if not (2 <= len(name) <= 60):
        return bad("Ismni to'g'ri kiriting")
    if not PHONE_RE.match(phone):
        return bad("Telefon raqamni to'g'ri kiriting")
    if not (5 <= len(address) <= 200):
        return bad("Manzilni to'liq kiriting")
    if not isinstance(items, list) or not (1 <= len(items) <= 30):
        return bad("Savat bo'sh")

    try:
        with db() as c:
            total, rows = 0, []
            for it in items:
                if not isinstance(it, dict):
                    return bad("Mahsulot ma'lumoti noto'g'ri")
                p = c.x(
                    "SELECT id,name,price,unit FROM products WHERE id=?",
                    (str(it.get("id")),),
                ).fetchone()
                try:
                    q = float(it.get("qty"))
                except (TypeError, ValueError):
                    q = 0
                if (
                    not p
                    or not (0 < q <= 50)
                    or (p[3] == "dona" and not q.is_integer())
                ):
                    return bad("Mahsulot ma'lumoti noto'g'ri")
                # narx bazadan olinadi, saytdan kelgan narxga ishonilmaydi
                if not c.x(
                    "UPDATE products SET stock=stock-? WHERE id=? AND stock>=?",
                    (q, p[0], q),
                ).rowcount:
                    raise OutOfStock(p[1])
                amount = round(p[2] * q)
                total += amount
                rows.append((p[0], q, amount))
            oid = c.x(
                "INSERT INTO orders (created_at,name,phone,address,note,total,status) "
                "VALUES (?,?,?,?,?,?,'new') RETURNING id",
                (
                    now().strftime("%Y-%m-%d %H:%M:%S"),
                    name,
                    phone,
                    address,
                    note,
                    total,
                ),
            ).fetchone()[0]
            for pid, q, amount in rows:
                c.x(
                    "INSERT INTO order_items (order_id,product_id,qty,amount) VALUES (?,?,?,?)",
                    (oid, pid, q, amount),
                )
    except OutOfStock as e:
        return bad(f"Omborda yetarli emas: {e}", 409)
    except Exception:
        logging.exception("Buyurtmani saqlab bo'lmadi")
        return bad("Server xatosi, qayta urinib ko'ring", 500)

    try:
        bot.send_message(ADMIN_CHAT_ID, order_text(oid), reply_markup=order_kb(oid))
    except Exception:
        logging.exception("Adminga xabar yuborib bo'lmadi (buyurtma saqlandi)")
    return jsonify({"ok": True, "order": oid, "total": total})


def run_bot():
    bot.remove_webhook()
    bot.infinity_polling(skip_pending=True)


if __name__ == "__main__":
    init_db()
    threading.Thread(target=run_bot, daemon=True).start()
    serve(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
