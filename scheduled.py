"""Scheduled campaign payloads. All dates on the wire are ISO, naive input means Moscow."""
import asyncio
import calendar
import html
import json
import logging
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from aiohttp import ClientConnectorError
from aiogram.exceptions import (TelegramRetryAfter, TelegramBadRequest, TelegramForbiddenError,
                                TelegramNetworkError)
from aiogram.types import (InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo,
                           CopyTextButton, InputMediaPhoto, InputMediaVideo)
from config import ADMIN_ID, bot, webapp_url, SHOP_CATALOG
from db import get_pool

MSK = timezone(timedelta(hours=3))
UTC = timezone.utc
SECTIONS = dict(back_main="Главное меню", menu_shop="Магазин", menu_gen="Генерации",
                menu_profile="Профиль", menu_buy="Пополнить баланс", menu_chat="Вопрос Александру",
                menu_vpn="VPN", menu_learn="Обучение", **{"es:menu": "eSIM в чате"})
PAGES = dict(shop="Каталог", community="Сообщество", chatgpt="Активация ChatGPT",
             claude="Активация Claude", perplexity="Активация Perplexity")


def targets():
    services = {k: v.get("name") or k for k, v in SHOP_CATALOG.items() if v.get("plans")}
    services.update(tgstars="Telegram Stars", telegram="Telegram Premium", steam="Steam", esim="eSIM")
    return dict(section=SECTIONS, service=services,
                app={**PAGES, "svc:vps": "Аренда VPS", **{"svc:"+k: v for k, v in services.items()}})


def unpack(row):
    result = dict(row)
    for k in ("audience", "content", "options", "repeat", "buttons", "stats", "meta"):
        if isinstance(result.get(k), str):
            result[k] = json.loads(result[k])
    return result


def check(ok, error):
    if not ok:
        raise ValueError(error)


def https(value):
    parts = urlsplit(value)
    check(parts.scheme == "https" and parts.hostname and not parts.username
          and not re.search(r'[\s\\<>"\x00-\x1f]', value) and len(value) <= 2048,
          "Укажите полную ссылку https://…")
    return value


def markup(text, limit):
    stack, length = [], 0
    for token in re.findall(r'<[^>]*>|&(?:amp|lt|gt|quot|#\d+|#x[\da-fA-F]+);|[^<&]+|.', text):
        if token.startswith("<"):
            m = re.fullmatch(r'<(/?)(b|i|u|s|tg-spoiler|blockquote|code|pre|a|tg-emoji)'
                             r'(?: href="([^"]+)"| emoji-id="(\d{1,20})"| (expandable))?>', token)
            check(m, 'Проверьте HTML. Используйте панель форматирования, замените < на &lt;')
            close, tag, link, emoji, expandable = m.groups()
            if close:
                check(not (link or emoji or expandable) and stack and stack.pop() == tag, "Неверная пара тегов "+token)
            else:
                check(bool(link) == (tag == "a"), 'Ссылка должна иметь вид <a href="https://…">…</a>')
                check(bool(emoji) == (tag == "tg-emoji"), "Премиум-эмодзи без номера")
                check(not expandable or tag == "blockquote", "Недопустимый атрибут "+token)
                if link:
                    https(html.unescape(link))
                check(not (stack and (tag in ("code", "pre") or stack[-1] in ("code", "pre")))
                      and not (tag in ("a", "blockquote") and tag in stack), "Недопустимое вложение тегов")
                stack.append(tag)
        else:
            check(token != "&", "Замените & на &amp;")
            length += len(html.unescape(token))
    check(not stack, "Не закрыт HTML-тег " + (stack[-1] if stack else ""))
    check(length <= limit, f"Допустимо до {limit} символов без тегов")
    return length


