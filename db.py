# -*- coding: utf-8 -*-
# Auto-split module "db" — part of Neirosetkaa-bot (refactored from bot.py).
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
    ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.filters import ChatMemberUpdatedFilter, JOIN_TRANSITION, StateFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

from config import (
    ANIM_MODELS, CREDIT_PACKS, CUSTOM_EMOJI_IDS, DATABASE_URL, DISABLED_MODELS, EDIT_MODELS,
    RETIRED_MODELS, gen_sections, set_model_credits, PACK_DESC_V36, PACK_DESC_V41,
    FREE_CREDITS, IMAGE_MODELS, REF_BONUS, REF_WELCOME_CREDITS, SHOP_CATALOG, VIDEO_MODELS, _pool,
    GPT_CODE_ROUTES,
)

async def get_pool():
    global _pool
    if _pool is None:
        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL не задан! Добавь переменную в Railway.")
        # Railway PostgreSQL требует SSL
        _pool = await asyncpg.create_pool(
            DATABASE_URL,
            min_size=2,
            max_size=20,
            ssl="require",
            statement_cache_size=0,  # совместимость с pgbouncer
        )
        logging.info("✅ PostgreSQL pool создан")
    return _pool

async def init_db():
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id        BIGINT PRIMARY KEY,
                credits        INTEGER DEFAULT 0,
                is_blocked     INTEGER DEFAULT 0,
                username       TEXT DEFAULT '',
                full_name      TEXT DEFAULT '',
                last_active    TIMESTAMP DEFAULT NOW(),
                created_at     TIMESTAMP DEFAULT NOW(),
                referred_by    BIGINT DEFAULT NULL,
                ref_bonus_paid BOOLEAN DEFAULT FALSE
            )
        """)
        await conn.execute("""
            ALTER TABLE users ADD COLUMN IF NOT EXISTS source TEXT,
                              ADD COLUMN IF NOT EXISTS source_at TIMESTAMPTZ;
            CREATE TABLE IF NOT EXISTS traffic_sources (
                tag TEXT PRIMARY KEY CHECK (tag ~ '^[a-z0-9_-]{1,40}$'),
                title TEXT NOT NULL,
                cost_rub NUMERIC NOT NULL DEFAULT 0 CHECK (cost_rub >= 0),
                note TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS generations (
                id         SERIAL PRIMARY KEY,
                user_id    BIGINT,
                type       TEXT,
                model      TEXT,
                credits    INTEGER,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS payments (
                id         SERIAL PRIMARY KEY,
                user_id    BIGINT,
                credits    INTEGER,
                amount_rub INTEGER,
                method     TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fk_orders (
                order_id   TEXT PRIMARY KEY,
                user_id    BIGINT NOT NULL,
                credits    INTEGER NOT NULL,
                amount_rub INTEGER NOT NULL,
                pack       TEXT,
                status     TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        # Добавляем новые колонки к существующим таблицам (идемпотентно)
        for col, dfn in [
            ("payment_method", "TEXT"),     # 'sbp' | 'card'
            ("promo_code",     "TEXT"),     # применённый промокод
            ("paid_at",        "TIMESTAMP"), # когда пришёл webhook об оплате
            ("admin_msg_id",   "BIGINT"),   # ID сообщения админу для редактирования
            ("num",            "BIGSERIAL"), # человекочитаемый номер заказа (#N)
            ("coins_spent",    "INTEGER DEFAULT 0"), # монетки, списанные под доплату СБП (для возврата)
            ("client_msg_id",  "BIGINT"),   # ID сообщения оплаты у КЛИЕНТА (гасим кнопки после оплаты)
            ("fk_intid",       "TEXT"),     # номер платежа В САМОЙ FreeKassa (intid) — по нему ищется платёж
            ("last_checked_at", "TIMESTAMP"), # когда автосверка последний раз спрашивала FK про этот счёт
        ]:
            try:
                await conn.execute(f"ALTER TABLE fk_orders ADD COLUMN {col} {dfn}")
            except Exception:
                pass
        # Отметка «по заказу реально что-то выдано». Статус 'paid' ставится
        # раньше выдачи, и рестарт между ними оставлял оплаченный заказ без
        # товара: повтор вебхука отвечает «уже оплачен», автосверка смотрит
        # только на pending — такой заказ не подбирал никто.
        # Повторный внешний аудит 29.09.2026, пункт №6.
        try:
            await conn.execute("ALTER TABLE fk_orders ADD COLUMN fulfilled_at TIMESTAMP")
            # Колонка только что появилась — значит это первый запуск с ней.
            # Все прошлые оплаченные заказы помечаем выданными одним разом,
            # иначе разбор поднимет тревогу по всей истории покупок.
            await conn.execute(
                "UPDATE fk_orders SET fulfilled_at = COALESCE(paid_at, created_at, NOW()) "
                "WHERE status='paid'")
            logging.info("fk_orders.fulfilled_at добавлена, прошлые заказы помечены выданными")
        except Exception:
            pass
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS payments_fk (
                id         SERIAL PRIMARY KEY,
                order_id   TEXT UNIQUE,
                user_id    BIGINT,
                credits    INTEGER,
                amount_rub INTEGER,
                pack_key   TEXT,
                status     TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        for col, dfn in [
            ("referred_by",    "BIGINT DEFAULT NULL"),
            ("ref_bonus_paid", "BOOLEAN DEFAULT FALSE"),
            ("coins",          "NUMERIC(10,2) DEFAULT 0"),
            ("ref_premium",     "BOOLEAN DEFAULT FALSE"),
            ("ref_premium_pct", "DOUBLE PRECISION DEFAULT NULL"),
            # Партнёрская программа (B2B): партнёр приводит клиентов по своей
            # реф-ссылке, его клиенты видят цены с наценкой, разница — доход
            # партнёра. partner_discount_pct — НАСКОЛЬКО дешевле розницы отдаём
            # товар партнёру (наша доля), partner_markup_pct — наценка к рознице
            # для ЕГО клиентов. Оба на весь каталог; по сервисам — отдельная
            # таблица partner_rates, она перекрывает эти значения.
            ("partner",              "BOOLEAN DEFAULT FALSE"),
            ("partner_discount_pct", "DOUBLE PRECISION DEFAULT 0"),
            ("partner_markup_pct",   "DOUBLE PRECISION DEFAULT 0"),
            # Клиент закреплён за партнёром НАВСЕГДА и только если пришёл новым.
            # Отдельная колонка, а не referred_by: обычная рефералка живёт своей
            # жизнью, и путать их нельзя.
            ("partner_id",           "BIGINT DEFAULT NULL"),
            # Скидка, которую партнёр даёт СВОИМ клиентам. Полная цена (с наценкой)
            # показывается зачёркнутой, платит клиент со скидкой. Скидка условная —
            # кто под условие не попал, платит полную: иначе зачёркнутая цена была бы
            # фикцией. mode: 'off' | 'days' (N дней с прихода) | 'first' (первая покупка).
            ("partner_promo_pct",  "DOUBLE PRECISION DEFAULT 0"),
            ("partner_promo_mode", "TEXT DEFAULT 'off'"),
            ("partner_promo_days", "INTEGER DEFAULT 7"),
            # Почта аккаунта ChatGPT клиента. Нужна, чтобы отвечать на вопрос
            # «этот потраченный код ушёл НАШЕМУ клиенту или постороннему».
            # Раньше её брали из gpt_pending_activations.session_raw — а туда
            # её НИКТО никогда не записывал: колонка есть, при обновлении
            # строки обнуляется, а сохранять некому. Из-за этого обе сверки
            # (оборванные активации и потерянные) всегда упирались в «у
            # клиента: —» и уходили в «проверь вручную».
            ("gpt_email",      "TEXT"),
            # Organization ID аккаунта ChatGPT. У тарифа Go (маршрут iOS) сайт
            # привязывает код именно к нему, а колонка «Почта» у него пустая —
            # сверять такие активации по почте нечем в принципе.
            ("gpt_org",        "TEXT"),
            # Кандидаты в Organization ID из начала присланного текста, через
            # запятую. Ими можно ПОДТВЕРДИТЬ совпадение с сайтом; доказать
            # несовпадение — нельзя, среди них может быть id сессии.
            ("gpt_org_hint",   "TEXT"),
            # Момент первого НАСТОЯЩЕГО /start. Строку в users заводил и вход в
            # канал — у такого человека бота в глаза не видели, а рефералка уже
            # считала его «старым» и приглашение теряла. Эта колонка отличает
            # «зашёл в бота» от «просто попал в базу».
            ("started_at",     "TIMESTAMP DEFAULT NULL"),
        ]:
            try:
                await conn.execute(f"ALTER TABLE users ADD COLUMN {col} {dfn}")
            except Exception:
                pass
        # Разовый бэкфилл started_at. Всем, кто уже пользовался ботом,
        # проставляем дату создания: они точно запускались, и «досчитать
        # приглашение» к ним применяться не должно. У остальных остаётся NULL —
        # это и есть те, кого вход в канал завёл в базу мимо /start.
        try:
            _bf_done = await conn.fetchval(
                "SELECT value FROM settings WHERE key='started_at_backfill'")
            if _bf_done != "1":
                await conn.execute(
                    "UPDATE users SET started_at=created_at "
                    "WHERE started_at IS NULL AND ("
                    "  referred_by IS NOT NULL"
                    "  OR EXISTS (SELECT 1 FROM generations g WHERE g.user_id=users.user_id)"
                    "  OR EXISTS (SELECT 1 FROM payments p WHERE p.user_id=users.user_id)"
                    "  OR EXISTS (SELECT 1 FROM payments_fk f WHERE f.user_id=users.user_id))")
                await conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('started_at_backfill','1') "
                    "ON CONFLICT (key) DO UPDATE SET value='1'")
                logging.info("✅ started_at: бэкфилл выполнен")
        except Exception as _e_bf:
            logging.warning(f"started_at backfill: {_e_bf}")
        # Индекса по referred_by не было вообще, хотя колонку читают в четырёх
        # местах: бонус за приглашение, кабинет клиента, пересчёт розыгрыша и
        # экран рефералов в панели. На 20 000 пользователей замер показал
        # 2436 мс против 13 мс — разница в 182 раза; экран рефералов без него
        # выглядел бы зависшим, а пересчёт розыгрыша шёл бы вдесятеро дольше.
        # Частичный (WHERE referred_by IS NOT NULL): у большинства он пустой.
        try:
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_users_referred_by "
                "ON users(referred_by) WHERE referred_by IS NOT NULL")
        except Exception as _e_ix:
            logging.warning(f"индекс idx_users_referred_by не создался: {_e_ix}")
        # Платежи и заказы ищутся по дате оплаты («История платежей», отчёт
        # прибыли, лента заказов) — тоже без индекса.
        try:
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fk_orders_paid_at "
                "ON fk_orders(paid_at) WHERE status='paid'")
        except Exception as _e_ix2:
            logging.warning(f"индекс idx_fk_orders_paid_at не создался: {_e_ix2}")
        # Автосверка FreeKassa обходит неоплаченные счета по кругу — от самых
        # давно не проверенных. Индекс ровно под этот порядок.
        try:
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fk_orders_pending_check "
                "ON fk_orders(last_checked_at NULLS FIRST, created_at DESC) "
                "WHERE status='pending'")
        except Exception as _e_ix3:
            logging.warning(f"индекс idx_fk_orders_pending_check не создался: {_e_ix3}")
        # Таблица событий - для аудита критичных операций
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id         SERIAL PRIMARY KEY,
                user_id    BIGINT,
                kind       TEXT NOT NULL,
                data       TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        # Лог премиум-реферальных начислений (для месячного лимита и аудита)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_coin_grants (
                request_id TEXT PRIMARY KEY,
                admin_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                reason TEXT NOT NULL,
                balance_after NUMERIC(12,2),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS ref_premium_log (
                id          SERIAL PRIMARY KEY,
                referrer_id BIGINT NOT NULL,
                referee_id  BIGINT,
                order_id    TEXT UNIQUE,
                amount_rub  NUMERIC(12,2),
                coins       NUMERIC(12,2),
                created_at  TIMESTAMP DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_refprem_referrer_time "
            "ON ref_premium_log(referrer_id, created_at)"
        )
        # Обычная рефералка: 5% монетками с КАЖДОЙ последующей покупки друга
        # (первая покупка — 10% в process_referral_bonus). order_id уникален:
        # повторный вебхук по тому же заказу не начислит дважды. 09.12.2026
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS ref_repeat_log (
                id          SERIAL PRIMARY KEY,
                referrer_id BIGINT NOT NULL,
                referee_id  BIGINT,
                order_id    TEXT UNIQUE,
                amount_rub  NUMERIC(12,2),
                coins       NUMERIC(12,2),
                created_at  TIMESTAMP DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_refrepeat_referrer_time "
            "ON ref_repeat_log(referrer_id, created_at)"
        )
        # ── Партнёрская программа ───────────────────────────────────────────
        # Ставки по конкретному сервису каталога. Перекрывают общие проценты
        # партнёра. Нет строки — действуют общие.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS partner_rates (
                partner_id   BIGINT NOT NULL,
                svc_key      TEXT   NOT NULL,
                discount_pct DOUBLE PRECISION,
                markup_pct   DOUBLE PRECISION,
                updated_at   TIMESTAMP DEFAULT NOW(),
                PRIMARY KEY (partner_id, svc_key)
            )
        """)
        # Начисления партнёру. order_id уникален — повторный вебхук по тому же
        # заказу не начислит дважды (как в ref_premium_log).
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS partner_earnings (
                id           SERIAL PRIMARY KEY,
                partner_id   BIGINT NOT NULL,
                client_id    BIGINT,
                order_id     TEXT UNIQUE,
                svc_key      TEXT,
                plan_idx     INTEGER,
                base_price   NUMERIC(12,2),   -- розничная цена
                client_price NUMERIC(12,2),   -- цена с наценкой (что видел клиент)
                paid_amount  NUMERIC(12,2),   -- сколько реально оплачено (после скидок)
                partner_sum  NUMERIC(12,2),   -- доля партнёра
                owner_sum    NUMERIC(12,2),   -- осталось владельцу бота
                created_at   TIMESTAMP DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_partner_earn ON partner_earnings(partner_id, created_at)")
        # Выплаты партнёру (админ отмечает вручную).
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS partner_payouts (
                id         SERIAL PRIMARY KEY,
                partner_id BIGINT NOT NULL,
                amount     NUMERIC(12,2) NOT NULL,
                note       TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_partner_payouts ON partner_payouts(partner_id, created_at)")
        # Избранное
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS favorites (
                id         SERIAL PRIMARY KEY,
                user_id    BIGINT NOT NULL,
                file_id    TEXT NOT NULL,
                media_type TEXT DEFAULT 'photo',
                prompt     TEXT,
                model      TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
        """)
        # Промокоды
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS promocodes (
                code         TEXT PRIMARY KEY,
                kind         TEXT NOT NULL,            -- 'percent' или 'credits'
                value        INTEGER NOT NULL,         -- % скидки (1-99) или кол-во кредитов
                max_uses     INTEGER DEFAULT 1,        -- макс. использований (0 = безлимит)
                used_count   INTEGER DEFAULT 0,
                expires_at   TIMESTAMP,                -- NULL = без срока
                active       BOOLEAN DEFAULT TRUE,
                created_at   TIMESTAMP DEFAULT NOW()
            )
        """)
        # Привязка промокода к сервису магазина (NULL = для всех сервисов)
        try:
            await conn.execute("ALTER TABLE promocodes ADD COLUMN service_key TEXT")
        except Exception:
            pass
        # Услуги, на которые код НЕ действует, через запятую (NULL = без исключений)
        await conn.execute("ALTER TABLE promocodes ADD COLUMN IF NOT EXISTS exclude_keys TEXT")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS stars_payments (
                charge_id   TEXT PRIMARY KEY,
                user_id     BIGINT NOT NULL,
                payload     TEXT,
                amount      INTEGER,
                created_at  TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        # Отметка «по этому платежу Stars выдача состоялась». Раньше строка
        # писалась только как защита от повтора, и если процесс падал между
        # ней и начислением — деньги получены, товара нет, а повтор
        # отбивается по charge_id. Ни одного SELECT по таблице не было, то
        # есть найти такой платёж было нечем.
        # Повторный внешний аудит 29.09.2026, пункт №14.
        try:
            await conn.execute(
                "ALTER TABLE stars_payments ADD COLUMN delivered_at TIMESTAMPTZ")
            # Колонка только что появилась — прошлые платежи помечаем
            # выданными одним разом, иначе разбор поднимет тревогу по всей
            # истории Stars-оплат.
            await conn.execute(
                "UPDATE stars_payments SET delivered_at = COALESCE(created_at, NOW())")
            logging.info("stars_payments.delivered_at добавлена, прошлые платежи помечены")
        except Exception:
            pass
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS promo_uses (
                id          SERIAL PRIMARY KEY,
                code        TEXT NOT NULL,
                user_id     BIGINT NOT NULL,
                used_at     TIMESTAMP DEFAULT NOW(),
                UNIQUE (code, user_id)
            )
        """)
        # ── Розыгрыши в канале ──────────────────────────────────────────────
        # Участие складывается из трёх условий, и каждое проверяется по-своему:
        #   подписка на канал  — запросом к Telegram в момент подведения итогов
        #                        (иначе «отписался перед розыгрышем» прошёл бы);
        #   приглашённые       — из users.referred_by, отдельная таблица не нужна:
        #                        бот и так пишет, кто кого привёл;
        #   комментарий        — вот его хранить негде, поэтому таблица ниже.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS giveaways (
                id            SERIAL PRIMARY KEY,
                title         TEXT NOT NULL DEFAULT 'Розыгрыш',
                keyword       TEXT NOT NULL DEFAULT 'участвую',
                need_refs     INTEGER NOT NULL DEFAULT 2,
                winners_count INTEGER NOT NULL DEFAULT 10,
                reserve_count INTEGER NOT NULL DEFAULT 3,
                starts_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                ends_at       TIMESTAMPTZ,
                status        TEXT NOT NULL DEFAULT 'active',
                post_url      TEXT NOT NULL DEFAULT '',
                btn_text      TEXT NOT NULL DEFAULT '',
                created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS giveaway_comments (
                id          SERIAL PRIMARY KEY,
                giveaway_id INTEGER NOT NULL,
                user_id     BIGINT NOT NULL,
                username    TEXT DEFAULT '',
                full_name   TEXT DEFAULT '',
                chat_id     BIGINT,
                message_id  BIGINT,
                thread_id   BIGINT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (giveaway_id, user_id)
            )
        """)
        for _c_g2, _d_g2 in (("post_url", "TEXT NOT NULL DEFAULT ''"),
                             ("btn_text", "TEXT NOT NULL DEFAULT ''")):
            try:
                await conn.execute(
                    f"ALTER TABLE giveaways ADD COLUMN IF NOT EXISTS {_c_g2} {_d_g2}")
            except Exception:
                pass
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gw_comments ON giveaway_comments(giveaway_id)")
        # Результат последней проверки храним прямо здесь: участники — это и
        # есть комментаторы, отдельная таблица была бы копией этой. Панель
        # читает готовые значения и не ждёт опроса Telegram.
        for _c_gw, _d_gw in (
            ("subscribed",  "BOOLEAN"),
            ("refs_ok",     "INTEGER DEFAULT 0"),
            ("refs_total",  "INTEGER DEFAULT 0"),
            ("suspicious",  "TEXT DEFAULT ''"),
            ("excluded",    "BOOLEAN DEFAULT FALSE"),
            ("checked_at",  "TIMESTAMPTZ"),
            # Сколько из приглашённых подписано на канал. На зачёт НЕ влияет
            # (в условиях конкурса подписки друга нет) — нужно только чтобы
            # видеть в панели, кого стоит попросить подписаться.
            ("refs_sub",    "INTEGER DEFAULT 0"),
        ):
            try:
                await conn.execute(
                    f"ALTER TABLE giveaway_comments ADD COLUMN IF NOT EXISTS {_c_gw} {_d_gw}")
            except Exception:
                pass
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS giveaway_winners (
                id          SERIAL PRIMARY KEY,
                giveaway_id INTEGER NOT NULL,
                user_id     BIGINT NOT NULL,
                place       INTEGER NOT NULL,
                is_reserve  BOOLEAN NOT NULL DEFAULT FALSE,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (giveaway_id, user_id)
            )
        """)
        # Партии кредитов с истечением (новая модель - каждая покупка = отдельная партия)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS credit_batches (
                id            SERIAL PRIMARY KEY,
                user_id       BIGINT NOT NULL,
                credits_init  INTEGER NOT NULL,
                credits_left  INTEGER NOT NULL,
                source        TEXT,                    -- 'purchase', 'free', 'referral', 'promo', 'admin'
                expires_at    TIMESTAMP,               -- NULL = не сгорает
                created_at    TIMESTAMP DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_batches_user ON credit_batches(user_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_batches_exp ON credit_batches(expires_at)")
        # Миграция: купленные и начисленные админом кредиты не должны сгорать.
        # Снимаем срок с уже существующих таких партий (чтобы прежние покупки
        # тоже перестали гаснуть). Бонусные (promo/referral/free) не трогаем.
        await conn.execute(
            "UPDATE credit_batches SET expires_at = NULL "
            "WHERE expires_at IS NOT NULL AND credits_left > 0 "
            "AND COALESCE(source,'') IN ('purchase','admin_manual')"
        )
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS consultant_conv (
                user_id    BIGINT PRIMARY KEY,
                messages   TEXT,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        # Состояния диалогов (FSM). Раньше жили только в памяти процесса, и любой
        # деплой выбрасывал клиентов из середины сценария («Сессия сброшена»).
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS fsm_storage (
                key        TEXT PRIMARY KEY,
                state      TEXT,
                data       JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_fsm_updated ON fsm_storage(updated_at)")
        # Замок «одна активация на клиента» (переживает рестарт процесса).
        # Раньше защита от параллельного запуска цепочки Claude жила в словаре
        # в памяти: два одновременных запуска забирали ДВА кода из пула под одну
        # оплату — второй код сгорал впустую.
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS activation_claims (
                key        TEXT PRIMARY KEY,
                claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS order_thread (
                id         SERIAL PRIMARY KEY,
                order_id   TEXT NOT NULL,
                sender     TEXT NOT NULL,
                text       TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_order_thread ON order_thread(order_id, id)")
        # Напоминания - чтобы не слать дважды
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS reminders_sent (
                user_id    BIGINT NOT NULL,
                kind       TEXT NOT NULL,
                sent_at    TIMESTAMP DEFAULT NOW(),
                PRIMARY KEY (user_id, kind)
            )
        """)
        # Активные генерации - для защиты от двойного запуска.
        # Переживает рестарт бота (в отличие от set'а в памяти).
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS webgen_jobs (
                job_id      TEXT PRIMARY KEY,
                user_id     BIGINT NOT NULL,
                kind        TEXT NOT NULL,          -- photo/video/edit/anim
                model_key   TEXT,
                cost        INTEGER NOT NULL DEFAULT 0,
                status      TEXT NOT NULL DEFAULT 'running',  -- running|done|error|lost
                refunded    INTEGER NOT NULL DEFAULT 0,
                worker      TEXT,                   -- метка процесса, который её запустил
                params      TEXT,
                err         TEXT,
                created_at  TIMESTAMP DEFAULT NOW(),
                finished_at TIMESTAMP
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_webgen_running ON webgen_jobs(created_at) "
            "WHERE status='running'")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS active_generations (
                id         SERIAL PRIMARY KEY,
                user_id    BIGINT NOT NULL,
                kind       TEXT NOT NULL,           -- 'photo'/'video'/'anim'/'motion'
                started_at TIMESTAMP DEFAULT NOW()
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_events_user ON events(user_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_src_touch ON events(user_id, data) WHERE kind='src_touch'")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_gens_created ON generations(created_at)")
        # Дефолтные настройки
        await conn.execute(
            "INSERT INTO settings (key, value) VALUES ('maintenance', '0') ON CONFLICT DO NOTHING"
        )
        import referrals                       # журнал переходов по реф-ссылкам
        await referrals.init(conn)
        # Разовая миграция: возвращаем в пул свободные коды ChatGPT, которые речекер
        # мог ошибочно пометить check_status='used'/'invalid' (старые слишком широкие
        # маркеры на 987ai.vip). Сбрасываем статус в 'unchecked' — исправленный речекер
        # перепроверит и по-настоящему плохие пометит корректно. Выполняется один раз.
        try:
            _already = await conn.fetchval(
                "SELECT value FROM settings WHERE key='migr_gpt_recheck_reset_v1'")
            if _already != "1":
                _has_cs = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                    "WHERE table_name='gpt_codes' AND column_name='check_status')")
                if _has_cs:
                    _rr = await conn.execute(
                        "UPDATE gpt_codes SET check_status='unchecked', flagged_reason=NULL "
                        "WHERE is_used=FALSE AND check_status IN ('used','invalid')")
                    logging.info(f"migr_gpt_recheck_reset_v1: вернул в пул коды → {_rr}")
                await conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('migr_gpt_recheck_reset_v1','1') "
                    "ON CONFLICT (key) DO UPDATE SET value='1'")
        except Exception as _mig_e:
            logging.warning(f"migr_gpt_recheck_reset_v1 skipped: {_mig_e}")
        # Синхронизация статусов: если заказ отменён в linkpay_orders, но в fk_orders
        # остался 'paid' — приводим в соответствие (иначе отменённые заказы всё ещё
        # учитывались в прибыли/статистике). Идемпотентно, выполняется при каждом старте.
        try:
            await conn.execute(
                "UPDATE fk_orders SET status='cancelled' WHERE status='paid' AND order_id IN "
                "(SELECT fk_order_id FROM linkpay_orders WHERE status='cancelled')")
        except Exception as _mig_c:
            logging.warning(f"cancel-sync migration skipped: {_mig_c}")
        # Миграция: active_generations - если старая таблица с user_id PRIMARY KEY, пересоздаём
        try:
            has_id = await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_name='active_generations' AND column_name='id')"
            )
            if not has_id:
                await conn.execute("DROP TABLE IF EXISTS active_generations")
                await conn.execute("""
                    CREATE TABLE active_generations (
                        id         SERIAL PRIMARY KEY,
                        user_id    BIGINT NOT NULL,
                        kind       TEXT NOT NULL,
                        started_at TIMESTAMP DEFAULT NOW()
                    )
                """)
                logging.info("✅ Migrated active_generations table (added id, removed PK on user_id)")
        except Exception as mig_err:
            logging.warning(f"active_generations migration: {mig_err}")

        # Подписки пользователей
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_subscriptions (
                id          SERIAL PRIMARY KEY,
                user_id     BIGINT NOT NULL,
                service_key TEXT NOT NULL,
                service_name TEXT NOT NULL,
                plan_name   TEXT DEFAULT '',
                started_at  TIMESTAMP DEFAULT NOW(),
                expires_at  TIMESTAMP NOT NULL,
                notified_3d BOOLEAN DEFAULT FALSE,
                notified_1d BOOLEAN DEFAULT FALSE,
                is_active   BOOLEAN DEFAULT TRUE,
                notes       TEXT DEFAULT '',
                created_by  BIGINT
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_user_subs_uid ON user_subscriptions(user_id)")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_user_subs_expires ON user_subscriptions(expires_at) WHERE is_active=TRUE")
        # Таблицы для редактирования цен через админку
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_credit_packs (
                key         TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                credits     INTEGER NOT NULL,
                price       INTEGER NOT NULL,
                stars       INTEGER DEFAULT 0,
                description TEXT DEFAULT '',
                badge       TEXT DEFAULT '',
                enabled     BOOLEAN DEFAULT TRUE,
                sort_order  INTEGER DEFAULT 0
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_shop_items (
                key         TEXT NOT NULL,
                plan_idx    INTEGER NOT NULL,
                service_name TEXT NOT NULL,
                emoji       TEXT DEFAULT '',
                service_desc TEXT DEFAULT '',
                plan_name   TEXT NOT NULL,
                price       INTEGER NOT NULL,
                stars       INTEGER DEFAULT 0,
                plan_desc   TEXT DEFAULT '',
                enabled     BOOLEAN DEFAULT TRUE,
                sort_order  INTEGER DEFAULT 0,
                PRIMARY KEY (key, plan_idx)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_gen_prices (
                model_key   TEXT PRIMARY KEY,
                section     TEXT NOT NULL,
                credits     INTEGER NOT NULL,
                enabled     BOOLEAN DEFAULT TRUE
            )
        """)

        # ── GPT коды и pending активации
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS gpt_codes (
                id          SERIAL PRIMARY KEY,
                code        TEXT NOT NULL UNIQUE,
                plan        TEXT NOT NULL DEFAULT 'plus',
                is_used     BOOLEAN NOT NULL DEFAULT FALSE,
                used_by     BIGINT,
                used_at     TIMESTAMPTZ,
                order_id    TEXT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gpt_codes_free ON gpt_codes(plan, is_used) WHERE is_used = FALSE"
        )
        # Разбивка прибыли по маршрутам связывает код с заказом по order_id.
        # Ставим ЗДЕСЬ, а не выше по файлу: там gpt_codes ещё не создана, и на
        # чистой базе CREATE INDEX молча ушёл бы в except — ровно тот капкан,
        # на который этот проект уже наступал с ALTER TABLE perplexity_codes.
        try:
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gpt_codes_order "
                "ON gpt_codes(order_id) WHERE order_id IS NOT NULL")
        except Exception as _e_ixo:
            logging.warning(f"индекс idx_gpt_codes_order не создался: {_e_ixo}")

        # ── Учёт доставки рассылки ──────────────────────────────────────────
        # 17.09.2026: рассылка на 3171 человека оборвалась на деплое, и ответить
        # на вопрос «кому дошло» было НЕЧЕМ — учёта не существовало вовсе.
        # Счётчик в сообщении показывал 850, но он обновляется раз в 25 и
        # только если правка прошла, то есть отстаёт от действительности.
        # Теперь каждая отправка отмечается: можно дослать ровно тем, кто не
        # получил, а не всем подряд по второму разу.
        try:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS broadcast_sent (
                    bc_id   TEXT   NOT NULL,
                    user_id BIGINT NOT NULL,
                    ok      BOOLEAN NOT NULL DEFAULT TRUE,
                    reason  TEXT   NOT NULL DEFAULT '',
                    at      TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (bc_id, user_id)
                )
            """)
        except Exception as _e_bc:
            logging.warning(f"broadcast_sent не создалась: {_e_bc}")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_broadcasts (
                id BIGSERIAL PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft',
                run_at TIMESTAMPTZ, audience JSONB NOT NULL, content JSONB NOT NULL,
                buttons JSONB NOT NULL, options JSONB NOT NULL, repeat JSONB,
                created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ DEFAULT now(),
                started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, bc_id TEXT UNIQUE,
                stats JSONB NOT NULL DEFAULT '{}', notified_pre BOOLEAN DEFAULT false,
                hidden BOOLEAN DEFAULT false, summarized_at TIMESTAMPTZ
            );
            CREATE INDEX IF NOT EXISTS sbc_queue ON scheduled_broadcasts(status,run_at);
            ALTER TABLE users ADD COLUMN IF NOT EXISTS bc_language TEXT;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS bc_active TIMESTAMPTZ;
            ALTER TABLE users ADD COLUMN IF NOT EXISTS bc_blocked BOOLEAN DEFAULT false;
            ALTER TABLE broadcast_sent ADD COLUMN IF NOT EXISTS message_id BIGINT;
            ALTER TABLE broadcast_sent ADD COLUMN IF NOT EXISTS message_ids BIGINT[];
            ALTER TABLE broadcast_sent ADD COLUMN IF NOT EXISTS sbc_id BIGINT;
            ALTER TABLE broadcast_sent ADD COLUMN IF NOT EXISTS link_token TEXT;
            ALTER TABLE broadcast_sent ADD COLUMN IF NOT EXISTS attribution_until TIMESTAMPTZ;
            ALTER TABLE broadcast_sent ADD COLUMN IF NOT EXISTS delete_at TIMESTAMPTZ;
            CREATE INDEX IF NOT EXISTS bc_delivery_window ON broadcast_sent(user_id,attribution_until)
                WHERE ok AND sbc_id IS NOT NULL;
            CREATE INDEX IF NOT EXISTS bc_delete_queue ON broadcast_sent(delete_at) WHERE delete_at IS NOT NULL;
            CREATE UNIQUE INDEX IF NOT EXISTS bc_link ON broadcast_sent(link_token) WHERE link_token IS NOT NULL;
            CREATE TABLE IF NOT EXISTS bc_events (
                id BIGSERIAL PRIMARY KEY, sbc_id BIGINT NOT NULL, bc_id TEXT NOT NULL,
                user_id BIGINT NOT NULL, at TIMESTAMPTZ NOT NULL DEFAULT now(),
                kind TEXT NOT NULL, target TEXT NOT NULL DEFAULT '', meta JSONB NOT NULL DEFAULT '{}',
                order_ref TEXT, UNIQUE (sbc_id,kind,order_ref)
            );
            CREATE INDEX IF NOT EXISTS bc_report ON bc_events(sbc_id,user_id,at);
            CREATE INDEX IF NOT EXISTS bc_user_time ON bc_events(user_id,at);
            CREATE INDEX IF NOT EXISTS bc_event_time ON bc_events(at);
            CREATE INDEX IF NOT EXISTS bc_orders ON fk_orders(user_id,paid_at) WHERE status='paid';
            CREATE INDEX IF NOT EXISTS bc_checkout ON fk_orders(user_id,created_at);
            CREATE INDEX IF NOT EXISTS bc_activity_events ON events(user_id,created_at);
            CREATE INDEX IF NOT EXISTS bc_generations ON generations(user_id,created_at);
        """)
        # Миграция: добавить email, reserved_at, check_status, last_checked_at, flagged_reason
        for _col, _def in [
            ("email",            "TEXT"),
            ("reserved_at",      "TIMESTAMPTZ"),
            ("check_status",     "TEXT DEFAULT 'unchecked'"),  # 'unchecked'|'ok'|'used'|'invalid'|'error'
            ("last_checked_at",  "TIMESTAMPTZ"),
            ("flagged_reason",   "TEXT"),
            ("provider",         "TEXT NOT NULL DEFAULT '987ai'"),  # сайт активации (987ai|aipro)
            # Маршрут активации: 'ios' кладётся на любой аккаунт, 'ph' — только
            # на free plan. NULL = префикс незнакомый, разметить вручную.
            ("route",            "TEXT"),
        ]:
            try:
                await conn.execute(f"ALTER TABLE gpt_codes ADD COLUMN {_col} {_def}")
            except Exception:
                pass
        # Разметка маршрута по префиксу. Кодов в базу добавляют из трёх мест
        # (команда, FSM-экран, мини-апп), поэтому вешаем ТРИГГЕР — так ни один
        # путь вставки не сможет её обойти, включая ручной SQL. Тело триггера
        # генерим из GPT_CODE_ROUTES, чтобы карта префиксов жила в одном месте.
        _branches = "\n".join(
            f"    {'IF' if _i == 0 else 'ELSIF'} UPPER(NEW.code) LIKE '{_pref.upper()}%' "
            f"THEN NEW.route := '{_route}';"
            for _i, (_pref, _route) in enumerate(GPT_CODE_ROUTES.items()))
        try:
            await conn.execute(f"""
                CREATE OR REPLACE FUNCTION gpt_codes_set_route() RETURNS trigger AS $fn$
                BEGIN
                  IF NEW.route IS NULL THEN
                {_branches}
                    END IF;
                  END IF;
                  RETURN NEW;
                END $fn$ LANGUAGE plpgsql""")
            await conn.execute("DROP TRIGGER IF EXISTS trg_gpt_codes_route ON gpt_codes")
            await conn.execute(
                "CREATE TRIGGER trg_gpt_codes_route BEFORE INSERT OR UPDATE OF code "
                "ON gpt_codes FOR EACH ROW EXECUTE FUNCTION gpt_codes_set_route()")
        except Exception as _e_trg:
            logging.warning(f"gpt_codes route-триггер не создался: {_e_trg}")
        # Разовый бэкофилл для кодов, залитых до появления колонки.
        for _pref, _route in GPT_CODE_ROUTES.items():
            try:
                await conn.execute(
                    "UPDATE gpt_codes SET route=$1 WHERE route IS NULL AND UPPER(code) LIKE $2",
                    _route, _pref.upper() + "%")
            except Exception:
                pass
        try:
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gpt_codes_free_route "
                "ON gpt_codes(route, plan, is_used) WHERE is_used = FALSE")
        except Exception:
            pass
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS gpt_pending_activations (
                id          SERIAL PRIMARY KEY,
                user_id     BIGINT NOT NULL UNIQUE,
                code        TEXT NOT NULL,
                order_id    TEXT NOT NULL,
                plan        TEXT NOT NULL DEFAULT 'plus',
                plan_name   TEXT NOT NULL DEFAULT 'Plus',
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                expires_at  TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '2 hours')
            )
        """)
        # Мультипровайдер ChatGPT: сайт активации + сырой Session JSON клиента
        for _col2, _def2 in [
            ("provider",    "TEXT NOT NULL DEFAULT '987ai'"),
            ("session_raw", "TEXT"),
            # Метка «активация уже запущена» — переживает рестарт бота, в отличие
            # от прежней защиты в памяти процесса (_gpt_job_active).
            ("activating_at", "TIMESTAMPTZ"),
        ]:
            try:
                await conn.execute(f"ALTER TABLE gpt_pending_activations ADD COLUMN {_col2} {_def2}")
            except Exception:
                pass
        try:
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gpt_codes_free_prov "
                "ON gpt_codes(provider, plan, is_used) WHERE is_used = FALSE")
        except Exception:
            pass
        # Фикс: речекер (987ai) ошибочно метил invalid коды ДРУГИХ сайтов.
        # Возвращаем такие свободные коды в строй (снимаем ложный статус).
        # ОДИН раз: раньше это шло при КАЖДОМ запуске и снимало и честные
        # пометки — «пришёл уже потраченным», «код не нашего агента aichongz».
        # После деплоя такие коды снова шли в выдачу первыми. 14.10.2026
        try:
            _done_987 = await conn.fetchval(
                "SELECT value FROM settings WHERE key='mig_unflag_987ai_v1'")
            if not _done_987:
                await conn.execute(
                    "UPDATE gpt_codes SET check_status='unchecked', flagged_reason=NULL "
                    "WHERE provider NOT IN ('987ai','aichongz') AND is_used=FALSE "
                    "AND COALESCE(check_status,'unchecked') IN ('invalid','error') "
                    "AND COALESCE(flagged_reason,'') = ''")
                await conn.execute(
                    "INSERT INTO settings(key, value) VALUES ('mig_unflag_987ai_v1','1') "
                    "ON CONFLICT (key) DO NOTHING")
        except Exception:
            pass

        # ── Claude коды и pending активации ─────────────────────────────────────
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS claude_codes (
                id          SERIAL PRIMARY KEY,
                code        TEXT NOT NULL UNIQUE,
                plan        TEXT NOT NULL DEFAULT 'pro',
                is_used     BOOLEAN NOT NULL DEFAULT FALSE,
                used_by     BIGINT,
                used_at     TIMESTAMPTZ,
                order_id    TEXT,
                org_id      TEXT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_claude_codes_free "
            "ON claude_codes(plan, is_used) WHERE is_used = FALSE"
        )
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS claude_pending_activations (
                id           SERIAL PRIMARY KEY,
                user_id      BIGINT NOT NULL UNIQUE,
                code         TEXT NOT NULL,
                order_id     TEXT NOT NULL,
                plan         TEXT NOT NULL DEFAULT 'pro',
                plan_name    TEXT NOT NULL DEFAULT 'Pro',
                org_id       TEXT DEFAULT '',
                bpa_order_id INTEGER,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                expires_at   TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '2 hours')
            )
        """)
        # ── Мультипровайдер Claude: у каждого сайта свой пул кодов ───────────────────
        # provider: 'bpa' (bypriceactivate.pro) | 'root' (rootchatgptplus.com) | ...
        await conn.execute(
            "ALTER TABLE claude_codes "
            "ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'bpa'"
        )
        await conn.execute(
            "ALTER TABLE claude_pending_activations "
            "ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'bpa'"
        )
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_claude_codes_free_prov "
            "ON claude_codes(provider, plan, is_used) WHERE is_used = FALSE"
        )
        # ── Perplexity коды и pending активации ─────────────────────────────────────
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS perplexity_codes (
                id          SERIAL PRIMARY KEY,
                code        TEXT NOT NULL UNIQUE,
                plan        TEXT NOT NULL DEFAULT 'pro',
                is_used     BOOLEAN NOT NULL DEFAULT FALSE,
                used_by     BIGINT,
                used_at     TIMESTAMPTZ,
                order_id    TEXT,
                org_id      TEXT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_perplexity_codes_free "
            "ON perplexity_codes(plan, is_used) WHERE is_used = FALSE"
        )
        # Колонки для сверки пула с сайтом активации — такие же, как у ChatGPT.
        for _tbl_chk in ("claude_codes", "perplexity_codes"):
            for _col_chk, _def_chk in (
                ("check_status",    "TEXT DEFAULT 'unchecked'"),
                ("last_checked_at", "TIMESTAMPTZ"),
                ("flagged_reason",  "TEXT"),
            ):
                try:
                    await conn.execute(
                        f"ALTER TABLE {_tbl_chk} ADD COLUMN IF NOT EXISTS "
                        f"{_col_chk} {_def_chk}")
                except Exception:
                    pass
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS perplexity_pending_activations (
                id           SERIAL PRIMARY KEY,
                user_id      BIGINT NOT NULL UNIQUE,
                code         TEXT NOT NULL,
                order_id     TEXT NOT NULL,
                plan         TEXT NOT NULL DEFAULT 'pro',
                plan_name    TEXT NOT NULL DEFAULT 'Pro',
                org_id       TEXT DEFAULT '',
                bpa_order_id INTEGER,
                created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                expires_at   TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '2 hours')
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS giftapi_orders (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                fk_order_id TEXT UNIQUE NOT NULL,
                external_id TEXT UNIQUE NOT NULL,
                product TEXT NOT NULL,
                sku_id TEXT NOT NULL,
                fields_json JSONB NOT NULL,
                quantity INTEGER NOT NULL,
                price_usd NUMERIC NOT NULL,
                price_rub INTEGER NOT NULL,
                giftapi_uuid TEXT UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending',
                delivery_json JSONB, refund_json JSONB, error_msg TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW(),
                completed_at TIMESTAMPTZ, delivered_at TIMESTAMPTZ
            );
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='giftapi_orders'::regclass
                               AND conname='giftapi_product_v6') THEN
                    ALTER TABLE giftapi_orders DROP CONSTRAINT IF EXISTS giftapi_orders_product_check,
                        DROP CONSTRAINT IF EXISTS giftapi_product_v2,
                        DROP CONSTRAINT IF EXISTS giftapi_product_v3,
                        DROP CONSTRAINT IF EXISTS giftapi_product_v4,
                        DROP CONSTRAINT IF EXISTS giftapi_product_v5,
                        ADD CONSTRAINT giftapi_product_v6 CHECK (
                            product IN ('stars','premium','steam','esim','esim_topup','vps','vps_renew','vps_addon','payment_card'));
                END IF;
            END $$;
            CREATE TABLE IF NOT EXISTS payment_cards (
                id BIGSERIAL PRIMARY KEY, uid BIGINT NOT NULL,
                order_id TEXT UNIQUE NOT NULL REFERENCES giftapi_orders(fk_order_id),
                amount_usd INTEGER NOT NULL CHECK (amount_usd BETWEEN 10 AND 200),
                voucher_face NUMERIC NOT NULL, voucher_encrypted BYTEA NOT NULL,
                step TEXT NOT NULL DEFAULT 'code', status TEXT NOT NULL,
                issued_at TIMESTAMPTZ, renewal_at TIMESTAMPTZ, reminded_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            ALTER TABLE payment_cards
                ADD COLUMN IF NOT EXISTS activated_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS code_messages BIGINT[] NOT NULL DEFAULT '{}',
                ALTER COLUMN voucher_encrypted DROP NOT NULL;
            UPDATE payment_cards SET activated_at=updated_at
                WHERE activated_at IS NULL AND step IN ('s2','s3','s4','use','p1','p2');
            ALTER TABLE giftapi_orders
                ADD COLUMN IF NOT EXISTS card_consent_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS card_terms_version TEXT,
                ADD COLUMN IF NOT EXISTS card_purchase_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS card_rejected BOOLEAN NOT NULL DEFAULT FALSE;
            CREATE INDEX IF NOT EXISTS card_purchases ON giftapi_orders(card_purchase_at,user_id)
                WHERE product='payment_card';
            CREATE TABLE IF NOT EXISTS card_subscriptions (
                id BIGSERIAL PRIMARY KEY, uid BIGINT NOT NULL, service_key TEXT NOT NULL,
                price_usd NUMERIC(6,2) NOT NULL, renewal_at DATE NOT NULL,
                remind BOOLEAN NOT NULL DEFAULT TRUE, reminded_at TIMESTAMPTZ
            );
            CREATE INDEX IF NOT EXISTS card_sub_owner ON card_subscriptions(uid,id);
            CREATE TABLE IF NOT EXISTS card_access (
                uid BIGINT PRIMARY KEY, last_code_at TIMESTAMPTZ
            );
            CREATE TABLE IF NOT EXISTS card_settings_log (
                id BIGSERIAL PRIMARY KEY, actor BIGINT NOT NULL, changes JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS payment_cards_owner ON payment_cards(uid, id DESC);
            CREATE INDEX IF NOT EXISTS payment_cards_due ON payment_cards(renewal_at) WHERE reminded_at IS NULL;
            CREATE TABLE IF NOT EXISTS astravps_servers (
                server_id BIGINT PRIMARY KEY, uid BIGINT NOT NULL,
                order_id TEXT UNIQUE NOT NULL REFERENCES giftapi_orders(fk_order_id),
                location TEXT NOT NULL, idx INTEGER NOT NULL, os TEXT NOT NULL, period TEXT NOT NULL,
                cpu INTEGER NOT NULL, ram INTEGER NOT NULL, disk INTEGER NOT NULL,
                name TEXT, expires_at TIMESTAMPTZ, status TEXT NOT NULL, power_status TEXT,
                ip TEXT, protocol TEXT, port INTEGER, login TEXT, password TEXT, fup JSONB,
                card_msg BIGINT, refresh_at TIMESTAMPTZ, reminded_3 TIMESTAMPTZ, reminded_1 TIMESTAMPTZ
            );
            ALTER TABLE astravps_servers ADD COLUMN IF NOT EXISTS restore_url TEXT,
                ADD COLUMN IF NOT EXISTS ipv6_delete_id TEXT;
            CREATE INDEX IF NOT EXISTS astravps_user ON astravps_servers(uid,server_id);
            CREATE TABLE IF NOT EXISTS astravps_actions (
                id BIGSERIAL PRIMARY KEY, server_id BIGINT NOT NULL, action TEXT NOT NULL,
                order_id TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS astravps_events (
                id TEXT PRIMARY KEY, server_id BIGINT NOT NULL, event TEXT NOT NULL,
                next_retry_at TIMESTAMPTZ DEFAULT NOW(), handled_at TIMESTAMPTZ
            );
            CREATE INDEX IF NOT EXISTS astravps_pending ON astravps_events(next_retry_at)
                WHERE handled_at IS NULL;
            CREATE TABLE IF NOT EXISTS giftapi_esims (
                id BIGSERIAL PRIMARY KEY, uid BIGINT NOT NULL,
                order_id TEXT UNIQUE NOT NULL REFERENCES giftapi_orders(fk_order_id),
                iccid TEXT UNIQUE NOT NULL, dest TEXT NOT NULL, sku_name TEXT NOT NULL,
                qr_code_text TEXT NOT NULL, smdp TEXT NOT NULL, matching_id TEXT NOT NULL,
                universal_link TEXT, android_universal_link TEXT, can_renew BOOLEAN NOT NULL,
                status TEXT NOT NULL, rem_gb DOUBLE PRECISION, total_gb DOUBLE PRECISION,
                expires_at TIMESTAMPTZ, last_checked_at TIMESTAMPTZ,
                details JSONB NOT NULL DEFAULT '{}', notified_flags JSONB NOT NULL DEFAULT '{}',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS giftapi_esims_user ON giftapi_esims(uid, id);
            CREATE INDEX IF NOT EXISTS giftapi_queue ON giftapi_orders(status, updated_at);
            CREATE TABLE IF NOT EXISTS giftapi_events (
                idempotency_key TEXT PRIMARY KEY, event TEXT NOT NULL, order_uuid TEXT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(), handled_at TIMESTAMPTZ
            );
            ALTER TABLE giftapi_orders
                ADD COLUMN IF NOT EXISTS checkout_id UUID,
                ADD COLUMN IF NOT EXISTS checkout_url TEXT,
                ADD COLUMN IF NOT EXISTS cost_usd NUMERIC,
                ADD COLUMN IF NOT EXISTS admin_notified_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                ADD COLUMN IF NOT EXISTS payment_review_at TIMESTAMPTZ;
            CREATE UNIQUE INDEX IF NOT EXISTS giftapi_checkout ON giftapi_orders(user_id, checkout_id);
            ALTER TABLE giftapi_events
                ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0,
                ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
            CREATE INDEX IF NOT EXISTS giftapi_pending_events ON giftapi_events(next_retry_at)
                WHERE handled_at IS NULL;
            CREATE INDEX IF NOT EXISTS giftapi_retries ON giftapi_orders(status, next_retry_at);
            -- Older supplier refunds had no client compensation marker.
            WITH reopened AS (
                UPDATE giftapi_orders SET status='supplier_refunded', admin_notified_at=NULL,
                    attempts=0, next_retry_at=NOW(), updated_at=NOW()
                WHERE status='refunded' AND refund_json->>'method' IS DISTINCT FROM 'coins'
                    AND (refund_json->>'status' IN ('full','partial') OR refund_json ? 'amount')
                RETURNING fk_order_id
            )
            UPDATE fk_orders SET fulfilled_at=NULL WHERE order_id IN (SELECT fk_order_id FROM reopened);
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS nsgifts_orders (
                id            SERIAL PRIMARY KEY,
                user_id       BIGINT NOT NULL,
                fk_order_id   TEXT NOT NULL UNIQUE,
                ns_custom_id  TEXT,
                service_id    INTEGER NOT NULL,
                service_name  TEXT NOT NULL DEFAULT \'\',
                quantity      INTEGER DEFAULT 1,
                price_usd     NUMERIC(10,4),
                price_rub     INTEGER,
                status        TEXT DEFAULT \'pending\',
                pins_json     TEXT,
                error_msg     TEXT,
                created_at    TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_nsgifts_uid ON nsgifts_orders(user_id)"
        )
        # Отметка «код реально ушёл клиенту». Статус 'fulfilled' ставится
        # ДО отправки — значит есть окно, где код куплен и сохранён, а
        # клиент его не видел, и такой заказ не подбирал никто.
        # Повторный внешний аудит 29.09.2026, пункт №18.
        try:
            await conn.execute(
                "ALTER TABLE nsgifts_orders ADD COLUMN delivered_at TIMESTAMPTZ")
            # Колонка ТОЛЬКО ЧТО появилась — значит это первый запуск с ней.
            # Все ранее выданные заказы помечаем доставленными одним разом,
            # иначе разбор сочтёт их недоставленными и разошлёт клиентам их
            # старые коды заново. Если ALTER упадёт (колонка уже есть) —
            # этот UPDATE не выполнится, и повторного прохода не будет.
            await conn.execute(
                "UPDATE nsgifts_orders SET delivered_at = COALESCE(created_at, NOW()) "
                "WHERE status='fulfilled'")
            logging.info("nsgifts_orders.delivered_at добавлена, прошлые выдачи помечены")
        except Exception:
            pass
        # ── Заказы «оплата по ссылке» (HeyGen, Suno, Kling, Higgsfield и т.п.) ──
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS linkpay_orders (
                id            SERIAL PRIMARY KEY,
                user_id       BIGINT NOT NULL,
                username      TEXT DEFAULT '',
                fk_order_id   TEXT NOT NULL UNIQUE,
                service_key   TEXT NOT NULL DEFAULT '',
                service_name  TEXT NOT NULL DEFAULT '',
                plan_name     TEXT NOT NULL DEFAULT '',
                amount_rub    INTEGER DEFAULT 0,
                status        TEXT DEFAULT 'awaiting_link',
                payment_link  TEXT DEFAULT '',
                admin_msg_id  BIGINT,
                created_at    TIMESTAMPTZ DEFAULT NOW()
            )
        """)
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_linkpay_uid ON linkpay_orders(user_id, status)"
        )
        for _lpc, _lpd in [("kind", "TEXT DEFAULT 'linkpay'"), ("account_email", "TEXT DEFAULT ''"), ("account_pass", "TEXT DEFAULT ''")]:
            try:
                await conn.execute(f"ALTER TABLE linkpay_orders ADD COLUMN IF NOT EXISTS {_lpc} {_lpd}")
            except Exception:
                pass
        for _k, _v in [
            ("nsgifts_usd_rate",          "100"),
            ("giftapi_markup", "12"),
            ("giftapi_balance_threshold", "20"),
            ("giftapi:enabled:stars", "0"),
            ("giftapi:enabled:premium", "0"),
            ("giftapi:enabled:steam", "0"),
            ("giftapi_markup:steam", ""),
            ("astravps:enabled", "0"),
            ("astravps:markup", "10"),
            ("astravps:popular", ""),
            ("astravps:threshold", "1000"),
            ("giftapi:enabled:card", "0"),
            ("giftapi_markup:card", "15"),
            ("giftapi:enabled:esim", "0"),
            ("giftapi:enabled:esim_voice", "1"),
            ("giftapi_markup:esim", "10"),
            ("giftapi_min_margin:esim", "49"),
            ("esim_notify", "1"),
            ("esim_popular", "TR,AE,TH,EG,GE,VN,CN,EU,US,GLOBAL"),
            ("steam_adj", "0"),
            ("steam_min_rub", "100"),
            ("steam_max_rub", "15000"),
            ("nsgifts_markup",            "15"),
            ("nsgifts_balance_threshold", "30"),
        ]:
            await conn.execute(
                "INSERT INTO settings(key, value) VALUES($1,$2) ON CONFLICT DO NOTHING",
                _k, _v
            )
        # Индексы «по клиенту» для карточки клиента и списков админки
        # (08.10.2026). Без них каждый запрос по одному клиенту читал таблицу
        # целиком: на 100 тыс. заказов список новых клиентов за 30 дней шёл
        # больше минуты. Каждый — отдельно: упавший не мешает остальным.
        for _ixn, _ixq in [
            ("idx_fk_orders_user", "ON fk_orders(user_id)"),
            ("idx_generations_user", "ON generations(user_id)"),
            ("idx_stars_payments_user", "ON stars_payments(user_id)"),
            ("idx_gpt_codes_used_by", "ON gpt_codes(used_by) WHERE used_by IS NOT NULL"),
            ("idx_claude_codes_used_by", "ON claude_codes(used_by) WHERE used_by IS NOT NULL"),
            ("idx_perplexity_codes_used_by", "ON perplexity_codes(used_by) WHERE used_by IS NOT NULL"),
            ("idx_users_partner_id", "ON users(partner_id) WHERE partner_id IS NOT NULL"),
            ("idx_users_created", "ON users(created_at)"),
            ("idx_promo_uses_user", "ON promo_uses(user_id)"),
        ]:
            try:
                await conn.execute(f"CREATE INDEX IF NOT EXISTS {_ixn} {_ixq}")
            except Exception as _e_ixu:
                logging.warning(f"индекс {_ixn} не создался: {_e_ixu}")
        # Помощник поддержки читает заказы только на чтение и только нужные столбцы
        # (владелец 25.11.2026). Роль задаётся SUPPORT_READER_ROLE; если такой роли нет — пропускаем.
        _reader = os.getenv("SUPPORT_READER_ROLE", "neiro_support_reader")
        if re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", _reader or ""):
            try:
                _exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname=$1", _reader)
            except Exception:
                _exists = None
            if _exists:
                for _tbl, _cols in [
                    ("fk_orders", "num, fk_intid, status, amount_rub, coins_spent, paid_at, last_checked_at, pack, fulfilled_at, order_id, user_id"),
                    ("gpt_pending_activations", "order_id, user_id, expires_at, activating_at"),
                    ("gpt_codes", "order_id, used_by, used_at"),
                    ("claude_pending_activations", "order_id, user_id, expires_at"),
                    ("claude_codes", "order_id, used_by, used_at"),
                    ("perplexity_pending_activations", "order_id, user_id, expires_at"),
                    ("perplexity_codes", "order_id, used_by, used_at"),
                    ("linkpay_orders", "fk_order_id, user_id, status"),
                    ("nsgifts_orders", "fk_order_id, user_id, status"),
                ]:
                    try:
                        await conn.execute(f'GRANT SELECT ({_cols}) ON public.{_tbl} TO "{_reader}"')
                    except Exception as _e_gr:
                        logging.warning(f"права помощнику на {_tbl} не выданы: {_e_gr}")
                logging.info(f"✅ права на чтение заказов выданы роли {_reader}")
    logging.info("✅ PostgreSQL инициализирован")


# ── GPT АКТИВАЦИЯ — вспомогательные функции ─────────────────────────────────

async def giveaway_active() -> dict:
    """Текущий незавершённый розыгрыш или {}. Активным считаем ровно один."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM giveaways WHERE status='active' ORDER BY id DESC LIMIT 1")
    return dict(row) if row else {}


async def giveaway_last() -> dict:
    """Последний розыгрыш — активный или уже завершённый.

    Панель открывается именно по нему: после кнопки «Завершить» активного
    больше нет, и по giveaway_active() экран показал бы форму создания —
    то есть доступ к участникам и итогам пропал бы ровно там, где он нужен.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM giveaways ORDER BY id DESC LIMIT 1")
    return dict(row) if row else {}


async def giveaway_get(gid: int) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM giveaways WHERE id=$1", gid)
    return dict(row) if row else {}


async def giveaway_save(gid: int = 0, **kw) -> int:
    """Создаёт или обновляет розыгрыш. Возвращает id."""
    _fields = ("title", "keyword", "need_refs", "winners_count",
               "reserve_count", "starts_at", "ends_at", "status",
               "post_url", "btn_text")
    _vals = {k: v for k, v in kw.items() if k in _fields and v is not None}
    pool = await get_pool()
    async with pool.acquire() as conn:
        if gid:
            if _vals:
                _set = ", ".join(f"{k}=${i+2}" for i, k in enumerate(_vals))
                await conn.execute(f"UPDATE giveaways SET {_set} WHERE id=$1",
                                   gid, *_vals.values())
            return gid
        # Новый розыгрыш закрывает предыдущий: активным должен быть только один,
        # иначе комментарии посыплются сразу в два и участники перемешаются.
        await conn.execute("UPDATE giveaways SET status='finished' WHERE status='active'")
        _cols = list(_vals) or ["title"]
        if "title" not in _vals:
            _vals["title"] = "Розыгрыш"
            _cols = list(_vals)
        _ph = ", ".join(f"${i+1}" for i in range(len(_cols)))
        return await conn.fetchval(
            f"INSERT INTO giveaways ({', '.join(_cols)}) VALUES ({_ph}) RETURNING id",
            *[_vals[c] for c in _cols])


async def giveaway_add_comment(gid: int, user_id: int, username: str = "",
                               full_name: str = "", chat_id: int = 0,
                               message_id: int = 0, thread_id: int = 0) -> bool:
    """Записывает комментарий участника. Повторные не в счёт — UNIQUE по (розыгрыш, юзер).

    Возвращает True, если это первый комментарий этого человека.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        _r = await conn.execute(
            "INSERT INTO giveaway_comments "
            "(giveaway_id, user_id, username, full_name, chat_id, message_id, thread_id) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (giveaway_id, user_id) DO NOTHING",
            gid, user_id, username or "", full_name or "",
            chat_id or None, message_id or None, thread_id or None)
    return isinstance(_r, str) and _r.strip().endswith(" 1")


async def giveaway_refs(user_id: int, since) -> list:
    """Кого этот человек привёл в бота ПОСЛЕ начала розыгрыша.

    Считаем только пришедших за время розыгрыша: иначе у кого-то с прошлыми
    рефералами участие засчиталось бы само собой, без единого приглашения.
    """
    # users.created_at — TIMESTAMP без зоны, а starts_at розыгрыша — с зоной.
    # Postgres такое сравнение не принимает, поэтому приводим к «наивному» UTC:
    # база живёт в UTC, так что смысл времени не меняется.
    import datetime as _dt_gw
    if getattr(since, "tzinfo", None) is not None:
        since = since.astimezone(_dt_gw.timezone.utc).replace(tzinfo=None)
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, username, full_name, created_at FROM users "
            "WHERE referred_by=$1 AND created_at >= $2 ORDER BY created_at",
            user_id, since)
    return [dict(r) for r in rows]


async def giveaway_commenters(gid: int) -> list:
    """Все, кто оставил комментарий — это и есть база участников."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT c.user_id, COALESCE(NULLIF(c.username,''), u.username, '') AS username, "
            "       COALESCE(NULLIF(c.full_name,''), u.full_name, '') AS full_name, "
            "       c.created_at, (u.user_id IS NOT NULL) AS in_bot "
            "FROM giveaway_comments c LEFT JOIN users u ON u.user_id=c.user_id "
            "WHERE c.giveaway_id=$1 ORDER BY c.created_at", gid)
    return [dict(r) for r in rows]


async def giveaway_set_winners(gid: int, winners: list, reserves: list) -> None:
    """Сохраняет итоги. Перезапись разрешена: пересчитать до публикации можно."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM giveaway_winners WHERE giveaway_id=$1", gid)
            for _i, _u in enumerate(winners, 1):
                await conn.execute(
                    "INSERT INTO giveaway_winners (giveaway_id, user_id, place, is_reserve) "
                    "VALUES ($1,$2,$3,FALSE) ON CONFLICT DO NOTHING", gid, int(_u), _i)
            for _i, _u in enumerate(reserves, 1):
                await conn.execute(
                    "INSERT INTO giveaway_winners (giveaway_id, user_id, place, is_reserve) "
                    "VALUES ($1,$2,$3,TRUE) ON CONFLICT DO NOTHING", gid, int(_u), _i)


async def giveaway_winners_list(gid: int) -> list:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT w.user_id, w.place, w.is_reserve, "
            "       COALESCE(u.username,'') AS username, COALESCE(u.full_name,'') AS full_name "
            "FROM giveaway_winners w LEFT JOIN users u ON u.user_id=w.user_id "
            "WHERE w.giveaway_id=$1 ORDER BY w.is_reserve, w.place", gid)
    return [dict(r) for r in rows]


