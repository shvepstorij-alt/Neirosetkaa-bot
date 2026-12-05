# -*- coding: utf-8 -*-
"""Раздел «Обучение»: курсы по нейросетям прямо в боте (Александр 05.12.2026).

Клиент: «Главное меню → 🎓 Обучение» (или /learn)
  Все курсы → карточка курса → урок по шагам → мини-тест (викторины Telegram)
  → практика (ответ сохраняется в копилку) → итог урока → следующий урок.
  Прогресс: карта курса, серия дней подряд, копилка работ, сертификат.
  Уроки 1.0 и 1.1 бесплатные, остальные — после оплаты курса.

Оплата — те же рельсы, что у магазина и виртуальных номеров: заказ в fk_orders
с order_id «crs_…» и pack «course:<курс>:<тариф>», ссылка fk_pay_url
(Platega/FreeKassa), монетки. После оплаты common.fk_credit_paid_order
зовёт fulfill_order() — доступ открывается сам.

Владелец: «/admin → 🎓 Обучение» — сводка, проекты на проверку, воронка по
урокам, цены, выдать/забрать доступ, ученик по ID, продажи CSV, лист ожидания,
напоминание неактивным, вкл/выкл раздела.

Уроки — файлы learning/content/<курс>/*.md (формат: learning/content/FORMAT.md).
Таблицы learn_* создаются сами.
"""
import asyncio
import csv
import datetime as dt
import html
import io
import json
import logging
import re
import time

from aiogram import F
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile, CallbackQuery, CopyTextButton, FSInputFile,
    InlineKeyboardButton, InlineKeyboardMarkup, Message, PollAnswer,
)

import premium_emoji
from admin_format import SKIP as ADMIN_FORMAT_SKIP
from config import ADMIN_ID, _rand_sfx, bot, dp, fk_pay_url, is_admin
from db import deduct_coins, get_coins, get_pool, get_setting, set_setting
from keyboards import _eib, set_learn_button
from learning import certificate
from learning import lessons as L
from learning import render as R
from learning.catalog import COURSES, GOALS, TARIFFS

MSK = dt.timezone(dt.timedelta(hours=3))
H = "HTML"


# ══════════════════════════════════════════════════════════════════════════
#  База
# ══════════════════════════════════════════════════════════════════════════

_DDL = """
CREATE TABLE IF NOT EXISTS learn_access (
    user_id    BIGINT NOT NULL,
    course_id  TEXT NOT NULL,
    tariff     TEXT NOT NULL,
    source     TEXT NOT NULL,
    order_id   TEXT,
    amount_rub NUMERIC(10,2) NOT NULL DEFAULT 0,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at TIMESTAMPTZ,
    PRIMARY KEY (user_id, course_id)
);
CREATE TABLE IF NOT EXISTS learn_sales (
    id         SERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL,
    course_id  TEXT NOT NULL,
    tariff     TEXT NOT NULL,
    order_id   TEXT UNIQUE,
    amount_rub NUMERIC(10,2) NOT NULL DEFAULT 0,
    coins_rub  NUMERIC(10,2) NOT NULL DEFAULT 0,
    paid_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS learn_users (
    user_id     BIGINT PRIMARY KEY,
    goal        TEXT,
    cert_name   TEXT,
    last_day    DATE,
    streak      INTEGER NOT NULL DEFAULT 0,
    last_active TIMESTAMPTZ,
    reminded_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS learn_progress (
    user_id      BIGINT NOT NULL,
    course_id    TEXT NOT NULL,
    lesson_id    TEXT NOT NULL,
    started_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    quiz_correct INTEGER NOT NULL DEFAULT 0,
    quiz_total   INTEGER NOT NULL DEFAULT 0,
    practice_at  TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    PRIMARY KEY (user_id, course_id, lesson_id)
);
CREATE TABLE IF NOT EXISTS learn_works (
    id         SERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL,
    course_id  TEXT NOT NULL,
    lesson_id  TEXT NOT NULL,
    kind       TEXT NOT NULL,
    text       TEXT,
    file_id    TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_learn_works_user ON learn_works(user_id, course_id);
CREATE TABLE IF NOT EXISTS learn_polls (
    poll_id   TEXT PRIMARY KEY,
    user_id   BIGINT NOT NULL,
    course_id TEXT NOT NULL,
    lesson_id TEXT NOT NULL,
    q_index   INTEGER NOT NULL,
    correct   INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS learn_projects (
    id           SERIAL PRIMARY KEY,
    user_id      BIGINT NOT NULL,
    course_id    TEXT NOT NULL,
    status       TEXT NOT NULL,
    submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    reviewed_at  TIMESTAMPTZ,
    comment      TEXT
);
CREATE TABLE IF NOT EXISTS learn_certs (
    user_id   BIGINT NOT NULL,
    course_id TEXT NOT NULL,
    number    TEXT NOT NULL,
    name      TEXT NOT NULL,
    issued_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, course_id)
);
CREATE TABLE IF NOT EXISTS learn_waitlist (
    user_id   BIGINT NOT NULL,
    course_id TEXT NOT NULL,
    added_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_id, course_id)
);
"""
_ddl_ready = False


async def _conn_ctx():
    global _ddl_ready
    pool = await get_pool()
    if not _ddl_ready:
        async with pool.acquire() as c:
            await c.execute(_DDL)
        _ddl_ready = True
    return pool


async def q_all(sql, *args):
    pool = await _conn_ctx()
    async with pool.acquire() as c:
        return await c.fetch(sql, *args)


async def q_one(sql, *args):
    pool = await _conn_ctx()
    async with pool.acquire() as c:
        return await c.fetchrow(sql, *args)


async def q_val(sql, *args):
    pool = await _conn_ctx()
    async with pool.acquire() as c:
        return await c.fetchval(sql, *args)


async def q_exec(sql, *args):
    pool = await _conn_ctx()
    async with pool.acquire() as c:
        return await c.execute(sql, *args)


# ── Настройки ──

async def section_on() -> bool:
    """Раздел для клиентов. По умолчанию ВЫКЛЮЧЕН: владелец видит его
    в /admin → 🎓 Обучение, клиенты — только после «▶️ Включить раздел»."""
    return (await get_setting("learn_on", "0")) == "1"


async def price(cid: str, tariff: str) -> int:
    default = COURSES[cid]["prices"].get(tariff, 0)
    try:
        return int(float(await get_setting(f"learn_price:{cid}:{tariff}", str(default)) or default))
    except ValueError:
        return default


async def author_name() -> str:
    return await get_setting("learn_author", "Александр Клишин") or "Александр Клишин"


async def review_days() -> str:
    return await get_setting("learn_review_days", "3") or "3"


# ── Доступ и прогресс ──

async def access(uid: int, cid: str) -> str | None:
    if is_admin(uid):
        return "review"
    return await q_val("SELECT tariff FROM learn_access WHERE user_id=$1 AND course_id=$2 "
                       "AND revoked_at IS NULL", uid, cid)


async def grant(uid: int, cid: str, tariff: str, source: str, order_id: str | None = None,
                amount: float = 0) -> None:
    await q_exec(
        "INSERT INTO learn_access (user_id, course_id, tariff, source, order_id, amount_rub) "
        "VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (user_id, course_id) DO UPDATE SET "
        "tariff=EXCLUDED.tariff, source=EXCLUDED.source, order_id=EXCLUDED.order_id, "
        "amount_rub=learn_access.amount_rub + EXCLUDED.amount_rub, granted_at=NOW(), revoked_at=NULL",
        uid, cid, tariff, source, order_id, amount)


async def can_open(uid: int, cid: str, lesson: dict) -> bool:
    return bool(lesson["free"]) or await access(uid, cid) is not None


async def progress(uid: int, cid: str) -> dict:
    rows = await q_all("SELECT * FROM learn_progress WHERE user_id=$1 AND course_id=$2", uid, cid)
    return {r["lesson_id"]: r for r in rows}


async def user_row(uid: int):
    await q_exec("INSERT INTO learn_users (user_id) VALUES ($1) ON CONFLICT DO NOTHING", uid)
    return await q_one("SELECT * FROM learn_users WHERE user_id=$1", uid)


async def touch(uid: int) -> int:
    """Отметить учебный день, вернуть серию дней подряд."""
    u = await user_row(uid)
    today = dt.datetime.now(MSK).date()
    streak = u["streak"] or 0
    if u["last_day"] != today:
        streak = streak + 1 if u["last_day"] == today - dt.timedelta(days=1) else 1
    await q_exec("UPDATE learn_users SET last_day=$2, streak=$3, last_active=NOW() WHERE user_id=$1",
                 uid, today, streak)
    return streak


def done_count(lessons: list, prog: dict) -> int:
    return sum(1 for l in lessons if prog.get(l["id"]) and prog[l["id"]]["completed_at"])


def next_lesson_for(lessons: list, prog: dict) -> dict:
    for l in lessons:
        p = prog.get(l["id"])
        if not p or not p["completed_at"]:
            return l
    return lessons[-1]


# ══════════════════════════════════════════════════════════════════════════
#  Оформление
# ══════════════════════════════════════════════════════════════════════════

def bar(done: int, total: int, width: int = 16) -> str:
    filled = round(width * done / total) if total else 0
    return "▰" * filled + "▱" * (width - filled)


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return few
    return many


def rub(n: float) -> str:
    return f"{int(n):,}".replace(",", " ") + " ₽"


