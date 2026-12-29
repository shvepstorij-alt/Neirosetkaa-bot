# -*- coding: utf-8 -*-
# Auto-split module "handlers_admin" — part of Neirosetkaa-bot (refactored from bot.py).
import asyncio, logging, os, re, uuid, base64, hashlib, hmac, json, time
import datetime
import datetime as _dt_tz
import time as _time_module
import asyncpg
import aiohttp
from aiohttp import web
import anthropic
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, ChatMemberUpdated, InlineKeyboardMarkup,
    InlineKeyboardButton, CallbackQuery,
    LabeledPrice, PreCheckoutQuery, BufferedInputFile,
    ReplyKeyboardMarkup, KeyboardButton, WebAppInfo
)
from aiogram.filters import ChatMemberUpdatedFilter, JOIN_TRANSITION, StateFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from config import (
    ADMIN_ID, ADMIN_SECRET, ANIM_MODELS, CREDIT_PACKS, DISABLED_MODELS, EDIT_MODELS,
    webapp_url,
    FAL_API_KEY, FK_ALLOWED_IPS, FK_API_KEY, FK_IP_CHECK_DISABLED, FK_SECRET1, FK_SECRET2,
    FK_SHOP_ID, FK_WEBHOOK_URL, IMAGE_MODELS, SHOP_CATALOG, VIDEO_MODELS, WEBAPP_BASE_URL, _BOT_TZ,
    bot, dp,
    CLAUDE_PROVIDERS, CLAUDE_PROVIDER_ORDER, CLAUDE_DEFAULT_PROVIDER, claude_provider_name,
    tg_name,
)
from states import (
    AdmPromoState, AdminEditState, AdminState,
)
from db import (
    add_credits, block_user, create_promo, deactivate_promo, get_credits, get_pool,
    get_setting, get_user, list_promos, log_event, set_setting, unblock_user,
    set_ref_premium, get_ref_premium, list_ref_premium, premium_ref_earned_this_month,
    count_claude_free_by_provider,
    set_partner, list_partners, partner_stats, partner_recent_orders,
    list_partner_rates, set_partner_rate, add_partner_payout, partner_prices,
    partner_clients, set_partner_promo, partner_promo_max,
    partner_markup_for_target,
    partners_overview, partner_payouts_list, partner_all_orders,
)
from keyboards import (
    _all_models_map, _btn_emoji_id, _section_label, kb_admin_panel, kb_balance_menu, kb_block_actions, kb_stat_menu,
    tg_emoji,
)
from common import (
    _who_user,
    _build_stat_text, _show_activity_page, _show_payments_page, _show_users_page, _nsg_usd_rate, fk_check_order_status, show_admin_panel,
    gpt_resend_activation,
)

@dp.message(F.text.startswith("/admin"), StateFilter("*"))
async def cmd_admin(message: Message, state: FSMContext):
    # Молчим на не-админов, как будто команды не существует
    if message.from_user.id != ADMIN_ID:
        return

    # Если задан ADMIN_SECRET - требуем вторичный токен: /admin <secret>
    if ADMIN_SECRET:
        parts = (message.text or "").split(maxsplit=1)
        provided = parts[1].strip() if len(parts) > 1 else ""
        if provided != ADMIN_SECRET:
            # Не раскрываем причину отказа
            return

    await state.clear()
    await show_admin_panel(message)



@dp.message(F.text.startswith("/test_fk"), StateFilter("*"))
async def cmd_test_fk(message: Message):
    """Диагностическая команда для админа - проверяет работу FK API.
    
    Использование:
    /test_fk           - проверить конфигурацию + последний pending заказ
    /test_fk ORDER_ID  - проверить конкретный orderId через FK API
    """
    if message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split(maxsplit=1)
    target_order_id = parts[1].strip() if len(parts) > 1 else None

    # 1. Проверка конфигурации
    config_lines = ["🔧 <b>FK Configuration</b>\n"]
    config_lines.append(f"FK_SHOP_ID: <code>{FK_SHOP_ID or '❌ НЕ ЗАДАН'}</code>")
    config_lines.append(f"FK_API_KEY: {'✅ задан' if FK_API_KEY else '❌ НЕ ЗАДАН'}")
    config_lines.append(f"FK_SECRET1: {'✅ задан' if FK_SECRET1 else '❌ НЕ ЗАДАН'}")
    config_lines.append(f"FK_SECRET2: {'✅ задан' if FK_SECRET2 else '❌ НЕ ЗАДАН'}")
    config_lines.append(f"FK_WEBHOOK_URL: <code>{FK_WEBHOOK_URL or '❌ не задан'}</code>")
    config_lines.append(f"FK_IP_CHECK: <code>{'disabled' if FK_IP_CHECK_DISABLED else 'enabled'}</code>")
    config_lines.append(f"Allowed IPs: <code>{', '.join(sorted(FK_ALLOWED_IPS))}</code>")

    await message.answer("\n".join(config_lines), parse_mode="HTML")

    # 2. Если orderId не указан - берём последний pending из БД
    if not target_order_id:
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT order_id, user_id, credits, amount_rub, status, created_at "
                    "FROM fk_orders ORDER BY created_at DESC LIMIT 1"
                )
            if row:
                target_order_id = row["order_id"]
                await message.answer(
                    f"📦 <b>Последний заказ в БД:</b>\n"
                    f"🆔 <code>{row['order_id']}</code>\n"
                    f"👤 user: {await _who_user(row['user_id'])}\n"
                    f"💵 amount: {row['amount_rub']}₽ ({row['credits']} кр)\n"
                    f"📊 status: <b>{row['status']}</b>\n"
                    f"⏰ created: {row['created_at']}\n\n"
                    f"<i>Проверяю его статус через FK API...</i>",
                    parse_mode="HTML"
                )
            else:
                await message.answer("❌ В БД нет заказов")
                return
        except Exception as e:
            await message.answer(f"❌ Ошибка чтения БД: <code>{e}</code>", parse_mode="HTML")
            return

    # 3. Проверяем через FK API
    try:
        result = await fk_check_order_status(target_order_id)
        if result is None:
            await message.answer(
                f"❌ <b>FK API ничего не вернул</b>\n\n"
                f"OrderId: <code>{target_order_id}</code>\n\n"
                f"Возможные причины:\n"
                f"• Заказ не существует в FK (не оплачен / не дошёл туда)\n"
                f"• FK_API_KEY неправильный\n"
                f"• Endpoint недоступен\n\n"
                f"Смотри Railway Logs для деталей.",
                parse_mode="HTML"
            )
        else:
            status = result.get("status")
            status_emoji = {"paid": "✅", "new": "⏳", "failed": "❌", "cancelled": "🚫"}.get(status, "❓")
            await message.answer(
                f"{status_emoji} <b>FK API ответил:</b>\n\n"
                f"OrderId: <code>{target_order_id}</code>\n"
                f"Статус FK: <b>{status}</b>\n"
                f"Сумма: {result.get('amount', '?')}\n"
                f"FK Internal ID: <code>{result.get('fk_order_id', '?')}</code>\n"
                f"Merchant ID FK: <code>{result.get('merchant_order_id', '?')}</code>",
                parse_mode="HTML"
            )
    except Exception as e:
        await message.answer(f"❌ Exception: <code>{type(e).__name__}: {e}</code>", parse_mode="HTML")


@dp.message(F.text.startswith("/audit_all"), StateFilter("*"))
async def cmd_audit_all(message: Message):
    """Массовый аудит: находит юзеров у которых баланс больше чем должен быть по истории.

    Формула ожидаемого баланса:
      initial = сумма всех начислений из credit_batches (purchase/free/referral/promo/admin)
      spent   = сумма всех списаний из generations
      expected = initial - spent
      diff    = current_balance - expected

    Если diff > 50 кредитов - подозрительно.
    """
    if message.from_user.id != ADMIN_ID:
        return

    await message.answer("🔍 Провожу аудит всех юзеров... Это займёт несколько секунд.")

    pool = await get_pool()
    async with pool.acquire() as conn:
        # Берём всех юзеров у кого баланс > 50 (остальные вряд ли пострадали)
        users = await conn.fetch("SELECT user_id, credits FROM users WHERE credits > 50 AND user_id != $1 ORDER BY credits DESC", ADMIN_ID)

        results = []
        for user in users:
            uid = user["user_id"]
            current_balance = user["credits"]

            # Остаток по АКТИВНЫМ партиям. ВАЖНО: credit_batches.credits_left уже
            # уменьшается при каждом списании (db.deduct), т.е. это и есть ожидаемый
            # баланс. Вычитать generations сверху нельзя — это двойной учёт трат.
            initial_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits_left), 0) AS total FROM credit_batches WHERE user_id = $1 AND (expires_at IS NULL OR expires_at > NOW())",
                uid
            )
            initial = int(initial_row["total"])

            # Потрачено на генерации
            spent_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits), 0) AS total FROM generations WHERE user_id = $1",
                uid
            )
            spent = int(spent_row["total"])

            expected = initial
            diff = current_balance - expected

            # Считаем только сильные расхождения (>50 кр - точно баг)
            if diff > 50:
                results.append({
                    "uid": uid,
                    "current": current_balance,
                    "expected": expected,
                    "diff": diff,
                    "initial": initial,
                    "spent": spent,
                })

    if not results:
        await message.answer("✅ Подозрительных балансов не найдено. Все юзеры в норме.")
        return

    # Сортируем по размеру переплаты (больше всего наверху)
    results.sort(key=lambda r: r["diff"], reverse=True)

    # Общая статистика
    total_excess = sum(r["diff"] for r in results)
    total_users = len(results)

    # Формируем отчёт
    text_lines = [
        f"🔴 <b>Найдено {total_users} юзеров с лишними кредитами</b>",
        f"💰 Общая переплата: <b>{total_excess} кр</b>",
        "",
        "<b>Топ подозрительных:</b>",
        ""
    ]

    # Показываем до 25 юзеров
    for i, r in enumerate(results[:25], 1):
        text_lines.append(
            f"<b>{i}.</b> <code>{r['uid']}</code>\n"
            f"   💳 Сейчас: <b>{r['current']}</b> кр\n"
            f"   ✅ Должно: {r['expected']} кр\n"
            f"   ⚠️ Лишних: <b>+{r['diff']}</b>"
        )

    if len(results) > 25:
        text_lines.append(f"\n<i>...и ещё {len(results) - 25} юзеров</i>")

    text_lines.append(
        f"\n\n<b>Что делать:</b>\n"
        f"• <code>/audit &lt;user_id&gt;</code> - посмотреть детали юзера\n"
        f"• <code>/setcredits &lt;user_id&gt; &lt;amount&gt;</code> - исправить баланс вручную\n"
        f"• <code>/fix_all_balances</code> - только отчёт, ничего не меняет\n"
        f"<i>Расхождение возможно из-за возвратов кредитов — сверяй по /audit перед правкой.</i>"
    )

    full_text = "\n\n".join(text_lines)
    # Telegram лимит 4096 - режем если надо
    if len(full_text) > 4000:
        full_text = full_text[:3990] + "\n...[обрезано]"

    await message.answer(full_text, parse_mode="HTML")


@dp.message(F.text.startswith("/fix_all_balances"), StateFilter("*"))
async def cmd_fix_all_balances(message: Message):
    """Массово исправляет балансы всех юзеров у которых баланс больше чем должен быть.
    Устанавливает реальный ожидаемый баланс (initial - spent).

    ВНИМАНИЕ: необратимая операция! Перед запуском лучше посмотреть /audit_all.
    """
    if message.from_user.id != ADMIN_ID:
        return

    # Требуем подтверждение: /fix_all_balances CONFIRM
    parts = (message.text or "").split()
    if len(parts) < 2 or parts[1].strip().upper() != "CONFIRM":
        await message.answer(
            "⚠️ <b>Массовое исправление балансов</b>\n\n"
            "Команда <b>только показывает</b> юзеров с расхождением баланса и партий. "
            "Автоматическое списание отключено — правь вручную через /setcredits.\n\n"
            "Чтобы получить отчёт, напиши:\n"
            "<code>/fix_all_balances CONFIRM</code>",
            parse_mode="HTML"
        )
        return

    await message.answer("🔧 Исправляю балансы... Это может занять минуту.")

    pool = await get_pool()
    fixed_count = 0
    total_removed = 0

    async with pool.acquire() as conn:
        users = await conn.fetch("SELECT user_id, credits FROM users WHERE credits > 50 AND user_id != $1", ADMIN_ID)

        for user in users:
            uid = user["user_id"]
            current = user["credits"]

            init_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits_left), 0) AS total FROM credit_batches WHERE user_id = $1 AND (expires_at IS NULL OR expires_at > NOW())",
                uid
            )
            spent_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits), 0) AS total FROM generations WHERE user_id = $1",
                uid
            )
            # credits_left уже за вычетом трат — второй раз вычитать generations нельзя.
            expected = int(init_row["total"])
            expected = max(0, expected)
            diff = current - expected

            if diff > 50:
                # НИЧЕГО НЕ МЕНЯЕМ: прежняя версия вычитала траты дважды и списывала
                # у клиентов оплаченные кредиты. Команда стала отчётом.
                fixed_count += 1
                total_removed += diff

    await message.answer(
        f"📋 <b>Отчёт (изменений НЕ вносилось)</b>\n\n"
        f"Юзеров с расхождением: <b>{fixed_count}</b>\n"
        f"Суммарное расхождение: <b>{total_removed} кр</b>\n\n"
        f"⚠️ Автоматическое списание отключено: расхождение бывает законным "
        f"(возвраты кредитов не создают партию). Проверяй каждого через "
        f"<code>/audit &lt;user_id&gt;</code> и правь вручную <code>/setcredits</code>.",
        parse_mode="HTML"
    )


@dp.message(F.text.startswith("/audit"), StateFilter("*"))
async def cmd_audit_user(message: Message):
    """Админская команда: показывает историю кредитов юзера.
    Использование: /audit <user_id>"""
    if message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].strip().lstrip("-").isdigit():
        await message.answer(
            "🔍 <b>Аудит кредитов юзера</b>\n\n"
            "Использование: <code>/audit &lt;user_id&gt;</code>",
            parse_mode="HTML"
        )
        return

    target_uid = int(parts[1])

    pool = await get_pool()
    async with pool.acquire() as conn:
        # Текущий баланс
        user_row = await conn.fetchrow("SELECT credits, created_at FROM users WHERE user_id=$1", target_uid)
        if not user_row:
            await message.answer(f"❌ Юзер {target_uid} не найден")
            return

        # История событий
        events = await conn.fetch(
            "SELECT kind, details, created_at FROM events "
            "WHERE user_id=$1 ORDER BY created_at DESC LIMIT 50",
            target_uid
        )
        # История генераций
        gens = await conn.fetch(
            "SELECT type, model, credits, created_at FROM generations "
            "WHERE user_id=$1 ORDER BY created_at DESC LIMIT 30",
            target_uid
        )

    # Считаем сумму refund_or_add из events
    total_refunds = 0
    refund_count = 0
    for ev in events:
        if ev["kind"] == "refund_or_add":
            details = ev["details"] or ""
            # Парсим "amount=109"
            try:
                amt = int(details.split("amount=")[1].split()[0])
                total_refunds += amt
                refund_count += 1
            except Exception:
                pass

    total_spent = sum(g["credits"] for g in gens)

    text = (
        f"🔍 <b>Аудит юзера {target_uid}</b>\n\n"
        f"💰 Текущий баланс: <b>{user_row['credits']} кр</b>\n"
        f"📅 Зарегистрирован: {user_row['created_at'].astimezone(_BOT_TZ).strftime('%d.%m.%Y %H:%M')}\n\n"
        f"📊 <b>Сводка:</b>\n"
        f"• Потрачено на генерации: {total_spent} кр ({len(gens)} шт за последние 30)\n"
        f"• Возвратов/начислений: {total_refunds} кр ({refund_count} событий)\n\n"
    )

    if refund_count > 3:
        text += f"⚠️ <b>МНОГО ВОЗВРАТОВ</b> - возможна подозрительная активность!\n\n"

    text += "<b>Последние события:</b>\n"
    for ev in events[:15]:
        ts = ev["created_at"].astimezone(_BOT_TZ).strftime("%d.%m %H:%M")
        text += f"<code>{ts}</code> {ev['kind']}: {(ev['details'] or '')[:50]}\n"

    text += "\n<b>Последние генерации:</b>\n"
    for g in gens[:10]:
        ts = g["created_at"].astimezone(_BOT_TZ).strftime("%d.%m %H:%M")
        text += f"<code>{ts}</code> {g['type']}/{g['model']}: -{g['credits']} кр\n"

    # Telegram max message = 4096 chars, режем если надо
    if len(text) > 4000:
        text = text[:3990] + "\n...[обрезано]"

    await message.answer(text, parse_mode="HTML")


@dp.message(F.text.startswith("/setcredits"), StateFilter("*"))
async def cmd_set_credits(message: Message):
    """Админская команда: установить баланс кредитов юзера на конкретное значение.
    Использование: /setcredits <user_id> <amount>"""
    if message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split()
    if len(parts) < 3:
        await message.answer(
            "💰 <b>Установка баланса юзера</b>\n\n"
            "Использование: <code>/setcredits &lt;user_id&gt; &lt;amount&gt;</code>\n"
            "Пример: <code>/setcredits 675546503 150</code> - поставить 150 кредитов",
            parse_mode="HTML"
        )
        return

    try:
        target_uid = int(parts[1])
        new_amount = int(parts[2])
    except ValueError:
        await message.answer("❌ Неверный формат. Должны быть числа.")
        return

    if new_amount < 0:
        await message.answer("❌ Баланс не может быть отрицательным")
        return

    pool = await get_pool()
    async with pool.acquire() as conn:
        # Получаем текущий баланс
        old_row = await conn.fetchrow("SELECT credits FROM users WHERE user_id=$1", target_uid)
        if not old_row:
            await message.answer(f"❌ Юзер {target_uid} не найден")
            return
        old_credits = old_row["credits"]

    # Правим баланс и партии кредитов одной согласованной операцией —
    # иначе партии сгорят ещё раз поверх ручной правки (аудит 29.09.2026, №19).
    from db import admin_set_balance
    _sync = await admin_set_balance(target_uid, new_amount)
    await log_event(target_uid, "admin_set_credits",
                    f"from={old_credits} to={new_amount} by_admin={message.from_user.id} "
                    f"batches_before={_sync.get('batches_before')} "
                    f"added={_sync.get('added')} taken={_sync.get('taken')}")
    await message.answer(
        f"✅ Баланс юзера <code>{target_uid}</code> изменён:\n"
        f"Было: <b>{old_credits} кр</b>\n"
        f"Стало: <b>{new_amount} кр</b>",
        parse_mode="HTML"
    )


@dp.message(F.text.startswith("/release_codes"), StateFilter("*"))
async def cmd_release_codes(message: Message):
    """Возвращает коды в пул (снимает пометку «использован»). Нужно, если бот ошибочно
    сжёг коды. Использование: /release_codes <gpt|claude|perplexity> <код1> <код2> ..."""
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 3:
        await message.answer(
            "♻️ <b>Возврат кодов в пул</b>\n\n"
            "Использование: <code>/release_codes &lt;gpt|claude|perplexity&gt; &lt;код1&gt; &lt;код2&gt; ...</code>\n"
            "Снимает пометку «использован», код снова свободен для активации.",
            parse_mode="HTML")
        return
    _svc = parts[1].lower()
    _tbl = {"gpt": "gpt_codes", "chatgpt": "gpt_codes",
            "claude": "claude_codes", "perplexity": "perplexity_codes"}.get(_svc)
    if not _tbl:
        await message.answer("Сервис: gpt / claude / perplexity")
        return
    _codes = [c.strip() for c in parts[2:] if c.strip()]
    _n_in = len(_codes)
    try:
        # aichongz: в пул — только подтверждённые сайтом свободными. 14.10.2026
        from common import _a9527_split_releasable
        _codes, _a9_skip = await _a9527_split_releasable(_tbl, _codes)
        pool = await get_pool()
        async with pool.acquire() as conn:
            if _tbl == "gpt_codes":
                _res = await conn.execute(
                    "UPDATE gpt_codes SET is_used=FALSE, used_by=NULL, used_at=NULL, order_id=NULL "
                    "WHERE code = ANY($1::text[])", _codes)
                await conn.execute(
                    "DELETE FROM settings WHERE key = ANY($1::text[])",
                    ["a9527:" + c.strip().upper() for c in _codes])
            elif _tbl == "claude_codes":
                _res = await conn.execute(
                    "UPDATE claude_codes SET is_used=FALSE, used_by=NULL, used_at=NULL, order_id=NULL, org_id=NULL "
                    "WHERE code = ANY($1::text[])", _codes)
            else:
                _res = await conn.execute(
                    "UPDATE perplexity_codes SET is_used=FALSE, used_by=NULL, used_at=NULL "
                    "WHERE code = ANY($1::text[])", _codes)
        _cnt = _res.split()[-1] if isinstance(_res, str) else "0"
        import html as _h_rc
        await message.answer(
            f"✅ Возвращено в пул: <b>{_cnt}</b> из {_n_in} код(ов) ({_svc}).\n"
            f"Теперь они снова свободны для активации."
            + (("\n\n⛔ Не вернул (aichongz не подтвердил «свободен»):\n"
                + "\n".join(f"• <code>{_h_rc.escape(c)}</code> — {_h_rc.escape(str(w))}"
                            for c, w in _a9_skip[:20]))
               if _a9_skip else ""),
            parse_mode="HTML")
    except Exception as _e:
        await message.answer(f"❌ Ошибка: {str(_e)[:200]}")


@dp.message(F.text.startswith("/subs_restore"), StateFilter("*"))
async def cmd_subs_restore(message: Message):
    """Восстанавливает (делает активными) все НЕистёкшие подписки клиента.
    Нужна, если старая дедупликация погасила разные тарифы того же сервиса
    (клиент активировал на разные аккаунты). Использование: /subs_restore <user_id>"""
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        await message.answer(
            "♻️ <b>Восстановление подписок клиента</b>\n\n"
            "Использование: <code>/subs_restore &lt;user_id&gt;</code>\n"
            "Делает активными все ещё не истёкшие подписки (которые были погашены).",
            parse_mode="HTML")
        return
    _uid = int(parts[1])
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            _res = await conn.execute(
                "UPDATE user_subscriptions SET is_active=TRUE "
                "WHERE user_id=$1 AND expires_at > NOW() AND is_active=FALSE",
                _uid)
        _cnt = _res.split()[-1] if _res else "0"
        await message.answer(
            f"✅ Восстановлено подписок: <b>{_cnt}</b> для клиента <code>{_uid}</code>.\n"
            "Пусть откроет «Мой профиль» — теперь видны все активные.",
            parse_mode="HTML")
    except Exception as _e:
        await message.answer(f"❌ Ошибка: {str(_e)[:200]}")


@dp.message(F.text.startswith("/falcheck"), StateFilter("*"))
async def cmd_falcheck(message: Message):
    """Проверка валидности FAL_API_KEY без траты кредитов.
    Пингует fal.ai статусом несуществующего запроса: авторизация проверяется
    ДО поиска запроса, поэтому битый ключ → 401/403, живой → 404/422."""
    if message.from_user.id != ADMIN_ID:
        return
    if not FAL_API_KEY:
        await message.answer(
            "🔴 <b>FAL_API_KEY не задан</b>\n\n"
            "Переменной нет в Railway Variables. Вся генерация на fal.ai не работает.",
            parse_mode="HTML"
        )
        return
    _tail = FAL_API_KEY[-4:] if len(FAL_API_KEY) >= 4 else "?"
    status_msg = await message.answer(f"🔍 Проверяю ключ …{_tail} на fal.ai…")
    check_url = "https://queue.fal.run/fal-ai/flux/dev/requests/falcheck-nonexistent-id/status"
    headers = {"Authorization": f"Key {FAL_API_KEY}"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.get(check_url, headers=headers) as r:
                code = r.status
                body = (await r.text())[:200]
        if code in (401, 403):
            await status_msg.edit_text(
                f"🔴 <b>Ключ НЕДЕЙСТВИТЕЛЕН</b> (…{_tail})\n\n"
                f"fal.ai вернул HTTP {code}. Ключ истёк, отозван или у аккаунта "
                f"закончился баланс.\n\n"
                f"Что делать:\n"
                f"1. https://fal.ai/dashboard/keys — проверь/создай ключ\n"
                f"2. https://fal.ai/dashboard/billing — проверь баланс\n"
                f"3. Обнови <code>FAL_API_KEY</code> в Railway Variables и передеплой",
                parse_mode="HTML", disable_web_page_preview=True
            )
        else:
            # Любой ответ кроме 401/403 значит, что авторизация прошла: fal.ai
            # проверяет ключ ДО метода/поиска запроса. 404/405/422/400 — ожидаемо
            # для тестового «пустого» запроса. Ключ живой.
            await status_msg.edit_text(
                f"🟢 <b>Ключ рабочий</b> (…{_tail})\n\n"
                f"Авторизация на fal.ai проходит (HTTP {code} — это нормально для "
                f"тестового запроса). Генерация работает.\n\n"
                f"Если клиенты всё равно видят ошибку — проверь баланс: "
                f"https://fal.ai/dashboard/billing",
                parse_mode="HTML", disable_web_page_preview=True
            )
    except Exception as _e:
        await status_msg.edit_text(
            f"⚠️ Не удалось достучаться до fal.ai: <code>{str(_e)[:200]}</code>\n\n"
            f"Это сетевая ошибка, не обязательно проблема ключа. Попробуй ещё раз.",
            parse_mode="HTML"
        )


@dp.message(F.text.startswith("/recover"), StateFilter("*"))
async def cmd_recover(message: Message):
    """Админская команда для ручного восстановления потерянного видео из fal.ai.
    Использование: /recover <request_id> [<target_user_id>]
    Если target_user_id не указан - видео отправится админу."""
    if message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "📹 <b>Восстановление видео с fal.ai</b>\n\n"
            "Использование:\n"
            "<code>/recover &lt;request_id&gt;</code> - отправит видео тебе\n"
            "<code>/recover &lt;request_id&gt; &lt;user_id&gt;</code> - отправит указанному юзеру\n\n"
            "<b>Где взять request_id:</b>\n"
            "1. https://fal.ai/dashboard → Latest generations\n"
            "2. Кликни на нужное видео\n"
            "3. В URL будет request_id (или скопируй из детального вида)",
            parse_mode="HTML"
        )
        return

    request_id = parts[1].strip()
    target_uid = int(parts[2]) if len(parts) >= 3 and parts[2].strip().isdigit() else message.from_user.id

    if not FAL_API_KEY:
        await message.answer("⚠️ FAL_API_KEY не задан.")
        return

    status_msg = await message.answer(f"🔍 Ищу видео <code>{request_id}</code>...", parse_mode="HTML")

    # Пробуем найти видео на разных известных endpoint'ах Kling
    # Все видео-модели бота на fal.ai (раньше — только три эндпоинта Kling:
    # видео Seedance, Wan, Grok, Gemini Omni и любой анимации найти было нельзя).
    from config import VIDEO_MODELS as _VMr, ANIM_MODELS as _AMr
    endpoints = []
    for _src in (_VMr, _AMr):
        for _mm in _src.values():
            _mid = _mm.get("model_id") or ""
            if _mm.get("api") == "fal" and _mid and _mid not in endpoints:
                endpoints.append(_mid)
    for _old in ("fal-ai/kling-video/v3/standard/text-to-video",):
        if _old not in endpoints:
            endpoints.append(_old)
    # fal хранит результат и по полному пути модели, и по пути приложения
    # (первые два сегмента: fal-ai/kling-video) — пробуем оба.
    for _ep in list(endpoints):
        _base = "/".join(_ep.split("/")[:2])
        if _base not in endpoints:
            endpoints.append(_base)
    headers = {"Authorization": f"Key {FAL_API_KEY}"}
    vid_url = None
    found_endpoint = None

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as s:
        for ep in endpoints:
            # Правильный URL результата (без /response на конце, по актуальной доке fal.ai)
            result_url = f"https://queue.fal.run/{ep}/requests/{request_id}"
            try:
                async with s.get(result_url, headers=headers) as r:
                    if r.status == 200 and r.content_type and "json" in r.content_type:
                        rd = await r.json()
                        video = rd.get("video")
                        if isinstance(video, dict):
                            vid_url = video.get("url")
                        elif isinstance(video, str):
                            vid_url = video
                        if not vid_url:
                            vid_url = rd.get("video_url")
                        if vid_url:
                            found_endpoint = ep
                            break
            except Exception as e:
                logging.debug(f"recover: endpoint {ep} check failed: {e}")

    if not vid_url:
        await status_msg.edit_text(
            f"❌ Не нашёл видео с request_id <code>{request_id}</code>\n\n"
            f"Проверь ID в fal.ai dashboard. Возможно оно уже удалено (fal.ai хранит результаты ограниченное время).",
            parse_mode="HTML"
        )
        return

    await status_msg.edit_text(f"📥 Нашёл на <code>{found_endpoint}</code>, скачиваю...", parse_mode="HTML")

    # Скачиваем с retry
    vid_bytes = None
    for attempt in range(1, 4):
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as dl:
                async with dl.get(vid_url) as vr:
                    if vr.status == 200:
                        vid_bytes = await vr.read()
                        if len(vid_bytes) > 10000:
                            break
        except Exception as e:
            logging.warning(f"recover download attempt {attempt}/3 failed: {e}")
            await asyncio.sleep(2 * attempt)

    if not vid_bytes or len(vid_bytes) < 10000:
        await status_msg.edit_text(f"❌ Не удалось скачать видео по URL. Попробуй позже.")
        return

    size_mb = len(vid_bytes) / 1024 / 1024

    # Отправляем юзеру
    try:
        await bot.send_video(
            chat_id=target_uid,
            video=BufferedInputFile(vid_bytes, "recovered.mp4"),
            caption=(
                f"🎬 Восстановленное видео\n"
                f"(генерация, которая зависла - администратор вручную её забрал)"
            ),
            supports_streaming=True,
        )
        if size_mb < 48:
            await bot.send_document(
                chat_id=target_uid,
                document=BufferedInputFile(vid_bytes, f"recovered_{request_id[:8]}.mp4"),
                caption="📁 Оригинал без сжатия",
                disable_content_type_detection=True,
            )
        await status_msg.edit_text(
            f"✅ Видео отправлено юзеру <code>{target_uid}</code>\n"
            f"📦 Размер: {size_mb:.1f} MB\n"
            f"🔧 Endpoint: <code>{found_endpoint}</code>",
            parse_mode="HTML"
        )
    except Exception as send_err:
        logging.error(f"recover send_video failed: {send_err}")
        await status_msg.edit_text(f"⚠️ Видео скачал ({size_mb:.1f} MB), но отправить не смог: {str(send_err)[:200]}")