async def get_next_gpt_code(plan: str = "plus", provider: str = "987ai",
                            route: str | None = None):
    """Выдаёт следующий свободный код ИЗ ПУЛА КОНКРЕТНОГО САЙТА.

    Приоритет: 'ok' → 'unchecked' → помеченные. 'used'/'invalid' не выдаются.

    route ('ios' | 'ph') сужает выборку до нужного маршрута. Это ключевая
    защита: филиппинский код на аккаунте с активной подпиской сгорает впустую,
    поэтому его нельзя выдать «заодно». route=None — старое поведение
    (любой код), оставлено для прочих сайтов и ручных сценариев.
    """
    pool = await get_pool()
    _r = (route or "").strip().lower() or None
    async with pool.acquire() as conn:
        # Три очереди: подтверждённые сверкой → непроверенные → помеченные
        # подозрительными. Помеченные выдаются ПОСЛЕДНИМИ, но не блокируются:
        # сверка могла ошибиться, а без кода клиент останется ни с чем.
        for _status_cond in ("COALESCE(check_status,'unchecked') = 'ok'",
                             "COALESCE(check_status,'unchecked') = 'unchecked'",
                             "COALESCE(check_status,'unchecked') NOT IN ('used','invalid')"):
            if _r:
                row = await conn.fetchrow(
                    f"""UPDATE gpt_codes SET is_used=TRUE, reserved_at=NOW()
                        WHERE id=(SELECT id FROM gpt_codes
                                  WHERE plan=$1 AND provider=$2 AND is_used=FALSE
                                    AND route=$3 AND {_status_cond}
                                  ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
                        RETURNING code""", plan, provider, _r)
            else:
                row = await conn.fetchrow(
                    f"""UPDATE gpt_codes SET is_used=TRUE, reserved_at=NOW()
                        WHERE id=(SELECT id FROM gpt_codes
                                  WHERE plan=$1 AND provider=$2 AND is_used=FALSE
                                    AND {_status_cond}
                                  ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
                        RETURNING code""", plan, provider)
            if row:
                return row["code"]
    return None


