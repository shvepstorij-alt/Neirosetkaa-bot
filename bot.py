# -*- coding: utf-8 -*-
# Auto-split module "bot (entry point)" — part of Neirosetkaa-bot (refactored from bot.py).
import asyncio, logging, os, re, uuid, base64, hashlib, hmac, json, time
import datetime
import datetime as _dt_tz
import time as _time_module
import asyncpg
import aiohttp
from aiohttp import web
import anthropic
from section_cover import show_section, RETRY_ADVICE
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, ChatMemberUpdated, InlineKeyboardMarkup,
    InlineKeyboardButton, CallbackQuery,
    LabeledPrice, PreCheckoutQuery, BufferedInputFile,
    ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.filters import ChatMemberUpdatedFilter, JOIN_TRANSITION, StateFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from config import (
    ADMIN_ID, NSGIFTS_API_SECRET, NSGIFTS_LOGIN, NSGIFTS_PASSWORD, NSGIFTS_USER_ID, WEBSHARE_PROXY,
    NSGIFTS_PROXY, bot, dp,
)
from runtime_state import (
    rt,
)
from db import (
    ensure_user, get_setting, init_db, is_blocked, load_prices_from_db,
)
from common import (
    _ensure_playwright_browser, setup_webhook_server, process_linkpay_link,
    CONSULT_MOVED_TEXT, _assistant_off_kb,
    load_miniapp_toggles,
    maintenance_on as _maintenance_on,
)
from background import (
    _activation_jobs_cleanup_loop, _claude_job_results_cleanup_loop, _memory_cleanup_loop, auto_recover_lost_videos_loop, claude_codes_cleanup_loop, claude_watch_loop, cleanup_stale_generations_loop,
    credit_batches_loop, coins_refund_loop, db_cleanup_loop, fk_auto_check_loop, nsgifts_stuck_orders_loop, gpt_code_rechecker_loop, gpt_codes_cleanup_loop, gpt_claimed_watch_loop, gpt_dead_order_release_loop, a9527_watch_loop, gpt_orphans_loop, gpt_pool_audit_loop, models_desc_refresh_loop, nsgifts_balance_alert_loop, perplexity_codes_cleanup_loop,
    reminders_loop, subscription_reminder_loop, webgen_lost_jobs_loop,
)
from _registration_order import ORIG_ORDER as _ORIG_ORDER
from admin_reports import admin_reports_loop
from gpt_order_card import loop as gpt_order_cards_loop, initialize as initialize_gpt_cards

# -- import handler modules (registers their @dp handlers) --
import handlers_user
import handlers_shop
import handlers_generation
import handlers_tools  # тренды и нейроинструменты (часть 39)
import handlers_chat
import handlers_admin
import handlers_gpt
import handlers_claude
import handlers_perplexity
import handlers_giveaway
import handlers_linkpay
import handlers_nsgifts
import handlers_giftapi
import handlers_cards
import handlers_esim
import handlers_vps
import sbc_api  # noqa: F401  кнопки уведомлений о запланированных рассылках
import bc_tracking as _bc_tracking

# Учёт действий после запланированной рассылки (атрибуция 48 ч). Дёшево:
# запись уходит в фоновую задачу, а проверка «была ли доставка» кэшируется.
dp.message.outer_middleware()(sbc_api.capture_mw)  # «Взять пост из бота» в редакторе рассылки
dp.message.outer_middleware()(_bc_tracking.middleware)
dp.callback_query.outer_middleware()(_bc_tracking.middleware)


@dp.my_chat_member.outer_middleware()
async def _bc_membership(handler, event, data):
    try:
        await _bc_tracking.membership(event)
    except Exception:
        pass
    return await handler(event, data)
import handlers_desc
import sms_numbers   # виртуальные номера: кнопки в чате + фоновая проверка SMS
import stock_accounts  # автовыдача аккаунтов (CapCut): команда /stock_give
import catalog_ops     # /catalog_update: годовые тарифы и переименования
import ref_tools       # /ref_check, /ref_set — диагностика рефералки
import platega         # вторая платёжка для СБП: /pay, колбэк, /platega
import vpn_menu        # VPN-подборка: главное меню + раздел в /admin
import unpaid_reminder  # Напоминание о неоплаченном заказе + раздел в /admin (24.12.2026)
import expired_reminder  # Подписка закончилась и не продлена + раздел в /admin (24.12.2026)
import unfulfilled_reminder  # Раз в день: оплаченные заказы без выдачи (30.12.2026)
import learning_menu   # Обучение: курсы в боте + раздел в /admin (05.12.2026)