@dp.message(F.text.contains("Админ панель"), StateFilter("*"))
async def reply_admin(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await message.answer("❌ Нет доступа")
        return
    await state.clear()
    await show_admin_panel(message)


@dp.message(F.text.in_({"🧠 Сообщество", "/community"}), StateFilter("*"))
async def reply_community(message: Message, state: FSMContext):
    """Открывает сообщество инлайн-кнопкой (reply-кнопка не передаёт initData)."""
    from community import open_message
    await state.clear()
    await open_message(message)


# ─── Меню выбора периода статистики ──────────────────────

# ─── Папка "Аналитика" (Топ моделей / Топ юзеров / Активность / Пользователи) ──

@dp.callback_query(F.data == "adm_analytics_menu")
async def adm_analytics_menu_handler(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔥 Топ моделей",   callback_data="adm_popular"),
         InlineKeyboardButton(text="👑 Топ юзеров",    callback_data="adm_top_users")],
        [InlineKeyboardButton(text="📈 Активность",    callback_data="adm_activity"),
         InlineKeyboardButton(text="👤 Пользователи",  callback_data="adm_users")],
        [InlineKeyboardButton(text="◀️ Панель",        callback_data="adm_back")],
    ])
    try:
        await cb.message.edit_text(
            "📁 <b>Аналитика</b>\n\nВыбери раздел:",
            reply_markup=kb, parse_mode="HTML"
        )
    except Exception:
        await cb.message.answer(
            "📁 <b>Аналитика</b>\n\nВыбери раздел:",
            reply_markup=kb, parse_mode="HTML"
        )
    await cb.answer()


@dp.callback_query(F.data == "adm_stat_menu")
async def adm_stat_menu_handler(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    try:
        await cb.message.edit_text(
            "📊 <b>Статистика</b>\n\nВыбери период:",
            reply_markup=kb_stat_menu(), parse_mode="HTML"
        )
    except Exception:
        await cb.message.answer(
            "📊 <b>Статистика</b>\n\nВыбери период:",
            reply_markup=kb_stat_menu(), parse_mode="HTML"
        )
    await cb.answer()


@dp.callback_query(F.data == "adm_stat_day")
async def adm_stat_day(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    pool = await get_pool()
    async with pool.acquire() as conn:
        text = await _build_stat_text(conn, "CURRENT_DATE", "сегодня")
    back_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="adm_stat_menu")]])
    await cb.message.answer(text, reply_markup=back_kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "adm_stat_week")
async def adm_stat_week(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    pool = await get_pool()
    async with pool.acquire() as conn:
        text = await _build_stat_text(conn, "NOW() - INTERVAL '7 days'", "7 дней")
        # Дополняем разбивкой по дням
        by_day = await conn.fetch(
            "SELECT DATE(created_at), COUNT(*) FROM generations "
            "WHERE created_at >= NOW() - INTERVAL '7 days' GROUP BY DATE(created_at) ORDER BY 1"
        )
    by_day_text = "\n".join([f"  {r[0]}: {r[1]} ген." for r in by_day]) or "  нет данных"
    text += f"\n\n<b>По дням:</b>\n{by_day_text}"
    back_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="adm_stat_menu")]])
    await cb.message.answer(text, reply_markup=back_kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "adm_stat_month")
async def adm_stat_month(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    pool = await get_pool()
    async with pool.acquire() as conn:
        text = await _build_stat_text(conn, "NOW() - INTERVAL '30 days'", "30 дней")
        by_week = await conn.fetch(
            "SELECT DATE_TRUNC('week', created_at)::date, COUNT(*) FROM generations "
            "WHERE created_at >= NOW() - INTERVAL '30 days' GROUP BY 1 ORDER BY 1"
        )
    week_text = "\n".join([f"  Неделя с {r[0]}: {r[1]} ген." for r in by_week]) or "  нет данных"
    text += f"\n\n<b>По неделям:</b>\n{week_text}"
    back_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data="adm_stat_menu")]])
    await cb.message.answer(text, reply_markup=back_kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "adm_stat_pick")
async def adm_stat_pick(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await state.set_state(AdminState.waiting_stat_date)
    await cb.message.answer(
        "📅 <b>Введи дату</b> в формате <code>ДД.ММ.ГГГГ</code>\n\nНапример: <code>28.05.2026</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="❌ Отмена", callback_data="adm_stat_menu")
        ]])
    )
    await cb.answer()


@dp.message(StateFilter(AdminState.waiting_stat_date))
async def adm_stat_date_input(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    import datetime as _dt
    raw = (message.text or "").strip()
    try:
        dt = _dt.datetime.strptime(raw, "%d.%m.%Y").date()
    except ValueError:
        await message.answer(
            "❌ Неверный формат. Введи дату как <code>ДД.ММ.ГГГГ</code>, например <code>28.05.2026</code>",
            parse_mode="HTML"
        )
        return
    await state.clear()
    since_sql = f"'{dt.isoformat()}'::date"
    until_sql = f"'{dt.isoformat()}'::date + INTERVAL '1 day'"
    pool = await get_pool()
    async with pool.acquire() as conn:
        new_users = await conn.fetchval(
            f"SELECT COUNT(*) FROM users WHERE created_at >= {since_sql} AND created_at < {until_sql}"
        ) or 0
        row = await conn.fetchrow(
            f"SELECT COUNT(*), COALESCE(SUM(credits),0) FROM generations "
            f"WHERE created_at >= {since_sql} AND created_at < {until_sql}"
        )
        gens, credits_used = row[0] or 0, row[1] or 0
        row2 = await conn.fetchrow(
            f"SELECT COUNT(*), COALESCE(SUM(amount_rub),0) FROM payments "
            f"WHERE created_at >= {since_sql} AND created_at < {until_sql}"
        )
        pays, revenue = row2[0] or 0, row2[1] or 0
        by_type = await conn.fetch(
            f"SELECT type, COUNT(*) FROM generations "
            f"WHERE created_at >= {since_sql} AND created_at < {until_sql} GROUP BY type"
        )
        cr_row = await conn.fetchrow(
            f"SELECT COUNT(*), COALESCE(SUM(amount_rub),0) FROM fk_orders "
            f"WHERE status='paid' AND (pack NOT LIKE 'shop:%' OR pack IS NULL) "
            f"AND paid_at >= {since_sql} AND paid_at < {until_sql}"
        )
        sh_row = await conn.fetchrow(
            f"SELECT COUNT(*), COALESCE(SUM(amount_rub),0) FROM fk_orders "
            f"WHERE status='paid' AND pack LIKE 'shop:%' "
            f"AND paid_at >= {since_sql} AND paid_at < {until_sql}"
        )
        shop_detail = await conn.fetch(
            f"SELECT pack, COUNT(*) as cnt, COALESCE(SUM(amount_rub),0) as revenue "
            f"FROM fk_orders WHERE status='paid' AND pack LIKE 'shop:%' "
            f"AND paid_at >= {since_sql} AND paid_at < {until_sql} "
            f"GROUP BY pack ORDER BY cnt DESC"
        )
    by_type_text = "\n".join([f"  • {r[0]}: {r[1]} шт" for r in by_type]) or "  нет данных"
    cr_n, cr_sum = cr_row[0] or 0, cr_row[1] or 0
    sh_n, sh_sum = sh_row[0] or 0, sh_row[1] or 0

    shop_by_svc: dict = {}
    for r in shop_detail:
        pack = r["pack"] or ""
        parts = pack.split(":")
        svc_key = parts[1] if len(parts) > 1 else pack
        svc = SHOP_CATALOG.get(svc_key, {})
        svc_name = f"{svc.get('emoji','')}{svc.get('name', svc_key)}".strip()
        if svc_name not in shop_by_svc:
            shop_by_svc[svc_name] = {"cnt": 0, "rev": 0}
        shop_by_svc[svc_name]["cnt"] += r["cnt"]
        shop_by_svc[svc_name]["rev"] += r["revenue"]

    shop_detail_text = ""
    if shop_by_svc:
        shop_detail_text = "\n" + "\n".join(
            f"    • {name}: <b>{d['cnt']} шт · {d['rev']}₽</b>"
            for name, d in shop_by_svc.items()
        )

    label = dt.strftime("%d.%m.%Y")
    text = (
        f"📊 <b>Статистика за {label}</b>\n\n"
        f"🆕 Новых пользователей: <b>{new_users}</b>\n"
        f"🎨 Генераций: <b>{gens}</b>\n"
        f"💸 Кредитов потрачено: <b>{credits_used}</b>\n"
        f"💳 Оплат: <b>{pays}</b>\n"
        f"💰 Выручка: <b>{revenue}₽</b>\n"
        f"  ├ 💳 Кредиты: <b>{cr_n} шт · {cr_sum}₽</b>\n"
        f"  └ 🛍 Магазин: <b>{sh_n} шт · {sh_sum}₽</b>"
        + shop_detail_text + "\n\n"
        f"<b>По типу генераций:</b>\n{by_type_text}"
    )
    back_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔎 Другой день", callback_data="adm_stat_pick")],
        [InlineKeyboardButton(text="◀️ Назад", callback_data="adm_stat_menu")],
    ])
    await message.answer(text, reply_markup=back_kb, parse_mode="HTML")


# ══════════════════════════════════════════════════════════
#  УПРАВЛЕНИЕ БАЛАНСАМИ КЛИЕНТОВ (админ)
# ══════════════════════════════════════════════════════════

@dp.callback_query(F.data == "adm_balance_menu")
async def adm_balance_menu(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await cb.message.edit_text(
        "💳 <b>Управление балансами</b>\n\n"
        "🔍 <b>Аудит всех</b> - найдёт юзеров с завышенным балансом\n"
        "👤 <b>Аудит юзера</b> - детали по конкретному ID\n"
        "✏️ <b>Установить баланс</b> - точное значение\n"
        "➖ <b>Снять кредиты</b> - отнять у клиента\n"
        "🔧 <b>Исправить все</b> - массовый фикс по формуле (начислено − потрачено)",
        reply_markup=kb_balance_menu(),
        parse_mode="HTML"
    )
    await cb.answer()


@dp.callback_query(F.data == "adm_back")
async def adm_back_to_panel(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer()
        return
    try:
        await cb.message.edit_text(
            "🛠 <b>Админ-панель</b>\n\nВыбери действие:",
            reply_markup=kb_admin_panel(),
            parse_mode="HTML"
        )
    except Exception:
        await cb.message.answer(
            "🛠 <b>Админ-панель</b>\n\nВыбери действие:",
            reply_markup=kb_admin_panel(),
            parse_mode="HTML"
        )
    await cb.answer()


# ── Аудит всех юзеров ─────────────────────────────────────
@dp.callback_query(F.data == "adm_bal_audit_all")
async def adm_bal_audit_all(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await cb.answer("🔍 Провожу аудит...")
    await cb.message.edit_text("🔍 Провожу аудит всех юзеров... Это займёт несколько секунд.")

    pool = await get_pool()
    async with pool.acquire() as conn:
        users = await conn.fetch("SELECT user_id, credits FROM users WHERE credits > 50 AND user_id != $1 ORDER BY credits DESC", ADMIN_ID)
        results = []
        for user in users:
            uid = user["user_id"]
            current = user["credits"]
            init_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits_left), 0) AS total FROM credit_batches WHERE user_id = $1 AND (expires_at IS NULL OR expires_at > NOW())", uid
            )
            spent_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits), 0) AS total FROM generations WHERE user_id = $1", uid
            )
            expected = int(init_row["total"]) - int(spent_row["total"])
            diff = current - expected
            if diff > 50:
                results.append({"uid": uid, "current": current, "expected": expected, "diff": diff})

    if not results:
        await cb.message.edit_text(
            "✅ <b>Подозрительных балансов не найдено</b>\n\nВсе юзеры в норме.",
            reply_markup=kb_balance_menu(),
            parse_mode="HTML"
        )
        return

    results.sort(key=lambda r: r["diff"], reverse=True)
    total_excess = sum(r["diff"] for r in results)

    lines = [
        f"🔴 <b>Найдено {len(results)} юзеров с лишними кредитами</b>",
        f"💰 Общая переплата: <b>{total_excess} кр</b>",
        "",
        "<b>Топ подозрительных:</b>",
        ""
    ]
    for i, r in enumerate(results[:25], 1):
        lines.append(
            f"<b>{i}.</b> <code>{r['uid']}</code>\n"
            f"   💳 Сейчас: <b>{r['current']}</b> кр\n"
            f"   ✅ Должно: {r['expected']} кр\n"
            f"   ⚠️ Лишних: <b>+{r['diff']}</b>"
        )
    if len(results) > 25:
        lines.append(f"\n<i>...и ещё {len(results) - 25} юзеров</i>")

    full_text = "\n\n".join(lines)
    if len(full_text) > 4000:
        full_text = full_text[:3990] + "\n...[обрезано]"

    await cb.message.edit_text(full_text, reply_markup=kb_balance_menu(), parse_mode="HTML")


# ── Аудит одного юзера ────────────────────────────────────
@dp.callback_query(F.data == "adm_bal_audit_one")
async def adm_bal_audit_one_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.set_state(AdminState.waiting_balance_uid)
    await state.update_data(balance_action="audit")
    await cb.message.edit_text(
        "👤 <b>Аудит юзера</b>\n\nВведи Telegram ID пользователя:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_balance_menu")]
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


# ── Установить баланс ─────────────────────────────────────
@dp.callback_query(F.data == "adm_bal_set")
async def adm_bal_set_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.set_state(AdminState.waiting_balance_uid)
    await state.update_data(balance_action="set")
    await cb.message.edit_text(
        "✏️ <b>Установить баланс</b>\n\nВведи Telegram ID пользователя:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_balance_menu")]
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


# ── Снять кредиты ─────────────────────────────────────────
@dp.callback_query(F.data == "adm_bal_deduct")
async def adm_bal_deduct_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.set_state(AdminState.waiting_balance_uid)
    await state.update_data(balance_action="deduct")
    await cb.message.edit_text(
        "➖ <b>Снять кредиты</b>\n\nВведи Telegram ID пользователя:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_balance_menu")]
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


# ── Обработчик ввода UID (общий для 3 операций) ───────────
@dp.message(AdminState.waiting_balance_uid)
async def adm_bal_got_uid(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    txt = (message.text or "").strip()
    try:
        target_uid = int(txt)
    except ValueError:
        await message.answer(f"⛔ <code>{txt}</code> - не числовой ID", parse_mode="HTML")
        return

    data = await state.get_data()
    action = data.get("balance_action", "audit")

    pool = await get_pool()
    async with pool.acquire() as conn:
        user_row = await conn.fetchrow("SELECT credits, created_at FROM users WHERE user_id=$1", target_uid)
        if not user_row:
            await message.answer(f"❌ Юзер <code>{target_uid}</code> не найден в БД", parse_mode="HTML",
                                  reply_markup=kb_balance_menu())
            await state.clear()
            return

        current = user_row["credits"]
        init_row = await conn.fetchrow(
            "SELECT COALESCE(SUM(credits_left), 0) AS total FROM credit_batches WHERE user_id = $1 AND (expires_at IS NULL OR expires_at > NOW())", target_uid
        )
        spent_row = await conn.fetchrow(
            "SELECT COALESCE(SUM(credits), 0) AS total FROM generations WHERE user_id = $1", target_uid
        )
        expected = int(init_row["total"]) - int(spent_row["total"])
        gens_count = await conn.fetchval(
            "SELECT COUNT(*) FROM generations WHERE user_id = $1", target_uid
        )
        purchases_count = await conn.fetchval(
            "SELECT COUNT(*) FROM credit_batches WHERE user_id = $1 AND source = 'purchase'", target_uid
        )

    diff = current - expected

    info = (
        f"👤 <b>Юзер {target_uid}</b>\n"
        f"📅 Зарегистрирован: {user_row['created_at'].strftime('%d.%m.%Y')}\n\n"
        f"💰 Текущий баланс: <b>{current} кр</b>\n"
        f"📥 Начислено всего: {int(init_row['total'])} кр\n"
        f"📤 Потрачено на генерации: {int(spent_row['total'])} кр ({gens_count} шт)\n"
        f"🛒 Покупок: {purchases_count}\n"
        f"🎯 Должно быть: <b>{expected} кр</b>\n"
    )

    if diff > 50:
        info += f"\n⚠️ <b>Переплата: +{diff} кр</b>"
    elif diff < -50:
        info += f"\n⚠️ <b>Недостача: {diff} кр</b>"
    else:
        info += f"\n✅ Баланс в норме (расхождение {diff} кр)"

    if action == "audit":
        # Показали - и хватит, возвращаемся в меню
        await state.clear()
        await message.answer(info, reply_markup=kb_balance_menu(), parse_mode="HTML")
        return

    # Для set/deduct сохраняем UID и спрашиваем сумму
    await state.update_data(target_uid=target_uid, current_balance=current, expected_balance=expected)

    if action == "set":
        await state.set_state(AdminState.waiting_balance_set)
        await message.answer(
            info + f"\n\n✏️ <b>Сколько поставить?</b>\n"
                   f"Введи число (рекомендуется <b>{max(0, expected)} кр</b> - правильный баланс)",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_balance_menu")]
            ]),
            parse_mode="HTML"
        )
    elif action == "deduct":
        recommended_deduct = max(0, diff) if diff > 0 else 0
        await state.set_state(AdminState.waiting_balance_deduct)
        await message.answer(
            info + f"\n\n➖ <b>Сколько снять?</b>\n"
                   f"Введи число"
                   + (f" (рекомендуется <b>{recommended_deduct} кр</b> - удалит переплату)" if recommended_deduct else ""),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_balance_menu")]
            ]),
            parse_mode="HTML"
        )


# ── Установка нового баланса ──────────────────────────────
@dp.message(AdminState.waiting_balance_set)
async def adm_bal_set_confirm(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    txt = (message.text or "").strip()
    try:
        new_balance = int(txt)
    except ValueError:
        await message.answer(f"⛔ <code>{txt}</code> - не число", parse_mode="HTML")
        return
    if new_balance < 0:
        await message.answer("❌ Баланс не может быть отрицательным")
        return

    data = await state.get_data()
    target_uid = data.get("target_uid")
    old_balance = data.get("current_balance", 0)

    # Правим баланс И партии кредитов одной операцией: раньше здесь менялся
    # только users.credits, а партии оставались нетронутыми и позже сгорали
    # ещё раз, съедая уже купленные клиентом кредиты.
    # Внешний аудит 29.09.2026, пункт №19.
    from db import admin_set_balance
    _sync = await admin_set_balance(target_uid, new_balance)
    if _sync.get("error") == "no_user":
        await message.answer("⛔ Такого клиента нет в базе")
        return
    await log_event(target_uid, "admin_set_credits",
                    f"from={old_balance} to={new_balance} by_admin={message.from_user.id} "
                    f"batches_before={_sync.get('batches_before')} "
                    f"added={_sync.get('added')} taken={_sync.get('taken')}")

    await state.clear()
    await message.answer(
        f"✅ <b>Баланс обновлён</b>\n\n"
        f"👤 {await _who_user(target_uid)}\n"
        f"Было: <b>{old_balance} кр</b>\n"
        f"Стало: <b>{new_balance} кр</b>\n"
        f"Разница: <b>{new_balance - old_balance:+d} кр</b>",
        reply_markup=kb_balance_menu(),
        parse_mode="HTML"
    )


# ── Снятие кредитов ───────────────────────────────────────
@dp.message(AdminState.waiting_balance_deduct)
async def adm_bal_deduct_confirm(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    txt = (message.text or "").strip()
    try:
        amount = int(txt)
    except ValueError:
        await message.answer(f"⛔ <code>{txt}</code> - не число", parse_mode="HTML")
        return
    if amount <= 0:
        await message.answer("❌ Сумма должна быть положительной")
        return

    data = await state.get_data()
    target_uid = data.get("target_uid")
    _shown_balance = data.get("current_balance", 0)   # только для текста

    # Считаем «снять N», а не «поставить X». Баланс в FSM записан в момент
    # открытия карточки: пока владелец набирал число, клиент мог купить
    # пакет — и абсолютная цель стирала эту покупку вместе с партией.
    # Повторный внешний аудит 29.09.2026, пункт №19.
    from db import admin_deduct_balance
    _sync = await admin_deduct_balance(target_uid, amount)
    if _sync.get("error"):
        await message.answer("⛔ Такого клиента нет в базе")
        return
    old_balance = int(_sync.get("before", _shown_balance) or 0)
    new_balance = int(_sync.get("after", old_balance) or 0)
    await log_event(target_uid, "admin_deduct_credits",
                    f"from={old_balance} to={new_balance} amount={amount} "
                    f"by_admin={message.from_user.id} "
                    f"batches_before={_sync.get('batches_before')} taken={_sync.get('taken')}")

    await state.clear()
    actual_deducted = old_balance - new_balance
    _stale = (int(_shown_balance or 0) != old_balance)
    await message.answer(
        f"✅ <b>Кредиты сняты</b>\n\n"
        f"👤 {await _who_user(target_uid)}\n"
        f"Было: <b>{old_balance} кр</b>\n"
        f"Запросил снять: {amount} кр\n"
        f"Снято: <b>{actual_deducted} кр</b>\n"
        f"Стало: <b>{new_balance} кр</b>"
        + (f"\n\n<i>ℹ️ Снято меньше т.к. баланс не уходит в минус</i>"
           if actual_deducted < amount else "")
        + (f"\n\n<i>ℹ️ На экране было {int(_shown_balance or 0)} кр — баланс "
           f"изменился, пока ты вводил сумму. Снял от актуального.</i>"
           if _stale else ""),
        reply_markup=kb_balance_menu(),
        parse_mode="HTML"
    )


# ── Массовый фикс всех балансов ───────────────────────────
@dp.callback_query(F.data == "adm_bal_fix_all")
async def adm_bal_fix_all_confirm(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    # Сначала показываем превью - сколько юзеров затронет
    pool = await get_pool()
    async with pool.acquire() as conn:
        users = await conn.fetch("SELECT user_id, credits FROM users WHERE credits > 50 AND user_id != $1", ADMIN_ID)
        to_fix = []
        for user in users:
            uid = user["user_id"]
            current = user["credits"]
            init_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits_left), 0) AS total FROM credit_batches WHERE user_id = $1 AND (expires_at IS NULL OR expires_at > NOW())", uid
            )
            spent_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits), 0) AS total FROM generations WHERE user_id = $1", uid
            )
            # credits_left уже уменьшен на все списания (db.deduct) — вычитать
            # generations второй раз нельзя, это двойной учёт трат.
            expected = max(0, int(init_row["total"]))
            if current - expected > 50:
                to_fix.append({"uid": uid, "current": current, "expected": expected})

    if not to_fix:
        await cb.message.edit_text(
            "✅ Нечего исправлять - все балансы в норме.",
            reply_markup=kb_balance_menu()
        )
        await cb.answer()
        return

    total_remove = sum(r["current"] - r["expected"] for r in to_fix)

    await cb.message.edit_text(
        f"🔧 <b>Массовое исправление балансов</b>\n\n"
        f"Будет исправлено юзеров: <b>{len(to_fix)}</b>\n"
        f"Будет удалено кредитов: <b>{total_remove}</b>\n\n"
        f"⚠️ Массовое авто-исправление ОТКЛЮЧЕНО: расхождение бывает законным "
        f"(возвраты кредитов не создают партию), и прежняя версия списывала у клиентов "
        f"оплаченные кредиты.\n\n"
        f"Проверь каждого через <code>/audit &lt;user_id&gt;</code> и правь вручную "
        f"<code>/setcredits</code>.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_balance_menu")],
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


@dp.callback_query(F.data == "adm_bal_fix_all_do")
async def adm_bal_fix_all_do(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await cb.answer("Исправляю...")
    await cb.message.edit_text("🔧 Исправляю балансы...")

    pool = await get_pool()
    fixed_count = 0
    total_removed = 0
    async with pool.acquire() as conn:
        users = await conn.fetch("SELECT user_id, credits FROM users WHERE credits > 50 AND user_id != $1", ADMIN_ID)
        for user in users:
            uid = user["user_id"]
            current = user["credits"]
            init_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits_left), 0) AS total FROM credit_batches WHERE user_id = $1 AND (expires_at IS NULL OR expires_at > NOW())", uid
            )
            spent_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(credits), 0) AS total FROM generations WHERE user_id = $1", uid
            )
            expected = max(0, int(init_row["total"]))
            diff = current - expected
            if diff > 50:
                # НИЧЕГО НЕ МЕНЯЕМ — только считаем расхождение (см. комментарий выше).
                fixed_count += 1
                total_removed += diff

    await cb.message.edit_text(
        f"📋 <b>Отчёт (изменений НЕ вносилось)</b>\n\n"
        f"Юзеров с расхождением: <b>{fixed_count}</b>\n"
        f"Суммарное расхождение: <b>{total_removed} кр</b>\n\n"
        f"Авто-списание отключено — правь вручную через /setcredits.",
        reply_markup=kb_balance_menu(),
        parse_mode="HTML"
    )


# ══════════════════════════════════════════════════════════
#  КОНЕЦ: УПРАВЛЕНИЕ БАЛАНСАМИ
# ══════════════════════════════════════════════════════════


@dp.message(F.text.startswith("/refresh_desc"), StateFilter("*"))
async def cmd_refresh_desc(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(
        "♻️ Готовлю описания из проверенного снимка официальных источников.\n"
        "Дата проверки и неподтверждённые соответствия будут указаны в сводке. Это не новый веб-поиск.")
    try:
        from models_refresh import refresh_all_descriptions
        summary = await refresh_all_descriptions(notify=False)
        await message.answer(summary, parse_mode="HTML")
    except Exception as e:
        await message.answer(f"❌ Этап: подготовка описаний. Тип ошибки: {type(e).__name__}. Описания не опубликованы; проверьте журнал сервиса.")


@dp.message(F.text.startswith("/apply_desc"), StateFilter("*"))
async def cmd_apply_desc(message: Message, state: FSMContext):
    """Применяет подготовленный комплект описаний из desc_data.py БЕЗ Anthropic API.
    Описание сервиса пишется по ключу; описание тарифа — только при совпадении имени."""
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer("📝 Применяю подготовленные описания (без обращения к API)…")
    try:
        from catalog_maintenance import apply_reviewed_catalog
        from catalog_descriptions import CHECKED_DATE, describe
        from config import SHOP_CATALOG
        from db import get_pool
        pool = await get_pool()
        async with pool.acquire() as conn:
            await apply_reviewed_catalog(conn, SHOP_CATALOG, force=True)
        pending = sum(describe(k,svc.get("name",""),p.get("name",""))["status"] == "needs_confirmation"
                      for k,svc in SHOP_CATALOG.items() for p in svc.get("plans",[]))
        await message.answer(
            f"✅ Описания из снимка {CHECKED_DATE} применены.\n"
            f"Сервисов: {len(SHOP_CATALOG)}. Тарифов с неподтверждённым соответствием: {pending}.\n"
            "Цены, названия и идентификаторы товаров не изменены. Это не новая интернет-проверка.")
    except Exception as e:
        await message.answer(f"❌ Этап: применение описаний. Запись не завершена; тип ошибки: {type(e).__name__}. Подробности в журнале сервиса.")


# ─── Антиспам: результат ввода редактирует сообщение-подсказку ──
async def _adm_remember(cb, state):
    """Запомнить сообщение-панель, чтобы ответ на ввод редактировал его, а не слал новое."""
    try:
        await state.update_data(_adm_pmid=cb.message.message_id, _adm_pchat=cb.message.chat.id)
    except Exception:
        pass


async def _adm_reply(message, state, text, reply_markup=None, parse_mode="HTML"):
    """Удаляет введённое админом сообщение и заменяет сообщение-подсказку результатом."""
    data = await state.get_data()
    pmid = data.get("_adm_pmid")
    pchat = data.get("_adm_pchat", message.chat.id)
    try:
        await bot.delete_message(message.chat.id, message.message_id)
    except Exception:
        pass
    if pmid:
        try:
            await bot.edit_message_text(text, chat_id=pchat, message_id=pmid,
                                        reply_markup=reply_markup, parse_mode=parse_mode)
            return
        except Exception:
            pass
    m = await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
    try:
        await state.update_data(_adm_pmid=m.message_id, _adm_pchat=m.chat.id)
    except Exception:
        pass


@dp.callback_query(F.data == "adm_give_credits")
async def adm_give_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.set_state(AdminState.waiting_user_id)
    _kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
    ])
    try:
        await cb.message.edit_text(
            "➕ <b>Начислить кредиты</b>\n\nВведи Telegram ID пользователя:",
            reply_markup=_kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(
            "➕ <b>Начислить кредиты</b>\n\nВведи Telegram ID пользователя:",
            reply_markup=_kb, parse_mode="HTML")
    await _adm_remember(cb, state)
    await cb.answer()


@dp.message(AdminState.waiting_user_id)
async def adm_get_user_id(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    _cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
    ])
    if not message.text:
        await _adm_reply(message, state, "❌ Отправь Telegram ID текстом", _cancel_kb)
        return
    txt = message.text.strip()
    logging.info(f"ADMIN give_credits input: '{txt}'")
    try:
        target_id = int(txt)
    except (ValueError, TypeError):
        await _adm_reply(
            message, state,
            f"⛔ <code>{txt}</code> - не числовой ID\n"
            f"Введи только цифры, например: <code>123456789</code>",
            _cancel_kb
        )
        return
    try:
        user = await get_user(target_id)
        credits_balance = user["credits"] if user else 0
        status = "✅ Зарегистрирован" if user else "⚠️ Не в базе (создам при начислении)"
        await state.update_data(target_id=target_id)
        await state.set_state(AdminState.waiting_credits)
        await _adm_reply(
            message, state,
            f"👤 ID: {await _who_user(target_id)}\n"
            f"Статус: {status}\n"
            f"Баланс: <b>{credits_balance} кредитов</b>\n\n"
            f"Сколько кредитов начислить?",
            _cancel_kb
        )
    except Exception as e:
        logging.error(f"adm_get_user_id error: {e}")
        await _adm_reply(message, state, f"⛔ Ошибка: {e}")
        await state.clear()


