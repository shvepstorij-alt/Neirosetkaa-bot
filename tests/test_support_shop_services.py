"""29.12.2026: помощник знает новые разделы магазина и берёт их цены только из живой выгрузки."""
import asyncio
import datetime as dt
import types
import unittest
from decimal import Decimal

import support_services_export as export
from support_agent import shop_services as services
from support_agent.catalog_prices import guard as price_guard
from support_agent.faq import load_faq
from support_agent.owner_scenarios import promo_reply, quick_reply
from support_agent.payment_guide import render


def fake_shop(off=(), broken=()):
    async def settings():
        return {'rate': '90', 'esim': '10', 'esimMinMargin': '49', 'steamMin': '100', 'steamMax': '15000'}

    async def enabled(product, cfg=None):
        return product not in off

    async def offers(product, cfg=None):
        if product in broken:
            raise RuntimeError('secret supplier text')
        return {'stars': {100: (155, 'sku', {}, 1), 50: (80, 'sku', {}, 1)}, 'premium': {3: (1290, 'sku', {}, 1)}}[product]

    async def steam_options(cfg):
        return {'presets': [{'rub': 500, 'pay': 560}, {'rub': 1000}]}

    import gift_esim
    plan = dict(sku='S', dest_name='Турция', cost=Decimal('2'), gb=3.0, days=7, unlimited=False, can_renew=True, kind='data')

    async def storefront(cfg):
        return {'TR': [plan], 'JP': [dict(plan, dest_name='Япония', cost=Decimal('4'))]}

    async def catalog():
        return {}
    esim = types.SimpleNamespace(storefront=storefront, best=gift_esim.best, retail=gift_esim.retail)
    vps = types.SimpleNamespace(catalog=catalog, MONTHS={'1m': 1, '1y': 12}, storefront=lambda data, cfg: {
        'periods': ['1m', '1y'], 'locations': [{'code': 'nl', 'name': 'Нидерланды', 'plans': [
            {'idx': 1, 'cpu': 2, 'ram': 4, 'disk': 40, 'price': 700, 'popular': True},
            {'idx': 0, 'cpu': 1, 'ram': 1, 'disk': 10, 'price': 310, 'popular': False}]}]})
    return types.SimpleNamespace(settings=settings, enabled=enabled, offers=offers, esim=esim, vps=vps,
                                 steam_limits=lambda cfg: (100, 15000), _steam_options=steam_options)


async def learning_off():
    return {'status': 'off'}


async def learning_on():
    return {'status': 'available', 'courses': [
        {'title': 'Нейросети с нуля', 'about': 'Уроки', 'lessons': 16, 'free_lessons': 2, 'status': 'on_sale',
         'tariffs': [{'name': 'Самостоятельно', 'about': 'Все уроки', 'price_rub': 1700}]},
        {'title': 'Сайты через нейросети', 'about': 'Скоро', 'lessons': 0, 'free_lessons': 0, 'status': 'soon'}]}


def snapshot(learning=learning_off, hidden=(), **kw):
    return asyncio.run(export.snapshot(hidden, fake_shop(**kw), learning))


class ExportTests(unittest.TestCase):
    def test_rows_are_retail_and_hold_no_supplier_data(self):
        data = snapshot()
        self.assertEqual([(r['plan'], r['catalog_price_rub']) for r in data['stars']['rows']], [('50 звёзд', 80), ('100 звёзд', 155)])
        self.assertEqual([r['plan'] for r in data['steam']['rows']], ['на 500 ₽'])
        self.assertNotRegex(str(data), r'sku|cost|Decimal')

    def test_off_hidden_and_broken_sections_are_isolated(self):
        with self.assertLogs(level='WARNING') as logs:
            data = snapshot(off=('vps',), broken=('stars',), hidden={'esim'})
        self.assertEqual({k: v['status'] for k, v in data.items()},
                         {'stars': 'read_error', 'premium': 'available', 'steam': 'available', 'esim': 'off', 'vps': 'off', 'learning': 'off'})
        self.assertNotIn('secret', str(logs.output))

    def test_cheapest_vps_is_kept_next_to_popular(self):
        plans = snapshot()['vps']['locations'][0]['plans']
        self.assertEqual([p['price_rub'] for p in plans], [310, 700])


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_premium_replaces_old_manual_price(self):
        import json
        import os
        from unittest.mock import patch
        from support_shop_export import make_support_catalog_handler

        async def value(result, *args):
            return result
        for broken, expected in (((), [1290]), (('premium',), [])):
            handler = make_support_catalog_handler(
                catalog=lambda: {'telegram': {'name': 'Telegram', 'plans': [{'name': '3 месяца', 'price': 999}]},
                                 'Telegram premium': {'name': 'Telegram premium', 'plans': [{'name': '3 месяца', 'price': 1490}]},
                                 'suno': {'name': 'Suno', 'plans': [{'name': 'Pro', 'price': 1500}]}},
                hidden=lambda: value([]), price_for=lambda uid, key, base: value(base), prepare_stock=lambda: value(None),
                stock=lambda: value({}), apple_categories=lambda d: [], stock_age=lambda: 0, folder_for_category=lambda c: None,
                markup_for_category=lambda *a: value(0), usd_rate=lambda: value(90), calc_price=lambda *a: 1,
                services=lambda hidden: export.snapshot(hidden, fake_shop(broken=broken), learning_off))

            async def chunks(size):
                yield b'{"uid": 5}'
            request = types.SimpleNamespace(headers={'Authorization': 'Bearer ' + 't' * 40},
                                            content=types.SimpleNamespace(iter_chunked=chunks))
            with patch.dict(os.environ, {'SUPPORT_SHOP_READ_TOKEN': 't' * 40}):
                data = json.loads((await handler(request)).text)
            self.assertEqual([r['catalog_price_rub'] for r in data['catalog'] if 'elegram' in r['service'] and r['service_key'] != 'tgstars'], expected)
            self.assertIn('suno', {r['service_key'] for r in data['catalog']})
            self.assertNotIn('rows', data['shop_services']['stars'])


