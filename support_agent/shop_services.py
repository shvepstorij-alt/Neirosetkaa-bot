"""New shop sections (eSIM, VPS, Stars, Premium, Steam): validated export and what the model may see.

Fixed-price items arrive as ordinary catalogue rows. eSIM and VPS have hundreds of plans, so the
model gets only the directions the client talks about. Availability always comes from the live shop.
"""
import re

NAMES = {'stars': 'Telegram Stars', 'premium': 'Telegram Premium', 'steam': 'Пополнение Steam',
         'esim': 'eSIM для поездок', 'vps': 'Аренда серверов VPS',
         'learning': 'Обучение'}
TOPICS = {'telegram_stars': 'stars', 'telegram_premium_buy': 'premium', 'steam_topup': 'steam',
          'esim_travel': 'esim', 'vps_rent': 'vps'}
SECTION_TOPICS = {*TOPICS, 'esim_phone'}
UNAVAILABLE = 'Сейчас раздел «%s» временно недоступен. Передам ваш вопрос Александру.'
_STATUS = ('available', 'off', 'read_error')
_ESIM = re.compile(r'(?i)(?<![a-zа-яё])(?:e-?sim|[её]?[ие]?сим(?:к[аиуео]\w*)?|сим-?карт\w*)(?![a-zа-яё])|роуминг|'
                   r'(?:интернет|связь)\w*\s+(?:за\s+границ|в\s+поездк|в\s+путешеств|в\s+роуминг)')
_VPS = re.compile(r'(?i)(?<![a-z])(?:vps|vds)(?![a-z])|(?<![а-яё])(?:впс|вдс)(?![а-яё])|хостинг(?!\w*\s+(?:приложен|код))|'
                  r'(?:аренд\w*|виртуальн\w*|свой|купить|нужен)\s+сервер\w*|'
                  # «сервер в Нидерландах сколько стоит», but not «сервер в VPN»
                  r'сервер\w*\s+в\s+(?!впн|прилож|настро|браузер|бот)[а-яё]{4,}(?=[^.?!\n]*(?:сколько|цен[аыу]|сто[ия]т|поч[её]м))')
_LEARN = re.compile(r'(?i)раздел\w*\s+[«"]?обучени|(?:обучени\w*|курс(?!ор)\w*|урок\w*)\s+(?:есть\s+)?(?:в\s+(?:\w+\s+)?бот|у\s+вас)|'
                    r'(?:купить|пройти|стоит|стоят|стоимост\w*|цен\w*|какие|есть\s+ли|есть|будут|про)\s+(?:\w+\s+){0,3}?(?:курс(?!ор)\w*|обучени\w*|урок\w*)|'
                    r'(?:научи\w*|обучаете|учите|обучиться)[^.!?\n]{0,30}(?:нейросет|промпт|(?<![а-яё])ии(?![а-яё]))|'
                    r'(?:курс(?!ор)\w*|урок\w*|обучени\w*)\s+по\s+(?:нейросет|ии(?![а-яё])|промпт|видео|сайт)')
_NOT_LEARN = re.compile(r'(?i)бонус|подарочн|подписк|куратор|положен|полага|доллар|валют|рубл|зарубежн|иностранн|udemy|coursera|https?://|'
                        r'\bвип\b|\bvip\b|(?:с|со|после|на)\s+(?:вашего\s+)?курса|(?:уч[уа]сь|прохожу|прош[её]л|прошла|купил\w*|оплатил\w*)')
_PLACES = {'AE': ('оаэ', 'эмират', 'дубай', 'дубае', 'абу-даби'), 'US': ('сша', 'америк'), 'GB': ('англи', 'лондон', 'британи'),
           'TH': ('тайланд', 'таиланд', 'тай', 'пхукет', 'паттай', 'бангкок'), 'TR': ('турци', 'стамбул', 'антал'),
           'ID': ('бали', 'индонези'), 'EG': ('египет', 'египт', 'хургад', 'шарм'), 'KR': ('коре',),
           'CN': ('китай', 'китае', 'китая'), 'EU': ('европ', 'шенген'), 'GLOBAL': ('весь мир', 'по миру', 'глобальн', 'несколько стран')}


