"""Delivery-scoped telemetry. Never pass message bodies, initData or payment payloads here."""
import asyncio
import json
import logging
import re
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from statistics import median

from aiohttp import web
from aiogram.types import CallbackQuery
from db import get_pool
from scheduled import unpack, SERVICE, UTC, SECTIONS


_cache = OrderedDict()
_tasks = set()


def invalidate(uid):
    _cache.pop(uid, None)


async def deliveries(pool, uid, now, lang=None):
    cached = _cache.get(uid)
    if cached and cached[0]>time.monotonic() and (not lang or lang==cached[2]):
        return [r for r in cached[1] if r["at"]<=now<r["attribution_until"]]
    rows = await pool.fetch("""WITH activity AS (
        UPDATE users SET bc_active=$2,bc_language=coalesce($3::text,bc_language),bc_blocked=false
        WHERE user_id=$1 AND (bc_active IS NULL OR bc_active<$2::timestamptz-interval '5 minutes'
          OR bc_blocked OR ($3::text IS NOT NULL AND bc_language IS DISTINCT FROM $3::text)))
        SELECT sbc_id,bc_id,at,attribution_until FROM broadcast_sent
        WHERE user_id=$1 AND ok AND sbc_id IS NOT NULL AND attribution_until>$2 AND at<=$2""",
        uid,now,lang)
    _cache[uid] = (time.monotonic()+25,rows,lang)
    _cache.move_to_end(uid)
    if len(_cache)>20000:
        _cache.popitem(last=False)
    return rows


async def track(uid, target, now, lang=None, click=None, blocked=None):
    pool = await get_pool()
    if blocked is not None:
        await pool.execute("UPDATE users SET bc_blocked=$2 WHERE user_id=$1",uid,blocked)
        invalidate(uid)
        if not blocked:
            return
        rows = await pool.fetch("""SELECT sbc_id,bc_id FROM broadcast_sent WHERE user_id=$1 AND ok
            AND sbc_id IS NOT NULL AND attribution_until>$2 AND at<=$2""",uid,now)
    else:
        if click:
            invalidate(uid)
        rows = await deliveries(pool,uid,now,lang)
    events = []
    for r in rows:
        sid = r["sbc_id"]
        base = (sid,r["bc_id"],uid,now)
        if click and click[0]==sid:
            events.append((*base,"click",click[2],json.dumps({"btn":click[1]})))
        if target or blocked:
            events.append((*base,"unsubscribe" if blocked else "action",target,"{}"))
        elif click and click[0]!=sid:
            events.append((*base,"action","other_post","{}"))
    if events:
        await pool.executemany("""INSERT INTO bc_events(sbc_id,bc_id,user_id,at,kind,target,meta)
            VALUES($1,$2,$3,$4,$5,$6,$7)""",events)
        for sid,_,_,_,kind,_,_ in events:
            if kind=="click":
                await pool.execute("""UPDATE scheduled_broadcasts SET stats=jsonb_set(stats,'{clicks}',
                    to_jsonb(coalesce((stats->>'clicks')::int,0)+1)) WHERE id=$1""",sid)


async def button(sid, idx, uid=None, token=None):
    if not (0<sid<2**63 and 0<=idx<24):
        return None
    row = await (await get_pool()).fetchrow("""SELECT s.buttons,b.user_id FROM scheduled_broadcasts s
        JOIN broadcast_sent b ON b.bc_id=s.bc_id WHERE s.id=$1 AND b.ok AND
        (b.user_id=$2 OR b.link_token=$3)""",sid,uid,token)
    if row:
        items = sum(unpack(row)["buttons"],[])
        if idx<len(items):
            return row["user_id"],items[idx]


async def capture(uid, target, now, lang=None, click=None, blocked=None, app=None):
    try:
        if app:
            sid, i = app
            found = await button(sid,i,uid=uid)
            if found and found[1]["type"]=="app":
                click = (sid,i,found[1]["value"])
        await track(uid,target,now,lang,click,blocked)
    except Exception:
        logging.warning("sbc: ошибка записи события",exc_info=True)