# ── Premium-эмодзи: middleware подменяет обычные эмодзи на custom во всех
# исходящих сообщениях (HTML-текст → <tg-emoji>, инлайн-кнопки → иконка). ──
# Единое оформление сообщений в админ-чат (жирные подписи, курсив пояснений).
# Регистрируется ПЕРВЫМ — видит обычные эмодзи до премиум-замены. 09.10.2026
from admin_format import AdminFormatMiddleware
bot.session.middleware(AdminFormatMiddleware(ADMIN_ID))
from premium_emoji import PremiumEmojiMiddleware
bot.session.middleware(PremiumEmojiMiddleware())

# handle_message: the broad catch-all (defined here, order fixed below)
@dp.message(
    StateFilter(None),  # только вне FSM-состояний — иначе перехватывает admin/edit states
    # ТОЛЬКО ЛИЧКА. Фильтра по типу чата здесь не было, и это выстрелило бы при
    # первом же добавлении бота в группу обсуждения канала: консультант начал бы
    # отвечать на КАЖДЫЙ комментарий под постом, включая «Участвую» в розыгрыше.
    F.chat.type == "private",
    # Консультант НЕ берёт команды — никакие. Раньше здесь был список
    # исключений, и каждая новая команда, забытая в нём, молча уходила к ИИ
    # вместо своего обработчика. Одно правило вместо двух десятков строк,
    # и забыть его нельзя.
    ~F.text.startswith("/"))
async def handle_message(message: Message, state: FSMContext):
    if not message.text:
        return
    await ensure_user(message.from_user.id, message.from_user.username or '', message.from_user.full_name)
    uid = message.from_user.id
    if uid != ADMIN_ID and await get_setting("maintenance") == "1":
        await message.answer("⚙️ Бот на техобслуживании. Скоро вернётся!")
        return
    if await is_blocked(uid):
        await message.answer("🚫 Ваш доступ к боту ограничен.")
        return

    # Link-pay: клиент прислал ссылку на оплату по ожидающему заказу
    try:
        if await process_linkpay_link(uid, message.text):
            return
    except Exception:
        pass

    # Консультации только в личке Александра. Каталог, оплата и ссылки остаются здесь.
    await show_section(message, "chat", CONSULT_MOVED_TEXT, _assistant_off_kb())

# ══════════════════════════════════════════════════════════
#  ЗАПУСК
# ══════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════
#  FREEKASSA - ОПЛАТА СБП
# ══════════════════════════════════════════════════════════



# -- Restore EXACT original handler registration order ------------------------
# Splitting handlers across modules changes the order @dp decorators run in.
# For callbacks this is harmless (filters are mutually exclusive); for message
# handlers order can matter (reply-buttons vs FSM states). We sort each
# observer's handler list by the handler's original line number in the old
# monolithic bot.py, so dispatch is byte-for-byte identical to before.
# ВАЖНО про обработчики, которых нет в _ORIG_ORDER (то есть все новые).
# Раньше им доставался ключ 10**9, и они уезжали в САМЫЙ КОНЕЦ — за
# handle_message, то есть за AI-консультанта. Консультант ловит любой текст,
# поэтому каждая новая команда молча им перехватывалась, и «лечилось» это
# дописыванием команды в его чёрный список. Так было с /gpt_check_pool, потом
# с /giveaway — и повторялось бы с каждой следующей.
# Теперь новые обработчики встают ПЕРЕД консультантом, сохраняя между собой
# порядок регистрации. Дописывать ничего не нужно.
_CATCH_ALL_AT = _ORIG_ORDER.get("handle_message", 10**9)


def _restore_handler_order():
    for _ev, _obs in dp.observers.items():
        try:
            _seen = {}

            def _key(h, _seen=_seen):
                _n = getattr(h.callback, "__name__", "")
                if _n in _ORIG_ORDER:
                    return float(_ORIG_ORDER[_n])
                # Новый обработчик: сразу перед перехватчиком, но после всего
                # остального. Доли — чтобы не перемешать новые между собой.
                _seen[_n] = len(_seen)
                return _CATCH_ALL_AT - 1 + _seen[_n] * 1e-6

            _obs.handlers.sort(key=_key)
        except Exception as _e:
            logging.warning("could not restore handler order for %s: %s", _ev, _e)

