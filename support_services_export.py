"""Новые услуги магазина для помощника: только чтение, только розничные цены.

Stars, Premium и Steam отдаются обычными строками каталога, eSIM и VPS — отдельной сводкой.
Закупка, поставщик и SKU сюда не попадают. Сбой одной услуги не прячет остальные.
"""
import asyncio
import logging

TIMEOUT = 10
MAX_PLANS = 6
MAX_ESIM = 18


def _row(key, index, service, plan, price, desc, emoji):
    return {'service_key': key, 'plan_index': index, 'service': service, 'emoji': emoji, 'plan': plan,
            'service_description': desc, 'description': '', 'catalog_price_rub': int(price),
            'price_scope': 'public_catalog_before_personal_adjustments',
            'stock': 'not_checked', 'fulfillment': 'not_verified'}


async def _stars(gift_shop, cfg):
    offers = await gift_shop.offers('stars', cfg=cfg)
    return {'rows': [_row('tgstars', i, 'Telegram Stars', f'{n} звёзд', offers[n][0],
                          'Звёзды на любой аккаунт по @username, выдаются автоматически', '⭐')
                     for i, n in enumerate(sorted(offers))]}


async def _premium(gift_shop, cfg):
    offers = await gift_shop.offers('premium', cfg=cfg)
    names = {3: '3 месяца', 6: '6 месяцев', 12: '12 месяцев'}
    return {'rows': [_row('telegram', i, 'Telegram Premium', names.get(n, f'{n} мес.'), offers[n][0],
                          'Подписка по @username, выдаётся автоматически', '💎')
                     for i, n in enumerate(sorted(offers))]}


async def _steam(gift_shop, cfg):
    low, high = gift_shop.steam_limits(cfg)
    options = await gift_shop._steam_options(cfg)
    rows = [_row('steam', i, 'Пополнение Steam', f"на {item['rub']} ₽", item['pay'],
                 'Кошелёк Steam по логину, СНГ', '🎮')
            for i, item in enumerate(options.get('presets') or []) if isinstance(item, dict) and item.get('pay')]
    return {'rows': rows, 'min_rub': low, 'max_rub': high}


def _spread(plans, esim):
    """Витринные тарифы и ещё по три самых дешёвых объёма на каждый срок: иначе на «10 дней»
    помощник видит только недельные и месячные."""
    chosen = {p['sku']: p for p in esim.best(plans)[:MAX_PLANS]}
    by_days = {}
    for p in sorted(plans, key=lambda p: p['cost']):
        by_days.setdefault(p['days'], []).append(p)
    for level in range(3):
        for days in sorted(by_days):
            if level < len(by_days[days]) and len(chosen) < MAX_ESIM:
                chosen.setdefault(by_days[days][level]['sku'], by_days[days][level])
    return sorted(chosen.values(), key=lambda p: (p['days'], p['cost']))


async def _esim(gift_shop, cfg):
    esim = gift_shop.esim
    result = []
    for dest, plans in (await esim.storefront(cfg)).items():
        shown = []
        for kind in ('data', 'voice'):
            own = [p for p in plans if p['kind'] == kind]
            for p in (_spread(own, esim) if kind == 'data' else esim.best(own)[:3]):
                shown.append({'gb': None if p['unlimited'] else round(p['gb'], 2), 'days': p['days'],
                              'price_rub': esim.retail(p, cfg), 'minutes': p.get('minutes') or 0,
                              'sms': p.get('sms') or 0, 'can_renew': p['can_renew']})
        if shown:
            result.append({'code': dest, 'name': plans[0]['dest_name'], 'plans': shown})
    return {'directions': sorted(result, key=lambda d: d['name'])}


async def _vps(gift_shop, cfg):
    vps = gift_shop.vps
    data = vps.storefront(await vps.catalog(), cfg)
    locations = []
    for loc in data['locations']:
        plans = sorted(loc['plans'], key=lambda p: p['price'])
        popular = [p for p in plans if p['popular']]
        chosen = popular if plans[0] in popular else [plans[0], *popular]
        locations.append({'code': loc['code'], 'name': loc['name'],
                          'plans': [{'cpu': p['cpu'], 'ram_gb': p['ram'], 'disk_gb': p['disk'],
                                     'price_rub': p['price']} for p in chosen[:MAX_PLANS]]})
    return {'locations': locations, 'months': [vps.MONTHS[p] for p in data['periods']]}


async def _learning():
    """Раздел «Обучение»: курсы и цены видны помощнику только после включения раздела."""
    import learning_menu as menu
    if not await menu.section_on():
        return {'status': 'off'}
    courses = []
    for cid, c in menu.COURSES.items():
        lessons = menu.L.load_course(cid) if c['ready'] else []
        ready = bool(lessons) and await menu.get_setting(f'learn_sale:{cid}', '1') != '0'
        row = {'title': c['title'], 'about': c['about'], 'lessons': len(lessons or []),
               'free_lessons': len(c['free']), 'status': 'on_sale' if ready else 'soon' if not lessons else 'paused'}
        if ready:
            row['tariffs'] = [{'name': t['name'], 'about': t['short'], 'price_rub': await menu.price(cid, key)}
                              for key, t in menu.TARIFFS.items()]
        courses.append(row)
    return {'status': 'available', 'courses': courses}


READERS = {'stars': ('tgstars', _stars), 'premium': ('telegram', _premium), 'steam': ('steam', _steam),
           'esim': ('esim', _esim), 'vps': ('vps', _vps)}


async def snapshot(hidden=(), gift_shop=None, learning=None):
    """{услуга: {'status': 'available'|'off'|'read_error', ...}}"""
    if gift_shop is None:
        import gift_shop
    cfg = await gift_shop.settings()

    async def one(product, key, reader):
        if key in hidden or not await gift_shop.enabled(product, cfg):
            return {'status': 'off'}
        try:
            return dict(await asyncio.wait_for(reader(gift_shop, cfg), timeout=TIMEOUT), status='available')
        except Exception as exc:
            logging.warning('support services export %s: %s', product, type(exc).__name__)
            return {'status': 'read_error'}

    async def courses():
        try:
            return await asyncio.wait_for((learning or _learning)(), timeout=TIMEOUT)
        except Exception as exc:
            logging.warning('support services export learning: %s', type(exc).__name__)
            return {'status': 'read_error'}

    results = await asyncio.gather(*(one(p, key, reader) for p, (key, reader) in READERS.items()), courses())
    return dict(zip([*READERS, 'learning'], results))