@dp.message(AdminState.waiting_credits)
async def adm_give_credits_confirm(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    _cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
    ])
    txt = message.text.strip() if message.text else ""
    try:
        amount = int(txt)
        if amount <= 0:
            await _adm_reply(message, state, "❌ Введи положительное число:", _cancel_kb)
            return
    except (ValueError, TypeError):
        await _adm_reply(message, state, "❌ Введи число, например: <code>50</code>", _cancel_kb)
        return
    data = await state.get_data()
    target_id = data.get("target_id") or data.get("target_user_id")
    # Создаём пользователя если его нет
    user = await get_user(target_id)
    if not user:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO users (user_id, credits) VALUES ($1, 0) ON CONFLICT DO NOTHING",
                target_id
            )
    await add_credits(target_id, amount)
    new_balance = await get_credits(target_id)
    await state.clear()
    await _adm_reply(
        message, state,
        f"✨ <b>Кредиты начислены!</b>\n\n"
        f"👤 ID: {await _who_user(target_id)}\n"
        f"✨ Начислено: <b>{amount} кредитов</b>\n"
        f"💳 Новый баланс: <b>{new_balance} кредитов</b>",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Ещё начислить", callback_data="adm_give_credits")],
            [InlineKeyboardButton(text="◀️ Панель",        callback_data="adm_back")],
        ])
    )
    try:
        await bot.send_message(
            target_id,
            f"🎁 Тебе начислено <b>{amount} кредитов</b> от администратора!\n"
            f"💎 Баланс: <b>{new_balance} кредитов</b>",
            parse_mode="HTML"
        )
    except Exception:
        pass


@dp.callback_query(F.data == "adm_cancel")
async def adm_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await cb.message.edit_text("❌ Отменено. Нажми /admin чтобы вернуться в панель.")
    except Exception:
        await cb.message.answer("❌ Отменено.")
    await cb.answer()


# ─── Блокировки ───────────────────────────────────────────

@dp.callback_query(F.data == "adm_blocks")
async def adm_blocks_menu(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            blocked_count = await conn.fetchval("SELECT COUNT(*) FROM users WHERE is_blocked=1") or 0
            blocked_list = await conn.fetch("SELECT user_id FROM users WHERE is_blocked=1 LIMIT 10")

        blocked_text = ", ".join([str(r["user_id"]) for r in blocked_list]) or "нет"

        await cb.message.answer(
            f"🚫 <b>Блокировки</b>\n\n"
            f"Заблокировано пользователей: <b>{blocked_count}</b>\n"
            f"ID: {blocked_text}\n\n"
            f"Введи ID пользователя чтобы заблокировать или разблокировать:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
            ]),
            parse_mode="HTML"
        )
        await state.set_state(AdminState.waiting_block_id)
    except Exception as e:
        logging.error(f"adm_blocks error: {e}")
        await cb.message.answer(f"⛔ Ошибка: {e}")
    finally:
        await cb.answer()


@dp.message(AdminState.waiting_block_id)
async def adm_block_check_user(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    txt = message.text.strip() if message.text else ""
    try:
        target_id = int(txt)
    except (ValueError, TypeError):
        await message.answer("❌ Введи числовой Telegram ID, например: <code>123456789</code>", parse_mode="HTML")
        return
    user = await get_user(target_id)
    if not user:
        await message.answer(
            f"🔍 Пользователь <code>{target_id}</code> не найден в базе.\n"
            f"Он ещё не использовал бота.",
            parse_mode="HTML"
        )
        await state.clear()
        return
    blocked = bool(user.get("is_blocked", 0))
    status = "🚫 Заблокирован" if blocked else "✅ Активен"
    await state.clear()
    await message.answer(
        f"👤 ID: {await _who_user(target_id)}\n"
        f"Статус: {status}\n"
        f"Баланс: <b>{user['credits']} кредитов</b>",
        reply_markup=kb_block_actions(target_id, blocked),
        parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("adm_block:"))
async def adm_do_block(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    try:
        target_id = int(cb.data.split(":")[1])
        await block_user(target_id)
        await cb.message.edit_text(
            f"🚫 Пользователь <code>{target_id}</code> заблокирован.\n"
            f"Он больше не сможет пользоваться ботом.",
            reply_markup=kb_block_actions(target_id, True),
            parse_mode="HTML"
        )
        try:
            await bot.send_message(target_id, "🚫 Ваш доступ к боту ограничен администратором.")
        except Exception:
            pass
    except Exception as e:
        await cb.message.answer(f"⛔ Ошибка: {e}")
    finally:
        await cb.answer()


@dp.callback_query(F.data.startswith("adm_unblock:"))
async def adm_do_unblock(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    try:
        target_id = int(cb.data.split(":")[1])
        await unblock_user(target_id)
        await cb.message.edit_text(
            f"✅ Пользователь <code>{target_id}</code> разблокирован.",
            reply_markup=kb_block_actions(target_id, False),
            parse_mode="HTML"
        )
        try:
            await bot.send_message(target_id, "✅ Ваш доступ к боту восстановлен!")
        except Exception:
            pass
    except Exception as e:
        await cb.message.answer(f"⛔ Ошибка: {e}")
    finally:
        await cb.answer()



# ─── Активность ───────────────────────────────────────────

@dp.callback_query(F.data == "adm_activity")
async def adm_activity(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await _show_activity_page(cb, page=0)


@dp.callback_query(F.data.startswith("adm_act_p:"))
async def adm_activity_page(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    try:
        page = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        page = 0
    await _show_activity_page(cb, page)


@dp.callback_query(F.data == "adm_popular")
async def adm_popular(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    # Словарь ключ → читаемое название
    MODEL_NAMES = {
        "img_fast":          "⚡ Imagen 4 Fast (отключён)",
        "img_std":           "🌟 Imagen 4 (отключён)",
        "img_ultra":         "✨ Imagen 4 Ultra (отключён)",
        "vid_lite":          "🎞 Gemini Omni Lite (ранее Veo Lite)",
        "vid_fast":          "🎥 Gemini Omni Fast (ранее Veo Fast)",
        "vid_pro":           "💎 Gemini Omni Pro (ранее Veo 3.1)",
        "gemini-flash-image":"✏️ Редактирование фото",
        "edit":              "✏️ Редактирование фото",
    }
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT model, COUNT(*), SUM(credits) FROM generations GROUP BY model ORDER BY COUNT(*) DESC"
            )
        if not rows:
            text = "🔥 <b>Популярные модели</b>\n\nПока нет генераций."
        else:
            # Группируем по категориям
            CATEGORIES = {
                "photo": {
                    "label": "🖼 Фото",
                    "keys": ["img_fast", "img_std", "img_ultra",
                             "nb_flash", "nb_2", "nb_pro",
                             "flux_pro", "ideogram_v3"],
                },
                "video": {
                    "label": "🎥 Видео",
                    "keys": ["vid_lite", "vid_fast", "vid_pro",
                             "kling_turbo", "kling_4", "kling_pro",
                             "minimax_h3", "minimax_h3_2k", "flux3_max"],
                },
                "edit": {
                    "label": "✏️ Редактирование",
                    "keys": ["gemini-flash-image", "edit"],
                },
                "anim": {
                    "label": "🎭 Анимация",
                    "keys": ["veo-3.1-animate"],
                },
            }
            # Словарь ключ → (gens, credits) из БД
            stats = {r[0]: (r[1], r[2] or 0) for r in rows}
            other_keys = set(stats.keys())

            sections = []
            for cat in CATEGORIES.values():
                cat_rows = []
                for key in cat["keys"]:
                    if key in stats:
                        other_keys.discard(key)
                        name = MODEL_NAMES.get(key, key)
                        gens, creds = stats[key]
                        cat_rows.append((name, gens, creds))
                if cat_rows:
                    # Сортируем по числу генераций внутри категории
                    cat_rows.sort(key=lambda x: x[1], reverse=True)
                    lines = "\n".join(
                        f"    • <b>{n}</b>: {g} ген · {c} кр"
                        for n, g, c in cat_rows
                    )
                    sections.append(f"{cat['label']}\n{lines}")

            # Остальные модели (если есть неизвестные ключи)
            if other_keys:
                extra_lines = []
                for key in other_keys:
                    name = MODEL_NAMES.get(key, key)
                    gens, creds = stats[key]
                    extra_lines.append(f"    • <b>{name}</b>: {gens} ген · {creds} кр")
                sections.append("🔧 Прочее\n" + "\n".join(extra_lines))

            # Итого
            total_gens = sum(v[0] for v in stats.values())
            total_creds = sum(v[1] for v in stats.values())

            text = (
                "🔥 <b>Популярные модели</b>\n\n"
                + "\n\n".join(sections)
                + f"\n\n━━━━━━━━━━━━━━\n"
                + f"📊 Итого: <b>{total_gens} ген</b> · <b>{total_creds} кр</b>"
            )
        await cb.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")]
        ]), parse_mode="HTML")
    except Exception as e:
        await cb.message.answer(f"⛔ Ошибка: {e}")
    finally:
        await cb.answer()


# ─── Топ активных пользователей ───────────────────────────

@dp.callback_query(F.data == "adm_top_users")
async def adm_top_users(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT g.user_id, u.username, COUNT(*) as cnt, COALESCE(SUM(g.credits),0) as total_credits
                FROM generations g LEFT JOIN users u ON g.user_id=u.user_id
                GROUP BY g.user_id, u.username ORDER BY cnt DESC LIMIT 10
            """)
        if not rows:
            text = "🏆 <b>Топ активных</b>\n\nПока нет данных."
        else:
            lines = []
            for i, r in enumerate(rows):
                uname = f"@{r[1]}" if r[1] else f"ID {r[0]}"
                lines.append(f"  {i+1}. {uname}: {r[2]} ген, {r[3]} кредитов")
            text = "🏆 <b>Топ активных пользователей</b>\n\n" + "\n".join(lines)
        await cb.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")]
        ]), parse_mode="HTML")
    except Exception as e:
        await cb.message.answer(f"⛔ Ошибка: {e}")
    finally:
        await cb.answer()


# ─── Список пользователей ─────────────────────────────────

@dp.callback_query(F.data == "adm_users")
async def adm_users(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await _show_users_page(cb, page=0)


@dp.callback_query(F.data.startswith("adm_users_p:"))
async def adm_users_page(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    try:
        page = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        page = 0
    await _show_users_page(cb, page)


@dp.callback_query(F.data == "adm_find")
async def adm_find_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await state.set_state(AdminState.waiting_find_user)
    _kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
    ])
    try:
        await cb.message.edit_text(
            "🔍 <b>Найти пользователя</b>\n\nВведи Telegram ID:",
            reply_markup=_kb, parse_mode="HTML"
        )
        _pid = cb.message.message_id
    except Exception:
        _m = await cb.message.answer(
            "🔍 <b>Найти пользователя</b>\n\nВведи Telegram ID:",
            reply_markup=_kb, parse_mode="HTML"
        )
        _pid = _m.message_id
    await state.update_data(find_prompt_mid=_pid, find_prompt_chat=cb.message.chat.id)
    await cb.answer()


@dp.message(AdminState.waiting_find_user)
async def adm_find_user(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    _sd = await state.get_data()
    _pchat = _sd.get("find_prompt_chat", message.chat.id)
    _pmid = _sd.get("find_prompt_mid")

    async def _show(text, kb):
        # редактируем сообщение-подсказку вместо отправки нового
        if _pmid:
            try:
                await bot.edit_message_text(text, chat_id=_pchat, message_id=_pmid,
                                            reply_markup=kb, parse_mode="HTML")
                return
            except Exception:
                pass
        await message.answer(text, reply_markup=kb, parse_mode="HTML")

    # убираем введённый админом ID, чтобы не копился спам
    try:
        await bot.delete_message(message.chat.id, message.message_id)
    except Exception:
        pass

    txt = message.text.strip() if message.text else ""
    try:
        uid = int(txt)
    except (ValueError, TypeError):
        await _show(
            "🔍 <b>Найти пользователя</b>\n\n❌ Введи числовой Telegram ID\n<i>Пример: 123456789</i>",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
            ])
        )
        return
    await state.clear()
    user = await get_user(uid)
    if not user:
        await _show(
            f"🔍 Пользователь <code>{uid}</code> не найден.\n"
            f"Он ещё не запускал бота.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")]
            ])
        )
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT COUNT(*), COALESCE(SUM(credits),0) FROM generations WHERE user_id=$1", uid
        )
        pay_row = await conn.fetchrow(
            "SELECT COUNT(*), COALESCE(SUM(amount_rub),0) FROM payments WHERE user_id=$1", uid
        )
        last_gen = await conn.fetchrow(
            "SELECT model, created_at FROM generations WHERE user_id=$1 ORDER BY created_at DESC LIMIT 1", uid
        )
    blocked = "🚫 Да" if user.get("is_blocked") else "✅ Нет"
    username = (user.get("username") or "").strip()
    # Карточка уходит с parse_mode="HTML": имя клиента экранируем сразу при
    # чтении, иначе «<» в имени отменял всё сообщение и карточка не открывалась.
    full_name = tg_name((user.get("full_name") or "").strip())
    uname = f"@{username}" if username else (full_name or "-")
    last_active = str(user.get("last_active", ""))[:16].replace("T", " ")
    created_at = str(user.get("created_at", ""))[:10]
    last_gen_text = f"{last_gen['model']} ({str(last_gen['created_at'])[:10]})" if last_gen else "-"

    kb_rows = [
        [InlineKeyboardButton(
            text="✍️ Написать пользователю",
            url=f"tg://user?id={uid}"
        )],
        [InlineKeyboardButton(
            text="💰 Начислить кредиты",
            callback_data=f"adm_give_to:{uid}"
        )],
        [InlineKeyboardButton(
            text="🚫 Заблокировать" if not user.get("is_blocked") else "✅ Разблокировать",
            callback_data=f"adm_block:{uid}" if not user.get("is_blocked") else f"adm_unblock:{uid}"
        )],
        [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")],
    ]
    await _show(
        f"🪪 <b>Пользователь</b>\n\n"
        f"🆔 ID: <code>{uid}</code>\n"
        f"📋 Имя: {full_name or '-'}\n"
        f"📧 Username: {('@' + username) if username else '-'}\n"
        f"💎 Баланс: <b>{user['credits']} кредитов</b>\n"
        f"🎨 Генераций: <b>{row[0]}</b> ({row[1]} кредитов потрачено)\n"
        f"💰 Платежей: {pay_row[0]} на {pay_row[1]}₽\n"
        f"🕐 Последняя активность: {last_active or '-'}\n"
        f"🎯 Последняя генерация: {last_gen_text}\n"
        f"🚫 Заблокирован: {blocked}\n"
        f"📅 Регистрация: {created_at}",
        InlineKeyboardMarkup(inline_keyboard=kb_rows)
    )


# ─── Быстрое начисление из карточки пользователя ──────────

@dp.callback_query(F.data.startswith("adm_give_to:"))
async def adm_give_to(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    uid = int(cb.data.split(":")[1])
    await state.update_data(target_user_id=uid)
    await state.set_state(AdminState.waiting_credits)
    _kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
    ])
    _txt = f"\U0001f4b3 Начислить кредиты пользователю <code>{uid}</code>\n\nВведи количество кредитов:"
    try:
        await cb.message.edit_text(_txt, reply_markup=_kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(_txt, reply_markup=_kb, parse_mode="HTML")
    await _adm_remember(cb, state)
    await cb.answer()


# ─── История платежей ─────────────────────────────────────

@dp.callback_query(F.data == "adm_payments")
async def adm_payments(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await _show_payments_page(cb, page=0)


@dp.callback_query(F.data.startswith("adm_pay_p:"))
async def adm_payments_page(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    try:
        page = int(cb.data.split(":")[1])
    except (ValueError, IndexError):
        page = 0
    await _show_payments_page(cb, page)


@dp.callback_query(F.data == "adm_spend")
async def adm_spend_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await state.set_state(AdminState.waiting_spend_uid)
    await cb.message.answer(
        "💰 <b>Расход по пользователю</b>\n\nВведи Telegram ID:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdminState.waiting_spend_uid)
async def adm_spend_show(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    txt = message.text.strip() if message.text else ""
    try:
        uid = int(txt)
    except (ValueError, TypeError):
        await message.answer("❌ Введи числовой ID, например: <code>123456789</code>", parse_mode="HTML")
        return
    await state.clear()
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT model, COUNT(*), COALESCE(SUM(credits),0) FROM generations WHERE user_id=$1 GROUP BY model ORDER BY COUNT(*) DESC",
            uid
        )
        total = await conn.fetchrow(
            "SELECT COUNT(*), COALESCE(SUM(credits),0) FROM generations WHERE user_id=$1", uid
        )
    user = await get_user(uid)
    if not user:
        await message.answer(
            f"🔍 Пользователь <code>{uid}</code> не найден в базе.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")]
            ]),
            parse_mode="HTML"
        )
        return
    if not rows:
        await message.answer(
            f"💰 Пользователь <code>{uid}</code> ещё не делал генераций.\n"
            f"Баланс: <b>{user['credits']} кредитов</b>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")]
            ]),
            parse_mode="HTML"
        )
        return
    lines = [f"  • {r[0]}: {r[1]} раз, {r[2] or 0} кредитов" for r in rows]
    await message.answer(
        f"💰 <b>Расход пользователя</b> <code>{uid}</code>\n\n"
        f"Всего генераций: <b>{total[0]}</b>\n"
        f"Всего кредитов потрачено: <b>{total[1]}</b>\n"
        f"Текущий баланс: <b>{user['credits']} кредитов</b>\n\n"
        f"<b>По моделям:</b>\n" + "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")]
        ]),
        parse_mode="HTML"
    )


# ─── Изменить приветствие ─────────────────────────────────

@dp.callback_query(F.data == "adm_welcome")
async def adm_welcome_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    current = await get_setting("welcome_extra", "")
    await state.set_state(AdminState.waiting_welcome)
    await cb.message.answer(
        f"✏️ <b>Изменить приветствие</b>\n\n"
        f"Текущий доп. текст:\n<i>{current or 'не задан'}</i>\n\n"
        f"Введи новый текст (добавится к стандартному приветствию):\n"
        f"Или напиши <b>убрать</b> чтобы удалить.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdminState.waiting_welcome)
async def adm_welcome_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    await state.clear()
    text = "" if message.text.strip().lower() == "убрать" else message.text.strip()
    await set_setting("welcome_extra", text)
    await message.answer(
        f"✅ Приветствие {'удалено' if not text else 'обновлено'}!\n\n"
        f"<i>{text or 'пусто'}</i>",
        parse_mode="HTML"
    )


# ─── Провайдер авто-активации Claude ──────────────────────
async def _render_claude_provider(target_msg):
    active = await get_setting("claude_provider", CLAUDE_DEFAULT_PROVIDER) or CLAUDE_DEFAULT_PROVIDER
    if active not in CLAUDE_PROVIDERS:
        active = CLAUDE_DEFAULT_PROVIDER
    failover = (await get_setting("claude_failover", "1") or "1") == "1"
    free = await count_claude_free_by_provider()
    lines = [
        "🔀 <b>Провайдер авто-активации Claude</b>\n",
        f"Активный сайт: <b>{claude_provider_name(active)}</b>",
        f"Авто-фолбэк при нуле стока: <b>{'вкл ✅' if failover else 'выкл ❌'}</b>\n",
        "<b>Свободные коды по сайтам:</b>",
    ]
    for p in CLAUDE_PROVIDER_ORDER:
        mark = " ⬅️ активный" if p == active else ""
        lines.append(f"• {claude_provider_name(p)}: <b>{free.get(p, 0)}</b>{mark}")
    lines.append(
        "\n<i>Коды добавляются в мини-панели и тегируются активным сайтом. "
        "Чтобы залить коды другого сайта — сначала выбери его здесь.</i>"
    )
    rows = []
    for p in CLAUDE_PROVIDER_ORDER:
        _sel = "🟢 " if p == active else "⚪️ "
        rows.append([InlineKeyboardButton(
            text=f"{_sel}{claude_provider_name(p)}",
            callback_data=f"adm_clprov_set:{p}")])
    rows.append([InlineKeyboardButton(
        text=("🔁 Фолбэк: ВКЛ (нажми чтобы выключить)" if failover
              else "🔁 Фолбэк: ВЫКЛ (нажми чтобы включить)"),
        callback_data=f"adm_clprov_fo:{'0' if failover else '1'}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад к Claude", callback_data="adm_claude_webapp")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await target_msg.edit_text("\n".join(lines), reply_markup=kb, parse_mode="HTML")
    except Exception:
        await target_msg.answer("\n".join(lines), reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data == "adm_claude_provider")
async def adm_claude_provider(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await _render_claude_provider(cb.message)
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_clprov_set:"))
async def adm_clprov_set(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    prov = cb.data.split(":", 1)[1]
    if prov not in CLAUDE_PROVIDERS:
        await cb.answer("Неизвестный сайт", show_alert=True); return
    if (CLAUDE_PROVIDERS.get(prov) or {}).get("api") == "a9527":
        import agent9527 as _a9cs
        if not _a9cs.ready("claude"):
            await cb.answer("aichongz.top выключен — в Railway не заданы AICHONGZ_API_KEY / "
                            "AICHONGZ_API_SECRET. Активным не сделал.", show_alert=True); return
    await set_setting("claude_provider", prov)
    await cb.answer(f"Активный сайт: {claude_provider_name(prov)}")
    await _render_claude_provider(cb.message)


@dp.callback_query(F.data.startswith("adm_clprov_fo:"))
async def adm_clprov_fo(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    val = cb.data.split(":", 1)[1]
    await set_setting("claude_failover", "1" if val == "1" else "0")
    await cb.answer("Фолбэк " + ("включён" if val == "1" else "выключен"))
    await _render_claude_provider(cb.message)


# ─── Рассылка ─────────────────────────────────────────────

async def _bc_counts() -> dict:
    """Сколько человек в каждой аудитории — показываем ДО отправки.

    Без этих чисел выбор аудитории был бы вслепую: «клиентам партнёра» с
    нулём получателей выглядит ровно как «всем», пока рассылка не кончится.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        _all = await conn.fetchval(
            "SELECT COUNT(*) FROM users WHERE is_blocked=0") or 0
        _pa = await conn.fetchval(
            "SELECT COUNT(*) FROM users WHERE is_blocked=0 AND partner=TRUE") or 0
        _pc = await conn.fetchval(
            "SELECT COUNT(*) FROM users WHERE is_blocked=0 "
            "AND partner_id IS NOT NULL") or 0
    return {"all": _all, "partners": _pa, "all_partner_clients": _pc}


@dp.callback_query(F.data == "adm_broadcast")
async def adm_broadcast_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    _c = await _bc_counts()
    await state.clear()
    await cb.message.answer(
        "📢 <b>Рассылка — кому отправляем?</b>\n\n"
        "<i>Числа рядом — сколько человек получит сообщение.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"📢 Всем пользователям · {_c['all']}",
                                  callback_data="bc_aud:all")],
            [InlineKeyboardButton(text=f"🏢 Партнёрам · {_c['partners']}",
                                  callback_data="bc_aud:partners")],
            [InlineKeyboardButton(
                text=f"👥 Всем клиентам от партнёров · {_c['all_partner_clients']}",
                callback_data="bc_aud:all_partner_clients")],
            [InlineKeyboardButton(text="🎯 Клиентам одного партнёра",
                                  callback_data="bc_aud:pick")],
            [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")],
        ]),
        parse_mode="HTML")
    await cb.answer()


async def adm_bc_pick_partner(cb: CallbackQuery, state: FSMContext):
    """Список партнёров с числом их клиентов.

    БЕЗ декоратора намеренно. Отдельный хендлер на «bc_aud:pick» работал бы
    только пока он зарегистрирован РАНЬШЕ общего «bc_aud:»: aiogram
    останавливается на первом подошедшем, и общий хендлер, оказавшись
    первым, просто проглотил бы нажатие — кнопка бы не делала ничего.
    Порядок здесь восстанавливается сортировкой в bot.py, и завязываться
    на него не стоит. Поэтому вход один, а развилка — внутри него.
    """
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    pool = await get_pool()
    async with pool.acquire() as conn:
        _rows = await conn.fetch(
            "SELECT u.user_id, COALESCE(u.username,'') AS username, "
            "       COALESCE(u.full_name,'') AS full_name, "
            "       (SELECT COUNT(*) FROM users c "
            "        WHERE c.partner_id=u.user_id AND c.is_blocked=0) AS cl "
            "FROM users u WHERE u.partner=TRUE ORDER BY cl DESC, u.user_id")
    if not _rows:
        await cb.answer("Партнёров пока нет", show_alert=True); return
    _kb = []
    for _r in _rows[:30]:
        _tag = ("@" + _r["username"]) if _r["username"] else (
            _r["full_name"] or f"id{_r['user_id']}")
        _kb.append([InlineKeyboardButton(
            text=f"{_tag} · {_r['cl']} клиентов",
            callback_data=f"bc_pp:{_r['user_id']}")])
    _kb.append([InlineKeyboardButton(text="◀️ Назад", callback_data="adm_broadcast")])
    await cb.message.answer("🎯 <b>Чьим клиентам отправляем?</b>",
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=_kb),
                            parse_mode="HTML")
    await cb.answer()


async def _bc_ask_message(cb: CallbackQuery, state: FSMContext,
                          audience: str, partner_id: int = 0, partner_tag: str = ""):
    """Общий шаг: аудитория выбрана — просим сообщение."""
    pool = await get_pool()
    _, _where, _needs = BC_AUDIENCES[audience]
    _sql = "SELECT COUNT(*) FROM users WHERE is_blocked=0 " + _where
    async with pool.acquire() as conn:
        _n = (await conn.fetchval(_sql, int(partner_id)) if _needs
              else await conn.fetchval(_sql)) or 0
    await state.set_state(AdminState.waiting_broadcast)
    await state.update_data(bc_aud=audience, bc_pid=int(partner_id or 0),
                            bc_ptag=partner_tag or "")
    _name = bc_audience_name(audience, partner_id, partner_tag)
    if not _n:
        await cb.message.answer(
            f"⚠️ В аудитории «{_name}» никого нет — отправлять некому.",
            parse_mode="HTML")
        await state.clear()
        await cb.answer(); return
    await cb.message.answer(
        f"📢 <b>Рассылка {_name}</b>\n\n"
        f"Получателей: <b>{_n}</b>\n\n"
        f"Отправь сообщение — <b>текст, фото или видео</b> с любым "
        f"форматированием. Оформляй прямо в Telegram: бот скопирует его "
        f"как есть, вместе с картинкой и подписью.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")]
        ]),
        parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("bc_aud:"))
async def adm_bc_audience(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    _aud = cb.data.split(":", 1)[1]
    if _aud == "pick":
        return await adm_bc_pick_partner(cb, state)
    if _aud not in BC_AUDIENCES:
        # Без ответа на callback кнопка в Telegram крутится до таймаута,
        # и выглядит это как зависший бот.
        await cb.answer("Не знаю такую аудиторию", show_alert=True)
        return
    await _bc_ask_message(cb, state, _aud)


@dp.callback_query(F.data.startswith("bc_pp:"))
async def adm_bc_partner_chosen(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    try:
        _pid = int(cb.data.split(":", 1)[1])
    except Exception:
        await cb.answer("Не разобрал партнёра", show_alert=True); return
    _u = await get_user(_pid)
    # Имя партнёра уходит в сообщение с parse_mode=HTML — экранируем.
    # Угловая скобка в имени рушит не строку, а ВСЁ сообщение: Telegram
    # отклоняет его целиком, и рассылка выглядит как не запустившаяся.
    import html as _h_pc
    _tag = ("@" + (_u or {}).get("username", "")) if (_u or {}).get("username") \
        else _h_pc.escape(str((_u or {}).get("full_name") or "")) or f"id{_pid}"
    await _bc_ask_message(cb, state, "partner_clients", _pid, _tag)


@dp.message(AdminState.waiting_broadcast)
async def adm_broadcast_send(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    # Запоминаем сообщение и спрашиваем про кнопку под ним
    await state.update_data(bc_chat=message.chat.id, bc_msg=message.message_id)
    await state.set_state(AdminState.waiting_broadcast_btn)
    await message.answer(
        "🔘 <b>Добавить кнопку под рассылку?</b>\n\n"
        "Кнопки «Каталог/Claude/ChatGPT» открывают мини-приложение сразу на нужном экране.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Без кнопки", callback_data="bc_go:none")],
            [InlineKeyboardButton(text="🛒 Каталог", callback_data="bc_go:catalog")],
            [InlineKeyboardButton(text="⚡ Оформить Claude", callback_data="bc_go:claude"),
             InlineKeyboardButton(text="✨ Оформить ChatGPT", callback_data="bc_go:chatgpt")],
            [InlineKeyboardButton(text="🔗 Своя кнопка (текст + ссылка)", callback_data="bc_custom")],
            [InlineKeyboardButton(text="🚫 Отмена", callback_data="adm_cancel")],
        ])
    )