async def count_gpt_free_by_route() -> list[dict]:
    """Свободные коды по маршруту и тарифу: [{route, plan, free}]."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT COALESCE(route,'') AS route, plan, COUNT(*) AS free "
            "FROM gpt_codes WHERE is_used=FALSE AND provider='bpa' "
            "AND COALESCE(check_status,'unchecked') NOT IN ('used','invalid') "
            "GROUP BY COALESCE(route,''), plan ORDER BY route, plan")
    return [dict(r) for r in rows]


async def set_gpt_code_route(code: str, route: str) -> bool:
    """Ручная разметка маршрута для кода с незнакомым префиксом."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        r = await conn.execute("UPDATE gpt_codes SET route=$2 WHERE code=$1",
                               code, (route or "").strip().lower() or None)
    return str(r).split()[-1] == "1"


async def count_gpt_free_by_provider() -> dict:
    """Свободные коды ChatGPT по сайтам: {provider: count}."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT provider, COUNT(*) AS free FROM gpt_codes "
            "WHERE is_used=FALSE AND COALESCE(check_status,'unchecked') NOT IN ('used','invalid') "
            "GROUP BY provider")
    return {r["provider"]: int(r["free"]) for r in rows}

async def release_gpt_code(code: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE gpt_codes SET is_used=FALSE, used_by=NULL, used_at=NULL, order_id=NULL WHERE code=$1", code)

def _extract_email_from_token(token: str) -> str:
    """Извлекает email из JWT accessToken без верификации подписи."""
    try:
        import base64, json as _json
        payload_b64 = token.split(".")[1]
        # base64url padding
        padding = 4 - len(payload_b64) % 4
        if padding != 4:
            payload_b64 += "=" * padding
        payload = _json.loads(base64.urlsafe_b64decode(payload_b64))
        # OpenAI кладёт email в https://api.openai.com/profile
        profile = payload.get("https://api.openai.com/profile", {})
        return profile.get("email", "") or payload.get("email", "")
    except Exception:
        return ""


async def mark_gpt_code_used(code: str, user_id: int, order_id: str, email: str = ""):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE gpt_codes SET used_by=$1, order_id=$2, email=$3, used_at=NOW() WHERE code=$4",
            user_id, order_id, email, code)

async def activation_hours(svc: str = None) -> int:
    """Срок жизни сессии активации в часах (настраивается админом, по сервисам).
    Приоритет: activation_hours:{svc} → общий activation_hours → 12."""
    try:
        _v = ""
        if svc:
            _v = await get_setting(f"activation_hours:{svc}", "") or ""
        if not _v:
            _v = await get_setting("activation_hours", "12") or "12"
        h = int(_v)
    except Exception:
        h = 12
    return max(1, min(168, h))


async def save_pending_activation(user_id: int, code: str, order_id: str, plan: str, plan_name: str,
                                  provider: str = "987ai"):
    _h = await activation_hours("chatgpt")
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Срок активации настраивается (activation_hours, по умолчанию 12ч) — и при
        # создании, и при обновлении. make_interval позволяет подставить часы параметром.
        await conn.execute(
            """INSERT INTO gpt_pending_activations
                   (user_id, code, order_id, plan, plan_name, provider, expires_at)
               VALUES ($1,$2,$3,$4,$5,$6, NOW()+make_interval(hours => $7))
               ON CONFLICT (user_id) DO UPDATE
               SET code=$2, order_id=$3, plan=$4, plan_name=$5, provider=$6, session_raw=NULL,
                   created_at=NOW(), expires_at=NOW()+make_interval(hours => $7)""",
            user_id, code, order_id, plan, plan_name, provider, _h)

async def claim_gpt_activation(user_id: int, stale_minutes: int = 10) -> bool:
    """Атомарно «занимает» активацию клиента. True — можно запускать.

    Раньше защита от параллельного запуска жила в словаре в памяти процесса и
    терялась при каждом деплое: два запуска брали ДВА кода из пула, первый
    активировал подписку, второй падал с «на аккаунте уже есть Plus» — минус один
    оплаченный код. Метка в БД переживает рестарт; через stale_minutes она
    считается протухшей (зависшая активация не блокирует клиента навсегда).
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        r = await conn.execute(
            "UPDATE gpt_pending_activations SET activating_at = NOW() "
            "WHERE user_id = $1 AND (activating_at IS NULL "
            "      OR activating_at < NOW() - make_interval(mins => $2))",
            user_id, int(stale_minutes)
        )
        try:
            _ok = str(r).split()[-1] == "1"
        except Exception:
            return True
        if _ok:
            return True
        # Ноль изменённых строк — это ДВА разных случая, а раньше оба означали
        # «занято»:
        #   • строка есть и метка свежая — активация правда идёт, ждём;
        #   • строки НЕТ вовсе — занимать нечего, и блокировать не за что.
        # Во втором случае клиент получал «активация уже выполняется» и не мог
        # запустить её НИКОГДА: замок не отпустится, потому что отпускать
        # нечего. Разводим эти случаи.
        _exists = await conn.fetchval(
            "SELECT 1 FROM gpt_pending_activations WHERE user_id = $1", user_id)
    if not _exists:
        logging.warning(
            f"claim_gpt_activation: у {user_id} нет строки ожидания — "
            f"блокировать нечего, пропускаю")
        return True
    return False


