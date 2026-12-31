"""Owner decisions shared by direct routes and the final delivery check."""
import re

from .owner_scenarios import _human, _promo, promo_reply, newyear_active

HUMAN = 'Понял, позову Александра, он ответит здесь.'
OUTAGE = 'Сейчас сбой активации. Обычно решается в течение часа. Активируем заказы по очереди.'
RECEIVED = 'Получил, передал Александру.'
UNCLEAR = 'Не расслышал голосовое, напишите, пожалуйста, текстом.'
VERIFY = ('Гарантии прохождения верификации Claude нет. Если аккаунт заблокировали сразу после успешной '
          'верификации, возвращаем плату за верификацию. Решение и сумму подтверждает Александр. '
          'За оформленную подписку возврата нет.')
ORDER = re.compile(r'(?i)актив|заказ|[#№]\s*\d{3,}|оплатил|оплачен|плат[её]ж|чек|списал|кнопк|оформлен|сколько ждать|когда будет|не пришл|не работает|статус')
TROUBLE = re.compile(r'(?i)оплатил|оплачен|купил|бонус|с курса|не (?:работ|откры|приш|могу|получ|актив|появ|отображ)|ошиб|жалоб|возврат|проблем|слетел|списал|бан\b|заблок|заказ\s*[№#\d]')
PRICE = re.compile(r'(?i)номинал\w*|скока стоит|цен[ауые]|поч[её]м\b|стоимост|сколько (?:за|стоит|будет|выйдет|руб)|прайс|тариф\w* (?:выбрать|лучше|подойд)|како\w+ (?:есть )?(?:тариф|план)|сравни|подбер|варианты|разниц\w* между|цены|по деньгам|price|how much|'
                   r'как(?:ие|ой|ая)\s+(?:\w+\s+){0,3}(?:тариф|план|вариант)|что\s+(?:по\s+)?тариф|чем\s+[^?.!\n]{0,60}(?:отлича|лучше)')
UNKNOWN = re.compile(r'(?i)\bwow\b|world of warcraft|battle[. ]?net|батл[. ]?нет|нет в каталоге|вне каталога|нестандартн\w+ (?:сервис|заказ)')
CLAUDE = re.compile(r'(?i)claude|клод')
BLOCKED = re.compile(r'(?i)блокир|\bбан|забан|не (?:прош|удал|получил)\w*.{0,20}верифик|верифик\w* не про')
ASK = r'(?:пришл\w*|напиш\w*|подскаж\w*|сообщ\w*|укаж\w*|отправ\w*|уточн\w*|нуж\w*|дайте)'


def fixed(text, topic, **flags):
    return {'reply': text, 'summary': topic, 'handoff': False, 'source_ids': [],
            'evidence': {'status': 'owner_policy', 'sources': [], 'reply_class': 'instruct',
                         'owner_approved_wording': True, 'owner_text_used': True, 'fixed_reply': True,
                         'diagnostic': topic, **flags}}


def human_requested(text):
    from .hard_routes import _CONFLICT, _ANGER
    return (_human(text) or _CONFLICT.search(text)
            or _ANGER.search(re.sub(r'(?i)верните|где (?:мои )?деньги|[!?]{3,}', '', text))
            or re.search(r'(?i)не спам\w*|отключи\w* бота|хватит (?:спам|бот)|не (?:пиши|отвечай).*бот|'
                         r'(?:позов|позва|можно живого|зовите|перевед|соедин|свяж|приглас|хочу|дайте|нужен)\w*.{0,30}(?:живого|оператор|человек|александр|сашу)|'
                         r'не (?:хочу|надо).{0,20}бот|бот.{0,10}замолчи|идиот|тупой бот|заткнись', text))


def price_allowed(context):
    burst = context.get('burst', '')
    from .hard_routes import _PRICE_Q
    from .shop_services import asked
    # 29.12.2026: «есим в турцию на 10 дней» is choosing a plan, the prices must stay in the answer.
    return bool(PRICE.search(burst) or _PRICE_Q.search(burst) or asked(burst)) and not (TROUBLE.search(burst) or UNKNOWN.search(burst))


