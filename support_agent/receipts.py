"""Private receipt parsing. The bank document is a lookup hint, never proof."""
import asyncio
import datetime as dt
from decimal import Decimal
import re
import threading

from .media_batch import MAX_FILE_BYTES
from .payment_case import notify_owner, receipt_amount_unverified
from .turn_rules import fixed

# PyMuPDF must not be used concurrently by the worker threads.
_PDF_LOCK = threading.Lock()
_MSK = dt.timezone(dt.timedelta(hours=3))
_AMOUNT = re.compile(r'(?i)(?:сумма(?:\s+(?:платежа|операции|перевода))?|итого|к оплате|amount|total)\s*[:₽-]?\s*'
                     r'(\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)([.,]\d{2})?(?![\d.,])')
_DATE = re.compile(r'(?<!\d)(\d{2}[./-]\d{2}[./-]\d{4}|\d{4}-\d\d-\d\d)(?!\d)')
_PURPOSE = re.compile(r'(?i)(?:назначение(?: платежа)?|описание|purpose|получатель)\s*[:\-]?\s*([^\n]{1,180})')
_REFERENCE = re.compile(r'(?i)(?:заказ\w*|order|(?:free\s*)?kassa|fk_intid|invoice)\s*[:#№-]*\s*(\d{3,20})\b')


def extract(text):
    amounts = {Decimal(re.sub(r'\s', '', n)+(p or '').replace(',', '.')) for n,p in _AMOUNT.findall(text)}
    dates = set()
    for raw in _DATE.findall(text):
        try:
            parts = list(map(int, re.split('[./-]', raw)))
            dates.add(dt.date(*(parts if len(raw.split('-')[0]) == 4 else parts[::-1])))
        except ValueError:
            continue
    purpose = _PURPOSE.search(text)
    refs = set(_REFERENCE.findall(text))
    if purpose:
        refs.update(re.findall(r'[#№]\s*(\d{3,20})\b', purpose[1]))
    return amounts, dates, refs, purpose[1] if purpose else ''


def pdf_fields(data):
    import pymupdf
    if not isinstance(data,bytes) or len(data)>MAX_FILE_BYTES or not data.startswith(b'%PDF-'):
        return None
    with _PDF_LOCK, pymupdf.open(stream=data, filetype='pdf') as doc:
        if doc.needs_pass or not 1 <= len(doc) <= 5:
            return None
        return extract('\n'.join(page.get_text()[:30000] for page in doc))


def matches(row, fields):
    amounts, dates, refs, purpose = fields
    if row.get('status')!='paid' or amounts != {row.get('amount_rub')}:
        return False
    try:
        paid = dt.datetime.fromisoformat(str(row.get('paid_at')))
        if dates != {(paid.astimezone(_MSK) if paid.tzinfo else paid).date()}:
            return False
    except ValueError:
        return False
    identifiers = {str(row.get('num')), str(row.get('fk_intid'))}
    if refs:
        return len(refs) == 1 and refs <= identifiers
    key = str(row.get('service_key') or '').split('_')[0].casefold()
    return bool(key and re.search(r'(?<!\w)' + re.escape(key) + r'(?!\w)', purpose.casefold()))


async def check(service, job, files, fields, context):
    lookup = {}
    refs = fields[2] if fields else set()
    number = next(iter(sorted(refs)), '')
    if fields and len(files)==1:
        try:
            if number:
                lookup = await service.shop.order_facts(job['uid'], {'untyped': number})
            else:
                lookup = await service.shop.facts(job['uid'])
        except Exception:
            lookup = {}
    if 'mid' in job and not service.store.still_current(job):
        return None
    rows = []
    if isinstance(lookup, dict) and lookup.get('orders_status') == 'available':
        rows = [r for r in lookup.get('orders') or [] if isinstance(r, dict) and matches(r, fields)]
    if len(rows)!=1:
        await notify_owner(service,job,number,lookup,None,files,False)
        return fixed('Чек получил. Александр сверит его с заказом и ответит здесь.', 'Чек требует ручной сверки.')
    row = rows[0]
    from .paid_notice import step_for_order
    kind, step = step_for_order(row, context.get('tariffs', []))
    if row.get('activation_status') in ('in_progress','code_consumed'):
        step = 'Если подписка не отображается, пришлите скриншот тарифа без личных данных.'
    elif kind=='chatgpt_auto' and row.get('activation_status')!='pending_window':
        step = 'Александр проверит возможность активации и ответит здесь.'
    if kind!='chatgpt_auto' or row.get('activation_status')!='pending_window':
        await notify_owner(service,job,str(row.get('num')),lookup,row,files,False)
    return fixed(f"Вижу оплату {row['amount_rub']} ₽ по заказу #{row['num']}.\n\n"+step,
                 'Сумма, дата и назначение сверены с оплаченным заказом.', verified_payment=True,
                 order_number=str(row.get('num')))


async def check_pdf(service, job, batch):
    files = [m for m in batch if m.get('kind') in ('document','photo')]
    fields = None
    if len(files)==1:
        try:
            data = await service.tg.download(files[0]['file_id'])
            fields = await asyncio.to_thread(pdf_fields,data)
        except Exception:
            pass
    return await check(service,job,files,fields,job['_context'])


async def check_photo(service, job, batch, reading, context):
    seen = str(reading.get('image_text') or '')
    amount = receipt_amount_unverified(reading)
    if not (amount or re.search(r'(?i)чек|квитанц|назначение платежа|receipt|сумма операции', seen+' '+context['burst'])):
        return
    files = [m for m in batch if m.get('kind')=='photo']
    fields = extract(seen)
    if amount:
        fields[0].add(amount)
    return await check(service,job,files,fields,context)
