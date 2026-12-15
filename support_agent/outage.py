"""Two independent activation signals, one persistent owner notification."""
import asyncio
import logging
import re
import time

_THRESHOLD = 5
_WINDOW = 30 * 60
_COOLDOWN = 3600
_FAILURE = re.compile(
    r'(?is)(?:заказ|активац\w*).{0,65}(?:на (?:ручн\w+ )?проверк|проверяется)|проверка активации|'
    r'не (?:могу|можем|получа\w*|удал\w*|уда[её]тся).{0,30}активир|'
    r'не активир(?:у[ею]тся|овал[аои]?сь)|(?:сбой|ошибк\w*|завис\w*|не работа\w*).{0,35}(?:активац|активир)|'
    r'(?:активац\w*|активировать).{0,40}(?:не (?:работа|про[хш]|запуска|уда|срабат|начина|получ|могу)|завис|ошиб|сбой|застрял)'
)


def affected_clients(store, now):
    rows = store.db.execute("""SELECT c.uid,m.text FROM messages m JOIN chats c ON c.id=m.chat
        WHERE m.role='client' AND m.at BETWEEN ? AND ? AND c.mode!='off'""", (now - _WINDOW, now))
    return len({row['uid'] for row in rows if _FAILURE.search(row['text'] or '')})


async def check(service, now=None):
    store = service.store
    now = time.time() if now is None else now

    def muted():
        return (store.get('activation_outage') == '1' or
                now - float(store.get('activation_alert_at')) < _COOLDOWN)

    if muted():
        return False
    clients = affected_clients(store, now)
    if clients >= _THRESHOLD:
        reason = f'За 30 минут обратились {clients} разных клиентов.'
    else:
        pending = await service.shop.unactivated_count()
        if pending < _THRESHOLD:
            return False
        reason = f'Более 15 минут без активации остаются оплаченные заказы ({pending}).'
    with store.transaction():
        if muted():
            return False
        last = store.get('activation_alert_at')
        store.put('activation_alert_at', now)
    try:
        await service.owner_message(
            'Похоже на сбой активации — включить режим сбоя?\n' + reason,
            reply_markup={'inline_keyboard': [[{'text': 'Включить режим сбоя', 'callback_data': 'outage:on'}]]})
    except Exception:
        store.put('activation_alert_at', last)
        raise
    return True


async def monitor(service):
    while True:
        try:
            await check(service)
        except Exception as exc:
            logging.warning('Activation monitor failed: %s', type(exc).__name__)
        await asyncio.sleep(30)
