"""Первое касание и отчёт по дате регистрации пользователя."""
import re
from datetime import datetime
from decimal import Decimal

TAG = re.compile(r"[a-z0-9_-]{1,40}")


def parse_start(param: str) -> tuple[int | None, str | None]:
    if param.startswith("ref_"):
        try:
            return int(param[4:]), None
        except ValueError:
            pass
    if param.startswith("src_") and TAG.fullmatch(param[4:]):
        return None, param[4:]
    return None, None


def source_fields(body):
    tag = body.get("tag")
    if not isinstance(tag, str) or not TAG.fullmatch(tag):
        raise ValueError("Метка должна содержать от 1 до 40 символов a–z, 0–9, _ или -")
    title = (body.get("title") or "").strip() or tag
    note = (body.get("note") or "").strip()
    if len(title) > 120 or len(note) > 1000 or "\0" in title + note:
        raise ValueError("Проверьте название и заметку")
    cost = str(body.get("cost_rub", 0)).strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,12}(\.[0-9]{1,2})?", cost):
        raise ValueError("Укажите расходы в рублях с точностью до копеек")
    return tag, title, Decimal(cost), note


def _boundary(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo:
            return dt
    except ValueError:
        pass
    raise ValueError("Проверьте дату и часовой пояс")


# users.created_at и payments.created_at — локальные TIMESTAMP базы.
# Границы приходят с устройства в UTC. Повторы считаем отдельно от оплат.
_COHORT = """
    SELECT user_id, created_at,
           CASE WHEN source IS NULL AND referred_by IS NOT NULL THEN ':ref' ELSE source END AS tag
    FROM users
    WHERE ($1::timestamptz IS NULL OR created_at >= $1::timestamptz::timestamp)
      AND ($2::timestamptz IS NULL OR created_at < $2::timestamptz::timestamp)
"""
# Рублёвые оплаты — из fk_orders со статусом paid: туда пишется каждая
# подтверждённая оплата, возвраты (refunded) и отмены в сумму не попадают.
# payments пишется «по возможности», поэтому её не используем. Покупки за
# монетки (amount_rub=0) оплатой не считаем. Stars — из stars_payments.
REPORT_SQL = f"""
    WITH cohort AS ({_COHORT}), paid AS (
        SELECT user_id, coalesce(paid_at, created_at) AS paid_at,
               amount_rub AS rub, 0 AS stars
        FROM fk_orders WHERE status='paid' AND amount_rub > 0
        UNION ALL
        SELECT user_id, created_at::timestamp, 0, 1
        FROM stars_payments
    )
    SELECT u.tag, COUNT(DISTINCT u.user_id) AS users,
           COUNT(DISTINCT p.user_id) AS payers, COUNT(p.user_id) AS orders,
           COALESCE(SUM(p.stars),0) AS stars,
           COALESCE(SUM(p.rub),0) AS revenue,
           COALESCE(SUM(p.rub) FILTER (WHERE p.paid_at >= u.created_at
               AND p.paid_at < u.created_at + INTERVAL '30 days'),0) AS revenue30,
           COALESCE(SUM(p.rub) FILTER (WHERE p.paid_at >= u.created_at
               AND p.paid_at < u.created_at + INTERVAL '60 days'),0) AS revenue60
    FROM cohort u LEFT JOIN paid p ON p.user_id=u.user_id
    GROUP BY u.tag
"""
TOUCH_SQL = f"""
    WITH cohort AS ({_COHORT})
    SELECT e.data AS tag, COUNT(*) AS touches
    FROM events e JOIN cohort u ON u.user_id=e.user_id
    WHERE e.kind='src_touch' GROUP BY e.data
"""


async def report(pool, body):
    start, end = _boundary(body.get("from")), _boundary(body.get("until"))
    if start and end and start >= end:
        raise ValueError("Начало периода позже конца")
    sources = {r["tag"]: dict(r) for r in await pool.fetch("SELECT * FROM traffic_sources")}
    totals = {r["tag"]: r for r in await pool.fetch(REPORT_SQL, start, end)}
    touches = {r["tag"]: r["touches"] for r in await pool.fetch(TOUCH_SQL, start, end)}
    tags = (sources.keys() | totals.keys() | touches.keys()) - {None, ":ref"}
    rows = []
    for tag in sorted(tags) + [None, ":ref"]:
        source = sources.get(tag, {})
        counts = totals.get(tag, {})
        cost = source.get("cost_rub", 0)
        users, payers = counts.get("users", 0), counts.get("payers", 0)
        orders, stars = counts.get("orders", 0), counts.get("stars", 0)
        revenue = counts.get("revenue", 0)
        rows.append(dict(
            tag=tag if tag != ":ref" else None,
            title={None: "Без метки", ":ref": "Реферальные"}.get(tag, source.get("title", tag)),
            registered=bool(source), cost_rub=str(cost), note=source.get("note", ""),
            created_at=source.get("created_at"), touches=touches.get(tag, 0),
            users=users, payers=payers, orders=orders, stars=stars, revenue=revenue,
            revenue30=counts.get("revenue30", 0), revenue60=counts.get("revenue60", 0),
            conversion=round(100 * payers / users, 2) if users else None,
            average=round(revenue / (orders - stars), 2) if orders > stars else None,
            cac=float(round(cost / payers, 2)) if source and payers else None,
        ))
    return rows
