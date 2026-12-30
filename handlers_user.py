# -*- coding: utf-8 -*-
# Auto-split module "handlers_user" — part of Neirosetkaa-bot (refactored from bot.py).
import asyncio, logging, os, re, uuid, base64, hashlib, hmac, json, time
import datetime
import datetime as _dt_tz
import time as _time_module
import asyncpg
import aiohttp
from aiohttp import web
import anthropic
from section_cover import show_section, show_text, RETRY_ADVICE
import referrals
from traffic import parse_start
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, ChatMemberUpdated, InlineKeyboardMarkup,
    InlineKeyboardButton, CallbackQuery,
    LabeledPrice, PreCheckoutQuery, BufferedInputFile,
    ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.filters import ChatMemberUpdatedFilter, JOIN_TRANSITION, StateFilter, Command
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from config import (
    brand_min_credits,
    ADMIN_ID, ADMIN_USERNAME, CHANNEL_ID, FREE_CREDITS, PERSONAL_USERNAME, REF_BONUS, REF_WELCOME_CREDITS,
    SHOP_CATALOG, WELCOME_BACK, WELCOME_NEW, bot, dp, is_admin,
    strip_surrogates, tg_name, COINS_REF_PERCENT, COINS_REF_REPEAT_PERCENT, _ref_bonus_for_count,
)
from db import (
    add_credits_batch, ensure_user, fk_get_order, get_coins, get_credits, get_gen_count,
    get_pool, get_user, is_blocked, attach_partner_client,
    mark_started, get_setting, set_setting,
)
from keyboards import (
    _eib, kb_image_brands, kb_main, kb_reply, kb_video_brands, tg_emoji_ui,
    kb_generations, kb_gen_back_row, welcome_services,
)
from common import (
    _who_user,
    _show_profile, fk_credit_paid_order,
)

async def _support_resend_prompt(message: Message, payload: str):
    """Карточка заказа клиента и кнопка повторной активации для владельца.

    Ничего не выдаёт сама: кнопка ведёт в прежний обработчик adm_resend2,
    который проверяет владельца и вызывает gpt_resend_activation.
    """
    _m = re.fullmatch(r"resend_(\d{1,20})_(\d{1,20})", payload or "")
    if not _m:
        await message.answer("Не разобрал ссылку повторной активации.")
        return
    _cuid, _ref = int(_m.group(1)), _m.group(2)
    _pool = await get_pool()
    async with _pool.acquire() as _c:
        _rows = await _c.fetch(
            "SELECT order_id, num, fk_intid, status, pack, amount_rub FROM fk_orders "
            "WHERE user_id=$1 AND (num::text=$2 OR fk_intid=$2) ORDER BY num DESC LIMIT 3",
            _cuid, _ref)
    if not _rows:
        await message.answer(
            f"Заказ <code>{_ref}</code> у клиента <code>{_cuid}</code> не найден. "
            f"Проверьте номер в админ-панели.", parse_mode="HTML")
        return
    if len(_rows) > 1:
        await message.answer(
            f"По номеру <code>{_ref}</code> у клиента <code>{_cuid}</code> найдено несколько заказов. "
            f"Выдайте активацию из админ-панели.", parse_mode="HTML")
        return
    _o = _rows[0]
    _pack = str(_o["pack"] or "")
    _plan = ""
    if _pack.startswith("shop:"):
        _pp = _pack.split(":")
        _sv = SHOP_CATALOG.get(_pp[1] if len(_pp) > 1 else "", {}) or {}
        _ix = int(_pp[2]) if len(_pp) > 2 and _pp[2].isdigit() else 0
        _pl = _sv.get("plans", [])
        _plan = ((_sv.get("name") or (_pp[1] if len(_pp) > 1 else "")) + " · "
                 + (_pl[_ix].get("name", "") if 0 <= _ix < len(_pl) else ""))
    _oid = str(_o["order_id"])
    _kb = None
    if len(("adm_resend2:" + _oid).encode()) <= 64:
        _kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📨 Выдать повторную активацию", callback_data=f"adm_resend2:{_oid}")],
            [InlineKeyboardButton(text="↩️ Отмена", callback_data="adm_resend_no")]])
    await message.answer(
        "📨 <b>Повторная активация по обращению в личке</b>\n\n"
        f"👤 {await _who_user(_cuid)}\n"
        + (f"📦 {_plan}\n" if _plan else "")
        + f"🧾 Заказ #{_o['num']}" + (f" · FreeKassa {_o['fk_intid']}" if _o["fk_intid"] else "") + "\n"
        + f"💳 Статус оплаты: <b>{_o['status']}</b>" + (f" · {_o['amount_rub']} ₽" if _o["amount_rub"] is not None else "") + "\n"
        + f"🆔 <code>{_oid}</code>\n\n"
        + ("Клиенту придёт новое сообщение с кнопкой активации. Код возьму тот, что закреплён за заказом; если его нет — новый из пула."
           if _kb else "Номер заказа слишком длинный для кнопки. Выдайте активацию из админ-панели."),
        parse_mode="HTML", reply_markup=_kb)