def _int(value, low=0, high=10 ** 7):
    return value if type(value) is int and low <= value <= high else None


def _clean_esim(raw):
    directions = []
    for item in (raw.get('directions') or [])[:400]:
        plans = []
        for p in (item.get('plans') or [])[:24]:
            price, days = _int(p.get('price_rub'), 1), _int(p.get('days'), 1, 3650)
            gb = p.get('gb')
            if price is None or days is None or not (gb is None or type(gb) in (int, float) and 0 < gb < 10 ** 5):
                continue
            plans.append({'gb': gb if gb is not None else 'безлимит', 'days': days, 'price_rub': price,
                          'minutes': _int(p.get('minutes')) or 0, 'sms': _int(p.get('sms')) or 0,
                          'can_renew': p.get('can_renew') is True})
        if plans:
            directions.append({'code': str(item.get('code') or '')[:20], 'name': str(item.get('name') or '')[:80], 'plans': plans})
    return {'directions': directions}


def _clean_vps(raw):
    locations = []
    for item in (raw.get('locations') or [])[:30]:
        plans = [{k: p[k] for k in ('cpu', 'ram_gb', 'disk_gb', 'price_rub')} for p in (item.get('plans') or [])[:8]
                 if all(type(p.get(k)) in (int, float) and p[k] > 0 for k in ('cpu', 'ram_gb', 'disk_gb'))
                 and _int(p.get('price_rub'), 1)]
        if plans:
            locations.append({'name': str(item.get('name') or '')[:80], 'plans': plans})
    return {'locations': locations, 'months': [m for m in raw.get('months') or [] if _int(m, 1, 36)]}


def _clean_learning(raw):
    courses = []
    for item in (raw.get('courses') or [])[:12]:
        row = {'title': str(item.get('title') or '')[:100], 'about': str(item.get('about') or '')[:600],
               'status': item.get('status') if item.get('status') in ('on_sale', 'soon', 'paused') else 'paused',
               'lessons': _int(item.get('lessons')) or 0, 'free_lessons': _int(item.get('free_lessons')) or 0}
        if row['status'] == 'on_sale':
            row['tariffs'] = [{'name': str(t.get('name') or '')[:80], 'about': str(t.get('about') or '')[:300], 'price_rub': t['price_rub']}
                              for t in (item.get('tariffs') or [])[:4] if _int(t.get('price_rub'), 1)]
        courses.append(row)
    return {'courses': courses}


def clean(raw):
    """Untrusted export → only known fields. A broken part never hides the others."""
    result = {}
    for key in NAMES:
        part = raw.get(key) if isinstance(raw, dict) else None
        status = part.get('status') if isinstance(part, dict) else None
        row = {'status': status if status in _STATUS else 'not_connected'}
        if status == 'available':
            try:
                if key == 'esim':
                    row.update(_clean_esim(part))
                elif key == 'vps':
                    row.update(_clean_vps(part))
                elif key == 'learning':
                    row.update(_clean_learning(part))
                elif key == 'steam':
                    low, high = _int(part.get('min_rub'), 1), _int(part.get('max_rub'), 1)
                    if low and high:
                        row.update(min_rub=low, max_rub=high)
            except (TypeError, ValueError, KeyError, AttributeError):
                row = {'status': 'read_error'}
        result[key] = row
    return result


def _mentioned(direction, text):
    name = direction['name'].casefold().replace('ё', 'е')
    stems = list(_PLACES.get(direction['code'], ()))
    if len(name) >= 5:
        stems.append(name[:-1])
    elif name:
        stems.append(name)
    return any(re.search(r'(?<![а-яa-z])' + re.escape(stem.replace('ё', 'е')) + (r'(?![а-яa-z])' if len(stem) <= 3 else ''), text)
               for stem in stems)