def apple(context):
    from .apple_matching import amounts, nominal, region_codes
    text = context['burst']
    state = context.get('dialog_state') or {}
    if not re.search(r'(?i)apple\s*id|app\s*store|icloud|айклауд|эппл|аппстор', text) and state.get('service_id') != 'appstore':
        return
    if re.search(r'(?i)(?:смен|меня|поменя|измен).{0,24}(?:стран|регион)', text):
        return ('Для смены региона Apple ID дождитесь окончания активных подписок, потратьте остаток баланса '
                'и выйдите из группы «Семейный доступ». В настройках откройте своё имя → «Медиаматериалы и покупки» '
                '→ «Просмотреть» → «Страна или регион».')
    if not re.search(r'(?i)пополн|баланс|номинал|оплатить|хватит|на сколько|купить код', text) or TROUBLE.search(text):
        return
    codes = region_codes(text) or region_codes(str(state.get('region') or ''), stock=True)
    if len(codes) != 1:
        return
    rows = [r for r in context.get('nominals', []) if codes & region_codes(r['region'], stock=True)]
    wanted = amounts(text)
    if not rows or len(wanted) != 1:
        return
    value, unit = next(iter(wanted))
    candidates = []
    for row in rows:
        item = nominal(row['nominal'])
        if item and item[0] >= value and (item[1] == unit or {unit, item[1]} <= {'USD', '$'}):
            candidates.append((item[0], row['price'], row))
    if not candidates:
        return 'Подходящего номинала для этого региона сейчас не вижу. Александр поможет проверить варианты.'
    _, price, row = min(candidates, key=lambda x: x[:2])
    return (f"В @neirosetkaa_bot откройте «Каталог» → «App Store / iCloud» → {row['region']} → "
            f"{row['nominal']} за {price} ₽. Регион карты должен совпадать с регионом Apple ID. "
            'После оплаты откройте App Store → профиль → «Погасить подарочную карту или код» и введите код из бота.')


def _outside_catalog(text, context):
    from .fit_answer import _asked, _services
    if _asked(text,_services()) or re.search(r'(?i)unionpay|union pay|visa|master\s*card|paypal|payoneer|\bwise\b|western|swift|sepa|iphone|\bios\b|android|\bapp\b|приложени|esim|\bvps\b|\bvds\b|apple|icloud|app store|vpn|\bplus\b|новый аккаунт|steam|xbox|playstation|netflix|telegram|free.?kassa|codex|github|supergrok|grok|https?://',text):
        return False
    return not any(str(row.get('service') or '').casefold() in text.casefold() for row in context.get('tariffs', []))