@dp.message(F.text.startswith("/start"), StateFilter("*"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    uid = message.from_user.id

    # Помощник в личке присылает владельцу ссылку /start resend_<клиент>_<номер заказа>.
    # Только для владельца. Сама выдача идёт прежней кнопкой со вторым подтверждением.
    try:
        _sp = (message.text or "").strip().split()
        if uid == ADMIN_ID and len(_sp) > 1 and _sp[1].startswith("resend_"):
            await _support_resend_prompt(message, _sp[1])
            return
    except Exception as _e_rs:
        logging.warning(f"support resend prompt: {_e_rs}")

    # Заблокированный юзер получает короткое сообщение и ничего не происходит
    if await is_blocked(uid):
        await message.answer("🚫 Ваш аккаунт заблокирован. Для уточнений - напишите @neirosetkaalex")
        return

    parts = message.text.strip().split()
    rid, source = parse_start(parts[1] if len(parts) > 1 else "")
    if len(parts) != 2 or parts[0].split("@")[0] != "/start":
        source = None
    referred_by = None
    if rid is None:
        rid = await referrals.pending_referrer(uid)
    if rid is not None:
        try:
            if rid != uid:
                # Проверяем что пригласивший не заблокирован (иначе можно ему рефбонусами нагадить)
                if await is_blocked(rid):
                    await referrals.touch(rid, uid, "blocked")
                else:
                    referred_by = rid
                    # Взаимные приглашения: если ЭТОТ пользователь уже значится
                    # пригласившим для rid, связь не засчитываем — иначе пара
                    # аккаунтов «приглашает» друг друга и качает бонусы.
                    try:
                        _r_owner = await get_user(rid)
                        if _r_owner and _r_owner.get("referred_by") == uid:
                            logging.info(f"ref: взаимное приглашение uid={uid} rid={rid} — игнорируем")
                            referred_by = None
                            await referrals.touch(rid, uid, "mutual")
                    except Exception:
                        pass
        except ValueError:
            pass

    existing = await get_user(uid)
    is_new = existing is None
    # Строка в базе есть — это ещё не «старый клиент». Раньше её заводил вход
    # в канал, и человек, подписавшийся раньше, чем открыл реф-ссылку,
    # терял приглашение навсегда. started_at IS NULL — бота он не открывал,
    # значит этот /start и есть его первый приход, и приглашение засчитываем.
    _never_started = bool(existing) and existing.get("started_at") is None \
        and not existing.get("referred_by") and not existing.get("partner_id")
    _first_time = is_new or _never_started

    # ── Партнёрская ссылка (B2B) ────────────────────────────────────────────
    # Если пригласивший — ПАРТНЁР, клиент закрепляется за ним отдельной связью
    # (partner_id) и обычным рефералом НЕ становится: партнёру идёт только его
    # доля с наценки, никаких кредитов и монеток сверху. Закрепляем лишь новых.
    _partner_ref = None
    if referred_by:
        try:
            _pu = await get_user(referred_by)
            if _pu and _pu.get("partner"):
                if _first_time:
                    _partner_ref = referred_by
                    await referrals.touch(referred_by, uid, "partner")
                elif existing.get("partner_id") != referred_by:
                    # Старые клиенты к партнёру не переходят — так договорились.
                    await referrals.touch(referred_by, uid, "partner_old")
                referred_by = None      # обычную рефералку для партнёра выключаем
        except Exception as _e_pr:
            logging.warning(f"partner ref check {referred_by}: {_e_pr}")

    await ensure_user(
        uid,
        message.from_user.username or '',
        message.from_user.full_name,
        referred_by=referred_by if is_new else None,
        source=source,
    )
    # Два «Старт» подряд могли прийти одновременно, и строку успел завести
    # соседний, без пригласившего. Поэтому смотрим, что реально записалось.
    if is_new and referred_by:
        is_new = ((await get_user(uid)) or {}).get("referred_by") == referred_by
        if is_new:
            await referrals.touch(referred_by, uid, "attached")
    # Человек уже был в базе: закрепляем, если он ещё ничего не покупал
    # (правила — в referrals.py). Итог любого перехода остаётся в журнале.
    if referred_by and not is_new:
        try:
            _res, _bonus = await referrals.attach_by_link(uid, referred_by)
            await referrals.touch(referred_by, uid, _res)
            if _res == "attached":
                await referrals._send(
                    referred_by,
                    f"🎉 <b>По твоей ссылке пришёл новый пользователь!</b>\n\n"
                    f"💰 <b>+{REF_BONUS} кредитов</b> начислятся тебе, когда он сделает первую покупку.")
                await referrals._send(
                    uid, f"🤝 Приглашение от друга засчитано: <b>+{_bonus} кредитов</b> уже на балансе.")
            elif _res not in ("same", "mutual", "unknown"):
                # «same» — тот же друг нажал «Старт» ещё раз: он засчитан, и
                # писать «не засчитан» нельзя. Остальным — раз на пару.
                _flag = f"ref_notcounted:{referred_by}:{uid}"
                if not await get_setting(_flag, ""):
                    await set_setting(_flag, "1")
                    _why = {"other": "он уже закреплён за другим пригласившим",
                            "partner": "он уже закреплён за другим пригласившим",
                            "bought": "он уже покупал в боте раньше"}.get(
                                _res, "он уже давно пользуется ботом")
                    await referrals._send(
                        referred_by,
                        f"ℹ️ По твоей ссылке перешёл человек, но приглашение не засчитано: {_why}.")
        except Exception as _e_lr:
            logging.error(f"ref: закрепление {uid} за {referred_by}: {_e_lr}", exc_info=True)
    try:
        await mark_started(uid)
    except Exception as _e_ms:
        logging.warning(f"mark_started {uid}: {_e_ms}")
    if _partner_ref:
        try:
            if await attach_partner_client(uid, _partner_ref):
                logging.info(f"partner: клиент {uid} закреплён за партнёром {_partner_ref}")
                try:
                    await bot.send_message(
                        _partner_ref,
                        "🏢 <b>Новый клиент по твоей ссылке</b>\n\n"
                        "Он видит цены с твоей наценкой. Доход начислится после оплаты.",
                        parse_mode="HTML")
                except Exception:
                    pass
        except Exception as _e_ap:
            logging.error(f"attach_partner_client {uid}->{_partner_ref}: {_e_ap}")
    credits = await get_credits(uid)
    is_admin = (uid == ADMIN_ID)

    # Уведомляем пригласившего
    if is_new and referred_by:
        try:
            await bot.send_message(
                referred_by,
                f"🎉 <b>По твоей ссылке зарегистрировался новый пользователь!</b>\n\n"
                f"💰 <b>+{REF_BONUS} кредитов</b> начислятся тебе, когда он сделает первую покупку.\n"
                f"🎁 Другу уже начислено <b>{REF_WELCOME_CREDITS} кредитов</b>.",
                parse_mode="HTML"
            )
        except Exception:
            pass

    if is_new:
        ref_line = "🤝 Тебя пригласил друг — бонус уже на балансе!\n" if referred_by else ""
        text = WELCOME_NEW.format(
            name=tg_name(message.from_user.first_name),
            services=welcome_services(),
            credits=credits,
            channel=ADMIN_USERNAME,
            ref_line=ref_line,
        )
    else:
        gen_count = await get_gen_count(uid)
        # Монетки показываем ТОЛЬКО тем, у кого они есть, и сразу говорим, что
        # с ними делать. 18.09.2026 клиент решил, что монетки «куда-то
        # пропали», хотя они лежали на месте — он просто нигде их не видел.
        # Нулевая строка у большинства только мешала бы.
        try:
            _coins = float(await get_coins(uid) or 0)
        except Exception:
            _coins = 0.0
        _coins_line = (f"\n🪙 Монетки: <b>{_coins:.0f} ₽</b> — ими можно оплатить "
                       f"подписку в магазине") if _coins >= 1 else ""
        text = WELCOME_BACK.format(
            name=tg_name(message.from_user.first_name),
            credits=credits,
            gen_count=gen_count,
            channel=ADMIN_USERNAME,
            coins_line=_coins_line,
        )

    if parts[1:] == ["payment_card"]:
        from handlers_cards import start
        return await start(message, uid)
    await message.answer("Быстрые действия доступны на клавиатуре под чатом.",
                         reply_markup=kb_reply(is_admin), parse_mode="HTML")
    await show_section(message, "start", text, kb_main(message.from_user.id))

    # Deep-link из мини-аппки (лента рекомендаций): /start shop_<key> — открыть сервис
    if len(parts) > 1 and parts[1].startswith("shop_"):
        _svc_key = parts[1][5:]
        try:
            from handlers_shop import build_service_screen
            _t, _kb = await build_service_screen(_svc_key, uid, message.from_user.username)
            if _t:
                await message.answer(_t, reply_markup=_kb, parse_mode="HTML")
        except Exception as _e:
            logging.error(f"deep-link shop_{_svc_key}: {_e}")
    # Кнопка «Пополнить» в Фотобудке: /start credits
    elif len(parts) > 1 and parts[1] == "credits":
        await message.answer(
            "Кредиты нужны для фото и видео. Выбери пакет, и можно возвращаться в Фотобудку.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="Купить кредиты", callback_data="menu_buy")]]))
    # Deep-link App Store / iCloud из мини-аппки → выбор региона (NS Gifts)
    elif len(parts) > 1 and parts[1] == "nsgapple":
        try:
            await message.answer(
                "🍎 <b>Пополнение App Store / iCloud</b>\n\n"
                "Нажми кнопку — выберешь регион своего Apple ID и сумму пополнения 👇",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🍎 Выбрать регион", callback_data="nsg_start")]]))
        except Exception as _e:
            logging.error(f"deep-link nsgapple: {_e}")


@dp.callback_query(F.data == "show_profile")
async def show_profile_cb(cb: CallbackQuery):
    await cb.answer()
    await _show_profile(cb.message, cb.from_user, edit=True)


@dp.message(F.text.startswith("/sub"), StateFilter("*"))
async def cmd_sub(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    import datetime as _dt
    parts = (message.text or "").split(maxsplit=4)
    if len(parts) < 2:
        await message.answer(
            "📋 <b>Управление подписками</b>\n\n"
            "Команды:\n"
            "<code>/sub add USER_ID СЕРВИС ДАТА [ТАРИФ]</code>\n"
            "<code>/sub list USER_ID</code>\n"
            "<code>/sub del SUB_ID</code>\n\n"
            "Форматы даты: <code>01.08.2026</code> или <code>+30</code> (дней)",
            parse_mode="HTML"
        )
        return
    action = parts[1].lower()
    pool = await get_pool()
    if action == "add" and len(parts) >= 5:
        try:
            uid = int(parts[2])
            service = parts[3]
            date_str = parts[4].split()[0]
            plan = parts[4].split()[1] if len(parts[4].split()) > 1 else ""
            if date_str.startswith("+"):
                expires = _dt.datetime.now() + _dt.timedelta(days=int(date_str[1:]))
            elif "." in date_str:
                expires = _dt.datetime.strptime(date_str, "%d.%m.%Y")
            else:
                expires = _dt.datetime.strptime(date_str, "%Y-%m-%d")
            async with pool.acquire() as conn:
                sub_id = await conn.fetchval("""
                    INSERT INTO user_subscriptions
                    (user_id, service_key, service_name, plan_name, expires_at, created_by)
                    VALUES ($1,$2,$3,$4,$5,$6) RETURNING id
                """, uid, service.lower(), service, plan, expires, ADMIN_ID)
            exp_str = expires.strftime("%d.%m.%Y")
            await message.answer(
                f"✅ Подписка добавлена!\n\n"
                f"👤 ID: {uid}\n📦 {service} {plan}\n📅 До: <b>{exp_str}</b>\n🆔 Sub ID: {sub_id}",
                parse_mode="HTML"
            )
            try:
                await bot.send_message(uid,
                    f"🎉 <b>Подписка активирована!</b>\n\n"
                    f"📦 <b>{service} {plan}</b>\n📅 Действует до: <b>{exp_str}</b>\n\n"
                    f"👤 Мой профиль → видно все подписки",
                    parse_mode="HTML")
            except Exception:
                pass
        except (ValueError, IndexError) as e:
            await message.answer(f"❌ Ошибка: {e}")
    elif action == "list" and len(parts) >= 3:
        uid = int(parts[2])
        async with pool.acquire() as conn:
            subs = await conn.fetch(
                "SELECT id, service_name, plan_name, expires_at, is_active FROM user_subscriptions WHERE user_id=$1 ORDER BY expires_at DESC LIMIT 10", uid)
        if not subs:
            await message.answer(f"📋 У {uid} нет подписок")
            return
        lines = []
        now = _dt.datetime.now()
        for s in subs:
            st = "✅" if s["is_active"] and s["expires_at"] > now else "❌"
            exp = s["expires_at"].strftime("%d.%m.%Y")
            lines.append(f"{st} [{s['id']}] {s['service_name']} {s['plan_name']} - до {exp}")
        await message.answer("📋 <b>Подписки:</b>\n\n" + "\n".join(lines), parse_mode="HTML")
    elif action == "del" and len(parts) >= 3:
        async with pool.acquire() as conn:
            await conn.execute("UPDATE user_subscriptions SET is_active=FALSE WHERE id=$1", int(parts[2]))
        await message.answer(f"✅ Подписка #{parts[2]} деактивирована")
    else:
        await message.answer("❌ Неверный формат. /sub - справка")


@dp.message(F.text.startswith("/credit"), StateFilter("*"))
async def cmd_credit(message: Message):
    """Быстрое зачисление кредитов. /credit ORDER_ID или /credit UID СУММА.

    Примеры:
    /credit 603210532_1777318959
    /credit 603210532 150
    """
    if message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer(
            "<b>Использование:</b>\n\n"
            "<code>/credit ORDER_ID</code> - зачислить pending заказ из БД\n"
            "<code>/credit UID СУММА</code> - добавить кредиты юзеру\n\n"
            "<b>Примеры:</b>\n"
            "<code>/credit 603210532_1777318959</code>\n"
            "<code>/credit 603210532 150</code>",
            parse_mode="HTML"
        )
        return

    arg1 = parts[1]

    # Вариант 1: /credit ORDER_ID - зачислить по существующему заказу
    if "_" in arg1:
        order_id = arg1
        try:
            db_order = await fk_get_order(order_id)
            if not db_order:
                await message.answer(f"❌ Заказ <code>{order_id}</code> не найден в БД", parse_mode="HTML")
                return

            if db_order["status"] == "paid":
                await message.answer(
                    f"⚠️ Заказ уже зачислен ранее.\n"
                    f"Юзер: {await _who_user(db_order['user_id'])}\n"
                    f"Кредитов: {db_order['credits']}",
                    parse_mode="HTML"
                )
                return

            # Зачисляем через общую функцию (с уведомлением юзера и атомарной защитой)
            payment = {
                "user_id": db_order["user_id"],
                "credits": db_order["credits"],
                "amount":  db_order["amount_rub"],
                "promo_code": db_order.get("promo_code"),
            }
            success = await fk_credit_paid_order(order_id, payment, source="manual_admin")
            if success:
                await message.answer(
                    f"✅ <b>Зачислено!</b>\n\n"
                    f"Юзер: {await _who_user(db_order['user_id'])}\n"
                    f"Кредитов: {db_order['credits']}\n"
                    f"Сумма: {db_order['amount_rub']}₽",
                    parse_mode="HTML"
                )
            else:
                await message.answer("⚠️ Заказ уже был зачислен (race condition)")
        except Exception as e:
            await message.answer(f"❌ Ошибка: <code>{e}</code>", parse_mode="HTML")
        return

    # Вариант 2: /credit UID СУММА - добавить кредиты напрямую
    if len(parts) < 3:
        await message.answer("❌ Укажи сумму: <code>/credit UID СУММА</code>", parse_mode="HTML")
        return

    try:
        target_uid = int(arg1)
        credits_to_add = int(parts[2])
    except ValueError:
        await message.answer("❌ UID и СУММА должны быть числами", parse_mode="HTML")
        return

    try:
        await add_credits_batch(target_uid, credits_to_add, source="admin_manual", days_valid=0)
        new_balance = await get_credits(target_uid)

        # Уведомляем юзера
        try:
            await bot.send_message(
                target_uid,
                f"🎉 <b>Зачислены кредиты!</b>\n\n"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"💎 <b>Зачислено:</b> +{credits_to_add} кредитов\n"
                f"💵 <b>Баланс:</b> <b>{new_balance} кр</b>\n"
                f"━━━━━━━━━━━━━━━━━━━\n\n"
                f"Можешь начинать генерацию! 🚀",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🖼️ Создать фото", callback_data="menu_image"),
                     InlineKeyboardButton(text="🎬 Создать видео", callback_data="menu_video")],
                ])
            )
        except Exception as e:
            logging.error(f"/credit notify user error: {e}")

        await message.answer(
            f"✅ <b>Зачислено!</b>\n\n"
            f"Юзер: {await _who_user(target_uid)}\n"
            f"Кредитов: +{credits_to_add}\n"
            f"Новый баланс: <b>{new_balance}</b>",
            parse_mode="HTML"
        )
    except Exception as e:
        await message.answer(f"❌ Ошибка: <code>{e}</code>", parse_mode="HTML")


@dp.callback_query(F.data == "noop")
async def noop_handler(cb: CallbackQuery):
    await cb.answer()


@dp.callback_query(F.data == "back_main")
async def back_main(cb: CallbackQuery, state: FSMContext):
    current = await state.get_data()
    # A queued Cancel from the confirmation screen can arrive during checkout.
    # The invoice or instant coin delivery still owns this message.
    if (current.get("checkout_method") or current.get("oid")) and isinstance(current.get("card"), dict) and (
            current["card"].get("msg") == cb.message.message_id):
        return await new_main_from_photo(cb, state)
    await state.clear()
    credits = await get_credits(cb.from_user.id)
    text = f"<b>Главное меню</b>\n\n{tg_name(cb.from_user.first_name)}, твой баланс: <b>{credits} кр</b>"
    await show_section(cb.message, "start", text, kb_main(cb.from_user.id), edit=True)
    await cb.answer()

@dp.callback_query(F.data == "menu_gen")
async def menu_gen(cb: CallbackQuery, state: FSMContext):
    """Папка «Генерации» (04.12.2026): изображение, видео, редактирование,
    анимация, избранное и покупка кредитов. Кнопки ведут в те же разделы."""
    await state.clear()
    credits = await get_credits(cb.from_user.id)
    text = (f"<b>Генерации</b> · баланс: <b>{credits} кр</b>\n\n"
            "<i>Создай фото или видео, отредактируй снимок или оживи его.</i>")
    await show_section(cb.message, "gen", text, kb_generations(cb.from_user.id), edit=True)
    await cb.answer()


# ══════════════════════════════════════════════════════════
#  БАЛАНС / ОПЛАТА
# ══════════════════════════════════════════════════════════

@dp.message(F.text == "/ref", StateFilter("*"))
async def cmd_ref(message: Message):
    """Команда /ref - показать реферальную ссылку."""
    uid = message.from_user.id
    pool = await get_pool()
    async with pool.acquire() as conn:
        total_refs = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referred_by=$1", uid) or 0
        paid_refs  = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referred_by=$1 AND ref_bonus_paid=TRUE", uid) or 0
    me = await bot.get_me()
    ref_link = f"https://t.me/{me.username}?start=ref_{uid}"
    user_coins = await get_coins(uid)
    next_bonus = _ref_bonus_for_count(paid_refs)
    await message.answer(
        f"\U0001f91d <b>Пригласить друга</b>\n\n"
        f"<b>За следующего оплатившего друга тебе +{next_bonus} кредитов, другу при регистрации +{REF_WELCOME_CREDITS}!</b>\n\n"
        f"❓ <b>Как работает:</b>\n"
        f"1\u20e3 Поделись своей ссылкой\n"
        f"2\u20e3 Друг регистрируется \u2192 он получает <b>+{REF_WELCOME_CREDITS} кредитов</b>\n"
        f"3\u20e3 Друг делает первую покупку \u2192 ты получаешь <b>кредиты по уровню</b> и <b>{COINS_REF_PERCENT * 100:g}% монетками</b> с этой покупки\n"
        f"4\u20e3 С каждой следующей покупки друга \u2192 ещё <b>{COINS_REF_REPEAT_PERCENT * 100:g}% монетками</b>\n\n"
        f"Размер кредитного бонуса растёт с уровнем: от {_ref_bonus_for_count(0)} до {_ref_bonus_for_count(50)} кредитов.\n"
        f"Бонусные кредиты действуют 30 дней. Монетки можно тратить на покупки в боте.\n"
        f"Кредиты дают только за первую покупку друга, монетки капают со всех его покупок.\n\n"
        f"\U0001f4ca <b>Статистика:</b>\n"
        f"\U0001f465 Приглашено: <b>{total_refs}</b>\n"
        f"\U0001f4b0 Купили: <b>{paid_refs}</b>\n"
        f"🪙 Монеток на балансе: <b>{user_coins:.0f}₽</b>\n\n"
        f"\U0001f517 <b>Твоя ссылка:</b>\n"
        f"<code>{ref_link}</code>",
        parse_mode="HTML"
    )



# ══════════════════════════════════════════════════════════
#  МАГАЗИН ПОДПИСОК
# ══════════════════════════════════════════════════════════

# ── Кастомные Telegram эмодзи по ключу сервиса ───────────────────────────────
# Добавляй новые по мере нахождения через @JsonDumpBot
@dp.callback_query(F.data == "new_main")
async def new_main_from_photo(cb: CallbackQuery, state: FSMContext):
    """Главное меню новым сообщением (для фото/видео где нельзя edit_text)."""
    await state.clear()
    credits = await get_credits(cb.from_user.id)
    await show_section(cb.message, "start", f"<b>Главное меню</b>\n\n<b>Баланс: {credits} кр</b>", kb_main(cb.from_user.id))
    await cb.answer()

# ══════════════════════════════════════════════════════════
#  ГЕНЕРАЦИЯ ВИДЕО
# ══════════════════════════════════════════════════════════

@dp.chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION))
async def on_new_member(event: ChatMemberUpdated):
    if str(event.chat.id) != str(CHANNEL_ID):
        return
    user = event.new_chat_member.user
    if user.is_bot:
        return
    # СТРОКУ В БАЗЕ ЗДЕСЬ НЕ ЗАВОДИМ. Раньше здесь стоял ensure_user(user.id),
    # и это ломало рефералку насмерть: розыгрыш просит СНАЧАЛА подписаться
    # на канал, и приглашённый друг попадал в users без referred_by ещё до того, как
    # открывал реф-ссылку. Дальше /start видел «юзер уже есть» и приглашение
    # терялось навсегда — счётчик в розыгрыше так и стоял на нуле.
    # Тому, кто бота не запускал, Telegram всё равно не даст написать первым.
    _u_row = await get_user(user.id)
    if not _u_row:
        logging.info(f"канал: {user.id} подписался, но бота не запускал — строку не заводим")
        return
    # Он уже в боте — просто освежаем имя и активность.
    await ensure_user(user.id, user.username or '', user.full_name or '')
    try:
        await bot.send_message(
            chat_id=user.id,
            text=f"👋 Привет! Рад приветствовать тебя в канале!\n\n"
                 f"Я - AI-ассистент Александра. Помогу:\n"
                 f"🎨 Создать изображение (Nano Banana, GPT Image, Flux)\n"
                 f"🎥 Создать видео (Gemini Omni, Kling, Seedance)\n"
                 f"💬 Разобраться в нейросетях\n"
                 f"💳 Оформить подписку - оплата в рублях\n\n"
                 f"Жми /start — баланс и все разделы внутри 👇",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="💌 Написать Александру", url=f"https://t.me/{PERSONAL_USERNAME}")],
                [_eib("Главное меню", "back_main")],
            ]),
            parse_mode="HTML"
        )
    except Exception as e:
        logging.warning(f"Не удалось отправить приветствие {user.id}: {e}")


