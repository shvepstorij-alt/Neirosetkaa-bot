"""Paid VPS jobs. One durable step per transaction, replayable after a restart."""
import json
import logging

import gift_orders as gifts
import gift_vps as vps
from astravps import AstraError, client
from db import add_coins


async def refund(conn, row, done, reason, code=None):
    oid = row["fk_order_id"]
    # Each accepted month belongs to the customer even if a later charge fails.
    amount = row["price_rub"] - row["price_rub"] * done // row["quantity"]
    if done:
        reason += f" Успешно продлено на {done} мес."
    refunded = await conn.fetchrow(
        "UPDATE giftapi_orders SET status='refunded',updated_at=NOW(),completed_at=NOW(), "
        "refund_json=$2,error_msg=$3,admin_notified_at=NULL,next_retry_at=NOW()+INTERVAL '2 minutes' "
        "WHERE fk_order_id=$1 AND status='processing' RETURNING *",
        oid, json.dumps(dict(method="coins", coins=amount, code=code)), reason)
    if refunded:
        if not await conn.fetchval("SELECT 1 FROM users WHERE user_id=$1 FOR UPDATE", row["user_id"]):
            raise ValueError("Покупатель не найден.")
        await add_coins(row["user_id"], amount, reason=f"Возврат {oid}", conn=conn)
        await conn.execute("UPDATE fk_orders SET fulfilled_at=NOW() WHERE order_id=$1", oid)
        await conn.execute("UPDATE astravps_servers SET status='refunded',password=NULL WHERE order_id=$1", oid)
    return refunded


async def submit(row, fields, done):
    oid = row["fk_order_id"]
    if row["product"] == "vps":
        return await client.create({k: fields[k] for k in ("idx", "location", "os", "period", "addons")
                                    if k in fields}, oid)
    key = oid if done == 0 else f"{oid}-{done + 1}"
    # Old orders may already have submitted a bodyless POST with this key.
    if "expected_total_kopecks" in fields:
        return await client.action(fields["server_id"], "renew",
                                   {"expected_total_kopecks": fields["expected_total_kopecks"]}, key=key)
    return await client.action(fields["server_id"], "renew", key=key)


def matches_operation(data, sid, state):
    op = data.get("operation") or {}
    ids = (state.get("operation_id"), data.get("operation_id"), op.get("id"))
    return (data.get("request_correlated") is not False
            and all(value == sid for value in (data.get("id", sid), data.get("service_id", sid),
                                                 op.get("service_id", sid)))
            and len({str(value) for value in ids if value is not None}) <= 1)