def direct(context):
    """Resolve unambiguous policy questions before generation or any order action."""
    from .faq import usable_answer
    text = context.get('burst', '')
    history = ' '.join(str(m.get('text') or '') for m in context.get('history', [])[-6:])
    if human_requested(text):
        return fixed(HUMAN, 'Клиент просит личный ответ Александра.', wait_owner=True, urgent=True)
    if context.get('outage') and (ORDER.search(text) or _promo(text)):
        return fixed(OUTAGE, 'Сбой активации')
    if re.search(r'(?i)\b(?:super)?grok\b|грок', text):
        if re.search(r'(?i)кредит|пополн', text):
            if re.search(r'(?i)оплатил|оплачен|плат[её]ж.{0,30}внес', text):
                return fixed('Передам Александру вопрос о зачислении кредитов Grok.',
                             'Проверить оплаченное пополнение Grok.', owner_alert=True)
            return fixed('Уточните сумму пополнения, если ещё не указали её. Александр проверит возможность пополнения.',
                         'Уточнить пополнение Grok.', owner_alert=True)
        if re.search(r'(?i)оплатил|оплачен|плат[её]ж.{0,30}внес', text):
            return fixed('Александр проверит оплаченный заказ Grok. Если ещё не отправляли почту аккаунта, укажите её здесь.',
                         'Проверить ранее оплаченный Grok.', owner_alert=True)
    from .course_sheets import bonus_requested
    if bonus_requested(context) and CLAUDE.search(text+' '+history) and BLOCKED.search(text):
        return fixed('Если бонусную подписку Claude уже пробовали оформить и аккаунт заблокировали '
                     'или верификация не прошла, замены и возврата нет.', 'Бонус с курса')
    if CLAUDE.search(text+' '+history) and re.search(r'(?i)верифик', text+' '+history) and (
            BLOCKED.search(text) or re.search(r'(?i)гарант|100\s*%|точно пройд', text)):
        return fixed(VERIFY, 'Проверить условия возврата за верификацию Claude.', owner_alert=bool(BLOCKED.search(text)))
    if re.search(r'(?i)возврат|верн\w*.{0,20}(?:деньг|оплат)|вернуть', text) and re.search(
            r'(?i)активир|после оформ|уже оформ|ссылк.{0,25}верифик|начал.{0,20}верифик|условия возврата', text):
        return fixed(usable_answer('refund_terms'), 'Условия возврата')
    from .followup import priority, account_question
    choice = priority(context) or account_question(context)
    if choice:
        return choice
    if UNKNOWN.search(text) or (re.search(r'(?i)купить|оплатить|оформить|цена|сколько стоит',text) and
            re.search(r'(?i)\b[a-z]{4,}\b',text) and _outside_catalog(text, context)):
        return fixed(usable_answer('off_catalog'), 'Запрос вне каталога', owner_alert=True)
    if re.search(r'(?i)крупн\w+ (?:сумм|плат|заказ)|больш\w+ сумм|\b\d{2,3}[ \u00a0]?\d{3}\s*(?:₽|р\b|руб)|\d+\s*(?:тыс|к\b)', text) and re.search(r'(?i)плат|сбп|qr|куар|кьюар', text):
        message = 'Крупные суммы оплачиваются по СБП.'
        fail = bool(re.search(r'(?i)не (?:про|да|при|получ|работ)|ошиб|отклон|лимит|отказ', text))
        if fail:
            row = next((r for r in context.get('tariffs', []) if type(r.get('price')) is int and
                        re.search(r'(?i)частичн|дробн|\b100\s*(?:USD|\$)', r.get('plan','')) and
                        re.search(r'(?i)другой сервис|произвольн|индивидуальн|частичн', r.get('service','')+' '+r.get('plan',''))), None)
            message += ' Если QR не проходит, можно разбить оплату на несколько платежей.'
            if row:
                price = f"{row['price']:,}".replace(',', ' ')
                message += f" В каталоге есть «{row['service']}» — {row['plan']} за {price} ₽."
            message += ' Позову Александра, он соберёт заказ и подскажет, как оплатить остаток.'
        return fixed(message, 'Крупный платёж по СБП', owner_alert=fail)
    if not TROUBLE.search(text):
        if re.search(r'(?i)\b(?:super)?grok\b|грок', text) and not re.search(r'(?i)верс|модел', text):
            rows = [r for r in context.get('tariffs',[]) if 'cursor' in str(r.get('service','')).casefold()]
            from .turn_understanding import tariff_question
            details = tariff_question(rows) if rows and price_allowed(context) else 'Подобрать тариф под вашу задачу?'
            return fixed('Вместо Grok и SuperGrok рекомендую Cursor. '+details, 'Cursor',
                         turn_understanding={'service_id':'grok','suggested_service':'cursor'})
        if re.search(r'(?i)кредит', text) and re.search(r'(?i)chat\s*gpt|чат\s*гпт|гпт', text) \
                and not re.search(r'(?i)\bapi\b|\bапи\b|\b(?:pro|plus|go|про|плюс)\b', text):
            from .hard_routes import _asked_rows
            rows = [r for r in _asked_rows(text, context) if 'кредит' in str(r.get('service') or '').casefold()]
            price = (f"{rows[0]['plan']} — {rows[0]['price']} ₽.\n\n" if len(rows) == 1 else '')
            return fixed(price + usable_answer('chatgpt_credits'), 'Кредиты ChatGPT',
                         turn_understanding={'service_id':'chatgpt_credits'})
        if re.search(r'(?i)codex|кодекс', text) and re.search(r'(?i)вход|тариф|\bgo\b|плюс|отдельно|включ|доступен', text) and not re.search(r'(?i)установ|ошиб|как войти', text):
            details = usable_answer('codex')
            if re.search(r'(?i)приложен|браузер|расширен', text):
                details += ' Можно работать в браузере на chatgpt.com/codex или через расширение в VS Code.'
            if re.search(r'(?i)вечер|ночью|в какое время', text) and re.search(r'(?i)оплат', text):
                details += ' Оплатить в боте можно в любое время.'
            return fixed(details, 'Тариф для Codex')
    suggestion = apple(context)
    if suggestion:
        return fixed(suggestion, 'Пополнение Apple ID', owner_alert='Александр' in suggestion)
    if _promo(text):
        return fixed(promo_reply(text), 'Скидка по просьбе клиента')