# ══════════════════════════════════════════════════════════
#  ФУНКЦИЯ CLAUDE С ВЕБ-ПОИСКОМ
# ══════════════════════════════════════════════════════════

@dp.message(F.text.contains("Главное меню"), StateFilter("*"))
async def reply_main_menu(message: Message, state: FSMContext):
    await state.clear()
    credits = await get_credits(message.from_user.id)
    text = f"<b>Главное меню</b>\n\n{tg_name(message.from_user.first_name)}, твой баланс: <b>{credits} кр</b>"
    await show_section(message, "start", text, kb_main(message.from_user.id))


@dp.message(F.text.contains("Создать фото"), StateFilter("*"))
async def reply_create_photo(message: Message, state: FSMContext):
    await state.clear()
    cr = await get_credits(message.from_user.id)
    await message.answer(
        f"📷 <b>Создать изображение</b>\n\n"
        f"💵 Баланс: <b>{cr} кр</b>\n\n"
        f"<b>Выбери модель:</b>\n\n"
        f'{tg_emoji_ui("iband_gptimg", "🤖")} <b>GPT Image</b> - OpenAI, #1 в Image Arena\n'
        f'{tg_emoji_ui("iband_nano", "🍌")} <b>Nano Banana</b> - Google Gemini, от {brand_min_credits("image", "nano")} кр\n'
        f'{tg_emoji_ui("iband_flux", "🎭")} <b>Flux</b> - фотореализм, от {brand_min_credits("image", "flux")} кр\n'
        f'{tg_emoji_ui("iband_ideogram", "✒️")} <b>Ideogram</b> - идеальный текст, от {brand_min_credits("image", "ideogram")} кр\n'
        f'{tg_emoji_ui("iband_grok", "⚡")} <b>Grok Imagine</b> - xAI, высокий реализм',
        reply_markup=kb_image_brands(), parse_mode="HTML"
    )