_restore_handler_order()


# ── Техобслуживание: блокируем НЕ-админов для ВСЕХ апдейтов, пока включён режим ──
# Раньше проверка была только в handle_message (консультант) и не трогала кнопки/команды,
# поэтому режим выглядел «нерабочим». Теперь — единый шлюз на весь бот (кроме админа).
# Сам помощник живёт в common.py — там же он нужен эндпоинтам мини-аппов,
# и кэш должен быть ОДИН на процесс: иначе включение режима доходило бы до
# бота и до мини-аппа в разное время (аудит 29.09.2026, пункт №23).

@dp.update.outer_middleware()
async def _maintenance_guard(handler, event, data):
    user = data.get("event_from_user")
    if user is None:
        _obj = getattr(event, "message", None) or getattr(event, "callback_query", None)
        user = getattr(_obj, "from_user", None)
    if user is not None and user.id != ADMIN_ID and await _maintenance_on():
        cbq = getattr(event, "callback_query", None)
        msg = getattr(event, "message", None)
        # Ссылку друга запоминаем: приглашение засчитается при первом «Старт» после работ.
        _st = (getattr(msg, "text", "") or "").split()
        if len(_st) == 2 and _st[0].split("@")[0] == "/start":
            from traffic import parse_start
            _rid, _ = parse_start(_st[1])
            if _rid and _rid != user.id:
                import referrals
                await referrals.touch(_rid, user.id, "maintenance")
        try:
            if cbq is not None:
                await cbq.answer("⚙️ Идут техработы. Загляни чуть позже 🙏", show_alert=True)
            elif msg is not None:
                await msg.answer("⚙️ Бот на техобслуживании. Скоро вернёмся!")
        except Exception:
            pass
        return  # прерываем обработку апдейта
    return await handler(event, data)


# ── Предохранитель: админские действия — только админу ───────────────────────
# В коде 135 админских кнопок и 12 команд, и у 134 из них проверка доступа
# написана руками внутри хендлера. Достаточно один раз забыть её в новой кнопке
# — и чужой человек, подобрав callback_data, попадёт в админку. Эта мидлварь
# закрывает вопрос на входе: всё, что начинается с админского префикса,
# для не-админа не доходит до хендлера вообще. Существующие проверки остаются
# на месте (двойная защита), поведение для админа не меняется.
# Правило на будущее: любая новая админская кнопка должна начинаться с "adm_"
# — тогда она автоматически попадёт под защиту, даже если проверку внутри
# хендлера забыли написать.
_ADMIN_CB_PREFIXES = ("adm_", "adm:", "admp_", "bc_")
_ADMIN_CMDS = (
    "/admin", "/audit", "/audit_all", "/setcredits", "/test_fk",
    "/fix_all_balances", "/release_codes", "/subs_restore", "/falcheck",
    "/recover", "/refresh_desc", "/apply_desc",
    # Команды по пулу кодов ChatGPT — только Александру. Внутри хендлеров
    # проверка is_admin тоже есть, это второй рубеж.
    "/gpt_codes_status", "/gpt_codes_recover", "/gpt_double", "/gpt_tz", "/gpt_check_pool", "/gpt_code_route",
    "/gpt_codes_to_bpa", "/add_gpt_codes", "/giveaway_where", "/gpt_lost", "/gpt_lost_ok",
    "/gpt_why", "/gpt_check", "/balance", "/gw_why", "/nsg_check", "/nsg_proxy",
)


@dp.update.outer_middleware()
async def _admin_guard(handler, event, data):
    user = data.get("event_from_user")
    if user is None:
        _obj = getattr(event, "message", None) or getattr(event, "callback_query", None)
        user = getattr(_obj, "from_user", None)
    if user is not None and user.id != ADMIN_ID:
        cbq = getattr(event, "callback_query", None)
        msg = getattr(event, "message", None)
        _cd = (getattr(cbq, "data", "") or "") if cbq is not None else ""
        if _cd.startswith(_ADMIN_CB_PREFIXES):
            logging.warning(f"⛔ Чужой админ-callback uid={user.id} data={_cd[:60]}")
            try:
                await cbq.answer("❌ Нет доступа", show_alert=True)
            except Exception:
                pass
            return
        _txt = ((getattr(msg, "text", "") or "").strip().lower()) if msg is not None else ""
        if _txt.startswith("/"):
            _cmd = _txt.split()[0].split("@")[0]
            if _cmd in _ADMIN_CMDS:
                logging.warning(f"⛔ Чужая админ-команда uid={user.id} cmd={_cmd}")
                return
    return await handler(event, data)