async def addon_step(conn, row, fields, state):
    sid, action = fields["server_id"], fields["addon"]
    oid = row["fk_order_id"]
    server = await vps.owned(conn, row["user_id"], sid, lock=True)
    ip = action in ("change-ip", "add-ip")
    delay = 3 if action.startswith("ipv6/") else 5
    polling = False
    try:
        if action == "backups" and (state.get("accepted") or state.get("uncertain")):
            polling = True
            data = await client.option(sid, "backups")
        elif state.get("status_url"):
            polling = True
            data = await client.operation(state["status_url"], sid=sid)
        elif ip and (state.get("accepted") or state.get("uncertain")):
            polling = True
            operation_id = state.get("operation_id") if action == "change-ip" and not state.get("lookup_by_key") else None
            data = await client.option_status(sid, action, operation_id=operation_id, request_key=oid)
        elif action.startswith("ipv6/") and state.get("operation_id"):
            polling = True
            data = await client.option_status(sid, "ipv6", operation_id=state["operation_id"])
        else:
            # Includes requires_review: only an identical POST reconciles an upgrade.
            data = await client.change(sid, action, oid, fields["args"])
    except AstraError as exc:
        delay = max(30, exc.retry)
        if exc.refunded and exc.code != "idempotency_conflict" and matches_operation(exc.operation, sid, state):
            return await refund(conn, row, 0, "Поставщик отменил операцию."), None
        if exc.unknown or exc.refunded or exc.code == "idempotency_conflict":
            return await schedule(conn, row, sid, state, delay, "Нужна сверка с Astra VPS.")
        if polling:
            if ip and exc.status == 404 and exc.code == "operation_not_found":
                if state.pop("status_url", None) or (state.get("operation_id") and not state.get("lookup_by_key")):
                    state["lookup_by_key"] = True
                elif not state.get("accepted"):
                    state.pop("uncertain", None)
        elif not state.get("accepted") and (
                exc.status == 402 or exc.code in ("unsupported_guest", "network_reconciliation_required")
                or (not state.get("uncertain") and exc.status in (400, 401, 404, 409, 422))):
            return await refund(conn, row, 0, str(exc), exc.status), exc.status
        elif ip or exc.status not in (429, 503):
            state["uncertain"] = True
        return await schedule(conn, row, sid, state, delay)

    delay = max(delay, int(data.get("retry_after") or 0))
    op = data.get("operation") or {}
    status = op.get("status") or data.get("status")
    op_id = data.get("operation_id") or op.get("id")
    if not matches_operation(data, sid, state) or data.get("outcome_unknown"):
        return await schedule(conn, row, sid, state, delay, "Проверь номер операции.")
    if op_id:
        state["operation_id"] = str(op_id)
    if action != "upgrade" and data.get("status_url"):
        state["status_url"] = data["status_url"]
    if data.get("refunded") is True or op.get("refunded") is True or status == "refunded":
        return await refund(conn, row, 0, "Поставщик отменил операцию."), None
    if data.get("accepted") is False:
        return await schedule(conn, row, sid, state, delay, "Нет подтверждения операции.")
    state["accepted"] = True
    state["status"] = status or ("pending" if data.get("pending") else None)
    if status in ("cancelled", "failed", "needs_reconciliation") or (
            data.get("support_required") and status not in ("paused", "requires_review")):
        return await schedule(conn, row, sid, state, delay, "Нужно проверить возврат Astra VPS.")
    if status == "paused":
        # Keep polling the accepted operation.
        delay = max(delay, 60)
    if action == "backups":
        complete = polling and status == "active" and not data.get("pending")
    else:
        complete = (status == "completed" and not data.get("pending")
                    and data.get("completed") is not False and op.get("completed") is not False)
    if not complete:
        return await schedule(conn, row, sid, state, delay)
    args = fields["args"] or {}
    new_ip = (data.get("current_ip") or data.get("new_ip") or op.get("new")) if action == "change-ip" else None
    await conn.execute("UPDATE astravps_servers SET refresh_at=CASE WHEN $5 THEN refresh_at ELSE NOW() END, cpu=COALESCE($2,cpu), "
                       "ram=COALESCE($3,ram), ip=COALESCE($4,ip) WHERE server_id=$1",
                       sid, args.get("cpu"), args.get("ram"), new_ip, server["power_status"] in vps.TRANSITIONS)
    await vps.record(conn, sid, action, oid)
    return await finish(conn, oid)