@dp.message(F.text.contains("Создать видео"), StateFilter("*"))
async def reply_create_video(message: Message, state: FSMContext):
    await state.clear()
    cr = await get_credits(message.from_user.id)
    await message.answer(
        f"🎬 <b>Создать видео</b>\n\n"
        f"💵 Баланс: <b>{cr} кр</b>\n\n"
        f"<b>Выбери модель:</b>\n\n"
        f'{tg_emoji_ui("vband_veo", "🎥")} <b>Gemini Omni</b> - Google, до 4K + аудио, от {brand_min_credits("video", "veo")} кр\n'
        f'{tg_emoji_ui("vband_kling", "🎞")} <b>Kling</b> - плавная физика + аудио, от {brand_min_credits("video", "kling")} кр\n'
        f'{tg_emoji_ui("vband_seedance", "🎬")} <b>Seedance</b> - нативное аудио, от {brand_min_credits("video", "seedance")} кр\n'
        f'{tg_emoji_ui("vband_wan", "🌊")} <b>Wan</b> - топ open-source, от {brand_min_credits("video", "wan")} кр\n'
        f'{tg_emoji_ui("vband_grok", "⚡")} <b>Grok</b> - xAI, нативное аудио, от {brand_min_credits("video", "grok")} кр\n\n'
        f"⏱ <i>Время генерации: 1–10 минут, ролики от 20 секунд до 20 минут</i>",
        reply_markup=kb_video_brands(), parse_mode="HTML"
    )