def record(uid,target,**kw):
    if len(_tasks)<512:
        task = asyncio.create_task(capture(uid,target,datetime.now(UTC),**kw))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)


async def redirect(request):
    sid, i = int(request.match_info["sid"]), int(request.match_info["i"])
    found = await button(sid,i,token=request.query.get("t",""))
    if not found or found[1]["type"]!="url":
        raise web.HTTPNotFound()
    uid,b = found
    if request.method=="GET":
        record(uid,"",click=(sid,i,b["value"]))
    raise web.HTTPFound(b["value"],headers={"Cache-Control":"no-store","Referrer-Policy":"no-referrer"})


def message_target(message):
    cmd = re.match(r"^/[A-Za-z0-9_]{1,32}(?=@|\s|$)",message.text or "")
    return cmd[0] if cmd else "message"


async def promo(cb, state, code):
    from db import check_promo_for_user, redeem_promo, is_blocked
    from config import SHOP_CATALOG
    uid = cb.from_user.id
    if await is_blocked(uid):
        return await cb.answer("Нет доступа",show_alert=True)
    ok,msg,p = await check_promo_for_user(code,uid)
    if ok and p["kind"]=="credits":
        ok,msg = await redeem_promo(code,uid)
    elif ok:
        key = p.get("service_key")
        if key:
            await state.update_data(**{f"shop_promo_{key}_{i}":code
                                       for i in range(len(SHOP_CATALOG.get(key,{}).get("plans",[])))})
        else:
            await state.update_data(promo_code=code)
        await cb.answer(f"Скидка {p['value']}% применена",show_alert=True)
        from handlers_shop import shop_service, menu_buy
        if key:
            return await shop_service(cb.model_copy(update={"data":"shop_svc:"+key}))
        return await menu_buy(cb)
    await cb.answer(msg[:195],show_alert=True)


async def middleware(handler,event,data):
    user = event.from_user
    if not user or user.is_bot:
        return await handler(event,data)
    if isinstance(event, CallbackQuery) and (event.data or "").startswith("bcc:"):
        match = re.fullmatch(r"bcc:(\d{1,19}):(\d{1,2})",event.data)
        if not match or match[1]=="0":
            return await event.answer("Предпросмотр без активации")
        sid, i = map(int,match.groups())
        found = await button(sid,i,uid=user.id)
        if not found or found[1]["type"] not in ("section","promo"):
            return await event.answer("Кнопка недоступна")
        b = found[1]
        is_promo = b["type"]=="promo"
        target = "promo" if is_promo else b["value"]
        record(user.id,target,lang=user.language_code,click=(sid,i,target))
        if is_promo:
            return await promo(event,data["state"],b["value"])
        if target not in SECTIONS:
            return await event.answer("Раздел недоступен")
        # Normal section handlers edit their source message. Keep the campaign intact.
        msg = await event.message.answer("Открываю…")
        event = event.model_copy(update={"data":target,"message":msg})
    else:
        try:
            action = (event.data or "callback")[:64] if isinstance(event,CallbackQuery) else message_target(event)
            record(user.id,action,lang=user.language_code)
        except Exception:
            logging.warning("sbc: пропущено событие")
    return await handler(event,data)


async def membership(event):
    if event.chat.type=="private":
        record(event.chat.id,"",blocked=event.new_chat_member.status in ("kicked","left"))