def b(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def esc(s) -> str:
    return html.escape(str(s or ""))


async def show(cb: CallbackQuery, text: str, markup: InlineKeyboardMarkup):
    """Экран меню: правим сообщение, если это текст, иначе шлём новое."""
    try:
        if cb.message.text is not None:
            await cb.message.edit_text(text, reply_markup=markup, parse_mode=H,
                                       disable_web_page_preview=True)
            await cb.answer()
            return
        await cb.message.delete()
    except Exception:
        pass
    await bot.send_message(cb.from_user.id, text, reply_markup=markup, parse_mode=H,
                           disable_web_page_preview=True)
    await cb.answer()


async def send(uid: int, text: str, markup=None):
    parts = L.split_message(text)
    for i, part in enumerate(parts):
        await bot.send_message(uid, part, parse_mode=H, disable_web_page_preview=True,
                               reply_markup=markup if i == len(parts) - 1 else None)


async def drop_kb(cb: CallbackQuery):
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


def ready_courses() -> list[str]:
    return [cid for cid, c in COURSES.items() if c["ready"] and L.load_course(cid)]


# ══════════════════════════════════════════════════════════════════════════
#  Клиент: все курсы и карточка курса
# ══════════════════════════════════════════════════════════════════════════

class LrnSt(StatesGroup):
    practice = State()
    cert_name = State()


async def courses_screen(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["🎓 <b>Обучение</b>",
             "<blockquote>Короткие курсы по нейросетям прямо в этом чате: объяснение "
             "по шагам, шаблоны промптов, тест и практика на ваших задачах.</blockquote>\n"
             "🆓 Первые уроки каждого курса бесплатные."]
    rows = []
    for cid, c in COURSES.items():
        if c["ready"] and L.load_course(cid):
            lessons = L.load_course(cid)
            prog = await progress(uid, cid)
            done = done_count(lessons, prog)
            state = (f"пройдено {done} из {len(lessons)}" if done
                     else f"{len(lessons)} {plural(len(lessons), 'урок', 'урока', 'уроков')}")
            if await q_val("SELECT 1 FROM learn_certs WHERE user_id=$1 AND course_id=$2", uid, cid):
                state = "пройден, есть сертификат"
            lines.append(f"{c['emoji']} <b>{c['title']}</b>\n{bar(done, len(lessons), 10)}  {state}\n"
                         f"<i>{c['short']}</i>")
            rows.append([b(f"{c['emoji']} {c['title']}", f"lrn:c:{cid}")])
        else:
            lines.append(f"{c['emoji']} <b>{c['title']}</b>  ·  ⏳ скоро\n<i>{c['short']}</i>")
            rows.append([b(f"{c['emoji']} {c['title']} · скоро", f"lrn:c:{cid}")])
    rows.append([_eib("Главное меню", "back_main")])
    return "\n\n".join(lines), kb(rows)


@dp.callback_query(F.data == "menu_learn")
async def lrn_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    if not await section_on() and not is_admin(cb.from_user.id):
        await cb.answer("Раздел скоро откроется", show_alert=True)
        return
    await show(cb, *await courses_screen(cb.from_user.id))


@dp.message(F.text.regexp(r"^/learn(@\w+)?$"), StateFilter("*"))
async def lrn_cmd(message: Message, state: FSMContext):
    await state.clear()
    if not await section_on() and not is_admin(message.from_user.id):
        return  # раздел скрыт: для клиента команды как будто нет
    text, markup = await courses_screen(message.from_user.id)
    await message.answer(text, reply_markup=markup, parse_mode=H)


async def course_card(uid: int, cid: str) -> tuple[str, InlineKeyboardMarkup]:
    c = COURSES[cid]
    if not c["ready"] or not L.load_course(cid):
        waiting = await q_val("SELECT 1 FROM learn_waitlist WHERE user_id=$1 AND course_id=$2", uid, cid)
        text = (f"{c['emoji']} <b>{c['title']}</b>\n\n<blockquote>{c['about']}</blockquote>\n\n"
                "⏳ Курс готовится. " + ("🔔 Вы в листе ожидания: напишу, как только он выйдет."
                                         if waiting else "Нажмите кнопку, и я напишу, когда он выйдет."))
        rows = [] if waiting else [[b("🔔 Сообщить о запуске", f"lrn:wait:{cid}")]]
        rows.append([b("⬅️ Все курсы", "menu_learn")])
        return text, kb(rows)

    lessons = L.load_course(cid)
    prog = await progress(uid, cid)
    done = done_count(lessons, prog)
    nxt = next_lesson_for(lessons, prog)
    tariff = await access(uid, cid)
    u = await user_row(uid)

    text = f"{c['emoji']} <b>{c['title']}</b>\n\n<blockquote>{c['about']}</blockquote>\n\n"
    text += f"📊 <b>Прогресс:</b> {done} из {len(lessons)}\n{bar(done, len(lessons))}"
    works = await q_val("SELECT COUNT(*) FROM learn_works WHERE user_id=$1 AND course_id=$2", uid, cid)
    if works:
        text += f"\n🗂 <b>В копилке:</b> {works} {plural(works, 'работа', 'работы', 'работ')}"
    if (u["streak"] or 0) > 1 and u["last_day"] and \
            u["last_day"] >= dt.datetime.now(MSK).date() - dt.timedelta(days=1):
        text += f"\n🔥 <b>Серия:</b> {u['streak']} {plural(u['streak'], 'день', 'дня', 'дней')} подряд"
    if u["goal"] in GOALS:
        text += f"\n🎯 <b>Цель:</b> {GOALS[u['goal']].lower()}"

    rows = []
    label = "▶️ Начать" if done == 0 else "▶️ Продолжить"
    if tariff:
        text += f"\n💎 <b>Тариф:</b> {TARIFFS[tariff]['name'].lower()}"
        if done < len(lessons):
            rows.append([b(f"{label}: урок {nxt['id']}", f"lrn:o:{cid}:{nxt['id']}")])
        else:
            rows.append([b("📖 Открыть любой урок", f"lrn:pick:{cid}")])
        rows.append([b("🗺 Карта курса", f"lrn:map:{cid}"), b("🗂 Копилка", f"lrn:works:{cid}")])
        if await q_val("SELECT 1 FROM learn_certs WHERE user_id=$1 AND course_id=$2", uid, cid):
            rows.append([b("🏅 Сертификат", f"lrn:cert:{cid}")])
        if tariff == "self" and not is_admin(uid):
            up = await price(cid, "review") - await price(cid, "self")
            if up > 0:
                rows.append([b(f"⭐ Добавить проверку проекта · {rub(up)}", f"lrn:pay:{cid}:up")])
    else:
        free_ids = [l["id"] for l in lessons if l["free"]]
        start = next((l for l in lessons if l["free"] and not (prog.get(l["id"]) and
                                                               prog[l["id"]]["completed_at"])), nxt)
        free_txt = (f"Урок {free_ids[0]} бесплатный" if len(free_ids) == 1
                    else f"Уроки {' и '.join(free_ids)} бесплатные")
        text += (f"\n\n🆓 {free_txt}.\n"
                 f"💳 Полный курс — от <b>{rub(await price(cid, 'self'))}</b>.")
        if any(l["free"] and not (prog.get(l["id"]) and prog[l["id"]]["completed_at"]) for l in lessons):
            rows.append([b(f"🆓 {label} бесплатно: урок {start['id']}", f"lrn:o:{cid}:{start['id']}")])
        rows.append([b("💳 Открыть весь курс", f"lrn:buy:{cid}")])
        rows.append([b("🗺 Программа курса", f"lrn:map:{cid}")])
    rows.append([b("🎯 Моя цель", "lrn:goal"), b("⬅️ Все курсы", "menu_learn")])
    return text, kb(rows)


@dp.callback_query(F.data.startswith("lrn:c:"))
async def lrn_course(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    cid = cb.data.split(":")[2]
    if cid not in COURSES:
        await cb.answer()
        return
    text, markup = await course_card(cb.from_user.id, cid)
    cover = L.cover_path(cid)
    if cover and len(text) <= 1024:
        try:
            await cb.message.delete()
        except Exception:
            pass
        await bot.send_photo(cb.from_user.id, FSInputFile(cover), caption=text,
                             reply_markup=markup, parse_mode=H)
        await cb.answer()
        return
    await show(cb, text, markup)


@dp.callback_query(F.data.startswith("lrn:wait:"))
async def lrn_wait(cb: CallbackQuery):
    cid = cb.data.split(":")[2]
    await q_exec("INSERT INTO learn_waitlist (user_id, course_id) VALUES ($1,$2) ON CONFLICT DO NOTHING",
                 cb.from_user.id, cid)
    await cb.answer("Готово, напишу, когда курс выйдет", show_alert=True)
    await show(cb, *await course_card(cb.from_user.id, cid))


# ══════════════════════════════════════════════════════════════════════════
#  Клиент: покупка
# ══════════════════════════════════════════════════════════════════════════

@dp.callback_query(F.data.startswith("lrn:buy:"))
async def lrn_buy(cb: CallbackQuery):
    cid = cb.data.split(":")[2]
    c = COURSES.get(cid)
    if not c or not c["ready"]:
        await cb.answer()
        return
    if (await get_setting(f"learn_sale:{cid}", "1")) == "0":
        await cb.answer("Продажа курса на паузе, загляните чуть позже", show_alert=True)
        return
    ps, pr = await price(cid, "self"), await price(cid, "review")
    text = (f"💳 <b>{c['title']}</b>  ·  выберите тариф\n\n"
            f"📘 <b>{TARIFFS['self']['name']}</b> — <b>{rub(ps)}</b>\n<blockquote>{TARIFFS['self']['short']}</blockquote>\n\n"
            f"⭐ <b>{TARIFFS['review']['name']}</b> — <b>{rub(pr)}</b>\n<blockquote>{TARIFFS['review']['short']}</blockquote>\n\n"
            "<i>Доступ остаётся у вас, пока работает бот. Прогресс бесплатных уроков сохранится. "
            "Оплачивая, вы принимаете публичную оферту (/publicoffer).</i>")
    await show(cb, text, kb([
        [b(f"📘 {TARIFFS['self']['name']} · {rub(ps)}", f"lrn:pay:{cid}:self")],
        [b(f"⭐ {TARIFFS['review']['name']} · {rub(pr)}", f"lrn:pay:{cid}:review")],
        [b("⬅️ Назад", f"lrn:c:{cid}")],
    ]))


async def _order_price(uid: int, cid: str, tariff: str) -> tuple[int, str]:
    """Цена и тариф, который выдадим. «up» — доплата за проверку проекта."""
    if tariff == "up":
        return max(0, await price(cid, "review") - await price(cid, "self")), "review"
    return await price(cid, tariff), tariff


@dp.callback_query(F.data.startswith("lrn:pay:"))
async def lrn_pay(cb: CallbackQuery):
    _, _, cid, tariff = cb.data.split(":")
    uid = cb.from_user.id
    if cid not in COURSES or tariff not in ("self", "review", "up"):
        await cb.answer()
        return
    have = await access(uid, cid)
    if have == "review" or (have == "self" and tariff == "self"):
        await cb.answer("Этот курс у вас уже открыт", show_alert=True)
        return
    if tariff == "up" and have != "self":
        tariff = "review"
    amount, grant_tariff = await _order_price(uid, cid, tariff)
    if amount <= 0:
        await cb.answer("Цена не задана, напишите Александру", show_alert=True)
        return

    order_id = f"crs_{uid}_{int(time.time())}{_rand_sfx()}"
    pack = f"course:{cid}:{grant_tariff}"
    pool = await _conn_ctx()
    async with pool.acquire() as c:
        await c.execute("INSERT INTO fk_orders (order_id, user_id, credits, amount_rub, pack) "
                        "VALUES ($1,$2,0,$3,$4) ON CONFLICT (order_id) DO NOTHING",
                        order_id, uid, amount, pack)
        num = await c.fetchval("SELECT num FROM fk_orders WHERE order_id=$1", order_id)
    coins = int(await get_coins(uid) or 0)
    title = COURSES[cid]["title"]
    what = "Доплата за проверку проекта" if tariff == "up" else TARIFFS[grant_tariff]["name"]
    text = (f"🏦 <b>Оплата курса</b>\n\n{COURSES[cid]['emoji']} <b>{title}</b>\n{what}\n"
            f"💵 Сумма: <b>{rub(amount)}</b>\n🧾 Заказ: <code>#{num or order_id}</code>\n\n"
            "После оплаты уроки откроются сами, обычно за минуту.")
    rows = []
    if coins >= amount:
        rows.append([b(f"🪙 Оплатить монетками · {rub(amount)}", f"lrn:pc:{order_id}")])
    elif coins >= 1:
        rows.append([b(f"🪙 {rub(coins)} монетками + СБП {rub(amount - coins)}", f"lrn:pm:{order_id}")])
    rows.append([InlineKeyboardButton(text=f"💳 Оплатить через СБП · {rub(amount)}",
                                      url=fk_pay_url(amount, order_id))])
    rows.append([b("⬅️ Назад", f"lrn:buy:{cid}" if tariff != "up" else f"lrn:c:{cid}")])
    await show(cb, text, kb(rows))


async def _pending_order(order_id: str, uid: int):
    return await q_one("SELECT * FROM fk_orders WHERE order_id=$1 AND user_id=$2 "
                       "AND COALESCE(status,'pending')='pending'", order_id, uid)


@dp.callback_query(F.data.startswith("lrn:pc:"))
async def lrn_pay_coins(cb: CallbackQuery):
    """Целиком монетками: списываем и сразу открываем курс."""
    order_id = cb.data.split(":", 2)[2]
    uid = cb.from_user.id
    o = await _pending_order(order_id, uid)
    if not o:
        await cb.answer("Заказ уже оплачен или устарел", show_alert=True)
        return
    amount = int(o["amount_rub"])
    pool = await _conn_ctx()
    async with pool.acquire() as c:
        async with c.transaction():
            if not await deduct_coins(uid, amount, reason=f"оплата курса {order_id}", conn=c):
                await cb.answer("Монеток не хватает", show_alert=True)
                return
            await c.execute("UPDATE fk_orders SET status='paid', paid_at=NOW(), coins_spent=$2, "
                            "amount_rub=0 WHERE order_id=$1", order_id, amount)
    await drop_kb(cb)
    await cb.answer()
    await fulfill_order(order_id, uid, method="монетки", coins=amount)


@dp.callback_query(F.data.startswith("lrn:pm:"))
async def lrn_pay_mix(cb: CallbackQuery):
    """Часть монетками, остаток через СБП. Если доплату не внесут за сутки,
    coins_refund_loop вернёт монетки сам (по fk_orders.coins_spent)."""
    order_id = cb.data.split(":", 2)[2]
    uid = cb.from_user.id
    o = await _pending_order(order_id, uid)
    if not o or int(o["coins_spent"] or 0) > 0:
        await cb.answer("Заказ уже оплачен или монетки уже применены", show_alert=True)
        return
    amount = int(o["amount_rub"])
    coins = min(int(await get_coins(uid) or 0), amount - 1)
    if coins < 1:
        await cb.answer("Монеток нет", show_alert=True)
        return
    rest = amount - coins
    pool = await _conn_ctx()
    async with pool.acquire() as c:
        async with c.transaction():
            if not await deduct_coins(uid, coins, reason=f"оплата курса {order_id}", conn=c):
                await cb.answer("Монеток не хватает", show_alert=True)
                return
            await c.execute("UPDATE fk_orders SET coins_spent=$2, amount_rub=$3 WHERE order_id=$1",
                            order_id, coins, rest)
    await show(cb, f"🪙 Списано монетками: <b>{rub(coins)}</b>\n💳 Осталось оплатить: <b>{rub(rest)}</b>\n\n"
                   "Если не оплатить остаток за сутки, монетки вернутся на баланс.",
               kb([[InlineKeyboardButton(text=f"💳 Оплатить через СБП · {rub(rest)}",
                                         url=fk_pay_url(rest, order_id))]]))


async def fulfill_order(order_id: str, user_id: int = 0, method: str = "СБП", coins: int = 0) -> bool:
    """Открыть курс по оплаченному заказу. Зовётся из common.fk_credit_paid_order
    (вебхук FreeKassa/Platega) и после оплаты монетками. Повторный вызов безопасен."""
    o = await q_one("SELECT * FROM fk_orders WHERE order_id=$1", order_id)
    if not o or not (o["pack"] or "").startswith("course:"):
        return False
    _, cid, tariff = o["pack"].split(":")
    uid = int(o["user_id"] or user_id)
    paid = float(o["amount_rub"] or 0)
    coins = coins or int(o["coins_spent"] or 0)
    ins = await q_exec(
        "INSERT INTO learn_sales (user_id, course_id, tariff, order_id, amount_rub, coins_rub) "
        "VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (order_id) DO NOTHING",
        uid, cid, tariff, order_id, paid, coins)
    if ins.split()[-1] == "0":
        return True  # уже выдано
    await grant(uid, cid, tariff, "paid", order_id, paid + coins)
    c = COURSES.get(cid, {"title": cid, "emoji": "🎓"})
    lessons = L.load_course(cid)
    nxt = next_lesson_for(lessons, await progress(uid, cid)) if lessons else None
    rows = [[b(f"▶️ Урок {nxt['id']}: {nxt['title']}"[:60], f"lrn:o:{cid}:{nxt['id']}")]] if nxt else []
    rows.append([b("📘 К курсу", f"lrn:c:{cid}")])
    try:
        await bot.send_message(
            uid, f"✅ <b>Оплата прошла, курс открыт</b>\n\n{c['emoji']} {c['title']} · "
                 f"{TARIFFS[tariff]['name'].lower()}\n\nВсе уроки доступны, прогресс сохранён. "
                 "Учиться можно в любое время: «Главное меню → Обучение» или /learn.",
            reply_markup=kb(rows), parse_mode=H)
    except Exception as e:
        logging.warning(f"learn fulfill notify {uid}: {e}")
    try:
        pay = f"🪙 {rub(coins)}" if coins else ""
        if paid:
            pay += (" + " if pay else "") + f"💳 {method} {rub(paid)}"
        await bot.send_message(
            ADMIN_ID, f"🎓 <b>Куплен курс</b>\n\n👤 <code>{uid}</code>\n📘 {esc(c['title'])} · "
                      f"{TARIFFS[tariff]['name']}\n💵 {pay}\n🆔 <code>{order_id}</code>",
            parse_mode=H)
    except Exception:
        pass
    return True


# ══════════════════════════════════════════════════════════════════════════
#  Клиент: карта курса, цель, копилка
# ══════════════════════════════════════════════════════════════════════════

async def map_screen(uid: int, cid: str) -> tuple[str, InlineKeyboardMarkup]:
    lessons = L.load_course(cid)
    prog = await progress(uid, cid)
    nxt = next_lesson_for(lessons, prog)
    has = await access(uid, cid)
    dn = done_count(lessons, prog)
    lines, module = [f"🗺 <b>Карта курса «{COURSES[cid]['title']}»</b>\n📊 {dn} из {len(lessons)}  "
                     f"{bar(dn, len(lessons), 12)}\n<i>✅ пройден · ▶️ вы здесь · ▫️ открыт · 🔒 после оплаты</i>"], None
    for l in lessons:
        if l["module"] != module:
            module = l["module"]
            lines.append(f"\n🧩 <b>{esc(module)}</b>")
        p = prog.get(l["id"])
        if p and p["completed_at"]:
            mark = "✅"
            extra = f" · тест {p['quiz_correct']}/{p['quiz_total']}" if p["quiz_total"] else ""
            extra += "" if p["practice_at"] else " · без практики"
        elif not (l["free"] or has):
            mark, extra = "🔒", ""
        elif l["id"] == nxt["id"]:
            mark, extra = "▶️", " · вы здесь"
        else:
            mark, extra = "▫️", ""
        if l["free"] and not (p and p["completed_at"]):
            extra += " · бесплатно"
        lines.append(f"{mark} {l['id']} {esc(l['title'])}{extra}")
    rows = []
    if nxt["free"] or has:
        rows.append([b(f"▶️ Урок {nxt['id']}", f"lrn:o:{cid}:{nxt['id']}"),
                     b("🔢 Выбрать урок", f"lrn:pick:{cid}")])
    if not has:
        rows.append([b("💳 Открыть весь курс", f"lrn:buy:{cid}")])
    rows.append([b("⬅️ К курсу", f"lrn:c:{cid}")])
    return "\n".join(lines), kb(rows)


@dp.callback_query(F.data.startswith("lrn:map:"))
async def lrn_map(cb: CallbackQuery):
    await show(cb, *await map_screen(cb.from_user.id, cb.data.split(":")[2]))


@dp.message(F.text.regexp(r"^/put(@\w+)?$"), StateFilter("*"))
async def lrn_map_cmd(message: Message, state: FSMContext):
    await state.clear()
    for cid in ready_courses():
        text, markup = await map_screen(message.from_user.id, cid)
        await message.answer(text, reply_markup=markup, parse_mode=H)


@dp.callback_query(F.data.startswith("lrn:pick:"))
async def lrn_pick(cb: CallbackQuery):
    cid = cb.data.split(":")[2]
    uid = cb.from_user.id
    has = await access(uid, cid)
    ids = [l["id"] for l in L.load_course(cid) if l["free"] or has]
    rows = [[b(i, f"lrn:o:{cid}:{i}") for i in ids[k:k + 4]] for k in range(0, len(ids), 4)]
    rows.append([b("⬅️ Карта курса", f"lrn:map:{cid}")])
    await show(cb, "Какой урок открыть?", kb(rows))


GOAL_ICONS = {"work": "💼", "study": "📚", "business": "🏪", "creative": "🎨", "curious": "🧠"}


def goals_kb(suffix: str = "", current: str | None = None) -> InlineKeyboardMarkup:
    rows = [[b(("✅ " if key == current else f"{GOAL_ICONS.get(key, '▫️')} ") + label, f"lrn:g:{key}{suffix}")]
            for key, label in GOALS.items()]
    if not suffix:
        rows.append([b("⬅️ Все курсы", "menu_learn")])
    return kb(rows)


@dp.callback_query(F.data == "lrn:goal")
async def lrn_goal(cb: CallbackQuery):
    u = await user_row(cb.from_user.id)
    cur = u["goal"] if u["goal"] in GOALS else None
    now = (f"\n\nСейчас: <b>{GOAL_ICONS.get(cur, '')} {GOALS[cur].lower()}</b>. Можно поменять в любой момент."
           if cur else "")
    await show(cb, "🎯 <b>Для чего вам нейросети?</b>\n\n<blockquote>От ответа зависит, какую цель вы "
                   "увидите в начале каждого урока.</blockquote>" + now, goals_kb(current=cur))


@dp.callback_query(F.data.startswith("lrn:g:"))
async def lrn_goal_set(cb: CallbackQuery):
    parts = cb.data.split(":")
    goal = parts[2]
    if goal not in GOALS:
        await cb.answer()
        return
    uid = cb.from_user.id
    await q_exec("INSERT INTO learn_users (user_id, goal) VALUES ($1,$2) "
                 "ON CONFLICT (user_id) DO UPDATE SET goal=EXCLUDED.goal", uid, goal)
    saved = await q_val("SELECT goal FROM learn_users WHERE user_id=$1", uid)
    if saved != goal:  # запись не легла — говорим честно, а не делаем вид
        logging.error(f"learn goal not saved uid={uid} goal={goal} saved={saved}")
        await cb.answer("Не получилось сохранить цель, попробуйте ещё раз", show_alert=True)
        return
    await cb.answer(f"Цель сохранена: {GOALS[goal].lower()}")
    done_text = (f"🎯 <b>Цель сохранена:</b> {GOAL_ICONS.get(goal, '')} {GOALS[goal].lower()}\n"
                 "<i>В начале каждого урока покажу, что он даст именно вам. "
                 "Поменять: карточка курса → «🎯 Моя цель».</i>")
    if len(parts) == 5:  # цель спросили перед уроком — открываем его
        await show(cb, done_text, None)
        await open_lesson(uid, parts[3], parts[4])
    else:
        await show(cb, done_text, kb([[b("⬅️ Все курсы", "menu_learn")]]))


async def works_screen(uid: int, cid: str) -> tuple[str, InlineKeyboardMarkup]:
    works = await q_all("SELECT * FROM learn_works WHERE user_id=$1 AND course_id=$2 ORDER BY id", uid, cid)
    back = [b("⬅️ К курсу", f"lrn:c:{cid}")]
    if not works:
        return ("🗂 <b>Копилка пока пустая</b>\n\n<blockquote>Практика из каждого урока попадает сюда: "
                "ваши промпты, тексты, картинки и файлы. К концу курса здесь соберётся ваш "
                "личный набор.</blockquote>"), kb([back])
    titles = {l["id"]: l["title"] for l in L.load_course(cid)}
    lines = [f"🗂 <b>Копилка: {len(works)} {plural(len(works), 'работа', 'работы', 'работ')}</b>\n"]
    for w in works[-30:]:
        prev = (w["text"] or {"photo": "картинка", "document": "файл", "video": "видео", "video_note": "кружок"}.get(w["kind"], "")).replace("\n", " ")
        prev = prev[:50] + ("…" if len(prev) > 50 else "")
        lines.append(f"<b>{w['lesson_id']}</b> {esc(titles.get(w['lesson_id'], ''))}: {esc(prev)}")
    lines.append("\nНажмите номер урока, чтобы открыть работу целиком.")
    btns = [b(w["lesson_id"], f"lrn:w:{w['id']}") for w in works[-30:]]
    rows = [btns[k:k + 5] for k in range(0, len(btns), 5)] + [back]
    return "\n".join(lines), kb(rows)


@dp.callback_query(F.data.startswith("lrn:works:"))
async def lrn_works(cb: CallbackQuery):
    await show(cb, *await works_screen(cb.from_user.id, cb.data.split(":")[2]))


@dp.message(F.text.regexp(r"^/moi_raboty(@\w+)?$"), StateFilter("*"))
async def lrn_works_cmd(message: Message, state: FSMContext):
    await state.clear()
    for cid in ready_courses():
        text, markup = await works_screen(message.from_user.id, cid)
        await message.answer(text, reply_markup=markup, parse_mode=H)


@dp.callback_query(F.data.startswith("lrn:w:"))
async def lrn_work_open(cb: CallbackQuery):
    w = await q_one("SELECT * FROM learn_works WHERE id=$1", int(cb.data.split(":")[2]))
    await cb.answer()
    if not w or (w["user_id"] != cb.from_user.id and not is_admin(cb.from_user.id)):
        return
    await send_work(cb.from_user.id, w)


async def send_work(chat_id: int, w):
    cap = esc((w["text"] or "")[:1000]) or None
    if w["kind"] == "photo":
        await bot.send_photo(chat_id, w["file_id"], caption=cap, parse_mode=H)
    elif w["kind"] == "video":
        await bot.send_video(chat_id, w["file_id"], caption=cap, parse_mode=H)
    elif w["kind"] == "video_note":
        await bot.send_video_note(chat_id, w["file_id"])
    elif w["kind"] == "document":
        await bot.send_document(chat_id, w["file_id"], caption=cap, parse_mode=H)
    else:
        for part in L.split_message(esc(w["text"] or ""), 4000):
            await bot.send_message(chat_id, part, parse_mode=H)


# ══════════════════════════════════════════════════════════════════════════
#  Клиент: урок
# ══════════════════════════════════════════════════════════════════════════

def flow_steps(lesson: dict) -> list[str]:
    return [n for n in L.FLOW if lesson["sections"].get(n)]


def is_final(cid: str, lid: str) -> bool:
    lessons = L.load_course(cid)
    return bool(lessons) and lessons[-1]["id"] == lid


async def _lesson_or_deny(cb: CallbackQuery, cid: str, lid: str):
    lesson = L.get_lesson(cid, lid) if cid in COURSES else None
    if not lesson or not await can_open(cb.from_user.id, cid, lesson):
        await cb.answer("Урок откроется после оплаты курса", show_alert=True)
        return None
    return lesson


async def open_lesson(uid: int, cid: str, lid: str):
    lesson = L.get_lesson(cid, lid)
    if not lesson:
        return
    if not await can_open(uid, cid, lesson):
        await bot.send_message(
            uid, f"🔒 Урок {lid} «{esc(lesson['title'])}» входит в полный курс.",
            reply_markup=kb([[b("💳 Открыть весь курс", f"lrn:buy:{cid}")],
                             [b("🗺 Программа курса", f"lrn:map:{cid}")]]), parse_mode=H)
        return
    u = await user_row(uid)
    if u["goal"] not in GOALS:
        await bot.send_message(
            uid, "👋 Перед первым уроком один вопрос:\n\n🎯 <b>Для чего вам нейросети?</b>\n"
                 "<blockquote>От ответа зависит, какую цель вы увидите в начале каждого урока. "
                 "Спрошу один раз, поменять можно в любой момент.</blockquote>",
            reply_markup=goals_kb(f":{cid}:{lid}"), parse_mode=H)
        return

    await q_exec("INSERT INTO learn_progress (user_id, course_id, lesson_id) VALUES ($1,$2,$3) "
                 "ON CONFLICT DO NOTHING", uid, cid, lid)
    streak = await touch(uid)
    lessons = L.load_course(cid)
    idx = next(i for i, l in enumerate(lessons) if l["id"] == lid)
    cap = (f"📖 <b>Урок {lid}. {esc(lesson['title'])}</b>\n"
           f"🧩 {esc(lesson['module'])}\n"
           f"⏱ {lesson['minutes']} {plural(lesson['minutes'], 'минута', 'минуты', 'минут')}"
           f"  ·  📊 {idx + 1} из {len(lessons)}\n{bar(idx, len(lessons))}")
    if streak > 1:
        cap += f"\n🔥 Серия: {streak} {plural(streak, 'день', 'дня', 'дней')} подряд"
    cover = L.cover_path(cid, lid)
    if cover:
        await bot.send_photo(uid, FSInputFile(cover), caption=cap, parse_mode=H)
    else:
        await bot.send_message(uid, cap, parse_mode=H)

    text = ""
    goal_text = lesson["goals"].get(u["goal"], "")
    if goal_text:
        text += (f"{GOAL_ICONS.get(u['goal'], '🎯')} <b>Что это даст вам</b>  ·  "
                 f"<i>{GOALS[u['goal']].lower()}</i>\n<blockquote>{R.inline(goal_text)}</blockquote>\n\n")
    text += R.section("Цель урока", lesson["sections"]["Цель урока"])
    steps = flow_steps(lesson)
    if steps:
        text += f"\n\n<i>Впереди: {len(steps)} {plural(len(steps), 'шаг', 'шага', 'шагов')}, тест и практика.</i>"
    first = (b("▶️ Начать урок", f"lrn:s:{cid}:{lid}:0") if steps
             else b("📝 К мини-тесту", f"lrn:q:{cid}:{lid}"))
    await send(uid, text, kb([[first]]))


@dp.callback_query(F.data.startswith("lrn:o:"))
async def lrn_open(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    _, _, cid, lid = cb.data.split(":")
    await cb.answer()
    if cid in COURSES:
        await open_lesson(cb.from_user.id, cid, lid)


@dp.callback_query(F.data.startswith("lrn:s:"))
async def lrn_step(cb: CallbackQuery):
    _, _, cid, lid, n = cb.data.split(":")
    lesson = await _lesson_or_deny(cb, cid, lid)
    if not lesson:
        return
    steps = flow_steps(lesson)
    n = int(n)
    if n >= len(steps):
        await cb.answer()
        return
    await drop_kb(cb)
    await cb.answer()
    name = steps[n]
    text = R.section(name, lesson["sections"][name], f"шаг {n + 1} из {len(steps)}")
    rows = []
    if name == "Шаблон":
        for i, tpl in enumerate(lesson["templates"], 1):
            if len(tpl) <= 256:
                label = "📋 Скопировать шаблон" + (f" {i}" if len(lesson["templates"]) > 1 else "")
                rows.append([InlineKeyboardButton(text=label, copy_text=CopyTextButton(text=tpl))])
    if n + 1 < len(steps):
        nxt_name = steps[n + 1]
        rows.append([b(f"{R.ICONS.get(nxt_name, '▶️')} Дальше: {nxt_name.lower()}", f"lrn:s:{cid}:{lid}:{n + 1}")])
    else:
        rows.append([b("📝 К мини-тесту", f"lrn:q:{cid}:{lid}")])
    await send(cb.from_user.id, text, kb(rows))


# ── Мини-тест ──

async def send_question(uid: int, cid: str, lesson: dict, i: int):
    q = lesson["quiz"][i]
    m = await bot.send_poll(uid, question=f"{i + 1}/{len(lesson['quiz'])}. {q['question']}"[:300],
                            options=q["options"], type="quiz", correct_option_id=q["correct"],
                            explanation=(q["explanation"] or None) and q["explanation"][:200],
                            is_anonymous=False)
    await q_exec("INSERT INTO learn_polls (poll_id, user_id, course_id, lesson_id, q_index, correct) "
                 "VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (poll_id) DO NOTHING",
                 m.poll.id, uid, cid, lesson["id"], i, q["correct"])


@dp.callback_query(F.data.startswith("lrn:q:"))
async def lrn_quiz(cb: CallbackQuery, state: FSMContext):
    _, _, cid, lid = cb.data.split(":")
    lesson = await _lesson_or_deny(cb, cid, lid)
    if not lesson:
        return
    await drop_kb(cb)
    await cb.answer()
    uid = cb.from_user.id
    if not lesson["quiz"]:
        await show_practice(uid, cid, lesson, state)
        return
    await q_exec("INSERT INTO learn_progress (user_id, course_id, lesson_id) VALUES ($1,$2,$3) "
                 "ON CONFLICT DO NOTHING", uid, cid, lid)
    await q_exec("UPDATE learn_progress SET quiz_correct=0, quiz_total=$4 "
                 "WHERE user_id=$1 AND course_id=$2 AND lesson_id=$3", uid, cid, lid, len(lesson["quiz"]))
    n = len(lesson["quiz"])
    await bot.send_message(uid, f"📝 <b>Мини-тест</b>  ·  <i>{n} {plural(n, 'вопрос', 'вопроса', 'вопросов')}</i>\n\n"
                                "<blockquote>Выберите ответ, и бот сразу покажет, верно ли. "
                                "Под вопросом будет 💡 пояснение.</blockquote>", parse_mode=H)
    await send_question(uid, cid, lesson, 0)


@dp.poll_answer()
async def lrn_poll_answer(answer: PollAnswer):
    row = await q_one("DELETE FROM learn_polls WHERE poll_id=$1 RETURNING *", answer.poll_id)
    if not row or not answer.user:
        return
    uid, cid, lid = row["user_id"], row["course_id"], row["lesson_id"]
    if answer.option_ids and answer.option_ids[0] == row["correct"]:
        await q_exec("UPDATE learn_progress SET quiz_correct=quiz_correct+1 "
                     "WHERE user_id=$1 AND course_id=$2 AND lesson_id=$3", uid, cid, lid)
    lesson = L.get_lesson(cid, lid)
    if not lesson:
        return
    nxt = row["q_index"] + 1
    if nxt < len(lesson["quiz"]):
        await send_question(uid, cid, lesson, nxt)
        return
    p = await q_one("SELECT quiz_correct, quiz_total FROM learn_progress "
                    "WHERE user_id=$1 AND course_id=$2 AND lesson_id=$3", uid, cid, lid)
    score, total = p["quiz_correct"], p["quiz_total"]
    if score == total:
        head, verdict = "🎉", "Все ответы верные, так держать."
    elif score >= total - 1:
        head, verdict = "👍", "Почти идеально. Загляните в 💡 пояснение к вопросу, где ошиблись."
    else:
        head, verdict = "💪", "Стоит повторить: откройте 💡 пояснения под вопросами или пройдите тест ещё раз."
    marks = "✅" * score + "▫️" * (total - score)
    await bot.send_message(uid, f"{head} <b>Тест: {score} из {total}</b>\n{marks}\n\n<i>{verdict}</i>",
                           parse_mode=H,
                           reply_markup=kb([[b("✍️ К практике", f"lrn:p:{cid}:{lid}")],
                                            [b("🔄 Пройти тест ещё раз", f"lrn:q:{cid}:{lid}")]]))


# ── Практика ──

async def show_practice(uid: int, cid: str, lesson: dict, state: FSMContext):
    s = lesson["sections"]
    text = R.section("Практика", s["Практика"])
    if s.get("Самопроверка"):
        text += "\n\n" + R.section("Самопроверка", s["Самопроверка"])
    final = is_final(cid, lesson["id"])
    if final and await access(uid, cid) == "review" and not is_admin(uid):
        text += (f"\n\n📨 <i>Проект уйдёт Александру на проверку, ответ придёт сюда "
                 f"в течение {await review_days()} рабочих дней.</i>")
    text += ("\n\n👇 <b>Пришлите результат сюда</b>: текстом, скриншотом, видео или файлом. "
             "Он сохранится в вашей копилке.")
    await send(uid, text, None if final else kb([[b("⏭ Пропустить практику", f"lrn:sk:{cid}:{lesson['id']}")]]))
    await state.set_state(LrnSt.practice)
    await state.update_data(lrn_cid=cid, lrn_lid=lesson["id"])


@dp.callback_query(F.data.startswith("lrn:p:"))
async def lrn_practice(cb: CallbackQuery, state: FSMContext):
    _, _, cid, lid = cb.data.split(":")
    lesson = await _lesson_or_deny(cb, cid, lid)
    if not lesson:
        return
    await drop_kb(cb)
    await cb.answer()
    await show_practice(cb.from_user.id, cid, lesson, state)


@dp.message(StateFilter(LrnSt.practice), (F.text & ~F.text.startswith("/")) | F.photo | F.document | F.video | F.animation | F.video_note)
async def lrn_practice_in(message: Message, state: FSMContext):
    data = await state.get_data()
    cid, lid = data.get("lrn_cid"), data.get("lrn_lid")
    await state.clear()
    if not cid or not lid:
        return
    uid = message.from_user.id
    if message.photo:
        kind, fid, text = "photo", message.photo[-1].file_id, message.caption
    elif message.video or message.animation:
        v = message.video or message.animation
        kind, fid, text = "video", v.file_id, message.caption
    elif message.video_note:
        kind, fid, text = "video_note", message.video_note.file_id, None
    elif message.document:
        kind, fid, text = "document", message.document.file_id, message.caption
    else:
        kind, fid, text = "text", None, message.text
    wid = await q_val("INSERT INTO learn_works (user_id, course_id, lesson_id, kind, text, file_id) "
                      "VALUES ($1,$2,$3,$4,$5,$6) RETURNING id", uid, cid, lid, kind, text, fid)
    await q_exec("UPDATE learn_progress SET practice_at=NOW() "
                 "WHERE user_id=$1 AND course_id=$2 AND lesson_id=$3", uid, cid, lid)
    if is_final(cid, lid):
        await submit_final(message, cid, lid, wid)
        return
    total = await q_val("SELECT COUNT(*) FROM learn_works WHERE user_id=$1 AND course_id=$2", uid, cid)
    await message.answer(f"🗂 <b>Сохранил в копилку</b>  ·  <i>всего {total} "
                         f"{plural(total, 'работа', 'работы', 'работ')}</i>", parse_mode=H,
                         reply_markup=kb([[b("🏁 Завершить урок", f"lrn:d:{cid}:{lid}")],
                                          [b("➕ Добавить ещё", f"lrn:p:{cid}:{lid}")]]))


@dp.callback_query(F.data.startswith("lrn:sk:"))
async def lrn_skip(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    _, _, cid, lid = cb.data.split(":")
    await drop_kb(cb)
    await cb.answer()
    await finish_lesson(cb.from_user.id, cid, lid)


@dp.callback_query(F.data.startswith("lrn:d:"))
async def lrn_done(cb: CallbackQuery):
    _, _, cid, lid = cb.data.split(":")
    await drop_kb(cb)
    await cb.answer()
    await finish_lesson(cb.from_user.id, cid, lid)


async def finish_lesson(uid: int, cid: str, lid: str):
    lesson = L.get_lesson(cid, lid)
    if not lesson:
        return
    await q_exec("INSERT INTO learn_progress (user_id, course_id, lesson_id) VALUES ($1,$2,$3) "
                 "ON CONFLICT DO NOTHING", uid, cid, lid)
    await q_exec("UPDATE learn_progress SET completed_at=COALESCE(completed_at, NOW()) "
                 "WHERE user_id=$1 AND course_id=$2 AND lesson_id=$3", uid, cid, lid)
    lessons = L.load_course(cid)
    prog = await progress(uid, cid)
    done = done_count(lessons, prog)
    s = lesson["sections"]
    p = prog.get(lid)
    quiz = f"  ·  📝 тест {p['quiz_correct']}/{p['quiz_total']}" if p and p["quiz_total"] else ""
    text = (f"🎉 <b>Урок {lid} пройден</b>{quiz}\n📊 {done} из {len(lessons)}  {bar(done, len(lessons))}\n\n"
            + R.section("Теперь вы умеете", s["Теперь вы умеете"]) + "\n\n"
            + R.section("В копилку", s["В копилку"]) + "\n\n"
            + R.section("Дальше", s["Дальше"]))
    rows = []
    nxt = L.next_lesson(cid, lid)
    if nxt and await can_open(uid, cid, nxt):
        rows.append([b(f"▶️ Урок {nxt['id']}: {nxt['title']}"[:60], f"lrn:o:{cid}:{nxt['id']}")])
    elif nxt:
        text += ("\n\n🔒 <b>Бесплатная часть закончилась.</b>\n<i>Остальные уроки откроются "
                 "после оплаты, прогресс сохранится.</i>")
        rows.append([b("💳 Открыть весь курс", f"lrn:buy:{cid}")])
    rows.append([b("🗺 Карта курса", f"lrn:map:{cid}"), b("🗂 Копилка", f"lrn:works:{cid}")])
    await send(uid, text, kb(rows))


# ── Итоговый проект и сертификат ──

async def submit_final(message: Message, cid: str, lid: str, wid: int):
    uid = message.from_user.id
    if await access(uid, cid) != "review" or is_admin(uid):
        await q_exec("UPDATE learn_progress SET completed_at=COALESCE(completed_at, NOW()) "
                     "WHERE user_id=$1 AND course_id=$2 AND lesson_id=$3", uid, cid, lid)
        await message.answer(
            "🏁 Проект сохранён. Сверьте его с самопроверкой выше: если всё сходится, курс пройден.",
            reply_markup=kb([[b("🏅 Получить сертификат", f"lrn:cert:{cid}")],
                             [b("＋ Дополнить проект", f"lrn:p:{cid}:{lid}")]]))
        return
    open_id = await q_val("SELECT id FROM learn_projects WHERE user_id=$1 AND course_id=$2 "
                          "AND status='review'", uid, cid)
    pid = open_id or await q_val("INSERT INTO learn_projects (user_id, course_id, status) "
                                 "VALUES ($1,$2,'review') RETURNING id", uid, cid)
    await message.answer(
        f"📨 Проект отправлен на проверку. Ответ придёт сюда в течение {await review_days()} "
        "рабочих дней. Если нужно что-то дополнить, нажмите кнопку ниже.",
        reply_markup=kb([[b("＋ Дополнить проект", f"lrn:p:{cid}:{lid}")]]))
    name = esc(message.from_user.full_name)
    parts = await q_val("SELECT COUNT(*) FROM learn_works WHERE user_id=$1 AND course_id=$2 "
                        "AND lesson_id=$3", uid, cid, lid)
    await bot.send_message(
        ADMIN_ID, f"📝 <b>Итоговый проект №{pid}</b>{' · дополнение' if open_id else ''}\n\n"
                  f"👤 {name} (@{esc(message.from_user.username or '—')}, <code>{uid}</code>)\n"
                  f"📘 {esc(COURSES[cid]['title'])} · частей проекта: {parts}. Новая ниже.",
        parse_mode=H)
    await send_work(ADMIN_ID, await q_one("SELECT * FROM learn_works WHERE id=$1", wid))
    await bot.send_message(ADMIN_ID, f"Решение по проекту №{pid}:", reply_markup=_project_kb(pid))


def _project_kb(pid: int) -> InlineKeyboardMarkup:
    return kb([[b("✅ Принять", f"adm_lrn_ok:{pid}"), b("✏️ На доработку", f"adm_lrn_fix:{pid}")],
               [b("🗂 Все части проекта", f"adm_lrn_pw:{pid}")]])


@dp.callback_query(F.data.startswith("lrn:cert:"))
async def lrn_cert(cb: CallbackQuery, state: FSMContext):
    cid = cb.data.split(":")[2]
    uid = cb.from_user.id
    await cb.answer()
    cert = await q_one("SELECT * FROM learn_certs WHERE user_id=$1 AND course_id=$2", uid, cid)
    if cert:
        await send_cert(uid, cid, cert)
        return
    lessons = L.load_course(cid)
    p = (await progress(uid, cid)).get(lessons[-1]["id"]) if lessons else None
    if not p or not p["completed_at"]:
        await bot.send_message(uid, "Сертификат выдаётся после итогового проекта.")
        return
    await drop_kb(cb)
    await state.set_state(LrnSt.cert_name)
    await state.update_data(lrn_cid=cid)
    await bot.send_message(uid, "🏅 Как написать ваше имя в сертификате? Например: Анна Смирнова.")


@dp.message(StateFilter(LrnSt.cert_name), F.text)
async def lrn_cert_name(message: Message, state: FSMContext):
    name = " ".join(message.text.split())[:60]
    if len(name) < 3 or name.startswith("/"):
        await message.answer("Напишите имя и фамилию одним сообщением.")
        return
    cid = (await state.get_data()).get("lrn_cid")
    await state.clear()
    uid = message.from_user.id
    n = await q_val("SELECT COUNT(*) FROM learn_certs") + 1
    number = f"NS-{cid.upper()}-{dt.datetime.now(MSK):%Y}-{n:04d}"
    await q_exec("INSERT INTO learn_certs (user_id, course_id, number, name) VALUES ($1,$2,$3,$4) "
                 "ON CONFLICT DO NOTHING", uid, cid, number, name)
    await q_exec("UPDATE learn_users SET cert_name=$2 WHERE user_id=$1", uid, name)
    await send_cert(uid, cid, await q_one("SELECT * FROM learn_certs WHERE user_id=$1 AND course_id=$2",
                                          uid, cid))


async def send_cert(uid: int, cid: str, cert):
    c = COURSES[cid]
    png = await asyncio.to_thread(certificate.render, cert["name"], c["title"], cert["number"],
                                  cert["issued_at"].astimezone(MSK).strftime("%Y-%m-%d"),
                                  c.get("skills", []), await author_name())
    await bot.send_document(uid, BufferedInputFile(png, filename=f"Сертификат {cert['number']}.png"),
                            caption=f"🏅 Сертификат № {cert['number']}. Поздравляю с окончанием курса.\n\n"
                                    "Все ваши работы остаются в копилке: /moi_raboty")


# ══════════════════════════════════════════════════════════════════════════
#  Админ-панель: /admin → 🎓 Обучение
# ══════════════════════════════════════════════════════════════════════════

class LrnAdm(StatesGroup):
    comment = State()
    price = State()
    give_uid = State()
    find_uid = State()
    wait_text = State()
    setting = State()
    pe_bulk = State()
    pe_pack = State()
    pe_slot = State()


async def adm_main_screen() -> tuple[str, InlineKeyboardMarkup]:
    on = await section_on()
    lines = [f"🎓 <b>Обучение</b> · раздел {'✅ виден клиентам' if on else '🔒 только для вас'}"]
    for cid in ready_courses():
        c = COURSES[cid]
        st = await q_one(
            "SELECT (SELECT COUNT(DISTINCT user_id) FROM learn_progress WHERE course_id=$1) AS started, "
            "(SELECT COUNT(*) FROM learn_access WHERE course_id=$1 AND revoked_at IS NULL AND source='paid') AS paid, "
            "(SELECT COUNT(*) FROM learn_access WHERE course_id=$1 AND revoked_at IS NULL AND source<>'paid') AS gift, "
            "(SELECT COALESCE(SUM(amount_rub+coins_rub),0) FROM learn_sales WHERE course_id=$1) AS rev_all, "
            "(SELECT COALESCE(SUM(amount_rub+coins_rub),0) FROM learn_sales WHERE course_id=$1 "
            "   AND paid_at > NOW() - INTERVAL '30 days') AS rev_30, "
            "(SELECT COUNT(*) FROM learn_certs WHERE course_id=$1) AS certs", cid)
        lines.append(
            f"{c['emoji']} <b>{c['title']}</b>\n"
            f"Начали: <b>{st['started']}</b> · купили: <b>{st['paid']}</b>"
            + (f" · подарено: {st['gift']}" if st["gift"] else "") +
            f"\nВыручка: <b>{rub(st['rev_all'])}</b> (за 30 дней {rub(st['rev_30'])})\n"
            f"Сертификатов: {st['certs']} · цены: {rub(await price(cid, 'self'))} / "
            f"{rub(await price(cid, 'review'))}")
    waiting = await q_val("SELECT COUNT(*) FROM learn_projects WHERE status='review'")
    rows = [
        [b(f"📥 Проекты на проверке ({waiting})", "adm_lrn_proj")],
        [b("📊 Воронка по урокам", "adm_lrn_funnel"), b("💵 Цены", "adm_lrn_prices")],
        [b("🎁 Выдать доступ", "adm_lrn_give"), b("🔎 Ученик по ID", "adm_lrn_find")],
        [b("🧾 Продажи (CSV)", "adm_lrn_csv"), b("🔔 Лист ожидания", "adm_lrn_wait")],
        [b("⏰ Напомнить неактивным", "adm_lrn_nudge"), b("⚙️ Настройки", "adm_lrn_set")],
        [b("⏸ Скрыть от клиентов" if on else "▶️ Открыть клиентам", "adm_lrn_toggle"),
         b("👁 Открыть раздел", "menu_learn")],
        [b("🎨 Премиум-эмодзи", "adm_pemoji")],
        [b("⬅️ Админ-панель", "adm_back")],
    ]
    return "\n\n".join(lines), kb(rows)


async def _not_admin(event) -> bool:
    """Админские экраны — только владельцу; посторонним тишина."""
    if is_admin(event.from_user.id):
        return False
    if isinstance(event, CallbackQuery):
        await event.answer()
    return True


def _back(data: str = "adm_learn") -> InlineKeyboardMarkup:
    return kb([[b("⬅️ Назад", data)]])


@dp.callback_query(F.data == "adm_learn")
async def adm_lrn_main(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.clear()
    await show(cb, *await adm_main_screen())


@dp.message(F.text.regexp(r"^/learn_admin(@\w+)?$"), StateFilter("*"))
async def adm_lrn_cmd(message: Message, state: FSMContext):
    if await _not_admin(message):
        return
    await state.clear()
    text, markup = await adm_main_screen()
    await message.answer(text, reply_markup=markup, parse_mode=H)


@dp.callback_query(F.data == "adm_lrn_toggle")
async def adm_lrn_toggle(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    on = not await section_on()
    await set_setting("learn_on", "1" if on else "0")
    set_learn_button(on)
    await cb.answer("Раздел виден клиентам, кнопка в главном меню появилась" if on
                    else "Раздел скрыт: клиенты его не видят, вы — видите", show_alert=True)
    await show(cb, *await adm_main_screen())


# ── Проекты ──

@dp.callback_query(F.data == "adm_lrn_proj")
async def adm_lrn_proj(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    rows = await q_all("SELECT * FROM learn_projects WHERE status='review' ORDER BY id LIMIT 30")
    if not rows:
        await show(cb, "📥 Проектов на проверке нет.", _back())
        return
    text = "📥 <b>Ждут проверки</b>\n\n" + "\n".join(
        f"№{r['id']} · <code>{r['user_id']}</code> · {esc(COURSES.get(r['course_id'], {}).get('title', r['course_id']))}"
        f" · с {r['submitted_at'].astimezone(MSK):%d.%m}" for r in rows)
    btns = [[b(f"№{r['id']}", f"adm_lrn_pw:{r['id']}")] for r in rows]
    await show(cb, text, kb(btns + [[b("⬅️ Назад", "adm_learn")]]))


@dp.callback_query(F.data.startswith("adm_lrn_pw:"))
async def adm_lrn_project_works(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    p = await q_one("SELECT * FROM learn_projects WHERE id=$1", int(cb.data.split(":")[1]))
    await cb.answer()
    if not p:
        return
    final = L.load_course(p["course_id"])[-1]["id"]
    works = await q_all("SELECT * FROM learn_works WHERE user_id=$1 AND course_id=$2 AND lesson_id=$3 "
                        "ORDER BY id", p["user_id"], p["course_id"], final)
    await bot.send_message(ADMIN_ID, f"🗂 Проект №{p['id']}: частей {len(works)}, статус «{p['status']}»")
    for w in works:
        await send_work(ADMIN_ID, w)
    if p["status"] == "review":
        await bot.send_message(ADMIN_ID, f"Решение по проекту №{p['id']}:", reply_markup=_project_kb(p["id"]))


@dp.callback_query(F.data.startswith("adm_lrn_ok:") | F.data.startswith("adm_lrn_fix:"))
async def adm_lrn_decide(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    action, pid = cb.data.split(":")
    decision = "accepted" if action == "adm_lrn_ok" else "fix"
    p = await q_one("SELECT * FROM learn_projects WHERE id=$1", int(pid))
    if not p or p["status"] != "review":
        await cb.answer("По этому проекту уже есть решение", show_alert=True)
        return
    await drop_kb(cb)
    await state.set_state(LrnAdm.comment)
    await state.update_data(pid=int(pid), decision=decision)
    ask = ("Напишите ученику пару слов: что получилось и куда расти. Или «-», чтобы принять без отзыва."
           if decision == "accepted" else "Что доработать? Ваш ответ уйдёт ученику.")
    await bot.send_message(ADMIN_ID, f"Проект №{pid}. {ask}", reply_markup=_back("adm_lrn_proj"))
    await cb.answer()


@dp.message(StateFilter(LrnAdm.comment), F.text)
async def adm_lrn_comment(message: Message, state: FSMContext):
    if await _not_admin(message):
        return
    data = await state.get_data()
    await state.clear()
    p = await q_one("SELECT * FROM learn_projects WHERE id=$1", data["pid"])
    comment = None if message.text.strip() == "-" else message.text.strip()
    await q_exec("UPDATE learn_projects SET status=$2, reviewed_at=NOW(), comment=$3 WHERE id=$1",
                 p["id"], data["decision"], comment)
    cid = p["course_id"]
    final = L.load_course(cid)[-1]["id"]
    review = f"\n\n<b>Отзыв Александра</b>\n{esc(comment)}" if comment else ""
    if data["decision"] == "accepted":
        await q_exec("UPDATE learn_progress SET completed_at=COALESCE(completed_at, NOW()) "
                     "WHERE user_id=$1 AND course_id=$2 AND lesson_id=$3", p["user_id"], cid, final)
        await bot.send_message(p["user_id"], "🏁 <b>Итоговый проект принят.</b> Курс пройден." + review,
                               parse_mode=H, reply_markup=kb([[b("🏅 Получить сертификат", f"lrn:cert:{cid}")]]))
        await message.answer(f"✅ Проект №{p['id']} принят, ученик получил сообщение.")
    else:
        await bot.send_message(p["user_id"], "✏️ Проект посмотрели, нужно немного доработать." + review,
                               parse_mode=H, reply_markup=kb([[b("Отправить доработку", f"lrn:p:{cid}:{final}")]]))
        await message.answer(f"✏️ Проект №{p['id']} отправлен на доработку.")


# ── Воронка ──

@dp.callback_query(F.data == "adm_lrn_funnel")
async def adm_lrn_funnel(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    parts = []
    for cid in ready_courses():
        rows = await q_all(
            "SELECT lesson_id, COUNT(*) AS started, COUNT(completed_at) AS done, "
            "COUNT(practice_at) AS practice, "
            "ROUND(AVG(quiz_correct::numeric / NULLIF(quiz_total,0)) * 100) AS quiz "
            "FROM learn_progress WHERE course_id=$1 GROUP BY lesson_id", cid)
        by = {r["lesson_id"]: r for r in rows}
        lines = [f"📊 <b>{COURSES[cid]['title']}</b>\nурок · начали → прошли · практика · тест %"]
        for l in L.load_course(cid):
            r = by.get(l["id"])
            if not r:
                lines.append(f"{l['id']} · 0")
                continue
            lines.append(f"{l['id']} · {r['started']} → {r['done']} · {r['practice']} · "
                         f"{int(r['quiz']) if r['quiz'] is not None else '—'}")
        parts.append("\n".join(lines))
    parts.append("<i>Где «прошли» резко меньше «начали» — урок стоит упростить или разбить.</i>")
    await show(cb, "\n\n".join(parts), _back())


# ── Цены и настройки ──

_SETTINGS = {
    "learn_author": ("Подпись в сертификате", "Александр Клишин"),
    "learn_review_days": ("Срок проверки проекта, рабочих дней", "3"),
}


@dp.callback_query(F.data == "adm_lrn_prices")
async def adm_lrn_prices(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.clear()
    rows, lines = [], ["💵 <b>Цены курсов</b>\n"]
    for cid in ready_courses():
        c = COURSES[cid]
        sale = (await get_setting(f"learn_sale:{cid}", "1")) != "0"
        lines.append(f"{c['emoji']} {c['title']}: {rub(await price(cid, 'self'))} / "
                     f"{rub(await price(cid, 'review'))} · продажа {'✅' if sale else '⏸'}")
        rows.append([b(f"{c['emoji']} {TARIFFS['self']['name']}", f"adm_lrn_pr:{cid}:self"),
                     b(f"{TARIFFS['review']['name']}", f"adm_lrn_pr:{cid}:review")])
        rows.append([b(f"{'⏸ Пауза продаж' if sale else '▶️ Возобновить продажи'} · {c['title']}",
                       f"adm_lrn_sale:{cid}")])
    rows.append([b("⬅️ Назад", "adm_learn")])
    await show(cb, "\n".join(lines) + "\n\nНажмите тариф, чтобы поменять цену.", kb(rows))


@dp.callback_query(F.data.startswith("adm_lrn_sale:"))
async def adm_lrn_sale(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    cid = cb.data.split(":")[1]
    on = (await get_setting(f"learn_sale:{cid}", "1")) != "0"
    await set_setting(f"learn_sale:{cid}", "0" if on else "1")
    await adm_lrn_prices(cb, state)


@dp.callback_query(F.data.startswith("adm_lrn_pr:"))
async def adm_lrn_price_ask(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    _, cid, tariff = cb.data.split(":")
    await state.set_state(LrnAdm.price)
    await state.update_data(cid=cid, tariff=tariff)
    await show(cb, f"💵 {COURSES[cid]['title']} · {TARIFFS[tariff]['name']}\n"
                   f"Сейчас: <b>{rub(await price(cid, tariff))}</b>\n\nПришлите новую цену в рублях числом.",
               _back("adm_lrn_prices"))


@dp.message(StateFilter(LrnAdm.price), F.text)
async def adm_lrn_price_set(message: Message, state: FSMContext):
    if await _not_admin(message):
        return
    value = message.text.strip().replace(" ", "").replace("₽", "")
    if not value.isdigit() or not 10 <= int(value) <= 1_000_000:
        await message.answer("Нужно число от 10, например 1990.")
        return
    data = await state.get_data()
    await state.clear()
    await set_setting(f"learn_price:{data['cid']}:{data['tariff']}", value)
    await message.answer(f"✅ Цена обновлена: {rub(int(value))}",
                         reply_markup=kb([[b("💵 К ценам", "adm_lrn_prices")]]))


@dp.callback_query(F.data == "adm_lrn_set")
async def adm_lrn_settings(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.clear()
    lines = ["⚙️ <b>Настройки обучения</b>\n"]
    rows = []
    for key, (label, default) in _SETTINGS.items():
        lines.append(f"{label}: <b>{esc(await get_setting(key, default) or default)}</b>")
        rows.append([b(f"✏️ {label}", f"adm_lrn_st:{key}")])
    rows.append([b("⬅️ Назад", "adm_learn")])
    await show(cb, "\n".join(lines), kb(rows))


@dp.callback_query(F.data.startswith("adm_lrn_st:"))
async def adm_lrn_setting_ask(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    key = cb.data.split(":")[1]
    if key not in _SETTINGS:
        await cb.answer()
        return
    await state.set_state(LrnAdm.setting)
    await state.update_data(key=key)
    await show(cb, f"✏️ {_SETTINGS[key][0]}\n\nПришлите новое значение.", _back("adm_lrn_set"))


@dp.message(StateFilter(LrnAdm.setting), F.text)
async def adm_lrn_setting_set(message: Message, state: FSMContext):
    if await _not_admin(message):
        return
    key = (await state.get_data()).get("key")
    await state.clear()
    if key in _SETTINGS:
        await set_setting(key, message.text.strip()[:60])
    await message.answer("✅ Сохранено.", reply_markup=kb([[b("⚙️ К настройкам", "adm_lrn_set")]]))


# ── Доступ: выдать, забрать, найти ученика ──

@dp.callback_query(F.data == "adm_lrn_give")
async def adm_lrn_give(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.set_state(LrnAdm.give_uid)
    await show(cb, "🎁 Пришлите Telegram ID ученика, которому открыть курс.", _back())


@dp.callback_query(F.data == "adm_lrn_find")
async def adm_lrn_find(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.set_state(LrnAdm.find_uid)
    await show(cb, "🔎 Пришлите Telegram ID ученика.", _back())


@dp.message(StateFilter(LrnAdm.give_uid, LrnAdm.find_uid), F.text)
async def adm_lrn_uid(message: Message, state: FSMContext):
    if await _not_admin(message):
        return
    raw = message.text.strip()
    if not raw.isdigit():
        await message.answer("Нужен числовой ID, например 123456789.")
        return
    await state.clear()
    text, markup = await student_screen(int(raw))
    await message.answer(text, reply_markup=markup, parse_mode=H)


async def student_screen(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    u = await q_one("SELECT * FROM learn_users WHERE user_id=$1", uid)
    lines = [f"👤 <b>Ученик</b> <code>{uid}</code>"]
    if u:
        lines.append(f"Цель: {GOALS.get(u['goal'] or '', '—')} · серия: {u['streak']} · "
                     f"был: {u['last_active'].astimezone(MSK):%d.%m %H:%M}" if u["last_active"]
                     else f"Цель: {GOALS.get(u['goal'] or '', '—')}")
    rows = []
    for cid in ready_courses():
        c = COURSES[cid]
        a = await q_one("SELECT * FROM learn_access WHERE user_id=$1 AND course_id=$2", uid, cid)
        lessons = L.load_course(cid)
        prog = await progress(uid, cid)
        works = await q_val("SELECT COUNT(*) FROM learn_works WHERE user_id=$1 AND course_id=$2", uid, cid)
        acc = ("нет доступа" if not a or a["revoked_at"] else
               f"{TARIFFS[a['tariff']]['name'].lower()} ({'оплата' if a['source'] == 'paid' else 'выдан вручную'})")
        lines.append(f"\n{c['emoji']} <b>{c['title']}</b>: {acc}\n"
                     f"Пройдено {done_count(lessons, prog)}/{len(lessons)} · работ: {works}")
        if not a or a["revoked_at"] or a["tariff"] == "self":
            rows.append([b(f"🎁 {TARIFFS['self']['name']}", f"adm_lrn_gv:{uid}:{cid}:self"),
                         b(f"🎁 {TARIFFS['review']['name']}", f"adm_lrn_gv:{uid}:{cid}:review")])
        if a and not a["revoked_at"]:
            rows.append([b(f"🚫 Забрать доступ · {c['title']}", f"adm_lrn_tk:{uid}:{cid}")])
        if works:
            rows.append([b(f"🗂 Работы ученика · {c['title']}", f"adm_lrn_uw:{uid}:{cid}")])
    rows.append([b("⬅️ Обучение", "adm_learn")])
    return "\n".join(lines), kb(rows)


@dp.callback_query(F.data.startswith("adm_lrn_gv:"))
async def adm_lrn_grant(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    _, uid, cid, tariff = cb.data.split(":")
    await grant(int(uid), cid, tariff, "admin")
    try:
        await bot.send_message(int(uid), f"🎁 Вам открыт курс «{COURSES[cid]['title']}». "
                                         "Все уроки доступны: /learn",
                               reply_markup=kb([[b("📘 К курсу", f"lrn:c:{cid}")]]))
    except Exception:
        pass
    await cb.answer("Доступ выдан, ученик получил сообщение", show_alert=True)
    await show(cb, *await student_screen(int(uid)))


@dp.callback_query(F.data.startswith("adm_lrn_tk:"))
async def adm_lrn_take(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    _, uid, cid = cb.data.split(":")
    await q_exec("UPDATE learn_access SET revoked_at=NOW() WHERE user_id=$1 AND course_id=$2", int(uid), cid)
    await cb.answer("Доступ закрыт. Бесплатные уроки и прогресс остались.", show_alert=True)
    await show(cb, *await student_screen(int(uid)))


@dp.callback_query(F.data.startswith("adm_lrn_uw:"))
async def adm_lrn_user_works(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    _, uid, cid = cb.data.split(":")
    await cb.answer()
    for w in await q_all("SELECT * FROM learn_works WHERE user_id=$1 AND course_id=$2 ORDER BY id DESC LIMIT 15",
                         int(uid), cid):
        await bot.send_message(ADMIN_ID, f"Урок {w['lesson_id']} · {w['created_at'].astimezone(MSK):%d.%m %H:%M}")
        await send_work(ADMIN_ID, w)


# ── Продажи CSV ──

@dp.callback_query(F.data == "adm_lrn_csv")
async def adm_lrn_csv(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    rows = await q_all("SELECT * FROM learn_sales ORDER BY paid_at")
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["дата (МСК)", "заказ", "user_id", "курс", "тариф", "оплачено ₽", "монетками ₽", "итого ₽"])
    for r in rows:
        w.writerow([r["paid_at"].astimezone(MSK).strftime("%d.%m.%Y %H:%M"), r["order_id"], r["user_id"],
                    COURSES.get(r["course_id"], {}).get("title", r["course_id"]),
                    TARIFFS.get(r["tariff"], {}).get("name", r["tariff"]),
                    f"{float(r['amount_rub']):.2f}", f"{float(r['coins_rub']):.2f}",
                    f"{float(r['amount_rub']) + float(r['coins_rub']):.2f}"])
    data = buf.getvalue().encode("utf-8-sig")
    await cb.answer()
    await bot.send_document(ADMIN_ID, BufferedInputFile(data, filename="kursy_prodazhi.csv"),
                            caption=f"🧾 Продажи курсов: {len(rows)}. Открывается в Excel и Google Таблицах.")


# ── Лист ожидания ──

@dp.callback_query(F.data == "adm_lrn_wait")
async def adm_lrn_wait(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.clear()
    lines, rows = ["🔔 <b>Лист ожидания</b>\n"], []
    for cid, c in COURSES.items():
        n = await q_val("SELECT COUNT(*) FROM learn_waitlist WHERE course_id=$1", cid)
        if n or not c["ready"]:
            lines.append(f"{c['emoji']} {c['title']}: <b>{n}</b>")
        if n:
            rows.append([b(f"📣 Написать ждущим · {c['title']}", f"adm_lrn_wm:{cid}")])
    rows.append([b("⬅️ Назад", "adm_learn")])
    await show(cb, "\n".join(lines), kb(rows))


@dp.callback_query(F.data.startswith("adm_lrn_wm:"))
async def adm_lrn_wait_msg(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    cid = cb.data.split(":")[1]
    await state.set_state(LrnAdm.wait_text)
    await state.update_data(cid=cid)
    await show(cb, f"📣 Текст для ждущих курс «{COURSES[cid]['title']}». К сообщению добавлю кнопку "
                   "«Открыть курс». После отправки лист ожидания этого курса очистится.",
               _back("adm_lrn_wait"))


@dp.message(StateFilter(LrnAdm.wait_text), F.text)
async def adm_lrn_wait_send(message: Message, state: FSMContext):
    if await _not_admin(message):
        return
    cid = (await state.get_data()).get("cid")
    await state.clear()
    users = [r["user_id"] for r in await q_all("SELECT user_id FROM learn_waitlist WHERE course_id=$1", cid)]
    sent = 0
    for uid in users:
        try:
            await bot.send_message(uid, message.text, reply_markup=kb([[b("📘 Открыть курс", f"lrn:c:{cid}")]]))
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await q_exec("DELETE FROM learn_waitlist WHERE course_id=$1", cid)
    await message.answer(f"✅ Отправлено: {sent} из {len(users)}.")


# ── Напоминание неактивным ──

_NUDGE_SQL = """
SELECT u.user_id FROM learn_users u
 WHERE u.last_active < NOW() - INTERVAL '3 days'
   AND u.last_active > NOW() - INTERVAL '60 days'
   AND (u.reminded_at IS NULL OR u.reminded_at < NOW() - INTERVAL '7 days')
   AND EXISTS (SELECT 1 FROM learn_access a WHERE a.user_id=u.user_id AND a.revoked_at IS NULL)
   AND NOT EXISTS (SELECT 1 FROM learn_certs c WHERE c.user_id=u.user_id)
"""


@dp.callback_query(F.data == "adm_lrn_nudge")
async def adm_lrn_nudge(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    n = len(await q_all(_NUDGE_SQL))
    await show(cb, f"⏰ <b>Напомнить неактивным</b>\n\nКупили курс, не заходили 3+ дня и не закончили: "
                   f"<b>{n}</b>.\nКаждый получит напоминание с кнопкой следующего урока. "
                   "Одному человеку — не чаще раза в неделю.",
               kb(([[b(f"📨 Отправить ({n})", "adm_lrn_nudge_go")]] if n else [])
                  + [[b("⬅️ Назад", "adm_learn")]]))


@dp.callback_query(F.data == "adm_lrn_nudge_go")
async def adm_lrn_nudge_go(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    await cb.answer("Отправляю")
    sent = 0
    for r in await q_all(_NUDGE_SQL):
        uid = r["user_id"]
        for cid in ready_courses():
            if not await access(uid, cid):
                continue
            nxt = next_lesson_for(L.load_course(cid), await progress(uid, cid))
            try:
                await bot.send_message(
                    uid, f"👋 Вы остановились на уроке {nxt['id']} «{esc(nxt['title'])}» курса "
                         f"«{COURSES[cid]['title']}». Он займёт около {nxt['minutes']} минут.",
                    reply_markup=kb([[b(f"▶️ Продолжить: урок {nxt['id']}", f"lrn:o:{cid}:{nxt['id']}")]]),
                    parse_mode=H)
                sent += 1
            except Exception:
                pass
            break
        await q_exec("UPDATE learn_users SET reminded_at=NOW() WHERE user_id=$1", uid)
        await asyncio.sleep(0.05)
    await show(cb, f"✅ Напоминаний отправлено: {sent}.", _back())


# ══════════════════════════════════════════════════════════════════════════
#  Поведение раздела: оформление, доступ, «не застревать» в практике
# ══════════════════════════════════════════════════════════════════════════

_LRN_CMDS = ("/learn", "/put", "/moi_raboty")


async def _has_any_access(uid: int) -> bool:
    return bool(await q_val("SELECT 1 FROM learn_access WHERE user_id=$1 AND revoked_at IS NULL", uid))


@dp.callback_query.outer_middleware()
async def _lrn_callback_mw(handler, event: CallbackQuery, data: dict):
    d = event.data or ""
    if d.startswith("lrn:") or d == "menu_learn":
        # Урок — это экран ученика: правила оформления админ-чата его не трогают.
        ADMIN_FORMAT_SKIP.set(True)
        uid = event.from_user.id
        if not is_admin(uid) and not await section_on() and not await _has_any_access(uid):
            await event.answer("Раздел пока закрыт", show_alert=True)
            return
    elif data.get("raw_state") == LrnSt.practice.state:
        # Ушёл из урока в другой раздел — снимаем ожидание практики, иначе его
        # следующий вопрос консультанту молча записался бы в копилку.
        state = data.get("state")
        if state is not None:
            await state.clear()
            data["raw_state"] = None
    return await handler(event, data)


@dp.message.outer_middleware()
async def _lrn_message_mw(handler, event: Message, data: dict):
    raw = data.get("raw_state") or ""
    cmd = ((event.text or "").split() or [""])[0].split("@")[0]
    if raw.startswith("LrnSt:") or cmd in _LRN_CMDS:
        ADMIN_FORMAT_SKIP.set(True)
    return await handler(event, data)


@dp.poll_answer.outer_middleware()
async def _lrn_poll_mw(handler, event, data: dict):
    ADMIN_FORMAT_SKIP.set(True)
    return await handler(event, data)


@dp.message(StateFilter(LrnSt.practice), ~F.text.startswith("/"))
async def lrn_practice_other(message: Message):
    """Голосовое, стикер, видео… в ответ на практику — подсказываем, а не молчим."""
    await message.answer("✍️ Для практики пришлите <b>текст</b>, <b>скриншот</b>, <b>видео</b> или <b>файл</b>. "
                         "Видео тоже можно. Голосовые и стикеры в копилку не сохраняются.", parse_mode=H)


@dp.startup()
async def lrn_on_startup():
    try:
        set_learn_button(await section_on())
        n = premium_emoji.register(await _pe_load(), override=True)
        logging.info(f"learning: раздел {'открыт' if await section_on() else 'скрыт'}, премиум-эмодзи из настроек: {n}")
    except Exception as e:
        logging.warning(f"learning startup: {e}")


# ══════════════════════════════════════════════════════════════════════════
#  /admin → 🎨 Премиум-эмодзи
#  Значки — обычные эмодзи в коде; PremiumEmojiMiddleware заменяет их на
#  премиум, если знает id. Здесь владелец даёт эти id: пачкой (присылает
#  сообщение с премиум-эмодзи), набором (ссылка t.me/addemoji/…) или по одному.
#  Хранится в settings[premium_map]; работает во ВСЁМ боте, не только в уроках.
# ══════════════════════════════════════════════════════════════════════════

PE_SLOTS = [
    ("🎓", "Обучение"), ("📘", "Курс"), ("📖", "Урок"), ("🧩", "Модуль"), ("⏱", "Время урока"),
    ("📊", "Прогресс"), ("🔥", "Серия дней"), ("🎯", "Цель"), ("💼", "Цель: работа"),
    ("📚", "Цель: учёба"), ("🏪", "Цель: своё дело"), ("🎨", "Цель: творчество"),
    ("🧠", "Цель: разобраться"), ("💡", "Как это работает"), ("🪜", "Шаг за шагом"),
    ("📌", "Пример"), ("📋", "Шаблон"), ("⚠", "Ошибки"), ("⚡", "Лайфхак"), ("📝", "Тест"),
    ("✍", "Практика"), ("☑", "Самопроверка"), ("🏆", "Теперь умеете"), ("🗂", "Копилка"),
    ("➡", "Дальше"), ("▶", "Начать / продолжить"), ("✅", "Галочка"), ("❌", "Крестик"),
    ("▫", "Пункт списка"), ("🗺", "Карта курса"), ("🔒", "Закрыто"), ("🆓", "Бесплатно"),
    ("💳", "Оплата"), ("💎", "Тариф"), ("🪙", "Монетки"), ("🏦", "Экран оплаты"),
    ("🧾", "Заказ"), ("🎉", "Ура"), ("👍", "Почти"), ("💪", "Повторить"), ("🔄", "Ещё раз"),
    ("⏭", "Пропустить"), ("🏁", "Финиш"), ("➕", "Добавить"), ("🏅", "Сертификат"),
    ("⭐", "Доплата"), ("🔔", "Лист ожидания"), ("⏳", "Скоро"), ("📨", "Отправлено"),
    ("👋", "Привет"), ("👇", "Вниз"), ("⬅", "Назад"), ("🔢", "Выбрать урок"),
    ("🎬", "Курс: видео"), ("🌐", "Курс: сайты"), ("🔗", "Курс: связки"),
]


async def _pe_load() -> dict:
    try:
        data = json.loads(await get_setting("premium_map", "") or "{}")
        return {k: str(v) for k, v in data.items() if str(v).isdigit()}
    except Exception:
        return {}


async def _pe_save(new: dict) -> int:
    cur = await _pe_load()
    cur.update({premium_emoji.norm(k): str(v) for k, v in new.items()})
    await set_setting("premium_map", json.dumps(cur, ensure_ascii=False))
    return premium_emoji.register(new, override=True)


def _pe_has(ch: str) -> bool:
    return premium_emoji.norm(ch) in premium_emoji.PREMIUM_EMOJI


async def pe_screen() -> tuple[str, InlineKeyboardMarkup]:
    have = [c for c, _ in PE_SLOTS if _pe_has(c)]
    miss = [c for c, _ in PE_SLOTS if not _pe_has(c)]
    text = (f"🎨 <b>Премиум-эмодзи</b>\n\n"
            f"В обучении {len(PE_SLOTS)} значков, премиум уже у <b>{len(have)}</b>.\n"
            + (f"\n<b>Пока обычные:</b>\n{' '.join(miss)}\n" if miss else "\n✅ Все значки премиум.\n") +
            "\n<blockquote>Как добавить:\n"
            "• <b>Пачкой</b> — пришлите одно сообщение с премиум-эмодзи. Каждый встанет "
            "на место обычного эмодзи, которым он подписан в своём наборе (🔥 к 🔥).\n"
            "• <b>Набором</b> — ссылка вида t.me/addemoji/Название: возьму из набора всё, "
            "что подходит к значкам выше.\n"
            "• <b>По одному</b> — выберите значок и пришлите любой премиум-эмодзи для него.</blockquote>\n\n"
            "<i>Работает во всём боте: где в тексте или на кнопке есть такой эмодзи, он станет премиум.</i>")
    rows = [[b("✨ Прислать пачкой", "adm_pe_bulk"), b("📦 Набор по ссылке", "adm_pe_pack")],
            [b("🎯 Назначить по одному", "adm_pe_slots:0")],
            [b("👁 Показать значки", "adm_pe_demo"), b("🧹 Сбросить", "adm_pe_reset")],
            [b("⬅️ Обучение", "adm_learn")]]
    return text, kb(rows)


@dp.callback_query(F.data == "adm_pemoji")
async def adm_pe_main(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.clear()
    await show(cb, *await pe_screen())


@dp.callback_query(F.data == "adm_pe_bulk")
async def adm_pe_bulk(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.set_state(LrnAdm.pe_bulk)
    await show(cb, "✨ Пришлите одним сообщением премиум-эмодзи (можно много подряд, до 100).",
               _back("adm_pemoji"))


def _custom_emojis(message: Message) -> list[tuple[str, str]]:
    text = message.text or message.caption or ""
    ents = message.entities or message.caption_entities or []
    out = []
    for e in ents:
        if e.type == "custom_emoji" and e.custom_emoji_id:
            try:
                ch = e.extract_from(text)
            except Exception:
                ch = ""
            out.append((ch, e.custom_emoji_id))
    return out


@dp.message(StateFilter(LrnAdm.pe_bulk))
async def adm_pe_bulk_in(message: Message, state: FSMContext):
    if await _not_admin(message):
        return
    found = _custom_emojis(message)
    if not found:
        await message.answer("Здесь нет премиум-эмодзи. Пришлите сообщение именно с ними.",
                             reply_markup=_back("adm_pemoji"))
        return
    await state.clear()
    mapping = {}
    for ch, eid in found:
        if premium_emoji.norm(ch):
            mapping[premium_emoji.norm(ch)] = eid
    n = await _pe_save(mapping)
    await message.answer(f"✅ Принято премиум-эмодзи: <b>{len(mapping)}</b>, новых или заменённых: {n}.",
                         parse_mode=H)
    text, markup = await pe_screen()
    await message.answer(text, reply_markup=markup, parse_mode=H)


@dp.callback_query(F.data == "adm_pe_pack")
async def adm_pe_pack(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.set_state(LrnAdm.pe_pack)
    await show(cb, "📦 Пришлите ссылку на набор премиум-эмодзи: <code>t.me/addemoji/Название</code>.\n"
                   "Займу из него только подходящие значки, уже настроенные не трону.",
               _back("adm_pemoji"))


@dp.message(StateFilter(LrnAdm.pe_pack), F.text)
async def adm_pe_pack_in(message: Message, state: FSMContext):
    if await _not_admin(message):
        return
    m = re.search(r"(?:addemoji|addstickers)/([A-Za-z0-9_]+)", message.text) or \
        re.fullmatch(r"\s*([A-Za-z0-9_]{3,64})\s*", message.text)
    if not m:
        await message.answer("Не вижу ссылку вида t.me/addemoji/Название, пришлите ещё раз.",
                             reply_markup=_back("adm_pemoji"))
        return
    try:
        st = await bot.get_sticker_set(m.group(1))
    except Exception as e:
        await message.answer(f"Не открылся набор: {esc(str(e)[:150])}", parse_mode=H,
                             reply_markup=_back("adm_pemoji"))
        return
    await state.clear()
    wanted = {premium_emoji.norm(c) for c, _ in PE_SLOTS if not _pe_has(c)}
    mapping = {}
    for sticker in st.stickers:
        ch = premium_emoji.norm(sticker.emoji or "")
        if sticker.custom_emoji_id and ch in wanted and ch not in mapping:
            mapping[ch] = sticker.custom_emoji_id
    n = await _pe_save(mapping) if mapping else 0
    await message.answer(f"📦 Набор «{esc(st.title)}»: подошло <b>{n}</b> "
                         f"{plural(n, 'значок', 'значка', 'значков')} из {len(st.stickers)}.", parse_mode=H)
    text, markup = await pe_screen()
    await message.answer(text, reply_markup=markup, parse_mode=H)


@dp.callback_query(F.data.startswith("adm_pe_slots:"))
async def adm_pe_slots(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    await state.clear()
    page = int(cb.data.split(":")[1])
    per = 12
    chunk = PE_SLOTS[page * per:(page + 1) * per]
    btns = [b(f"{'✅' if _pe_has(c) else '▫️'} {c} {label}", f"adm_pe_s:{PE_SLOTS.index((c, label))}")
            for c, label in chunk]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    nav = []
    if page > 0:
        nav.append(b("⬅️", f"adm_pe_slots:{page - 1}"))
    if (page + 1) * per < len(PE_SLOTS):
        nav.append(b("➡️", f"adm_pe_slots:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([b("⬅️ Премиум-эмодзи", "adm_pemoji")])
    await show(cb, f"🎯 <b>Выберите значок</b>  ·  стр. {page + 1}\n✅ — уже премиум, ▫️ — обычный.", kb(rows))


@dp.callback_query(F.data.startswith("adm_pe_s:"))
async def adm_pe_slot(cb: CallbackQuery, state: FSMContext):
    if await _not_admin(cb):
        return
    i = int(cb.data.split(":")[1])
    if not 0 <= i < len(PE_SLOTS):
        await cb.answer()
        return
    ch, label = PE_SLOTS[i]
    await state.set_state(LrnAdm.pe_slot)
    await state.update_data(pe_char=ch)
    await show(cb, f"Значок {ch} «{label}». Пришлите один премиум-эмодзи, который поставить вместо него.",
               _back(f"adm_pe_slots:{i // 12}"))


@dp.message(StateFilter(LrnAdm.pe_slot))
async def adm_pe_slot_in(message: Message, state: FSMContext):
    if await _not_admin(message):
        return
    found = _custom_emojis(message)
    if not found:
        await message.answer("Нужен именно премиум-эмодзи, пришлите ещё раз.")
        return
    ch = (await state.get_data()).get("pe_char")
    await state.clear()
    await _pe_save({ch: found[0][1]})
    await message.answer(f"✅ Готово: {ch} теперь премиум.", reply_markup=kb([[b("🎯 К значкам", "adm_pe_slots:0")]]))


@dp.callback_query(F.data == "adm_pe_demo")
async def adm_pe_demo(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    await cb.answer()
    lines = [f"{c} {label}" for c, label in PE_SLOTS]
    await bot.send_message(ADMIN_ID, "👁 <b>Так значки выглядят сейчас</b>\n\n" + "\n".join(lines), parse_mode=H)


@dp.callback_query(F.data == "adm_pe_reset")
async def adm_pe_reset(cb: CallbackQuery):
    if await _not_admin(cb):
        return
    cur = await _pe_load()
    premium_emoji.unregister(cur.keys())
    await set_setting("premium_map", "{}")
    await cb.answer("Свои значки сброшены, остались только встроенные", show_alert=True)
    await show(cb, *await pe_screen())


# ── Проверка уроков при старте ──

def _validate_on_import():
    for cid in ready_courses():
        for lesson in L.load_course(cid):
            for problem in L.validate(lesson):
                logging.warning(f"learning: {problem}")


try:
    _validate_on_import()
except Exception as _e:
    logging.warning(f"learning: уроки не прочитались: {_e}")
