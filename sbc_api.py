"""Запланированные рассылки: API админки, переходы из Mini App и кнопки уведомлений владельцу.

Отправка и расписание — scheduled.py, статистика — bc_tracking.py. Здесь только
вход: каждый админский запрос проверяет initData владельца, всё, что пришло из
браузера, проходит scheduled.validate_post / audience_sql до записи в базу.
"""
import csv
import html
import io
import json
import logging
import re
import time
import base64
from datetime import datetime, timedelta

from aiohttp import web
from aiogram import F
from aiogram.types import BufferedInputFile, CallbackQuery

import bc_tracking as bt
import scheduled as sb
import traffic
from config import ADMIN_ID, bot, dp
from db import get_pool

EDITABLE = ("draft", "scheduled", "paused")
_STATUS_ORDER = "CASE status WHEN 'sending' THEN 0 WHEN 'scheduled' THEN 1 WHEN 'paused' THEN 2 WHEN 'draft' THEN 3 WHEN 'failed' THEN 4 ELSE 5 END"


def _uid(body):
    from common import _verify_tg_init_data
    return _verify_tg_init_data((body.get("initData") if isinstance(body, dict) else "") or "")


def _ok(**kw):
    return web.json_response({"ok": True, **kw}, dumps=lambda o: json.dumps(o, default=_jsonable, ensure_ascii=False))


def _err(msg, status=200):
    return web.json_response({"ok": False, "msg": msg}, status=status)


def _jsonable(o):
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, set):
        return list(o)
    raise TypeError(type(o).__name__)


def admin(fn):
    async def wrapper(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict) or _uid(body) != ADMIN_ID:
            return _err("Нет доступа", 403)
        try:
            return await fn(body, await get_pool())
        except (ValueError, KeyError, TypeError) as e:
            return _err(str(e) if isinstance(e, ValueError) else "Проверьте заполнение полей")
        except Exception:
            logging.exception("sbc api %s", fn.__name__)
            return _err("Не получилось. Попробуй ещё раз")
    wrapper.__name__ = fn.__name__
    return wrapper


