# -*- coding: utf-8 -*-
"""Platega — вторая платёжка для СБП (Александр 01.12.2026).

Зачем: Platega откроет приём карт, когда магазин две недели принимает у них
СБП, по 3–5 платежей в день. Переводить туда всех клиентов не нужно.

Как работает:
  • Все ссылки «Оплатить СБП» (fk_pay_url) теперь ведут на наш адрес
    /pay/<заказ>/<сумма>/<подпись>. В момент НАЖАТИЯ бот решает, куда отправить
    клиента: в Platega, пока за сегодня не набралось нужное число оплат,
    иначе — в FreeKassa, как раньше.
  • Один заказ всегда ведёт в одну платёжку: повторное нажатие открывает тот
    же счёт, второй не создаётся.
  • Platega шлёт колбэк на /platega/callback; дополнительно бот раз в минуту
    сам проверяет статус неоплаченных счетов — на случай, если колбэк потерялся.
  • Оплата проводится той же выдачей, что после FreeKassa (fk_credit_paid_order).
  • Карта по-прежнему идёт через FreeKassa.

Переменные окружения (Railway): PLATEGA_MERCHANT_ID, PLATEGA_SECRET.
Команда владельца: /platega — статистика за день и настройки.
"""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import time

import aiohttp
from aiogram import F
from aiogram.filters import StateFilter
from aiogram.types import Message

from config import ADMIN_ID, bot, dp

API_HOSTS = [os.getenv("PLATEGA_API", "").rstrip("/")] if os.getenv("PLATEGA_API") else [
    "https://api.payplatform.cc"]


def _mid() -> str:
    return (os.getenv("PLATEGA_MERCHANT_ID") or "").strip()


def _secret() -> str:
    return (os.getenv("PLATEGA_SECRET") or "").strip()


def configured() -> bool:
    return bool(_mid() and _secret())


def _esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


# ── настройки ────────────────────────────────────────────────────────────
async def _get(key, default):
    from db import get_setting
    v = await get_setting(key, "")
    return v if v not in (None, "") else default


async def settings() -> dict:
    def _i(v, d):
        try:
            return int(float(v))
        except Exception:
            return d
    return {
        "enabled": (await _get("platega_enabled", "1")) == "1",
        "target": _i(await _get("platega_daily_target", "5"), 5),      # оплат в день
        "max_links": _i(await _get("platega_daily_max_links", "15"), 15),  # счетов в день
    }