def for_context(facts, burst, window=()):
    """Status of every section, plus prices only for what this conversation is about."""
    data = (facts or {}).get('shop_services')
    if not isinstance(data, dict):
        return {}
    recent = [str(row.get('text') or '') for row in list(window or ())[-6:] if isinstance(row, dict)]
    text = ' '.join([*recent, str(burst or '')])
    flat = text.casefold().replace('ё', 'е')
    result = {key: {'name': NAMES[key], 'status': (data.get(key) or {}).get('status', 'not_connected')} for key in NAMES}
    steam = data.get('steam') or {}
    if steam.get('min_rub'):
        result['steam'].update(min_rub=steam['min_rub'], max_rub=steam['max_rub'])
    esim = data.get('esim') or {}
    named = [d for d in esim.get('directions') or [] if _mentioned(d, flat)][:4]
    # «Нужен интернет в Турции на неделю» is an eSIM question without the word itself.
    if esim.get('directions') and (_ESIM.search(text) or named and re.search(r'(?i)интернет|связь|симк', text)):
        found = named
        result['esim']['directions'] = found
        result['esim']['directions_total'] = len(esim['directions'])
        if not found:
            result['esim']['note'] = 'Клиент не назвал страну из списка: спроси, куда и на сколько дней он едет. Цен не называй.'
    vps = data.get('vps') or {}
    if vps.get('locations') and _VPS.search(text):
        result['vps'].update(locations=vps['locations'], months=vps.get('months') or [])
    learning = data.get('learning') or {}
    if learning.get('courses') and _LEARN.search(text):
        result['learning']['courses'] = learning['courses']
    return result


def bot_learning(text):
    """A question about the bot's own courses, not about the bonus subscription for course students."""
    text = str(text or '')
    return bool(_LEARN.search(text)) and not _NOT_LEARN.search(text)


_WHERE = {'stars': '«Каталог» → «Telegram Stars»', 'premium': '«Каталог» → «Telegram Premium»',
          'steam': '«Каталог» → «Пополнить Steam»', 'esim': '«Связь и путешествия»', 'vps': '«Аренда серверов VPS»'}
_GENERIC_PAY = re.compile(r'(?i)(?:оплатить|оформить)\s+можно\s+в\s+боте\s+@neirosetkaa_bot:\s+в\s+«Каталоге»\s+выберите\s+нужную\s+подписку[^.\n]*\.?'
                          r'(?:\s*После\s+оплаты[^.\n]*\.?)?')
_BUY_BLOCK = re.compile(r'(?m)^Оформить подписку можно в нашем боте @neirosetkaa_bot:\n(?:[ ]*\d+\.[^\n]*\n)*(?:После оплаты бот подскажет следующий шаг[^\n]*)?')
_GENERIC_STEPS = re.compile(r'(?im)^как\s+оформить:[ ]*\n(?:[ ]*\d+\.[^\n]*(?:\n|$))+')


_CARD = re.compile(r'(?im)^[ ]*1\.\s*Откройте\s+бота[^\n]*\n(?:[ ]*\d+\.[^\n]*(?:\n|$))+')
_OPTIONS = re.compile(r'(?m)^Есть такие варианты:\n(?:•[^\n]*\n?)+\s*(?:Напишите, какой тариф оформить\.)?')


def section_of(text):
    """The only new section the client talks about, otherwise ''."""
    text = str(text or '')
    found = [key for key, hit in (
        ('stars', re.search(r'(?i)зв[её]зд\w*|\bstars\b|старс', text)),
        ('premium', re.search(r'(?i)(?:телеграм\w*|telegram|тг|tg)\s*-?\s*прем|telegram\s*premium', text)),
        ('steam', re.search(r'(?i)(?<![a-zа-яё])(?:steam|стим(?:а|е|у|ом)?)(?![a-zа-яё])', text)
         and not re.search(r'(?i)гифт|gift|подарочн', text)),
        ('esim', _ESIM.search(text)), ('vps', _VPS.search(text))) if hit]
    return found[0] if len(found) == 1 else ''