def _plain(text, n=140):
    t = html.unescape(re.sub(r"<[^>]+>", "", text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    return t[:n] + ("…" if len(t) > n else "")


def _opts(o):
    o = o or {}
    window = int(o.get("window") or 48)
    sb.check(1 <= window <= 168, "Окно атрибуции — от 1 до 168 часов")
    delete = o.get("delete")
    delete = int(delete) if delete not in (None, "", 0, "0") else None
    sb.check(delete is None or 1 <= delete <= 720, "Автоудаление — от 1 до 720 часов")
    return dict(silent=bool(o.get("silent")), protect=bool(o.get("protect")), pin=bool(o.get("pin")),
                no_preview=bool(o.get("no_preview")), window=window, delete=delete)


def _post(body):
    content = body.get("content") or {}
    media = []
    for f in (content.get("media") or [])[:10]:
        media.append(dict(type=str(f.get("type", "")), file_id=str(f.get("file_id", "")),
                          preview=str(f.get("preview") or "")))
    d = dict(content=dict(text=str(content.get("text") or ""), media=media,
                          follow=str(content.get("follow") or "")[:4096]),
             buttons=[[dict(type=str(b.get("type", "")), text=str(b.get("text", "")), value=str(b.get("value", "")))
                       for b in row] for row in (body.get("buttons") or []) if row],
             options=_opts(body.get("options")), audience=dict(body.get("audience") or {"segment": "all"}))
    sb.validate_post(d)
    sb.audience_sql(d["audience"])
    return d


async def _row(pool, sid):
    row = await pool.fetchrow("SELECT * FROM scheduled_broadcasts WHERE id=$1 AND NOT hidden", int(sid))
    sb.check(row, "Рассылка не найдена")
    return sb.unpack(row)


def _brief(d):
    st = d.get("stats") or {}
    media = d["content"].get("media") or []
    return dict(id=d["id"], title=d["title"], status=d["status"], run_at=d["run_at"],
                text=_plain(d["content"].get("text")), media=len(media),
                thumb=(media[0].get("preview") if media else ""), kind=(media[0]["type"] if media else "text"),
                buttons=sum(len(r) for r in d["buttons"]), audience=d["audience"], repeat=d["repeat"],
                ok=st.get("ok"), total=st.get("total"), clicks=st.get("clicks"), clicked=st.get("clicked"),
                paid=st.get("paid"), revenue=st.get("revenue"), opened=st.get("opened"),
                after_click=st.get("after_click"), after_revenue=st.get("after_revenue"), started_at=d["started_at"],
                finished_at=d["finished_at"])


async def _with_totals(pool, rows):
    """Строки рассылок со свежими итогами. Сбой подсчёта не прячет сам список."""
    items = [sb.unpack(r) for r in rows]
    try:
        fresh = await bt.totals(pool)
    except Exception:
        logging.exception("sbc totals")
        return items
    empty = dict(clicks=0, clicked=0, opened=0, paid=0, revenue=0, after_click=0, after_revenue=0)
    for d in items:
        if d.get("bc_id") and not d.get("summarized_at"):
            d["stats"] = {**(d.get("stats") or {}), **fresh.get(d["id"], empty)}
    return items


@admin
async def api_list(body, pool):
    rows = await pool.fetch(f"""SELECT * FROM scheduled_broadcasts WHERE NOT hidden
        ORDER BY {_STATUS_ORDER}, CASE WHEN status IN ('sent','cancelled','failed') THEN NULL ELSE run_at END,
        coalesce(finished_at,updated_at) DESC LIMIT 300""")
    return _ok(items=[_brief(d) for d in await _with_totals(pool, rows)], now=datetime.now(sb.UTC))


@admin
async def api_get(body, pool):
    return _ok(item=await _row(pool, body["id"]))


@admin
async def api_targets(body, pool):
    from handlers_admin import BC_AUDIENCES
    try:
        from common import _get_bot_uname
        uname = await _get_bot_uname()
    except Exception:
        uname = ""
    return _ok(targets=sb.targets(), audiences={k: v[0] for k, v in BC_AUDIENCES.items()}, bot=uname or "")


@admin
async def api_count(body, pool):
    sql, args = sb.audience_sql(dict(body.get("audience") or {}), count=True)
    return _ok(count=await pool.fetchval(sql, *args))


@admin
async def api_save(body, pool):
    d = _post(body)
    title = str(body.get("title") or "").strip()[:120]
    sb.check(title, "Дай рассылке название")
    status = body.get("status") or "draft"
    sb.check(status in ("draft", "scheduled"), "Неизвестный статус")
    run_at = sb.parse_time(body["run_at"]) if body.get("run_at") else None
    now = datetime.now(sb.UTC)
    repeat = body.get("repeat") or None
    if status == "scheduled":
        sb.check(run_at, "Укажи дату и время отправки")
        sb.check(run_at >= now - timedelta(minutes=1), "Это время уже прошло")
    if repeat:
        sb.check(run_at, "Для повтора нужно время первой отправки")
        repeat = dict(freq=repeat.get("freq"), days=[int(x) for x in repeat.get("days") or []],
                      until=repeat.get("until") or None,
                      count=int(repeat["count"]) if repeat.get("count") not in (None, "") else None)
        sb.next_run(run_at, repeat, run_at)  # только проверка полей
    vals = (title, status, run_at, json.dumps(d["audience"]), json.dumps(d["content"]),
            json.dumps(d["buttons"]), json.dumps(d["options"]), json.dumps(repeat) if repeat else None)
    if body.get("id"):
        sid = await pool.fetchval("""UPDATE scheduled_broadcasts SET title=$2,status=$3,run_at=$4,audience=$5,
            content=$6,buttons=$7,options=$8,repeat=$9,notified_pre=false,updated_at=now()
            WHERE id=$1 AND NOT hidden AND status IN ('draft','scheduled','paused')
            AND (status<>'scheduled' OR run_at>now()+interval '2 minutes') RETURNING id""", int(body["id"]), *vals)
        sb.check(sid, "Рассылку уже нельзя изменить: она отправляется или до старта меньше 2 минут")
    else:
        sid = await pool.fetchval("""INSERT INTO scheduled_broadcasts
            (title,status,run_at,audience,content,buttons,options,repeat) VALUES($1,$2,$3,$4,$5,$6,$7,$8)
            RETURNING id""", *vals)
    return _ok(id=sid)


@admin
async def api_test(body, pool):
    d = _post(body)
    await sb.send_post(bot, ADMIN_ID, d)
    return _ok()


@admin
async def api_op(body, pool):
    op = body.get("op")
    sb.check(op in sb.TRANSITIONS, "Неизвестное действие")
    await sb.change(pool, int(body["id"]), op)
    return _ok()


@admin
async def api_copy(body, pool):
    sid = await pool.fetchval("""INSERT INTO scheduled_broadcasts(title,status,audience,content,buttons,options,repeat)
        SELECT left('Копия: '||title,120),'draft',audience,content,buttons,options,repeat FROM scheduled_broadcasts
        WHERE id=$1 RETURNING id""", int(body["id"]))
    sb.check(sid, "Рассылка не найдена")
    return _ok(id=sid)


def _people(people, limit=1000):
    rank = lambda p: (not p["paid"], not p["first"], not p["opened"], p["delivered"] is None)
    out = []
    for p in sorted(people, key=rank)[:limit]:
        out.append(dict(uid=p["uid"], name=p["name"], username=p["username"], source=p["source"],
                        delivered=p["delivered"], paid=p["paid"], checkout=p["checkout"], opened=p["opened"],
                        unsub=p["unsub"], first=p["first"], timeline=p["timeline"][-40:]))
    return out


@admin
async def api_report(body, pool):
    d = await _row(pool, body["id"])
    if not d["bc_id"]:
        return _ok(item=_brief(d), stats=None, people=[])
    data = await bt.report(pool, d)
    return _ok(item=_brief(d), stats=data["stats"], people=_people(data["people"]),
               archived=data.get("archived", False), window=d["options"].get("window", 48))


@admin
async def api_compare(body, pool):
    rows = await pool.fetch("""SELECT * FROM scheduled_broadcasts WHERE NOT hidden AND bc_id IS NOT NULL
        ORDER BY started_at DESC LIMIT 30""")
    return _ok(items=[_brief(d) for d in await _with_totals(pool, rows)])


@admin
async def api_csv(body, pool):
    d = await _row(pool, body["id"])
    sb.check(d["bc_id"], "Рассылка ещё не отправлялась")
    data = await bt.report(pool, d)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["user_id", "username", "имя", "источник", "доставлено", "первый клик", "открыл", "оформлял", "оплатил",
                "отписался", "действия"])
    src = dict(button="по кнопке", self="сам зашёл", none="не заходил")
    for p in data["people"]:
        w.writerow([p["uid"], p["username"] or "", p["name"] or "", src.get(p["source"], ""),
                    p["delivered"].astimezone(sb.MSK).strftime("%d.%m %H:%M") if p["delivered"] else "",
                    p["first"]["target"] if p["first"] else "", int(p["opened"]), int(p["checkout"]),
                    int(p["paid"]), int(p["unsub"]),
                    " | ".join(f'{e["at"].astimezone(sb.MSK).strftime("%d.%m %H:%M")} {e["kind"]} {e["target"]}'
                               for e in p["timeline"])[:30000]])
    name = re.sub(r"[^\w-]+", "_", d["title"])[:40] or "broadcast"
    await bot.send_document(ADMIN_ID, BufferedInputFile(("\ufeff" + buf.getvalue()).encode("utf-8"), f"{name}.csv"),
                            caption=f"📊 Статистика «{html.escape(d['title'])}»", parse_mode="HTML")
    return _ok()


_KINDS = {"image/gif": "animation"}


async def api_upload(request):
    """Файл из админки → бот отправляет его владельцу → берём file_id → удаляем сообщение."""
    try:
        reader = await request.multipart()
        init, kind, fobj = "", "", None
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "initData":
                init = (await part.read(decode=True)).decode()
            elif part.name == "file":
                ctype = part.headers.get("Content-Type", "")
                data = await part.read(decode=False)
                fobj = (part.filename or "file", ctype, bytes(data))
        if _uid({"initData": init}) != ADMIN_ID:
            return _err("Нет доступа", 403)
        sb.check(fobj and fobj[2], "Файл не получен")
        name, ctype, data = fobj
        sb.check(len(data) <= 20 * 1024 * 1024, "Файл больше 20 МБ")
        kind = _KINDS.get(ctype) or ("photo" if ctype.startswith("image/") else
                                     "video" if ctype.startswith("video/") else "document")
        f = BufferedInputFile(data, name)
        m = await getattr(bot, "send_" + kind)(ADMIN_ID, f, disable_notification=True)
        media = getattr(m, kind)
        file_id = (media[-1] if isinstance(media, list) else media).file_id
        try:
            await bot.delete_message(ADMIN_ID, m.message_id)
        except Exception:
            pass
        return _ok(type=kind, file_id=file_id)
    except ValueError as e:
        return _err(str(e))
    except Exception:
        logging.exception("sbc upload")
        return _err("Файл не загрузился. Попробуй ещё раз или файл поменьше")


async def api_open(request):
    """Клиент открыл Mini App по кнопке рассылки (?bc=&bi=)."""
    try:
        body = await request.json()
        uid = _uid(body)
        if uid:
            bt.record(uid, "", app=(int(body.get("bc") or 0), int(body.get("bi") or 0)))
    except Exception:
        pass
    return web.json_response({"ok": True})


# ── «Взять пост из бота»: премиум-эмодзи нельзя вставить в поле Mini App ─────
# Владелец жмёт кнопку в редакторе, отправляет пост боту, и бот отдаёт его
# редактору как HTML (aiogram сохраняет custom_emoji как <tg-emoji>) + file_id.
_cap = dict(until=0.0, seq=0, at=0.0, text="", items=[], group=None, acked=None)


def _media_of(m):
    for kind in ("photo", "video", "animation", "document"):
        obj = getattr(m, kind, None)
        if obj:
            if kind == "photo":
                return dict(type="photo", file_id=obj[-1].file_id, thumb=obj[0].file_id)
            th = getattr(obj, "thumbnail", None)
            return dict(type=kind, file_id=obj.file_id, thumb=th.file_id if th else "")
    return None


async def capture_mw(handler, event, data):
    user = event.from_user
    if (not user or user.id != ADMIN_ID or _cap["until"] < time.time()
            or (event.text or "").startswith("/")):
        return await handler(event, data)
    try:
        group = event.media_group_id
        if not group or group != _cap["group"]:
            _cap.update(text="", items=[], group=group)
        media = _media_of(event)
        if media:
            _cap["items"].append(media)
        if event.text or event.caption:
            _cap["text"] = event.html_text
        _cap["seq"] += 1
        _cap["at"] = time.time()
        if not group or _cap["acked"] != group:
            _cap["acked"] = group
            await event.answer("✅ Пост получен. Вернись в админку — текст с премиум-эмодзи"
                               + (" и медиа" if media else "") + " подтянутся сами.")
    except Exception:
        logging.exception("sbc capture")
    return None


@admin
async def api_capture_start(body, pool):
    _cap.update(until=time.time() + 600, seq=0, at=0.0, text="", items=[], group=None, acked=None)
    return _ok()


async def _thumb(file_id):
    if not file_id:
        return ""
    try:
        buf = await bot.download(file_id)
        data = buf.read()
        return base64.b64encode(data).decode() if len(data) <= 80000 else ""
    except Exception:
        return ""


@admin
async def api_capture_get(body, pool):
    if body.get("stop"):
        _cap["until"] = 0
        return _ok(done=False)
    if not _cap["seq"] or time.time() - _cap["at"] < 2:  # альбом приходит пачкой сообщений
        return _ok(done=False, waiting=_cap["until"] > time.time())
    items = [dict(type=m["type"], file_id=m["file_id"], preview=await _thumb(m.get("thumb")))
             for m in _cap["items"][:10]]
    text = _cap["text"]
    _cap.update(until=0, seq=0)
    return _ok(done=True, text=text, media=items)


@admin
async def traffic_report(body, pool):
    rows = await traffic.report(pool, body)
    try:
        me = await bot.me()
        username, main = me.username, bool(getattr(me, "has_main_web_app", False))
    except Exception:
        logging.warning("Не удалось получить имя бота для ссылок на источники")
        username, main = "", False
    return _ok(rows=rows, bot=username, main=main)


@admin
async def traffic_save(body, pool):
    tag, title, cost, note = traffic.source_fields(body)
    if body.get("edit") is True:
        saved = await pool.fetchval(
            "UPDATE traffic_sources SET title=$2,cost_rub=$3,note=$4 WHERE tag=$1 RETURNING tag",
            tag, title, cost, note)
        sb.check(saved, "Источник уже удалён")
    else:
        saved = await pool.fetchval(
            "INSERT INTO traffic_sources(tag,title,cost_rub,note) VALUES ($1,$2,$3,$4) "
            "ON CONFLICT DO NOTHING RETURNING tag", tag, title, cost, note)
        sb.check(saved, "Такая метка уже есть")
    return _ok()


@admin
async def traffic_delete(body, pool):
    tag, *_ = traffic.source_fields(body)
    await pool.execute("DELETE FROM traffic_sources WHERE tag=$1", tag)
    return _ok()


def routes(app):
    app.router.add_post("/api/admin/traffic/report", traffic_report)
    app.router.add_post("/api/admin/traffic/save", traffic_save)
    app.router.add_post("/api/admin/traffic/delete", traffic_delete)
    for name, fn in (("list", api_list), ("get", api_get), ("targets", api_targets), ("count", api_count),
                     ("save", api_save), ("test", api_test), ("op", api_op), ("copy", api_copy),
                     ("report", api_report), ("compare", api_compare), ("csv", api_csv),
                     ("capture-start", api_capture_start), ("capture-get", api_capture_get)):
        app.router.add_post(f"/api/admin/sbc/{name}", fn)
    app.router.add_post("/api/admin/sbc/upload", api_upload)
    app.router.add_post("/api/tg/bc-open", api_open)
    app.router.add_get(r"/r/{sid:\d{1,19}}/{i:\d{1,2}}", bt.redirect)


# ── Кнопки в уведомлениях владельцу ─────────────────────────────────────────
_DONE = {"delay": "⏰ Перенесено на 1 час", "cancel": "🚫 Отменено", "send-now": "🚀 Отправляю сейчас",
         "retry": "▶️ Продолжаю, старт в течение 30 секунд"}


@dp.callback_query(F.data.startswith("adm_sbc:"))
async def owner_action(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        return await cb.answer("Нет доступа", show_alert=True)
    m = re.fullmatch(r"adm_sbc:([a-z-]+):(\d{1,19})", cb.data or "")
    if not m:
        return await cb.answer()
    op, sid = m[1], int(m[2])
    if op == "move":
        return await cb.answer("Открой админку → «Запланированные» и выбери новое время", show_alert=True)
    try:
        await sb.change(await get_pool(), sid, op if op in sb.TRANSITIONS else "")
    except (ValueError, KeyError) as e:
        return await cb.answer(str(e)[:190] or "Не получилось", show_alert=True)
    await cb.answer(_DONE.get(op, "Готово"))
    try:
        await cb.message.edit_text((cb.message.text or "") + "\n\n" + _DONE.get(op, "Готово"), reply_markup=None)
    except Exception:
        pass