def validate_post(d):
    c, rows = d["content"], d["buttons"]
    files = c.get("media", [])
    check(len(files) <= 10, "Не больше 10 файлов")
    for f in files:
        check(f["type"] in (("photo", "video") if len(files)>1 else ("photo","video","animation","document"))
              and re.fullmatch(r"[\w-]{1,1024}", f["file_id"]), "Альбом допускает только фото и видео")
        check(re.fullmatch(r"[A-Za-z0-9+/=]{0,120000}", f.get("preview","")), "Некорректное превью")
    check(markup(c["text"], 1024 if files else 4096) or files, "Пустое сообщение")
    if len(files)>1 and rows:
        check(markup(c.get("follow") or "👇", 4096), "Пустое сообщение с кнопками")
    check(len(rows)<=8 and all(1<=len(r)<=3 for r in rows), "До 8 рядов по 1–3 кнопки")
    choices = targets()
    for row in rows:
        for b in row:
            kind, value = b["type"], b["value"].strip()
            check(0<len(b["text"].strip())<=64 and value, "Укажите подпись (до 64 символов) и цель кнопки")
            if kind in ("url", "share"):
                value = https("https://"+value if value.startswith("t.me/") else value)
            elif kind in ("app", "section"):
                check(value in choices[kind], "Неизвестный раздел")
            else:
                check(kind in ("copy","promo") and len(value)<=256, "Проверьте тип кнопки и длину текста")
            b["value"] = value


def audience_sql(a, count=False):
    from handlers_admin import BC_AUDIENCES
    segment = a["segment"]
    check(segment in BC_AUDIENCES, "Неизвестная аудитория")
    _, where, needs = BC_AUDIENCES[segment]
    args = []
    def param(v):
        args.append(v)
        return "$"+str(len(args))
    if needs or a.get("partner"):
        pid = int(a.get("partner") or 0)
        check(pid>0, "Укажите ID партнёра")
        p = param(pid)
        if not needs:
            where += " AND partner_id="+p
    sql = "SELECT "+("count(*)" if count else "user_id")+" FROM users u WHERE is_blocked=0 AND NOT bc_blocked "+where
    bought = a.get("bought")
    check(bought in (None,"","yes","no"), "Неизвестный фильтр покупок")
    check(not (bought=="no" and a.get("service")), "Фильтры покупок противоречат друг другу")
    if bought or a.get("service"):
        sql += (" AND NOT" if bought=="no" else " AND") + " EXISTS (SELECT 1 FROM fk_orders o WHERE o.user_id=u.user_id AND status='paid'"
        if a.get("service"):
            sql += " AND "+SERVICE+"="+param(a["service"])
        sql += ")"
    if a.get("credits"):
        sql += " AND credits>0"
    if a.get("language"):
        sql += " AND lower(bc_language)="+param(a["language"].lower())
    if a.get("after"):
        sql += " AND u.created_at>="+param(parse_time(a["after"]))+"::timestamptz"
    if a.get("inactive"):
        days = int(a["inactive"])
        check(days>0, "Введите число дней неактивности")
        before = "(now()-"+param(days)+"::int*interval '1 day')"
        sql += f""" AND greatest(u.last_active::timestamptz,u.bc_active)<{before}
          AND NOT EXISTS (SELECT 1 FROM generations g WHERE g.user_id=u.user_id AND g.created_at>={before})
          AND NOT EXISTS (SELECT 1 FROM events e WHERE e.user_id=u.user_id AND e.created_at>={before})"""
    return sql+("" if count else " ORDER BY user_id"), args


SERVICE = """CASE WHEN split_part(o.pack,':',1)='shop' THEN split_part(o.pack,':',2)
             WHEN split_part(o.pack,':',1) IN ('gift','giftapi') THEN
               CASE split_part(o.pack,':',2) WHEN 'stars' THEN 'tgstars' WHEN 'premium' THEN 'telegram'
               ELSE split_part(o.pack,':',2) END
             ELSE coalesce(nullif(split_part(o.pack,':',1),''),'credits') END"""


def parse_time(s):
    t = datetime.fromisoformat(s)
    return (t if t.tzinfo else t.replace(tzinfo=MSK)).astimezone(UTC)


def next_run(t, repeat, now):
    if not repeat:
        return None
    r = repeat.copy()
    freq = r["freq"]
    check(freq in ("daily","weekly","monthly"), "Проверьте период повтора")
    days = r.get("days", [])
    if freq=="weekly":
        check(days and all(i in range(7) for i in days), "Выберите дни недели")
    if r.get("until"):
        check(date.fromisoformat(r["until"])>=t.astimezone(MSK).date(), "Проверьте дату окончания")
    if r.get("count") is not None:
        check(1<=r["count"]<=10000, "Укажите число отправок")
        r["count"] -= 1
        if not r["count"]:
            return None
    local = t.astimezone(MSK)
    while True:
        if freq=="monthly":
            day = r.setdefault("day", local.day)
            local = (local.replace(day=28)+timedelta(days=4))
            local = local.replace(day=min(day, calendar.monthrange(local.year,local.month)[1]))
        else:
            local += timedelta(days=1)
        if r.get("until") and local.date()>date.fromisoformat(r["until"]):
            return None
        if local>now and (freq!="weekly" or local.weekday() in days):
            return local.astimezone(UTC), r