def right_way_to_pay(reply, burst):
    """General «выберите подписку в каталоге, потом напишите сюда» is wrong for sections with automatic delivery."""
    reply = re.sub(r'(GTA 6)\s+GTA 6\s*[-—]\s*', r'\1 — ', str(reply or ''))  # the plan name repeats the game
    section = section_of(burst) or (section_of(reply) if '₽' in reply else '')
    if not section:
        return reply
    block = _BUY_BLOCK.search(reply)
    rest = _GENERIC_PAY.sub('', _CARD.sub('', _GENERIC_STEPS.sub('', _BUY_BLOCK.sub('', reply))))
    rest = re.sub(r'(?im)^как\s+оформить:\s*$', '', rest)
    if '₽' in rest.split('Есть такие варианты:')[0]:
        rest = _OPTIONS.sub('', rest)  # the asked tariff is already named with its price
    kept = []
    for part in re.split(r'\n[ \t]*\n', rest):
        core = re.sub(r'(?i)^\s*после\s+оплаты:\s*(?=перед\s+оплатой)', '', part).strip()
        if core and not any(core.casefold() in old.casefold() for old in kept):
            kept.append(core)
    rest = '\n\n'.join(kept)
    if rest == reply.strip() or not (block or _GENERIC_PAY.search(reply) or _GENERIC_STEPS.search(reply) or _CARD.search(reply)):
        return rest or reply
    rest = re.sub(r'\n[ \t]*\n\s*', '\n\n', rest).strip()
    if _WHERE[section].split(' → ')[-1] in rest:
        return rest
    return (rest + '\n\nОформить: @neirosetkaa_bot → ' + _WHERE[section] + ', оплата по СБП или картой «Мир».').strip()


_STANDS = re.compile(r'(?i)(?:где\s+|реально\s+|физически\s+|действительно\s+|точно\s+|сам\w*\s+)?сто[ия]т(?=\s+(?:в|во|на|там|именно|реально|физически|действительно|точно)(?![а-яё])|\s*[?.!]|\s*$)')


def vps_price(reply, context):
    """«Сервер в Польше, 4 ГБ, сколько?» always gets the live monthly price, whatever the draft said."""
    burst = str((context or {}).get('burst') or '')
    # «сервер реально стоит в Швейцарии?» is about the place, not about the price
    burst = _STANDS.sub(' ', burst) if not re.search(r'(?i)сколько|поч[её]м|₽|руб', burst) else burst
    vps = ((context or {}).get('shop_services') or {}).get('vps') or {}
    if vps.get('status') != 'available' or not _VPS.search(burst) or not re.search(r'(?i)сколько|цен[аыу]|сто[ия]т|поч[её]м', burst):
        return reply
    flat = burst.casefold().replace('ё', 'е')
    names = lambda row: re.sub(r'[^а-яa-z ]+', '', str(row.get('name') or '').casefold().replace('ё', 'е')).strip()
    places = [row for row in vps.get('locations') or [] if len(names(row)) >= 4 and names(row)[:-1] in flat]
    if len(places) != 1:
        return reply
    plans = [p for p in places[0].get('plans') or [] if type(p.get('price_rub')) is int]
    said = re.sub(r'(?<=\d)[\s\xa0\u202f](?=\d{3})', '', reply)
    if not plans or any(str(p['price_rub']) in said for p in plans):
        return reply
    ram = re.search(r'(?i)(\d+)\s*(?:гб|gb|гиг\w*)', burst)
    picked = [p for p in plans if ram and p.get('ram_gb') == int(ram[1])] or plans
    title = re.sub(r'[^А-Яа-яЁёA-Za-z ]+', '', str(places[0]['name'])).strip()
    lines = '\n'.join(f"• {p['ram_gb']} ГБ RAM, {p['cpu']} CPU, диск {p['disk_gb']} ГБ — {p['price_rub']} ₽ в месяц" for p in picked)
    rest = [part for part in re.split(r'\n[ \t]*\n', reply)
            if re.search(r'(?i)esim', part) or not re.search(r'(?i)vps|сервер', part)]
    term = '\n\nСрок на выбор: 1, 3, 6 или 12 месяцев. Итог за срок бот покажет перед оплатой.'
    head = [part for part in rest if re.search(r'(?i)esim', part)]
    tail = [part for part in rest if part not in head and not re.search(r'(?i)о\s+каком\s+сервисе|какой\s+сервис\s+нужен', part)]
    return '\n\n'.join([*head, f'VPS, {title}:\n{lines}{term}', *tail]).strip()


