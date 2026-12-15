"""Last check for all delivery paths, including owner templates and translations."""
import re
from decimal import Decimal

_NUMBER = r'(?:\d{1,3}(?:[ \xa0\u202f]\d{3})+|\d+)(?:[.,]\d+)?'
_CURRENCY = r'(?:₽|руб(?:лей|ля|ль)?\b|rub\b|р\b)'
_AMOUNT = re.compile(rf'(?i)(?<!\d)({_NUMBER})\s*{_CURRENCY}|(?:₽|\brub\b)\s*({_NUMBER})')
_PRICE = re.compile(r'(?i)сколько (?:стоит|будет стоить|выйдет)|\bпоч[её]м\b|\bцен[ауые]\b|стоимост|how much|\bprice\b')
_APPLE = re.compile(r'(?i)apple|app\s*store|icloud|эппл|аппл|айклауд|подарочн\w+ карт')
_FOREIGN = re.compile(r'(?i)(?:[$€]\s*\d|\d\s*(?:[$€]|usd\b|доллар|евро))')
_BARE = re.compile(rf'(?i)\b(?:стоит|цена|стоимость|к оплате)\s*[:—-]?\s*({_NUMBER})(?!\d|\s*(?:[$€]|usd|доллар|евро))')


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
    # A matched receipt confirms a past transaction, never a sale price.
    if evidence.get('verified_payment'):
        text = re.sub(r'^Вижу оплату [\d .,]+ ₽ по заказу #\d+\.', '', text)
    stated = amounts(text)
    stated.update(Decimal(re.sub(r'\s', '', value).replace(',', '.')) for value in _BARE.findall(text))
    missing = bool(stated - allowed)
    if _FOREIGN.search(text) and not apple:
        # Public site prices must be explicitly attributed. A dollar denomination
        # in a catalog plan is also valid, e.g. a prepaid balance top-up.
        foreign = text
        for row in tariffs:
            plan = str(row.get('plan') or '')
            if plan and _FOREIGN.search(plan):
                foreign = foreign.replace(plan, '')
        if _FOREIGN.search(foreign) and not re.search(r'(?i)официальн|official price', foreign):
            missing = True
    if _PRICE.search(burst) and not TROUBLE.search(burst) and not evidence.get('wait_owner'):
        # A fixed Grok recommendation explicitly names the alternative product.
        suggested = evidence.get('fixed_reply') and turn.get('suggested_service') == 'cursor'
        rows = _asked_rows('Cursor' if suggested else burst, context)
        if rows and stated:
            missing |= bool(stated - {r['price'] for r in rows})
        if not rows and (stated or not evidence.get('owner_alert')):
            generation = packs and re.search(r'(?i)генерац|монет|кредит', burst)
            generic = stated and re.fullmatch(r'(?i)\s*(?:сколько стоит|какая цена|how much)[?.! ]*', burst)
            if not (apple and nominals) and not generation and not generic:
                missing = True
    if missing:
        if context.get('stale_catalog'):
            return dict(fixed('Стоимость уточнит Александр.', 'Не удалось обновить каталог.',
                              owner_alert=True, stale_price_hold=True), handoff=True)
        return fixed('Стоимость уточнит Александр. Передам ему ваш вопрос.',
                     'Нет подтверждённой цены в текущем каталоге.', owner_alert=True)
    return answer