def _bc_button_for(kind: str):
    """Готовая инлайн-кнопка под рассылку по типу. None — без кнопки."""
    _base = (WEBAPP_BASE_URL or "").rstrip("/")
    if kind == "catalog":
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="🛒 Открыть каталог", web_app=WebAppInfo(url=webapp_url("/webapp/shop")))]])
    if kind == "claude":
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="⚡ Оформить Claude", web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc="claude")))]])
    if kind == "chatgpt":
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="✨ Оформить ChatGPT", web_app=WebAppInfo(url=webapp_url("/webapp/shop", svc="chatgpt")))]])
    return None


_BC_STATE = "broadcast_state"     # незавершённая рассылка, чтобы пережить рестарт


def _bc_markup_from_spec(spec: dict):
    """Восстанавливает кнопку рассылки из сохранённого описания."""
    if not spec:
        return None
    if spec.get("kind"):
        return _bc_button_for(spec["kind"])
    if spec.get("text") and spec.get("url"):
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=spec["text"], url=spec["url"])]])
    return None


BC_AUDIENCES = {
    # ключ: (человеческое имя, кусок WHERE, нужен ли partner_id)
    "all":             ("всем пользователям",            "",                              False),
    "partners":        ("партнёрам",                     "AND partner=TRUE",              False),
    "partner_clients": ("клиентам партнёра",             "AND partner_id=$1",             True),
    "all_partner_clients": ("всем клиентам от партнёров", "AND partner_id IS NOT NULL",    False),
}


def bc_audience_name(aud: str, partner_id: int = 0, partner_tag: str = "") -> str:
    """Человеческое имя аудитории для сообщений и отчётов."""
    _n = (BC_AUDIENCES.get(aud) or BC_AUDIENCES["all"])[0]
    if aud == "partner_clients":
        return _n + " " + (partner_tag or f"id{partner_id}")
    return _n


async def _do_broadcast(src_chat: int, src_msg: int, reply_markup, notify: Message,
                        btn_spec: dict = None, bc_id: str = "",
                        fingerprint: str = None, claimed: bool = False,
                        audience: str = "all", partner_id: int = 0,
                        partner_tag: str = "", scheduled=None):
    """Единственная точка входа в рассылку. Следит, чтобы она была ОДНА.

    Отметки в broadcast_sent защищают от дублей только ВНУТРИ одной рассылки:
    у второго запуска свой номер, и он спокойно обходит весь список заново.
    Поэтому дубли ловятся здесь, до начала работы.

    fingerprint: чем считать «та же самая рассылка». По умолчанию —
    сообщение-источник; пустая строка выключает проверку (досылка остатка
    после обрыва — это законный повтор, её бережёт номер рассылки).
    claimed: замок уже занят вызывающим (мини-апп занимает его до того, как
    ответить браузеру, иначе второй запрос успел бы проскочить).
    """
    from common import broadcast_claim, broadcast_release
    if not claimed:
        # Отпечаток включает аудиторию: один и тот же текст, отправленный
        # СНАЧАЛА всем, а потом клиентам партнёра, — это две разные рассылки,
        # и вторую блокировать нельзя.
        _fp = (f"{src_chat}:{src_msg}:{audience}:{partner_id}"
               if fingerprint is None else fingerprint)
        _why = broadcast_claim(_fp)
        if _why:
            logging.warning(f"broadcast: запуск отклонён — {_why} (fp={_fp!r})")
            try:
                await notify.answer(
                    "⛔️ <b>Рассылка НЕ запущена</b>\n\n"
                    f"Причина: {_why}.\n\n"
                    "Второй запуск — это сообщение дважды каждому клиенту, "
                    "поэтому бот его не делает. Если прошлая рассылка "
                    "закончилась и нужно отправить это же ещё раз — подожди "
                    "15 минут.", parse_mode="HTML")
            except Exception:
                pass
            return
    try:
        return await _do_broadcast_inner(src_chat, src_msg, reply_markup,
                                         notify, btn_spec, bc_id,
                                         audience, partner_id, partner_tag, **({"scheduled": scheduled} if scheduled else {}))
    except Exception:
        if scheduled:
            raise
        logging.exception("broadcast: отправка приостановлена")
        try:
            await notify.answer(
                "⚠️ Рассылка приостановлена из-за ошибки. Сохранённые отметки "
                "не удалены. Не запускай новую рассылку с тем же текстом: "
                "нужно проверить журнал и продолжить существующую.")
        except Exception:
            logging.exception("broadcast: не удалось сообщить об остановке")
    finally:
        broadcast_release()


async def _do_broadcast_inner(src_chat: int, src_msg: int, reply_markup, notify: Message,
                              btn_spec: dict = None, bc_id: str = "",
                              audience: str = "all", partner_id: int = 0,
                              partner_tag: str = "", scheduled=None):
    """Рассылка copy_message с учётом доставки по каждому человеку.

    Переписана 17.09.2026 после случая, когда рассылка на 3171 человека
    оборвалась и ответить на вопрос «кому дошло» было нечем. Что было не так:

      • учёта доставки не существовало — ни таблицы, ни отметок. После обрыва
        не с чего было начать: ни «кому дошло», ни «с кого продолжить»;
      • список брался БЕЗ сортировки, поэтому даже «продолжить с 850-го» было
        бессмысленно — порядок при следующем запуске мог оказаться другим;
      • счётчик правил одно сообщение раз в 25 человек, то есть примерно раз в
        секунду. Telegram такую частоту правок режет, ошибка проглатывалась —
        счётчик замирал, и со стороны это выглядело как остановка рассылки;
      • ЛЮБАЯ ошибка отправки шла в «не доставлено». Просьба Telegram
        «подожди N секунд» (429) тоже: такой человек молча не получал ничего,
        хотя достаточно было подождать и повторить;
      • перезапуск бота убивал рассылку без следа и без сообщения.

    Теперь: порядок фиксирован, каждая отправка отмечается в broadcast_sent,
    429 пережидается и повторяется, счётчик обновляется не чаще раза в 5
    секунд, а состояние лежит в настройках — после рестарта бот сам предложит
    дослать оставшимся.
    """
    from aiogram.exceptions import (TelegramRetryAfter, TelegramForbiddenError, TelegramBadRequest,
                                    TelegramNetworkError, TelegramServerError)
    from scheduled import retry_connect, is_connect_error
    import json as _json_bc, time as _t_bc, uuid as _uuid_bc

    bc_id = bc_id or _uuid_bc.uuid4().hex[:12]
    pool = await get_pool()
    async with pool.acquire() as conn:
        # ORDER BY обязателен: без него порядок строк — дело случая, и
        # «продолжить с того места» не к чему привязать.
        # Аудитория. Условие берём из BC_AUDIENCES, а не склеиваем руками:
        # так невозможно случайно отправить «всем» то, что предназначалось
        # клиентам одного партнёра.
        _aud = audience if audience in BC_AUDIENCES else "all"
        _, _where, _needs_pid = BC_AUDIENCES[_aud]
        _sql = ("SELECT user_id FROM users WHERE is_blocked=0 "
                + _where + " ORDER BY user_id")
        if scheduled:
            import scheduled as sb
            _sql, args = sb.audience_sql(scheduled["audience"])
            users = [r["user_id"] for r in await conn.fetch(_sql, *args)]
        elif _needs_pid:
            if not partner_id:
                await notify.answer("⛔️ Рассылка не запущена: не указан партнёр.")
                return
            users = [r["user_id"] for r in await conn.fetch(_sql, int(partner_id))]
        else:
            users = [r["user_id"] for r in await conn.fetch(_sql)]
        # Кому уже отправляли в рамках ЭТОЙ рассылки — пропускаем. Так
        # продолжение после обрыва никого не задевает по второму разу.
        done = set()
        try:
            receipts = await conn.fetch(
                "SELECT user_id,ok,reason FROM broadcast_sent WHERE bc_id=$1", bc_id)
            uncertain = [r["user_id"] for r in receipts
                         if not r["ok"] and r["reason"] == "delivery_uncertain"]
            # Запланированная: таких получателей пропускаем (done ниже), чтобы один
            # обрыв связи не блокировал «Продолжить» для всех остальных.
            if uncertain and not scheduled:
                await notify.answer(
                    "⛔ Досылка остановлена: результат предыдущей отправки неизвестен "
                    "для получателя " + str(uncertain[0]) +
                    ". Нужна проверка доставки перед повтором; возможен дубль.")
                return
            done = {r["user_id"] for r in receipts if r["ok"]}
        except Exception as _e_d:
            raise RuntimeError("Не удалось прочитать доставки; отправка отменена во избежание дублей") from _e_d

    if scheduled:
        done = {r["user_id"] for r in receipts}
    total = len(set(users) | done)
    todo = [u for u in users if u not in done]
    sent = len(done)
    blocked = failed = 0
    _edit_fails = 0
    _last_edit = 0.0
    _lost_row = 0       # подряд отправок без ответа Telegram

    if scheduled:
        sent = sum(r["ok"] for r in receipts)
        blocked = sum(r["reason"] == "заблокировал бота" for r in receipts)
        failed = len(done) - sent - blocked
        status_msg = await sb.start_notice(scheduled, total, len(done))
    else:
        await set_setting(_BC_STATE, _json_bc.dumps({
            "bc_id": bc_id, "chat": src_chat, "msg": src_msg, "btn": btn_spec or {},
            "total": total, "started": int(_t_bc.time()),
            "notify_chat": notify.chat.id,
            # Без аудитории досылка после обрыва ушла бы ВСЕМ: состояние
            # восстанавливается по этому же словарю.
            "aud": _aud, "pid": int(partner_id or 0), "ptag": partner_tag or "",
        }))

        await set_setting(f"bcnotified:{bc_id}", "")
        _aud_name = bc_audience_name(_aud, partner_id, partner_tag)
        _head = (f"📢 Рассылка {_aud_name}" if not done
                 else f"📢 Продолжаю рассылку {_aud_name} (уже получили {len(done)})")
        status_msg = await notify.answer(f"{_head}… {sent}/{total}")
        if not users:
            # Состояние обязательно убрать: иначе через 10 минут бот предложит
            # «дослать оставшимся» рассылку, у которой получателей не было вовсе.
            try:
                await set_setting(_BC_STATE, "")
            except Exception:
                pass
            await status_msg.edit_text(
                f"⚠️ <b>Некому отправлять</b>\n\nАудитория: {_aud_name} — 0 человек.",
                parse_mode="HTML")
            return

    async def _status(txt):
        """Правит счётчик, но не чаще раза в 5 секунд.

        Раз в секунду Telegram такие правки режет — и раньше это выглядело
        как вставшая рассылка. Считаем сорванные правки: если счётчик врал,
        честно скажем об этом в итоге.
        """
        nonlocal _last_edit, _edit_fails
        if _t_bc.time() - _last_edit < 5:
            return
        _last_edit = _t_bc.time()
        try:
            await status_msg.edit_text(txt)
        except Exception:
            _edit_fails += 1

    async def _mark(uid, ok, reason):
        """Отметка о доставке — сразу, а не пачкой.

        Сначала копил по 50 строк, и тест показал цену: при обрыве полсотни
        человек оставались неотмеченными и получили бы сообщение ВТОРОЙ раз
        при досылке. Замерил честную запись — 0.53 мс на строку, то есть
        полторы секунды на всю рассылку в 3000 человек при её общей
        длительности в четверть часа. Экономить тут было не на чем.
        """
        try:
            async with pool.acquire() as _c:
                await _c.execute(
                    "INSERT INTO broadcast_sent(bc_id,user_id,ok,reason) "
                    "VALUES($1,$2,$3,$4) ON CONFLICT (bc_id,user_id) DO UPDATE SET "
                    "ok=broadcast_sent.ok OR EXCLUDED.ok, "
                    "reason=CASE WHEN broadcast_sent.ok OR EXCLUDED.ok THEN '' ELSE EXCLUDED.reason END",
                    bc_id, uid, ok, reason)
        except Exception as _e_w:
            # Never continue sending when successful deliveries cannot be recorded.
            raise RuntimeError(f"Не сохранена отметка получателя {uid}; нужна проверка перед досылкой") from _e_w

    for i, uid in enumerate(todo):
        # Persist intent before Telegram: a crash/timeout must not silently resend.
        if scheduled:
            token, ids = sb.secrets.token_urlsafe(18), []
            await sb.intent(pool, scheduled, uid, token)
        else:
            await _mark(uid, False, "delivery_uncertain")
        _ok, _reason = False, ""
        for _try in (1, 2):
            try:
                if scheduled:
                    await retry_connect(lambda: sb.send_post(bot, uid, scheduled, token, ids))
                else:
                    await retry_connect(lambda: bot.copy_message(
                        chat_id=uid, from_chat_id=src_chat,
                        message_id=src_msg, reply_markup=reply_markup))
                _ok = True
                break
            except TelegramRetryAfter as _e_fl:
                # Telegram просит подождать. Раньше такой человек уходил в
                # «не доставлено» — хотя ему просто не дали отправить.
                _wait = max(1, int(getattr(_e_fl, "retry_after", 5)) + 1)
                _reason = "лимит Telegram"
                logging.warning(f"broadcast: флуд-лимит, жду {_wait} с")
                await _status(f"⏳ Telegram просит паузу {_wait} с… {sent}/{total}")
                await asyncio.sleep(_wait)
                continue
            except TelegramForbiddenError:
                # Человек заблокировал бота или удалил аккаунт. Это не сбой.
                _reason = "заблокировал бота"
                break
            except TelegramBadRequest as _e_s:
                _reason = str(_e_s)[:120]
                break
            except Exception as _e_s:
                if (scheduled and isinstance(_e_s, (TelegramNetworkError, TelegramServerError))
                        and not is_connect_error(_e_s) and _lost_row < 4):
                    # Ответ потерян: могло дойти, повторять нельзя. Пропускаем
                    # одного человека; пять подряд — это уже авария, стоп.
                    _lost_row += 1
                    _reason = "нет ответа Telegram"
                    logging.warning(f"broadcast: нет ответа Telegram для {uid}: {_e_s}")
                    break
                if scheduled:
                    raise RuntimeError(f"Неизвестный результат доставки {uid}") from _e_s
                # Delivery may have succeeded even though its response was lost.
                await notify.answer(
                    "⚠️ Рассылка приостановлена: Telegram не подтвердил результат "
                    f"для получателя {uid}. Автоматический повтор заблокирован, "
                    "чтобы не отправить дубль. Нужна проверка доставки.")
                raise RuntimeError(f"Неизвестный результат доставки {uid}") from _e_s
        if _reason != "нет ответа Telegram":
            _lost_row = 0
        if _ok:
            sent += 1
        elif _reason == "заблокировал бота":
            blocked += 1
        else:
            failed += 1
        if scheduled:
            await sb.receipt(pool, scheduled, uid, ids, _ok, "" if _ok else _reason)
        else:
            await _mark(uid, _ok, _reason)
        await asyncio.sleep(0.05 * (max(1, len(ids)) if scheduled else 1))      # ~20 сообщений/сек
        await _status(f"📢 Рассылка… {sent + blocked + failed}/{total}")

    if scheduled:
        return dict(total=total, ok=sent, blocked=blocked, failed=failed)

    try:
        # Состояние под НОМЕРОМ рассылки переживает её окончание. Без этого
        # строчка «номер рассылки …» в отчёте была украшением: досылать по
        # нему было нечем, общее состояние к тому моменту уже стёрто.
        await set_setting(f"bcstate:{bc_id}", await get_setting(_BC_STATE, ""))
    except Exception as _e_keep:
        logging.warning(f"broadcast: состояние {bc_id} не сохранилось: {_e_keep}")
    try:
        await set_setting(_BC_STATE, "")
    except Exception:
        pass

    _txt = (f"✅ <b>Рассылка завершена!</b>\n"
            f"👥 Аудитория: {_aud_name}\n\n"
            f"✅ Доставлено: <b>{sent}</b> из {total}\n"
            f"🚫 Заблокировали бота: {blocked}\n"
            f"❌ Прочие ошибки: {failed}\n\n"
            f"<i>Отметки по каждому сохранены. Если понадобится дослать — "
            f"номер рассылки <code>{bc_id}</code>.</i>")
    # Кнопка досылки — только когда есть КОМУ досылать. Заблокировавшие бота
    # сюда не считаются: им повтор всё равно не дойдёт, а кнопка «дослать 300
    # человек», которая ничего не меняет, хуже её отсутствия.
    _kb_left = None
    if failed:
        _txt += (f"\n\n<i>{failed} не получили из-за ошибок — можно повторить "
                 f"только им, остальных это не заденет.</i>")
        _kb_left = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=f"▶️ Дослать тем, кому не дошло ({failed})",
            callback_data=f"bcres:{bc_id}")]])
    if _edit_fails:
        _txt += (f"\n\n<i>Счётчик по дороге отставал ({_edit_fails} правок "
                 f"Telegram не принял) — на доставку это не влияло.</i>")
    try:
        await status_msg.edit_text(_txt, parse_mode="HTML", reply_markup=_kb_left)
    except Exception:
        await notify.answer(_txt, parse_mode="HTML", reply_markup=_kb_left)


@dp.callback_query(F.data.startswith("bc_go:"), AdminState.waiting_broadcast_btn)
async def adm_broadcast_go(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    kind = cb.data.split(":", 1)[1]
    data = await state.get_data()
    src_chat = data.get("bc_chat"); src_msg = data.get("bc_msg")
    await state.clear()
    await cb.answer("Запускаю…")
    if not src_chat or not src_msg:
        await cb.message.answer("⛔ Потерялось сообщение рассылки. Начни заново.")
        return
    await _do_broadcast(src_chat, src_msg, _bc_button_for(kind), cb.message,
                        btn_spec={"kind": kind},
                        audience=data.get("bc_aud") or "all",
                        partner_id=int(data.get("bc_pid") or 0),
                        partner_tag=data.get("bc_ptag") or "")


@dp.callback_query(F.data == "bc_custom", AdminState.waiting_broadcast_btn)
async def adm_broadcast_custom(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await state.set_state(AdminState.waiting_broadcast_custom)
    await cb.message.answer(
        "🔗 <b>Своя кнопка</b>\n\n"
        "Пришли одной строкой: <code>Текст кнопки | https://ссылка</code>\n\n"
        "Пример: <code>Оформить подписку | https://t.me/neirosetkaa_bot</code>",
        parse_mode="HTML")
    await cb.answer()


@dp.message(AdminState.waiting_broadcast_custom)
async def adm_broadcast_custom_send(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    raw = (message.text or "").strip()
    if "|" not in raw:
        await message.answer("Формат: <code>Текст кнопки | https://ссылка</code>. Попробуй ещё раз.", parse_mode="HTML")
        return
    btn_text, url = [x.strip() for x in raw.split("|", 1)]
    if not btn_text or not (url.startswith("http://") or url.startswith("https://") or url.startswith("tg://")):
        await message.answer("Нужен текст и корректная ссылка (https://…). Попробуй ещё раз.")
        return
    data = await state.get_data()
    src_chat = data.get("bc_chat"); src_msg = data.get("bc_msg")
    await state.clear()
    if not src_chat or not src_msg:
        await message.answer("⛔ Потерялось сообщение рассылки. Начни заново.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=btn_text, url=url)]])
    await _do_broadcast(src_chat, src_msg, kb, message,
                        btn_spec={"text": btn_text, "url": url},
                        audience=data.get("bc_aud") or "all",
                        partner_id=int(data.get("bc_pid") or 0),
                        partner_tag=data.get("bc_ptag") or "")


# ─── Техобслуживание ──────────────────────────────────────

@dp.callback_query(F.data == "adm_maintenance")
async def adm_maintenance(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    try:
        current = await get_setting("maintenance", "0")
        new_val = "0" if current == "1" else "1"
        await set_setting("maintenance", new_val)
        # Режим кэшируется на 10 секунд — сбрасываем кэш, чтобы он
        # применился сразу и в боте, и в мини-аппах.
        from common import maintenance_cache_reset
        maintenance_cache_reset()
        status = "🔴 ВКЛЮЧЁН" if new_val == "1" else "🟢 ВЫКЛЮЧЕН"
        await cb.message.answer(
            f"🔧 <b>Техобслуживание {status}</b>\n\n"
            f"{'Пользователи видят сообщение о техработах.' if new_val == '1' else 'Бот работает в штатном режиме.'}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")]
            ]),
            parse_mode="HTML"
        )
    except Exception as e:
        await cb.message.answer(f"⛔ Ошибка: {e}")
    finally:
        await cb.answer()


# ─── Старый консультант в боте больше не включается ─────────


async def _render_assistant(msg):
    txt = (
        "Консультации в этом боте отключены.\n\n"
        "Клиенты пишут Александру в личку, там отвечает ИИ-помощник. "
        "Каталог, оплата, ссылки на оплату и активация Claude, ChatGPT и остальных подписок остаются здесь.\n\n"
        "Этот экран больше не включает старого консультанта. "
        "Автоответы в личке выключаются отдельно, командой /stop у помощника."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")],
    ])
    try:
        await msg.edit_text(txt, parse_mode="HTML", reply_markup=kb)
    except Exception:
        await msg.answer(txt, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data == "adm_assistant")
async def adm_assistant(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await _render_assistant(cb.message)
    await cb.answer()


@dp.callback_query(F.data == "adm_assistant_toggle")
async def adm_assistant_toggle(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await cb.answer("Старый консультант в боте больше не включается", show_alert=True)
    await _render_assistant(cb.message)


# ─── Кнопка "назад к панели" ──────────────────────────────

# adm_back обработчик выше (adm_back_to_panel)


# ─── АДМИН: промокоды ────────────────────────────────────

@dp.callback_query(F.data == "adm_prices")
async def adm_prices(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer()
        return
    await cb.message.edit_text(
        "\U0001f4b5 <b>\u0420\u0435\u0434\u0430\u043a\u0442\u043e\u0440 \u0446\u0435\u043d \u0438 \u0442\u043e\u0432\u0430\u0440\u043e\u0432</b>\n\n\u0412\u044b\u0431\u0435\u0440\u0438 \u0440\u0430\u0437\u0434\u0435\u043b:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="\U0001f4e6 \u041f\u0430\u043a\u0435\u0442\u044b \u043a\u0440\u0435\u0434\u0438\u0442\u043e\u0432", callback_data="adm_prices_packs")],
            [InlineKeyboardButton(text="\U0001f6cd \u041c\u0430\u0433\u0430\u0437\u0438\u043d \u043f\u043e\u0434\u043f\u0438\u0441\u043e\u043a", callback_data="adm_prices_shop")],
            [InlineKeyboardButton(text="\U0001f3a8 \u0426\u0435\u043d\u044b \u043d\u0430 \u0433\u0435\u043d\u0435\u0440\u0430\u0446\u0438\u0438", callback_data="adm_prices_gen")],
            [InlineKeyboardButton(text="\u2b05\ufe0f \u041d\u0430\u0437\u0430\u0434", callback_data="adm_back")],
        ])
    )
    await cb.answer()


@dp.callback_query(F.data == "adm_prices_packs")
async def adm_prices_packs(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        return
    lines = [f"\u2022 <b>{p['name']}</b> \u2014 {p['credits']} \u043a\u0440 \u0437\u0430 <b>{p['price']}\u20bd</b>" for _, p in CREDIT_PACKS.items()]
    rows = [[InlineKeyboardButton(text=f"\u270f\ufe0f {p['name']} ({p['price']}\u20bd)", callback_data=f"adm_edit_pack:{key}")] for key, p in CREDIT_PACKS.items()]
    rows += [[InlineKeyboardButton(text="\u2795 \u0414\u043e\u0431\u0430\u0432\u0438\u0442\u044c \u043f\u0430\u043a\u0435\u0442", callback_data="adm_add_pack")],
             [InlineKeyboardButton(text="\u2b05\ufe0f \u041d\u0430\u0437\u0430\u0434", callback_data="adm_prices")]]
    await cb.message.edit_text(
        "\U0001f4e6 <b>\u041f\u0430\u043a\u0435\u0442\u044b \u043a\u0440\u0435\u0434\u0438\u0442\u043e\u0432</b>\n\n" + "\n".join(lines),
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_edit_pack:"))
async def adm_edit_pack(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        return
    key = cb.data.split(":")[1]
    p = CREDIT_PACKS.get(key)
    if not p:
        await cb.answer("\u041f\u0430\u043a\u0435\u0442 \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d", show_alert=True); return
    await state.update_data(edit_pack_key=key)
    await cb.message.edit_text(
        f"\u270f\ufe0f <b>\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435 \u043f\u0430\u043a\u0435\u0442\u0430</b>\n\n\u041a\u043b\u044e\u0447: <code>{key}</code>\n\u041d\u0430\u0437\u0432\u0430\u043d\u0438\u0435: <b>{p['name']}</b>\n\u041a\u0440\u0435\u0434\u0438\u0442\u043e\u0432: <b>{p['credits']}</b>\n\u0426\u0435\u043d\u0430: <b>{p['price']}\u20bd</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="\U0001f4b0 \u0426\u0435\u043d\u0430", callback_data=f"adm_pack_field:{key}:price"),
             InlineKeyboardButton(text="\U0001f48e \u041a\u0440\u0435\u0434\u0438\u0442\u044b", callback_data=f"adm_pack_field:{key}:credits")],
            [InlineKeyboardButton(text="\U0001f4dd \u041d\u0430\u0437\u0432\u0430\u043d\u0438\u0435", callback_data=f"adm_pack_field:{key}:name")],
            [InlineKeyboardButton(text="\U0001f5d1 \u0423\u0434\u0430\u043b\u0438\u0442\u044c", callback_data=f"adm_del_pack:{key}")],
            [InlineKeyboardButton(text="\u2b05\ufe0f \u041d\u0430\u0437\u0430\u0434", callback_data="adm_prices_packs")],
        ]))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_pack_field:"))
async def adm_pack_field(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    parts = cb.data.split(":")
    key, field = parts[1], parts[2]
    p = CREDIT_PACKS.get(key, {})
    field_names = {"price": "\u0446\u0435\u043d\u0443 (\u20bd)", "credits": "\u043a\u043e\u043b\u0438\u0447\u0435\u0441\u0442\u0432\u043e \u043a\u0440\u0435\u0434\u0438\u0442\u043e\u0432", "name": "\u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435"}
    await state.update_data(edit_pack_key=key, edit_pack_field=field)
    await state.set_state(AdminEditState.waiting_value)
    await _adm_remember(cb, state)
    await cb.message.edit_text(
        f"\u270f\ufe0f \u0412\u0432\u0435\u0434\u0438 \u043d\u043e\u0432\u043e\u0435 \u0437\u043d\u0430\u0447\u0435\u043d\u0438\u0435 \u0434\u043b\u044f <b>{field_names.get(field, field)}</b>\n\n\u0422\u0435\u043a\u0443\u0449\u0435\u0435: <code>{p.get(field, '')}</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\u274c \u041e\u0442\u043c\u0435\u043d\u0430", callback_data="adm_prices_packs")]]))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_del_pack:"))
async def adm_del_pack(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    key = cb.data.split(":")[1]
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE bot_credit_packs SET enabled=FALSE WHERE key=$1", key)
    CREDIT_PACKS.pop(key, None)
    await cb.answer("\u041f\u0430\u043a\u0435\u0442 \u0443\u0434\u0430\u043b\u0451\u043d", show_alert=True)
    await adm_prices_packs(cb)


@dp.callback_query(F.data == "adm_add_pack")
async def adm_add_pack(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    await state.update_data(edit_pack_key=None, edit_pack_field="new_pack")
    await state.set_state(AdminEditState.waiting_value)
    await _adm_remember(cb, state)
    await cb.message.edit_text(
        "\u2795 <b>\u041d\u043e\u0432\u044b\u0439 \u043f\u0430\u043a\u0435\u0442</b>\n\n\u0424\u043e\u0440\u043c\u0430\u0442:\n<code>\u043a\u043b\u044e\u0447|\u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435|\u043a\u0440\u0435\u0434\u0438\u0442\u044b|\u0446\u0435\u043d\u0430</code>\n\n\u041f\u0440\u0438\u043c\u0435\u0440: <code>p300|\U0001f3c6 \u041c\u0430\u043a\u0441\u0438\u043c\u0443\u043c|3000|1490</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\u274c \u041e\u0442\u043c\u0435\u043d\u0430", callback_data="adm_prices_packs")]]))
    await cb.answer()