class ContextTests(unittest.TestCase):
    def facts(self, **kw):
        return {'shop_services': services.clean(snapshot(**kw))}

    def test_only_the_named_country_reaches_the_model(self):
        shown = services.for_context(self.facts(), 'Сколько стоит есим в Турцию на неделю?')
        self.assertEqual([d['name'] for d in shown['esim']['directions']], ['Турция'])
        self.assertNotIn('locations', shown['vps'])
        self.assertEqual(services.for_context(self.facts(), 'как продлить ChatGPT')['esim'], {'name': 'eSIM для поездок', 'status': 'available'})
        self.assertIn('note', services.for_context(self.facts(), 'нужна eSIM')['esim'])

    def test_country_from_the_previous_message(self):
        shown = services.for_context(self.facts(), 'в Японию', [{'text': 'нужна eSIM'}])
        self.assertEqual([d['code'] for d in shown['esim']['directions']], ['JP'])

    def test_garbage_export_is_safe(self):
        for raw in (None, [], {'esim': {'status': 'available', 'directions': [{'plans': [{'price_rub': '5'}]}]}},
                    {'vps': {'status': 'available', 'locations': 7}}, {'steam': 'x'}):
            self.assertEqual(set(services.clean(raw)), set(services.NAMES))

    def test_live_price_passes_and_invented_price_is_stopped(self):
        burst = 'Сколько стоит eSIM в Турцию?'
        context = {'burst': burst, 'tariffs': [], 'shop_services': services.for_context(self.facts(), burst)}
        good = price_guard({'reply': 'Турция, 3 ГБ на 7 дней: 229 ₽.', 'evidence': {}}, context)
        self.assertIn('229 ₽', good['reply'])
        bad = price_guard({'reply': 'Турция, 3 ГБ на 7 дней: 150 ₽.', 'evidence': {}}, context)
        self.assertNotIn('150', bad['reply'])

    def test_switched_off_section_is_not_sold(self):
        answer = {'reply': 'Да, есть eSIM', 'evidence': {'turn_understanding': {'owner_topic': 'esim_travel'}}}
        off = {'shop_services': services.for_context(self.facts(off=('esim',)), 'eSIM')}
        self.assertIn('недоступен', services.guard(answer, off)['reply'])
        on = {'shop_services': services.for_context(self.facts(), 'eSIM')}
        self.assertEqual(services.guard(answer, on), answer)