@dp.callback_query(F.data == "menu_profile")
async def menu_profile_cb(cb: CallbackQuery):
    """Открыть профиль через inline-кнопку в главном меню."""
    await cb.answer()
    await _show_profile(cb.message, cb.from_user, edit=True)


@dp.message(F.text.contains("Мой профиль"), StateFilter("*"))
async def reply_profile(message: Message, state: FSMContext):
    await state.clear()
    await _show_profile(message, message.from_user)


@dp.callback_query(F.data == "noop")
async def _noop(cb: CallbackQuery):
    await cb.answer()


# ─── Расход по пользователю ───────────────────────────────

@dp.callback_query(F.data == "fav_save")
async def fav_save(cb: CallbackQuery):
    """Сохраняет последний результат генерации в избранное."""
    uid = cb.from_user.id
    msg = cb.message

    # Ищем фото или видео в сообщении
    file_id = None
    media_type = "photo"
    if msg.photo:
        file_id = msg.photo[-1].file_id
        media_type = "photo"
    elif msg.video:
        file_id = msg.video.file_id
        media_type = "video"
    elif msg.document:
        file_id = msg.document.file_id
        media_type = "document"

    if not file_id:
        await cb.answer("Нечего сохранять", show_alert=True)
        return

    # Извлекаем промт и модель из caption
    caption = msg.caption or ""
    prompt_match = None
    model_match = None
    if caption:
        import re
        model_match = re.search(r'(GPT Image|Imagen|Nano Banana|Flux|Ideogram|Grok|Gemini Omni|Veo|Kling|Seedance|Wan)', caption)

    pool = await get_pool()
    async with pool.acquire() as conn:
        # Проверяем дубликат
        exists = await conn.fetchval(
            "SELECT 1 FROM favorites WHERE user_id=$1 AND file_id=$2", uid, file_id
        )
        if exists:
            await cb.answer("Уже в избранном ❤️", show_alert=True)
            return
        await conn.execute(
            "INSERT INTO favorites (user_id, file_id, media_type, prompt, model) VALUES ($1, $2, $3, $4, $5)",
            uid, file_id, media_type, caption[:200] if caption else None,
            model_match.group(1) if model_match else None
        )
    await cb.answer("❤️ Сохранено в избранное!")


