"""Last check for all delivery paths, including owner templates and translations."""
import re
from decimal import Decimal

_NUMBER = r'(?:\d{1,3}(?:[ \xa0\u202f]\d{3})+|\d+)(?:[.,]\d+)?'
_CURRENCY = r'(?:₽|руб(?:лей|ля|ль)?\b|rub\b|р\b)'
_AMOUNT = re.compile(rf'(?i)(?<!\d)({_NUMBER})\s*{_CURRENCY}|(?:₽|\brub\b)\s*({_NUMBER})')
_PRICE = re.compile(r'(?i)сколько (?:стоит|будет стоить|выйдет)|\bпоч[её]м\b|\bцен[ауые]\b|стоимост|how much|\bprice\b')
_APPLE = re.compile(r'(?i)apple|app\s*store|icloud|эппл|аппл|айклауд|подарочн\w+ карт')
_FOREIGN = re.compile(r'(?i)(?:[$€]\s*\d|\d\s*(?:[$€]|usd\b|доллар|евро))')
# «стоит 2FA», «стоит 10–15 минут подождать» are not prices: the number must stand alone.
_BARE = re.compile(rf'(?i)\b(?:стоит|цена|стоимость|к оплате)\s*[:—-]?\s*({_NUMBER})(?![\d\w%]|\s*(?:[$€]|usd|доллар|евро|[–-]\s*\d|мин|час|дн|сек|раз|шт|устройств|аккаунт|%))')


def amounts(text):
    return {Decimal(re.sub(r'\s', '', a or b).replace(',', '.')) for a, b in _AMOUNT.findall(text)}


def guard(answer, context):
    from .turn_understanding import _allowed_prices, _context_prices
    from .turn_rules import fixed, TROUBLE
    from .hard_routes import _asked_rows
    text = answer.get('reply') or ''
    burst = context.get('burst') or ''
    tariffs = context.get('tariffs') or []
    nominals = context.get('nominals') or []
    packs = _context_prices(context)
    evidence = answer.get('evidence') or {}
    state = context.get('dialog_state') or {}
    turn = evidence.get('turn_understanding') or {}
    apple = bool(_APPLE.search(burst + ' ' + text) or turn.get('service_id') == 'appstore'
                 or state.get('service_id') == 'appstore' and not turn.get('service_id'))
    allowed = _allowed_prices(tariffs, nominals if apple else [], '', '', packs)
    # The client's own paid orders (with a promo code or coins) are facts, not sale prices.
    orders = (context.get('client_orders') or {}).get('orders') or []
    allowed |= {row.get('paid') for row in orders if type(row.get('paid')) is int}
    # A matched receipt confirms a past transaction, never a sale price.
    if evidence.get('verified_payment'):
        text = re.sub(r'^Вижу оплату [\d .,]+ ₽ по заказу #\d+\.', '', text)
    stated = amounts(text)
    stated.update(Decimal(re.sub(r'\s', '', value).replace(',', '.')) for value in _BARE.findall(text))
    from .shop_services import steam_faces
    faces = steam_faces(context, text)
    missing = bool(stated - allowed - faces)
    if _FOREIGN.search(text) and not apple:
        # Public site prices must be explicitly attributed. A dollar denomination
        # in a catalog plan is also valid, e.g. a prepaid balance top-up.
        foreign = text
        for row in tariffs:
            plan = str(row.get('plan') or '')
            if plan and _FOREIGN.search(plan):
                foreign = foreign.replace(plan, '')
        # Every foreign amount must be attributed to the official site in its own sentence.
        for sentence in re.split(r'(?<=[.!?\n])\s*', foreign):
            if _FOREIGN.search(sentence) and not re.search(r'(?i)официальн|official price', sentence):
                missing = True
    if _PRICE.search(burst) and not TROUBLE.search(burst) and not evidence.get('wait_owner'):
        # A fixed Grok recommendation explicitly names the alternative product.
        suggested = evidence.get('fixed_reply') and turn.get('suggested_service') == 'cursor'
        # «А на месяц сколько?» continues the service already under discussion.
        topic = ' '.join(str(x or '') for x in (turn.get('service_id'), state.get('service_key'), state.get('service_id')))
        rows = _asked_rows('Cursor' if suggested else burst, context) or (
            _asked_rows(burst + ' ' + topic, context) if topic.strip() else [])
        if rows and stated:
            own = {r['price'] for r in rows}
            missing |= bool(stated - own - faces)
            # «Пополнение на 1000 ₽» without the real price is not an answer to «сколько выйдет».
            missing |= bool(faces and len(rows) == 1 and not stated & own)
        # A clarifying question without any amount («Какой тариф выбираете?») is fine.
        clarifying = not stated and text.rstrip().endswith('?')
        if not rows and not clarifying and (stated or not evidence.get('owner_alert')):
            generation = packs and re.search(r'(?i)генерац|монет|кредит', burst)
            from .shop_services import asked, prices as service_prices
            services = asked(burst + ' ' + topic + ' ' + text) and service_prices(context.get('shop_services'))
            generic = stated and re.fullmatch(r'(?i)\s*(?:сколько стоит|какая цена|how much)[?.! ]*', burst)
            if not (apple and nominals) and not generation and not services and not generic:
                missing = True
    if missing:
        if context.get('stale_catalog'):
            return dict(fixed('Стоимость уточнит Александр.', 'Не удалось обновить каталог.',
                              owner_alert=True, stale_price_hold=True), handoff=True)
        return fixed('Стоимость уточнит Александр. Передам ему ваш вопрос.',
                     'Нет подтверждённой цены в текущем каталоге.', owner_alert=True)
    return answer