class LivePriceTests(unittest.TestCase):
    TARIFFS = [{'service_id': s.casefold(), 'service': s, 'plan': p, 'price': n, 'id': s + p} for s, p, n in (
        ('Telegram Stars', '500 звёзд', 800), ('Telegram Stars', '1000 звёзд', 1600), ('Telegram Premium', '3 месяца', 1300),
        ('Пополнение Steam', 'на 1000 ₽', 1150), ('Пополнение Steam', 'на 500 ₽', 570))]

    def said(self, burst, reply):
        return price_guard({'reply': reply, 'evidence': {}}, {'burst': burst, 'tariffs': self.TARIFFS})['reply']

    def test_steam_face_value_is_not_a_price(self):
        ask = 'можно стим пополнить на 1000 рублей? сколько выйдет'
        good = 'Да, пополнение Steam на 1000 ₽ стоит 1150 ₽.'
        self.assertEqual(self.said(ask, good), good)
        self.assertIn('уточнит', self.said(ask, 'Пополнение Steam на 1000 ₽ стоит 1200 ₽.'))
        self.assertIn('уточнит', self.said(ask, 'Пополнение Steam стоит 1000 ₽.'))
        other = 'Сумму 700 ₽ можно ввести в боте, точную цену он покажет до оплаты.'
        self.assertEqual(self.said('сколько стоит стим на 700 рублей', other), other)

    def test_stars_question_does_not_bring_premium(self):
        rows = services.narrow(self.TARIFFS[:3], 'Сколько стоят 500 звезд телеграм?')
        self.assertEqual([r['price'] for r in rows], [800])

    def test_live_answer_beats_general_text(self):
        reply = 'Да, iPhone 11 подходит для eSIM: он новее iPhone XS. Пароль не нужен.'
        self.assertTrue(services.keeps_draft('esim_phone', reply))
        self.assertFalse(services.keeps_draft('guarantee', reply))
        self.assertFalse(services.keeps_draft('steam_topup', 'Для пополнения пришлите логин и пароль от аккаунта Steam.'))


class PayLineTests(unittest.TestCase):
    PAY = 'Оплатить можно в боте @neirosetkaa_bot: в «Каталоге» выберите нужную подписку, по СБП или картой «Мир».'
    STEPS = 'Как оформить:\n1. Откройте бота.\n2. Выберите тариф.\n4. После оплаты напишите сюда — подскажу следующий шаг 🙂'

    def test_section_gets_its_own_path(self):
        out = services.right_way_to_pay(self.PAY + '\n\nVPS в Германии: 308 ₽.', 'есть vps в Германии?')
        self.assertTrue(out.startswith('VPS в Германии'))
        self.assertIn('«Аренда серверов VPS»', out)
        self.assertNotIn('подписку', out)
        premium = services.right_way_to_pay('Год — 3150 ₽\n\n' + self.STEPS, 'хочу телеграм премиум')
        self.assertNotIn('напишите сюда', premium)
        self.assertIn('«Telegram Premium»', premium)

    def test_premium_card_is_not_repeated(self):
        need = 'Перед оплатой бот попросит @username получателя.'
        reply = ('Год — 3150 ₽\n\n1. Откройте бота и нажмите «Каталог».\n2. Способ оплаты: «СБП».\n\n' + need
                 + '\n\nЕсть такие варианты:\n• Telegram Premium 3 месяца — 1300 ₽\n\nНапишите, какой тариф оформить.\n\nПосле оплаты: '
                 + need[0].lower() + need[1:])
        out = services.right_way_to_pay(reply, 'хочу телеграм премиум на год')
        self.assertEqual(out.count('получателя'), 1)
        self.assertNotIn('1300', out)
        steps = services.right_way_to_pay('Год — 3150 ₽\n\nКак оформить:\n\n1. Откройте бота и нажмите «Каталог».\n2. Оплатите.', 'телеграм премиум')
        self.assertNotIn('Как оформить:', steps)
        self.assertEqual(out.count('«Telegram Premium»'), 1)

    def test_answer_without_general_lines_is_untouched(self):
        text = 'Пакет 500 звёзд — 800 ₽.\n\nЗвёзды придут за 1–2 минуты.'
        self.assertEqual(services.right_way_to_pay(text, 'сколько стоят 500 звёзд'), text)

    def test_other_services_and_mixed_questions_keep_the_text(self):
        for burst in ('сколько стоит chatgpt', 'стим и телеграм премиум'):
            self.assertEqual(services.right_way_to_pay(self.PAY, burst), self.PAY)

    def test_country_internet_without_the_word_esim(self):
        facts = {'shop_services': services.clean(snapshot())}
        self.assertIn('directions', services.for_context(facts, 'Нужен интернет в Турции на неделю')['esim'])
        self.assertNotIn('directions', services.for_context(facts, 'Я в Турции, ChatGPT не открывается')['esim'])


class LearningTests(unittest.TestCase):
    def test_learning_opens_by_the_shop_switch(self):
        ask = 'Какие у вас есть курсы по нейросетям?'
        off = services.for_context({'shop_services': services.clean(snapshot())}, ask)
        self.assertEqual(off['learning'], {'name': 'Обучение', 'status': 'off'})
        on = services.for_context({'shop_services': services.clean(snapshot(learning_on))}, ask)
        self.assertEqual(on['learning']['courses'][0]['tariffs'][0]['price_rub'], 1700)
        self.assertNotIn('tariffs', on['learning']['courses'][1])
        self.assertIn(1700, services.prices(on))

    def test_bot_courses_are_not_the_course_bonus(self):
        from support_agent.course_bonus import introduction
        from support_agent.course_sheets import bonus_requested
        self.assertFalse(introduction('есть бесплатные уроки в курсе?'))
        self.assertFalse(bonus_requested({'burst': 'сколько стоит курс по нейросетям?', 'history': []}))
        for text in ('я с курса, мне положена подписка', 'как получить бонус с курса'):
            from support_agent.course_sheets import course_start_turn
            self.assertEqual(course_start_turn('Какие у вас есть курсы по нейросетям и сколько стоят?', []), '')
            self.assertTrue(introduction(text), text)
            self.assertTrue(bonus_requested({'burst': text, 'history': []}), text)