def guard(answer, context):
    """A section switched off in the shop is never sold by a ready-made FAQ answer."""
    evidence = (answer or {}).get('evidence') or {}
    topic = str((evidence.get('turn_understanding') or {}).get('owner_topic') or '')
    key = TOPICS.get(topic)
    if key and (((context or {}).get('shop_services') or {}).get(key) or {}).get('status') == 'off':
        return dict(answer, reply=UNAVAILABLE % NAMES[key], evidence=dict(evidence, owner_alert=True))
    if answer and answer.get('reply'):
        reply = answer['reply'] if answer.get('handoff') else vps_price(answer['reply'], context)
        reply = right_way_to_pay(reply, (context or {}).get('burst'))
        if reply != answer['reply']:
            return dict(answer, reply=reply)
    return answer


def keeps_draft(topic, reply):
    """In a new section the model answers by live data («какой тариф», «подойдёт ли iPhone 11»):
    the general FAQ text must not replace that answer unless the draft asks for access data."""
    reply = str(reply or '').strip()
    asks = [s for s in re.split(r'(?<=[.!?\n])', reply) if re.search(r'(?i)парол|токен|cookie|резервн\w*\s+код', s)
            and not re.search(r'(?i)не\s+(?:нуж|треб|понадоб|присыл|пришл|сообщ)', s)]
    return topic in SECTION_TOPICS and len(reply) >= 40 and not asks


def narrow(rows, burst):
    """«500 звёзд» is not Premium, «стим на 1000» is one row."""
    burst = str(burst or '')
    stars, premium = re.search(r'(?i)зв[её]зд|\bstars\b|старс', burst), re.search(r'(?i)прем|premium', burst)
    def name(row): return str(row.get('service') or '').casefold()
    if stars and not premium:
        rows = [r for r in rows if name(r) != 'telegram premium']
    elif premium and not stars:
        rows = [r for r in rows if name(r) != 'telegram stars']
        if re.search(r'(?i)(?:на|за)\s+год(?![а-яё])|годов|12\s*мес', burst):
            rows = [r for r in rows if name(r) != 'telegram premium' or '12' in str(r.get('plan') or '')]
    numbers = {re.sub(r'\D', '', n) for n in re.findall(r'\d{1,3}(?:[ \xa0]\d{3})+|\d+', burst)}
    exact = [r for r in rows if name(r) in ('telegram stars', 'пополнение steam')
             and re.sub(r'\D', '', str(r.get('plan') or '')) in numbers]
    if exact:
        return exact
    # Balance packs and games: «teora на 19 евро», «openrouter на 10 долларов», «1000 кредитов», «gta 6 турция ultimate».
    def first(row): return re.sub(r'\D', '', (re.match(r'\s*\d[\d ]*', str(row.get('plan') or '')) or [''])[0])
    packs = [r for r in rows if re.search(r'(?i)^(?:teora|openrouter|пополнение кредитов|icloud)', str(r.get('service') or '')) and first(r) in numbers]
    if packs:
        return packs
    games = [r for r in rows if name(r).startswith('gta')]
    if games:
        flat = burst.casefold()
        for keys in ((('турц', 'турция'), ('украин', 'ukraine'), ('сша', 'сша'), ('америк', 'сша'), ('польш', 'польша'), ('зеланд', 'зеландия')),
                     (('ultimate', 'ultimate'), ('ультим', 'ultimate'), ('standard', 'standard'), ('стандарт', 'standard'))):
            wanted = {plan for word, plan in keys if word in flat}
            games = [r for r in games if any(w in str(r.get('plan') or '').casefold() for w in wanted)] or games if wanted else games
        return games
    return rows