@dp.callback_query(F.data == "adm_prices_shop")
async def adm_prices_shop(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    rows = []
    for key, s in SHOP_CATALOG.items():
        _eid = _btn_emoji_id(key, s)
        _cnt = len(s.get('plans', []))
        rows.append([InlineKeyboardButton(
            text=(f"{s['name']} ({_cnt} \u0442\u0430\u0440\u0438\u0444\u043e\u0432)" if _eid
                  else f"{s.get('emoji','')} {s['name']} ({_cnt} \u0442\u0430\u0440\u0438\u0444\u043e\u0432)"),
            callback_data=f"adm_shop_service:{key}",
            **({"icon_custom_emoji_id": _eid} if _eid else {})
        )])
    rows += [[InlineKeyboardButton(text="\u2795 \u0414\u043e\u0431\u0430\u0432\u0438\u0442\u044c \u0441\u0435\u0440\u0432\u0438\u0441", callback_data="adm_add_service")],
             [InlineKeyboardButton(text="\u2b05\ufe0f \u041d\u0430\u0437\u0430\u0434", callback_data="adm_prices")]]
    await cb.message.edit_text("\U0001f6cd <b>\u041c\u0430\u0433\u0430\u0437\u0438\u043d \u043f\u043e\u0434\u043f\u0438\u0441\u043e\u043a</b>",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_shop_service:"))
async def adm_shop_service(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    key = cb.data.split(":")[1]
    s = SHOP_CATALOG.get(key)
    if not s:
        await cb.answer("\u0421\u0435\u0440\u0432\u0438\u0441 \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d", show_alert=True); return
    plans_text = "\n".join([f"  {i}. {p['name']} \u2014 <b>{p['price']}\u20bd</b>" for i, p in enumerate(s['plans'])])
    # \u0422\u0430\u0440\u0438\u0444\u044b
    rows = [[InlineKeyboardButton(text=f"\u270f\ufe0f {p['name']} ({p['price']}\u20bd)", callback_data=f"adm_shop_plan:{key}:{i}")] for i, p in enumerate(s['plans'])]
    # \u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435 \u0441\u0430\u043c\u043e\u0433\u043e \u0441\u0435\u0440\u0432\u0438\u0441\u0430
    rows += [
        [InlineKeyboardButton(text="\ud83d\udcdd \u041d\u0430\u0437\u0432\u0430\u043d\u0438\u0435", callback_data=f"adm_svc_field:{key}:name"),
         InlineKeyboardButton(text="\ud83c\udfad \u042d\u043c\u043e\u0434\u0437\u0438",   callback_data=f"adm_svc_field:{key}:emoji")],
        [InlineKeyboardButton(text="\ud83d\udcc4 \u041e\u043f\u0438\u0441\u0430\u043d\u0438\u0435", callback_data=f"adm_svc_field:{key}:desc")],
        [InlineKeyboardButton(text="\u2795 \u0414\u043e\u0431\u0430\u0432\u0438\u0442\u044c \u0442\u0430\u0440\u0438\u0444",  callback_data=f"adm_add_plan:{key}")],
        [InlineKeyboardButton(text="\ud83d\uddd1 \u0423\u0434\u0430\u043b\u0438\u0442\u044c \u0441\u0435\u0440\u0432\u0438\u0441",  callback_data=f"adm_del_service:{key}")],
        [InlineKeyboardButton(text="\u2b05\ufe0f \u041d\u0430\u0437\u0430\u0434", callback_data="adm_prices_shop")],
    ]
    text = (
        f"{tg_emoji(s)} <b>{s['name']}</b>\n"
        f"<i>{s.get('desc', '')}</i>\n\n"
        + (plans_text if plans_text else "<i>\u0422\u0430\u0440\u0438\u0444\u043e\u0432 \u043d\u0435\u0442</i>")
    )
    await cb.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


# \u2500\u2500\u2500 \u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435 \u043f\u043e\u043b\u0435\u0439 \u0441\u0435\u0440\u0432\u0438\u0441\u0430 (\u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435 / \u044d\u043c\u043e\u0434\u0437\u0438 / \u043e\u043f\u0438\u0441\u0430\u043d\u0438\u0435) \u2500\u2500

@dp.callback_query(F.data.startswith("adm_svc_field:"))
async def adm_svc_field(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    parts = cb.data.split(":")
    key, field = parts[1], parts[2]
    s = SHOP_CATALOG.get(key, {})
    field_labels = {"name": "\u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435", "emoji": "\u044d\u043c\u043e\u0434\u0437\u0438", "desc": "\u043e\u043f\u0438\u0441\u0430\u043d\u0438\u0435"}
    current = s.get(field, "")
    await state.update_data(edit_shop_key=key, edit_shop_plan=None, edit_shop_field=f"svc_{field}")
    await state.set_state(AdminEditState.waiting_value)
    await _adm_remember(cb, state)
    await cb.message.edit_text(
        f"\u270f\ufe0f \u0412\u0432\u0435\u0434\u0438 \u043d\u043e\u0432\u043e\u0435 <b>{field_labels.get(field, field)}</b> \u0434\u043b\u044f <b>{s.get('emoji','')} {s.get('name', key)}</b>\n\n"
        f"\u0422\u0435\u043a\u0443\u0449\u0435\u0435: <code>{current}</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="\u274c \u041e\u0442\u043c\u0435\u043d\u0430", callback_data=f"adm_shop_service:{key}")
        ]])
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_shop_plan:"))
async def adm_shop_plan(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    parts = cb.data.split(":")
    key, plan_idx = parts[1], int(parts[2])
    s = SHOP_CATALOG.get(key, {})
    plans = s.get("plans", [])
    if plan_idx >= len(plans):
        await cb.answer("\u0422\u0430\u0440\u0438\u0444 \u043d\u0435 \u043d\u0430\u0439\u0434\u0435\u043d", show_alert=True); return
    p = plans[plan_idx]
    _manual = (await get_setting(f"manual:{key}:{plan_idx}", "0") or "0") == "1"
    _mline = ("🧾 Ручная выдача: <b>ВКЛ</b> (заказ тебе, без авто-активации)"
              if _manual else "🧾 Ручная выдача: <b>выкл</b> (авто-флоу сервиса)")
    await cb.message.edit_text(
        f"✏️ <b>{s.get('name', key)} — {p['name']}</b>\n\nЦена: <b>{p['price']}₽</b>\n{p.get('desc', '')}\n\n{_mline}",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💰 Цена", callback_data=f"adm_plan_field:{key}:{plan_idx}:price"),
             InlineKeyboardButton(text="📝 Название", callback_data=f"adm_plan_field:{key}:{plan_idx}:name")],
            [InlineKeyboardButton(text="📄 Описание", callback_data=f"adm_plan_field:{key}:{plan_idx}:desc")],
            [InlineKeyboardButton(text=("🧾 Ручная выдача: ВЫКЛ" if _manual else "🧾 Ручная выдача: ВКЛ"),
                                  callback_data=f"adm_plan_manual:{key}:{plan_idx}")],
            [InlineKeyboardButton(text="🗑 Удалить тариф", callback_data=f"adm_del_plan:{key}:{plan_idx}")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm_shop_service:{key}")],
        ]))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_plan_manual:"))
async def adm_plan_manual(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        return
    parts = cb.data.split(":")
    key, plan_idx = parts[1], int(parts[2])
    cur = (await get_setting(f"manual:{key}:{plan_idx}", "0") or "0") == "1"
    await set_setting(f"manual:{key}:{plan_idx}", "0" if cur else "1")
    cb = cb.model_copy(update={"data": f"adm_shop_plan:{key}:{plan_idx}"})  # CallbackQuery в aiogram 3 заморожен — cb.data = … падало
    await adm_shop_plan(cb, state)


@dp.callback_query(F.data.startswith("adm_plan_field:"))
async def adm_plan_field(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    parts = cb.data.split(":")
    key, plan_idx, field = parts[1], int(parts[2]), parts[3]
    s = SHOP_CATALOG.get(key, {})
    p = s.get("plans", [])[plan_idx] if plan_idx < len(s.get("plans", [])) else {}
    field_names = {"price": "\u0446\u0435\u043d\u0443 (\u20bd)", "name": "\u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435", "desc": "\u043e\u043f\u0438\u0441\u0430\u043d\u0438\u0435"}
    await state.update_data(edit_shop_key=key, edit_shop_plan=plan_idx, edit_shop_field=field)
    await state.set_state(AdminEditState.waiting_value)
    await _adm_remember(cb, state)
    await cb.message.edit_text(
        f"\u270f\ufe0f \u0412\u0432\u0435\u0434\u0438 \u043d\u043e\u0432\u043e\u0435 \u0437\u043d\u0430\u0447\u0435\u043d\u0438\u0435 \u0434\u043b\u044f <b>{field_names.get(field, field)}</b>\n\n\u0422\u0435\u043a\u0443\u0449\u0435\u0435: <code>{p.get(field, '')}</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\u274c \u041e\u0442\u043c\u0435\u043d\u0430", callback_data=f"adm_shop_service:{key}")]]))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_del_plan:"))
async def adm_del_plan(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    parts = cb.data.split(":")
    key, plan_idx = parts[1], int(parts[2])
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE bot_shop_items SET enabled=FALSE WHERE key=$1 AND plan_idx=$2", key, plan_idx)
    if key in SHOP_CATALOG and plan_idx < len(SHOP_CATALOG[key]["plans"]):
        SHOP_CATALOG[key]["plans"].pop(plan_idx)
    await cb.answer("\u0422\u0430\u0440\u0438\u0444 \u0443\u0434\u0430\u043b\u0451\u043d", show_alert=True)
    await adm_shop_service(cb)


@dp.callback_query(F.data.startswith("adm_del_service:"))
async def adm_del_service(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    key = cb.data.split(":")[1]
    s = SHOP_CATALOG.get(key, {})
    name = f"{s.get('emoji','')} {s.get('name', key)}"
    # \u041f\u0435\u0440\u0432\u044b\u0439 \u0448\u0430\u0433 \u2014 \u0437\u0430\u043f\u0440\u043e\u0441 \u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u0438\u044f
    await cb.message.edit_text(
        f"\ud83d\uddd1 <b>\u0423\u0434\u0430\u043b\u0438\u0442\u044c \u0441\u0435\u0440\u0432\u0438\u0441?</b>\n\n"
        f"{name}\n\n"
        f"\u26a0\ufe0f \u042d\u0442\u043e \u0434\u0435\u0439\u0441\u0442\u0432\u0438\u0435 \u043d\u0435\u043b\u044c\u0437\u044f \u043e\u0442\u043c\u0435\u043d\u0438\u0442\u044c. \u0412\u0441\u0435 \u0442\u0430\u0440\u0438\u0444\u044b \u0441\u0435\u0440\u0432\u0438\u0441\u0430 \u0431\u0443\u0434\u0443\u0442 \u0443\u0434\u0430\u043b\u0435\u043d\u044b.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="\u2705 \u0414\u0430, \u0443\u0434\u0430\u043b\u0438\u0442\u044c",  callback_data=f"adm_del_service_confirm:{key}")],
            [InlineKeyboardButton(text="\u274c \u041e\u0442\u043c\u0435\u043d\u0430",       callback_data=f"adm_shop_service:{key}")],
        ])
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_del_service_confirm:"))
async def adm_del_service_confirm(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    key = cb.data.split(":")[1]
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE bot_shop_items SET enabled=FALSE WHERE key=$1", key)
    SHOP_CATALOG.pop(key, None)
    await cb.answer("\u0421\u0435\u0440\u0432\u0438\u0441 \u0443\u0434\u0430\u043b\u0451\u043d", show_alert=True)
    await adm_prices_shop(cb)


@dp.callback_query(F.data == "adm_add_service")
async def adm_add_service(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    await state.update_data(edit_shop_key=None, edit_shop_field="new_service")
    await state.set_state(AdminEditState.waiting_value)
    await _adm_remember(cb, state)
    await cb.message.edit_text(
        "➕ <b>Новый сервис</b>\n\n"
        "Отправь 4 строки подряд:\n\n"
        "<code>ключ\n"
        "эмодзи\n"
        "название\n"
        "описание</code>\n\n"
        "Пример:\n"
        "<code>notion\n"
        "📓\n"
        "Notion AI\n"
        "Инструмент для заметок с AI</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="adm_prices_shop")]]))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_add_plan:"))
async def adm_add_plan(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    key = cb.data.split(":")[1]
    await state.update_data(edit_shop_key=key, edit_shop_field="new_plan")
    await state.set_state(AdminEditState.waiting_value)
    await _adm_remember(cb, state)
    sname = SHOP_CATALOG.get(key, {}).get("name", key)
    await cb.message.edit_text(
        f"\u2795 <b>\u041d\u043e\u0432\u044b\u0439 \u0442\u0430\u0440\u0438\u0444 \u0434\u043b\u044f {sname}</b>\n\n\u0424\u043e\u0440\u043c\u0430\u0442:\n<code>\u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435|\u0446\u0435\u043d\u0430|\u043e\u043f\u0438\u0441\u0430\u043d\u0438\u0435</code>\n\n\u041f\u0440\u0438\u043c\u0435\u0440: <code>Business|5000|\u0414\u043b\u044f \u043a\u043e\u043c\u0430\u043d\u0434</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\u274c \u041e\u0442\u043c\u0435\u043d\u0430", callback_data=f"adm_shop_service:{key}")]]))
    await cb.answer()


@dp.callback_query(F.data == "adm_prices_gen")
async def adm_prices_gen(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    await cb.message.edit_text(
        "\U0001f3a8 <b>\u0426\u0435\u043d\u044b \u043d\u0430 \u0433\u0435\u043d\u0435\u0440\u0430\u0446\u0438\u0438</b>\n\n\u0412\u044b\u0431\u0435\u0440\u0438 \u0440\u0430\u0437\u0434\u0435\u043b:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="\U0001f4f7 \u0424\u043e\u0442\u043e-\u043c\u043e\u0434\u0435\u043b\u0438", callback_data="adm_gen_section:image")],
            [InlineKeyboardButton(text="\U0001f3ac \u0412\u0438\u0434\u0435\u043e-\u043c\u043e\u0434\u0435\u043b\u0438", callback_data="adm_gen_section:video")],
            [InlineKeyboardButton(text="\U0001f58c\ufe0f \u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435", callback_data="adm_gen_section:edit")],
            [InlineKeyboardButton(text="\U0001f3c3 \u0410\u043d\u0438\u043c\u0430\u0446\u0438\u044f", callback_data="adm_gen_section:anim")],
            [InlineKeyboardButton(text="🧰 Функции", callback_data="adm_gen_section:tool")],
            [InlineKeyboardButton(text="🎭 Motion Control и улучшение", callback_data="adm_gen_section:service")],
            [InlineKeyboardButton(text="\u2b05\ufe0f \u041d\u0430\u0437\u0430\u0434", callback_data="adm_prices")],
        ]))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_gen_section:"))
async def adm_gen_section(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    section = cb.data.split(":")[1]
    models = _all_models_map().get(section, {})
    rows = [[InlineKeyboardButton(text=f"\u270f\ufe0f {m['name']} \u2014 {m.get('credits',0)} \u043a\u0440{'/\u0441\u0435\u043a' if m.get('unit') == 'sec' else ''}", callback_data=f"adm_edit_gen:{key}:{section}")] for key, m in models.items()]
    rows.append([InlineKeyboardButton(text="\u2b05\ufe0f \u041d\u0430\u0437\u0430\u0434", callback_data="adm_prices_gen")])
    snames = {"tool": "Функции", "service": "Motion Control и улучшение", "image": "\u0424\u043e\u0442\u043e", "video": "\u0412\u0438\u0434\u0435\u043e", "edit": "\u0420\u0435\u0434\u0430\u043a\u0442\u0438\u0440\u043e\u0432\u0430\u043d\u0438\u0435", "anim": "\u0410\u043d\u0438\u043c\u0430\u0446\u0438\u044f"}
    await cb.message.edit_text(f"\U0001f3a8 <b>{snames.get(section, section)}</b>", parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_edit_gen:"))
async def adm_edit_gen(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID: return
    parts = cb.data.split(":")
    key, section = parts[1], parts[2]
    m = _all_models_map().get(section, {}).get(key, {})
    await state.update_data(edit_gen_key=key, edit_gen_section=section, edit_pack_field="gen_credits")
    await state.set_state(AdminEditState.waiting_value)
    await _adm_remember(cb, state)
    await cb.message.edit_text(
        f"\u270f\ufe0f <b>{m.get('name', key)}</b>\n\n\u0422\u0435\u043a\u0443\u0449\u0430\u044f \u0446\u0435\u043d\u0430: <b>{m.get('credits', 0)} \u043a\u0440{'/\u0441\u0435\u043a' if m.get('unit') == 'sec' else ''}</b>\n\n\u0412\u0432\u0435\u0434\u0438 \u043d\u043e\u0432\u043e\u0435 \u043a\u043e\u043b\u0438\u0447\u0435\u0441\u0442\u0432\u043e \u043a\u0440\u0435\u0434\u0438\u0442\u043e\u0432:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\u274c \u041e\u0442\u043c\u0435\u043d\u0430", callback_data=f"adm_gen_section:{section}")]]))
    await cb.answer()


@dp.message(AdminEditState.waiting_value)
async def adm_edit_value(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    data = await state.get_data()
    value = message.text.strip()
    pool = await get_pool()
    field = data.get("edit_pack_field", "")
    pack_key = data.get("edit_pack_key")
    shop_key = data.get("edit_shop_key")
    shop_field = data.get("edit_shop_field", "")
    shop_plan = data.get("edit_shop_plan")
    gen_key = data.get("edit_gen_key")
    gen_section = data.get("edit_gen_section")
    try:
        if field in ("price", "credits", "name") and pack_key:
            val = int(value) if field != "name" else value
            CREDIT_PACKS[pack_key][field] = val
            async with pool.acquire() as conn:
                await conn.execute(f"UPDATE bot_credit_packs SET {field}=$1 WHERE key=$2", val, pack_key)
            await state.clear()
            await _adm_reply(message, state, f"\u2705 {CREDIT_PACKS[pack_key]['name']} \u2192 {field} = <code>{val}</code>", parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\U0001f4e6 \u041a \u043f\u0430\u043a\u0435\u0442\u0430\u043c", callback_data="adm_prices_packs")]]))
        elif field == "new_pack":
            parts = [x.strip() for x in value.split("|")]
            if len(parts) < 4: await _adm_reply(message, state, "\u274c \u0424\u043e\u0440\u043c\u0430\u0442: \u043a\u043b\u044e\u0447|\u043d\u0430\u0437\u0432\u0430\u043d\u0438\u0435|\u043a\u0440\u0435\u0434\u0438\u0442\u044b|\u0446\u0435\u043d\u0430"); return
            nk, nm, nc, np_ = parts[0], parts[1], int(parts[2]), int(parts[3])
            CREDIT_PACKS[nk] = {"name": nm, "credits": nc, "price": np_, "stars": 0, "desc": "", "badge": ""}
            async with pool.acquire() as conn:
                await conn.execute("INSERT INTO bot_credit_packs (key,name,credits,price,sort_order) VALUES ($1,$2,$3,$4,$5) ON CONFLICT (key) DO UPDATE SET name=$2,credits=$3,price=$4,enabled=TRUE", nk, nm, nc, np_, len(CREDIT_PACKS))
            await state.clear()
            await _adm_reply(message, state, f"\u2705 \u041f\u0430\u043a\u0435\u0442 <b>{nm}</b> \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d!", parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\U0001f4e6 \u041a \u043f\u0430\u043a\u0435\u0442\u0430\u043c", callback_data="adm_prices_packs")]]))
        elif shop_field in ("price", "name", "desc") and shop_key and shop_plan is not None:
            val = int(value) if shop_field == "price" else value
            SHOP_CATALOG[shop_key]["plans"][shop_plan][shop_field] = val
            col = {"price": "price", "name": "plan_name", "desc": "plan_desc"}[shop_field]
            async with pool.acquire() as conn:
                # shop_plan — ПОЗИЦИОННЫЙ индекс тарифа (как в SHOP_CATALOG). Он не всегда
                # равен колонке plan_idx в БД, поэтому обновление могло не найти строку и
                # правка «слетала» после деплоя. Обновляем по позиции (тот же порядок сборки).
                _row = await conn.fetchrow(
                    "SELECT plan_idx FROM bot_shop_items WHERE key=$1 AND enabled=TRUE AND plan_idx>=0 "
                    "ORDER BY sort_order, plan_idx OFFSET $2 LIMIT 1", shop_key, shop_plan)
                if _row:
                    await conn.execute(f"UPDATE bot_shop_items SET {col}=$1 WHERE key=$2 AND plan_idx=$3", val, shop_key, _row["plan_idx"])
                else:
                    await conn.execute(f"UPDATE bot_shop_items SET {col}=$1 WHERE key=$2 AND plan_idx=$3", val, shop_key, shop_plan)
            await state.clear()
            await _adm_reply(message, state, f"\u2705 \u041e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u043e!", parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\U0001f6cd \u041c\u0430\u0433\u0430\u0437\u0438\u043d", callback_data="adm_prices_shop")]]))
        elif shop_field in ("svc_name", "svc_emoji", "svc_desc") and shop_key:
            field_map = {"svc_name": "name", "svc_emoji": "emoji", "svc_desc": "desc"}
            col_map   = {"svc_name": "service_name", "svc_emoji": "emoji", "svc_desc": "service_desc"}
            f = field_map[shop_field]
            col = col_map[shop_field]
            if shop_key in SHOP_CATALOG:
                SHOP_CATALOG[shop_key][f] = value
            pool = await get_pool()
            async with pool.acquire() as conn:
                await conn.execute(f"UPDATE bot_shop_items SET {col}=$1 WHERE key=$2", value, shop_key)
            await state.clear()
            svc = SHOP_CATALOG.get(shop_key, {})
            await _adm_reply(
                message, state,
                f"\u2705 {svc.get('emoji','')} <b>{svc.get('name', shop_key)}</b> \u2014 \u043e\u0431\u043d\u043e\u0432\u043b\u0435\u043d\u043e!",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="\u2b05\ufe0f \u041a \u0441\u0435\u0440\u0432\u0438\u0441\u0443", callback_data=f"adm_shop_service:{shop_key}")
                ]])
            )
        elif shop_field == "new_service":
            parts = [x.strip() for x in value.split("\n") if x.strip()]
            if len(parts) < 4:
                await _adm_reply(
                    message, state,
                    "❌ Нужно 4 строки:\n\n<code>ключ\nэмодзи\nназвание\nописание</code>",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="adm_prices_shop")]])
                )
                return
            nk, em, nm, desc = parts[0], parts[1], parts[2], parts[3]
            SHOP_CATALOG[nk] = {"name": nm, "emoji": em, "desc": desc, "plans": []}
            # \u0421\u043e\u0445\u0440\u0430\u043d\u044f\u0435\u043c \u0441\u0435\u0440\u0432\u0438\u0441 \u0432 \u0411\u0414 \u043a\u0430\u043a placeholder (plan_idx=-1, \u0447\u0442\u043e\u0431\u044b \u043d\u0435 \u043f\u043e\u043a\u0430\u0437\u044b\u0432\u0430\u043b\u0441\u044f \u0432 \u043c\u0430\u0433\u0430\u0437\u0438\u043d\u0435)
            # \u041f\u0440\u0438 \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u0438\u0438 \u043f\u0435\u0440\u0432\u043e\u0433\u043e \u0442\u0430\u0440\u0438\u0444\u0430 \u043e\u043d \u043f\u043e\u044f\u0432\u0438\u0442\u0441\u044f \u043d\u043e\u0440\u043c\u0430\u043b\u044c\u043d\u043e
            pool = await get_pool()
            async with pool.acquire() as conn:
                await conn.execute("""
                    INSERT INTO bot_shop_items
                    (key, plan_idx, service_name, emoji, service_desc, plan_name, price, plan_desc, enabled)
                    VALUES ($1, -1, $2, $3, $4, '', 0, '', FALSE)
                    ON CONFLICT (key, plan_idx) DO UPDATE
                    SET service_name=$2, emoji=$3, service_desc=$4
                """, nk, nm, em, desc)
            await state.clear()
            await _adm_reply(message, state, f"\u2705 \u0421\u0435\u0440\u0432\u0438\u0441 <b>{em} {nm}</b> \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d!\n\n\u0422\u0435\u043f\u0435\u0440\u044c \u0434\u043e\u0431\u0430\u0432\u044c \u0442\u0430\u0440\u0438\u0444\u044b \u0447\u0435\u0440\u0435\u0437 \u0440\u0435\u0434\u0430\u043a\u0442\u043e\u0440.", parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\ud83d\udecd \u041c\u0430\u0433\u0430\u0437\u0438\u043d", callback_data="adm_prices_shop")]]))
        elif shop_field == "new_plan" and shop_key:
            parts = [x.strip() for x in value.split("\n") if x.strip()]
            if len(parts) < 3:
                await _adm_reply(
                    message, state,
                    "❌ Нужно 3 строки:\n\n<code>название\nцена (число)\nописание</code>",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"adm_shop_service:{shop_key}")]])
                )
                return
            pn, pr, pd = parts[0], int(parts[1]), parts[2]
            s = SHOP_CATALOG.get(shop_key, {})
            ni = len(s.get("plans", []))
            s.setdefault("plans", []).append({"name": pn, "price": pr, "stars": 0, "desc": pd})
            async with pool.acquire() as conn:
                await conn.execute("INSERT INTO bot_shop_items (key,plan_idx,service_name,emoji,service_desc,plan_name,price,plan_desc) VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (key,plan_idx) DO UPDATE SET plan_name=$6,price=$7,plan_desc=$8,enabled=TRUE",
                    shop_key, ni, s["name"], s.get("emoji",""), s.get("desc",""), pn, pr, pd)
            await state.clear()
            await _adm_reply(message, state, f"\u2705 \u0422\u0430\u0440\u0438\u0444 <b>{pn}</b> \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d!", parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\U0001f6cd \u041c\u0430\u0433\u0430\u0437\u0438\u043d", callback_data="adm_prices_shop")]]))
        elif field == "gen_credits" and gen_key:
            nc = int(value)
            if not 1 <= nc <= 100000:
                await _adm_reply(message, state, "❌ Цена — целое число от 1 до 100000 кредитов. Введи ещё раз:")
                return
            models = _all_models_map().get(gen_section, {})
            if gen_key in models:
                from config import set_model_credits as _smc
                _smc(gen_key, nc)  # вместе с таблицей длительностей
            async with pool.acquire() as conn:
                await conn.execute("INSERT INTO bot_gen_prices (model_key,section,credits) VALUES ($1,$2,$3) ON CONFLICT (model_key) DO UPDATE SET credits=$3", gen_key, gen_section, nc)
            mn = models.get(gen_key, {}).get("name", gen_key)
            await state.clear()
            await _adm_reply(message, state, f"\u2705 <b>{mn}</b> \u2192 <b>{nc} \u043a\u0440</b>", parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="\U0001f3a8 \u041a \u0433\u0435\u043d\u0435\u0440\u0430\u0446\u0438\u044f\u043c", callback_data="adm_prices_gen")]]))
        else:
            await _adm_reply(message, state, "\u274c \u041d\u0435\u0438\u0437\u0432\u0435\u0441\u0442\u043d\u043e\u0435 \u0434\u0435\u0439\u0441\u0442\u0432\u0438\u0435.")
            await state.clear()
    except ValueError:
        await _adm_reply(message, state, "\u274c \u0412\u0432\u0435\u0434\u0438 \u0447\u0438\u0441\u043b\u043e.")
    except Exception as e:
        logging.error(f"adm_edit_value: {e}")
        await _adm_reply(message, state, f"\u274c \u041e\u0448\u0438\u0431\u043a\u0430: {e}")
        await state.clear()



# ══════════════════════════════════════════════════════════
#  УПРАВЛЕНИЕ МОДЕЛЯМИ (вкл/выкл) — /admin → 🤖 Управление моделями
# ══════════════════════════════════════════════════════════