class KnowledgeTests(unittest.TestCase):
    def test_new_topics_and_no_old_lies(self):
        answers = {t['id']: t['answer'] for t in load_faq()['topics']}
        for topic in ('telegram_stars', 'telegram_premium_buy', 'steam_topup', 'esim_travel', 'esim_phone', 'esim_problem',
                      'vps_rent', 'vps_problem', 'card_issue'):
            self.assertTrue(answers[topic], topic)
        self.assertNotIn('не продаём', answers['payment_stars'])
        self.assertIn('Генерации', answers['generation_in_bot'])

    def test_payment_card_does_not_ask_for_username_after_payment(self):
        text = render('telegram', 'Telegram Premium', '3 месяца', {})
        self.assertNotIn('пришлите сюда', text)
        self.assertIn('автоматически', text)
        self.assertIn('Звёзды', render('tgstars', 'Telegram Stars', '50 звёзд', {}))

    def test_promo_rules(self):
        before = dt.datetime(2027, 1, 15, 20, 0, tzinfo=dt.timezone.utc).timestamp()
        after = dt.datetime(2027, 1, 15, 21, 0, tzinfo=dt.timezone.utc).timestamp()
        self.assertIn('до 15 января', promo_reply('действует промокод NEWYEAR?', before))
        self.assertIn('закончился', promo_reply('действует промокод NEWYEAR?', after))
        self.assertIn('не действуют', promo_reply('есть промокод на стим?'))
        plain = quick_reply('Есть промокод?')['reply']
        self.assertIn('NAVSEX', plain)
        self.assertNotIn('не действ', plain)


class SteamCompletenessTests(unittest.TestCase):
    def test_steam_line_is_added_only_to_a_top_up_question(self):
        from support_agent import completeness
        rules = {r[0]: r for r in completeness._rules({'shop_services': {'steam': {'status': 'available'}}})}
        needs = rules['steam_section'][1]
        self.assertTrue(needs('можно пополнить стим?', ''))
        for text in ('есть промокод на стим?', 'стим не работает', 'подарочная карта steam', 'стимул есть'):
            self.assertFalse(needs(text, ''), text)
        off = {r[0]: r for r in completeness._rules({'shop_services': {'steam': {'status': 'off'}}})}
        self.assertFalse(off['steam_section'][1]('можно пополнить стим?', ''))


class ModelAlertTests(unittest.IsolatedAsyncioTestCase):
    def service(self):
        from support_agent.service import Service
        data, sent = {'model_failures': '0', 'model_alert_at': '0'}, []

        async def owner_message(text, **kw):
            sent.append(text)
        fake = types.SimpleNamespace(store=types.SimpleNamespace(get=data.__getitem__, put=data.__setitem__), owner_message=owner_message)
        return Service, fake, sent

    async def test_dead_key_is_reported_once_and_recovery_is_reported(self):
        from support_agent.clients import RemoteError
        from support_agent.service import remote_detail
        Service, fake, sent = self.service()
        error = RemoteError('x', reason='api_http', status=401)
        for _ in range(4):
            await Service.model_failed(fake, error, 'ключ OpenAI не принят')
        self.assertEqual(len(sent), 1)
        self.assertIn('ключ OpenAI', sent[0])
        self.assertIn('OPENAI_API_KEY', remote_detail(error))
        self.assertNotIn('SUPPORT_BOT_TOKEN', remote_detail(error))
        await Service.model_recovered(fake)
        await Service.model_recovered(fake)
        self.assertEqual(len(sent), 2)

    async def test_single_timeout_is_not_an_alarm(self):
        from support_agent.clients import RemoteError
        Service, fake, sent = self.service()
        error = RemoteError('x', reason='api_timeout')
        await Service.model_failed(fake, error, 'таймаут')
        await Service.model_failed(fake, error, 'таймаут')
        self.assertEqual(sent, [])
        await Service.model_failed(fake, error, 'таймаут')
        self.assertEqual(len(sent), 1)


if __name__ == '__main__':
    unittest.main()