_LATE = re.compile(r'(?i)не\s+(?:приш\w*|появ\w*|дош\w*|зачисл\w*|получил\w*|поступ\w*|выда\w*|подключ\w*)|(?:где|нет)\s+(?:мои\s+)?(?:зв[её]зд|деньг|премиум)|до\s+сих\s+пор')
_BOUGHT = re.compile(r'(?i)купил\w*|оплатил\w*|заказал\w*|оформ(?:ил|лял)\w*|пополнил\w*|закинул\w*|прошл[оа]')
_OTHER_PREMIUM = re.compile(r'(?i)freepik|фрипик|youtube|ютуб|cursor|курсор|spotify|спотиф|cap\s*cut|капкат')


def esim_and_server(burst, context):
    """«eSIM для Грузии на неделю и сервер в Нидерландах, сколько вместе?»: both live price lists in one answer."""
    text = str(burst or '')
    data = (context or {}).get('shop_services') or {}
    places = [d for d in (data.get('esim') or {}).get('directions') or [] if _mentioned(d, text.casefold().replace('ё', 'е'))]
    if not (_ESIM.search(text) and _VPS.search(text) and re.search(r'(?i)сколько|цен[аыу]|сто[ия]т|поч[её]м', text)):
        return ''
    server = vps_price('', context)
    for place in places:
        days = re.search(r'(\d+)\s*(?:дн|ден|сут)', text)
        days = int(days[1]) if days else 14 if re.search(r'(?i)(?:2|две)\s+недел', text) else 7 if re.search(r'(?i)недел', text) else 0
        plans = [p for p in place.get('plans') or [] if type(p.get('price_rub')) is int and not p.get('minutes') and (p.get('days') or 0) >= days]
        # the server and the trip may be named in one phrase: the server's country is not the trip
        if not plans or not server or f"VPS, {place['name']}:" in server:
            continue
        term = min(p['days'] for p in plans)
        shown = sorted((p for p in plans if p['days'] == term), key=lambda p: p['price_rub'])[:5]
        size = lambda p: 'безлимит' if p['gb'] == 'безлимит' else f"{p['gb']:g} ГБ"
        return (f"eSIM, {place['name']}, {term} дн.:\n" + '\n'.join(f"• {size(p)} — {p['price_rub']} ₽" for p in shown) + '\n\n' + server
                + '\n\nВместе получится сумма двух выбранных тарифов. Оформляются они в @neirosetkaa_bot отдельно: '
                  '«Связь и путешествия» и «Аренда серверов VPS».')
    return ''