async def claim_activation(key: str, stale_minutes: int = 20) -> bool:
    """Атомарно занимает замок с именем key. True — можно запускать.

    Работает как INSERT ... ON CONFLICT DO UPDATE с условием по возрасту: если
    замок свежий (кто-то уже работает) — обновления не будет и вернётся False.
    Через stale_minutes замок считается протухшим (зависшая задача не блокирует
    клиента навсегда). Не привязан к конкретной таблице — годится для любой
    длительной операции «по одной на клиента».
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        r = await conn.execute(
            "INSERT INTO activation_claims (key, claimed_at) VALUES ($1, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET claimed_at = NOW() "
            "WHERE activation_claims.claimed_at < NOW() - make_interval(mins => $2)",
            key, int(stale_minutes)
        )
    try:
        return str(r).split()[-1] == "1"
    except Exception:
        return True


async def activation_cooldown(key: str, seconds: int = 60) -> int:
    """Пропускает не чаще одной попытки в `seconds` секунд.

    Возвращает 0 — можно запускать (отметка времени обновлена), либо число
    секунд, которые осталось подождать. Отметка живёт в той же таблице
    activation_claims и переживает рестарт: раньше клиент мог долбить кнопку
    «Активировать» без конца, каждое нажатие поднимало полную цепочку по сайтам
    и заваливало админа алертами.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "INSERT INTO activation_claims (key, claimed_at) VALUES ($1, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET claimed_at = NOW() "
            "WHERE activation_claims.claimed_at < NOW() - make_interval(secs => $2) "
            "RETURNING claimed_at",
            key, int(seconds)
        )
        if row is not None:
            return 0
        left = await conn.fetchval(
            "SELECT CEIL(EXTRACT(EPOCH FROM ("
            "  activation_claims.claimed_at + make_interval(secs => $2) - NOW()"
            "))) FROM activation_claims WHERE key = $1",
            key, int(seconds)
        )
    try:
        return max(1, int(left or 1))
    except Exception:
        return int(seconds)


async def release_activation(key: str):
    """Снимает замок (после завершения задачи — успешного или нет)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM activation_claims WHERE key = $1", key)


async def release_gpt_activation(user_id: int):
    """Снимает метку активации (после завершения задачи — успешного или нет)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE gpt_pending_activations SET activating_at = NULL WHERE user_id = $1",
            user_id)


async def get_pending_activation(user_id: int):
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM gpt_pending_activations WHERE user_id=$1 AND expires_at>NOW()", user_id)
    return dict(row) if row else None

async def get_pending_activation_by_code(code: str):
    """Фолбэк-идентификация: найти pending по коду активации (когда initData не прошёл)."""
    if not code:
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM gpt_pending_activations WHERE code=$1 AND expires_at>NOW() "
            "ORDER BY created_at DESC LIMIT 1", code)
    return dict(row) if row else None

async def delete_pending_activation(user_id: int, order_id: str | None = None):
    """Удаляет резерв активации клиента.

    order_id — удалять ТОЛЬКО резерв этого заказа. Резерв хранится по
    user_id (одна строка на клиента), поэтому задача, завершившая заказ A,
    сносила резерв заказа B, если клиент успел оплатить второй: покупатель B
    получал «время активации истекло» при свежей оплате. Внешний аудит
    29.09.2026. Там, где заказ известен, всегда передаём его.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        if order_id:
            await conn.execute(
                "DELETE FROM gpt_pending_activations WHERE user_id=$1 AND order_id=$2",
                user_id, str(order_id))
        else:
            await conn.execute("DELETE FROM gpt_pending_activations WHERE user_id=$1", user_id)


# ── МОНЕТКИ ────────────────────────────────────────────────────────────────────
async def get_gen_count(user_id: int) -> int:
    """Возвращает общее количество генераций пользователя."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        val = await conn.fetchval(
            "SELECT COUNT(*) FROM events WHERE user_id=$1 AND kind LIKE 'gen_%'",
            user_id
        )
        return int(val or 0)


# ── ДИНАМИЧЕСКИЕ ЦЕНЫ ─────────────────────────────────────────────────────────

def _apply_desc_override_to_memory(key: str, plan_name: str, descr: str):
    """Применяет один оверрайд описания к SHOP_CATALOG в памяти.
    plan_name='' → описание сервиса; иначе — описание конкретного тарифа (по имени)."""
    if not descr or key not in SHOP_CATALOG:
        return
    if not plan_name:
        SHOP_CATALOG[key]["desc"] = descr
    else:
        for _pl in SHOP_CATALOG[key].get("plans", []):
            if (_pl.get("name", "") or "").strip() == plan_name.strip():
                _pl["desc"] = descr
                return


async def save_shop_desc_override(key: str, plan_name: str, descr: str):
    """Сохраняет авто-обновлённое описание в БД (переживает рестарт, применяется на загрузке)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS shop_desc_overrides (
                key        TEXT NOT NULL,
                plan_name  TEXT NOT NULL DEFAULT '',
                descr      TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (key, plan_name)
            )
        """)
        await conn.execute("""
            INSERT INTO shop_desc_overrides (key, plan_name, descr, updated_at)
            VALUES ($1,$2,$3,NOW())
            ON CONFLICT (key, plan_name) DO UPDATE SET descr=$3, updated_at=NOW()
        """, key, plan_name or "", descr or "")


async def get_shop_desc_overrides() -> dict:
    """Возвращает {key: {'': service_desc, '<план>': desc, ...}}."""
    pool = await get_pool()
    out: dict = {}
    async with pool.acquire() as conn:
        try:
            rows = await conn.fetch("SELECT key, plan_name, descr FROM shop_desc_overrides")
        except Exception:
            return out
    for r in rows:
        out.setdefault(r["key"], {})[r["plan_name"] or ""] = r["descr"] or ""
    return out


# ─── Черновики описаний (ждут подтверждения админа перед публикацией) ──────────
async def _ensure_desc_drafts_table(conn):
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS shop_desc_drafts (
            key        TEXT NOT NULL,
            plan_name  TEXT NOT NULL DEFAULT '',
            old_descr  TEXT DEFAULT '',
            new_descr  TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ DEFAULT NOW(),
            PRIMARY KEY (key, plan_name)
        )
    """)


async def save_desc_drafts(items):
    """items: список (key, plan_name, old_descr, new_descr). Полностью заменяет черновики."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await _ensure_desc_drafts_table(conn)
        await conn.execute("DELETE FROM shop_desc_drafts")
        for k, pn, old, new in items:
            await conn.execute(
                "INSERT INTO shop_desc_drafts (key,plan_name,old_descr,new_descr) "
                "VALUES ($1,$2,$3,$4) ON CONFLICT (key,plan_name) "
                "DO UPDATE SET old_descr=$3, new_descr=$4, created_at=NOW()",
                k, pn or "", old or "", new or "")


async def get_desc_drafts() -> list:
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            rows = await conn.fetch(
                "SELECT key, plan_name, old_descr, new_descr FROM shop_desc_drafts "
                "ORDER BY key, plan_name")
        except Exception:
            return []
    return [dict(r) for r in rows]


async def update_desc_draft(key: str, plan_name: str, new_descr: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await _ensure_desc_drafts_table(conn)
        await conn.execute(
            "UPDATE shop_desc_drafts SET new_descr=$1 WHERE key=$2 AND plan_name=$3",
            new_descr, key, plan_name or "")


async def clear_desc_drafts():
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            await conn.execute("DELETE FROM shop_desc_drafts")
        except Exception:
            pass


async def apply_desc_drafts() -> int:
    """Публикует все черновики: переносит в оверрайды + применяет к SHOP_CATALOG. Возвращает кол-во."""
    rows = await get_desc_drafts()
    for r in rows:
        await save_shop_desc_override(r["key"], r["plan_name"] or "", r["new_descr"] or "")
        _apply_desc_override_to_memory(r["key"], r["plan_name"] or "", r["new_descr"] or "")
    await clear_desc_drafts()
    return len(rows)


async def load_prices_from_db():
    """Загружает цены из БД и обновляет глобальные словари. 
    Если БД пуста - записывает дефолтные значения из кода."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Кредитные пакеты
        rows = await conn.fetch("SELECT * FROM bot_credit_packs WHERE enabled=TRUE ORDER BY sort_order, price")
        if rows:
            CREDIT_PACKS.clear()
            for i, r in enumerate(rows):
                CREDIT_PACKS[r["key"]] = {
                    "name": r["name"], "credits": r["credits"],
                    "price": r["price"], "stars": r["stars"],
                    "desc": r["description"], "badge": r["badge"],
                }
        else:
            # Записываем дефолтные в БД
            for i, (key, p) in enumerate(CREDIT_PACKS.items()):
                await conn.execute("""
                    INSERT INTO bot_credit_packs (key, name, credits, price, stars, description, badge, sort_order)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (key) DO NOTHING
                """, key, p["name"], p["credits"], p["price"], p.get("stars", 0),
                    p.get("desc", ""), p.get("badge", ""), i)

        # Товары магазина
        # Сохраняем дефолтные описания из кода (имена, emoji, тексты описаний)
        # Цены и включённость берём из БД — чтобы сохранялись правки через админку
        _code_catalog = {k: v for k, v in SHOP_CATALOG.items()}

        rows_shop = await conn.fetch("SELECT * FROM bot_shop_items ORDER BY key, sort_order, plan_idx")
        if rows_shop:
            SHOP_CATALOG.clear()
            for r in rows_shop:
                if not r["enabled"]:
                    continue
                k = r["key"]
                # Описание сервиса берём из кода (если есть), иначе из БД
                code_svc = _code_catalog.get(k, {})
                if k not in SHOP_CATALOG:
                    SHOP_CATALOG[k] = {
                        "_key":  k,
                        "name":  r["service_name"] or code_svc.get("name", k),
                        "emoji": r["emoji"] if r["emoji"] is not None else code_svc.get("emoji", ""),
                        "emoji_id": code_svc.get("emoji_id", "") or CUSTOM_EMOJI_IDS.get(k, ""),
                        "desc":  r["service_desc"] if r["service_desc"] is not None else code_svc.get("desc", ""),
                        "plans": []
                    }
                plan_idx = r["plan_idx"]
                if plan_idx < 0:
                    continue  # placeholder-строка без тарифа
                # Описание плана берём из кода по индексу (если есть), иначе из БД
                code_plans = code_svc.get("plans", [])
                # Сопоставляем тариф из кода с тарифом из БД ПО НАЗВАНИЮ, а не по индексу —
                # иначе добавленный/переставленный тариф (напр. Go) подхватывает чужое имя/описание.
                _dbname = (r["plan_name"] or "").strip()
                code_plan = next(
                    (cp for cp in code_plans if (cp.get("name", "") or "").strip() == _dbname),
                    {}
                )
                SHOP_CATALOG[k]["plans"].append({
                    "name":  r["plan_name"],
                    "_db_plan_idx": plan_idx,
                    "price": r["price"],   # цена — из БД (сохраняет правки через /admin)
                    "stars": r["stars"],
                    "desc":  r["plan_desc"] if r["plan_desc"] is not None else code_plan.get("desc", ""),
                })

            # _nsgifts-сервисы (App Store / NS Gifts) живут только в коде (без тарифов в БД),
            # поэтому при пересборке каталога из БД их нужно вернуть — иначе кнопка пропадает.
            # Ключи пулов кодов у переименованных тарифов ChatGPT/Claude. 12.11.2026
            try:
                from config import PLAN_CODE_KEYS as _pck
                for _r_ck in await conn.fetch("SELECT key, value FROM settings WHERE key LIKE 'code_key:%'"):
                    _p_ck = str(_r_ck["key"]).split(":", 2)
                    if len(_p_ck) == 3 and _p_ck[1] in _pck and _r_ck["value"]:
                        _pck[_p_ck[1]][_p_ck[2]] = _r_ck["value"]
            except Exception as _e_ck:
                logging.warning(f"code_key load: {_e_ck}")

            for _k, _svc in _code_catalog.items():
                if _svc.get("_nsgifts"):
                    if _k not in SHOP_CATALOG:
                        SHOP_CATALOG[_k] = dict(_svc)
                        SHOP_CATALOG[_k].setdefault("_key", _k)
                    else:
                        SHOP_CATALOG[_k]["_nsgifts"] = True

            # Синхронизируем описания из кода обратно в БД (чтобы не устаревали)
            for key, svc in _code_catalog.items():
                await conn.execute(
                    "UPDATE bot_shop_items SET service_name=COALESCE(NULLIF(service_name,''),$1), emoji=COALESCE(emoji,$2), "
                    "service_desc=CASE WHEN service_desc IS NULL OR service_desc='' THEN $3 ELSE service_desc END "
                    "WHERE key=$4",
                    svc["name"], svc.get("emoji", ""), svc.get("desc", ""), key
                )
                # ВАЖНО: НЕ переименовываем тарифы по позиции (plan_idx) — иначе после деплоя
                # имя и цена разъезжаются. Сопоставляем по ИМЕНИ и только дозаполняем пустые описания.
                for plan in svc.get("plans", []):
                    await conn.execute(
                        "UPDATE bot_shop_items SET "
                        "plan_desc=CASE WHEN plan_desc IS NULL OR plan_desc='' THEN $1 ELSE plan_desc END "
                        "WHERE key=$2 AND plan_name=$3",
                        plan.get("desc", ""), key, plan["name"]
                    )
        else:
            # БД пуста — записываем всё из кода
            for key, s in SHOP_CATALOG.items():
                for i, p in enumerate(s.get("plans", [])):
                    await conn.execute("""
                        INSERT INTO bot_shop_items
                        (key, plan_idx, service_name, emoji, service_desc, plan_name, price, stars, plan_desc, sort_order)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT (key, plan_idx) DO NOTHING
                    """, key, i, s["name"], s.get("emoji",""), s.get("desc",""),
                        p["name"], p["price"], p.get("stars",0), p.get("desc",""), i)

        # ── Оверрайды описаний (авто-обновление моделей) поверх кода ──
        try:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS shop_desc_overrides (
                    key        TEXT NOT NULL,
                    plan_name  TEXT NOT NULL DEFAULT '',
                    descr      TEXT NOT NULL DEFAULT '',
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (key, plan_name)
                )
            """)
            _ovr = await conn.fetch("SELECT key, plan_name, descr FROM shop_desc_overrides")
            for _o in _ovr:
                _apply_desc_override_to_memory(_o["key"], _o["plan_name"] or "", _o["descr"] or "")
        except Exception as _e:
            logging.error(f"apply shop_desc_overrides: {_e}")

        # Explicit admin edits belong to a stable DB plan ID, not a shared
        # display name; preserve empty texts and duplicate-name variants.
        _admin_desc = {r['key']:r['value'] for r in await conn.fetch(
            "SELECT key,value FROM settings WHERE key LIKE 'admin_plan_desc:%'")}
        for _k,_svc in SHOP_CATALOG.items():
            for _p in _svc.get('plans',[]):
                _setting = f'admin_plan_desc:{_k}:{_p.get("_db_plan_idx")}'
                if _setting in _admin_desc:_p['desc'] = _admin_desc[_setting]

        from catalog_maintenance import apply_reviewed_catalog, align_suno_method
        await apply_reviewed_catalog(conn, SHOP_CATALOG)
        await align_suno_method(conn, SHOP_CATALOG)
        # Точечные заплатки описаний (catalog_patch_*.json): только изменённые
        # позиции и только если владелец не правил их вручную. Отчёт — владельцу.
        try:
            import glob as _glob_cp, os as _os_cp
            from catalog_patch import apply_catalog_patch, report_text
            for _cp in sorted(_glob_cp.glob(_os_cp.path.join(_os_cp.path.dirname(_os_cp.path.abspath(__file__)), "catalog_patch_*.json"))):
                _rep = await apply_catalog_patch(conn, SHOP_CATALOG, _cp)
                if _rep:
                    await conn.execute(
                        "INSERT INTO settings(key,value) VALUES('catalog_patch_notify',$1) "
                        "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value", report_text(_rep))
        except Exception as _e_cp:
            logging.error(f"catalog patch: {_e_cp}")
        try:
            from catalog_maintenance import hide_duplicate_plans
            _hid = await hide_duplicate_plans(conn, SHOP_CATALOG)
            if _hid:
                logging.info(f"catalog duplicates hidden: {[(h['key'], h['name']) for h in _hid]}")
        except Exception as _e_hd:
            logging.error(f"catalog duplicates: {_e_hd}")

        # Часть 36: разовый перевод цен генераций на «закуп + ~40%». Цены в
        # bot_gen_prices перекрывают код, поэтому без этой миграции новые цены
        # из config.py не заработали бы. Выполняется ОДИН раз (флаг в settings),
        # дальше снова главная — админка.
        try:
            _v36 = await conn.fetchval("SELECT value FROM settings WHERE key='gen_prices_v36'")
            if _v36 != "1":
                _n36 = 0
                for _sec36, _d36 in (("image", IMAGE_MODELS), ("video", VIDEO_MODELS),
                                     ("edit", EDIT_MODELS), ("anim", ANIM_MODELS)):
                    for _k36, _m36 in _d36.items():
                        _r36 = await conn.execute(
                            "UPDATE bot_gen_prices SET credits=$1 WHERE model_key=$2",
                            int(_m36.get("credits", 0)), _k36)
                        if _r36.endswith(" 1"):
                            _n36 += 1
                for _old36, _new36 in PACK_DESC_V36.items():
                    await conn.execute(
                        "UPDATE bot_credit_packs SET description=$1 WHERE description=$2",
                        _new36, _old36)
                for _pk36 in CREDIT_PACKS.values():  # пакеты уже прочитаны выше
                    if _pk36.get("desc") in PACK_DESC_V36:
                        _pk36["desc"] = PACK_DESC_V36[_pk36["desc"]]
                await conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('gen_prices_v36','1') "
                    "ON CONFLICT (key) DO UPDATE SET value='1'")
                logging.info(f"gen_prices_v36: цены генераций обновлены в БД ({_n36} моделей)")
        except Exception as _e36:
            logging.warning(f"gen_prices_v36 skipped: {_e36}")

        # Часть 37: модели заменены на новые версии (Flux 3, Ideogram 4.5,
        # GPT Image 2.5, Grok 2.0/1.5, Wan 3.0) — у них другой закуп, поэтому
        # цены этих ключей один раз переписываются из кода.
        try:
            _v37 = await conn.fetchval("SELECT value FROM settings WHERE key='gen_prices_v37'")
            if _v37 != "1":
                for _k37 in ("flux_pro", "ideogram_v3", "grok_img", "grok_img_pro", "gptimg_fast",
                             "gptimg_std", "gptimg_pro", "wan_22", "grok_vid", "edit_grok",
                             "edit_gpt", "edit_flux", "anim_grok", "anim_wan"):
                    for _d37 in (IMAGE_MODELS, VIDEO_MODELS, EDIT_MODELS, ANIM_MODELS):
                        if _k37 in _d37:
                            await conn.execute(
                                "UPDATE bot_gen_prices SET credits=$1 WHERE model_key=$2",
                                int(_d37[_k37].get("credits", 0)), _k37)
                await conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('gen_prices_v37','1') "
                    "ON CONFLICT (key) DO UPDATE SET value='1'")
                logging.info("gen_prices_v37: цены обновлённых моделей записаны в БД")
        except Exception as _e37:
            logging.warning(f"gen_prices_v37 skipped: {_e37}")

        # Часть 38 (04.12.2026): модели обновлены до актуальных — Gemini Omni 1.2
        # (дешевле), Kling 4.0 Flash / 4.0 HD, Nano Banana 2 Lite, GPT Image 2.6,
        # Ideogram 4.6. У ключей ниже другой закуп, поэтому их цены один раз
        # переписываются из кода. Новые ключи (kling_4, minimax_*, flux3_max,
        # edit_ideogram, anim_kling_hd, anim_minimax, anim_flux3max) берут цену из
        # кода сами: в bot_gen_prices их строк нет.
        try:
            _v38 = await conn.fetchval("SELECT value FROM settings WHERE key='gen_prices_v38'")
            if _v38 != "1":
                for _k38 in ("vid_lite", "vid_fast", "vid_pro", "kling_turbo", "kling_pro",
                             "nb_flash", "anim_veo", "anim_kling"):
                    for _d38 in (IMAGE_MODELS, VIDEO_MODELS, EDIT_MODELS, ANIM_MODELS):
                        if _k38 in _d38:
                            await conn.execute(
                                "UPDATE bot_gen_prices SET credits=$1 WHERE model_key=$2",
                                int(_d38[_k38].get("credits", 0)), _k38)
                await conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('gen_prices_v38','1') "
                    "ON CONFLICT (key) DO UPDATE SET value='1'")
                logging.info("gen_prices_v38: цены обновлённых моделей записаны в БД")
        except Exception as _e38:
            logging.warning(f"gen_prices_v38 skipped: {_e38}")

        # Часть 39 (30.12.2026): видео-тренды перешли на Mischief 2, закупка втрое ниже.
        # Меняем только прежнюю цену из кода; цену, которую поставил админ, не трогаем.
        try:
            if await conn.fetchval("SELECT value FROM settings WHERE key='gen_prices_v39'") != "1":
                await conn.execute(
                    "UPDATE bot_gen_prices SET credits=39 WHERE model_key='tool_trend_video' AND credits=109")
                await conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('gen_prices_v39','1') "
                    "ON CONFLICT (key) DO UPDATE SET value='1'")
        except Exception as _e39:
            logging.warning(f"gen_prices_v39 skipped: {_e39}")

        # Часть 40 (30.12.2026): у Gemini Omni и Grok появился выбор 5/10/15 сек, базовая
        # цена теперь за 5 секунд (была за 8 и 6). Цену, которую поставил админ, не трогаем.
        try:
            if await conn.fetchval("SELECT value FROM settings WHERE key='gen_prices_v40'") != "1":
                for _k40, _was40, _now40 in (("vid_lite", 169, 109), ("vid_fast", 259, 159), ("vid_pro", 519, 329),
                                             ("anim_veo", 259, 159), ("grok_vid", 49, 45)):
                    await conn.execute("UPDATE bot_gen_prices SET credits=$1 WHERE model_key=$2 AND credits=$3",
                                       _now40, _k40, _was40)
                await conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('gen_prices_v40','1') "
                    "ON CONFLICT (key) DO UPDATE SET value='1'")
        except Exception as _e40:
            logging.warning(f"gen_prices_v40 skipped: {_e40}")

        # Часть 41: в описаниях пакетов — число роликов по новым ценам. Текст, который
        # поправил админ, не совпадёт со старым и останется как есть.
        try:
            if await conn.fetchval("SELECT value FROM settings WHERE key='pack_desc_v41'") != "1":
                for _old41, _new41 in PACK_DESC_V41.items():
                    await conn.execute("UPDATE bot_credit_packs SET description=$1 WHERE description=$2",
                                       _new41, _old41)
                await conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('pack_desc_v41','1') "
                    "ON CONFLICT (key) DO UPDATE SET value='1'")
                for _pk41 in CREDIT_PACKS.values():  # пакеты уже прочитаны выше
                    _pk41["desc"] = PACK_DESC_V41.get(_pk41.get("desc"), _pk41.get("desc"))
        except Exception as _e41:
            logging.warning(f"pack_desc_v41 skipped: {_e41}")

        # Цены на генерации + список отключённых моделей
        rows_gen = await conn.fetch("SELECT * FROM bot_gen_prices")
        if rows_gen:
            DISABLED_MODELS.clear()
            for r in rows_gen:
                key = r["model_key"]
                credits = r["credits"]
                enabled = r["enabled"]
                # Цену выключенной модели тоже читаем: раньше после перезапуска
                # админка показывала у неё цену из кода, а не сохранённую.
                set_model_credits(key, credits)
                if not enabled:
                    DISABLED_MODELS.add(key)
            # Отключённые провайдером модели не включаются из БД ни при каких условиях
            DISABLED_MODELS.update(RETIRED_MODELS)
            # Часть 38: новых моделей в таблице нет — добавляем их строки, иначе
            # переключатель «вкл/выкл» и правка цены в админке на них не действуют.
            _known = {r["model_key"] for r in rows_gen}
            for _sec, _, _dct in gen_sections():
                for _key, _m in _dct.items():
                    if _key not in _known:
                        # Часть 39: новые функции (tool) стартуют выключенными —
                        # до проверки их видит только админ.
                        if _sec == "tool":
                            DISABLED_MODELS.add(_key)
                        await conn.execute("""
                            INSERT INTO bot_gen_prices (model_key, section, credits, enabled)
                            VALUES ($1,$2,$3,$4) ON CONFLICT (model_key) DO NOTHING
                        """, _key, _sec, int(_m.get("credits", 10)), _sec != "tool")
        else:
            # Записываем дефолтные
            for section, _, _dct in gen_sections():
                for key, m in _dct.items():
                    if section == "tool":
                        DISABLED_MODELS.add(key)
                    await conn.execute("""
                        INSERT INTO bot_gen_prices (model_key, section, credits, enabled)
                        VALUES ($1,$2,$3,$4) ON CONFLICT (model_key) DO NOTHING
                    """, key, section, m.get("credits", 10), section != "tool")

    logging.info("✅ Цены загружены из БД")