# ── Глобальный перехват необработанных ошибок ────────────────────────────────
# Раньше любое непойманное исключение в хендлере означало ПОЛНУЮ тишину для
# клиента (ответа нет, кнопка «не работает») и отсутствие алерта для админа.
# Теперь: пишем traceback в лог, извиняемся перед клиентом, алертим админа
# (notify_admin_error сам троттлит одинаковые ошибки — не чаще 1 раза в 10 мин).
def _register_global_error_handler():
    try:
        @dp.errors()
        async def _global_error_handler(event):
            exc = getattr(event, "exception", None)
            upd = getattr(event, "update", None)

            # Безобидные ошибки Telegram: клиент уже всё получил, реагировать нечем.
            # Самая частая — устаревший callback после долгой генерации видео
            # ("query is too old"): ответить на него уже нельзя, но это не сбой.
            _low = str(exc or "").lower()
            if ("query is too old" in _low or "query id is invalid" in _low
                    or "message is not modified" in _low
                    or "message to delete not found" in _low
                    or "message to edit not found" in _low
                    or "message can't be deleted" in _low):
                logging.info(f"Безобидная ошибка Telegram (без алерта): {str(exc)[:150]}")
                return True

            try:
                logging.exception(f"UNHANDLED в хендлере: {type(exc).__name__}: {exc}")
            except Exception:
                pass

            # 1) Отвечаем клиенту, чтобы бот не «молчал».
            #    Исключение — безобидные ошибки Telegram (см. ниже): по ним клиент
            #    уже всё получил, лишнее «что-то пошло не так» только пугает.
            _uid = None
            try:
                cbq = getattr(upd, "callback_query", None)
                msg = getattr(upd, "message", None)
                if cbq is not None:
                    _uid = cbq.from_user.id
                    try:
                        await cbq.answer("Не удалось выполнить запрос. " + RETRY_ADVICE, show_alert=True)
                    except Exception:
                        pass
                elif msg is not None:
                    _uid = msg.from_user.id if msg.from_user else None
                    try:
                        await msg.answer(
                            "⚠️ <b>Не удалось выполнить запрос.</b>\n" + RETRY_ADVICE, parse_mode="HTML"
                        )
                    except Exception:
                        pass
            except Exception:
                pass

            # 2) Алертим админа (с троттлингом внутри notify_admin_error)
            try:
                from common import notify_admin_error
                await notify_admin_error(f"Необработанная ошибка uid={_uid}", exc or Exception("unknown"))
            except Exception:
                pass
            return True

        logging.info("✅ Глобальный обработчик ошибок зарегистрирован")
    except Exception as _e:
        logging.warning(f"Не удалось зарегистрировать глобальный обработчик ошибок: {_e}")


_register_global_error_handler()


# Все фоновые циклы устроены как `while True: try/except`, но если задача всё же
# умрёт (ошибка вне try, отмена, падение при старте) — раньше об этом никто бы не
# узнал: тихо переставали возвращаться коды, монетки, сгорать партии, уходить
# напоминания. Супервизор перезапускает такую задачу и пишет админу.
_BG_TASKS: dict = {}


def _spawn_bg(coro_factory, name: str):
    async def _runner():
        _fails = 0
        while True:
            try:
                await coro_factory()
                logging.error(f"⚠️ Фоновая задача {name} завершилась сама — перезапуск через 60с")
            except asyncio.CancelledError:
                raise
            except Exception as _e_bg:
                _fails += 1
                logging.exception(f"💥 Фоновая задача {name} упала ({_fails}): {_e_bg}")
                # Алертим только первые падения, чтобы не спамить при системном сбое
                if _fails <= 3:
                    try:
                        from common import notify_admin_error
                        await notify_admin_error(f"Фоновая задача {name} упала", _e_bg)
                    except Exception:
                        pass
            await asyncio.sleep(60)

    _t = asyncio.create_task(_runner())
    _BG_TASKS[name] = _t
    return _t