@dp.callback_query(F.data == "adm_models")
async def adm_models(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    rows = [
        [InlineKeyboardButton(text="📷 Фото-модели",        callback_data="adm_models_sec:image")],
        [InlineKeyboardButton(text="🎬 Видео-модели",       callback_data="adm_models_sec:video")],
        [InlineKeyboardButton(text="🖌 Редактирование",     callback_data="adm_models_sec:edit")],
        [InlineKeyboardButton(text="🏃 Анимация",           callback_data="adm_models_sec:anim")],
        [InlineKeyboardButton(text="🧰 Функции (тренды и др.)", callback_data="adm_models_sec:tool")],
        [InlineKeyboardButton(text="⬅️ Назад",              callback_data="adm_back")],
    ]
    total_off = len(DISABLED_MODELS)
    text = (
        f"🤖 <b>Управление моделями</b>\n\n"
        f"Отключено сейчас: <b>{total_off}</b>\n\n"
        f"Выбери раздел чтобы включить или выключить модели.\n"
        f"Отключённые модели не видны пользователям."
    )
    await cb.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()

@dp.callback_query(F.data.startswith("adm_models_sec:"))
async def adm_models_sec(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    section = cb.data.split(":")[1]
    models = _all_models_map().get(section, {})
    rows = []
    for key, m in models.items():
        status = "❌" if key in DISABLED_MODELS else "✅"
        rows.append([InlineKeyboardButton(
            text=f"{status} {m['name']} — {m.get('credits', 0)} кр{'/сек' if m.get('unit') == 'sec' else ''}",
            callback_data=f"adm_toggle_model:{key}:{section}"
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_models")])
    label = _section_label(section)
    off_count = sum(1 for k in models if k in DISABLED_MODELS)
    await cb.message.edit_text(
        f"🤖 <b>{label}</b>\n\n"
        f"✅ — включена  |  ❌ — выключена\n"
        f"Отключено: {off_count} из {len(models)}",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await cb.answer()

@dp.callback_query(F.data.startswith("adm_toggle_model:"))
async def adm_toggle_model(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    parts = cb.data.split(":")
    key, section = parts[1], parts[2]
    models = _all_models_map().get(section, {})
    if key not in models:
        await cb.answer("Модель не найдена", show_alert=True)
        return

    # Переключаем
    new_enabled = key in DISABLED_MODELS  # если сейчас выключена — включаем
    from config import RETIRED_MODELS as _RET
    if new_enabled and key in _RET:
        await cb.answer("Эту модель провайдер отключил навсегда — включить нельзя.", show_alert=True)
        return
    if new_enabled:
        DISABLED_MODELS.discard(key)
    else:
        DISABLED_MODELS.add(key)

    # Сохраняем в БД
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO bot_gen_prices (model_key, section, credits, enabled) "
            "VALUES ($1, $2, $3, $4) ON CONFLICT (model_key) DO UPDATE SET enabled=$4",
            key, section, models[key].get("credits", 10), new_enabled
        )

    m_name = models[key]["name"]
    status_text = "включена ✅" if new_enabled else "выключена ❌"
    await cb.answer(f"{m_name} {status_text}", show_alert=False)

    # Обновляем список
    rows = []
    for k, m in models.items():
        status = "❌" if k in DISABLED_MODELS else "✅"
        rows.append([InlineKeyboardButton(
            text=f"{status} {m['name']} — {m.get('credits', 0)} кр{'/сек' if m.get('unit') == 'sec' else ''}",
            callback_data=f"adm_toggle_model:{k}:{section}"
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_models")])
    label = _section_label(section)
    off_count = sum(1 for k in models if k in DISABLED_MODELS)
    try:
        await cb.message.edit_text(
            f"🤖 <b>{label}</b>\n\n"
            f"✅ — включена  |  ❌ — выключена\n"
            f"Отключено: {off_count} из {len(models)}",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
        )
    except Exception:
        pass


# ══════════════════════════════════════════════════════════
#  СТАТИСТИКА ПРОДАЖ МАГАЗИНА — /admin → 🛍 Продажи магазина
# ══════════════════════════════════════════════════════════

@dp.callback_query(F.data == "adm_shop_sales")
async def adm_shop_sales(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    rows = [
        [InlineKeyboardButton(text="📅 Сегодня",   callback_data="adm_shop_sales_p:day")],
        [InlineKeyboardButton(text="📆 Неделя",    callback_data="adm_shop_sales_p:week")],
        [InlineKeyboardButton(text="🗓 Месяц",     callback_data="adm_shop_sales_p:month")],
        [InlineKeyboardButton(text="⬅️ Назад",     callback_data="adm_back")],
    ]
    await cb.message.edit_text(
        "🛍 <b>Продажи магазина</b>\n\nВыбери период:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await cb.answer()

@dp.callback_query(F.data.startswith("adm_shop_sales_p:"))
async def adm_shop_sales_period(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID: return
    period = cb.data.split(":")[1]

    interval_sql = {"day": "CURRENT_DATE", "week": "NOW() - INTERVAL '7 days'", "month": "NOW() - INTERVAL '30 days'"}
    period_label = {"day": "сегодня", "week": "7 дней", "month": "30 дней"}
    since = interval_sql.get(period, "CURRENT_DATE")

    pool = await get_pool()
    async with pool.acquire() as conn:
        rows_db = await conn.fetch(
            f"SELECT pack, amount_rub, paid_at FROM fk_orders "
            f"WHERE order_id LIKE 'shop_%' AND status='paid' AND paid_at >= {since} "
            f"ORDER BY paid_at DESC"
        )

    total_orders = len(rows_db)
    total_revenue = sum(r["amount_rub"] for r in rows_db)

    # Разбивка по сервисам
    by_service: dict = {}
    for r in rows_db:
        pack = r["pack"] or ""
        # pack формат: "shop:KEY:plan_idx"
        parts = pack.split(":")
        if len(parts) >= 2:
            svc_key = parts[1]
            svc = SHOP_CATALOG.get(svc_key, {})
            svc_name = f"{svc.get('emoji', '')} {svc.get('name', svc_key)}".strip()
        else:
            svc_name = pack or "Неизвестно"
        if svc_name not in by_service:
            by_service[svc_name] = {"count": 0, "revenue": 0}
        by_service[svc_name]["count"] += 1
        by_service[svc_name]["revenue"] += r["amount_rub"]

    # Сортируем по выручке
    sorted_svc = sorted(by_service.items(), key=lambda x: x[1]["revenue"], reverse=True)
    breakdown = "\n".join(
        f"  • {name}: <b>{d['count']} шт</b> — <b>{d['revenue']}₽</b>"
        for name, d in sorted_svc
    ) or "  нет продаж"

    label = period_label.get(period, period)
    text = (
        f"🛍 <b>Продажи магазина за {label}</b>\n\n"
        f"📦 Заказов: <b>{total_orders}</b>\n"
        f"💰 Выручка: <b>{total_revenue}₽</b>\n\n"
        f"<b>По сервисам:</b>\n{breakdown}"
    )
    rows = [
        [InlineKeyboardButton(text="📅 Сегодня",  callback_data="adm_shop_sales_p:day"),
         InlineKeyboardButton(text="📆 Неделя",   callback_data="adm_shop_sales_p:week"),
         InlineKeyboardButton(text="🗓 Месяц",    callback_data="adm_shop_sales_p:month")],
        [InlineKeyboardButton(text="⬅️ Назад",    callback_data="adm_shop_sales")],
    ]
    try:
        await cb.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except Exception:
        await cb.message.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await cb.answer()


@dp.callback_query(F.data == "adm_promos")
async def adm_promos(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    promos = await list_promos(only_active=True, limit=30)
    text = f"🎟 <b>Промокоды (активные)</b>\n\n"
    if not promos:
        text += "<i>Пока нет активных промокодов</i>"
    else:
        for p in promos[:15]:
            kind_label = f"-{p['value']}%" if p['kind'] == 'percent' else f"+{p['value']} кр"
            uses = f"{p['used_count']}/{p['max_uses']}" if p['max_uses'] else f"{p['used_count']}/∞"
            exp = ""
            if p.get('expires_at'):
                exp = f" · до {p['expires_at'].strftime('%d.%m')}"
            _sv = p.get('service_key')
            svc = (" · " + (SHOP_CATALOG.get(_sv, {}) or {}).get('name', _sv)) if _sv else ""
            text += f"<code>{p['code']}</code> {kind_label}{svc} · {uses}{exp}\n"
        if len(promos) > 15:
            text += f"\n...и ещё {len(promos)-15}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Создать", callback_data="adm_promo_create")],
        [InlineKeyboardButton(text="❌ Деактивировать", callback_data="adm_promo_deactivate")],
        [InlineKeyboardButton(text="📋 Показать все (включая неактивные)", callback_data="adm_promo_all")],
        [InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")],
    ])
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "adm_promo_all")
async def adm_promo_all(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    promos = await list_promos(only_active=False, limit=50)
    text = f"🎟 <b>Все промокоды</b>\n\n"
    if not promos:
        text += "<i>Пока нет промокодов</i>"
    else:
        for p in promos[:25]:
            kind_label = f"-{p['value']}%" if p['kind'] == 'percent' else f"+{p['value']} кр"
            uses = f"{p['used_count']}/{p['max_uses']}" if p['max_uses'] else f"{p['used_count']}/∞"
            mark = "" if p['active'] else " ⛔"
            text += f"<code>{p['code']}</code> {kind_label} · {uses}{mark}\n"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ К промокодам", callback_data="adm_promos")],
    ])
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data == "adm_promo_create")
async def adm_promo_create_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await state.set_state(AdmPromoState.waiting_code)
    await cb.message.answer(
        "🎟 <b>Создание промокода</b>\n\n"
        "Введи название кода (латиница, цифры, _ и -):\n"
        "<i>Примеры: NEWYEAR25, BLOGER10, HELLO50</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="adm_promos")],
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdmPromoState.waiting_code, F.text)
async def adm_promo_code_handler(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    code = (message.text or "").strip().upper()

    if data.get("_deact"):
        # Деактивация
        ok = await deactivate_promo(code)
        await state.clear()
        if ok:
            await message.answer(
                f"✅ Промокод <code>{code}</code> деактивирован",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="◀️ К промокодам", callback_data="adm_promos")],
                ]),
                parse_mode="HTML"
            )
        else:
            await message.answer(
                f"❌ Код <code>{code}</code> не найден",
                parse_mode="HTML"
            )
        return

    # Создание - валидация кода
    if not code or not code.replace("_", "").replace("-", "").isalnum():
        await message.answer("❌ Код должен содержать только буквы, цифры, _ и -")
        return
    await state.update_data(code=code)
    await state.set_state(AdmPromoState.waiting_kind)
    await message.answer(
        f"Код: <code>{code}</code>\n\n"
        "Выбери тип:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💸 Скидка (%)", callback_data="admp_kind:percent")],
            [InlineKeyboardButton(text="💎 Бонусные кредиты", callback_data="admp_kind:credits")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="adm_promos")],
        ]),
        parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("admp_kind:"))
async def adm_promo_kind(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    kind = cb.data.split(":")[1]
    await state.update_data(kind=kind)
    await state.set_state(AdmPromoState.waiting_value)
    if kind == "percent":
        prompt = "Введи размер скидки в % (1-99):\n<i>Пример: 20</i>"
    else:
        prompt = "Введи количество кредитов:\n<i>Пример: 50</i>"
    await cb.message.answer(
        prompt,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="adm_promos")],
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdmPromoState.waiting_value)
async def adm_promo_value(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        value = int((message.text or "").strip())
    except ValueError:
        await message.answer("❌ Введи число")
        return
    data = await state.get_data()
    if data["kind"] == "percent" and not (1 <= value <= 99):
        await message.answer("❌ Процент от 1 до 99")
        return
    if data["kind"] == "credits" and value < 1:
        await message.answer("❌ Кредиты должны быть больше 0")
        return
    await state.update_data(value=value)
    await state.set_state(AdmPromoState.waiting_uses)
    await message.answer(
        "Тип использования:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔂 Одноразовый (1 раз)", callback_data="admp_uses:1")],
            [InlineKeyboardButton(text="🔁 Многоразовый (100)", callback_data="admp_uses:100")],
            [InlineKeyboardButton(text="🔁 Многоразовый (1000)", callback_data="admp_uses:1000")],
            [InlineKeyboardButton(text="♾ Без лимита", callback_data="admp_uses:0")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="adm_promos")],
        ])
    )


@dp.callback_query(F.data.startswith("admp_uses:"))
async def adm_promo_uses(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    uses = int(cb.data.split(":")[1])
    await state.update_data(uses=uses)
    await state.set_state(AdmPromoState.waiting_days)
    await cb.message.answer(
        "Срок действия:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="7 дней",  callback_data="admp_days:7"),
             InlineKeyboardButton(text="14 дней", callback_data="admp_days:14")],
            [InlineKeyboardButton(text="30 дней", callback_data="admp_days:30"),
             InlineKeyboardButton(text="90 дней", callback_data="admp_days:90")],
            [InlineKeyboardButton(text="♾ Бессрочно", callback_data="admp_days:0")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="adm_promos")],
        ])
    )
    await cb.answer()


@dp.callback_query(F.data.startswith("admp_days:"))
async def adm_promo_days(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    days = int(cb.data.split(":")[1])
    await state.update_data(days=days)
    data = await state.get_data()
    # Скидка (%) — спрашиваем, на какой сервис действует. Кредиты — на сервис не влияют.
    if data.get("kind") == "percent":
        rows = [[InlineKeyboardButton(text="🌍 Все сервисы", callback_data="admp_svc:all")]]
        _row = []
        for _k, _s in SHOP_CATALOG.items():
            if not _s.get("plans"):
                continue
            _row.append(InlineKeyboardButton(text=_s.get("name", _k), callback_data=f"admp_svc:{_k}"))
            if len(_row) == 2:
                rows.append(_row); _row = []
        if _row:
            rows.append(_row)
        # App Store в каталоге без тарифов (номиналы приходят от поставщика),
        # поэтому выше он не попадал — а код «только для App Store» нужен
        # для веб-каталога. 08.10.2026
        if "appstore" not in [b.callback_data.split(":", 1)[1] for r in rows for b in r]:
            rows.append([InlineKeyboardButton(text="🍎 App Store / iCloud",
                                              callback_data="admp_svc:appstore")])
        rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="adm_promos")])
        await cb.message.answer(
            "На какой сервис действует скидка?\n"
            "<i>«Все сервисы» — промокод сработает на любую покупку.</i>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        await cb.answer()
        return
    await _adm_finish_promo(cb, state, service_key=None)


@dp.callback_query(F.data.startswith("admp_svc:"))
async def adm_promo_svc(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    _svc = cb.data.split(":", 1)[1]
    await _adm_finish_promo(cb, state, service_key=(None if _svc == "all" else _svc))


async def _adm_finish_promo(cb, state, service_key=None):
    data = await state.get_data()
    days = int(data.get("days") or 0)
    ok, msg = await create_promo(
        code=data["code"], kind=data["kind"], value=data["value"],
        max_uses=data["uses"], days_valid=days, service_key=service_key,
    )
    await state.clear()
    if ok:
        kind_label = f"-{data['value']}%" if data['kind'] == 'percent' else f"+{data['value']} кредитов"
        uses_label = f"{data['uses']} раз" if data['uses'] else "без лимита"
        days_label = f"{days} дней" if days else "бессрочно"
        _svc_label = (SHOP_CATALOG.get(service_key, {}) or {}).get("name", service_key) if service_key else "Все сервисы"
        await cb.message.answer(
            f"✅ <b>Промокод создан!</b>\n\n"
            f"<code>{data['code']}</code>\n"
            f"Тип: <b>{kind_label}</b>\n"
            f"Сервис: <b>{_svc_label}</b>\n"
            f"Использований: <b>{uses_label}</b>\n"
            f"Срок: <b>{days_label}</b>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="◀️ К промокодам", callback_data="adm_promos")],
            ]),
            parse_mode="HTML"
        )
    else:
        await cb.message.answer(f"❌ {msg}")
    await cb.answer()


@dp.callback_query(F.data == "adm_promo_deactivate")
async def adm_promo_deact_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    await state.set_state(AdmPromoState.waiting_code)
    await state.update_data(_deact=True)
    await cb.message.answer(
        "❌ <b>Деактивация промокода</b>\n\n"
        "Введи код который хочешь отключить:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Отмена", callback_data="adm_promos")],
        ]),
        parse_mode="HTML"
    )
    await cb.answer()


# Переопределяем обработчик waiting_code чтобы учитывать _deact - УЖЕ ВЫШЕ


# ══════════════════════════════════════════════════════════
#  РЕДАКТИРОВАНИЕ ФОТО ПО РЕФЕРЕНСУ
# ══════════════════════════════════════════════════════════



# ══════════════════════════════════════════════════════════
#  💰 ПРИБЫЛЬ / СЕБЕСТОИМОСТЬ
# ══════════════════════════════════════════════════════════

async def _cost_usd_rate() -> float:
    """Курс доллара для закупа (₽/$), задаётся админом."""
    try:
        return float(await get_setting("cost_usd_rate", "90") or "90")
    except Exception:
        return 90.0


async def _plan_cost_usd(key: str, plan_idx: int) -> float:
    """Цена закупа тарифа в долларах (0 = не задана)."""
    try:
        return float(await get_setting(f"cost_usd:{key}:{plan_idx}", "0") or "0")
    except Exception:
        return 0.0


async def _plan_cost(key: str, plan_idx: int) -> int:
    """Себестоимость тарифа в ₽ = закуп$ × курс закупа. 0 = не задана."""
    usd = await _plan_cost_usd(key, plan_idx)
    if usd <= 0:
        return 0
    return round(usd * await _cost_usd_rate())


async def _build_profit_text(since_sql: str, label: str) -> str:
    pool = await get_pool()
    async with pool.acquire() as conn:
        shop_rows = await conn.fetch(
            f"SELECT pack, COUNT(*) AS cnt, COALESCE(SUM(amount_rub),0) AS rev "
            f"FROM fk_orders WHERE status='paid' AND pack LIKE 'shop:%' AND paid_at >= {since_sql} "
            f"GROUP BY pack"
        )
        nsg_row = await conn.fetchrow(
            f"SELECT COUNT(*) AS cnt, COALESCE(SUM(price_rub),0) AS rev, COALESCE(SUM(price_usd),0) AS usd "
            f"FROM nsgifts_orders WHERE status='fulfilled' AND created_at >= {since_sql}"
        )
        cr_row = await conn.fetchrow(
            f"SELECT COUNT(*) AS cnt, COALESCE(SUM(amount_rub),0) AS rev FROM fk_orders "
            f"WHERE status='paid' AND paid_at >= {since_sql} "
            f"AND (pack IS NULL OR (pack NOT LIKE 'shop:%' AND pack NOT LIKE 'nsg:%'))"
        )

    by_svc: dict = {}
    total_rev = 0
    total_cost = 0
    for r in shop_rows:
        parts = (r["pack"] or "").split(":")
        key = parts[1] if len(parts) > 1 else ""
        idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        svc = SHOP_CATALOG.get(key, {})
        _pref = tg_emoji({**svc, "_key": key})
        nm = f"{_pref} {svc.get('name', key)}".strip()
        _plans = svc.get("plans", [])
        plan_nm = _plans[idx]["name"] if 0 <= idx < len(_plans) else f"#{idx}"
        unit = await _plan_cost(key, idx)
        cost = unit * r["cnt"]
        d = by_svc.setdefault(nm, {"cnt": 0, "rev": 0, "cost": 0, "missing": False, "plans": {}})
        d["cnt"] += r["cnt"]
        d["rev"] += int(r["rev"])
        d["cost"] += cost
        _pl = d["plans"].setdefault(plan_nm, {"cnt": 0, "rev": 0, "cost": 0, "missing": False})
        _pl["cnt"] += r["cnt"]
        _pl["rev"] += int(r["rev"])
        _pl["cost"] += cost
        if unit == 0:
            _pl["missing"] = True
        if unit == 0:
            d["missing"] = True
        total_rev += int(r["rev"])
        total_cost += cost

    lines = [f"💰 <b>Прибыль: {label}</b>\n"]
    for nm, d in sorted(by_svc.items(), key=lambda x: -x[1]["rev"]):
        prof = d["rev"] - d["cost"]
        warn = " ⚠️ себест. не задана" if d["missing"] else ""
        plan_lines = "".join(
            f"\n  • {pn} — {pv['cnt']} шт · {pv['rev']}₽ − {pv['cost']}₽ = "
            f"<b>{pv['rev'] - pv['cost']:+}₽</b>{' ⚠️' if pv.get('missing') else ''}"
            for pn, pv in sorted(d.get("plans", {}).items(), key=lambda x: -x[1]["rev"])
        )
        lines.append(f"\n<b>{nm}</b>: {d['cnt']} шт{plan_lines}\n  {d['rev']}₽ − {d['cost']}₽ = <b>{prof:+}₽</b>{warn}")

    nsg_cnt = nsg_row["cnt"] or 0
    if nsg_cnt:
        rate = await _nsg_usd_rate()
        nsg_rev = int(nsg_row["rev"] or 0)
        nsg_cost = round(float(nsg_row["usd"] or 0) * rate)
        total_rev += nsg_rev
        total_cost += nsg_cost
        _ap = tg_emoji({"_key": "appstore", "emoji": "🍎"})
        lines.append(f"\n<b>{_ap} App Store (автодоставка)</b>: {nsg_cnt} шт\n  {nsg_rev}₽ − {nsg_cost}₽ = <b>{nsg_rev - nsg_cost:+}₽</b>")

    cr_cnt = cr_row["cnt"] or 0
    cr_rev = int(cr_row["rev"] or 0)
    if cr_cnt:
        total_rev += cr_rev
        lines.append(f"\n<b>💳 Кредиты</b>: {cr_cnt} шт · {cr_rev}₽\n  <i>(себестоимость AI не учитывается)</i>")

    commission = round(total_rev * 0.02)  # комиссия FreeKassa 2% на приёме оплат
    profit = total_rev - total_cost - commission
    margin = round(profit / total_rev * 100) if total_rev else 0
    _rate = await _cost_usd_rate()
    _rev_usd = total_rev / _rate if _rate else 0
    _cost_usd = total_cost / _rate if _rate else 0
    _com_usd = commission / _rate if _rate else 0
    _prof_usd = profit / _rate if _rate else 0
    lines.append(
        f"\n━━━━━━━━━━━━━\n"
        f"💵 Выручка: <b>{total_rev}₽</b> (≈ ${_rev_usd:,.0f})\n"
        f"🏦 Комиссия FreeKassa 2%: <b>−{commission}₽</b> (≈ −${_com_usd:,.0f})\n"
        f"📉 Затраты: <b>{total_cost}₽</b> (≈ ${_cost_usd:,.0f})\n"
        f"💰 <b>Прибыль: {profit:+}₽</b> (≈ ${_prof_usd:+,.0f}) · маржа {margin}%\n"
        f"<i>Курс конвертации: {_rate:.0f} ₽/$</i>"
    )
    return "\n".join(lines)


def _kb_profit(period: str = ""):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Сегодня", callback_data="adm_profit_p:day"),
         InlineKeyboardButton(text="7 дней", callback_data="adm_profit_p:week"),
         InlineKeyboardButton(text="30 дней", callback_data="adm_profit_p:month")],
        [InlineKeyboardButton(text="⚙️ Задать себестоимость", callback_data="adm_profit_costs")],
        [InlineKeyboardButton(text="⬅️ Назад в админку", callback_data="adm_back")],
    ])