async def step(conn, row):
    uid, oid = row["user_id"], row["fk_order_id"]
    fields = json.loads(row["fields_json"])
    state = json.loads(row["delivery_json"] or "{}")
    if row["product"] == "vps_addon":
        return await addon_step(conn, row, fields, state)
    done = state.get("months", 0)
    renew = row["product"] == "vps_renew"
    sid = fields.get("server_id") or state.get("server_id")
    writing = done < row["quantity"] if renew else not sid
    if renew:
        current = await vps.owned(conn, uid, sid, lock=True)
    elif sid:
        # Serialize the snapshot with webhook and manual refreshes.
        await conn.fetchval("SELECT server_id FROM astravps_servers WHERE server_id=$1 FOR UPDATE", sid)
    status_url = state.get("status_url")
    delay = 5
    review = None
    try:
        if status_url:
            result = await client.operation(status_url, sid=sid)
            # The operation envelope takes precedence over a server snapshot.
            data = result if renew else {**(result.get("server") or {}), **result}
            delay = max(delay, int(result.get("retry_after") or 0))
        else:
            data = await submit(row, fields, done) if writing else await client.server(sid)
    except AstraError as exc:
        if (exc.refunded and exc.code != "idempotency_conflict" and (not renew or writing)
                and matches_operation(exc.operation, sid, state)):
            return await refund(conn, row, done, "Поставщик отменил операцию."), None
        if exc.unknown or exc.refunded or exc.code == "idempotency_conflict":
            review = "Требуется сверка операции."
        elif status_url and exc.status == 404:
            state.pop("status_url", None)
        elif writing and not status_url and exc.status in (400, 401, 402, 404, 409, 422) and not state.get("accepted") and (
                not state.get("uncertain") or exc.status == 402 or exc.code in
                ("no capacity in location", "invalid_os", "os_unavailable", "windows_requires_2cpu_4gb_30gb")):
            return await refund(conn, row, done, str(exc), exc.status), exc.status
        elif writing:
            state["uncertain"] = True
        delay = max(30, exc.retry)
    else:
        delay = max(delay, int(data.get("retry_after") or 0))
        # GET /servers/{id}.operation_status describes creation, never a renewal.
        op = None if renew and not writing else data.get("operation_status") or data.get("status")
        nested = (data.get("operation") or {}) if renew and writing else {}
        op = nested.get("status") or op
        if (sid and (not renew or writing) and not matches_operation(data, sid, state)) or data.get("outcome_unknown"):
            return await schedule(conn, row, sid, state, delay, "Проверь номер операции.")
        op_id = data.get("operation_id") or nested.get("id")
        if op_id:
            state["operation_id"] = str(op_id)
        if (not renew or writing) and (op == "refunded" or data.get("refunded") is True
                                      or nested.get("refunded") is True):
            return await refund(conn, row, done, "Поставщик отменил операцию."), None
        if op == "needs_reconciliation" or (data.get("support_required") and op != "paused"):
            review = "Нужна сверка с поддержкой Astra VPS."
        elif status_url and not renew:
            if op in ("completed", "active") or data.get("completed") is True:
                state.pop("status_url", None)
                delay = int(result.get("retry_after") or data.get("retry_after") or 0)
        elif writing and renew:
            if op in ("cancelled", "failed"):
                review = "Нужно проверить возврат Astra VPS."
            elif data.get("pending") or op in ("running", "queued", "provisioning", "retry", "paused", "requires_review"):
                state["accepted"] = True
                state["status"] = op or "pending"
                if data.get("status_url"):
                    state["status_url"] = data["status_url"]
            elif (data.get("completed") is not False and nested.get("completed") is not False
                  and data.get("accepted") is not False
                  and (op == "completed" or data.get("completed") is True or
                       (not status_url and not data.get("status_url") and data.get("ok") is True
                        and op in (None, "active")))):
                state.pop("status_url", None)
                state.pop("uncertain", None)
                state.pop("accepted", None)
                state.pop("operation_id", None)
                state.pop("status", None)
                state["months"] = done + 1
                await vps.record(conn, sid, "renew", oid)
                if current["power_status"] not in vps.TRANSITIONS:
                    await conn.execute("UPDATE astravps_servers SET refresh_at=NOW() WHERE server_id=$1", sid)
                delay = max(0, int(data.get("retry_after") or 0))
            elif data.get("status_url"):
                state.update(status_url=data["status_url"], accepted=True)
            elif not status_url:
                review = "Нет подтверждения продления Astra VPS."
        elif writing:
            sid = data.get("id")
            if type(sid) is int and 0 < sid < 2**63:
                state["server_id"] = sid
                if data.get("status_url"):
                    state["status_url"] = data["status_url"]
                await conn.execute(
                    "INSERT INTO astravps_servers(server_id,uid,order_id,location,idx,os,period,cpu,ram,disk,"
                    "status,card_msg) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'provisioning',$11)",
                    sid, uid, oid, *(fields[k] for k in ("location", "idx", "os", "period", *vps.RESOURCES)),
                    fields["card"].get("msg"))
                await vps.record(conn, sid, "create", oid)
            else:
                state["uncertain"] = True
        else:
            if data.get("id") != sid:
                raise AstraError()
            server = await vps.save_server(conn, sid, data, current if renew else None)
            if server and (renew or (data.get("status") == "active" and
                                    all(server[k] for k in ("ip", "protocol", "port", "login", "password"))
                                    and op in ("completed", "active"))):
                if not renew:
                    await conn.execute("UPDATE astravps_servers SET status='active' WHERE server_id=$1", sid)
                return await finish(conn, oid)
    return await schedule(conn, row, sid, state, delay, review)