async def main():
    await _ensure_playwright_browser()
    await init_db()
    await handlers_user.register_info_command()
    await initialize_gpt_cards()
    from service_order_card import initialize as initialize_service_cards
    from payment_receipt import initialize as initialize_receipts
    await initialize_service_cards()
    await initialize_receipts()
    await load_prices_from_db()
    await load_miniapp_toggles()
    # HTTP-сервер (вебхуки оплаты + все мини-аппы) поднимаем СИНХРОННО и до
    # начала обычной работы. Раньше он уходил в отдельную задачу, которую
    # никто не ждал: если порт занят или FK_WEBHOOK_PORT задан не числом,
    # задача молча падала — бот продолжал отвечать в Telegram и выставлять
    # счета, но подтверждения оплаты до него уже не доходили, а мини-аппы не
    # открывались. Внешний аудит 29.09.2026, пункт №27.
    _http_runner = None
    for _try in range(1, 4):
        try:
            _http_runner = await setup_webhook_server()
            break
        except Exception as _e_http:
            logging.exception(f"💥 HTTP-сервер не поднялся (попытка {_try}/3): {_e_http}")
            if _try < 3:
                await asyncio.sleep(5)
                continue
            # Молча работать дальше нельзя: клиенты будут платить в пустоту.
            try:
                await bot.send_message(
                    ADMIN_ID,
                    "🚨 <b>HTTP-сервер не запустился</b>\n\n"
                    "Вебхуки FreeKassa и мини-приложения не работают — "
                    "оплаты не будут подтверждаться.\n"
                    f"Причина: <code>{type(_e_http).__name__}: {str(_e_http)[:200]}</code>\n\n"
                    "Проверь переменную FK_WEBHOOK_PORT и перезапусти деплой.",
                    parse_mode="HTML")
            except Exception:
                pass
            raise
    # Отчёт о заплатке описаний каталога (db.init_db → catalog_patch) — один раз.
    try:
        _cpn = await get_setting("catalog_patch_notify")
        if _cpn:
            await bot.send_message(ADMIN_ID, _cpn)
            from db import get_pool as _gp_cpn
            async with (await _gp_cpn()).acquire() as _c_cpn:
                await _c_cpn.execute("DELETE FROM settings WHERE key='catalog_patch_notify'")
    except Exception as _e_cpn:
        logging.warning(f"catalog patch notify: {_e_cpn}")
    _spawn_bg(cleanup_stale_generations_loop, "cleanup_stale_generations_loop")
    _spawn_bg(auto_recover_lost_videos_loop, "auto_recover_lost_videos_loop")
    _spawn_bg(fk_auto_check_loop, "fk_auto_check_loop")
    _spawn_bg(_memory_cleanup_loop, "_memory_cleanup_loop")
    _spawn_bg(credit_batches_loop, "credit_batches_loop")
    _spawn_bg(subscription_reminder_loop, "subscription_reminder_loop")
    _spawn_bg(reminders_loop, "reminders_loop")
    _spawn_bg(db_cleanup_loop, "db_cleanup_loop")
    _spawn_bg(gpt_codes_cleanup_loop, "gpt_codes_cleanup_loop")
    _spawn_bg(gpt_pool_audit_loop, "gpt_pool_audit_loop")
    _spawn_bg(gpt_orphans_loop, "gpt_orphans_loop")
    # Рассылка, убитая перезапуском, больше не пропадает молча: бот сам
    # напомнит и предложит дослать только тем, кто не получил.
    _spawn_bg(handlers_admin.broadcast_resume_notice, "broadcast_resume_notice")
    _spawn_bg(gpt_code_rechecker_loop, "gpt_code_rechecker_loop")
    _spawn_bg(gpt_dead_order_release_loop, "gpt_dead_order_release_loop")
    # «claimed» — активация идёт, а не прошла. Следим раз в минуту и
    # сообщаем, чем кончилось. Александр 01.10.2026.
    _spawn_bg(gpt_claimed_watch_loop, "gpt_claimed_watch_loop")
    # aichongz.top (9527 API): неясные и долгие заказы ChatGPT. 14.10.2026
    _spawn_bg(a9527_watch_loop, "a9527_watch_loop")
    _spawn_bg(_activation_jobs_cleanup_loop, "_activation_jobs_cleanup_loop")
    _spawn_bg(claude_codes_cleanup_loop, "claude_codes_cleanup_loop")
    _spawn_bg(claude_watch_loop, "claude_watch_loop")
    _spawn_bg(perplexity_codes_cleanup_loop, "perplexity_codes_cleanup_loop")
    _spawn_bg(coins_refund_loop, "coins_refund_loop")
    _spawn_bg(sms_numbers.poll_loop, "sms_poll_loop")
    _spawn_bg(platega.poll_loop, "platega_poll_loop")
    _spawn_bg(models_desc_refresh_loop, "models_desc_refresh_loop")
    _spawn_bg(_claude_job_results_cleanup_loop, "_claude_job_results_cleanup_loop")
    _spawn_bg(webgen_lost_jobs_loop, "webgen_lost_jobs_loop")
    _spawn_bg(admin_reports_loop, "admin_reports_loop")
    _spawn_bg(gpt_order_cards_loop, "gpt_order_cards_loop")
    from service_order_card import loop as service_cards_loop
    from payment_receipt import loop as receipts_loop
    _spawn_bg(service_cards_loop, "service_order_cards")
    _spawn_bg(receipts_loop, "payment_receipts")
    from background import scheduled_broadcast_loop
    _spawn_bg(scheduled_broadcast_loop, "scheduled_broadcast_loop")
    _spawn_bg(unpaid_reminder.unpaid_reminder_loop, "unpaid_reminder_loop")
    _spawn_bg(expired_reminder.expired_reminder_loop, "expired_reminder_loop")
    _spawn_bg(unfulfilled_reminder.unfulfilled_loop, "unfulfilled_loop")
    import referrals
    _spawn_bg(referrals.watch_loop, "referrals_watch_loop")
    from giftapi import client as gift_client
    from astravps import client as vps_client
    from background import astravps_loop, giftapi_stuck_orders_loop, giftapi_balance_alert_loop, giftapi_esim_loop
    if vps_client.ready:
        _spawn_bg(astravps_loop, "astravps_loop")
    if gift_client.ready or vps_client.ready:
        _spawn_bg(giftapi_stuck_orders_loop, "giftapi_stuck_orders_loop")
    if gift_client.ready:
        from background import giftapi_catalog_loop
        _spawn_bg(giftapi_catalog_loop, "giftapi_catalog_loop")
        _spawn_bg(giftapi_esim_loop, "giftapi_esim_loop")
        _spawn_bg(giftapi_balance_alert_loop, "giftapi_balance_alert_loop")
    # NS Gifts: инициализируем клиент и фоновые задачи

    if NSGIFTS_USER_ID and NSGIFTS_LOGIN and NSGIFTS_API_SECRET:
        from ns_gifts import NSGiftsClient
        rt.nsgifts_client = NSGiftsClient(
            user_id    = NSGIFTS_USER_ID,
            login      = NSGIFTS_LOGIN,
            password   = NSGIFTS_PASSWORD,
            api_secret = NSGIFTS_API_SECRET,
            # NSGIFTS_PROXY задан → весь трафик NS Gifts через прокси с фиксированным IP
            # (его один вносим в whitelist NS Gifts): не важно, на какой из 3 общих
            # Railway-IP сел контейнер — сайт всегда видит один адрес. Пусто → напрямую.
            proxy      = NSGIFTS_PROXY,
        )
        logging.info("✅ NS Gifts client initialized")
        _spawn_bg(nsgifts_balance_alert_loop, "nsgifts_balance_alert_loop")
        _spawn_bg(nsgifts_stuck_orders_loop, "nsgifts_stuck_orders_loop")
    else:
        logging.warning("⚠️  NS Gifts: env-переменные не заданы — App Store отключён")

    # Кнопка розыгрыша живёт в памяти процесса — после рестарта её надо
    # вернуть, иначе она молча пропадёт из меню до первого сохранения в панели.
    try:
        from common import giveaway_sync_button
        await giveaway_sync_button()
    except Exception as _e_gw:
        logging.warning(f"giveaway button on start: {_e_gw}")

    try:
        await dp.start_polling(bot)
    finally:
        # Корректно отпускаем порт, иначе перезапуск внутри того же
        # контейнера натыкается на «address already in use».
        if _http_runner is not None:
            try:
                await _http_runner.cleanup()
            except Exception as _e_cl:
                logging.warning(f"HTTP runner cleanup: {_e_cl}")


# ─── /myip — текущий исходящий IP сервера (Railway) ──────────────────────────

if __name__ == "__main__":
    asyncio.run(main())