_PICTURE = r'\b(?:скрин\w*|фото\w*|изображени\w*|сним(?:ок|к\w*)|картинк\w*)'
_DENIED = re.compile(
    rf'(?i)(?<!на )(?<!по ){_PICTURE}(?:\s+(?:у меня|здесь|в чате|пока|мне|так и|сейчас|всё ещё))*\s+'
    r'не (?:вижу|отобража\w*|видно|прикреп\w*|приш\w*|получи\w*|загруз\w*|открыв\w*)|'
    rf'не (?:вижу|видно|получил\w*|отобража\w*|загрузил\w*)(?:\s+(?:ваш\w*|здесь|сам\w*|пока|в чате|прикрепл[её]нн\w*))*\s+{_PICTURE}')
_RESEND = re.compile(rf'(?i)(?:пришлите|отправьте|продублируйте|скиньте|вышлите|пришл[её]те|можете прислать).{{0,42}}{_PICTURE}|'
                     rf'{_PICTURE}.{{0,24}}(?:пришлите|отправьте|продублируйте|скиньте|вышлите|прислать)')


def _screen_text(reply):
    """Remove a denial or duplicate request locally, keeping observations and new steps."""
    from .repeat_guard import sentences
    kept = []
    for part in sentences(reply):
        denial = _DENIED.search(part)
        if denial and not re.search(r'(?i)\b(?:на|по|в)\s+(?:\w+\s+){0,2}$', part[:denial.start()]):
            continue
        if _RESEND.search(part) and not re.search(r'(?i)\bесли\b|друг(?:ой|ого)|нов(?:ый|ого) (?:скрин|сним)|не (?:нужно|надо)', part):
            before = re.split(r'(?i)[,;:—]\s*(?:пожалуйста,?\s*)?(?=пришлите|отправьте|скиньте)', part)[0]
            if before != part and re.search(r'(?i)на (?:скрин|сним|фото)|вижу|откройте|проверьте', before):
                kept.append(before.rstrip() + '.')
            continue
        kept.append(part)
    return ''.join(kept).strip()