async def finish(conn, oid):
    result = await conn.fetchrow(
        "UPDATE giftapi_orders SET status='completed',updated_at=NOW(),completed_at=NOW(),admin_notified_at=NULL,"
        "next_retry_at=NOW()+INTERVAL '2 minutes' "
        "WHERE fk_order_id=$1 AND status='processing' RETURNING *", oid)
    await conn.execute("UPDATE fk_orders SET fulfilled_at=NOW() WHERE order_id=$1", oid)
    return result, None


async def schedule(conn, row, sid, state, delay, review=None):
    oid = row["fk_order_id"]
    # Large OS templates can take more than 200 seconds. Keep collecting in
    # the background, slowing down before handing a stalled job to the owner.
    if row["attempts"] >= 36:
        delay = max(delay, 30)
    # A queued or paused purchase may be cancelled and refunded hours later.
    # Slow down and alert the owner, but keep tracking the original operation.
    tracking = state.get("accepted") and (state.get("status_url") or state.get("status") in
               ("queued", "running", "retry", "paused", "requires_review", "pending", "submitting"))
    if tracking and row["attempts"] >= 156:
        delay = max(delay, 300)
    if review or (row["attempts"] >= 156 and not tracking):
        updated = await conn.fetchrow(
            "UPDATE giftapi_orders SET status='needs_review',admin_notified_at=NULL,error_msg=$2,delivery_json=$3,updated_at=NOW() "
            "WHERE fk_order_id=$1 RETURNING *", oid,
            (review or "Долгое ожидание.") + " Операция " + state.get("operation_id", str(sid or oid)),
            json.dumps(state))
        return updated, None
    await conn.execute("UPDATE giftapi_orders SET delivery_json=$2,attempts=attempts+1,updated_at=NOW(),"
                       "next_retry_at=clock_timestamp()+$3*INTERVAL '1 second' WHERE fk_order_id=$1",
                       oid, json.dumps(state), delay)
    return None, None


async def advance(pool, oid):
    alert = None
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow(
            "SELECT g.* FROM giftapi_orders g JOIN fk_orders f ON f.order_id=g.fk_order_id "
            "WHERE g.fk_order_id=$1 AND g.product IN ('vps','vps_renew','vps_addon') AND g.status='processing' "
            "AND f.status='paid' AND f.user_id=g.user_id AND g.price_rub=f.amount_rub+COALESCE(f.coins_spent,0) "
            "AND g.next_retry_at<=NOW() FOR UPDATE OF g SKIP LOCKED", oid)
        if not row:
            return
        result, code = await step(conn, row)
        if not result and not row.get("admin_notified_at"):
            alert = await conn.fetchrow(
                "UPDATE giftapi_orders SET admin_notified_at=NOW() WHERE fk_order_id=$1 "
                "AND status='processing' AND (delivery_json->>'status'='paused' OR attempts>=156) "
                "RETURNING delivery_json->>'operation_id' AS operation_id, fields_json->>'server_id' AS sid", oid)
    if not result:
        if alert:
            if not await gifts.notify(gifts.ADMIN_ID, f"⚠️ Astra VPS · {oid} · VPS #{alert['sid']} · "
                                      f"Нужна сверка операции {alert['operation_id'] or oid}. Опрос продолжается.\n"
                                      f"{await gifts.order_info(oid)}"):
                await pool.execute("UPDATE giftapi_orders SET admin_notified_at=NULL WHERE fk_order_id=$1 "
                                   "AND status='processing'", oid)
        return
    if result["status"] == "needs_review":
        return await gifts.manual_card(result)
    await notify_result(pool, result, code)


