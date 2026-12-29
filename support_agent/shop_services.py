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
_VPS = re.compile(r'(?i)(?<![a-z])(?:vps|vds)(?![a-z])|(?<![а-яё])(?:впс|вдс)(?![а-яё])|хостинг|'
                  r'(?:аренд\w*|виртуальн\w*|свой|купить|нужен)\s+сервер\w*')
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
    reply = str(reply or '')
    section = section_of(burst) or (section_of(reply) if '₽' in reply else '')
    if not section:
        return reply
    rest = _GENERIC_PAY.sub('', _CARD.sub('', _GENERIC_STEPS.sub('', reply)))
    rest = re.sub(r'(?im)^как\s+оформить:\s*$', '', rest)
    if '₽' in rest.split('Есть такие варианты:')[0]:
        rest = _OPTIONS.sub('', rest)  # the asked tariff is already named with its price
    kept = []
    for part in re.split(r'\n[ \t]*\n', rest):
        core = re.sub(r'(?i)^\s*после\s+оплаты:\s*(?=перед\s+оплатой)', '', part).strip()
        if core and not any(core.casefold() in old.casefold() for old in kept):
            kept.append(core)
    rest = '\n\n'.join(kept)
    if rest == reply.strip() or not (_GENERIC_PAY.search(reply) or _GENERIC_STEPS.search(reply) or _CARD.search(reply)):
        return rest or reply
    rest = re.sub(r'\n[ \t]*\n\s*', '\n\n', rest).strip()
    if _WHERE[section].split(' → ')[-1] in rest:
        return rest
    return (rest + '\n\nОформить: @neirosetkaa_bot → ' + _WHERE[section] + ', оплата по СБП или картой «Мир».').strip()


def guard(answer, context):
    """A section switched off in the shop is never sold by a ready-made FAQ answer."""
    evidence = (answer or {}).get('evidence') or {}
    topic = str((evidence.get('turn_understanding') or {}).get('owner_topic') or '')
    key = TOPICS.get(topic)
    if key and (((context or {}).get('shop_services') or {}).get(key) or {}).get('status') == 'off':
        return dict(answer, reply=UNAVAILABLE % NAMES[key], evidence=dict(evidence, owner_alert=True))
    if answer and answer.get('reply'):
        reply = right_way_to_pay(answer['reply'], (context or {}).get('burst'))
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
    return exact or rows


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