def keyboard(rows, sid=0, token=""):
    out, i = [], 0
    for row in rows:
        buttons = []
        for b in row:
            k, v = b["type"], b["value"]
            if k=="url":
                kw = dict(url=webapp_url(f"/r/{sid}/{i}", t=token) if sid else v)
            elif k=="app":
                page, _, svc = v.partition(":")
                kw = dict(web_app=WebAppInfo(url=webapp_url("/webapp/"+("shop" if svc else page),
                    svc=svc, bc=sid or None, bi=i if sid else None)))
            elif k=="share":
                kw = dict(url="https://t.me/share/url?"+urlencode({"url":v}))
            elif k=="copy":
                kw = dict(copy_text=CopyTextButton(text=v))
            else:
                data = f"bcc:{sid}:{i}" if sid else (v if k=="section" else "bcc:0:0")
                check(len(data.encode())<=64, "Слишком длинный идентификатор")
                kw = dict(callback_data=data)
            buttons.append(InlineKeyboardButton(text=b["text"], **kw))
            i += 1
        out.append(buttons)
    return InlineKeyboardMarkup(inline_keyboard=out) if out else None


async def send_post(client, uid, d, token="", ids=None):
    # Keep confirmed album ids across RetryAfter on the separate keyboard message.
    ids = [] if ids is None else ids
    c, opt = d["content"], d["options"]
    kb = keyboard(d["buttons"], d.get("id",0) if token else 0, token)
    kw = dict(chat_id=uid, disable_notification=bool(opt.get("silent")), protect_content=bool(opt.get("protect")))
    files = c.get("media", [])
    text = c["text"]
    if len(files)>1:
        if not ids:
            from premium_emoji import premiumize_text  # подписи альбома middleware не видит
            media = [(InputMediaPhoto if f["type"]=="photo" else InputMediaVideo)(
                media=f["file_id"], caption=premiumize_text(text) if i==0 else None, parse_mode="HTML")
                for i,f in enumerate(files)]
            ids.extend(m.message_id for m in await client.send_media_group(media=media, **kw))
        if not kb:
            return ids
        text = c.get("follow") or "👇"
    elif files:
        kind = files[0]["type"]
        m = await getattr(client,"send_"+kind)(**kw, **{kind:files[0]["file_id"]},
            caption=text, parse_mode="HTML", reply_markup=kb)
        ids.append(m.message_id)
        return ids
    m = await client.send_message(**kw, text=text, parse_mode="HTML", reply_markup=kb,
                                  disable_web_page_preview=bool(opt.get("no_preview")))
    ids.append(m.message_id)
    return ids


def is_connect_error(e):
    """Соединение не открылось — запрос точно не ушёл, повтор не создаст дубль."""
    return isinstance(e, TelegramNetworkError) and isinstance(e.__cause__, ClientConnectorError)


async def retry_connect(call, delays=(2, 5, 15, 30, 60, 120)):
    for delay in (*delays, None):
        try:
            return await call()
        except TelegramNetworkError as e:
            if delay is None or not is_connect_error(e):
                raise
            logging.warning("broadcast: нет связи с Telegram, повтор через %s с", delay)
            await asyncio.sleep(delay)


async def intent(pool, d, uid, token):
    saved = await pool.fetchval("""INSERT INTO broadcast_sent(bc_id,user_id,sbc_id,ok,reason,link_token)
        VALUES($1,$2,$3,false,'delivery_uncertain',$4)
        ON CONFLICT DO NOTHING RETURNING true""", d["bc_id"], uid, d["id"], token)
    if not saved:
        raise RuntimeError("Получатель уже обрабатывается")