async def orders(pool, sid):
    # paid_at is the existing naive PostgreSQL local timestamp. Cast using the
    # same connection timezone that fk_orders uses for NOW().
    for kind,col in (("action","created_at"),("purchase","paid_at")):
        paid = kind=="purchase"
        await pool.execute(f"""INSERT INTO bc_events(sbc_id,bc_id,user_id,at,kind,target,meta,order_ref)
            SELECT b.sbc_id,b.bc_id,b.user_id,o.{col}::timestamptz,'{kind}',
                {'('+SERVICE+')' if paid else "'checkout:'||("+SERVICE+")"},
                jsonb_build_object('amount',o.amount_rub),o.order_id
            FROM scheduled_broadcasts s JOIN broadcast_sent b ON b.bc_id=s.bc_id
            JOIN fk_orders o ON o.user_id=b.user_id
            AND o.{col}>=b.at AND o.{col}<b.attribution_until
            WHERE s.id=$1 AND b.ok {"AND o.status='paid'" if paid else ""}
            ON CONFLICT DO NOTHING""",sid)


OPENED = ("view","card:","menu_","back_main","tab:","shop_svc:","es:","/start","gen:","vpn:")


async def totals(pool):
    """Свежие итоги всех рассылок одним запросом: для списка и сравнения.
    Полный отчёт считается только при открытии, поэтому сохранённые в stats цифры отстают."""
    rows = await pool.fetch("""WITH e AS (
            SELECT e.sbc_id,e.user_id,e.at,e.kind,e.target,e.meta FROM bc_events e
            JOIN scheduled_broadcasts s ON s.id=e.sbc_id
            WHERE s.summarized_at IS NULL AND NOT s.hidden AND e.kind IN ('click','action','purchase')),
        c AS (SELECT sbc_id,user_id,min(at) at FROM e WHERE kind='click' GROUP BY 1,2)
        SELECT e.sbc_id, count(*) FILTER (WHERE e.kind='click') clicks,
            count(DISTINCT e.user_id) FILTER (WHERE e.kind='click') clicked,
            count(DISTINCT e.user_id) FILTER (WHERE e.kind='action' AND EXISTS (
                SELECT 1 FROM unnest($1::text[]) p WHERE starts_with(e.target,p))) opened,
            count(DISTINCT e.user_id) FILTER (WHERE e.kind='purchase') paid,
            coalesce(sum((e.meta->>'amount')::numeric) FILTER (WHERE e.kind='purchase'),0)::float8 revenue,
            count(*) FILTER (WHERE e.kind='purchase' AND c.at<=e.at) after_click,
            coalesce(sum((e.meta->>'amount')::numeric) FILTER (WHERE e.kind='purchase' AND c.at<=e.at),0)::float8 after_revenue
        FROM e LEFT JOIN c USING (sbc_id,user_id) GROUP BY 1""", list(OPENED))
    return {r["sbc_id"]: {k: v for k, v in dict(r).items() if k != "sbc_id"} for r in rows}