async def notify_low_balance(pool, detail=""):
    # Share one hourly limit across simultaneous quotes, paid jobs and restarts.
    claimed = await pool.fetchval(
        "INSERT INTO settings(key,value) VALUES('astravps:balance_alert_at',"
        "FLOOR(EXTRACT(EPOCH FROM NOW()))::bigint::text) "
        "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value "
        "WHERE CASE WHEN settings.value ~ '^[0-9]{1,12}$' "
        "THEN settings.value::bigint <= FLOOR(EXTRACT(EPOCH FROM NOW()))::bigint - 3600 ELSE TRUE END "
        "RETURNING value")
    if not claimed:
        return True
    sent = await gifts.notify(gifts.ADMIN_ID, "⚠️ Пополни баланс Astra VPS." + detail)
    if not sent:
        await pool.execute("DELETE FROM settings WHERE key='astravps:balance_alert_at' AND value=$1", claimed)
    return sent


async def notify_result(pool, result, code=None):
    if result["status"] == "completed":
        return await gifts.complete(result)
    oid = result["fk_order_id"]
    info = json.loads(result["refund_json"])
    coins = info["coins"]
    if not result.get("delivered_at") and await gifts.client_card(
            result, "↩️ Возврат на баланс", result["error_msg"],
            f"Зачислено {coins} монеток. Повторно платить не нужно."):
        await pool.execute("UPDATE giftapi_orders SET delivered_at=NOW() WHERE fk_order_id=$1", oid)
    if not result.get("admin_notified_at"):
        # Order refunds are always reported; only the generic balance warning is throttled.
        reason = "Пополни баланс Astra VPS." if (code or info.get("code")) == 402 else result["error_msg"]
        if await gifts.notify(gifts.ADMIN_ID, f"⚠️ Astra VPS · {oid} · {reason} Возврат {coins} монеток.\n"
                                                 f"{await gifts.order_info(oid)}"):
            await pool.execute("UPDATE giftapi_orders SET admin_notified_at=NOW() WHERE fk_order_id=$1", oid)


async def poll(pool):
    rows = await pool.fetch(
        "SELECT fk_order_id,status FROM giftapi_orders WHERE product IN ('vps','vps_renew','vps_addon') "
        "AND status IN ('processing','paid') AND next_retry_at<=NOW() ORDER BY next_retry_at LIMIT 20")
    for row in rows:
        try:
            if row["status"] == "paid":
                await gifts.giftapi_fulfill_after_payment(row["fk_order_id"])
            else:
                await advance(pool, row["fk_order_id"])
        except Exception as exc:
            logging.warning("VPS order %s: %s", row["fk_order_id"], type(exc).__name__)
    # Crash between committing fulfillment/refund and notifying Telegram.
    # Retry only notifications, never re-enter the financial operation.
    notices = await pool.fetch(
        "UPDATE giftapi_orders SET next_retry_at=NOW()+INTERVAL '1 hour' WHERE id IN ("
        "SELECT id FROM giftapi_orders WHERE product IN ('vps','vps_renew','vps_addon') "
        "AND completed_at>NOW()-INTERVAL '1 day' AND next_retry_at<=NOW() AND "
        "((status='completed' AND delivered_at IS NULL) OR (status='refunded' AND refund_json ? 'code' "
        "AND (delivered_at IS NULL OR admin_notified_at IS NULL))) "
        "ORDER BY next_retry_at LIMIT 20 FOR UPDATE SKIP LOCKED) RETURNING *")
    for row in notices:
        try:
            await notify_result(pool, row)
        except Exception as exc:
            logging.warning("VPS notification %s: %s", row["fk_order_id"], type(exc).__name__)