async def get_coins(user_id: int) -> float:
    pool = await get_pool()
    async with pool.acquire() as conn:
        val = await conn.fetchval(
            "SELECT COALESCE(coins, 0) FROM users WHERE user_id=$1", user_id
        )
        return float(val or 0)

# Движения монеток пишем в СОБЫТИЯ, а не только в лог.
#
# 18.09.2026 клиент написал: «монетки-кэшбэк насыпались, а потом куда-то
# пропали». Ответить было нечем: начисления и списания уходили только в
# logging.info, то есть в лог Railway, который ротируется. Через неделю
# восстановить картину невозможно в принципе — ни клиенту объяснить, ни свою
# правоту проверить. Строка в events стоит доли миллисекунды и живёт вечно.

async def add_coins(user_id: int, amount: float, reason: str = "", conn=None):
    """conn — выполнить в уже открытой транзакции вызывающего (см.
    add_credits_batch: начисление и право на него должны быть неразделимы)."""
    if conn is not None:
        await conn.execute(
            "UPDATE users SET coins = COALESCE(coins, 0) + $1 WHERE user_id=$2",
            round(amount, 2), user_id
        )
        logging.info(f"add_coins uid={user_id} +{amount:.2f} reason={reason} (в транзакции)")
        # Журнал пишем НА КОННЕКЦИИ ВЫЗЫВАЮЩЕГО. Раньше он брал вторую из пула
        # прямо посреди чужой транзакции — прямой путь к полному зависанию бота
        # при одновременных оплатах (см. log_event). Побочно стало правильнее:
        # откатилась транзакция — откатилась и запись, а не висит «начислено».
        try:
            await log_event(user_id, "coins",
                            f"+{round(amount, 2)} ₽" + (f" — {reason}" if reason else ""),
                            conn=conn)
        except Exception:
            pass
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET coins = COALESCE(coins, 0) + $1 WHERE user_id=$2",
            round(amount, 2), user_id
        )
    logging.info(f"add_coins uid={user_id} +{amount:.2f} reason={reason}")
    try:
        await log_event(user_id, "coins",
                        f"+{round(amount, 2)} ₽" + (f" — {reason}" if reason else ""))
    except Exception:
        pass

async def deduct_coins(user_id: int, amount: float, reason: str = "", conn=None) -> bool:
    """conn — списать в уже открытой транзакции вызывающего.

    Нужно, чтобы списание и создание заказа были неразделимы: иначе монетки
    уходят, заказа нет, и вернуть их не по чему (внешний аудит 29.09.2026).
    """
    # SECURITY: 0 или отрицательное списание недопустимо (иначе обход оплаты монетками)
    if amount is None or amount <= 0:
        return False
    _q = ("UPDATE users SET coins = coins - $1 "
          "WHERE user_id=$2 AND COALESCE(coins,0) >= $1")
    if conn is not None:
        _ok = int((await conn.execute(_q, round(amount, 2), user_id)).split()[-1]) > 0
        if _ok:
            logging.info(f"deduct_coins uid={user_id} -{amount:.2f} reason={reason} (в транзакции)")
            # Журнал — на коннекции вызывающего, без захода в пул за второй.
            # См. log_event: вложенный acquire внутри транзакции вешал бота.
            try:
                await log_event(user_id, "coins",
                                f"−{round(amount, 2)} ₽" + (f" — {reason}" if reason else ""),
                                conn=conn)
            except Exception:
                pass
        return _ok
    pool = await get_pool()
    async with pool.acquire() as conn:
        result = await conn.execute(_q, round(amount, 2), user_id)
        _ok = int(result.split()[-1]) > 0
    if _ok:
        try:
            await log_event(user_id, "coins",
                            f"−{round(amount, 2)} ₽" + (f" — {reason}" if reason else ""))
        except Exception:
            pass
    return _ok


async def log_event(user_id: int | None, kind: str, data: str = "", conn=None):
    """Логирует критичное событие в БД. Ошибки не пробрасывает.

    conn — писать в УЖЕ ОТКРЫТОЙ транзакции вызывающего. Это не мелочь:
    раньше журнал всегда брал ВТОРУЮ коннекцию из пула. Денежные хелперы
    (add_coins, deduct_coins) зовут его изнутри транзакции — значит задача
    держала одну коннекцию и вставала в очередь за второй. При max_size=20
    двадцати одновременных оплат монетками хватало, чтобы пул кончился и
    бот завис ЦЕЛИКОМ и НАВСЕГДА: таймаута у acquire нет. Воспроизведено на
    живой PostgreSQL 29.09.2026 (самопроверка после повторного аудита).

    Пишем через SAVEPOINT (вложенный transaction()): в PostgreSQL любая
    упавшая команда убивает ВСЮ транзакцию, и проглоченная ошибка журнала
    утащила бы за собой списание денег. Savepoint откатывает только журнал.
    """
    _sql = "INSERT INTO events (user_id, kind, data) VALUES ($1, $2, $3)"
    _args = (user_id, kind, data[:2000] if data else None)
    if conn is not None:
        try:
            async with conn.transaction():      # SAVEPOINT внутри чужой транзакции
                await conn.execute(_sql, *_args)
        except Exception as e:
            logging.error(f"log_event failed (в транзакции): {e}")
        return
    try:
        pool = await get_pool()
        async with pool.acquire() as _c_le:
            await _c_le.execute(_sql, *_args)
    except Exception as e:
        logging.error(f"log_event failed: {e}")


# ─── Промокоды ─────────────────────────────────────────────

async def create_promo(code: str, kind: str, value: int, max_uses: int = 1, days_valid: int = 0,
                       service_key: str = None) -> tuple[bool, str]:
    """Создаёт промокод. kind: 'percent' или 'credits'. days_valid=0 - бессрочный.
    service_key: сервис магазина, на который действует скидка (None = на все)."""
    code = code.strip().upper()
    if not code or not code.replace("_", "").replace("-", "").isalnum():
        return False, "Код должен содержать только буквы, цифры, _ и -"
    if kind not in ("percent", "credits"):
        return False, "kind должен быть 'percent' или 'credits'"
    if kind == "percent" and not (1 <= value <= 99):
        return False, "Процент должен быть от 1 до 99"
    if kind == "credits" and value < 1:
        return False, "Кредиты должны быть больше 0"

    expires_sql = "NOW() + ($5 || ' days')::INTERVAL" if days_valid > 0 else "NULL"
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            _svc = service_key or None
            if days_valid > 0:
                await conn.execute(
                    "INSERT INTO promocodes (code, kind, value, max_uses, expires_at, service_key) "
                    "VALUES ($1, $2, $3, $4, NOW() + ($5 || ' days')::INTERVAL, $6)",
                    code, kind, value, max_uses, str(days_valid), _svc
                )
            else:
                await conn.execute(
                    "INSERT INTO promocodes (code, kind, value, max_uses, service_key) VALUES ($1, $2, $3, $4, $5)",
                    code, kind, value, max_uses, _svc
                )
        return True, f"Промокод {code} создан"
    except Exception as e:
        if "duplicate" in str(e).lower() or "unique" in str(e).lower():
            return False, "Такой код уже существует"
        return False, f"Ошибка: {e}"


async def get_promo(code: str) -> dict | None:
    code = code.strip().upper()
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM promocodes WHERE code=$1 AND active=TRUE", code
        )
    return dict(row) if row else None


async def check_promo_for_user(code: str, user_id: int) -> tuple[bool, str, dict | None]:
    """Проверяет, может ли юзер применить промокод. Возвращает (ok, msg, promo_dict)."""
    p = await get_promo(code)
    if not p:
        return False, "Промокод не найден или деактивирован", None
    if p.get("expires_at"):
        import datetime as _dt
        if p["expires_at"] < _dt.datetime.now():
            return False, "Срок действия промокода истёк", None
    if p["max_uses"] and p["used_count"] >= p["max_uses"]:
        return False, "Промокод уже использован максимальное число раз", None
    # Лимитированный промокод: учитываем «занятые» лимиты — заказы других клиентов,
    # созданные с этим кодом и ещё не оплаченные. Без этого один код с max_uses=1
    # можно было применить в неограниченном числе параллельных заказов: счётчик
    # растёт только при оплате, и скидку получали все.
    if p["max_uses"]:
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                # Считаем РАЗНЫХ клиентов, и СЕБЯ тоже. Раньше свои же
                # неоплаченные счета исключались: один клиент выписывал
                # несколько счетов с одноразовой скидкой и потом оплачивал их
                # все. COUNT(DISTINCT user_id) при этом не мешает переоформить
                # счёт: несколько своих счетов считаются как одна бронь.
                # Внешний аудит 29.09.2026.
                _reserved = await conn.fetchval(
                    "SELECT COUNT(DISTINCT user_id) FROM fk_orders "
                    "WHERE promo_code=$1 AND status='pending' "
                    "AND created_at > NOW() - INTERVAL '30 minutes'",
                    code.strip().upper()
                ) or 0
            if p["used_count"] + int(_reserved) >= p["max_uses"]:
                return False, "Промокод сейчас занят — лимит применений исчерпан", None
        except Exception as _e_res:
            logging.warning(f"check_promo reserved count {code}: {_e_res}")
    # Любой промокод действует на одну оплату клиента, в том числе скидочный без общего лимита.
    pool = await get_pool()
    async with pool.acquire() as conn:
        used = await conn.fetchval(
            "SELECT 1 FROM promo_uses WHERE code=$1 AND user_id=$2", code.strip().upper(), user_id
        )
    if used:
        return False, "Ты уже применял этот промокод", None
    return True, "OK", p


async def redeem_promo(code: str, user_id: int) -> tuple[bool, str]:
    """Применяет промокод с типом 'credits' - начисляет кредиты.
    Для 'percent' применение происходит в оплате пакета.

    Защищена от race condition: если два запроса пройдут одновременно,
    UNIQUE (code, user_id) в promo_uses сработает для одного из них,
    и второй получит ошибку вместо двойного начисления.
    """
    code_upper = code.strip().upper()
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # 1. Получаем промокод с блокировкой - никто другой не сможет его
            #    использовать параллельно для того же user_id (и не сможет
            #    исчерпать max_uses между нашими операциями)
            p = await conn.fetchrow(
                "SELECT * FROM promocodes WHERE code=$1 AND active=TRUE FOR UPDATE",
                code_upper
            )
            if not p:
                return False, "Промокод не найден или деактивирован"

            # 2. Проверка срока действия
            if p["expires_at"]:
                import datetime as _dt
                if p["expires_at"] < _dt.datetime.now():
                    return False, "Срок действия промокода истёк"

            # 3. Проверка лимита использований
            if p["max_uses"] and p["used_count"] >= p["max_uses"]:
                return False, "Промокод уже использован максимальное число раз"

            # 4. Проверка типа
            if p["kind"] != "credits":
                return False, "Этот код - скидка, применяется при покупке пакета"

            # 5. Пытаемся вставить запись об использовании - тут сработает UNIQUE
            try:
                await conn.execute(
                    "INSERT INTO promo_uses (code, user_id) VALUES ($1, $2)",
                    code_upper, user_id
                )
            except asyncpg.UniqueViolationError:
                return False, "Ты уже применял этот промокод"

            # 6. Инкрементим счётчик использований промокода
            await conn.execute(
                "UPDATE promocodes SET used_count = used_count + 1 WHERE code=$1",
                code_upper
            )

            # 7. Начисляем кредиты ЗДЕСЬ ЖЕ, в этой транзакции.
            # Раньше начисление шло после выхода из неё: promo_uses и
            # used_count уже закоммичены, а если процесс падал до начисления,
            # клиент получал «ты уже применял этот промокод» с нулевым
            # балансом и без возможности повторить. Внешний аудит 29.09.2026.
            await add_credits_batch(user_id, p["value"], source="promo",
                                    days_valid=30, conn=conn)
    await log_event(user_id, "promo_redeem", f"code={code_upper} value={p['value']}")
    return True, f"Начислено {p['value']} кредитов!"


async def list_promos(only_active: bool = True, limit: int = 50) -> list:
    pool = await get_pool()
    async with pool.acquire() as conn:
        if only_active:
            rows = await conn.fetch(
                "SELECT * FROM promocodes WHERE active=TRUE ORDER BY created_at DESC LIMIT $1", limit
            )
        else:
            rows = await conn.fetch(
                "SELECT * FROM promocodes ORDER BY created_at DESC LIMIT $1", limit
            )
    return [dict(r) for r in rows]


async def deactivate_promo(code: str) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn:
        r = await conn.execute(
            "UPDATE promocodes SET active=FALSE WHERE code=$1", code.strip().upper()
        )
    return "UPDATE 1" in r


# ─── Партии кредитов с истечением ────────────────────────

async def add_credits_batch(user_id: int, credits: int, source: str = "purchase",
                            days_valid: int = 30, conn=None):
    """Начисляет кредиты отдельной партией. Партия сгорает через days_valid дней.
    Также обновляет основной баланс пользователя для совместимости.

    conn — выполнить в УЖЕ ОТКРЫТОЙ транзакции вызывающего, без своей.
    Нужно там, где право на начисление и само начисление обязаны быть
    неразделимы: иначе «использовано» коммитится, процесс падает, и клиент
    остаётся и без кредитов, и без возможности повторить. Внешний аудит
    29.09.2026 нашёл это в промокодах, реферальном бонусе и оплате.
    """
    async def _grant(_c):
        if days_valid > 0:
            await _c.execute(
                f"INSERT INTO credit_batches (user_id, credits_init, credits_left, source, expires_at) "
                f"VALUES ($1, $2, $2, $3, NOW() + ($4 || ' days')::INTERVAL)",
                user_id, credits, source, str(days_valid)
            )
        else:
            await _c.execute(
                "INSERT INTO credit_batches (user_id, credits_init, credits_left, source) "
                "VALUES ($1, $2, $2, $3)",
                user_id, credits, source
            )
        await _c.execute(
            "UPDATE users SET credits = credits + $1 WHERE user_id=$2",
            credits, user_id
        )

    if conn is not None:
        # Транзакцией владеет вызывающий — своей не открываем.
        await _grant(conn)
        # Журнал писали ТОЛЬКО в ветке без conn — то есть начисления из
        # промокода, реферального бонуса и оплаты (они все идут с conn)
        # в журнал не попадали вовсе. Это именно те начисления, по которым
        # потом разбираются споры о деньгах. Пишем на коннекции вызывающего,
        # внутри SAVEPOINT (см. log_event). Самопроверка 02.10.2026.
        try:
            await log_event(user_id, f"batch_add_{source}",
                            f"credits={credits} days={days_valid}", conn=conn)
        except Exception:
            pass
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Партия и баланс — в одной транзакции (чтобы не разъехались при сбое между ними)
        async with conn.transaction():
            await _grant(conn)
    await log_event(user_id, f"batch_add_{source}", f"credits={credits} days={days_valid}")


async def expire_old_batches() -> int:
    """Списывает истёкшие партии. Возвращает сумму сгоревших кредитов.
    ВАЖНО: купленные и начисленные админом кредиты НЕ сгорают никогда —
    они принадлежат клиенту и должны быть потрачены им самим. Сгорать могут
    только бонусные партии (promo/referral/free)."""
    pool = await get_pool()
    total_expired = 0
    async with pool.acquire() as conn:
        # Список только ИДЕНТИФИКАТОРОВ. Остаток берём заново, уже под
        # блокировкой: раньше он читался здесь и вычитался из баланса
        # минутой позже, а между этим ручная правка баланса из админки могла
        # обнулить ту же партию и выставить новый баланс. Тогда сгорание
        # вычитало устаревшие 100 из уже правильного баланса, и купленные
        # кредиты пропадали. Повторный внешний аудит 30.09.2026, пункт №31.
        _ids = await conn.fetch(
            "SELECT id, user_id FROM credit_batches "
            "WHERE credits_left > 0 AND expires_at IS NOT NULL AND expires_at <= NOW() "
            "AND COALESCE(source,'') NOT IN ('purchase','admin_manual')"
        )
        for r in _ids:
            _done = 0
            try:
                async with conn.transaction():
                    # Порядок блокировок ТОТ ЖЕ, что в admin_set_balance:
                    # сначала пользователь, потом партия. Иначе две эти
                    # операции встанут друг против друга намертво.
                    await conn.fetchval(
                        "SELECT credits FROM users WHERE user_id=$1 FOR UPDATE",
                        r["user_id"])
                    _left = int(await conn.fetchval(
                        "SELECT credits_left FROM credit_batches WHERE id=$1 FOR UPDATE",
                        r["id"]) or 0)
                    if _left <= 0:
                        # Партию уже обнулили, пока мы ждали блокировку.
                        continue
                    await conn.execute(
                        "UPDATE credit_batches SET credits_left = 0 WHERE id=$1", r["id"])
                    await conn.execute(
                        "UPDATE users SET credits = GREATEST(0, credits - $1) "
                        "WHERE user_id=$2", _left, r["user_id"])
                    # conn= обязателен: мы ВНУТРИ транзакции, и журнал без него
                    # брал бы вторую коннекцию из пула на КАЖДУЮ партию.
                    await log_event(r["user_id"], "batch_expired",
                                    f"credits={_left}", conn=conn)
                    _done = _left
            except Exception as _e_exp:
                logging.error(f"expire_old_batches: партия {r['id']} "
                              f"uid={r['user_id']}: {_e_exp}")
                continue
            total_expired += _done
    return total_expired


async def save_consultant_conv(user_id: int, messages: list):
    """Сохраняет историю диалога с консультантом (переживает рестарт)."""
    import json as _j
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO consultant_conv (user_id, messages, updated_at) VALUES ($1,$2,NOW()) "
            "ON CONFLICT (user_id) DO UPDATE SET messages=$2, updated_at=NOW()",
            user_id, _j.dumps(messages, ensure_ascii=False))