@dp.callback_query(F.data == "adm_profit")
async def adm_profit_menu(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await cb.answer()
    text = (
        "💰 <b>Прибыль</b>\n\n"
        "Расчёт: выручка − себестоимость за период.\n"
        "Выбери период 👇\n\n"
        "<i>Себестоимость подписок задаётся кнопкой ниже по каждому тарифу. "
        "App Store считается автоматически из закупки.</i>"
    )
    try:
        await cb.message.edit_text(text, reply_markup=_kb_profit(), parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=_kb_profit(), parse_mode="HTML")


@dp.callback_query(F.data.startswith("adm_profit_p:"))
async def adm_profit_period(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await cb.answer()
    period = cb.data.split(":")[1]
    since = {"day": "CURRENT_DATE", "week": "NOW() - INTERVAL '7 days'",
             "month": "NOW() - INTERVAL '30 days'"}.get(period, "CURRENT_DATE")
    label = {"day": "сегодня", "week": "7 дней", "month": "30 дней"}.get(period, "период")
    text = await _build_profit_text(since, label)
    try:
        await cb.message.edit_text(text, reply_markup=_kb_profit(), parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=_kb_profit(), parse_mode="HTML")


async def _profit_costs_view(note: str = ""):
    rate = await _cost_usd_rate()
    rows = [[InlineKeyboardButton(text=f"💱 Курс закупа: {rate:.0f} ₽/$ — изменить", callback_data="adm_pcost_rate")]]
    for key, s in SHOP_CATALOG.items():
        if not s.get("plans"):
            continue
        _eid = _btn_emoji_id(key, s)
        rows.append([InlineKeyboardButton(
            text=(s.get("name", key) if _eid else f"{s.get('emoji','')} {s.get('name', key)}".strip()),
            callback_data=f"adm_pcost_svc:{key}",
            **({"icon_custom_emoji_id": _eid} if _eid else {})
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_profit")])
    head = (note + "\n\n") if note else ""
    text = (head +
            "⚙️ <b>Себестоимость тарифов</b>\n\n"
            "1. Задай <b>курс закупа доллара</b>.\n"
            "2. По каждому тарифу укажи <b>цену закупа в $</b> — рубли посчитаются сами.")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def _pcost_svc_view(key: str, note: str = ""):
    s = SHOP_CATALOG.get(key, {})
    rate = await _cost_usd_rate()
    rows = []
    for i, p in enumerate(s.get("plans", [])):
        usd = await _plan_cost_usd(key, i)
        c_txt = f"${usd:g} (≈{round(usd*rate)}₽)" if usd > 0 else "не задана"
        rows.append([InlineKeyboardButton(
            text=f"{p.get('name','')} · цена {p.get('price',0)}₽ · закуп: {c_txt}",
            callback_data=f"adm_pcost_set:{key}:{i}"
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_profit_costs")])
    head = (note + "\n\n") if note else ""
    text = head + f"⚙️ <b>{s.get('name', key)}</b>\n\nВыбери тариф, чтобы задать цену закупа в $:"
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "adm_profit_costs")
async def adm_profit_costs(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.clear()
    await cb.answer()
    text, kb = await _profit_costs_view()
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data.startswith("adm_pcost_svc:"))
async def adm_profit_cost_svc(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.clear()
    await cb.answer()
    key = cb.data.split(":")[1]
    text, kb = await _pcost_svc_view(key)
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data.startswith("adm_pcost_set:"))
async def adm_profit_cost_set_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    parts = cb.data.split(":")
    key, idx = parts[1], int(parts[2])
    s = SHOP_CATALOG.get(key, {})
    plans = s.get("plans", [])
    p = plans[idx] if idx < len(plans) else {}
    await state.set_state(AdminState.waiting_plan_cost)
    await state.update_data(pcost_key=key, pcost_idx=idx,
                           panel_chat=cb.message.chat.id, panel_mid=cb.message.message_id)
    cur = await _plan_cost_usd(key, idx)
    rate = await _cost_usd_rate()
    text = (
        f"💵 Цена закупа в <b>долларах</b> для <b>{s.get('name', key)} {p.get('name','')}</b>\n"
        f"Цена клиенту: <b>{p.get('price',0)}₽</b>\n"
        f"Курс закупа: <b>{rate:.0f} ₽/$</b>\n"
        f"Текущий закуп: <b>${cur:g}</b>\n\n"
        f"Введи цену закупа в долларах (например 20 или 19.99):"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm_pcost_svc:{key}")]
    ])
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await cb.answer()


@dp.message(AdminState.waiting_plan_cost, F.text)
async def adm_profit_cost_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        val = float(message.text.strip().replace(",", "."))
        assert val >= 0
    except Exception:
        await message.answer("❌ Введи число ≥ 0 (в долларах):")
        return
    data = await state.get_data()
    key = data.get("pcost_key")
    idx = data.get("pcost_idx")
    pchat = data.get("panel_chat")
    pmid = data.get("panel_mid")
    await state.clear()
    if key is None or idx is None:
        await message.answer("⚠️ Сессия истекла, открой раздел заново.")
        return
    await set_setting(f"cost_usd:{key}:{idx}", str(val))
    rate = await _cost_usd_rate()
    rub = round(val * rate)
    s = SHOP_CATALOG.get(key, {})
    plans = s.get("plans", [])
    p = plans[idx] if idx < len(plans) else {}
    price = p.get("price", 0)
    prof = price - rub
    note = (f"✅ {p.get('name','')}: закуп ${val:g} × {rate:.0f}₽ = {rub}₽, "
            f"прибыль {prof:+}₽")
    try:
        await message.delete()
    except Exception:
        pass
    text, kb = await _pcost_svc_view(key, note=note)
    if pchat and pmid:
        try:
            await bot.edit_message_text(text, chat_id=pchat, message_id=pmid,
                                        reply_markup=kb, parse_mode="HTML")
            return
        except Exception:
            pass
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data == "adm_pcost_rate")
async def adm_profit_rate_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.set_state(AdminState.waiting_cost_rate)
    await state.update_data(panel_chat=cb.message.chat.id, panel_mid=cb.message.message_id)
    rate = await _cost_usd_rate()
    text = (
        f"💱 Текущий курс закупа доллара: <b>{rate:.0f} ₽/$</b>\n\n"
        f"Введи новый курс (например 92 или 90.5):"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="adm_profit_costs")]
    ])
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await cb.answer()


@dp.message(AdminState.waiting_cost_rate, F.text)
async def adm_profit_rate_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        val = float(message.text.strip().replace(",", "."))
        assert 1 <= val <= 1000
    except Exception:
        await message.answer("❌ Введи курс — число от 1 до 1000:")
        return
    data = await state.get_data()
    pchat = data.get("panel_chat")
    pmid = data.get("panel_mid")
    await set_setting("cost_usd_rate", str(val))
    await state.clear()
    note = f"✅ Курс закупа: {val:.0f} ₽/$"
    try:
        await message.delete()
    except Exception:
        pass
    text, kb = await _profit_costs_view(note=note)
    if pchat and pmid:
        try:
            await bot.edit_message_text(text, chat_id=pchat, message_id=pmid,
                                        reply_markup=kb, parse_mode="HTML")
            return
        except Exception:
            pass
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


# ══════════════════════════════════════════════════════════
#  🤝 ПРЕМИУМ-РЕФЕРАЛКА
# ══════════════════════════════════════════════════════════

async def _refprem_menu():
    """Текст + клавиатура меню премиум-рефералки."""
    try:
        pct = float(await get_setting("ref_premium_pct", "10") or "10")
    except Exception:
        pct = 10.0
    try:
        cap = float(await get_setting("ref_premium_cap", "0") or "0")
    except Exception:
        cap = 0.0
    partners = await list_ref_premium()

    cap_txt = f"{cap:.0f}₽ / мес" if cap > 0 else "без лимита"
    lines = [
        "🤝 <b>Премиум-рефералка</b>\n",
        f"Глобальный %: <b>{pct:.0f}%</b>",
        f"Месячный лимит: <b>{cap_txt}</b>\n",
        "Партнёр получает % монетками с <b>каждой</b> оплаты своих рефералов.",
    ]
    rows = [
        [InlineKeyboardButton(text=f"✏️ Глобальный % ({pct:.0f}%)", callback_data="adm_refp_pct"),
         InlineKeyboardButton(text="✏️ Лимит/мес", callback_data="adm_refp_cap")],
        [InlineKeyboardButton(text="➕ Добавить партнёра", callback_data="adm_refp_add")],
    ]
    if partners:
        rows.append([InlineKeyboardButton(text="❌ Убрать партнёра", callback_data="adm_refp_delask")])

    if partners:
        lines.append("\n<b>Партнёры:</b>")
        for pr in partners:
            uid = pr["user_id"]
            uname = (pr.get("username") or "").lstrip("@")
            ppct = pr.get("ref_premium_pct")
            ppct_txt = f"{float(ppct):.0f}%" if ppct is not None else f"{pct:.0f}% (глоб.)"
            earned = await premium_ref_earned_this_month(uid)
            refs = pr.get("refs", 0)
            tag = f"@{uname} (<code>{uid}</code>)" if uname else f"<code>{uid}</code>"
            lines.append(
                f"\n• {tag} — <b>{ppct_txt}</b> · рефералов: {refs} · "
                f"за месяц: {earned:.0f}₽"
            )
    else:
        lines.append("\n<i>Партнёров пока нет.</i>")

    rows.append([InlineKeyboardButton(text="⬅️ Назад в админку", callback_data="adm_back")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def _refprem_show(cb):
    text, kb = await _refprem_menu()
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


# ══════════════════════════════════════════════════════════════════════════
#  ПАРТНЁРСКАЯ ПРОГРАММА (B2B): клиенты партнёра видят цены с наценкой
# ══════════════════════════════════════════════════════════════════════════

def _fpct(v) -> str:
    """Процент без лишних нулей: 35 → «35», 35.29 → «35.29»."""
    _v = round(float(v or 0), 2)
    return f"{_v:.0f}" if abs(_v - round(_v)) < 0.005 else f"{_v:.2f}".rstrip("0").rstrip(".")


def _pnum(v, default=0.0) -> float:
    try:
        return float(str(v).strip().replace(",", ".").replace("%", ""))
    except Exception:
        return default


async def _partners_menu():
    rows = await list_partners()
    lines = ["🤝 <b>Партнёрская программа</b>\n",
             "Клиенты партнёра видят цены с наценкой; разница — его доход.",
             "<i>Уступка</i> — насколько дешевле розницы товар уходит партнёру (твоя доля).",
             "<i>Наценка</i> — на сколько дороже розницы видит цену его клиент.\n"]
    if not rows:
        lines.append("Партнёров пока нет.")
    for r in rows:
        _nm = ("@" + r["username"]) if r.get("username") else (tg_name(r.get("full_name")) or "без ника")
        _bal = float(r.get("earned") or 0) - float(r.get("paid") or 0)
        lines.append(
            f"• <b>{_nm}</b> <code>{r['user_id']}</code>\n"
            f"  уступка {float(r.get('partner_discount_pct') or 0):.0f}% · "
            f"наценка {float(r.get('partner_markup_pct') or 0):.0f}% · "
            f"клиентов {r.get('clients') or 0}\n"
            f"  заработал {float(r.get('earned') or 0):.0f} ₽ · "
            f"выплачено {float(r.get('paid') or 0):.0f} ₽ · "
            f"<b>к выплате {_bal:.0f} ₽</b>")
    try:
        _fee = float(await get_setting("fk_fee_pct", "0") or 0)
    except Exception:
        _fee = 0.0
    try:
        _ov = await partners_overview()
    except Exception:
        _ov = {}
    if float(_ov.get("orders") or 0) > 0:
        _turn = float(_ov.get("turnover") or 0)
        _comm = _turn * _fee / 100.0
        _own = float(_ov.get("owner_sum") or 0)
        _psum = float(_ov.get("partners_sum") or 0)
        _pout = float(_ov.get("payouts") or 0)
        lines.insert(4,
            f"📊 <b>Итого по программе</b>\n"
            f"Оборот: <b>{_turn:.0f} ₽</b> (за месяц {float(_ov.get('turnover_month') or 0):.0f} ₽)\n"
            f"Заказов: <b>{int(_ov.get('orders') or 0)}</b> · "
            f"клиентов: <b>{int(_ov.get('clients') or 0)}</b>\n"
            f"Комиссия FK {_fee:.0f}%: −{_comm:.0f} ₽ · партнёрам: −{_psum:.0f} ₽\n"
            f"💰 Тебе чистыми: <b>{_own - _comm:.0f} ₽</b>\n"
            f"Выплачено партнёрам: {_pout:.0f} ₽ · к выплате {_psum - _pout:.0f} ₽\n")
    lines.append(f"\n🏦 Комиссия FreeKassa: <b>{_fee:.0f}%</b> "
                 f"<i>(только для отчётов, доли партнёров не меняет)</i>")
    kb_rows = [[InlineKeyboardButton(text="➕ Добавить партнёра", callback_data="adm_p_add")],
               [InlineKeyboardButton(text="🏦 Комиссия FreeKassa", callback_data="adm_p_fee")]]
    for r in rows:
        _nm = ("@" + r["username"]) if r.get("username") else str(r["user_id"])
        kb_rows.append([InlineKeyboardButton(
            text=f"⚙️ {_nm}", callback_data=f"adm_p_one:{r['user_id']}")])
    kb_rows.append([InlineKeyboardButton(text="◀️ Панель", callback_data="adm_back")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


@dp.callback_query(F.data == "adm_partners")
async def adm_partners_menu(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    await state.clear()
    await cb.answer()
    text, kb = await _partners_menu()
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data == "adm_p_fee")
async def adm_partner_fee_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    await state.set_state(AdminState.waiting_partner_fee)
    try:
        _cur = float(await get_setting("fk_fee_pct", "0") or 0)
    except Exception:
        _cur = 0.0
    await cb.message.answer(
        f"Введи <b>комиссию FreeKassa в процентах</b> (сейчас {_cur:.0f}%).\n\n"
        f"Она нужна только для отчётов: в разделе клиентов будет видно, "
        f"сколько ушло комиссии и сколько осталось чистыми. "
        f"На доли партнёров не влияет.",
        parse_mode="HTML")
    await cb.answer()


@dp.message(AdminState.waiting_partner_fee, F.text)
async def adm_partner_fee_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    _v = _pnum((message.text or "").strip(), -1)
    if not (0 <= _v <= 30):
        await message.answer("❌ Введи число от 0 до 30:")
        return
    await set_setting("fk_fee_pct", str(_v))
    await state.clear()
    await message.answer(f"✅ Комиссия FreeKassa: <b>{_v:.0f}%</b>", parse_mode="HTML")


@dp.callback_query(F.data == "adm_p_add")
async def adm_partner_add_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    await state.set_state(AdminState.waiting_partner_add)
    await cb.message.answer(
        "Введи <b>ID партнёра, уступку и наценку</b> через пробел.\n\n"
        "Пример: <code>123456789 5 20</code>\n"
        "— тебе остаётся розница минус 5%, его клиент видит розницу плюс 20%.\n\n"
        "Если у партнёра будет скидка для клиентов, вместо наценки можно задать "
        "нужный <b>итог</b>: <code>123456789 5 итог 15</code> — бот подберёт наценку сам.\n\n"
        "Проценты потом можно менять, в том числе отдельно по каждому сервису.",
        parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_p_base:"))
async def adm_partner_base_start(cb: CallbackQuery, state: FSMContext):
    """Смена общих процентов из карточки — паритет с мини-аппом.

    Разбор строки тот же, что при добавлении: set_partner() перезаписывает
    ставки существующего партнёра, отдельная ветка не нужна.
    """
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    pid = int(cb.data.split(":")[1])
    _u = await get_user(pid) or {}
    _d = float(_u.get("partner_discount_pct") or 0)
    _m = float(_u.get("partner_markup_pct") or 0)
    _pr = float(_u.get("partner_promo_pct") or 0)
    await state.set_state(AdminState.waiting_partner_add)
    await cb.message.answer(
        f"✏️ <b>Общие проценты партнёра</b> <code>{pid}</code>\n\n"
        f"Сейчас: уступка <b>{_fpct(_d)}%</b> · наценка <b>{_fpct(_m)}%</b>\n"
        f"{_partner_net_line(_m, _pr)}\n\n"
        f"Отправь строкой <code>ID уступка наценка</code> — скопируй и поправь:\n"
        f"<code>{pid} {_fpct(_d)} {_fpct(_m)}</code>\n"
        f"или сразу нужный итог: <code>{pid} {_fpct(_d)} итог 15</code>\n\n"
        f"{_partner_hint(_pr)}",
        parse_mode="HTML")
    await cb.answer()


@dp.message(AdminState.waiting_partner_add, F.text)
async def adm_partner_add_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split()
    if not parts or not parts[0].lstrip("-").isdigit():
        await message.answer("❌ Первым числом — ID партнёра. Пример: <code>123456789 5 20</code>",
                             parse_mode="HTML")
        return
    uid = int(parts[0])
    disc = _pnum(parts[1]) if len(parts) > 1 else 0.0
    _u = await get_user(uid)
    if not _u:
        await message.answer("❌ Такого клиента нет в базе. Пусть сначала напишет боту /start.")
        return
    # Третьим значением можно задать не наценку, а желаемый ИТОГ к рознице:
    # «итог15», «итог 15» или «=15». Наценку под него бот считает сам —
    # целых процентов для ровного итога не хватает (35% даёт +14.7%).
    _rest = " ".join(parts[2:]).strip().lower().replace(" ", "")
    _tgt = None
    for _pfx in ("итог", "="):
        if _rest.startswith(_pfx):
            _tgt = _pnum(_rest[len(_pfx):].lstrip("+"), -1.0)
            break
    if _tgt is not None:
        if not (0 <= _tgt <= 500):
            await message.answer("❌ Итог 0–500%. Пример: <code>"
                                 f"{uid} {_fpct(disc)} итог 15</code>", parse_mode="HTML")
            return
        _promo_cur = float((_u or {}).get("partner_promo_pct") or 0)
        mark = partner_markup_for_target(_tgt, _promo_cur)
    else:
        mark = _pnum(parts[2]) if len(parts) > 2 else 0.0
    if not (0 <= disc <= 100) or not (0 <= mark <= 500):
        await message.answer("❌ Уступка 0–100%, наценка 0–500%. Повтори:")
        return
    _was = bool((_u or {}).get("partner"))
    _promo_now = float((_u or {}).get("partner_promo_pct") or 0)
    await set_partner(uid, True, disc, mark)
    await state.clear()
    _bot_un = (await bot.get_me()).username
    await message.answer(
        f"✅ Партнёр {'обновлён' if _was else 'добавлен'}: <code>{uid}</code>\n"
        f"Уступка {_fpct(disc)}% · наценка {_fpct(mark)}%\n"
        f"{_partner_net_line(mark, _promo_now)}\n\n"
        f"Его ссылка для клиентов:\n"
        f"<code>https://t.me/{_bot_un}?start=ref_{uid}</code>\n\n"
        f"<i>Наценку увидят только НОВЫЕ клиенты, пришедшие по этой ссылке.</i>",
        parse_mode="HTML")


def _partner_net(markup_pct: float, promo_pct: float) -> float:
    """Итог к рознице в процентах: (1+наценка)·(1−скидка) − 1."""
    return ((1.0 + float(markup_pct or 0) / 100.0)
            * (1.0 - float(promo_pct or 0) / 100.0) - 1.0) * 100.0


def _partner_restore_hint(pid: int, disc_pct: float,
                          markup_pct: float, promo_old: float, promo_new: float) -> str:
    """Подсказка после смены скидки: итог уехал, вот готовая строка обратно.

    Наценку при смене скидки бот не трогает — значит итог для клиента
    смещается. Ничего не меняем сами, только показываем команду.
    """
    _before = _partner_net(markup_pct, promo_old)
    _after = _partner_net(markup_pct, promo_new)
    if abs(_before - _after) < 0.1:
        return ""
    _t = round(_before) if abs(_before - round(_before)) < 0.15 else round(_before, 2)
    return (f"\n\n↩️ Итог был <b>{_before:+.1f}%</b>, стал <b>{_after:+.1f}%</b> — "
            f"наценку я не трогал.\nЧтобы вернуть прежний итог, отправь:\n"
            f"<code>{pid} {_fpct(disc_pct)} итог {_fpct(_t)}</code>")


def _partner_hint(promo_pct: float) -> str:
    """Готовая таблица «хочешь итог +N% → ставь наценку M%».

    Наценка и скидка перемножаются, поэтому «30 минус 15 = 15» неверно.
    Считаем обратную задачу: M = ((1 + N/100) / (1 - скидка/100) - 1) * 100.
    """
    _p = float(promo_pct or 0)
    if _p <= 0:
        return ("💡 Скидка выключена — наценка и есть итог: поставишь 15%, "
                "клиент заплатит на 15% больше розницы.")
    _k = 1.0 - _p / 100.0
    if _k <= 0:
        return ""
    _parts = []
    for _n in (10, 15, 20, 25, 30):
        _parts.append(f"+{_n}% → наценка <b>{round(((1 + _n / 100.0) / _k - 1) * 100)}%</b>")
    return ("💡 <b>Проценты перемножаются, а не складываются.</b>\n"
            f"Скидка {_p:.0f}% снимается с уже накрученной цены, поэтому "
            f"наценка 30% и скидка {_p:.0f}% дают не +15%, а меньше.\n"
            "Чтобы итог к рознице был:\n   " + "\n   ".join(_parts) +
            "\n\n✅ Проще: вместо наценки напиши <code>итог 15</code> — "
            "бот сам подберёт точную наценку, чтобы вышло ровно +15%.")


def _partner_net_line(markup_pct: float, promo_pct: float) -> str:
    """Строка «итог к рознице» для карточки партнёра.

    Наценка и скидка ПЕРЕМНОЖАЮТСЯ: скидка снимается с уже накрученной цены,
    а не с розницы. +30% и −15% дают не +15%, а +10.5%. Показываем это явно,
    иначе проценты в панели читаются как складывающиеся.
    """
    _n = ((1.0 + float(markup_pct or 0) / 100.0)
          * (1.0 - float(promo_pct or 0) / 100.0) - 1.0) * 100.0
    _ex = ""
    for _k, _s in SHOP_CATALOG.items():
        _pl = _s.get("plans") or []
        if _pl and int(_pl[0].get("price") or 0) > 0:
            _b = int(_pl[0]["price"])
            # Цену берём той же функцией, что и при показе клиенту: округление
            # двухступенчатое (сначала наценка, потом скидка), и «в один шаг»
            # оно местами расходится на рубль.
            _pay = partner_prices(_b, 0, float(markup_pct or 0),
                                  float(promo_pct or 0))[1]
            _ex = f" — например {_b} ₽ → {_pay} ₽"
            break
    if float(promo_pct or 0) <= 0:
        return f"📈 Итог для клиента: <b>{_n:+.1f}%</b> к рознице{_ex}"
    return (f"📈 Итог для клиента: <b>{_n:+.1f}%</b> к рознице{_ex}\n"
            f"   <i>(наценка и скидка перемножаются, а не складываются)</i>")


@dp.callback_query(F.data.startswith("adm_p_one:"))
async def adm_partner_one(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    await state.clear()
    pid = int(cb.data.split(":")[1])
    st = await partner_stats(pid)
    rates = await list_partner_rates(pid)
    _u = await get_user(pid) or {}
    _nm = ("@" + _u["username"]) if _u.get("username") else (tg_name(_u.get("full_name")) or str(pid))
    _disc = float(_u.get("partner_discount_pct") or 0)
    _mark = float(_u.get("partner_markup_pct") or 0)
    _promo = float(_u.get("partner_promo_pct") or 0)
    _pmode = (_u.get("partner_promo_mode") or "off")
    _pdays = int(_u.get("partner_promo_days") or 0)
    _promo_txt = "выключена"
    if _promo > 0 and _pmode == "days":
        _promo_txt = f"{_promo:.0f}% первые {_pdays} дн. после перехода"
    elif _promo > 0 and _pmode == "first":
        _promo_txt = f"{_promo:.0f}% на первую покупку"
    lines = [f"🤝 <b>{_nm}</b> <code>{pid}</code>\n",
             f"Общие ставки: уступка <b>{_fpct(_disc)}%</b> · наценка <b>{_fpct(_mark)}%</b>",
             f"🏷 Скидка его клиентам: <b>{_promo_txt}</b>",
             _partner_net_line(_mark, _promo),
             f"Клиентов: <b>{st.get('clients') or 0}</b> "
             f"(платящих {st.get('clients_paying') or 0}, конверсия {st.get('conversion') or 0}%)",
             f"Заказов: <b>{st.get('orders') or 0}</b> "
             f"(за месяц {st.get('orders_month') or 0}) · "
             f"средний чек <b>{float(st.get('avg_check') or 0):.0f} ₽</b>",
             f"Оборот: <b>{float(st.get('turnover') or 0):.0f} ₽</b> "
             f"(за месяц {float(st.get('turnover_month') or 0):.0f} ₽)",
             f"Заработал всего: <b>{float(st.get('earned') or 0):.0f} ₽</b> "
             f"(за месяц {float(st.get('earned_month') or 0):.0f} ₽)",
             f"Выплачено: <b>{float(st.get('paid') or 0):.0f} ₽</b>",
             f"💰 <b>К выплате: {float(st.get('balance') or 0):.0f} ₽</b>"]
    try:
        _fee2 = float(await get_setting("fk_fee_pct", "0") or 0)
    except Exception:
        _fee2 = 0.0
    _comm2 = float(st.get("turnover") or 0) * _fee2 / 100.0
    lines.append(f"🏦 Комиссия FK {_fee2:.0f}%: −{_comm2:.0f} ₽ · "
                 f"<b>тебе чистыми {float(st.get('owner_sum') or 0) - _comm2:.0f} ₽</b>")
    if st.get("first_order"):
        lines.append(f"📅 Первый заказ {st['first_order'].strftime('%d.%m.%Y')}"
                     + (f" · последний {st['last_order'].strftime('%d.%m.%Y')}"
                        if st.get("last_order") else ""))
    if rates:
        lines.append("\n<b>Ставки по сервисам</b> (перекрывают общие):")
        for r in rates:
            _s = SHOP_CATALOG.get(r["svc_key"], {}) or {}
            lines.append(f"• {_s.get('name', r['svc_key'])}: уступка "
                         f"{float(r.get('discount_pct') or 0):.0f}% · "
                         f"наценка {float(r.get('markup_pct') or 0):.0f}%")
    _last = await partner_recent_orders(pid, 5)
    if _last:
        lines.append("\n<b>Последние заказы</b>:")
        for o in _last:
            _s = SHOP_CATALOG.get(o["svc_key"] or "", {}) or {}
            lines.append(f"• {_s.get('name', o['svc_key'] or '?')} — "
                         f"оплачено {float(o['paid_amount'] or 0):.0f} ₽, "
                         f"партнёру {float(o['partner_sum'] or 0):.0f} ₽")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏷 Скидка для его клиентов", callback_data=f"adm_p_promo:{pid}")],
        [InlineKeyboardButton(text="👥 Приведённые клиенты", callback_data=f"adm_p_cl:{pid}")],
        [InlineKeyboardButton(text="🧾 Все заказы", callback_data=f"adm_p_ord:{pid}"),
         InlineKeyboardButton(text="📜 Выплаты", callback_data=f"adm_p_pays:{pid}")],
        [InlineKeyboardButton(text="📊 Ставки по сервисам", callback_data=f"adm_p_svcs:{pid}")],
        [InlineKeyboardButton(text="✏️ Изменить общие %", callback_data=f"adm_p_base:{pid}")],
        [InlineKeyboardButton(text="💸 Отметить выплату", callback_data=f"adm_p_pay:{pid}")],
        [InlineKeyboardButton(text="🚫 Убрать из партнёров", callback_data=f"adm_p_off:{pid}")],
        [InlineKeyboardButton(text="◀️ К партнёрам", callback_data="adm_partners")],
    ])
    try:
        await cb.message.edit_text("\n".join(lines), reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer("\n".join(lines), reply_markup=kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_p_promo:"))
async def adm_partner_promo_start(cb: CallbackQuery, state: FSMContext):
    """Скидка, которую партнёр даёт своим клиентам: % + условие."""
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    pid = int(cb.data.split(":")[1])
    _u = await get_user(pid) or {}
    _d = float(_u.get("partner_discount_pct") or 0)
    _m = float(_u.get("partner_markup_pct") or 0)
    _max = partner_promo_max(_d, _m)
    await state.update_data(p_promo_pid=pid, p_promo_max=_max)
    await state.set_state(AdminState.waiting_partner_promo)
    _ex = ""
    for _k, _s in SHOP_CATALOG.items():
        _pl = _s.get("plans") or []
        if _pl:
            _bp = int(_pl[0].get("price") or 0)
            _pv = min(20, _max)
            _f, _c, _o = partner_prices(_bp, _d, _m, _pv)
            _ex = (f"\n\nНа примере «{_s.get('name', _k)} {_pl[0].get('name','')}» "
                   f"(розница {_bp} ₽) при скидке {_pv}%:\n"
                   f"клиент видит <b>{_c} ₽ (−{_pv}%)</b>, тебе <b>{_o} ₽</b>.")
            break
    await cb.message.answer(
        f"🏷 <b>Скидка для клиентов партнёра</b>\n\n"
        f"Скидка снимается с цены, уже накрученной на {_fpct(_m)}%, а не с розницы — "
        f"проценты перемножаются, а не складываются. Клиент видит одну итоговую "
        f"сумму и рядом процент. Скидка действует по условию: кто под него не "
        f"попал, платит полную цену — поэтому процент настоящий.\n\n"
        f"<b>Максимум для этого партнёра: {_max}%</b> — выше цена упала бы ниже "
        f"твоей партнёрской, и ты продавал бы себе в убыток.\n\n"
        f"Введи одной строкой: <code>процент условие [дней]</code>\n"
        f"• <code>20 дней 7</code> — 20% первые 7 дней после перехода\n"
        f"• <code>20 первая</code> — 20% только на первую покупку\n"
        f"• <code>выкл</code> — убрать скидку"
        f"{_ex}",
        parse_mode="HTML")
    await cb.answer()


@dp.message(AdminState.waiting_partner_promo, F.text)
async def adm_partner_promo_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    pid = data.get("p_promo_pid"); _max = int(data.get("p_promo_max") or 0)
    if not pid:
        await state.clear()
        await message.answer("❌ Контекст потерян, открой раздел заново.")
        return
    txt = (message.text or "").strip().lower()
    if txt in ("выкл", "off", "0", "нет", "-"):
        _u0 = await get_user(int(pid)) or {}
        _p0 = float(_u0.get("partner_promo_pct") or 0)
        _d0 = float(_u0.get("partner_discount_pct") or 0)
        _m0 = float(_u0.get("partner_markup_pct") or 0)
        await set_partner_promo(int(pid), 0, "off", 0)
        await state.clear()
        await message.answer(
            "✅ Скидка убрана — клиенты платят полную цену партнёра."
            + _partner_restore_hint(int(pid), _d0, _m0, _p0, 0),
            parse_mode="HTML")
        return
    parts = txt.split()
    pct = _pnum(parts[0], -1) if parts else -1
    if not (0 < pct <= 95):
        await message.answer("❌ Первым числом — процент скидки. Пример: <code>20 дней 7</code>",
                             parse_mode="HTML")
        return
    if pct > _max:
        await message.answer(
            f"❌ Максимум для этого партнёра — <b>{_max}%</b>.\n"
            f"Больше нельзя: цена упала бы ниже твоей партнёрской. "
            f"Чтобы дать глубже — сначала подними ему наценку.",
            parse_mode="HTML")
        return
    _mode = "days"
    _days = 7
    if len(parts) > 1:
        _w = parts[1]
        if _w.startswith("перв") or _w in ("first", "1"):
            _mode, _days = "first", 0
        elif _w.startswith("д") or _w in ("days", "day"):
            _mode = "days"
            _days = int(_pnum(parts[2], 7)) if len(parts) > 2 else 7
            if not (1 <= _days <= 365):
                await message.answer("❌ Срок 1–365 дней. Повтори:")
                return
    # Старую скидку читаем ДО сохранения — по ней считаем, куда уехал итог.
    _u = await get_user(int(pid)) or {}
    _promo_old = float(_u.get("partner_promo_pct") or 0)
    await set_partner_promo(int(pid), pct, _mode, _days)
    await state.clear()
    _cond = f"первые {_days} дн. после перехода" if _mode == "days" else "на первую покупку"
    _d = float(_u.get("partner_discount_pct") or 0)
    _m = float(_u.get("partner_markup_pct") or 0)
    _demo = ""
    for _k, _s in SHOP_CATALOG.items():
        _pl = _s.get("plans") or []
        if _pl:
            _bp = int(_pl[0].get("price") or 0)
            _f, _c, _o = partner_prices(_bp, _d, _m, pct)
            _demo = (f"\n{_partner_net_line(_m, pct)}\n\n"
                     f"«{_s.get('name', _k)} {_pl[0].get('name','')}» "
                     f"(розница {_bp} ₽): клиент видит <b>{_c} ₽ (−{pct:.0f}%)</b>, "
                     f"тебе <b>{_o} ₽</b>, партнёру <b>{_c - _o} ₽</b>.")
            break
    _fix = _partner_restore_hint(int(pid), _d, _m, _promo_old, pct)
    await message.answer(
        f"✅ Скидка <b>{pct:.0f}%</b>, действует {_cond}.{_demo}{_fix}", parse_mode="HTML")


@dp.callback_query(F.data.startswith("adm_p_cl:"))
async def adm_partner_clients(cb: CallbackQuery, state: FSMContext):
    """Кто пришёл по ссылке партнёра: ник, дата, покупки."""
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    await state.clear()
    pid = int(cb.data.split(":")[1])
    rows = await partner_clients(pid, 60)
    try:
        _fee = float(await get_setting("fk_fee_pct", "0") or 0)
    except Exception:
        _fee = 0.0
    _t_paid = sum(float(c.get("paid") or 0) for c in rows)
    _t_part = sum(float(c.get("partner_sum") or 0) for c in rows)
    _comm = _t_paid * _fee / 100.0
    lines = [f"👥 <b>Клиенты партнёра</b> {await _who_user(pid)}\n"]
    if not rows:
        lines.append("По его ссылке пока никто не пришёл.")
    else:
        lines.append(f"Оплачено клиентами: <b>{_t_paid:.0f} ₽</b>")
        if _fee > 0:
            lines.append(f"Комиссия FreeKassa {_fee:.0f}%: <b>−{_comm:.0f} ₽</b>")
        lines.append(f"Доля партнёра: <b>−{_t_part:.0f} ₽</b>")
        lines.append(f"💰 Тебе чистыми: <b>{_t_paid - _comm - _t_part:.0f} ₽</b>\n")
        for c in rows[:40]:
            _nm = ("@" + c["username"]) if c.get("username") else (c.get("full_name") or f"id{c['user_id']}")
            _nm = str(_nm).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            _since = c["created_at"].strftime("%d.%m.%Y") if c.get("created_at") else "—"
            _o = int(c.get("orders") or 0)
            if _o:
                lines.append(f"• <b>{_nm}</b> · с {_since}\n"
                             f"  покупок {_o} на {float(c.get('paid') or 0):.0f} ₽ · "
                             f"партнёру {float(c.get('partner_sum') or 0):.0f} ₽")
            else:
                lines.append(f"• {_nm} · с {_since} — покупок нет")
        if len(rows) > 40:
            lines.append(f"\n<i>…и ещё {len(rows) - 40}. Полный список — в мини-аппе.</i>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ К партнёру", callback_data=f"adm_p_one:{pid}")]])
    _txt = "\n".join(lines)[:4000]
    try:
        await cb.message.edit_text(_txt, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(_txt, reply_markup=kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_p_ord:"))
async def adm_partner_orders(cb: CallbackQuery, state: FSMContext):
    """Все заказы партнёра: что клиент видел, что заплатил, как поделилось."""
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    await state.clear()
    pid = int(cb.data.split(":")[1])
    rows = await partner_all_orders(pid, 25, 0)
    lines = [f"🧾 <b>Заказы партнёра</b> <code>{pid}</code>\n"]
    if not rows:
        lines.append("Заказов пока нет.")
    for o in rows:
        _s = SHOP_CATALOG.get(o.get("svc_key") or "", {}) or {}
        _plans = _s.get("plans") or []
        _pi = int(o.get("plan_idx") or 0)
        _pn = _plans[_pi].get("name", "") if _pi < len(_plans) else ""
        _nm = ("@" + o["username"]) if o.get("username") else f"id{o.get('client_id')}"
        _nm = str(_nm).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        _dt = o["created_at"].strftime("%d.%m %H:%M") if o.get("created_at") else ""
        lines.append(
            f"• <b>{_s.get('name', o.get('svc_key') or '?')}</b> {_pn} · {_dt}\n"
            f"  {_nm} · розница {float(o.get('base_price') or 0):.0f} → "
            f"показано {float(o.get('client_price') or 0):.0f} → "
            f"оплачено <b>{float(o.get('paid_amount') or 0):.0f} ₽</b>\n"
            f"  тебе {float(o.get('owner_sum') or 0):.0f} ₽ · "
            f"партнёру {float(o.get('partner_sum') or 0):.0f} ₽")
    if len(rows) >= 25:
        lines.append("\n<i>Показаны последние 25. Полный список — в мини-аппе.</i>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="◀️ К партнёру", callback_data=f"adm_p_one:{pid}")]])
    _txt = "\n".join(lines)[:4000]
    try:
        await cb.message.edit_text(_txt, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(_txt, reply_markup=kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_p_pays:"))
async def adm_partner_payouts(cb: CallbackQuery, state: FSMContext):
    """История выплат партнёру."""
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    await state.clear()
    pid = int(cb.data.split(":")[1])
    rows = await partner_payouts_list(pid, 30)
    _sum = sum(float(r.get("amount") or 0) for r in rows)
    lines = [f"📜 <b>Выплаты партнёру</b> <code>{pid}</code>\n"]
    if not rows:
        lines.append("Выплат ещё не было.")
    else:
        lines.append(f"Всего выплачено: <b>{_sum:.0f} ₽</b> за {len(rows)} раз(а)\n")
        for r in rows:
            _dt = r["created_at"].strftime("%d.%m.%Y %H:%M") if r.get("created_at") else ""
            _note = str(r.get("note") or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            lines.append(f"• <b>{float(r.get('amount') or 0):.0f} ₽</b> · {_dt}"
                         + (f"\n  <i>{_note}</i>" if _note else ""))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💸 Отметить выплату", callback_data=f"adm_p_pay:{pid}")],
        [InlineKeyboardButton(text="◀️ К партнёру", callback_data=f"adm_p_one:{pid}")]])
    _txt = "\n".join(lines)[:4000]
    try:
        await cb.message.edit_text(_txt, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(_txt, reply_markup=kb, parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_p_svcs:"))
async def adm_partner_services(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    pid = int(cb.data.split(":")[1])
    rates = {r["svc_key"]: r for r in await list_partner_rates(pid)}
    _u = await get_user(pid) or {}
    _d0 = float(_u.get("partner_discount_pct") or 0)
    _m0 = float(_u.get("partner_markup_pct") or 0)
    rows = []
    for k, s in list(SHOP_CATALOG.items())[:40]:
        r = rates.get(k)
        _tag = (f"{float(r.get('discount_pct') or 0):.0f}/{float(r.get('markup_pct') or 0):.0f}"
                if r else f"{_d0:.0f}/{_m0:.0f} общие")
        rows.append([InlineKeyboardButton(text=f"{s.get('name', k)} · {_tag}",
                                          callback_data=f"adm_p_rate:{pid}:{k}")])
    rows.append([InlineKeyboardButton(text="◀️ К партнёру", callback_data=f"adm_p_one:{pid}")])
    try:
        await cb.message.edit_text(
            "📊 <b>Ставки по сервисам</b>\n\n"
            "Формат кнопки: <i>уступка/наценка</i>. «Общие» — своих ставок нет,\n"
            "действуют проценты партнёра на весь каталог.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")
    except Exception:
        pass
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_p_rate:"))
async def adm_partner_rate_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    _, pid, svc = cb.data.split(":", 2)
    await state.update_data(p_rate_pid=int(pid), p_rate_svc=svc)
    await state.set_state(AdminState.waiting_partner_rate)
    _s = SHOP_CATALOG.get(svc, {}) or {}
    _plans = _s.get("plans") or []
    _ex = ""
    if _plans:
        _bp = int(_plans[0].get("price") or 0)
        _ex = f"\n\nСейчас «{_plans[0].get('name','')}» стоит {_bp} ₽ в рознице."
    await cb.message.answer(
        f"Ставки для <b>{_s.get('name', svc)}</b>.\n\n"
        f"Введи <b>уступку и наценку</b> через пробел: <code>5 20</code>\n"
        f"Или слово <code>общие</code> — чтобы вернуть проценты партнёра на весь каталог."
        f"{_ex}",
        parse_mode="HTML")
    await cb.answer()


@dp.message(AdminState.waiting_partner_rate, F.text)
async def adm_partner_rate_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    pid = data.get("p_rate_pid"); svc = data.get("p_rate_svc")
    if not pid or not svc:
        await state.clear()
        await message.answer("❌ Контекст потерян, открой раздел заново.")
        return
    txt = (message.text or "").strip().lower()
    if txt in ("общие", "общая", "сброс", "-"):
        await set_partner_rate(int(pid), svc, None, None)
        await state.clear()
        await message.answer("✅ Свои ставки убраны — действуют общие проценты партнёра.")
        return
    parts = txt.split()
    if len(parts) < 2:
        await message.answer("❌ Нужно два числа: уступка и наценка. Пример: <code>5 20</code>",
                             parse_mode="HTML")
        return
    disc, mark = _pnum(parts[0], -1), _pnum(parts[1], -1)
    if not (0 <= disc <= 100) or not (0 <= mark <= 500):
        await message.answer("❌ Уступка 0–100%, наценка 0–500%. Повтори:")
        return
    await set_partner_rate(int(pid), svc, disc, mark)
    await state.clear()
    _s = SHOP_CATALOG.get(svc, {}) or {}
    _plans = _s.get("plans") or []
    _demo = ""
    if _plans:
        _bp = int(_plans[0].get("price") or 0)
        _f, _c, _o = partner_prices(_bp, disc, mark)
        _demo = (f"\n\nПроверка на тарифе «{_plans[0].get('name','')}» ({_bp} ₽):\n"
                 f"клиент увидит <b>{_c} ₽</b>, тебе останется <b>{_o} ₽</b>, "
                 f"партнёру <b>{_c - _o} ₽</b>.")
    await message.answer(
        f"✅ {_s.get('name', svc)}: уступка <b>{_fpct(disc)}%</b> · наценка <b>{_fpct(mark)}%</b>{_demo}",
        parse_mode="HTML")


@dp.callback_query(F.data.startswith("adm_p_pay:"))
async def adm_partner_payout_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    pid = int(cb.data.split(":")[1])
    st = await partner_stats(pid)
    await state.update_data(p_pay_pid=pid)
    await state.set_state(AdminState.waiting_partner_payout)
    await cb.message.answer(
        f"К выплате сейчас: <b>{float(st.get('balance') or 0):.0f} ₽</b>\n\n"
        f"Введи сумму выплаты (можно с комментарием): <code>5000 сбп 07.09</code>",
        parse_mode="HTML")
    await cb.answer()


@dp.message(AdminState.waiting_partner_payout, F.text)
async def adm_partner_payout_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    data = await state.get_data()
    pid = data.get("p_pay_pid")
    if not pid:
        await state.clear()
        await message.answer("❌ Контекст потерян, открой раздел заново.")
        return
    parts = (message.text or "").strip().split(maxsplit=1)
    amount = _pnum(parts[0], -1) if parts else -1
    if amount <= 0:
        await message.answer("❌ Первым числом — сумма выплаты. Пример: <code>5000 сбп</code>",
                             parse_mode="HTML")
        return
    note = parts[1] if len(parts) > 1 else ""
    await add_partner_payout(int(pid), amount, note)
    await state.clear()
    st = await partner_stats(int(pid))
    await message.answer(
        f"✅ Выплата записана: <b>{amount:.0f} ₽</b>\n"
        f"Осталось к выплате: <b>{float(st.get('balance') or 0):.0f} ₽</b>",
        parse_mode="HTML")
    try:
        await bot.send_message(
            int(pid),
            f"💸 <b>Выплата отправлена</b>\n\nСумма: <b>{amount:.0f} ₽</b>"
            + (f"\n{note}" if note else ""),
            parse_mode="HTML")
    except Exception:
        pass


@dp.callback_query(F.data.startswith("adm_p_off:"))
async def adm_partner_off(cb: CallbackQuery, state: FSMContext):
    """Первое подтверждение: показываем последствия, удаляем только на втором шаге."""
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    pid = int(cb.data.split(":")[1])
    _u = await get_user(pid) or {}
    _nm = ("@" + _u["username"]) if _u.get("username") else (tg_name(_u.get("full_name")) or str(pid))
    try:
        st = await partner_stats(pid)
    except Exception:
        st = {}
    _bal = float(st.get("balance") or 0)
    _cl = int(st.get("clients") or 0)
    _warn = (f"\n\n⚠️ <b>За тобой числится долг {_bal:.0f} ₽</b> — сначала отметь "
             f"выплату, иначе сумма останется висеть в истории." if _bal > 0 else "")
    await cb.message.answer(
        f"🚫 <b>Убрать из партнёров: {_nm}</b> <code>{pid}</code>\n\n"
        f"Что произойдёт:\n"
        f"• его {_cl} клиент(ов) сразу перейдут на обычные цены;\n"
        f"• начисления по новым заказам прекратятся;\n"
        f"• история заказов и выплат сохранится, ничего не удаляется;\n"
        f"• привязка клиентов остаётся — если вернёшь его в партнёры, "
        f"всё заработает как раньше."
        f"{_warn}\n\n"
        f"<b>Подтверждаешь?</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚫 Да, убрать", callback_data=f"adm_p_off2:{pid}")],
            [InlineKeyboardButton(text="↩️ Отмена", callback_data=f"adm_p_one:{pid}")],
        ]),
        parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_p_off2:"))
async def adm_partner_off_confirm(cb: CallbackQuery, state: FSMContext):
    """Второе подтверждение — здесь уже отключаем."""
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    pid = int(cb.data.split(":")[1])
    _u = await get_user(pid) or {}
    _nm = ("@" + _u["username"]) if _u.get("username") else (tg_name(_u.get("full_name")) or str(pid))
    await set_partner(pid, False, 0, 0)
    logging.info(f"admin: партнёр {pid} ({_nm}) убран из партнёров")
    await cb.answer("Партнёр отключён", show_alert=True)
    text, kb = await _partners_menu()
    try:
        await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await cb.message.answer(text, reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data == "adm_refprem")
async def adm_refprem_menu(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.clear()
    await cb.answer()
    await _refprem_show(cb)


@dp.callback_query(F.data == "adm_refp_pct")
async def adm_refp_pct_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.set_state(AdminState.waiting_refp_pct)
    await cb.message.answer(
        "Введи <b>глобальный %</b> премиум-рефералки (например 10 или 7.5):",
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdminState.waiting_refp_pct, F.text)
async def adm_refp_pct_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        val = float(message.text.strip().replace(",", "."))
        assert 0 <= val <= 100
    except Exception:
        await message.answer("❌ Введи число от 0 до 100:")
        return
    await set_setting("ref_premium_pct", str(val))
    await state.clear()
    await message.answer(f"✅ Глобальный % премиум-рефералки: <b>{val:.0f}%</b>", parse_mode="HTML")


@dp.callback_query(F.data == "adm_refp_cap")
async def adm_refp_cap_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.set_state(AdminState.waiting_refp_cap)
    await cb.message.answer(
        "Введи <b>месячный лимит</b> начислений в ₽ на одного партнёра.\n"
        "0 = без лимита:",
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdminState.waiting_refp_cap, F.text)
async def adm_refp_cap_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        val = float(message.text.strip().replace(",", "."))
        assert val >= 0
    except Exception:
        await message.answer("❌ Введи число ≥ 0:")
        return
    await set_setting("ref_premium_cap", str(val))
    await state.clear()
    cap_txt = f"{val:.0f}₽ / мес" if val > 0 else "без лимита"
    await message.answer(f"✅ Месячный лимит: <b>{cap_txt}</b>", parse_mode="HTML")


@dp.callback_query(F.data == "adm_refp_add")
async def adm_refp_add_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.set_state(AdminState.waiting_refp_add)
    await cb.message.answer(
        "Введи <b>ID пользователя</b>, которому дать премиум-рефералку.\n\n"
        "Можно с индивидуальным %: <code>123456789 15</code>\n"
        "Без % — будет использоваться глобальный.",
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdminState.waiting_refp_add, F.text)
async def adm_refp_add_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.strip().split()
    try:
        uid = int(parts[0])
    except Exception:
        await message.answer("❌ Неверный ID. Пример: <code>123456789</code> или <code>123456789 15</code>", parse_mode="HTML")
        return
    pct = None
    if len(parts) > 1:
        try:
            pct = float(parts[1].replace(",", "."))
            assert 0 <= pct <= 100
        except Exception:
            await message.answer("❌ % должен быть числом 0–100. Пример: <code>123456789 15</code>", parse_mode="HTML")
            return
    u = await get_user(uid)
    if not u:
        await message.answer("⚠️ Пользователь не найден в боте (он должен хотя бы раз запустить бота).")
        return
    await set_ref_premium(uid, True, pct)
    await state.clear()
    pct_txt = f"{pct:.0f}%" if pct is not None else "глобальный %"
    await message.answer(
        f"✅ Премиум-рефералка включена для <code>{uid}</code> ({pct_txt}).",
        parse_mode="HTML"
    )


@dp.callback_query(F.data == "adm_refp_delask")
async def adm_refp_del_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True)
        return
    await state.set_state(AdminState.waiting_refp_del)
    await cb.message.answer(
        "Введи <b>ID партнёра</b>, которого убрать из премиум-рефералки:",
        parse_mode="HTML"
    )
    await cb.answer()


@dp.message(AdminState.waiting_refp_del, F.text)
async def adm_refp_del_save(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        uid = int(message.text.strip().split()[0])
    except Exception:
        await message.answer("❌ Неверный ID. Введи числовой ID партнёра:")
        return
    rp = await get_ref_premium(uid)
    if not rp or not rp.get("ref_premium"):
        await state.clear()
        await message.answer(f"⚠️ <code>{uid}</code> не в списке премиум-партнёров.", parse_mode="HTML")
        return
    await set_ref_premium(uid, False, None)
    await state.clear()
    await message.answer(
        f"✅ Партнёр <code>{uid}</code> убран из премиум-рефералки.",
        parse_mode="HTML"
    )


@dp.callback_query(F.data.startswith("adm_resend:"))
async def adm_resend_activation_ask(cb: CallbackQuery, state: FSMContext):
    """Первое подтверждение повторной выдачи кнопки активации.

    Кнопка висит под уведомлением «Истекло окно активации», чтобы не искать
    заказ в админ-панели. Отправка — только на втором шаге: клиенту уходит
    сообщение, случайный тап тут недопустим.
    """
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    _oid = cb.data.split(":", 1)[1]
    _uid = None
    _plan = ""
    try:
        _p = await get_pool()
        async with _p.acquire() as _c:
            _o = await _c.fetchrow(
                "SELECT user_id, pack FROM fk_orders WHERE order_id=$1", _oid)
        if _o:
            _uid = _o["user_id"]
            _pk = _o["pack"] or ""
            if _pk.startswith("shop:"):
                _pp = _pk.split(":")
                _sv = SHOP_CATALOG.get(_pp[1] if len(_pp) > 1 else "", {}) or {}
                _ix = int(_pp[2]) if len(_pp) > 2 and _pp[2].isdigit() else 0
                _pl = _sv.get("plans", [])
                _plan = _pl[_ix].get("name", "") if 0 <= _ix < len(_pl) else ""
    except Exception as _e_o:
        logging.warning(f"adm_resend look-up {_oid}: {_e_o}")
    if not _uid:
        await cb.answer("Заказ не найден", show_alert=True); return
    await cb.message.answer(
        f"📨 <b>Отправить клиенту кнопку активации ещё раз?</b>\n\n"
        f"👤 {await _who_user(_uid)}" + (f" · {_plan}" if _plan else "") + "\n"
        f"🆔 <code>{_oid}</code>\n\n"
        f"Клиенту придёт новое сообщение с кнопкой. Код возьму тот, что уже "
        f"закреплён за заказом; если его нет — новый из пула.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📨 Да, отправить",
                                  callback_data=f"adm_resend2:{_oid}")],
            [InlineKeyboardButton(text="↩️ Отмена", callback_data="adm_resend_no")],
        ]),
        parse_mode="HTML")
    await cb.answer()


@dp.callback_query(F.data.startswith("adm_resend2:"))
async def adm_resend_activation_do(cb: CallbackQuery, state: FSMContext):
    """Второе подтверждение — здесь сообщение клиенту действительно уходит."""
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    try:
        _oid = cb.data.split(":", 1)[1]
    except Exception:
        try: await cb.answer("Не разобрал заказ", show_alert=True)
        except Exception: pass
        return
    # Сеть до Telegram отваливается (12.09.2026: Connection reset by peer на
    # api.telegram.org). Раньше это падало необработанным, и админ видел
    # «Что-то пошло не так» — при том что выдача могла ПРОЙТИ. Поэтому каждый
    # вызов к Telegram здесь отдельно защищён, а исход всегда пишется в лог.
    try:
        await cb.answer("Отправляю…")
    except Exception as _e_ack:
        logging.warning(f"adm_resend2 ack {_oid}: {_e_ack}")
    try:
        _ok, _msg = await gpt_resend_activation(_oid)
    except Exception as _e:
        _ok, _msg = False, f"{type(_e).__name__}: {_e}"
        logging.error(f"adm_resend2 {_oid}: {_e}", exc_info=True)
    logging.warning(f"adm_resend2 {_oid}: ok={_ok} msg={str(_msg)[:200]}")
    _txt = (f"{'✅' if _ok else '❌'} <b>Повторная выдача</b>\n"
            f"🆔 <code>{_oid}</code>\n\n{_msg}")
    for _send in (lambda: cb.message.edit_text(_txt, parse_mode="HTML"),
                  lambda: cb.message.answer(_txt, parse_mode="HTML"),
                  lambda: bot.send_message(ADMIN_ID, _txt, parse_mode="HTML")):
        try:
            await _send()
            break
        except Exception:
            continue
    else:
        # Доложить не вышло вообще — но выдача уже состоялась или нет, и знать
        # об этом важнее, чем о неудачной отправке.
        logging.error(f"adm_resend2 {_oid}: не смог доложить в Telegram, "
                      f"результат был ok={_ok}")


@dp.callback_query(F.data == "adm_resend_no")
async def adm_resend_activation_cancel(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌ Нет доступа", show_alert=True); return
    try:
        await cb.message.edit_text("↩️ Отменено — клиенту ничего не отправлял.")
    except Exception:
        pass
    await cb.answer()


# ─── Рассылка: возобновление после перезапуска ───────────────────────────────
# 17.09.2026: деплой во время рассылки убил её молча — ни сообщения, ни следа.
# Теперь состояние лежит в настройках, и после старта бот сам напоминает.

async def broadcast_resume_notice():
    """Сообщает о рассылке, оборванной перезапуском.

    Это ЦИКЛ, а не одноразовая проверка, и так задумано: _spawn_bg считает
    завершившуюся задачу падением и перезапускает её через минуту — одноразовое
    уведомление слало бы себя в чат снова и снова. Поэтому проверяем раз в
    десять минут, а каждую находку помечаем, чтобы сказать ровно один раз.
    """
    import json as _json_br
    await asyncio.sleep(20)          # даём боту подняться
    while True:
        try:
            await _broadcast_resume_once(_json_br)
        except Exception as _e_l:
            logging.warning(f"broadcast resume: {_e_l}")
        await asyncio.sleep(600)


async def _broadcast_resume_once(_json_br):
    """Одна проверка: есть ли незакрытая рассылка, о которой ещё не сказали."""
    from common import _BC_LOCK
    if _BC_LOCK["busy"]:
        return
    try:
        _raw = await get_setting(_BC_STATE, "")
        if not _raw:
            return
        _st = _json_br.loads(_raw)
    except Exception as _e_br:
        logging.warning(f"broadcast resume: состояние не прочиталось: {_e_br}")
        return
    _bc = _st.get("bc_id") or ""
    if not _bc:
        return
    # Напоминаем ОДИН раз на рассылку, а не каждые десять минут.
    if (await get_setting(f"bcnotified:{_bc}", "")) == "1":
        return
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            _got = await conn.fetchval(
                "SELECT COUNT(*) FROM broadcast_sent WHERE bc_id=$1 AND ok=TRUE", _bc) or 0
    except Exception:
        logging.exception("broadcast resume: не удалось проверить доставки")
        return
    _total = int(_st.get("total") or 0)
    # State may have changed during the database reads above.
    if _BC_LOCK["busy"] or await get_setting(_BC_STATE, "") != _raw:
        return
    if _BC_LOCK["busy"]:
        return
    try:
        await bot.send_message(
            ADMIN_ID,
            f"⚠️ <b>Рассылка не завершена</b>\n\n"
            f"Сохранено незавершённое состояние; отправка сейчас не выполняется.\n"
            f"✅ Успели получить: <b>{_got}</b> из {_total}\n"
            f"🕐 Осталось: <b>{max(0, _total - _got)}</b>\n\n"
            f"При досылке пропущу получателей с подтверждённой доставкой. "
            f"Если отправка остановилась из-за ошибки записи доставки, "
            f"сначала нужно проверить журнал.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="▶️ Дослать оставшимся",
                                      callback_data=f"bcres:{_bc}")],
                [InlineKeyboardButton(text="✖️ Забыть эту рассылку",
                                      callback_data=f"bcdrop:{_bc}")],
            ]))
        # Помечаем ТОЛЬКО после успешной отправки. Пометка до неё означала бы:
        # сообщение не ушло — и больше не уйдёт никогда, а рассылка так и
        # осталась бы недоделанной без единого напоминания.
        await set_setting(f"bcnotified:{_bc}", "1")
    except Exception as _e_s:
        logging.warning(f"broadcast resume: не отправилось, повторю через "
                        f"10 минут: {_e_s}")


@dp.callback_query(F.data.startswith("bcres:"))
async def adm_broadcast_resume(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    import json as _json_r
    _bc = cb.data.split(":", 1)[1]
    try:
        _st = _json_r.loads(await get_setting(_BC_STATE, "") or "{}")
    except Exception:
        _st = {}
    if _st.get("bc_id") != _bc:
        # Рассылка могла завершиться штатно — тогда общего состояния уже нет,
        # но своё, под номером, сохранено. Иначе кнопка «дослать» под отчётом
        # отвечала бы «неактуально» сразу после рассылки.
        try:
            _st = _json_r.loads(await get_setting(f"bcstate:{_bc}", "") or "{}")
        except Exception:
            _st = {}
    if _st.get("bc_id") != _bc:
        await cb.answer("Эта рассылка уже неактуальна", show_alert=True)
        return
    from common import broadcast_claim, broadcast_release
    why = broadcast_claim("")
    if why:
        await cb.answer("Рассылка уже выполняется. Повторная отправка не запущена.", show_alert=True)
        return
    handed_over = False
    try:
        await cb.answer("Продолжаю…")
        try:
            await cb.message.edit_text("▶️ Досылаю оставшимся…")
        except Exception:
            pass
        markup = _bc_markup_from_spec(_st.get("btn") or {})
        chat, msg = int(_st["chat"]), int(_st["msg"])
        pid = int(_st.get("pid") or 0)
        handed_over = True
        await _do_broadcast(chat, msg, markup, cb.message,
                            btn_spec=_st.get("btn") or {}, bc_id=_bc,
                            fingerprint="", claimed=True,
                            audience=_st.get("aud") or "all", partner_id=pid,
                            partner_tag=_st.get("ptag") or "")
    finally:
        if not handed_over:
            broadcast_release()



@dp.callback_query(F.data.startswith("bcdrop:"))
async def adm_broadcast_drop(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("❌", show_alert=True); return
    from common import _BC_LOCK
    if _BC_LOCK["busy"]:
        await cb.answer("Рассылка ещё выполняется. Удалять её состояние нельзя.", show_alert=True)
        return
    current = json.loads(await get_setting(_BC_STATE, "") or "{}")
    if current.get("bc_id") != cb.data.split(":", 1)[1] or _BC_LOCK["busy"]:
        await cb.answer("Эта кнопка уже неактуальна", show_alert=True)
        return
    await set_setting(_BC_STATE, "")
    await cb.answer("Забыл")
    try:
        await cb.message.edit_text(
            "✖️ Рассылка снята с продолжения. Отметки о доставке остались в базе.")
    except Exception:
        pass


@dp.message(F.text.regexp(r"^/balance(@\S+)?(\s+\d+)?$"), StateFilter("*"))
async def admin_balance_report(message: Message):
    """Откуда у клиента кредиты и монетки и куда они делись."""
    if message.from_user.id != ADMIN_ID:
        return
    _parts = (message.text or "").split()
    if len(_parts) < 2:
        await message.answer(
            "Формат: <code>/balance ID</code>\n\n"
            "<i>Показывает, откуда у клиента кредиты и монетки и куда они "
            "делись: партии кредитов со сроками, списания монеток по заказам. "
            "Ничего не меняет.</i>", parse_mode="HTML")
        return
    await message.answer("💰 Собираю…")
    from common import balance_report, tg_chunks
    try:
        _t = await balance_report(int(_parts[1]))
    except Exception as _e:
        logging.warning(f"/balance: {_e}")
        await message.answer(f"⚠️ Не смог собрать: {_e}")
        return
    for _chunk in tg_chunks(_t):
        await message.answer(_chunk, parse_mode="HTML")



# ── «🧹 Очистить fulfilled» под сообщением «в пуле есть потраченные коды» ──
# Александр 19.11.2026. Убираем из пула ТОЛЬКО коды, которые сайт прямо сейчас
# называет «fulfilled» (активация завершена). «claimed» не трогаем — это
# середина процесса, такой код ещё может дозреть у клиента.
# Коды удаляются из пула (кроме тех, по которым сейчас идёт активация клиента).
@dp.callback_query(F.data == "gpt_purge_fulfilled")
async def cb_gpt_purge_fulfilled(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("Только для администратора", show_alert=True)
        return
    await cb.answer("Сверяю с сайтом…")
    try:
        from common import gpt_pool_audit
        from db import get_pool
        _audit = await gpt_pool_audit(include_reserved=True)
        _ful = [c for c, v in (_audit.get("spent") or [])
                if "fulfilled" in str(v).lower()]
        _left = [(c, v) for c, v in (_audit.get("spent") or [])
                 if "fulfilled" not in str(v).lower()]
        n = 0
        if _ful:
            pool = await get_pool()
            async with pool.acquire() as conn:
                # Удаляем из пула совсем (Александр 20.11.2026: пометка «used»
                # оставляла код в сверке). Код, по которому идёт активация
                # клиента (есть живой резерв), не трогаем.
                r = await conn.execute(
                    "DELETE FROM gpt_codes WHERE code = ANY($1::text[]) "
                    "AND NOT EXISTS (SELECT 1 FROM gpt_pending_activations p "
                    "WHERE p.code = gpt_codes.code)", _ful)
            try:
                n = int(str(r).split()[-1])
            except Exception:
                n = len(_ful)
        logging.info(f"gpt_purge_fulfilled: убрано {n}: {_ful}")
        txt = (f"🧹 <b>Удалено fulfilled: {n} из {len(_ful)}</b>\n"
               + "\n".join(f"• <code>{c}</code>" for c in _ful[:20]))
        if _left:
            txt += ("\n\n⏳ <b>Оставил (не fulfilled):</b>\n"
                    + "\n".join(f"• <code>{c}</code> — {v}" for c, v in _left[:15]))
        if not _ful and not _left:
            txt = "✅ Потраченных кодов в пуле уже нет."
        await cb.message.edit_text(txt, parse_mode="HTML")
    except Exception as e:
        logging.error(f"gpt_purge_fulfilled: {e}", exc_info=True)
        await cb.message.answer(f"❌ Не удалось очистить: {str(e)[:200]}")


# ── /other_tiers — тарифы «Другой сервис» 10$…100$ с шагом 1$ (Александр 20.11.2026) ──
# Цена = $ × 100 − 10 ₽ (60$ → 5990₽). Закуп $ = номиналу тарифа.
# Повторный запуск безопасен: тарифы с уже существующим названием пропускаются.
@dp.message(F.text.startswith("/other_tiers"), StateFilter("*"))
async def admin_other_tiers(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    from config import SHOP_CATALOG
    from db import get_pool
    _key = next((k for k, v in SHOP_CATALOG.items()
                 if "другой" in str((v or {}).get("name", "")).lower()), None)
    if not _key:
        await message.answer("❌ Не нашёл в каталоге сервис «Другой сервис».")
        return
    scat = SHOP_CATALOG[_key]
    plans = scat.setdefault("plans", [])
    have = {(p.get("name") or "").strip() for p in plans}
    added, skipped = [], []
    pool = await get_pool()
    # Описание у этих тарифов не нужно (Александр 20.11.2026): убираем
    # автоматическое «Оплата подписки другого сервиса на …» у уже созданных.
    async with pool.acquire() as conn:
        _cl = await conn.execute(
            "UPDATE bot_shop_items SET plan_desc='' WHERE key=$1 "
            "AND plan_desc LIKE 'Оплата подписки другого сервиса на%'", _key)
    for _p in plans:
        if str(_p.get("desc") or "").startswith("Оплата подписки другого сервиса на"):
            _p["desc"] = ""
    for usd in range(10, 101):
        name, price = f"{usd}$", usd * 100 - 10
        if name in have:
            skipped.append(name); continue
        runtime_idx = len(plans)
        async with pool.acquire() as conn, conn.transaction():
            new_idx = int(await conn.fetchval(
                "SELECT COALESCE(MAX(plan_idx),-1) FROM bot_shop_items WHERE key=$1", _key)) + 1
            new_sort = int(await conn.fetchval(
                "SELECT COALESCE(MAX(sort_order),-1) FROM bot_shop_items WHERE key=$1", _key)) + 1
            await conn.execute(
                "INSERT INTO bot_shop_items (key, plan_idx, service_name, emoji, service_desc, "
                "plan_name, price, stars, plan_desc, sort_order) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
                _key, new_idx, scat.get("name", _key), scat.get("emoji", ""), scat.get("desc", ""),
                name, price, 0, "", new_sort)
            await conn.execute(
                "INSERT INTO settings (key,value) VALUES ($1,$2) "
                "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
                f"cost_usd:{_key}:{runtime_idx}", str(usd))
        plans.append({"name": name, "price": price, "stars": 0,
                      "desc": "", "_db_plan_idx": new_idx})
        added.append(f"{name} — {price}₽ (закуп {usd}$)")
    await message.answer(
        f"🧩 <b>{scat.get('name')}</b>\n\n"
        + ("✅ Добавлено:\n" + "\n".join(f"• {a}" for a in added) if added else "Новых тарифов нет.")
        + (f"\n\n⏭ Уже были: {', '.join(skipped)}" if skipped else ""),
        parse_mode="HTML")