async def receipt(pool, d, uid, ids, ok, reason):
    from bc_tracking import invalidate
    opt = d["options"]
    blocked = reason == "заблокировал бота"
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("""UPDATE broadcast_sent SET ok=$3,reason=$4,at=now(),message_id=$5,
            message_ids=$6, attribution_until=CASE WHEN $3 THEN now()+$7::int*interval '1 hour' END,
            delete_at=now()+$8::int*interval '1 hour' WHERE bc_id=$1 AND user_id=$2""",
            d["bc_id"], uid, ok, reason, ids[0] if ids else None, ids,
            opt.get("window",48), (opt.get("delete") or None) if ids else None)
        await conn.execute("""INSERT INTO bc_events(sbc_id,bc_id,user_id,kind,target)
            VALUES($1,$2,$3,$4,$5)""", d["id"],d["bc_id"],uid,
            "delivered" if ok else "blocked" if blocked else "failed", reason)
        if blocked:
            await conn.execute("UPDATE users SET bc_blocked=true WHERE user_id=$1",uid)
    invalidate(uid)
    if ok and opt.get("pin"):
        try:
            await bot.pin_chat_message(uid, ids[0], disable_notification=True)
        except Exception:
            logging.warning("sbc: не удалось закрепить сообщение")


async def notice(text, sid=0, actions=()):
    kb = [[InlineKeyboardButton(text=label,callback_data=f"adm_sbc:{op}:{sid}")] for op,label in actions]
    try:
        return await bot.send_message(ADMIN_ID,text,parse_mode=None,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb) if kb else None)
    except Exception:
        logging.warning("sbc: уведомление владельцу не отправлено")


async def start_notice(d, total, done):
    late = int((datetime.now(UTC)-d["run_at"]).total_seconds())
    suffix = f" · опоздание {late//60} мин {late%60} с" if late>=30 else ""
    if done:
        suffix += f" · продолжаю после остановки, обработано {done}"
    return await notice(f"📢 Старт «{d['title']}» · {total} получателей{suffix}")


CLAIM = """UPDATE scheduled_broadcasts SET status='sending', started_at=now(),updated_at=now(),bc_id=$1
    WHERE status='scheduled' AND run_at<=now() AND id=(
      SELECT id FROM scheduled_broadcasts WHERE status='scheduled' AND run_at<=now()
      ORDER BY run_at,id LIMIT 1 FOR UPDATE SKIP LOCKED)
    RETURNING *"""