async def load_consultant_conv(user_id: int) -> list:
    """Загружает историю диалога с консультантом."""
    import json as _j
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT messages FROM consultant_conv WHERE user_id=$1", user_id)
    if not row or not row["messages"]:
        return []
    try:
        v = row["messages"]
        return _j.loads(v) if isinstance(v, str) else (v or [])
    except Exception:
        return []


async def add_order_msg(order_id: str, sender: str, text: str):
    """Добавляет сообщение в тред заказа (sender: 'admin'|'client')."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO order_thread (order_id, sender, text) VALUES ($1,$2,$3)",
            order_id, sender, text)


async def get_order_thread(order_id: str, limit: int = 60) -> list:
    """Возвращает всю переписку по заказу."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT sender, text, created_at FROM order_thread WHERE order_id=$1 ORDER BY id LIMIT $2",
            order_id, limit)
    return [dict(r) for r in rows]


async def ensure_user(user_id: int, username: str = "", full_name: str = "", referred_by: int = None,
                      *, source: str | None = None):
    """Создаёт юзера или обновляет last_active. При первом создании начисляет 
    приветственные/реферальные кредиты как партию со сроком 30 дней.

    ИМЕНА НЕ ЗАТИРАЕМ. Часть вызовов приходит без username/full_name
    (открытие профиля, вход в канал) — раньше такой вызов писал в базу
    пустоту поверх настоящего имени. Оттуда брались «без имени» в списках
    и ложные флаги накрутки в розыгрыше.

    ВАЖНО: детекция нового юзера через RETURNING (xmax=0 → INSERT, xmax>0 → UPDATE).
    Раньше использовался 'INSERT 0 1' в conn.execute(), но PostgreSQL возвращает
    его И при INSERT, И при ON CONFLICT DO UPDATE - из-за этого кредиты начислялись
    КАЖДЫЙ раз при /start. Бах!
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        if referred_by and referred_by != user_id:
            row = await conn.fetchrow("""
                INSERT INTO users (user_id, credits, username, full_name, referred_by)
                VALUES ($1, 0, $2, $3, $4)
                ON CONFLICT (user_id) DO UPDATE
                SET username=COALESCE(NULLIF(EXCLUDED.username,''), users.username),
                    full_name=COALESCE(NULLIF(EXCLUDED.full_name,''), users.full_name),
                    last_active=NOW()
                RETURNING (xmax = 0) AS is_new
            """, user_id, username, full_name, referred_by)
            is_new = bool(row and row["is_new"])
            if is_new:
                # Пригашённый друг получает реф-бонус как партию (ТОЛЬКО при первой регистрации)
                await add_credits_batch(user_id, REF_WELCOME_CREDITS, source="referral", days_valid=30)
                logging.info(f"✨ New user {user_id} with referrer {referred_by}: +{REF_WELCOME_CREDITS} cr")
        else:
            row = await conn.fetchrow("""
                INSERT INTO users (user_id, credits, username, full_name, source, source_at)
                VALUES ($1, 0, $2, $3, $4, CASE WHEN $4::text IS NOT NULL THEN NOW() END)
                ON CONFLICT (user_id) DO UPDATE
                SET username=COALESCE(NULLIF(EXCLUDED.username,''), users.username),
                    full_name=COALESCE(NULLIF(EXCLUDED.full_name,''), users.full_name),
                    last_active=NOW()
                RETURNING (xmax = 0) AS is_new
            """, user_id, username, full_name, source)
            is_new = bool(row and row["is_new"])
            # ON CONFLICT не трогает даже пустой источник существующего пользователя.
            if source and not is_new:
                await log_event(user_id, "src_touch", source, conn=conn)
            if is_new:
                # Приветственные кредиты партией на 30 дней (ТОЛЬКО при первой регистрации)
                # При массовом старте с рекламы не ждём второе соединение из того же пула.
                async with conn.transaction():
                    await add_credits_batch(user_id, FREE_CREDITS, source="free", days_valid=30, conn=conn)
                logging.info(f"✨ New user {user_id}: +{FREE_CREDITS} welcome cr")

async def mark_started(user_id: int) -> None:
    """Отмечает, что человек реально открывал бота (/start).

    Пишется ровно один раз: дата первого запуска не должна сдвигаться.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET started_at=NOW() WHERE user_id=$1 AND started_at IS NULL",
            user_id)


async def get_setting(key: str, default: str = "") -> str:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT value FROM settings WHERE key=$1", key)
        return row["value"] if row else default

async def set_setting(key: str, value: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value=$2",
            key, value
        )

async def get_user(user_id: int) -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM users WHERE user_id=$1", user_id)
        return dict(row) if row else None

async def get_credits(user_id: int) -> int:
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT credits FROM users WHERE user_id=$1", user_id)
        return row["credits"] if row else 0

async def log_payment(user_id: int, credits: int, amount_rub: int, method: str):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO payments (user_id, credits, amount_rub, method) VALUES ($1,$2,$3,$4)",
            user_id, credits, amount_rub, method
        )
    await log_event(user_id, "payment", f"method={method} credits={credits} amount={amount_rub}")

async def deduct(user_id: int, amount: int, conn=None) -> bool:
    """Списывает кредиты и партии атомарно; conn — транзакция вызывающего."""
    if conn is None:
        pool = await get_pool()
        async with pool.acquire() as own_conn:
            async with own_conn.transaction():
                return await deduct(user_id, amount, conn=own_conn)
    row = await conn.fetchrow(
        "SELECT credits FROM users WHERE user_id=$1 FOR UPDATE", user_id
    )
    if not row or row["credits"] < amount:
        return False

    # 2) Списываем из партий по FIFO - только из активных (не истёкших).
    # Берём активные партии с кредитами, сортируем по expires_at ASC (сперва скоро истекающие),
    # чтобы не терять кредиты. Партии без expires_at (NULL) идут в конец.
    batches = await conn.fetch(
        """SELECT id, credits_left FROM credit_batches
           WHERE user_id = $1 AND credits_left > 0
             AND (expires_at IS NULL OR expires_at > NOW())
           ORDER BY expires_at ASC NULLS LAST, id ASC
           FOR UPDATE""",
        user_id
    )

    remaining = amount
    for b in batches:
        if remaining <= 0:
            break
        take = min(remaining, b["credits_left"])
        await conn.execute(
            "UPDATE credit_batches SET credits_left = credits_left - $1 WHERE id = $2",
            take, b["id"]
        )
        remaining -= take

    # 3) Обновляем общий баланс в users (для обратной совместимости)
    await conn.execute(
        "UPDATE users SET credits = credits - $1 WHERE user_id = $2",
        amount, user_id
    )

    # Если не хватило партий (что странно - значит где-то рассинхрон),
    # логируем для диагностики, но не откатываем - общий баланс уже проверен
    if remaining > 0:
        logging.warning(
            f"deduct partial batch mismatch uid={user_id} amount={amount} "
            f"unallocated={remaining} - баланс списан, но партии не покрывают сумму"
        )
    await log_event(user_id, "deduct", f"amount={amount}", conn=conn)
    return True

async def webgen_job_start(job_id: str, user_id: int, kind: str, model_key: str,
                           cost: int, params: str = "", worker: str = "") -> bool:
    """Списывает кредиты и сохраняет задачу одной транзакцией.

    False — недостаточно кредитов. Ошибка записи/commit пробрасывается:
    поставщика можно вызывать только после True. Повтор job_id вызывает
    ошибку уникальности и откатывает повторное списание.
    """
    cost = int(cost)
    if cost < 0:
        raise ValueError("Стоимость генерации не может быть отрицательной")
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            if not await deduct(int(user_id), cost, conn=conn):
                return False
            await conn.execute(
                "INSERT INTO webgen_jobs (job_id, user_id, kind, model_key, cost, "
                "status, worker, params) VALUES ($1,$2,$3,$4,$5,'running',$6,$7)",
                job_id, int(user_id), kind, model_key, cost, worker, (params or "")[:500])
    return True


async def webgen_job_finish(job_id: str, status: str, err: str = "",
                            refunded: bool = False) -> bool:
    """Закрывает запись журнала. status: done | error.

    Возвращает True, если запись ЕЩЁ БЫЛА за нами (была 'running'). Это и есть
    право вернуть кредиты: если разбор потерянных задач уже забрал её и вернул
    за неё деньги, второй раз возвращать нельзя.
    Если база не ответила — считаем, что право есть: лучше вернуть клиенту
    лишний раз, чем оставить его без кредитов и без результата.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            _r = await conn.execute(
                "UPDATE webgen_jobs SET status=$1, err=$2, refunded=$3, finished_at=NOW() "
                "WHERE job_id=$4 AND status='running'",
                status, (err or "")[:500], 1 if refunded else 0, job_id)
        return str(_r).split()[-1] != "0"
    except Exception as e:
        logging.error(f"webgen_job_finish {job_id}: {e}")
        return True


async def webgen_job_finish_refund(job_id: str, err: str, user_id: int, cost: int,
                                   status: str = "error") -> bool:
    """Закрывает задачу генерации И возвращает за неё кредиты — в ОДНОЙ
    транзакции. True — возврат подтверждён (включая ранее выполненный).
    False — возврат не подтверждён; при сбое running подберёт фоновая задача.

    Раньше на обычной ошибке генерации это были два отдельных действия:
    сначала webgen_job_finish ставил refunded=1, и только потом начислялись
    кредиты. Падение между ними оставляло задачу помеченной «возвращено»
    БЕЗ возврата — а фоновая компенсация ищет только running/refunded=0,
    значит такую задачу не подбирал уже никто, и клиент терял кредиты
    молча. Повторный внешний аудит 30.09.2026, пункт №11.
    """
    _cost = int(cost or 0)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                _r = await conn.execute(
                    "UPDATE webgen_jobs SET status=$1, err=$2, refunded=1, "
                    "finished_at=NOW() WHERE job_id=$3 AND status='running'",
                    status, (err or "")[:500], job_id)
                if str(_r).split()[-1] == "0":
                    return bool(await conn.fetchval(
                        "SELECT refunded FROM webgen_jobs WHERE job_id=$1", job_id))
                if _cost > 0:
                    # Возврат не сгорает: это деньги клиента.
                    await add_credits_batch(int(user_id), _cost, source="refund",
                                            days_valid=0, conn=conn)
        return True
    except Exception as e:
        # БД недоступна — вернуть нечем и некуда. Кричим в лог: эта задача
        # останется running и её подберёт фоновая компенсация.
        logging.error(f"webgen_job_finish_refund {job_id}: {e}")
        return False


async def webgen_refund_one_lost(worker: str, older_than_min: int,
                                 kinds: tuple = (), other_workers_only: bool = True):
    """Забирает ОДНУ потерянную оплаченную генерацию и тут же возвращает за неё
    кредиты — в ОДНОЙ транзакции. Возвращает dict задачи либо None.

    Раньше это была пачка до 50 строк: один UPDATE помечал их все
    возвращёнными, а кредиты начислялись потом, по одной, в цикле Python.
    Падение процесса на третьей задаче оставляло остальные 47 помеченными
    «возвращено» — и из выборки они уже не выходили никогда, то есть
    клиенты не получали ничего. Повторный внешний аудит 29.09.2026, №11.

    kinds — ограничить виды генераций (у видео и анимации своё, длинное окно).
    """
    try:
        pool = await get_pool()
        _cond = ("AND COALESCE(worker,'') <> $1" if other_workers_only
                 else "AND COALESCE(worker,'') = $1")
        _kind_cond = "AND kind = ANY($3::text[])" if kinds else ""
        _args = [worker, str(int(older_than_min))]
        if kinds:
            _args.append(list(kinds))
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT job_id, user_id, kind, model_key, cost FROM webgen_jobs "
                    "WHERE status='running' AND refunded=0 "
                    f"  {_cond} "
                    f"  {_kind_cond} "
                    "  AND created_at < NOW() - ($2 || ' minutes')::INTERVAL "
                    "ORDER BY created_at ASC LIMIT 1 FOR UPDATE SKIP LOCKED",
                    *_args)
                if not row:
                    return None
                _upd = await conn.execute(
                    "UPDATE webgen_jobs SET status='lost', refunded=1, finished_at=NOW(), "
                    "err=COALESCE(NULLIF(err,''),'процесс остановлен во время генерации') "
                    "WHERE job_id=$1 AND status='running' AND refunded=0", row["job_id"])
                if str(_upd).split()[-1] != "1":
                    return None
                _cost = int(row["cost"] or 0)
                if _cost > 0:
                    # Возврат не сгорает: это деньги клиента.
                    await add_credits_batch(int(row["user_id"]), _cost,
                                            source="refund", days_valid=0, conn=conn)
                return dict(row)
    except Exception as e:
        logging.error(f"webgen_refund_one_lost: {e}")
        return None


async def mark_promo_used(code: str, user_id: int, conn) -> bool:
    """Отмечает промокод использованным. Возвращает True, если это ПЕРВОЕ
    использование этим клиентом (значит счётчик кода тоже надо увеличить —
    он увеличивается тут же).

    Раньше этот блок был написан руками в двух местах и ОТСУТСТВОВАЛ в
    оплате монетками: скидочный код с лимитом «1 раз» через монетки
    применялся сколько угодно, потому что в promo_uses ничего не попадало.
    Повторный внешний аудит 29.09.2026, пункт №13.
    conn обязателен: отметка должна лежать в той же транзакции, что и заказ.
    """
    _c = (code or "").strip().upper()
    if not _c:
        return False
    _ins = await conn.execute(
        "INSERT INTO promo_uses (code, user_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
        _c, int(user_id))
    if str(_ins).split()[-1] != "1":
        return False
    await conn.execute(
        "UPDATE promocodes SET used_count = used_count + 1 WHERE code=$1", _c)
    return True


async def admin_set_balance(user_id: int, target: int = None, deduct: int = None) -> dict:
    """Ручная правка баланса из админки — СРАЗУ и в users, и в партиях.

    Баланс живёт в двух местах: `users.credits` (быстрое число) и партии
    `credit_batches` (из них списывается по FIFO и из них же сгорают бонусы).
    Раньше «установить баланс» и «списать» меняли только `users.credits`.
    Партии оставались нетронутыми — и позже честно сгорали ещё раз:

      у клиента 100 промокредитов → владелец ставит баланс 0 → клиент
      покупает 100 бессрочных → промопартия истекает и expire_old_batches
      списывает ещё 100. Клиент теряет КУПЛЕННЫЕ кредиты.

    Теперь обе стороны приводятся к одному числу в одной транзакции:
    не хватает — добавляем бессрочную партию 'admin_manual', лишнее —
    гасим из партий тем же порядком, что и обычное списание (сначала те,
    что скоро сгорят). Заодно чинится и старый рассинхрон, если он уже
    накопился. Внешний аудит 29.09.2026, пункт №19.

    Возвращает {"before": …, "after": …, "batches_before": …, "added": …,
    "taken": …} — для понятного ответа в админке.
    """
    # deduct=N — «снять N от того, что есть ПРЯМО СЕЙЧАС». Цель считается
    # ВНУТРИ транзакции, под блокировкой строки клиента.
    # Раньше вызывающий считал её заранее: в кнопке админки исходный баланс
    # брался в момент открытия карточки, а команда уходила через минуту —
    # и покупка, сделанная клиентом в эту минуту, стиралась вместе с
    # партией кредитов. Повторный внешний аудит 29.09.2026, пункт №19.
    if target is None and deduct is None:
        return {"error": "no_target"}
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT credits FROM users WHERE user_id=$1 FOR UPDATE", user_id)
            if not row:
                return {"error": "no_user"}
            _before = int(row["credits"] or 0)
            if deduct is not None:
                target = max(0, _before - max(0, int(deduct)))
            target = max(0, int(target))
            # СНАЧАЛА разбираемся с уже истёкшими партиями, которые сгорание
            # ещё не успело обработать (оно ходит раз в час). Иначе получалась
            # ровно та же беда, ради которой всё это и делается: мы привели
            # баланс к числу, не видя истёкшую партию, а через сорок минут
            # сгорание вычло её остаток из users.credits — и клиент снова в
            # минусе относительно своих партий.
            #   • бонусные (promo/referral/free) — гасим прямо сейчас, они
            #     всё равно обречены;
            #   • купленные и начисленные вручную НЕ сгорают никогда: если у
            #     такой партии почему-то стоит срок, снимаем срок, а не
            #     деньги (так же, как это делает миграция при старте).
            _dead = int(await conn.fetchval(
                "SELECT COALESCE(SUM(credits_left),0) FROM credit_batches "
                "WHERE user_id = $1 AND credits_left > 0 "
                "  AND expires_at IS NOT NULL AND expires_at <= NOW() "
                "  AND COALESCE(source,'') NOT IN ('purchase','admin_manual')", user_id) or 0)
            await conn.execute(
                "UPDATE credit_batches SET credits_left = 0 "
                "WHERE user_id = $1 AND credits_left > 0 "
                "  AND expires_at IS NOT NULL AND expires_at <= NOW() "
                "  AND COALESCE(source,'') NOT IN ('purchase','admin_manual')", user_id)
            await conn.execute(
                "UPDATE credit_batches SET expires_at = NULL "
                "WHERE user_id = $1 AND credits_left > 0 "
                "  AND expires_at IS NOT NULL AND expires_at <= NOW() "
                "  AND COALESCE(source,'') IN ('purchase','admin_manual')", user_id)
            batches = await conn.fetch(
                """SELECT id, credits_left FROM credit_batches
                   WHERE user_id = $1 AND credits_left > 0
                     AND (expires_at IS NULL OR expires_at > NOW())
                   ORDER BY expires_at ASC NULLS LAST, id ASC
                   FOR UPDATE""", user_id)
            _bsum = sum(int(b["credits_left"]) for b in batches)
            _added = _taken = 0
            if target > _bsum:
                _added = target - _bsum
                await conn.execute(
                    "INSERT INTO credit_batches (user_id, credits_init, credits_left, source) "
                    "VALUES ($1, $2, $2, 'admin_manual')", user_id, _added)
            elif target < _bsum:
                _need = _bsum - target
                for b in batches:
                    if _need <= 0:
                        break
                    _take = min(_need, int(b["credits_left"]))
                    await conn.execute(
                        "UPDATE credit_batches SET credits_left = credits_left - $1 WHERE id=$2",
                        _take, b["id"])
                    _need -= _take
                    _taken += _take
            await conn.execute(
                "UPDATE users SET credits = $1 WHERE user_id = $2", target, user_id)
    await log_event(user_id, "admin_balance_sync",
                    f"before={_before} batches={_bsum} target={target} "
                    f"added={_added} taken={_taken} dead_burned={_dead}")
    return {"before": _before, "after": target, "batches_before": _bsum,
            "added": _added, "taken": _taken, "dead_burned": _dead}


async def admin_deduct_balance(user_id: int, amount: int) -> dict:
    """Ручное списание из админки.

    Раньше баланс читался тут, отдельным запросом и без блокировки, а цель
    считалась по нему — покупка, прошедшая между чтением и записью, исчезала.
    Теперь считает сама admin_set_balance, уже под блокировкой клиента.
    """
    return await admin_set_balance(user_id, deduct=max(0, int(amount)))


async def add_credits(user_id: int, amount: int, source: str = "refund"):
    """Начисление/возврат кредитов.

    ВАЖНО: положительное начисление теперь создаёт ПАРТИЮ (credit_batches), как и
    покупка. Раньше возвраты меняли только users.credits, и учёт разъезжался:
    сумма партий становилась меньше баланса, возвращённые кредиты не попадали ни
    в предупреждения о сгорании, ни в отчёты, а аудит балансов показывал ложные
    «лишние» кредиты. Возврат не сгорает (days_valid=0) — это деньги клиента.
    """
    if amount and int(amount) > 0:
        await add_credits_batch(user_id, int(amount), source=source, days_valid=0)
        await log_event(user_id, "refund_or_add", f"amount={amount}")
        return
    # Отрицательная сумма (ручное списание). Раньше менялся только
    # users.credits, а партии оставались с прежним остатком и позже сгорали
    # ещё раз. Идём через согласованную правку. Аудит 29.09.2026, №19.
    if amount and int(amount) < 0:
        await admin_deduct_balance(user_id, abs(int(amount)))
    await log_event(user_id, "refund_or_add", f"amount={amount}")

async def block_user(user_id: int):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_blocked=1 WHERE user_id=$1", user_id)

async def unblock_user(user_id: int):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("UPDATE users SET is_blocked=0 WHERE user_id=$1", user_id)

async def is_blocked(user_id: int, conn=None) -> bool:
    """conn — проверить на коннекции вызывающего, если та уже открыта.

    Без этого log_premium_ref звал is_blocked изнутри своей транзакции, и
    функция уходила в пул за второй коннекцией — та же ловушка, что с
    log_event (см. её комментарий)."""
    _q = "SELECT is_blocked FROM users WHERE user_id=$1"
    if conn is not None:
        row = await conn.fetchrow(_q, user_id)
        return bool(row and row["is_blocked"])
    pool = await get_pool()
    async with pool.acquire() as _c_ib:
        row = await _c_ib.fetchrow(_q, user_id)
        return bool(row and row["is_blocked"])

async def log_gen(user_id: int, gen_type: str, model: str, credits: int):
    """Записывает генерацию и отдаёт её номер (он же в подписи у клиента)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "INSERT INTO generations (user_id, type, model, credits) VALUES ($1,$2,$3,$4) RETURNING id",
            user_id, gen_type, model, credits
        )

# ══════════════════════════════════════════════════════════
#  FREEKASSA - ГЕНЕРАЦИЯ ССЫЛОК И ВЕБХУК
# ══════════════════════════════════════════════════════════

async def fk_save_order(order_id: str, user_id: int, credits: int, amount: int,
                         pack: str, payment_method: str = "sbp", promo_code: str | None = None):
    """Сохраняем заказ в БД (защита от потери при перезапуске)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO fk_orders (order_id, user_id, credits, amount_rub, pack, payment_method, promo_code)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (order_id) DO NOTHING
        """, order_id, user_id, credits, amount, pack, payment_method, promo_code)