PURCHASES_PAGE = 10  # сколько заказов показывать за раз в «Мой профиль → Покупки»

_PURCHASE_PACKS = {
    "p15":   "🎯 Пробный (150 кр)",
    "p25":   "🥉 Начальный (250 кр)",
    "p50":   "🥈 Старт (500 кр)",
    "p150":  "🏅 Базовый (1500 кр)",
    "p500":  "🥇 Про (5000 кр)",
    "p1200": "💎 Бизнес (12000 кр)",
}
_PURCHASE_PAY = {"sbp": "СБП", "card": "карта", "stars": "Telegram Stars", "coins": "монетки"}


def _purchase_card(p) -> str:
    """Карточка одного заказа для клиента: номер, товар, дата, сумма, оплата, выдача."""
    pack = p["pack"] or ""
    if pack.startswith("gft:"):
        import gift_orders
        title = gift_orders.label(pack, p.get("recipient"))
    elif pack.startswith("shop:"):
        parts = pack.split(":")
        svc_key = parts[1] if len(parts) > 1 else pack
        svc = SHOP_CATALOG.get(svc_key, {}) or {}
        idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
        plans = svc.get("plans", []) or []
        plan = plans[idx].get("name", "") if 0 <= idx < len(plans) else ""
        title = f"{svc.get('emoji', '🛍')} {svc.get('name', svc_key)}" + (f" · {plan}" if plan else "")
    else:
        title = _PURCHASE_PACKS.get(pack, f"+{p['credits'] or 0} кр")
    dt = p["paid_at"] or p["created_at"]
    date_str = dt.strftime("%d.%m.%Y %H:%M") if dt else "—"
    status = (p["status"] or "").lower()
    if status == "refunded":
        pay_state = "↩️ возврат"
    elif status == "paid":
        pay_state = "✅ оплачен"
    else:
        pay_state = status or "—"
    if status == "refunded":
        give_state = ""
    elif pack.startswith("gft:"):
        give_state = gift_orders.stage(p.get("gst"))[1]
    elif not pack.startswith("shop:"):
        give_state = ""  # кредиты зачисляются сразу, отметки выдачи у них нет
    elif p["fulfilled_at"]:
        give_state = "✅ выдан"
    elif status == "paid":
        give_state = "⏳ в обработке"
    else:
        give_state = ""
    pm = _PURCHASE_PAY.get((p["payment_method"] or "").lower(), (p["payment_method"] or ""))
    lines = [f"🧾 Заказ <code>#{p['num']}</code> — {tg_name(title)}",
             f"📅 {date_str} · 💰 <b>{p['amount_rub'] or 0}₽</b>" + (f" · {pm}" if pm else ""),
             f"💳 Оплата: {pay_state}" + (f" · 📦 Выдача: {give_state}" if give_state else "")]
    if p["fk_intid"]:
        lines.append(f"🔖 Номер платежа FreeKassa: <code>{tg_name(str(p['fk_intid']))}</code>")
    if p["promo_code"]:
        lines.append(f"🏷 Промокод: <code>{tg_name(p['promo_code'])}</code>")
    return "\n".join(lines)