# ── база ─────────────────────────────────────────────────────────────────
_DDL = """
CREATE TABLE IF NOT EXISTS pay_route (
    order_id    TEXT PRIMARY KEY,
    provider    TEXT NOT NULL,              -- 'platega' | 'fk'
    amount      NUMERIC NOT NULL,
    tx_id       TEXT,
    redirect    TEXT,
    status      TEXT NOT NULL DEFAULT 'PENDING',
    user_id     BIGINT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pay_route_day ON pay_route(provider, created_at);
CREATE TABLE IF NOT EXISTS pay_links (
    token      TEXT PRIMARY KEY,
    order_id   TEXT NOT NULL,
    amount     TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""
_ready = False


async def _pool():
    from db import get_pool
    global _ready
    p = await get_pool()
    if not _ready:
        async with p.acquire() as c:
            await c.execute(_DDL)
        _ready = True
    return p


def _day_start_utc():
    import datetime as dt
    from config import _BOT_TZ
    now = dt.datetime.now(_BOT_TZ)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)


async def today_stats() -> dict:
    p = await _pool()
    async with p.acquire() as c:
        r = await c.fetchrow(
            "SELECT COUNT(*) AS links, "
            "COUNT(*) FILTER (WHERE status='CONFIRMED') AS paid, "
            "COALESCE(SUM(amount) FILTER (WHERE status='CONFIRMED'),0) AS paid_sum "
            "FROM pay_route WHERE provider='platega' AND created_at >= $1", _day_start_utc())
    return {"links": int(r["links"]), "paid": int(r["paid"]), "paid_sum": float(r["paid_sum"])}


# ── подпись ссылки /pay ──────────────────────────────────────────────────
def _sig(order_id: str, amount_str: str) -> str:
    from config import FK_SECRET2
    key = (FK_SECRET2 or "nk-pay").encode()
    return hmac.new(key, f"{order_id}:{amount_str}".encode(), hashlib.sha256).hexdigest()[:24]


_LINKS: dict = {}   # короткий код → (order_id, "990.00")


def _token(order_id: str, amount_str: str) -> str:
    """Короткий код ссылки: 10 символов, одинаковый для того же заказа и суммы."""
    import base64
    raw = hmac.new(((os.getenv("FK_SECRET2") or "nk-pay")).encode(),
                   f"{order_id}:{amount_str}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw).decode()[:10].replace("-", "x").replace("_", "y")


async def _save_link(tok: str, order_id: str, amount_str: str) -> None:
    try:
        p = await _pool()
        async with p.acquire() as c:
            await c.execute(
                "INSERT INTO pay_links (token, order_id, amount) VALUES ($1,$2,$3) "
                "ON CONFLICT (token) DO NOTHING", tok, order_id, amount_str)
    except Exception as e:
        logging.warning(f"pay_links save {order_id}: {e}")


def router_url(amount, order_id: str) -> str:
    """Короткая ссылка «Оплатить СБП»: …/pay/AbC123xYz9. Платёжка выбирается
    в момент нажатия. Код сохраняется в базе (и в памяти — на первые секунды)."""
    from config import WEBAPP_BASE_URL
    a = f"{float(amount):.2f}"
    tok = _token(order_id, a)
    _LINKS[tok] = (order_id, a)
    try:
        asyncio.get_running_loop().create_task(_save_link(tok, order_id, a))
    except RuntimeError:
        pass
    return f"{WEBAPP_BASE_URL.rstrip('/')}/pay/{tok}"


async def _resolve_token(tok: str):
    if tok in _LINKS:
        return _LINKS[tok]
    p = await _pool()
    async with p.acquire() as c:
        r = await c.fetchrow("SELECT order_id, amount FROM pay_links WHERE token=$1", tok)
    return (r["order_id"], r["amount"]) if r else (None, None)


# ── API Platega ──────────────────────────────────────────────────────────
async def _api(method: str, path: str, body=None, timeout=20):
    headers = {"X-MerchantId": _mid(), "X-Secret": _secret(), "Content-Type": "application/json"}
    last = None
    for host in API_HOSTS:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
                async with s.request(method, host + path, headers=headers,
                                     data=json.dumps(body) if body is not None else None) as r:
                    txt = await r.text()
                    try:
                        d = json.loads(txt)
                    except Exception:
                        d = {"_raw": txt[:300]}
                    return r.status, d
        except Exception as e:
            last = e
    raise RuntimeError(f"Platega недоступна: {last}")


async def create_tx(order_id: str, amount: float, user_id: int, username: str = ""):
    from config import WEBAPP_BASE_URL
    bot_un = ""
    try:
        bot_un = (await bot.get_me()).username or ""
    except Exception:
        pass
    back = f"https://t.me/{bot_un}" if bot_un else (WEBAPP_BASE_URL or "https://t.me")
    body = {
        "paymentMethod": 2,                         # СБП (QR)
        "paymentDetails": {"amount": round(float(amount), 2), "currency": "RUB"},
        "description": f"Заказ {order_id}",
        "return": back,
        "failedUrl": back,
        "payload": order_id,                        # по нему находим заказ в колбэке
        "metadata": {
            "user_email": f"{int(user_id)}@telegram.org",
            "userId": str(int(user_id)),
            "userName": (f"@{username}" if username else str(user_id)),
        },
    }
    st, d = await _api("POST", "/transaction/process", body)
    if st != 200 or not d.get("redirect"):
        raise RuntimeError(f"HTTP {st}: {str(d)[:200]}")
    return d


async def tx_status(tx_id: str, expected=None) -> str:
    st, d = await _api("GET", f"/transaction/{tx_id}")
    if expected is not None and st == 200 and str(d.get("status")).upper() == "CONFIRMED":
        details = d.get("paymentDetails") or d
        if details.get("currency", "RUB") != "RUB" or float(details.get("amount") or 0) != float(expected):
            return "MISMATCH"
    return str(d.get("status") or "").upper() if st == 200 else ""


# ── выбор платёжки при нажатии ───────────────────────────────────────────
async def _choose_and_redirect(order_id: str, amount: float):
    """→ (url, provider)."""
    from config import fk_pay_url_direct
    from db import fk_get_order
    o = await fk_get_order(order_id)
    if not o:
        return None, None
    p = await _pool()
    async with p.acquire() as c:
        r = await c.fetchrow("SELECT * FROM pay_route WHERE order_id=$1", order_id)
    if r:
        r = dict(r)
        if order_id.startswith("gft_") and r["status"] == "MISMATCH":
            return None, "mismatch"
        if r["provider"] == "platega" and r.get("redirect") and float(r["amount"]) == float(amount) \
                and r["status"] == "PENDING" and time.time() - r["created_at"].timestamp() < 14 * 60:
            return r["redirect"], "platega"
        if r["provider"] == "fk":
            return fk_pay_url_direct(amount, order_id), "fk"
        # счёт Platega истёк — дальше решаем заново (может уйти в FreeKassa)
    cfg = await settings()
    use_pl = configured() and cfg["enabled"]
    if use_pl:
        s = await today_stats()
        use_pl = s["paid"] < cfg["target"] and s["links"] < cfg["max_links"]
    if use_pl:
        try:
            un = ""
            try:
                from db import get_user
                un = ((await get_user(int(o["user_id"]))) or {}).get("username") or ""
            except Exception:
                pass
            d = await create_tx(order_id, amount, int(o["user_id"]), un)
            async with p.acquire() as c:
                await c.execute(
                    "INSERT INTO pay_route (order_id, provider, amount, tx_id, redirect, status, user_id) "
                    "VALUES ($1,'platega',$2,$3,$4,'PENDING',$5) "
                    "ON CONFLICT (order_id) DO UPDATE SET provider='platega', amount=$2, tx_id=$3, "
                    "redirect=$4, status='PENDING', updated_at=NOW()",
                    order_id, float(amount), str(d.get("transactionId") or ""), d["redirect"],
                    int(o["user_id"]))
                await c.execute("UPDATE fk_orders SET payment_method='platega' WHERE order_id=$1",
                                order_id)
            logging.info(f"platega: {order_id} → счёт {d.get('transactionId')} на {amount}₽")
            return d["redirect"], "platega"
        except Exception as e:
            logging.error(f"platega create {order_id}: {e}")
            try:
                await bot.send_message(ADMIN_ID, f"⚠️ <b>Platega не создала счёт</b> — клиент "
                                                 f"отправлен в FreeKassa.\n🆔 <code>{_esc(order_id)}</code>\n"
                                                 f"<code>{_esc(str(e)[:200])}</code>", parse_mode="HTML")
            except Exception:
                pass
    async with p.acquire() as c:
        await c.execute(
            "INSERT INTO pay_route (order_id, provider, amount, user_id) VALUES ($1,'fk',$2,$3) "
            "ON CONFLICT (order_id) DO UPDATE SET provider='fk', amount=$2, updated_at=NOW()",
            order_id, float(amount), int(o["user_id"]))
    return fk_pay_url_direct(amount, order_id), "fk"


async def pay_redirect_handler(request):
    from aiohttp import web
    order_id, amount_str = await _resolve_token(request.match_info.get("token", ""))
    if not order_id:
        return web.Response(text="Ссылка на оплату устарела. Вернитесь в бота и откройте оплату заново.",
                            status=404, content_type="text/plain", charset="utf-8")
    return await _serve(order_id, str(amount_str))


async def _serve(order_id: str, amount_str: str):
    from aiohttp import web
    try:
        from db import fk_get_order
        o = await fk_get_order(order_id)
        if o and str(o.get("status")) == "paid":
            return web.Response(text="✅ Этот заказ уже оплачен. Вернитесь в бота.",
                                content_type="text/plain", charset="utf-8")
        # Подарки GiftAPI: принимаем оплату только по живому счёту. Просроченный
        # заказ (монетки уже вернул фоновый возврат) или отменённый — не к оплате.
        if order_id.startswith("gft_") and o and str(o.get("status") or "pending") != "pending":
            return web.Response(text="Этот счёт закрыт. Вернитесь в бота и оформите заказ заново.",
                                status=410, content_type="text/plain", charset="utf-8")
        url, prov = await _choose_and_redirect(order_id, float(amount_str))
    except Exception as e:
        logging.error(f"/pay {order_id}: {e}", exc_info=True)
        if order_id.startswith("gft_"):
            # Не уводим в FreeKassa вслепую: можно обойти удержание MISMATCH и взять оплату дважды.
            return web.Response(text="Не удалось проверить счёт. Обновите страницу через минуту.",
                                status=503, content_type="text/plain", charset="utf-8")
        from config import fk_pay_url_direct
        url, prov = fk_pay_url_direct(float(amount_str), order_id), "fk"
    if prov == "mismatch" and not url:
        return web.Response(text="Платёж на проверке. Не платите повторно, свяжитесь с поддержкой.",
                            status=409, content_type="text/plain", charset="utf-8")
    if not url:
        return web.Response(text="Заказ не найден. Вернитесь в бота и оформите оплату заново.",
                            status=404, content_type="text/plain", charset="utf-8")
    raise web.HTTPFound(url)


# ── подтверждение оплаты ─────────────────────────────────────────────────
_locks: dict = {}


async def _mismatch(pool, order_id, expected, amount=None):
    changed = await pool.fetchval(
        "UPDATE pay_route SET status='MISMATCH',updated_at=NOW() "
        "WHERE order_id=$1 AND status<>'MISMATCH' RETURNING 1", order_id)
    try:
        await pool.execute("UPDATE giftapi_orders SET payment_review_at=COALESCE(payment_review_at,NOW()) "
                           "WHERE fk_order_id=$1", order_id)
    except Exception as exc:
        logging.warning("Platega review flag %s: %s", order_id, type(exc).__name__)
    if changed:
        detail = f"Получено {amount} ₽" if amount is not None else "Сумма или валюта не совпадает"
        try:
            await bot.send_message(ADMIN_ID, f"⚠️ GiftAPI · {order_id} · проверь платёж Platega. "
                                   f"{detail}, ожидали {expected} ₽.")
        except Exception as exc:
            logging.warning("Platega mismatch alert %s: %s", order_id, type(exc).__name__)


async def _confirm(order_id: str, tx_id: str, amount: float, source: str) -> bool | None:
    """Оплата в Platega подтверждена → обычная выдача, как после FreeKassa."""
    lock = _locks.setdefault(order_id, asyncio.Lock())
    async with lock:
        from db import fk_get_order
        p = await _pool()
        if order_id.startswith("gft_"):
            expected = await p.fetchval("SELECT amount_rub FROM fk_orders WHERE order_id=$1", order_id)
            if not expected or amount != expected:
                await _mismatch(p, order_id, expected, amount)
                return False
        changed = await p.execute("UPDATE pay_route SET status='CONFIRMED', updated_at=NOW() "
                                  "WHERE order_id=$1 AND status<>'MISMATCH'", order_id)
        if order_id.startswith("gft_") and changed == "UPDATE 0":
            return False
        o = await fk_get_order(order_id)
        if not o:
            logging.warning(f"platega: заказ {order_id} не найден")
            return
        if str(o.get("status")) == "paid":
            return
        expected = float(o.get("amount_rub") or 0)
        if amount and amount + 1.0 < expected:
            try:
                await bot.send_message(
                    ADMIN_ID, f"🚨 <b>Platega: оплачено меньше суммы заказа</b>\n"
                              f"🆔 <code>{_esc(order_id)}</code>\nОжидали {expected:.0f}₽, пришло "
                              f"{amount:.0f}₽. Выдачу не делал — реши вручную.", parse_mode="HTML")
            except Exception:
                pass
            return
        from common import fk_credit_paid_order
        ok = await fk_credit_paid_order(
            order_id, {"user_id": int(o["user_id"]), "credits": int(o.get("credits") or 0),
                       "amount": o.get("amount_rub")}, source="platega")
        logging.info(f"platega: оплата {order_id} ({source}) → выдача {'ok' if ok else 'уже/ошибка'}")
        try:
            s = await today_stats()
            cfg = await settings()
            await bot.send_message(
                ADMIN_ID,
                f"🟣 <b>Оплата через Platega</b> · {expected:.0f}₽\n🆔 <code>{_esc(order_id)}</code>\n"
                f"Счёт Platega: <code>{_esc(tx_id)}</code>\n"
                f"Сегодня через Platega: <b>{s['paid']}</b> из {cfg['target']} оплат"
                + (" — цель дня выполнена, дальше ссылки ведут в FreeKassa." if s['paid'] >= cfg['target'] else ""),
                parse_mode="HTML")
        except Exception:
            pass


async def callback_handler(request):
    from aiohttp import web
    if request.headers.get("X-MerchantId", "").strip() != _mid() or \
            not hmac.compare_digest(request.headers.get("X-Secret", "").strip(), _secret()) or not configured():
        logging.warning("platega callback: неверные заголовки")
        return web.Response(text="forbidden", status=403)
    try:
        d = await request.json()
    except Exception:
        return web.Response(text="bad json", status=400)
    status = str(d.get("status") or "").upper()
    order_id = str(d.get("payload") or "")
    tx_id = str(d.get("id") or "")
    logging.info(f"platega callback: {status} tx={tx_id} order={order_id}")
    if not order_id and tx_id:
        p = await _pool()
        async with p.acquire() as c:
            order_id = await c.fetchval("SELECT order_id FROM pay_route WHERE tx_id=$1", tx_id) or ""
    if not order_id:
        return web.Response(text="ok")
    try:
        if status == "CONFIRMED":
            amount = float(d.get("amount") or 0)
            if order_id.startswith("gft_") and d.get("currency", "RUB") != "RUB":
                amount = 0
            await _confirm(order_id, tx_id, amount, "callback")
        elif status in ("CANCELED", "CHARGEBACKED", "DISPUTED", "PARTIALLY_REFUNDED"):
            p = await _pool()
            async with p.acquire() as c:
                await c.execute("UPDATE pay_route SET status=$2, updated_at=NOW() WHERE order_id=$1",
                                order_id, status)
            if status in ("CHARGEBACKED", "DISPUTED"):
                await bot.send_message(ADMIN_ID, f"🚨 <b>Platega: {status}</b> по заказу "
                                                 f"<code>{_esc(order_id)}</code>", parse_mode="HTML")
    except Exception as e:
        logging.error(f"platega callback {order_id}: {e}", exc_info=True)
        return web.Response(text="error", status=500)   # Platega повторит
    return web.Response(text="ok")


async def poll_loop():
    """Страховка: раз в минуту проверяем неоплаченные счета Platega."""
    await asyncio.sleep(60)
    while True:
        try:
            if configured():
                p = await _pool()
                async with p.acquire() as c:
                    rows = await c.fetch(
                        "SELECT order_id, tx_id, amount FROM pay_route WHERE provider='platega' "
                        "AND status='PENDING' AND tx_id IS NOT NULL AND tx_id<>'' "
                        "AND created_at > NOW() - INTERVAL '40 minutes'")
                for r in rows:
                    try:
                        st = await tx_status(r["tx_id"], r["amount"] if r["order_id"].startswith("gft_") else None)
                        if st == "CONFIRMED":
                            await _confirm(r["order_id"], r["tx_id"], float(r["amount"]), "poll")
                        elif st == "MISMATCH" and r["order_id"].startswith("gft_"):
                            await _mismatch(p, r["order_id"], r["amount"])
                        elif st in ("CANCELED", "CHARGEBACKED"):
                            async with p.acquire() as c:
                                await c.execute("UPDATE pay_route SET status=$2, updated_at=NOW() "
                                                "WHERE order_id=$1", r["order_id"], st)
                    except Exception as e:
                        logging.warning(f"platega poll {r['order_id']}: {e}")
        except Exception as e:
            logging.error(f"platega poll_loop: {e}")
        await asyncio.sleep(60)


async def pay_redirect_legacy_handler(request):
    """Ссылки старого вида /pay/<заказ>/<сумма>/<подпись> (отправлены до 01.12 17:00)."""
    from aiohttp import web
    order_id = request.match_info.get("order_id", "")
    amount_str = request.match_info.get("amount", "")
    if not hmac.compare_digest(request.match_info.get("sig", ""), _sig(order_id, amount_str)):
        return web.Response(text="Ссылка на оплату повреждена. Вернитесь в бота и откройте оплату заново.",
                            status=400, content_type="text/plain", charset="utf-8")
    return await _serve(order_id, amount_str)


async def check_order(order_id: str):
    """Для кнопок «Проверить оплату» и автосверки: если заказ ушёл в Platega —
    спрашиваем Platega. → {"status": "paid"|"new"|"failed", "amount": …} или None
    (заказ не через Platega — проверяйте FreeKassa)."""
    if not configured():
        return None
    p = await _pool()
    async with p.acquire() as c:
        r = await c.fetchrow("SELECT * FROM pay_route WHERE order_id=$1", order_id)
    if not r or r["provider"] != "platega" or not r["tx_id"]:
        return None
    if r["status"] == "MISMATCH":
        return {"status": "failed"}
    if r["status"] == "CONFIRMED":
        return {"status": "paid", "amount": float(r["amount"])}
    try:
        st = await tx_status(r["tx_id"], r["amount"] if order_id.startswith("gft_") else None)
    except Exception as e:
        logging.warning(f"platega check {order_id}: {e}")
        return {"status": "new", "amount": float(r["amount"])}
    if st == "MISMATCH" and order_id.startswith("gft_"):
        await _mismatch(p, order_id, r["amount"])
        return {"status": "failed"}
    if st == "CONFIRMED":
        lock = _locks.get(order_id)
        if not (lock and lock.locked()):          # не входим повторно в ту же выдачу
            if await _confirm(order_id, r["tx_id"], float(r["amount"]), "check") is False:
                return {"status": "failed"}
        return {"status": "paid", "amount": float(r["amount"])}
    return {"status": "new", "amount": float(r["amount"])}


def register_routes(app):
    app.router.add_get("/pay/{token}", pay_redirect_handler)
    app.router.add_get("/pay/{order_id}/{amount}/{sig}", pay_redirect_legacy_handler)
    app.router.add_post("/platega/callback", callback_handler)


# ── /platega — команда владельца ─────────────────────────────────────────
@dp.message(F.text.startswith("/platega"), StateFilter("*"))
async def cmd_platega(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    from db import set_setting
    parts = (message.text or "").split()
    if len(parts) >= 2:
        a = parts[1].lower()
        if a in ("on", "off"):
            await set_setting("platega_enabled", "1" if a == "on" else "0")
        elif a in ("target", "max") and len(parts) >= 3 and parts[2].isdigit():
            await set_setting("platega_daily_target" if a == "target" else "platega_daily_max_links",
                              parts[2])
    cfg = await settings()
    s = await today_stats()
    await message.answer(
        "🟣 <b>Platega</b>\n\n"
        f"Ключи в Railway: {'✅ заданы' if configured() else '❌ нет PLATEGA_MERCHANT_ID / PLATEGA_SECRET'}\n"
        f"Режим: {'✅ включена' if cfg['enabled'] else '⏸ выключена'}\n"
        f"Цель в день: <b>{cfg['target']}</b> оплат · максимум счетов: {cfg['max_links']}\n\n"
        f"Сегодня: счетов <b>{s['links']}</b>, оплачено <b>{s['paid']}</b> на {s['paid_sum']:.0f}₽\n"
        + ("➡️ Сейчас ссылки СБП ведут в <b>Platega</b>." if (configured() and cfg['enabled'] and
           s['paid'] < cfg['target'] and s['links'] < cfg['max_links'])
           else "➡️ Сейчас ссылки СБП ведут в <b>FreeKassa</b>.")
        + "\n\n<code>/platega on</code> · <code>/platega off</code>\n"
          "<code>/platega target 5</code> — сколько оплат в день через Platega\n"
          "<code>/platega max 15</code> — максимум счетов в день (если клиенты бросают оплату)",
        parse_mode="HTML")