async def fk_get_order(order_id: str, *, uid=None) -> dict | None:
    """Получаем заказ из БД."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM fk_orders WHERE order_id=$1 AND ($2::bigint IS NULL OR user_id=$2)", order_id, uid
        )
        return dict(row) if row else None


async def mark_stars_delivered(charge_id: str, conn=None) -> None:
    """Отмечает, что по платежу Stars выдача реально состоялась.

    conn — отметить в транзакции вызывающего. Для ПАКЕТА КРЕДИТОВ «выдача»
    и есть начисление, поэтому отметка обязана коммититься вместе с ним.
    Раньше она ставилась после commit: рестарт между этими действиями
    оставлял delivered_at пустым, и моя же тревога просила владельца выдать
    вручную уже начисленное — то есть подталкивала к двойному начислению.
    Повторный внешний аудит 30.09.2026, пункт №14.

    В ветке с conn ошибку НЕ глушим: пусть падает вся транзакция. Тогда
    платёж не будет захвачен, кредиты не начислены, а владелец получит
    точное «оплата получена, кредиты НЕ начислены». Это честнее, чем
    начислить и промолчать об отметке."""
    _cid = (charge_id or "").strip()
    if not _cid:
        return
    _sql = ("UPDATE stars_payments SET delivered_at=NOW() "
            "WHERE charge_id=$1 AND delivered_at IS NULL")
    if conn is not None:
        await conn.execute(_sql, _cid)
        return
    try:
        pool = await get_pool()
        async with pool.acquire() as _c_sd:
            await _c_sd.execute(_sql, _cid)
    except Exception as e:
        logging.warning(f"stars delivered {_cid}: {e}")


async def stars_undelivered(minutes: int = 5, limit: int = 20) -> list:
    """Платежи Stars, по которым выдачи не было. Для тревоги владельцу."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT charge_id, user_id, payload, amount FROM stars_payments "
                "WHERE delivered_at IS NULL "
                "  AND created_at < NOW() - ($1 || ' minutes')::INTERVAL "
                "  AND created_at > NOW() - INTERVAL '7 days' "
                # Уже разобранные отсекаем ЗДЕСЬ, до LIMIT: иначе двадцать
                # старых уведомлений навсегда закрывали очередь для новых.
                "  AND NOT EXISTS (SELECT 1 FROM settings s "
                "                   WHERE s.key = 'starsnf:' || charge_id "
                "                     AND s.value = '1') "
                "ORDER BY created_at ASC LIMIT $2",
                str(int(minutes)), int(limit))
            return [dict(r) for r in rows]
    except Exception as e:
        logging.error(f"stars_undelivered: {e}")
        return []


async def claim_stars_payment(charge_id: str, user_id: int,
                              payload: str = "", amount: int = 0, conn=None) -> bool:
    """Атомарно «занимает» платёж Stars. True — этот платёж ещё не обработан.

    У Stars нет своего заказа в fk_orders и нет статуса, поэтому защиты от
    повторной обработки не было вообще: каждое повторное сообщение
    successful_payment начисляло кредиты заново. Нашёл внешний аудит
    29.09.2026. Telegram даёт уникальный telegram_payment_charge_id — по нему
    и различаем платежи.

    Пустой charge_id (теоретически) не должен блокировать выдачу оплаченного
    товара, поэтому в этом случае пропускаем — но пишем в лог.
    """
    _cid = (charge_id or "").strip()
    if not _cid:
        logging.warning("stars: пустой charge_id — пропускаю защиту от повтора")
        return True
    _q_st = ("INSERT INTO stars_payments (charge_id, user_id, payload, amount) "
             "VALUES ($1,$2,$3,$4) ON CONFLICT (charge_id) DO NOTHING")
    _args = (_cid, int(user_id), str(payload or "")[:200], int(amount or 0))
    # conn — захват и выдача в ОДНОЙ транзакции вызывающего: иначе захват
    # коммитится, процесс падает, и клиент остаётся без кредитов навсегда,
    # потому что повтор отбивается по charge_id.
    if conn is not None:
        return str(await conn.execute(_q_st, *_args)).split()[-1] == "1"
    pool = await get_pool()
    async with pool.acquire() as conn2:
        r = await conn2.execute(_q_st, *_args)
    return str(r).split()[-1] == "1"


async def fk_mark_paid(order_id: str, conn=None) -> bool:
    """Атомарно помечает заказ как оплаченный.

    Returns:
        True — статус изменён с 'pending' на 'paid' (это первое зачисление);
        False — заказ не в состоянии «ждёт оплаты» (уже оплачен, отменён,
        возвращён или его нет).

    ТОЛЬКО из 'pending'. Раньше условие было «любой статус, кроме paid», и
    отменённый заказ снова становился оплачиваемым: владелец отменял заказ
    (status='cancelled'), приходил повтор вебхука — и выдача шла второй раз,
    без новых денег от клиента. Нашёл внешний аудит 29.09.2026. Статусы у
    fk_orders: pending, paid, cancelled, refunded — платить можно только по
    первому.

    conn — выполнить в УЖЕ ОТКРЫТОЙ транзакции вызывающего, чтобы отметка об
    оплате и выдача кредитов были неразделимы: иначе рестарт между ними
    оставляет клиента без денег и без товара, а заказ — «оплаченным», то
    есть невосстановимым ни вебхуком, ни фоновой сверкой.
    """
    _q_mp = ("UPDATE fk_orders SET status='paid', paid_at=NOW() "
             "WHERE order_id=$1 AND COALESCE(status,'pending') = 'pending'")

    def _ok(_res):
        # asyncpg возвращает строку вида "UPDATE 1" или "UPDATE 0"
        try:
            return int(str(_res).split()[-1]) > 0
        except (ValueError, AttributeError, IndexError):
            return False

    if conn is not None:
        return _ok(await conn.execute(_q_mp, order_id))
    pool = await get_pool()
    async with pool.acquire() as conn:
        return _ok(await conn.execute(_q_mp, order_id))


# ══════════════════════════════════════════════════════════
#  ОБРАБОТКА ОШИБОК
# ══════════════════════════════════════════════════════════

# ─── Альтернативы при перегрузке моделей ──────────────────
# Если модель перегружена (503), предлагаем клиенту альтернативу с похожим качеством

async def get_next_claude_code(plan: str = "pro", provider: str = "bpa"):
    """Резервирует и возвращает следующий свободный код нужного плана
    ИЗ ПУЛА КОНКРЕТНОГО ПРОВАЙДЕРА (у каждого сайта свои коды)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Три очереди: подтверждённые сверкой → непроверенные → помеченные
        # подозрительными. Помеченные выдаются ПОСЛЕДНИМИ, но не блокируются:
        # сверка могла ошибиться, а без кода клиент останется ни с чем.
        for _status_cond in ("COALESCE(check_status,'unchecked') = 'ok'",
                             "COALESCE(check_status,'unchecked') = 'unchecked'",
                             "COALESCE(check_status,'unchecked') NOT IN ('used','invalid')"):
            row = await conn.fetchrow(
                f"""UPDATE claude_codes SET is_used=TRUE
                    WHERE id=(SELECT id FROM claude_codes
                              WHERE plan=$1 AND provider=$2 AND is_used=FALSE
                                AND {_status_cond}
                              ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
                    RETURNING code""",
                plan, provider
            )
            if row:
                return row["code"]
    return None


async def count_claude_free_by_provider() -> dict:
    """Свободные (неиспользованные) коды Claude по провайдерам: {provider: count}."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT provider, COUNT(*) AS free FROM claude_codes "
            "WHERE is_used=FALSE GROUP BY provider"
        )
    return {r["provider"]: int(r["free"]) for r in rows}


async def count_claude_free_by_provider_plan(plan: str) -> dict:
    """Свободные коды Claude ПО ТАРИФУ, разбитые по провайдерам: {provider: count}.
    Используется для выбора сайта с наибольшим стоком именно этого тарифа."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT provider, COUNT(*) AS free FROM claude_codes "
            "WHERE is_used=FALSE AND plan=$1 GROUP BY provider",
            plan
        )
    return {r["provider"]: int(r["free"]) for r in rows}


async def release_claude_code(code: str):
    """Возвращает код в пул при неудачной активации.

    Код, записанный как АКТИВИРОВАННЫЙ (used_by проставлен), сюда больше не
    возвращается ни при каком раскладе: такой код потрачен, и отдать его
    следующему покупателю — прямая потеря денег. Раньше условия не было, и
    любой путь, позвавший release по коду, мог вернуть в пул выданную подписку.
    Решение по таким кодам — только за Александром (админка «В пул»).
    06.10.2026
    """
    # Код, про который САЙТ сказал «уже использован» / «не найден» / «отказ
    # после отправки» (check_status used/invalid, ставит цепочка активации),
    # тоже не возвращаем: раньше такие коды через полчаса уходили следующему
    # клиенту, и тот снова упирался в «код использован». Решение по ним —
    # только за Александром (админка «Ждущие коды» → «В пул»). 08.10.2026
    pool = await get_pool()
    async with pool.acquire() as conn:
        _r = await conn.execute(
            "UPDATE claude_codes SET is_used=FALSE, used_by=NULL, "
            "used_at=NULL, order_id=NULL, org_id=NULL "
            "WHERE UPPER(code)=UPPER($1) AND used_by IS NULL "
            "  AND COALESCE(check_status,'unchecked') NOT IN ('used','invalid')",
            code
        )
        if str(_r).split()[-1] == "0":
            _row = await conn.fetchrow(
                "SELECT used_by, check_status FROM claude_codes WHERE UPPER(code)=UPPER($1)", code)
            if _row and _row["used_by"]:
                logging.error(f"release_claude_code: {code} записан как активированный "
                              f"(used_by={_row['used_by']}) — в пул НЕ возвращаю")
            elif _row and (_row["check_status"] or "") in ("used", "invalid"):
                logging.warning(f"release_claude_code: {code} помечен сайтом "
                                f"({_row['check_status']}) — в пул НЕ возвращаю")


async def flag_claude_code(code: str, status: str, reason: str) -> None:
    """Помечает код Claude по ответу сайта: status 'used' | 'invalid'.

    Код остаётся зарезервированным (is_used=TRUE, used_by=NULL) и в пул сам не
    вернётся: ни release_claude_code, ни фоновая чистка такие коды не трогают.
    Он виден в админке в «Ждущих кодах» с причиной — решает Александр.
    Записанный как активированный код (used_by) не трогаем. 08.10.2026
    """
    if status not in ("used", "invalid"):
        status = "used"
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE claude_codes SET check_status=$2, last_checked_at=NOW(), "
            "flagged_reason=$3 WHERE UPPER(code)=UPPER($1) AND used_by IS NULL",
            code, status, (reason or "")[:300])


async def mark_claude_code_used(code: str, user_id: int, order_id: str, org_id: str = ""):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            # is_used=TRUE обязательно: активированный код, оставшийся «свободным»
            # (например, его успели вернуть в пул, пока сайт дозревал), иначе
            # выдался бы следующему клиенту. 08.10.2026
            "UPDATE claude_codes "
            # Регистр кода не важен: метка неясного исхода хранит код ЗАГЛАВНЫМИ,
            # а в пуле он мог быть записан строчными — запись молча не находила
            # строку, и активированный код позже уходил в пул. 08.10.2026
            "SET is_used=TRUE, used_by=$1, order_id=$2, org_id=$3, used_at=NOW() "
            "WHERE UPPER(code)=UPPER($4)",
            user_id, order_id, org_id, code
        )


async def save_claude_pending_activation(
    user_id: int, code: str, order_id: str, plan: str, plan_name: str,
    provider: str = "bpa"
):
    _h = await activation_hours("claude")
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO claude_pending_activations
               (user_id, code, order_id, plan, plan_name, provider, expires_at)
               VALUES ($1,$2,$3,$4,$5,$6, NOW()+make_interval(hours => $7))
               ON CONFLICT (user_id) DO UPDATE
               SET code=$2, order_id=$3, plan=$4, plan_name=$5, provider=$6,
                   org_id='', bpa_order_id=NULL,
                   created_at=NOW(), expires_at=NOW()+make_interval(hours => $7)""",
            user_id, code, order_id, plan, plan_name, provider, _h
        )


async def get_claude_pending_activation(user_id: int):
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM claude_pending_activations "
            "WHERE user_id=$1 AND expires_at > NOW()",
            user_id
        )
    return dict(row) if row else None


async def get_claude_pending_activation_by_code(code: str):
    """Фолбэк-идентификация по коду активации (когда initData не прошёл)."""
    if not code:
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM claude_pending_activations WHERE code=$1 AND expires_at > NOW() "
            "ORDER BY created_at DESC LIMIT 1", code)
    return dict(row) if row else None


async def delete_claude_pending_activation(user_id: int, order_id: str = None):
    """Удаляет резерв клиента. order_id — удалить ТОЛЬКО резерв этого заказа.

    Без order_id старая задача (по первому заказу) сносила резерв, который к
    тому моменту принадлежал уже ВТОРОМУ заказу клиента: второй заказ
    оставался без кода. Для ChatGPT это закрыли в первый проход, Claude и
    Perplexity под ту же правку не подвели.
    Повторный внешний аудит 29.09.2026, пункт №12.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        if order_id:
            await conn.execute(
                "DELETE FROM claude_pending_activations WHERE user_id=$1 AND order_id=$2",
                user_id, order_id)
        else:
            await conn.execute(
                "DELETE FROM claude_pending_activations WHERE user_id=$1", user_id
            )


async def count_claude_codes_by_plan() -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT plan,
                      COUNT(*) FILTER(WHERE NOT is_used)                      AS free,
                      COUNT(*) FILTER(WHERE is_used AND used_by IS NOT NULL)  AS activated,
                      COUNT(*) FILTER(WHERE is_used AND used_by IS NULL)      AS reserved
               FROM claude_codes GROUP BY plan ORDER BY plan"""
        )
        total_act = await conn.fetchval(
            "SELECT COUNT(*) FROM claude_codes WHERE is_used=TRUE AND used_by IS NOT NULL"
        ) or 0
        last_used = await conn.fetchrow(
            """SELECT code, plan, used_at, used_by
               FROM claude_codes WHERE is_used=TRUE AND used_by IS NOT NULL
               ORDER BY used_at DESC LIMIT 1"""
        )
    return {
        "by_plan": {r["plan"]: {"free": r["free"], "activated": r["activated"], "reserved": r["reserved"]} for r in rows},
        "total_activations": total_act,
        "last_used": dict(last_used) if last_used else None,
    }


# ─── Отправить WebApp клиенту ─────────────────────────────────────────────────

# fk_save_order — определён ВЫШЕ (с payment_method/promo_code). Дубликат удалён:
# раньше эта вторая версия перекрывала первую и не принимала payment_method/promo_code,
# из-за чего pay_fk падал с TypeError и заказ не сохранялся в БД (оплата «терялась").




# ── Премиум-рефералка ─────────────────────────────────────────────────────────

async def set_ref_premium(user_id: int, enabled: bool, pct: float | None = None):
    """Включает/выключает премиум-рефералку у пользователя и (опц.) индивид. %."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET ref_premium=$1, ref_premium_pct=$2 WHERE user_id=$3",
            enabled, pct, user_id
        )


# ══════════════════════════════════════════════════════════════════════════
#  ПАРТНЁРСКАЯ ПРОГРАММА (B2B)
# ══════════════════════════════════════════════════════════════════════════

def partner_prices(base: float, discount_pct: float, markup_pct: float,
                   promo_pct: float = 0.0) -> tuple[int, int, int]:
    """По розничной цене считает (полная_цена, цена_со_скидкой, наша_доля).

    discount_pct — насколько дешевле розницы мы отдаём товар партнёру (наша доля);
    markup_pct   — наценка к рознице: из неё складывается ПОЛНАЯ цена его клиента;
    promo_pct    — скидка, которую партнёр даёт своим клиентам (0 = скидки нет).

    Полная цена показывается зачёркнутой, платит клиент цену со скидкой.
    Скидку даёт партнёр — значит она урезает ЕГО долю, а наша остаётся прежней.

    Пример: розница 1990, уступка 5%, наценка 50%, скидка 20% →
            полная 2985, к оплате 2388, нам 1891, партнёру 497.
    """
    try:
        _b = float(base or 0)
    except Exception:
        _b = 0.0
    if _b <= 0:
        return 0, 0, 0
    _d = max(0.0, min(100.0, float(discount_pct or 0)))
    _m = max(0.0, float(markup_pct or 0))
    _p = max(0.0, min(95.0, float(promo_pct or 0)))
    full = max(1, int(round(_b * (100.0 + _m) / 100.0)))
    pay = max(1, int(round(full * (100.0 - _p) / 100.0)))
    owner = int(round(_b * (100.0 - _d) / 100.0))
    # Наша доля не может превышать то, что клиент реально заплатил
    owner = max(1, min(owner, pay))
    return full, pay, owner


def partner_promo_max(discount_pct: float, markup_pct: float) -> int:
    """Максимальная скидка партнёра, при которой цена не падает ниже НАШЕЙ доли.

    Наценка 50% и уступка 5% → полная 150%, наша доля 95% от розницы,
    значит скидывать можно не больше 36%. Иначе партнёр своей акцией
    продавал бы товар дешевле, чем мы согласились его отдать.
    """
    _d = max(0.0, min(100.0, float(discount_pct or 0)))
    _m = max(0.0, float(markup_pct or 0))
    _full = 100.0 + _m
    _owner = 100.0 - _d
    if _full <= 0:
        return 0
    return max(0, int((1.0 - _owner / _full) * 100))


def partner_promo_active(mode: str, days: int, joined_at, orders_done: int) -> tuple[bool, int]:
    """Действует ли сейчас скидка партнёра для этого клиента.

    Возвращает (действует, осталось_дней). Скидка ВСЕГДА условная — иначе полную
    цену не платит никто и зачёркнутая цифра превращается в фикцию.
    """
    _mode = (mode or "off").strip().lower()
    if _mode == "first":
        return (int(orders_done or 0) == 0), 0
    if _mode == "days":
        if not joined_at:
            return False, 0
        try:
            import datetime as _dt
            _now = _dt.datetime.now(joined_at.tzinfo) if joined_at.tzinfo else _dt.datetime.now()
            _left = int(days or 0) - (_now - joined_at).days
            return (_left > 0), max(0, _left)
        except Exception:
            return False, 0
    return False, 0


async def partner_promo_ctx(client_id: int, partner_id: int) -> dict:
    """Данные для проверки скидки: когда клиент пришёл и сколько покупок сделал."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT c.created_at,
                      (SELECT COUNT(*) FROM partner_earnings e
                        WHERE e.partner_id = $2 AND e.client_id = $1) AS orders
               FROM users c WHERE c.user_id = $1""",
            client_id, partner_id)
    if not row:
        return {"joined": None, "orders": 0}
    return {"joined": row["created_at"], "orders": int(row["orders"] or 0)}


async def get_partner_of(user_id: int) -> dict | None:
    """Партнёр, за которым закреплён клиент, вместе с его общими процентами.
    None — клиент обычный (партнёрских цен не видит)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT p.user_id AS partner_id, p.partner_discount_pct, p.partner_markup_pct,
                      p.partner_promo_pct, p.partner_promo_mode, p.partner_promo_days
               FROM users c JOIN users p ON p.user_id = c.partner_id
               WHERE c.user_id = $1 AND COALESCE(p.partner, FALSE) = TRUE""",
            user_id
        )
    return dict(row) if row else None


async def get_partner_rate(partner_id: int, svc_key: str) -> tuple[float, float] | None:
    """Индивидуальные проценты партнёра по конкретному сервису (или None)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT discount_pct, markup_pct FROM partner_rates "
            "WHERE partner_id=$1 AND svc_key=$2", partner_id, svc_key
        )
    if not row:
        return None
    return (float(row["discount_pct"] or 0), float(row["markup_pct"] or 0))


async def set_partner_rate(partner_id: int, svc_key: str,
                           discount_pct: float | None, markup_pct: float | None):
    """Ставки по сервису. Обе None — строка удаляется (вернутся общие проценты)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        if discount_pct is None and markup_pct is None:
            await conn.execute(
                "DELETE FROM partner_rates WHERE partner_id=$1 AND svc_key=$2",
                partner_id, svc_key)
            return
        await conn.execute(
            "INSERT INTO partner_rates (partner_id, svc_key, discount_pct, markup_pct) "
            "VALUES ($1,$2,$3,$4) ON CONFLICT (partner_id, svc_key) DO UPDATE "
            "SET discount_pct=$3, markup_pct=$4, updated_at=NOW()",
            partner_id, svc_key, discount_pct, markup_pct)


async def list_partner_rates(partner_id: int) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT svc_key, discount_pct, markup_pct FROM partner_rates "
            "WHERE partner_id=$1 ORDER BY svc_key", partner_id)
    return [dict(r) for r in rows]


async def set_partner(user_id: int, enabled: bool,
                      discount_pct: float = 0, markup_pct: float = 0):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET partner=$2, partner_discount_pct=$3, partner_markup_pct=$4 "
            "WHERE user_id=$1", user_id, bool(enabled), float(discount_pct), float(markup_pct))


def partner_markup_for_target(target_pct: float, promo_pct: float) -> float:
    """Наценка, при которой клиент в итоге платит ровно +target_pct% к рознице.

    Наценка и скидка перемножаются: итог = (1+нац)·(1−скидка) − 1.
    Отсюда нац = (1+итог)/(1−скидка) − 1. Целых процентов не хватает
    (35% даёт +14.7%, а не +15%), поэтому держим два знака после запятой.
    """
    _t = float(target_pct or 0) / 100.0
    _p = float(promo_pct or 0) / 100.0
    if _p >= 1.0:
        return 0.0
    return round(((1.0 + _t) / (1.0 - _p) - 1.0) * 100.0, 2)


async def set_partner_promo(user_id: int, pct: float, mode: str, days: int):
    """Скидка партнёра своим клиентам: процент, условие и срок."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE users SET partner_promo_pct=$2, partner_promo_mode=$3, "
            "partner_promo_days=$4 WHERE user_id=$1",
            user_id, float(pct or 0), (mode or "off"), int(days or 0))


async def list_partners() -> list[dict]:
    """Партнёры с числом приведённых клиентов и заработком."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT u.user_id, u.username, u.full_name,
                      u.partner_discount_pct, u.partner_markup_pct,
                      u.partner_promo_pct, u.partner_promo_mode, u.partner_promo_days,
                      (SELECT COUNT(*) FROM users c WHERE c.partner_id = u.user_id) AS clients,
                      (SELECT COALESCE(SUM(partner_sum),0) FROM partner_earnings e
                        WHERE e.partner_id = u.user_id) AS earned,
                      (SELECT COALESCE(SUM(amount),0) FROM partner_payouts p
                        WHERE p.partner_id = u.user_id) AS paid
               FROM users u WHERE COALESCE(u.partner, FALSE) = TRUE
               ORDER BY earned DESC"""
        )
    return [dict(r) for r in rows]