def summarize(events, buttons):
    people, hours, delays = {}, {}, []
    clicks = [dict(text=b["text"],type=b["type"],count=0,unique=0) for b in sum(buttons,[])]
    stats = dict(ok=0,blocked=0,failed=0,clicks=0,clicked=0,opened=0,checkout=0,paid=0,
                 orders=0,revenue=0,after_click=0,organic=0,unsubscribe=0,
                 after_revenue=0,organic_revenue=0,button=0,self=0,none=0)
    start = min((r["at"] for r in events if r["kind"]=="delivered"),default=None)
    for row in events:  # sorted by at, click before associated action on ties
        e = unpack(row)
        uid,t,k,v = e["user_id"],e["at"],e["kind"],e["target"]
        p = people.setdefault(uid,dict(uid=uid,name=e.get("full_name"),username=e.get("username"),
            source="",timeline=[],seen=set(),delivered=None,first=None,opened=False,checkout=False,
            paid=False,unsub=False))
        i = e["meta"].get("btn")
        if k=="click":
            v = clicks[i]["text"]+" → "+v
        p["timeline"].append(dict(at=t,kind=k,target=v,amount=e["meta"].get("amount") if k=="purchase" else None))
        if k in ("failed","blocked"):
            stats[k]+=1
        if k=="delivered":
            stats["ok"]+=1
            p.update(delivered=t,source="none")
        if not p["delivered"]:
            continue
        hour = int((t-start).total_seconds()//3600)
        h = hours.setdefault(hour,[0,0,0])
        if k=="delivered":
            h[0]+=1
        if p["source"]=="none" and k in ("click","action"):
            p["source"] = "button" if k=="click" else "self"
            h[2]+=1
        if k=="click":
            h[1]+=1
            stats["clicks"]+=1
            clicks[i]["count"]+=1
            if i not in p["seen"]:
                clicks[i]["unique"]+=1
                p["seen"].add(i)
            if not p["first"]:
                p["first"]=p["timeline"][-1]
                delays.append((t-p["delivered"]).total_seconds())
                stats["clicked"]+=1
        elif k=="action":
            if v.startswith(OPENED):
                p["opened"]=True
            if v.startswith(("checkout:","pay:","shop_confirm:","buy:","shop_pay_","pay_fk:","gft:pay:")):
                p["checkout"]=True
        elif k=="purchase":
            amount = e["meta"]["amount"]
            p["paid"]=True
            stats["orders"]+=1
            stats["revenue"]+=amount
            stats["after_click" if p["first"] else "organic"]+=1
            stats["after_revenue" if p["first"] else "organic_revenue"]+=amount
        elif k=="unsubscribe" and not p["unsub"]:
            p["unsub"]=True
            stats["unsubscribe"]+=1
    for p in people.values():
        del p["seen"]
        if p["source"]:
            stats[p["source"]]+=1
        for key in ("opened","checkout","paid"):
            stats[key]+=int(p[key])
    stats.update(total=stats["ok"]+stats["blocked"]+stats["failed"],buttons=clicks,hours=hours,
        median=round(median(delays),1) if delays else None,
        average=round(stats["revenue"]/max(1,stats["orders"]),2),
        per_delivery=round(stats["revenue"]/max(1,stats["ok"]),2))
    return stats,list(people.values())


async def report(pool, d):
    sid = d["id"]
    if d.get("summarized_at"):
        return dict(stats=d["stats"],people=[],archived=True)
    await orders(pool,sid)
    events = await pool.fetch("""SELECT e.user_id,e.at,e.kind,e.target,e.meta,u.full_name,u.username
        FROM bc_events e LEFT JOIN users u ON u.user_id=e.user_id WHERE e.sbc_id=$1
        ORDER BY e.at,CASE e.kind WHEN 'delivered' THEN 0 WHEN 'click' THEN 1 ELSE 2 END,e.id""",sid)
    stats,people = await asyncio.to_thread(summarize,events,d["buttons"])
    # Never overwrite a newer click count while the report is being built.
    await pool.execute("""UPDATE scheduled_broadcasts SET stats=$2 WHERE id=$1 AND summarized_at IS NULL
        AND coalesce((stats->>'clicks')::int,0)<=$3""",sid,json.dumps(stats),stats["clicks"])
    return dict(stats=stats,people=people)


async def maintenance(pool):
    for row in await pool.fetch("""SELECT id,buttons,stats,started_at FROM scheduled_broadcasts
        WHERE bc_id IS NOT NULL AND summarized_at IS NULL AND status IN ('sent','failed','sending')"""):
        d = unpack(row)
        if d["started_at"]<datetime.now(UTC)-timedelta(days=180):
            data = await report(pool,d)
            await pool.execute("UPDATE scheduled_broadcasts SET stats=$2,summarized_at=now() WHERE id=$1",
                               d["id"],json.dumps(data["stats"]))
        elif d["started_at"]>datetime.now(UTC)-timedelta(days=31):
            await orders(pool,d["id"])
    await pool.execute("""DELETE FROM bc_events e USING scheduled_broadcasts s
        WHERE s.id=e.sbc_id AND s.summarized_at IS NOT NULL AND e.at<now()-interval '180 days'""")