def game(burst, context):
    """GTA 6: region, platform and editions (Rockstar support page, 29.12.2026); prices only from the live catalogue."""
    text = str(burst or '')
    rows = [r for r in (context or {}).get('tariffs') or [] if str(r.get('service') or '').casefold().startswith('gta') and type(r.get('price')) is int]
    if not rows or not re.search(r'(?i)(?<![a-zа-яё])(?:gta|гта)(?![a-zа-яё])', text) or _BOUGHT.search(text) or _LATE.search(text):
        return ''
    if re.search(r'(?i)чем\s+[^?\n]*(?:отлича|лучше)|разниц|что\s+(?:входит|да[её]т|в\s+(?:ultimate|ультим))', text):
        return ('Standard — полная игра GTA 6. Ultimate — та же игра и дополнительные материалы: машины, оружие, одежда, мастерские и магазины, '
                'они открываются по ходу сюжета.\n\nЕсли возьмёте Standard, дополнение до Ultimate можно купить позже в магазине консоли. '
                'Напишите страну вашего аккаунта — назову цены.')
    if re.search(r'(?i)(?<![a-zа-яё])(?:пк|pc|компьютер\w*|ноутбук\w*|ps\s?4|пс\s?4|steam|стим\w*)(?![a-zа-яё])', text):
        return 'GTA 6 вышла только на PlayStation 5 и Xbox Series X|S. На ПК и PS4 её нет.'
    found = narrow(rows, text)
    if len(found) == len(rows):
        return ''
    found = sorted(found, key=lambda r: r['price'])
    # prices are named only when asked (owner's rule); otherwise the common finish would cut these lines out
    asked_price = re.search(r'(?i)сколько|цен[аыу]|сто[ия]т|поч[её]м', text)
    lines = ['• ' + re.sub(r'(?i)^gta 6\s*[-—]\s*', '', str(r.get('plan') or '')).replace('Ukraine', 'Украина').replace('ultimate', 'Ultimate')
             + (f" — {r['price']} ₽" if asked_price else '') for r in found]
    return (('GTA 6:\n' if asked_price else 'Вам подойдёт GTA 6:\n') + '\n'.join(lines) + '\n\nНа PlayStation регион покупки должен совпадать с регионом вашего аккаунта. '
            'Игра для PlayStation 5 и Xbox Series X|S.\n\nОформить: @neirosetkaa_bot → «Каталог» → GTA 6, оплата по СБП или картой «Мир».')


def trouble(burst, context=None):
    """(reply, call the owner) when an automatic purchase did not arrive; None otherwise."""
    text = str(burst or '')
    both = esim_and_server(text, context)
    if both:
        return both, False
    about_game = game(text, context)
    if about_game:
        return about_game, False
    if re.search(r'(?i)виртуальн\w*\s+номер', text) and re.search(r'(?i)код|смс|sms', text) and _LATE.search(text):
        return ('Код обычно приходит за 1–3 минуты. Если его нет 3–5 минут, нажмите в боте под номером «⏹ Код не пришёл»: бот бесплатно выдаст '
                'новый номер или вернёт деньги монетками на баланс.\n\nЛучше включить VPN той же страны, что и номер, и запросить код заново.', False)
    section = section_of(text)
    if not section and re.search(r'(?i)прем(?:иум)?\b|premium', text) and not _OTHER_PREMIUM.search(text):
        section = 'premium'
    if section == 'esim' and re.search(r'(?i)(?:где|как)\s+(?:\w+\s+){0,3}(?:посмотр|найти|увид|мо[яию])', text) and not _LATE.search(text):
        return ('Купленные eSIM: @neirosetkaa_bot → «Мой профиль» → «Мои eSIM». Там QR-код, данные для ручной установки и остаток трафика.', False)
    if section == 'esim' and re.search(r'(?i)(?:росс\w*|рус\w*|рф)\s+номер|номер\w*\s+(?:росс|рф|рус|\+7)', text):
        return ('eSIM с российским номером нет 🙂 Наши eSIM — для интернета в поездках. В части тарифов есть минуты и SMS, но номер там '
                'иностранный, например французский (+33). Это видно в карточке тарифа: @neirosetkaa_bot → «Связь и путешествия». '
                'Для какой задачи нужен номер?', False)
    if re.search(r'(?i)сгенерир|генерац', text) and re.search(r'(?i)бесплатн|переделать|заново|верн\w*\s+кредит|кредит\w*\s+верн', text) \
            and re.search(r'(?i)крив|плох|не\s+(?:понрав|получ|то\b|так)|ошибк|испорт|переделать', text):
        return ('Каждая новая генерация списывает кредиты заново, даже если результат не понравился. Если генерация завершилась ошибкой, '
                'кредиты возвращаются автоматически.\n\nЧтобы вышло точнее, опишите в запросе, что именно должно быть на картинке и что нужно исправить. '
                'Пришлите сюда ваш запрос — подскажу, как его уточнить.', False)
    wallet = section == 'steam' and not _LATE.search(text) and not _BOUGHT.search(text) and re.search(
        r'(?i)казахстан\w*|тенге|украин\w*|гривн\w*|(?:в|из)\s+снг|аккаунт\w*\s+снг', text)
    if wallet:
        from .faq import usable_answer
        return ('Да, такой аккаунт подойдёт 🙂 ' + str(usable_answer('steam_topup') or ''), False)
    if section == 'steam' and re.search(r'(?i)(?:не\s*(?:тот|верн\w*|правильн\w*|туда)|ошиб\w*|перепут\w*)', text) \
            and re.search(r'(?i)логин|аккаунт|не\s+туда', text) and not re.search(r'(?i)если', text):
        return ('Понял: в заказе указан не тот логин Steam. Пришлите, пожалуйста, номер заказа из бота, какой логин ввели и какой нужен. '
                'Александр проверит, что можно сделать, и ответит здесь. Новый заказ пока не оплачивайте.', True)
    if section not in ('stars', 'premium', 'steam') or not _LATE.search(text) or not _BOUGHT.search(text):
        return None
    usual, check = {
        'stars': ('Звёзды обычно приходят за 1–2 минуты', 'какой @username указан в заказе, и баланс звёзд в Telegram («Настройки» → «Мои звёзды»)'),
        'premium': ('Telegram Premium обычно подключается за 1–2 минуты', 'какой @username указан в заказе, и перезапустите Telegram'),
        'steam': ('Деньги в Steam обычно поступают за 1–5 минут', 'какой логин указан в заказе, и обновите кошелёк Steam')}[section]
    return (usual + '. Проверьте, пожалуйста, ' + check + '. Если ничего не появилось, пришлите номер заказа из бота: '
            'Александр проверит и ответит здесь. Повторно оплачивать не нужно.', True)