async def attach_partner_client(client_id: int, partner_id: int) -> bool:
    """Закрепляет НОВОГО клиента за партнёром. True — закрепили.

    Закрепляем только тех, кто ещё ни за кем не числится: по договорённости
    партнёрскими становятся лишь новые клиенты, старые остаются с обычными
    ценами, даже если кликнут партнёрскую ссылку.
    """
    if not client_id or not partner_id or client_id == partner_id:
        return False
    pool = await get_pool()
    async with pool.acquire() as conn:
        r = await conn.execute(
            "UPDATE users SET partner_id=$2 WHERE user_id=$1 AND partner_id IS NULL AND referred_by IS NULL",
            client_id, partner_id)
    try:
        return str(r).split()[-1] == "1"
    except Exception:
        return False


async def log_partner_earning(partner_id: int, client_id: int, order_id: str,
                              svc_key: str, plan_idx: int, base_price: float,
                              client_price: float, paid_amount: float,
                              partner_sum: float, owner_sum: float) -> bool:
    """Пишет начисление партнёру. False — по этому заказу уже писали."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            r = await conn.execute(
                "INSERT INTO partner_earnings (partner_id, client_id, order_id, svc_key, "
                "plan_idx, base_price, client_price, paid_amount, partner_sum, owner_sum) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT (order_id) DO NOTHING",
                partner_id, client_id, order_id, svc_key, int(plan_idx or 0),
                float(base_price), float(client_price), float(paid_amount),
                float(partner_sum), float(owner_sum))
        except Exception as e:
            logging.error(f"log_partner_earning {order_id}: {e}")
            return False
    try:
        return str(r).split()[-1] == "1"
    except Exception:
        return True


async def partner_stats(partner_id: int) -> dict:
    """Полная сводка по партнёру: клиенты, заказы, деньги, конверсия."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT
                 (SELECT COUNT(*) FROM users c WHERE c.partner_id=$1) AS clients,
                 (SELECT COUNT(DISTINCT client_id) FROM partner_earnings e
                   WHERE e.partner_id=$1) AS clients_paying,
                 (SELECT COUNT(*) FROM partner_earnings e WHERE e.partner_id=$1) AS orders,
                 (SELECT COUNT(*) FROM partner_earnings e
                   WHERE e.partner_id=$1 AND e.created_at >= date_trunc('month', NOW())
                 ) AS orders_month,
                 (SELECT COALESCE(SUM(partner_sum),0) FROM partner_earnings e
                   WHERE e.partner_id=$1) AS earned,
                 (SELECT COALESCE(SUM(partner_sum),0) FROM partner_earnings e
                   WHERE e.partner_id=$1 AND e.created_at >= date_trunc('month', NOW())
                 ) AS earned_month,
                 (SELECT COALESCE(SUM(paid_amount),0) FROM partner_earnings e
                   WHERE e.partner_id=$1) AS turnover,
                 (SELECT COALESCE(SUM(paid_amount),0) FROM partner_earnings e
                   WHERE e.partner_id=$1 AND e.created_at >= date_trunc('month', NOW())
                 ) AS turnover_month,
                 (SELECT COALESCE(SUM(owner_sum),0) FROM partner_earnings e
                   WHERE e.partner_id=$1) AS owner_sum,
                 (SELECT MIN(created_at) FROM partner_earnings e WHERE e.partner_id=$1) AS first_order,
                 (SELECT MAX(created_at) FROM partner_earnings e WHERE e.partner_id=$1) AS last_order,
                 (SELECT COALESCE(SUM(amount),0) FROM partner_payouts p
                   WHERE p.partner_id=$1) AS paid""",
            partner_id)
    d = dict(row) if row else {}
    d["balance"] = float(d.get("earned") or 0) - float(d.get("paid") or 0)
    _o = int(d.get("orders") or 0)
    d["avg_check"] = round(float(d.get("turnover") or 0) / _o, 2) if _o else 0.0
    _c = int(d.get("clients") or 0)
    d["conversion"] = round(int(d.get("clients_paying") or 0) / _c * 100, 1) if _c else 0.0
    return d


async def partner_payouts_list(partner_id: int, limit: int = 20) -> list[dict]:
    """История выплат партнёру."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT amount, note, created_at FROM partner_payouts "
            "WHERE partner_id=$1 ORDER BY created_at DESC LIMIT $2",
            partner_id, int(limit))
    return [dict(r) for r in rows]


async def partners_overview() -> dict:
    """Сводка по ВСЕЙ партнёрской программе — для главного экрана раздела."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT
                 (SELECT COUNT(*) FROM users WHERE COALESCE(partner,FALSE)=TRUE) AS partners,
                 (SELECT COUNT(*) FROM users WHERE partner_id IS NOT NULL) AS clients,
                 (SELECT COUNT(*) FROM partner_earnings) AS orders,
                 (SELECT COALESCE(SUM(paid_amount),0) FROM partner_earnings) AS turnover,
                 (SELECT COALESCE(SUM(partner_sum),0) FROM partner_earnings) AS partners_sum,
                 (SELECT COALESCE(SUM(owner_sum),0) FROM partner_earnings) AS owner_sum,
                 (SELECT COALESCE(SUM(paid_amount),0) FROM partner_earnings
                   WHERE created_at >= date_trunc('month', NOW())) AS turnover_month,
                 (SELECT COALESCE(SUM(partner_sum),0) FROM partner_earnings
                   WHERE created_at >= date_trunc('month', NOW())) AS partners_month,
                 (SELECT COALESCE(SUM(amount),0) FROM partner_payouts) AS payouts""")
    return dict(row) if row else {}


async def partner_all_orders(partner_id: int, limit: int = 50, offset: int = 0) -> list[dict]:
    """Все заказы партнёра постранично."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT e.order_id, e.client_id, e.svc_key, e.plan_idx, e.base_price,
                      e.client_price, e.paid_amount, e.partner_sum, e.owner_sum,
                      e.created_at, u.username
               FROM partner_earnings e LEFT JOIN users u ON u.user_id = e.client_id
               WHERE e.partner_id=$1 ORDER BY e.created_at DESC LIMIT $2 OFFSET $3""",
            partner_id, int(limit), int(offset))
    return [dict(r) for r in rows]


async def partner_clients(partner_id: int, limit: int = 200) -> list[dict]:
    """Клиенты партнёра: ник, дата прихода, число покупок и суммы.

    Дату берём из users.created_at — клиент закрепляется за партнёром в момент
    первого /start по его ссылке, так что это и есть дата прихода.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT c.user_id, c.username, c.full_name, c.created_at,
                      COALESCE(e.cnt, 0)      AS orders,
                      COALESCE(e.paid, 0)     AS paid,
                      COALESCE(e.psum, 0)     AS partner_sum,
                      e.last_at
               FROM users c
               LEFT JOIN (
                   SELECT client_id,
                          COUNT(*)            AS cnt,
                          SUM(paid_amount)    AS paid,
                          SUM(partner_sum)    AS psum,
                          MAX(created_at)     AS last_at
                   FROM partner_earnings WHERE partner_id = $1 GROUP BY client_id
               ) e ON e.client_id = c.user_id
               WHERE c.partner_id = $1
               ORDER BY COALESCE(e.paid, 0) DESC, c.created_at DESC
               LIMIT $2""",
            partner_id, int(limit))
    return [dict(r) for r in rows]


async def partner_client_orders(partner_id: int, client_id: int, limit: int = 20) -> list[dict]:
    """Покупки конкретного клиента партнёра."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT order_id, svc_key, plan_idx, paid_amount, partner_sum, created_at "
            "FROM partner_earnings WHERE partner_id=$1 AND client_id=$2 "
            "ORDER BY created_at DESC LIMIT $3",
            partner_id, client_id, int(limit))
    return [dict(r) for r in rows]


async def get_partner_for_client(client_id: int) -> dict | None:
    """Партнёр, приведший клиента — для пометки в сообщениях о заказе.
    Возвращает {partner_id, username, full_name} либо None."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT p.user_id AS partner_id, p.username, p.full_name
               FROM users c JOIN users p ON p.user_id = c.partner_id
               WHERE c.user_id = $1 AND COALESCE(p.partner, FALSE) = TRUE""",
            client_id)
    return dict(row) if row else None


async def partner_recent_orders(partner_id: int, limit: int = 10) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT order_id, svc_key, paid_amount, partner_sum, created_at "
            "FROM partner_earnings WHERE partner_id=$1 ORDER BY created_at DESC LIMIT $2",
            partner_id, int(limit))
    return [dict(r) for r in rows]


async def add_partner_payout(partner_id: int, amount: float, note: str = "") -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO partner_payouts (partner_id, amount, note) VALUES ($1,$2,$3)",
            partner_id, float(amount), note or "")


async def get_ref_premium(user_id: int) -> dict | None:
    """Возвращает {ref_premium, ref_premium_pct} или None."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT ref_premium, ref_premium_pct FROM users WHERE user_id=$1", user_id
        )
    return dict(row) if row else None


async def list_ref_premium() -> list[dict]:
    """Список премиум-партнёров с их индивид. % и числом рефералов."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT u.user_id, u.username, u.ref_premium_pct,
                      (SELECT COUNT(*) FROM users r WHERE r.referred_by=u.user_id) AS refs
               FROM users u WHERE u.ref_premium=TRUE ORDER BY u.user_id"""
        )
    return [dict(r) for r in rows]


async def premium_ref_earned_this_month(referrer_id: int) -> float:
    """Сумма начисленных премиум-монеток за текущий календарный месяц."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        v = await conn.fetchval(
            """SELECT COALESCE(SUM(coins),0) FROM ref_premium_log
               WHERE referrer_id=$1 AND created_at >= date_trunc('month', NOW())""",
            referrer_id
        )
    return float(v or 0)


async def log_premium_ref(referrer_id: int, referee_id: int, order_id: str,
                          amount_rub: float, coins: float, cap: float = 0.0) -> float:
    """Пишет начисление в лог и возвращает СУММУ, которую реально можно начислить.

    0.0 означает «не начислять» (уже было по этому order_id, либо месячный лимит
    исчерпан). Лимит проверяется ВНУТРИ транзакции с блокировкой строк месяца:
    раньше проверка шла отдельным запросом, и две одновременные оплаты рефералов
    пробивали месячный cap.
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            try:
                if cap and cap > 0:
                    # PostgreSQL НЕ разрешает FOR UPDATE вместе с агрегатом:
                    # «FOR UPDATE is not allowed with aggregate functions».
                    # Запрос падал, исключение ниже гасилось как «уже
                    # начисляли», и при включённом месячном лимите премиум-
                    # рефералка переставала платить ВООБЩЕ — молча, с записью
                    # «лимит или дубль» в лог. Проверено выполнением на
                    # PostgreSQL 16, внешний аудит 29.09.2026.
                    #
                    # Блокировку, ради которой это писалось, ставим на строку
                    # самого реферера: она существует всегда и сериализует две
                    # одновременные оплаты не хуже.
                    await conn.execute(
                        "SELECT 1 FROM users WHERE user_id=$1 FOR UPDATE", referrer_id)
                    _earned = await conn.fetchval(
                        """SELECT COALESCE(SUM(coins),0) FROM ref_premium_log
                           WHERE referrer_id=$1 AND created_at >= date_trunc('month', NOW())""",
                        referrer_id
                    ) or 0
                    _remaining = float(cap) - float(_earned)
                    if _remaining <= 0:
                        return 0.0
                    if coins > _remaining:
                        coins = round(_remaining, 2)
                await conn.execute(
                    "INSERT INTO ref_premium_log (referrer_id, referee_id, order_id, amount_rub, coins) "
                    "VALUES ($1,$2,$3,$4,$5)",
                    referrer_id, referee_id, order_id, round(amount_rub, 2), round(coins, 2)
                )
                # Монетки начисляем ЗДЕСЬ ЖЕ, в этой транзакции. Раньше запись
                # в лог коммитилась, а начисление делал вызывающий отдельным
                # запросом: падение процесса между ними — и право сгорало
                # навсегда, потому что повтор по тому же order_id отбивается
                # UNIQUE. Реферер оставался без своих денег, и заметить это
                # было нельзя: в логе бота писалось «лимит или дубль».
                # Повторный внешний аудит 29.09.2026, пункт №17.
                await add_coins(referrer_id, round(float(coins), 2),
                                reason=f"ref_premium order={order_id}", conn=conn)
                return round(float(coins), 2)
            except asyncpg.UniqueViolationError:
                return 0.0  # UNIQUE(order_id) — по этому заказу уже начисляли
            except Exception as _e_prem:
                # Раньше сюда же попадала ЛЮБАЯ ошибка SQL и выглядела как
                # обычный дубль. Именно так и пряталась поломка с FOR UPDATE.
                logging.error(f"log_premium_ref: сбой начисления "
                              f"referrer={referrer_id} order={order_id}: {_e_prem}",
                              exc_info=True)
                return 0.0


async def log_repeat_ref(referrer_id: int, referee_id: int, order_id: str,
                         amount_rub: float, coins: float) -> float:
    """Начисляет 5% с повторной покупки друга: запись в лог и монетки — одной
    транзакцией. Возвращает начисленную сумму, 0.0 — уже начисляли по этому
    order_id (или сбой, он пишется в лог)."""
    if not order_id or coins <= 0:
        return 0.0
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            try:
                await conn.execute(
                    "INSERT INTO ref_repeat_log (referrer_id, referee_id, order_id, amount_rub, coins) "
                    "VALUES ($1,$2,$3,$4,$5)",
                    referrer_id, referee_id, order_id, round(amount_rub, 2), round(coins, 2)
                )
                await add_coins(referrer_id, round(float(coins), 2),
                                reason=f"ref_repeat order={order_id}", conn=conn)
                return round(float(coins), 2)
            except asyncpg.UniqueViolationError:
                return 0.0
            except Exception as _e_rep:
                logging.error(f"log_repeat_ref: сбой начисления "
                              f"referrer={referrer_id} order={order_id}: {_e_rep}",
                              exc_info=True)
                return 0.0


# ── Perplexity коды (копия Claude) ───────────────────────────────────────────

async def get_next_perplexity_code(plan: str = "pro"):
    """Резервирует и возвращает следующий свободный код нужного плана."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        # Три очереди: подтверждённые сверкой → непроверенные → помеченные
        # подозрительными. Помеченные выдаются ПОСЛЕДНИМИ, но не блокируются:
        # сверка могла ошибиться, а без кода клиент останется ни с чем.
        for _status_cond in ("COALESCE(check_status,'unchecked') = 'ok'",
                             "COALESCE(check_status,'unchecked') = 'unchecked'",
                             "COALESCE(check_status,'unchecked') NOT IN ('used','invalid')"):
            row = await conn.fetchrow(
                f"""UPDATE perplexity_codes SET is_used=TRUE
                    WHERE id=(SELECT id FROM perplexity_codes
                              WHERE plan=$1 AND is_used=FALSE
                                AND {_status_cond}
                              ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED)
                    RETURNING code""",
                plan
            )
            if row:
                return row["code"]
    return None


async def release_perplexity_code(code: str):
    """Возвращает код в пул при неудачной активации."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE perplexity_codes SET is_used=FALSE, used_by=NULL, "
            "used_at=NULL, order_id=NULL, org_id=NULL WHERE code=$1",
            code
        )


async def mark_perplexity_code_used(code: str, user_id: int, order_id: str, org_id: str = ""):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE perplexity_codes "
            "SET used_by=$1, order_id=$2, org_id=$3, used_at=NOW() WHERE code=$4",
            user_id, order_id, org_id, code
        )


async def save_perplexity_pending_activation(
    user_id: int, code: str, order_id: str, plan: str, plan_name: str
):
    _h = await activation_hours("perplexity")
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO perplexity_pending_activations
               (user_id, code, order_id, plan, plan_name, expires_at)
               VALUES ($1,$2,$3,$4,$5, NOW()+make_interval(hours => $6))
               ON CONFLICT (user_id) DO UPDATE
               SET code=$2, order_id=$3, plan=$4, plan_name=$5,
                   org_id='', bpa_order_id=NULL,
                   created_at=NOW(), expires_at=NOW()+make_interval(hours => $6)""",
            user_id, code, order_id, plan, plan_name, _h
        )


async def get_perplexity_pending_activation(user_id: int):
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM perplexity_pending_activations "
            "WHERE user_id=$1 AND expires_at > NOW()",
            user_id
        )
    return dict(row) if row else None


async def get_perplexity_pending_activation_by_code(code: str):
    """Фолбэк-идентификация по коду активации (когда initData не прошёл)."""
    if not code:
        return None
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM perplexity_pending_activations WHERE code=$1 AND expires_at > NOW() "
            "ORDER BY created_at DESC LIMIT 1", code)
    return dict(row) if row else None


async def delete_perplexity_pending_activation(user_id: int, order_id: str = None):
    """Удаляет резерв клиента. order_id — удалить ТОЛЬКО резерв этого заказа
    (см. delete_claude_pending_activation). Аудит 29.09.2026, пункт №12."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        if order_id:
            await conn.execute(
                "DELETE FROM perplexity_pending_activations WHERE user_id=$1 AND order_id=$2",
                user_id, order_id)
        else:
            await conn.execute(
                "DELETE FROM perplexity_pending_activations WHERE user_id=$1", user_id
            )


async def count_perplexity_codes_by_plan() -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT plan,
                      COUNT(*) FILTER(WHERE NOT is_used)                      AS free,
                      COUNT(*) FILTER(WHERE is_used AND used_by IS NOT NULL)  AS activated,
                      COUNT(*) FILTER(WHERE is_used AND used_by IS NULL)      AS reserved
               FROM perplexity_codes GROUP BY plan ORDER BY plan"""
        )
        total_act = await conn.fetchval(
            "SELECT COUNT(*) FROM perplexity_codes WHERE is_used=TRUE AND used_by IS NOT NULL"
        ) or 0
        last_used = await conn.fetchrow(
            """SELECT code, plan, used_at, used_by
               FROM perplexity_codes WHERE is_used=TRUE AND used_by IS NOT NULL
               ORDER BY used_at DESC LIMIT 1"""
        )
    return {
        "by_plan": {r["plan"]: {"free": r["free"], "activated": r["activated"], "reserved": r["reserved"]} for r in rows},
        "total_activations": total_act,
        "last_used": dict(last_used) if last_used else None,
    }


# ── Link-pay заказы (оплата по ссылке) ───────────────────────────────────────

async def create_linkpay_order(user_id, username, fk_order_id, service_key,
                               service_name, plan_name, amount_rub,
                               kind="linkpay", status="awaiting_link"):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO linkpay_orders
               (user_id, username, fk_order_id, service_key, service_name, plan_name, amount_rub, status, kind)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
               ON CONFLICT (fk_order_id) DO NOTHING""",
            user_id, username or "", fk_order_id, service_key,
            service_name, plan_name, int(amount_rub or 0), status, kind
        )


async def set_linkpay_email(fk_order_id, email):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE linkpay_orders SET account_email=$1, status='awaiting_setup' WHERE fk_order_id=$2",
            email, fk_order_id
        )


async def set_linkpay_creds(fk_order_id, email, password):
    """Сохраняет email и пароль аккаунта клиента (вход в аккаунт)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE linkpay_orders SET account_email=$1, account_pass=$2, status='awaiting_setup' "
            "WHERE fk_order_id=$3",
            email, password, fk_order_id
        )


async def get_fk_order_admin_msg(order_id):
    """ID канонического сообщения заказа админу (fk_orders.admin_msg_id)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT admin_msg_id FROM fk_orders WHERE order_id=$1", order_id)


async def get_order_num(order_id):
    """Человекочитаемый номер заказа (#N). Возвращает int или None."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            return await conn.fetchval("SELECT num FROM fk_orders WHERE order_id=$1", order_id)
        except Exception:
            return None


async def get_linkpay_order(fk_order_id):
    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM linkpay_orders WHERE fk_order_id=$1", fk_order_id)
    return dict(row) if row else None


async def set_linkpay_link(fk_order_id, link):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE linkpay_orders SET payment_link=$1, status='awaiting_payment' WHERE fk_order_id=$2",
            link, fk_order_id
        )


async def set_linkpay_status(fk_order_id, status):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE linkpay_orders SET status=$1 WHERE fk_order_id=$2", status, fk_order_id
        )
        # Синхронизация с fk_orders: отменённый заказ должен уйти из прибыли/статистики
        # (они читают fk_orders WHERE status='paid'). Иначе отмена в чате не отражалась
        # в админ-панели. order_id в fk_orders == fk_order_id.
        if status == "cancelled":
            await conn.execute(
                "UPDATE fk_orders SET status='cancelled' WHERE order_id=$1", fk_order_id)
        # Заказ закрыт — пароль клиента от его аккаунта больше не нужен.
        # Держать чужие пароли в БД бессрочно нельзя: при утечке дампа это прямой
        # ущерб клиенту. Email оставляем — он нужен для идентификации подписки.
        if status in ("done", "cancelled"):
            try:
                await conn.execute(
                    "UPDATE linkpay_orders SET account_pass='' "
                    "WHERE fk_order_id=$1 AND account_pass <> ''", fk_order_id)
            except Exception as _e_pw:
                logging.warning(f"clear account_pass {fk_order_id}: {_e_pw}")


async def set_linkpay_admin_msg(fk_order_id, admin_msg_id):
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE linkpay_orders SET admin_msg_id=$1 WHERE fk_order_id=$2",
            admin_msg_id, fk_order_id
        )
        # Ведём ЦЕПОЧКУ всех админских сообщений заказа, чтобы при «Выполнен»/«Отменён»
        # пометить их ВСЕ (а не только последнее).
        try:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS linkpay_admin_msgs (
                    fk_order_id TEXT NOT NULL,
                    msg_id      BIGINT NOT NULL,
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (fk_order_id, msg_id)
                )""")
            await conn.execute(
                "INSERT INTO linkpay_admin_msgs (fk_order_id, msg_id) VALUES ($1,$2) "
                "ON CONFLICT DO NOTHING", fk_order_id, admin_msg_id)
        except Exception:
            pass


async def get_linkpay_admin_msgs(fk_order_id):
    """Все id админских сообщений по заказу (для массовой пометки статуса)."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            rows = await conn.fetch(
                "SELECT msg_id FROM linkpay_admin_msgs WHERE fk_order_id=$1 ORDER BY msg_id",
                fk_order_id)
            return [r["msg_id"] for r in rows]
        except Exception:
            return []


async def list_linkpay_pending(limit=30):
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM linkpay_orders "
            "WHERE status IN ('awaiting_link','awaiting_payment','awaiting_creds','awaiting_setup') "
            "ORDER BY created_at DESC LIMIT $1", limit
        )
    return [dict(r) for r in rows]