async def reminders(pool):
    rows = await pool.fetch("""UPDATE scheduled_broadcasts SET notified_pre=true
        WHERE status='scheduled' AND NOT notified_pre AND run_at>now()
        AND run_at<=now()+interval '15 minutes' RETURNING id,title,run_at""")
    for r in rows:
        when = r["run_at"].astimezone(MSK).strftime("%H:%M")
        mins = max(1, int((r["run_at"]-datetime.now(UTC)).total_seconds()+59)//60)
        if not await notice(f"🕒 Через {mins} мин уйдёт «{r['title']}» · {when} МСК",r["id"],
                            [("delay","Отложить на 1 ч"),("cancel","Отменить")]):
            await pool.execute("UPDATE scheduled_broadcasts SET notified_pre=false WHERE id=$1",r["id"])


async def finish(conn, d, stats):
    sid = d["id"]
    repeat = next_run(d["run_at"],d["repeat"],datetime.now(UTC))
    async with conn.transaction():
        row = await conn.fetchrow("""UPDATE scheduled_broadcasts SET status='sent',finished_at=now(),
            updated_at=now(),stats=stats || $2::jsonb WHERE id=$1 AND status='sending' RETURNING stats""",
            sid,json.dumps(stats))
        if not row:
            return
        if repeat:
            t,r = repeat
            await conn.execute("""INSERT INTO scheduled_broadcasts
                (title,status,run_at,audience,content,buttons,options,repeat)
                SELECT title,'scheduled',$2,audience,content,buttons,options,$3 FROM scheduled_broadcasts
                WHERE id=$1""",sid,t,json.dumps(r))
    clicks = unpack(row)["stats"].get("clicks",0)
    await notice(f"✅ «{d['title']}» · доставлено {stats['ok']} из {stats['total']}\n"
                 f"Заблокировано {stats['blocked']} · ошибок {stats['failed']} · кликов {clicks}")


async def run_due(pool):
    from common import broadcast_claim, broadcast_release
    from handlers_admin import _do_broadcast
    # A session lock dies with the worker. A surviving 'sending' row is a restart,
    # never a new campaign. Manual broadcast_state stays independent.
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT pg_try_advisory_lock(732062401)"):
            return
        claimed = False
        try:
            row = await conn.fetchrow("SELECT * FROM scheduled_broadcasts WHERE status='sending' ORDER BY id LIMIT 1")
            if not row and not await conn.fetchval("""SELECT EXISTS (SELECT FROM scheduled_broadcasts
                    WHERE status='scheduled' AND run_at<=now())"""):
                return
            if broadcast_claim():
                return
            claimed = True
            if not row:
                row = await conn.fetchrow(CLAIM, secrets.token_hex(8))
                if not row:
                    return
                if datetime.now(UTC)-row["run_at"] >= timedelta(hours=6):
                    await conn.execute("""UPDATE scheduled_broadcasts SET status='paused',started_at=NULL,
                        bc_id=NULL WHERE id=$1""",row["id"])
                    await notice(f"⏸ «{row['title']}» опоздала на 6 ч или больше. Что сделать?",row["id"],
                                 [("send-now","Отправить сейчас"),("move","Перенести")])
                    return
            d = unpack(row)
            claimed = False  # _do_broadcast releases the process lock in finally
            try:
                stats = await _do_broadcast(0,0,None,None,bc_id=d["bc_id"],claimed=True,scheduled=d)
                await finish(conn,d,stats)
            except Exception:
                logging.exception("sbc: остановлена отправка %s",d["id"])
                await conn.execute("""UPDATE scheduled_broadcasts SET status='failed',finished_at=now()
                    WHERE id=$1 AND status='sending'""",d["id"])
                await notice(f"⚠️ «{d['title']}» остановлена. Кому дошло — записано: продолжение уйдёт только остальным.",
                             d["id"], [("retry","▶️ Продолжить оставшимся")])
        finally:
            if claimed:
                broadcast_release()
            await conn.execute("SELECT pg_advisory_unlock(732062401)")


async def delete_due(pool):
    rows = await pool.fetch("""SELECT * FROM broadcast_sent WHERE delete_at<=now()
        ORDER BY delete_at LIMIT 100""")
    for r in rows:
        try:
            await bot.delete_messages(r["user_id"],r["message_ids"])
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            return
        except (TelegramBadRequest, TelegramForbiddenError):
            logging.warning("sbc: Telegram отказал в удалении %s", r["sbc_id"])
        else:
            await pool.execute("""INSERT INTO bc_events(sbc_id,bc_id,user_id,kind)
                VALUES($1,$2,$3,'deleted')""",r["sbc_id"],r["bc_id"],r["user_id"])
        await pool.execute("UPDATE broadcast_sent SET delete_at=NULL WHERE bc_id=$1 AND user_id=$2",
                           r["bc_id"],r["user_id"])


TRANSITIONS = {
    "pause": ("status='paused'", "status='scheduled'"),
    "resume": ("status='scheduled',notified_pre=false", "status='paused' AND run_at>=now()+interval '2 min'"),
    "retry": ("status='sending',finished_at=NULL", "status='failed' AND bc_id IS NOT NULL"),
    "cancel": ("status='cancelled'", "status IN ('draft','paused','scheduled','failed')"),
    "delay": ("run_at=run_at+interval '1 hour',notified_pre=false", "status='scheduled' AND notified_pre"),
    "send-now": ("status='scheduled',run_at=now(),notified_pre=true",
                 "status IN ('draft','paused') OR (status='scheduled' AND run_at>now())"),
    "delete": ("hidden=true,status=CASE WHEN bc_id IS NULL THEN 'cancelled' ELSE status END", "status<>'sending'"),
}


async def change(pool, sid, op):
    update, cond = TRANSITIONS[op]
    changed = await pool.fetchval(f"""UPDATE scheduled_broadcasts SET {update},updated_at=now()
        WHERE id=$1 AND NOT hidden AND ({cond}) RETURNING id""",sid)
    check(changed, "Статус изменился или до старта меньше 2 минут. Обновите список или перенесите время.")