@dp.callback_query(F.data.startswith("profile_history"))
async def profile_history(cb: CallbackQuery):
    """История покупок: полная карточка каждого заказа, по 10 штук, кнопка «Ещё»."""
    uid = cb.from_user.id
    await cb.answer()
    try:
        _tail = (cb.data or "").split(":", 1)
        offset = int(_tail[1]) if len(_tail) > 1 and _tail[1].isdigit() else 0
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT num, order_id, pack, COALESCE(g.price_rub,f.amount_rub) AS amount_rub,
                          credits, f.status, paid_at, f.created_at, fulfilled_at, fk_intid, payment_method,
                          promo_code, g.status AS gst, COALESCE(g.fields_json->>'username',g.fields_json::text) AS recipient
                   FROM fk_orders f LEFT JOIN giftapi_orders g ON g.fk_order_id=f.order_id
                   WHERE f.user_id=$1 AND f.status IN ('paid','refunded')
                   ORDER BY COALESCE(paid_at, f.created_at) DESC NULLS LAST, num DESC
                   LIMIT $2 OFFSET $3""",
                uid, PURCHASES_PAGE + 1, offset
            )
        has_more = len(rows) > PURCHASES_PAGE
        rows = rows[:PURCHASES_PAGE]
        _nav = []
        if has_more:
            _nav.append([InlineKeyboardButton(text="⬇️ Ещё", callback_data=f"profile_history:{offset + PURCHASES_PAGE}")])
        if offset > 0:
            _nav.append([InlineKeyboardButton(text="⬆️ В начало списка", callback_data="profile_history")])
        _kb_back = InlineKeyboardMarkup(inline_keyboard=_nav + [
            [InlineKeyboardButton(text="👤 Мой профиль", callback_data="menu_profile")],
            [InlineKeyboardButton(text="🏠 Главное меню", callback_data="back_main")],
        ])

        async def _out(txt):
            txt = strip_surrogates(txt)
            await show_text(cb.message, txt, reply_markup=_kb_back,
                            edit=cb.data != "profile_history:receipt")

        if not rows:
            await _out("🧾 <b>Мои покупки</b>\n\nПокупок пока нет.")
            return
        cards = [_purchase_card(p) for p in rows]
        head = (f"🧾 <b>Мои покупки</b>\n<i>Заказы {offset + 1}–{offset + len(rows)}"
                f"{' · есть ещё' if has_more else ''}</i>\n\n")
        text = head + "\n\n".join(cards)
        # Лимит Telegram — 4096 символов; при превышении убираем карточки с конца
        # и сдвигаем «Ещё» на столько же, чтобы заказы не терялись.
        shown = len(cards)
        while len(text) > 3900 and shown > 1:
            shown -= 1
            text = head + "\n\n".join(cards[:shown])
        if shown < len(rows):
            _nav2 = [[InlineKeyboardButton(text="⬇️ Ещё", callback_data=f"profile_history:{offset + shown}")]]
            if offset > 0:
                _nav2.append([InlineKeyboardButton(text="⬆️ В начало списка", callback_data="profile_history")])
            _kb_back = InlineKeyboardMarkup(inline_keyboard=_nav2 + [
                [InlineKeyboardButton(text="👤 Мой профиль", callback_data="menu_profile")],
                [InlineKeyboardButton(text="🏠 Главное меню", callback_data="back_main")],
            ])
        await _out(text)
    except Exception as e:
        logging.error(f"profile_history error uid={uid}: {e}")
        await cb.message.answer("Не удалось загрузить историю покупок. " + RETRY_ADVICE, parse_mode="HTML")


FAV_PAGE = 20  # сколько избранных показывать за раз (2 альбома по 10)


async def _send_favorites_page(message: Message, uid: int, offset: int):
    """Отправляет одну «страницу» избранного (до FAV_PAGE медиа) альбомами по 10
    + итоговое сообщение с кнопкой «Показать ещё», если осталось больше."""
    from aiogram.types import InputMediaPhoto, InputMediaVideo, InputMediaDocument

    pool = await get_pool()
    async with pool.acquire() as conn:
        count = await conn.fetchval("SELECT COUNT(*) FROM favorites WHERE user_id=$1", uid) or 0
        items = await conn.fetch(
            "SELECT file_id, media_type, prompt, model, created_at FROM favorites "
            "WHERE user_id=$1 ORDER BY created_at DESC OFFSET $2 LIMIT $3",
            uid, offset, FAV_PAGE
        )

    def _fav_caption(it):
        return f"❤️ {it['model'] or 'Генерация'} · {it['created_at'].strftime('%d.%m.%Y')}"

    def _fav_media(it):
        mt = it["media_type"]
        if mt == "photo":
            return InputMediaPhoto(media=it["file_id"], caption=_fav_caption(it))
        if mt == "video":
            return InputMediaVideo(media=it["file_id"], caption=_fav_caption(it))
        return InputMediaDocument(media=it["file_id"], caption=_fav_caption(it))

    # Документы нельзя смешивать с фото/видео в одном альбоме — отправляем раздельно
    media_items = [it for it in items if it["media_type"] in ("photo", "video")]
    doc_items   = [it for it in items if it["media_type"] not in ("photo", "video")]

    async def _send_albums(group):
        for i in range(0, len(group), 10):
            chunk = group[i:i + 10]
            try:
                if len(chunk) == 1:
                    it = chunk[0]
                    cap = _fav_caption(it)
                    if it["media_type"] == "photo":
                        await message.answer_photo(it["file_id"], caption=cap)
                    elif it["media_type"] == "video":
                        await message.answer_video(it["file_id"], caption=cap)
                    else:
                        await message.answer_document(it["file_id"], caption=cap)
                else:
                    await message.answer_media_group([_fav_media(it) for it in chunk])
            except Exception as e:
                logging.warning(f"fav album send failed: {e}")

    await _send_albums(media_items)
    await _send_albums(doc_items)

    shown_to = offset + len(items)
    rows = []
    if shown_to < count:
        rows.append([InlineKeyboardButton(text="⬇️ Показать ещё",
                                          callback_data=f"fav_more:{shown_to}")])
    rows.append(kb_gen_back_row())
    await message.answer(
        f"❤️ <b>Избранное</b> - {count} сохранений\n\n"
        f"Показано {offset + 1}–{shown_to} из {count}",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


@dp.callback_query(F.data == "menu_favorites")
async def menu_favorites(cb: CallbackQuery):
    uid = cb.from_user.id
    pool = await get_pool()
    async with pool.acquire() as conn:
        count = await conn.fetchval("SELECT COUNT(*) FROM favorites WHERE user_id=$1", uid) or 0

    if count == 0:
        await show_text(cb.message,
            "⭐ <b>Избранное</b>\n\nПока пусто. Нажми «В избранное» после генерации.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[kb_gen_back_row()]))
        await cb.answer()
        return

    await cb.answer()
    await _send_favorites_page(cb.message, uid, 0)


@dp.callback_query(F.data.startswith("fav_more:"))
async def fav_more(cb: CallbackQuery):
    await cb.answer()
    try:
        offset = int(cb.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return
    # Убираем кнопку «Показать ещё» у предыдущего сообщения, чтобы не дублировать
    try:
        await cb.message.edit_reply_markup(
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [_eib("Главное меню", "back_main")],
            ])
        )
    except Exception:
        pass
    await _send_favorites_page(cb.message, cb.from_user.id, offset)


@dp.message(Command("info"), StateFilter("*"))
async def cmd_info(message: Message):
    await message.answer(
        "ℹ️ <b>Информация и поддержка</b>\n\n"
        "Документы сервиса, связь с поддержкой и актуальные товары и цены — по кнопкам ниже.",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔒 Политика конфиденциальности", callback_data="info_privacy")],
            [InlineKeyboardButton(text="📋 Пользовательское соглашение / оферта", callback_data="info_offer")],
            [InlineKeyboardButton(text="💬 Поддержка", url=f"https://t.me/{PERSONAL_USERNAME}")],
            [InlineKeyboardButton(text="🛍 Товары и цены", callback_data="menu_shop")],
        ]))


@dp.callback_query(F.data.in_({"info_privacy", "info_offer"}), StateFilter("*"))
async def info_document(cb: CallbackQuery):
    await cb.answer()
    if not isinstance(cb.message, Message):
        return
    if cb.data == "info_privacy":
        await cmd_privacy(cb.message)
    else:
        await cmd_publicoffer(cb.message)


async def register_info_command():
    """Preserve existing BotFather commands when adding the information entry."""
    from aiogram.types import BotCommand
    for language in ("", "ru"):
        try:
            commands = await bot.get_my_commands(language_code=language)
            if not commands and language:
                commands = await bot.get_my_commands()
            commands = [command for command in commands if command.command != "info"]
            if len(commands) >= 100:
                logging.warning("Cannot add /info: Telegram command list is full")
                continue
            commands.append(BotCommand(command="info", description="Информация и поддержка"))
            await bot.set_my_commands(commands, language_code=language)
        except Exception:
            logging.warning("Could not register /info in Telegram command menu", exc_info=True)


@dp.message(F.text == "/help", StateFilter("*"))
async def cmd_help(message: Message):
    await message.answer(
        "\U0001f6e1\ufe0f <b>Поддержка Neirosetka</b>\n\n"
        "Если что-то пошло не так - мы всегда рядом!\n\n"
        "1. Укажите ваш Telegram ID: <code>{}</code>\n"
        "2. Опишите проблему подробно\n"
        "3. Добавьте скриншот, если поможет разобраться быстрее\n\n"
        "\U0001f4ac Пишите сюда: @{}\n"
        "\u23f3 Обычно отвечаем в течение 1–6 часов".format(
            message.from_user.id, PERSONAL_USERNAME
        ),
        parse_mode="HTML"
    )


@dp.message(F.text == "/privacy", StateFilter("*"))
async def cmd_privacy(message: Message):
    from legal_texts import privacy_text, document_pages
    for page in document_pages(privacy_text(PERSONAL_USERNAME)):
        await message.answer(page, parse_mode="HTML")


@dp.message(F.text == "/publicoffer", StateFilter("*"))
async def cmd_publicoffer(message: Message):
    from legal_texts import agreement_text, document_pages
    for page in document_pages(agreement_text(PERSONAL_USERNAME)):
        await message.answer(page, parse_mode="HTML")



# ══════════════════════════════════════════════════════════
#  АНИМАЦИЯ ФОТО (image-to-video через Veo 3.1)
# ══════════════════════════════════════════════════════════

@dp.message(F.text == "/myip", StateFilter("*"))
async def cmd_myip(message: Message, state: FSMContext):
    # Проверяем по ID или по username (на случай если ADMIN_ID не задан)
    uid      = message.from_user.id
    uname    = (message.from_user.username or "").lower()
    is_me    = (ADMIN_ID and uid == ADMIN_ID) or uname == ADMIN_USERNAME.lower()
    if not is_me:
        return
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get("https://api.ipify.org", timeout=aiohttp.ClientTimeout(total=5)) as r:
                ip = await r.text()
        await message.answer(f"🌐 Outbound IP сервера:\n<code>{ip.strip()}</code>\n\nДобавь этот IP в whitelist NS Gifts.", parse_mode="HTML")
    except Exception as e:
        await message.answer(f"❌ Не удалось получить IP: {e}")


# ─── /emoji — захватить символ кастомного эмодзи для вставки в кнопки ────────
@dp.message(F.text.startswith("/emoji"), StateFilter("*"))
async def cmd_emoji_capture(message: Message, state: FSMContext):
    """Отправь /emoji и следом (или в одном сообщении) кастомный эмодзи.
    Бот ответит точным символом и Unicode-repr для вставки в button text."""
    uid   = message.from_user.id
    uname = (message.from_user.username or "").lower()
    is_me = (ADMIN_ID and uid == ADMIN_ID) or uname == ADMIN_USERNAME.lower()
    if not is_me:
        return

    # Берём текст после команды
    raw = message.text[len("/emoji"):].strip()
    if not raw:
        await message.answer(
            "Отправь команду вместе с эмодзи, например:\n"
            "<code>/emoji 🐱</code>\n\n"
            "Или пришли следующим сообщением — ответь реплаем на него командой /emoji_reply",
            parse_mode="HTML"
        )
        return

    lines = []
    for i, ch in enumerate(raw):
        cp  = ord(ch)
        esc = f"\\U{cp:08X}" if cp > 0xFFFF else f"\\u{cp:04X}"
        lines.append(f"[{i}] <code>{ch}</code>  U+{cp:04X}  <code>{esc}</code>")

    # Также показываем repr всей строки — для прямой вставки в Python
    full_repr = repr(raw)
    await message.answer(
        f"🔡 <b>Символы ({len(raw)} шт.):</b>\n" + "\n".join(lines) +
        f"\n\n📋 <b>Python repr (вставь в код):</b>\n<code>{full_repr}</code>",
        parse_mode="HTML"
    )


# ─── /shopkeys — показать реальные ключи SHOP_CATALOG и их emoji_id ──────────
@dp.message(F.text == "/shopkeys", StateFilter("*"))
async def cmd_shopkeys(message: Message, state: FSMContext):
    uid   = message.from_user.id
    uname = (message.from_user.username or "").lower()
    is_me = (ADMIN_ID and uid == ADMIN_ID) or uname == ADMIN_USERNAME.lower()
    if not is_me:
        return
    lines = []
    for key, s in SHOP_CATALOG.items():
        eid = s.get("emoji_id", "")
        eid_display = f"✅ {eid}" if eid else "❌ нет"
        lines.append(f"<code>{key}</code> — {s.get('name','')} | emoji_id: {eid_display}")
    await message.answer(
        f"🗝 <b>SHOP_CATALOG ключи ({len(SHOP_CATALOG)} шт.):</b>\n\n" + "\n".join(lines),
        parse_mode="HTML"
    )


# ──────────────────────────────────────────────────────────────────────────────
#  Хелперы настроек NS Gifts
# ──────────────────────────────────────────────────────────────────────────────