def sold_here(context):
    """The client names a service of our catalogue or a gift-card brand: it is not «вне каталога»."""
    burst = str((context or {}).get('burst') or '')
    if re.search(r'(?i)netflix|нетфликс|roblox|роблокс|google\s*play', burst):
        return True
    from .hard_routes import _asked_rows
    return bool(_asked_rows(re.sub(r'(?i)\b(?:pro|plus|max|ultra|про|плюс|макс|business|team|бизнес)\b', '', burst), context))


def steam_faces(context, text):
    """Amounts credited to the wallet are not sale prices: presets, limits and the sum named by the client."""
    burst = str((context or {}).get('burst') or '')
    if not re.search(r'(?i)steam|стим', burst + ' ' + str(text or '')):
        return set()
    faces = {re.sub(r'\D', '', str(r.get('plan') or '')) for r in (context or {}).get('tariffs') or []
             if str(r.get('service') or '').casefold() == 'пополнение steam'}
    faces |= {re.sub(r'\D', '', n) for n in re.findall(r'\d{1,3}(?:[ \xa0]\d{3})+|\d{3,}', burst)}
    return {int(n) for n in faces if n}


def prices(services):
    """Every price of eSIM and VPS shown to the model: the answer may use only these."""
    found = []
    for part, group in (('esim', 'directions'), ('vps', 'locations')):
        for row in ((services or {}).get(part) or {}).get(group) or []:
            found.extend(p['price_rub'] for p in row.get('plans') or [] if type(p.get('price_rub')) is int)
    for row in ((services or {}).get('learning') or {}).get('courses') or []:
        found.extend(t['price_rub'] for t in row.get('tariffs') or [])
    steam = (services or {}).get('steam') or {}
    found.extend(steam[k] for k in ('min_rub', 'max_rub') if type(steam.get(k)) is int)
    return found


def asked(text):
    return bool(_ESIM.search(str(text or '')) or _VPS.search(str(text or '')) or _LEARN.search(str(text or '')))