def clean(answer, context):
    """One final pass over all fragments, including rescued and direct replies."""
    if not answer:
        return answer
    from .playbook import dedupe
    from .repeat_guard import repair_lists, sentences, without_repeated_steps
    from .followup import order_for_turn, manual_step, problem, priority, account_question, continuation, focus_reply
    ev = answer.get('evidence') or {}
    burst = context.get('burst', '')
    reply = answer.get('reply', '')
    screen = context.get('has_screenshot') or context.get('images') or context.get('previous_screens')
    state = context.get('dialog_state') or {}
    known = state.get('collected') or {}
    history = '\n'.join(str(m.get('text') or '') for m in context.get('history', []) if m.get('role') in ('client','owner','assistant'))
    current = history + '\n' + burst
    has_order = (known.get('order_number') or ev.get('order_number') or
                 re.search(r'(?i)(?:#|№|заказ\w*\s*[:№#]?|(?:free\s*)?kassa\s*:?)\s*\d{3,}', current))
    has_email = (any(v for k,v in known.items() if 'email' in k or 'mail' in k) or
                 re.search(r'(?i)\[email скрыт\]|[\w.+-]+@[\w.-]+\.\w+',current))
    if context.get('outage') and not ev.get('wait_owner') and (ORDER.search(burst) or re.search(r'(?i)активац|промокод|NAVSEX|2\s*[-–—]\s*5 мин', reply)):
        return fixed(OUTAGE, 'Сбой активации', owner_alert=bool(ev.get('owner_alert')))
    order = order_for_turn(context)
    if not answer.get('handoff') and not any(ev.get(key) for key in (
            'fixed_reply', 'order_action', 'verified_payment', 'owner_step_ack', 'paid_notice', 'urgent', 'course_sheet')):
        choice = priority(context) or account_question(context)
        if not choice and screen and re.search(r'(?i)крупн|больш\w+ сумм', burst):
            choice = direct(context)
        choice = choice or manual_step(context, order) or problem(context, order, reply) or continuation(context, reply)
        if choice:
            answer, ev, reply = choice, choice['evidence'], choice['reply']
        else:
            reply = focus_reply(burst, reply)
    if screen and not ev.get('verified_payment'):
        stripped = _screen_text(reply)
        if stripped != reply.strip() and not re.sub(r'(?i)\b(?:здравствуйте|спасибо|понял|извините|пожалуйста|снимок получил)\b|\W|\d', '', stripped):
            return fixed('Снимок получил. Александр посмотрит его и подскажет, как действовать дальше.',
                         'Проверить уже полученное фото.', owner_alert=True)
        reply = stripped
    if not ev.get('order_action'):
        # A model guess or a forwarded notice is not an order status.
        owned = order_for_turn(context, reply)
        state_code = owned.get('state_code') if owned.get('paid') else ''
        claims = re.search(r'(?i)(?:активаци[яю]|заказ|проверка)\s*(?:[#№]\s*\d+)?\s+(?:по нему |уже |сейчас |находится )*'
                           r'(?:начал|запущ|ид[её]т|в процессе|в работе|в обработке)', reply)
        if claims and (ev.get('activation_status') or state_code) != 'in_progress':
            return fixed('Александр проверит статус заказа и ответит здесь.', 'Проверить статус заказа', owner_alert=True)
        if not ev.get('fixed_reply') and (
                re.search(r'(?i)(?:запрос|код|уведомление|push|пуш)(?: на подтверждение)?(?: 2fa)? (?:уже )?(?:отправлен|обновл[её]н|выслан|создан)', reply)
                or re.search(r'(?i)(?:проверка|активация).{0,40}(?:началась|запущена).{0,30}назад', reply)
                or state_code != 'manual_pending' and re.search(r'(?i)в ручном оформлении|оформление сейчас выполняет', reply)
                or state_code == 'manual_pending' and re.search(r'(?i)(?:проверка|активация|оформление).{0,65}минут', reply)
                or state_code != 'code_consumed' and re.search(r'(?i)(?<!если )подписка (?:уже )?активирована\b', reply)):
            return fixed('Передаю вопрос Александру. Он проверит, как продолжить.', 'Проверить этап оформления.', owner_alert=True)
        if not ev.get('verified_payment') and not state_code and re.search(
                r'(?i)(?<!не )вижу (?:вашу )?оплату|оплату вижу|заказ\s*(?:[#№]\s*\d+)?\s*(?:уже )?оплачен|'
                r'(?<!если )\b(?:оплата|плат[её]ж) (?:уже )?(?:прош[её]л|прошла|подтвержд[её]н[ао]?|получен[ао]?|принят[ао]?)\b', reply):
            return fixed('Александр сверит оплату и ответит здесь.', 'Проверить оплату заказа', owner_alert=True)
    named_code = re.search(r'(?i)\b(?:NAVSEX|NEWYEAR)\b', burst)
    if not (_promo(burst) or named_code) or context.get('outage'):
        reply = re.sub(r'(?im)[^.!?\n]*(?:\bNAVSEX\b|\bCHATIK10\b|\bNEWYEAR\b|промокод\w*\s*[:—-]?\s*(?-i:[A-Z0-9]{4,}))[^.!?\n]*[.!?]?', '', reply)
    elif re.search(r'(?i)чатик10|CHATIK10|промокод\w*\s*[:—-]?\s*(?!NAVSEX' + ('|NEWYEAR' if newyear_active() else '') + r')(?-i:[A-Z0-9]{4,})', reply):
        reply = promo_reply(burst)
    # A gift card's face value and its price are a single offer.
    prices = re.findall(r'(?i)\d[\d \u00a0]*\s*(?:₽|руб\w*)', reply)
    one_card = len(prices) == 2 and re.search(r'(?i)\d\s*(?:₽|руб\w*)\s*(?:, это|за|—|-)\s*\d',reply)
    if not price_allowed(context) and len(prices) >= 2 and not one_card and not ev.get('fixed_reply'):
        # Preserve the denominations for the selected region, quote only one example.
        cards = re.compile(r'(?im)^(\d+(?:[.,]\d+)?\s*(?:USD|EUR|RUB|TRY|KZT|GBP|INR|₽|\$)):\s*[\d ]+₽')
        if cards.search(reply) and not TROUBLE.search(burst) and not UNKNOWN.search(burst):
            first = cards.search(reply).start()
            reply = cards.sub(lambda match: match[0] if match.start() == first else match[1], reply)
        else:
            reply = '\n'.join(line for line in reply.splitlines() if not re.search(
                r'(?i)\d\s*(?:₽|руб)|есть такие варианты|какой тариф выбираете|цены из каталога', line))
            if TROUBLE.search(burst):
                reply = re.sub(r'(?im)^.*какой тариф оформить.*$', '', reply)
    # A negated statement («не оплачен», «оплату не вижу», «не прошла») is not payment evidence.
    paid = bool(re.search(r'(?i)(?<!не )вижу оплат|уч[её]л оплат|оплат[ау] (?:вижу|подтвержд|прошла)|заказ[^.\n]{0,32}(?<!не )(?<!не )оплачен', reply)) \
        and not re.search(r'(?i)не\s+оплачен|оплат\w*\s+(?:не|пока не|ещё не|еще не)\s+(?:вижу|видно|прошла|поступила|подтвержд)|не\s+вижу\s+оплат', reply)
    stop = bool(re.search(r'(?i)(?:повтор|заново|ещ[её] раз)[^.\n]{0,35}не (?:нужно|надо)|не (?:нужно|надо) повтор', reply))
    lines = []
    from .course_sheets import bonus_requested
    course = bonus_requested(context) or ev.get('course_sheet') or ev.get('course_start')
    for line in sentences(reply):
        if not course and re.search(r'(?i)бонусн\w+ (?:подписк|месяц)|бонус\w* (?:с |от |по )?курс|курс\w*.{0,45}бонус|'
                                    r'почт\w*.{0,45}(?:на курсе|обучени)|провер\w*.{0,30}бонус', line):
            continue
        if stop and re.search(r'(?i)(?:нажм|нажа|кнопк).{0,45}активир', line):
            continue
        if paid and re.search(r'(?i)'+ASK+r'.{0,60}чек', line):
            continue
        if has_order and re.search(r'(?i)'+ASK+r'.{0,65}(?:номер\s+(?:заказ|платеж|free|kassa)|№ заказа)', line):
            line = re.sub(r'(?i)(?:\bи\s+)?номер\s+(?:заказа|платежа|(?:free)?kassa)(?: из бота)?(?:\s*\([#№]\d+\))?(?:\s+(?:и|или)\s+|,\s*)?', '', line)
            if not re.search(r'(?i)скрин|причин|что именно|тариф|почт|чек|парол', line):
                continue
        if has_email and re.search(r'(?i)'+ASK+r'.{0,60}(?:почт[уы]|e-?mail)', line):
            line = re.sub(r'(?i)(?:адрес\s+)?(?:электронной\s+)?(?:почту|почты|e-?mail)\s+и\s+(?=пароль|код)', '', line)
            if re.search(r'(?i)почту|адрес почты|email',line) and not re.search(r'(?i)пароль|код',line):
                continue
        lines.append(line)
    reply = ''.join(lines)
    if not ev.get('wait_owner') and not ev.get('private_ack') and not answer.get('handoff'):
        reply = without_repeated_steps(reply, context.get('history') or [])
    reply = re.sub(r'(?i)в переданном мне списке', 'в каталоге', reply)
    reply = re.sub(r'\b(Lovable|Canva) Pro Pro\b', r'\1 Pro', reply)
    reply = re.sub(r'(?i)«?каталог»?\s*→\s*сервис\s*→\s*тариф','выберите нужную подписку в каталоге',reply)
    reply = re.sub(r'(?i)(?<![@/\w])[a-z][a-z0-9]*_[a-z0-9_]*\d[a-z0-9_]*\b', '', reply)
    paragraphs = {}
    for p in re.split(r'\n\s*\n', dedupe(reply)):
        if p.strip():
            paragraphs.setdefault(' '.join(p.casefold().split()).strip('.! '), p.strip())
    result = repair_lists('\n\n'.join(paragraphs.values()))
    if not result:
        return fixed('Передам Александру, он проверит и ответит здесь.', 'Проверить вопрос клиента.', owner_alert=True)
    return dict(answer, reply=result)