async def sync_server(pool, sid, event=None):
    async with pool.acquire() as conn, conn.transaction():
        if event and not await conn.fetchval(
                "UPDATE astravps_events SET handled_at=NOW() WHERE id=$1 AND handled_at IS NULL RETURNING 1",
                event["id"]):
            return
        row = await conn.fetchrow("SELECT * FROM astravps_servers WHERE server_id=$1 FOR UPDATE", sid)
        if not row or row["status"] in ("deleted", "refunded"):
            return
        if row["status"] == "pending_delete":
            updated = await vps.mark_deleted(conn, sid, await client.delete(sid))
        else:
            updated = await vps.save_server(conn, sid, await client.server(sid), row)
        if event:
            await vps.record(conn, sid, event["event"])
    from handlers_vps import refresh_card
    await refresh_card(updated)
    if event and event["event"] in ("server.ip_changed", "server.expiry_changed"):
        value = ("IP · " + str(updated["ip"]) if event["event"] == "server.ip_changed" else
                 "срок аренды до " + str(updated["expires_at"])[:10])
        await gifts.notify(row["uid"], f"Изменения VPS #{sid} · {value}")


async def refresh(pool):
    # Commit expiry before any supplier call can fail and roll back a sync.
    await pool.execute(
        "UPDATE astravps_servers SET power_status=NULL WHERE power_status=ANY($1::text[]) AND refresh_at<=NOW()",
        list(vps.TRANSITIONS))
    events = await pool.fetch(
        "UPDATE astravps_events SET next_retry_at=NOW()+INTERVAL '1 minute' WHERE id IN "
        "(SELECT id FROM astravps_events WHERE handled_at IS NULL AND next_retry_at<=NOW() "
        "ORDER BY next_retry_at LIMIT 20 FOR UPDATE SKIP LOCKED) RETURNING *")
    rows = await pool.fetch(
        "UPDATE astravps_servers SET refresh_at=CASE WHEN power_status=ANY($1::text[]) THEN refresh_at "
        "ELSE NOW()+INTERVAL '1 minute' END WHERE refresh_at<=NOW() RETURNING server_id", list(vps.TRANSITIONS))
    for r in [*events, *rows]:
        try:
            await sync_server(pool, r["server_id"], r if "event" in r else None)
        except Exception as exc:
            logging.warning("VPS refresh %s: %s", r["server_id"], type(exc).__name__)


async def remind(pool):
    from handlers_vps import renewal_keyboard
    for days in (3, 1):
        field = f"reminded_{days}"
        rows = await pool.fetch(
            f"SELECT * FROM astravps_servers WHERE status='active' AND {field} IS DISTINCT FROM expires_at "
            f"AND expires_at>NOW()+INTERVAL '{1 if days == 3 else 0} day' "
            f"AND expires_at<=NOW()+INTERVAL '{days} days'")
        for row in rows:
            sid, expiry = row["server_id"], row["expires_at"]
            claimed = await pool.fetchval(
                f"UPDATE astravps_servers SET {field}=$2 WHERE server_id=$1 AND expires_at=$2 "
                f"AND status='active' AND {field} IS DISTINCT FROM $2 RETURNING 1", sid, expiry)
            if claimed and not await gifts.notify(
                    row["uid"], f"VPS #{sid} · аренда заканчивается {expiry:%d.%m.%Y в %H:%M} UTC.",
                    reply_markup=renewal_keyboard(sid)):
                await pool.execute(f"UPDATE astravps_servers SET {field}=NULL WHERE server_id=$1 AND {field}=$2",
                                   sid, expiry)
